from dataclasses import dataclass
from datetime import datetime, timezone
import hashlib
import json
from typing import Any

from .crm import CrmAccount, CrmContact
from .scraper import (
    WebsiteCommunity,
    is_po_box,
    normalize_facility_name,
    normalize_phone,
    normalize_street,
    normalize_text,
    string_similarity,
)


@dataclass
class ProposalDraft:
    dedupe_key: str
    action_type: str
    category_label: str
    title: str
    subtitle: str
    severity: str
    target_account_id: str | None
    website_slug: str | None
    operations: dict[str, Any]
    evidence: dict[str, Any]


@dataclass
class MatchEngineResult:
    bellhaven_parent: CrmAccount
    proposals: list[ProposalDraft]
    matched_clean: list[dict[str, Any]]


@dataclass
class _Match:
    account: CrmAccount
    contacts: list[CrmContact]
    score: int
    signals: list[str]


def is_parent_account(acct: CrmAccount) -> bool:
    return "(parent account)" in acct.name.lower() or (
        acct.parent_id == "" and acct.billing_street == "" and acct.billing_city == ""
    )


def find_bellhaven_parent(accounts: list[CrmAccount]) -> CrmAccount:
    for acct in accounts:
        if is_parent_account(acct) and "bellhaven" in acct.name.lower():
            return acct
    raise RuntimeError("Could not locate Bellhaven Senior Living (Parent Account) in CRM.")


def compute_dedupe_key(
    action_type: str, target_key: str, operations: dict[str, Any]
) -> str:
    """SHA-256 fingerprint over structural intent (excludes free-text `note` so daily re-runs stay idempotent)."""
    structural: dict[str, Any] = {}
    if "createAccount" in operations:
        structural["createAccount"] = {
            k: v for k, v in operations["createAccount"].items() if k != "note"
        }
    if "patchAccount" in operations:
        structural["patchAccount"] = {
            "accountId": operations["patchAccount"]["accountId"],
            "changes": {
                k: v for k, v in operations["patchAccount"]["changes"].items() if k != "note"
            },
        }
    if "postCreateLinkOldAccount" in operations:
        structural["postCreateLinkOldAccount"] = {
            "oldAccountId": operations["postCreateLinkOldAccount"]["oldAccountId"]
        }
    raw = json.dumps(
        {"actionType": action_type, "targetKey": target_key, "operations": structural},
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _has_billing_hold(acct: CrmAccount) -> bool:
    return acct.lifetime_revenue > 0 and acct.outstanding_ar > 0


def _create_payload(web: WebsiteCommunity, parent_id: str, note: str) -> dict[str, Any]:
    return {
        "name": web.name,
        "parent_id": parent_id,
        "billing_street": web.street,
        "billing_city": web.city,
        "billing_state": web.state,
        "billing_zip": web.zip,
        "care_type": web.primary_care_type,
        "status": "Active",
        "phone": web.phone,
        "note": note,
    }


def _proposal(
    *,
    action_type: str,
    target_key: str,
    category_label: str,
    title: str,
    subtitle: str,
    severity: str,
    target_account_id: str | None,
    website_slug: str | None,
    operations: dict[str, Any],
    summary: str,
    signals: list[str],
    field_diffs: list[dict[str, Any]],
    web: WebsiteCommunity | None = None,
    crm: CrmAccount | None = None,
    contacts: list[CrmContact] | None = None,
    related: CrmAccount | None = None,
    match_score: int | None = None,
    sop_rule: str | None = None,
    sop_reason: str | None = None,
    decoys: list[dict[str, str]] | None = None,
) -> ProposalDraft:
    evidence: dict[str, Any] = {
        "summary": summary,
        "matchSignals": signals,
        "fieldDiffs": field_diffs,
    }
    if match_score is not None:
        evidence["matchScore"] = match_score
    if sop_rule:
        evidence["sopRule"] = sop_rule
        evidence["sopReason"] = sop_reason
    if web:
        evidence["websiteCommunity"] = web.to_dict()
    if crm:
        evidence["crmAccount"] = crm.to_dict()
        evidence["crmContacts"] = [c.to_dict() for c in (contacts or [])]
    if related:
        evidence["relatedCrmAccount"] = related.to_dict()
    if decoys:
        evidence["rejectedDecoys"] = decoys

    return ProposalDraft(
        dedupe_key=compute_dedupe_key(action_type, target_key, operations),
        action_type=action_type,
        category_label=category_label,
        title=title,
        subtitle=subtitle,
        severity=severity,
        target_account_id=target_account_id,
        website_slug=website_slug,
        operations=operations,
        evidence=evidence,
    )


def _evaluate_candidate(
    web: WebsiteCommunity, acct: CrmAccount, contacts: list[CrmContact]
) -> tuple[_Match | None, dict[str, str] | None]:
    web_street, crm_street = normalize_street(web.street), normalize_street(acct.billing_street)
    street_match = (
        not is_po_box(acct.billing_street)
        and bool(web_street)
        and web_street == crm_street
    )
    city_state_match = (
        normalize_text(acct.billing_city) == normalize_text(web.city)
        and acct.billing_state.upper() == web.state.upper()
    )
    zip_match = bool(acct.billing_zip) and acct.billing_zip == web.zip
    phone_match = bool(web.phone) and normalize_phone(acct.phone) == normalize_phone(web.phone)
    admin_match = bool(web.administrator) and any(
        normalize_text(c.name) == normalize_text(web.administrator) for c in contacts
    )
    name_sim = string_similarity(
        normalize_facility_name(acct.name), normalize_facility_name(web.name)
    )

    # Identity anchor gate prevents cross-state name collisions and nearby competitor traps.
    passes_anchor = (
        (street_match and (city_state_match or zip_match))
        or (
            is_po_box(acct.billing_street)
            and (city_state_match or zip_match)
            and (phone_match or admin_match or name_sim >= 0.85)
        )
        or (
            acct.billing_state.upper() == web.state.upper()
            and phone_match
            and (city_state_match or name_sim >= 0.70)
        )
        or (city_state_match and admin_match and name_sim >= 0.55)
    )
    if not passes_anchor:
        if name_sim >= 0.72 or (city_state_match and name_sim >= 0.45):
            where = (
                f"different city/state ({acct.billing_city}, {acct.billing_state} vs {web.city}, {web.state})"
                if not city_state_match
                else f"different street ({acct.billing_street} vs {web.street})"
            )
            return None, {
                "accountId": acct.account_id,
                "name": acct.name,
                "parentName": acct.parent_name or "No Parent",
                "address": f"{acct.billing_street}, {acct.billing_city}, {acct.billing_state} {acct.billing_zip}".strip(),
                "reasonExcluded": f"Excluded decoy ({round(name_sim * 100)}% name match): {where}; belongs to {acct.parent_name or 'No Parent'}.",
            }
        return None, None

    score = 0
    signals: list[str] = []
    if street_match:
        score += 65
        signals.append("Exact street address match")
    elif is_po_box(acct.billing_street):
        score += 20
        signals.append("CRM uses PO Box in same market")
    if city_state_match:
        score += 20
        signals.append(f"City & state match ({web.city}, {web.state})")
    if zip_match:
        score += 15
        signals.append(f"ZIP match ({web.zip})")
    if phone_match:
        score += 25
        signals.append(f"Phone match ({web.phone})")
    if admin_match:
        score += 30
        signals.append(f"Administrator contact match ({web.administrator})")
    if name_sim >= 0.99:
        score += 25
        signals.append("Exact normalized name match")
    elif name_sim >= 0.75:
        score += round(20 * name_sim)
        signals.append(f"Name similarity ({round(name_sim * 100)}%)")
    else:
        signals.append(f"Legacy/pre-rebrand name ({round(name_sim * 100)}% similarity)")

    return _Match(acct, contacts, score, signals), None


def _pick_survivor(candidates: list[_Match], bellhaven_parent_id: str) -> _Match:
    return min(
        candidates,
        key=lambda c: (
            -int(c.account.lifetime_revenue > 0 or c.account.outstanding_ar > 0),
            -int(c.account.parent_id == bellhaven_parent_id),
            -int("bellhaven" in c.account.name.lower()),
            -c.score,
            -len(c.contacts),
            c.account.account_id,
        ),
    )


def _collect_field_diffs(
    web: WebsiteCommunity, crm: CrmAccount, bh_parent: CrmAccount, needs_reparent: bool
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    changes: dict[str, Any] = {}
    diffs: list[dict[str, Any]] = []

    def add(field: str, new_val: Any, old_val: Any, display_new: Any = None) -> None:
        changes[field] = new_val
        diffs.append({"field": field, "from": old_val, "to": new_val if display_new is None else display_new})

    if needs_reparent:
        add("parent_id", bh_parent.account_id, crm.parent_name or "(No Parent)", bh_parent.name)
    if crm.name.strip() != web.name.strip():
        add("name", web.name, crm.name)
    if is_po_box(crm.billing_street) or normalize_street(crm.billing_street) != normalize_street(web.street):
        add("billing_street", web.street, crm.billing_street)
    if normalize_text(crm.billing_city) != normalize_text(web.city):
        add("billing_city", web.city, crm.billing_city)
    if crm.billing_state.upper() != web.state.upper():
        add("billing_state", web.state, crm.billing_state)
    if crm.billing_zip != web.zip:
        add("billing_zip", web.zip, crm.billing_zip)
    if web.primary_care_type and crm.care_type != web.primary_care_type:
        add("care_type", web.primary_care_type, crm.care_type or "—")
    if web.phone and normalize_phone(crm.phone) != normalize_phone(web.phone):
        add("phone", web.phone, crm.phone or "—")
    if crm.status != "Active":
        add("status", "Active", crm.status)
    return changes, diffs


def run_match_engine(
    communities: list[WebsiteCommunity],
    accounts: list[CrmAccount],
    contacts: list[CrmContact],
    today_iso_date: str | None = None,
) -> MatchEngineResult:
    run_date = today_iso_date or datetime.now(timezone.utc).date().isoformat()
    bh_parent = find_bellhaven_parent(accounts)

    contacts_by_acct: dict[str, list[CrmContact]] = {}
    for ct in contacts:
        contacts_by_acct.setdefault(ct.account_id, []).append(ct)

    facility_accounts = [
        a
        for a in accounts
        if not is_parent_account(a)
        and not (a.status == "Inactive" and (a.duplicate_of_account or a.note.startswith("Reverted ")))
        and not a.chow_current_account
    ]

    proposals: list[ProposalDraft] = []
    matched_clean: list[dict[str, Any]] = []
    matched_ids: set[str] = set()

    for web in communities:
        candidates: list[_Match] = []
        decoys: list[dict[str, str]] = []
        for acct in facility_accounts:
            match, decoy = _evaluate_candidate(web, acct, contacts_by_acct.get(acct.account_id, []))
            if match:
                candidates.append(match)
            elif decoy:
                decoys.append(decoy)

        # 1. Missing from CRM -> propose creating new account under Bellhaven.
        if not candidates:
            payload = _create_payload(
                web,
                bh_parent.account_id,
                f"Created from Bellhaven website ({web.url}) on {run_date}. Administrator: {web.administrator or 'N/A'}.",
            )
            proposals.append(
                _proposal(
                    action_type="create_account",
                    target_key=web.slug,
                    category_label="New Community",
                    title=web.name,
                    subtitle=f"{web.street}, {web.city}, {web.state} {web.zip}",
                    severity="high",
                    target_account_id=None,
                    website_slug=web.slug,
                    operations={"createAccount": payload},
                    summary=f'Website location "{web.name}" in {web.city}, {web.state} has no matching CRM account.',
                    signals=[
                        f"Discovered via {', '.join(web.discovered_from)}",
                        f"Rejected {len(decoys)} near-miss decoy(s)" if decoys else "No matching CRM records",
                    ],
                    field_diffs=[
                        {"field": "name", "from": "—", "to": payload["name"]},
                        {"field": "parent_id", "from": "—", "to": bh_parent.name},
                        {"field": "billing_street", "from": "—", "to": payload["billing_street"]},
                        {"field": "city/state/zip", "from": "—", "to": f"{web.city}, {web.state} {web.zip}"},
                        {"field": "care_type", "from": "—", "to": payload["care_type"]},
                        {"field": "phone", "from": "—", "to": payload["phone"]},
                    ],
                    web=web,
                    decoys=decoys,
                )
            )
            continue

        # 2. Pick surviving account; mark duplicates Inactive.
        surviving = _pick_survivor(candidates, bh_parent.account_id)
        matched_ids.update(c.account.account_id for c in candidates)
        for loser in candidates:
            if loser.account.account_id == surviving.account.account_id:
                continue
            ops = {
                "patchAccount": {
                    "accountId": loser.account.account_id,
                    "changes": {
                        "status": "Inactive",
                        "duplicate_of_account": surviving.account.account_id,
                        "note": f"Marked Inactive as duplicate of {surviving.account.name} ({surviving.account.account_id}) at {web.street}.",
                    },
                }
            }
            proposals.append(
                _proposal(
                    action_type="mark_duplicate",
                    target_key=loser.account.account_id,
                    category_label="Duplicate Account",
                    title=f"{loser.account.name} -> Duplicate of {surviving.account.name}",
                    subtitle=f"{loser.account.account_id} ({loser.account.parent_name or 'No Parent'})",
                    severity="high",
                    target_account_id=loser.account.account_id,
                    website_slug=web.slug,
                    operations=ops,
                    summary=f'Duplicate record "{loser.account.name}" matches surviving "{surviving.account.name}" ({surviving.account.account_id}).',
                    signals=[*loser.signals, f"Surviving record: {surviving.account.account_id}"],
                    field_diffs=[
                        {"field": "status", "from": loser.account.status, "to": "Inactive"},
                        {"field": "duplicate_of_account", "from": loser.account.duplicate_of_account or "—", "to": surviving.account.account_id},
                    ],
                    web=web,
                    crm=loser.account,
                    contacts=loser.contacts,
                    related=surviving.account,
                    match_score=loser.score,
                )
            )

        # 3. Evaluate surviving account against website truth + CHOW billing SOP.
        crm = surviving.account
        needs_reparent = crm.parent_id != bh_parent.account_id
        if needs_reparent and _has_billing_hold(crm):
            ops = {
                "createAccount": _create_payload(
                    web,
                    bh_parent.account_id,
                    f"CHOW successor created for {crm.name} ({crm.account_id}, prior parent: {crm.parent_name or 'None'}).",
                ),
                "postCreateLinkOldAccount": {
                    "oldAccountId": crm.account_id,
                    "note": f"CHOW to Bellhaven on {run_date}: preserved old account (rev=${crm.lifetime_revenue:,.0f}, AR=${crm.outstanding_ar:,.0f}) per billing SOP.",
                },
            }
            proposals.append(
                _proposal(
                    action_type="chow_create_and_link",
                    target_key=crm.account_id,
                    category_label="CHOW (Billing Hold)",
                    title=f"{web.name} (Preserve {crm.account_id} & Create New)",
                    subtitle=f"Prior parent: {crm.parent_name} | Rev ${crm.lifetime_revenue:,.0f} | AR ${crm.outstanding_ar:,.0f}",
                    severity="high",
                    target_account_id=crm.account_id,
                    website_slug=web.slug,
                    operations=ops,
                    summary=f'Moved to Bellhaven from "{crm.parent_name}" with active billing hold (rev=${crm.lifetime_revenue:,.0f}, AR=${crm.outstanding_ar:,.0f}).',
                    signals=surviving.signals,
                    field_diffs=[
                        {"field": "Action 1", "from": "—", "to": f'Create "{web.name}" under Bellhaven'},
                        {"field": "Action 2 (Old Account)", "from": "chow_current_account = ''", "to": "Set chow_current_account = <new_id> (parent preserved)"},
                    ],
                    web=web,
                    crm=crm,
                    contacts=surviving.contacts,
                    match_score=surviving.score,
                    sop_rule="CHOW Billing Preservation SOP",
                    sop_reason="lifetime_revenue > 0 AND outstanding_ar > 0: do NOT change parent_id on the old account; create a new Bellhaven account and link chow_current_account.",
                    decoys=decoys,
                )
            )
            continue

        changes, diffs = _collect_field_diffs(web, crm, bh_parent, needs_reparent)
        if not diffs:
            matched_clean.append(
                {
                    "websiteCommunity": web.to_dict(),
                    "crmAccount": crm.to_dict(),
                    "crmContacts": [c.to_dict() for c in surviving.contacts],
                    "matchScore": surviving.score,
                    "matchSignals": surviving.signals,
                }
            )
            continue

        cosmetic_name = "name" in changes and normalize_facility_name(crm.name) == normalize_facility_name(web.name)
        major = needs_reparent or any(
            k in changes for k in ("billing_street", "billing_zip", "billing_city", "billing_state", "status")
        ) or ("name" in changes and not cosmetic_name)
        if needs_reparent:
            label = "Direct Re-parent"
        elif "name" in changes and not cosmetic_name:
            label = "Rebrand / Name Fix"
        elif "billing_street" in changes or "billing_zip" in changes:
            label = "Address / ZIP Fix"
        elif "phone" in changes and len(diffs) == 1:
            label = "Phone Refresh"
        else:
            label = "Name Formatting Sync" if cosmetic_name else "Field Sync"

        if major:
            changes["note"] = f"Synced from Bellhaven website ({web.url}) on {run_date}: updated {', '.join(d['field'] for d in diffs)}."

        proposals.append(
            _proposal(
                action_type="update_account",
                target_key=crm.account_id,
                category_label=label,
                title=f"{crm.name} -> {web.name}" if ("name" in changes and not cosmetic_name) else web.name,
                subtitle=f"{crm.account_id} | {', '.join(d['field'] for d in diffs)}",
                severity="high" if major else "low",
                target_account_id=crm.account_id,
                website_slug=web.slug,
                operations={"patchAccount": {"accountId": crm.account_id, "changes": changes}},
                summary=f'Matched "{crm.name}" ({crm.account_id}) to "{web.name}" with {len(diffs)} difference(s).',
                signals=surviving.signals,
                field_diffs=diffs,
                web=web,
                crm=crm,
                contacts=surviving.contacts,
                match_score=surviving.score,
                sop_rule="Direct Re-parenting SOP" if needs_reparent else None,
                sop_reason=f"Re-parented directly (rev=${crm.lifetime_revenue:,.0f}, AR=${crm.outstanding_ar:,.0f} -> no active AR hold)." if needs_reparent else None,
                decoys=decoys,
            )
        )

    # 4. Departed Bellhaven accounts no longer listed on the website.
    for crm in facility_accounts:
        if crm.parent_id != bh_parent.account_id or crm.account_id in matched_ids or crm.status != "Active":
            continue
        crm_contacts = contacts_by_acct.get(crm.account_id, [])
        successor = next(
            (
                other
                for other in facility_accounts
                if other.account_id != crm.account_id
                and other.parent_id != bh_parent.account_id
                and other.status == "Active"
                and not is_po_box(other.billing_street)
                and normalize_street(other.billing_street) == normalize_street(crm.billing_street)
                and normalize_text(other.billing_city) == normalize_text(crm.billing_city)
                and other.billing_state.upper() == crm.billing_state.upper()
            ),
            None,
        )

        if successor and _has_billing_hold(crm):
            ops = {
                "patchAccount": {
                    "accountId": crm.account_id,
                    "changes": {
                        "chow_current_account": successor.account_id,
                        "note": f'Divested to "{successor.name}" ({successor.account_id}, {successor.parent_name}) as of {run_date}. Preserved rev=${crm.lifetime_revenue:,.0f}, AR=${crm.outstanding_ar:,.0f} per CHOW SOP.',
                    },
                }
            }
            proposals.append(
                _proposal(
                    action_type="chow_link_existing",
                    target_key=crm.account_id,
                    category_label="Outbound CHOW",
                    title=f"{crm.name} -> Divested to {successor.name}",
                    subtitle=f"{crm.account_id} | Rev ${crm.lifetime_revenue:,.0f} | AR ${crm.outstanding_ar:,.0f}",
                    severity="high",
                    target_account_id=crm.account_id,
                    website_slug=None,
                    operations=ops,
                    summary=f'"{crm.name}" left Bellhaven\'s website; "{successor.name}" ({successor.parent_name}) is active at {crm.billing_street}.',
                    signals=[f"Exact address match: {crm.billing_street}, {crm.billing_city}, {crm.billing_state}"],
                    field_diffs=[{"field": "chow_current_account", "from": crm.chow_current_account or "—", "to": successor.account_id}],
                    crm=crm,
                    contacts=crm_contacts,
                    related=successor,
                    sop_rule="Outbound CHOW Billing Preservation SOP",
                    sop_reason="lifetime_revenue > 0 AND outstanding_ar > 0: keep parent_id and status untouched and link chow_current_account to the successor account.",
                )
            )
            continue

        note = (
            f'No longer on Bellhaven website as of {run_date}; "{successor.name}" ({successor.account_id}) is active at this address under {successor.parent_name}.'
            if successor
            else f"No longer listed on Bellhaven website as of {run_date} ({crm.billing_street}, {crm.billing_city}, {crm.billing_state}). Verify closure or divestiture."
        )
        proposals.append(
            _proposal(
                action_type="departed_review",
                target_key=crm.account_id,
                category_label="Missing from Website",
                title=crm.name,
                subtitle=f"{crm.account_id} | {crm.billing_city}, {crm.billing_state} | Rev ${crm.lifetime_revenue:,.0f}",
                severity="medium",
                target_account_id=crm.account_id,
                website_slug=None,
                operations={"patchAccount": {"accountId": crm.account_id, "changes": {"status": "Needs Review", "note": note}}},
                summary=f'"{crm.name}" is Active under Bellhaven in CRM but absent from Bellhaven\'s website.',
                signals=["Not listed in /communities or homepage", f"Same-address account under {successor.parent_name}" if successor else "No replacement account found in CRM"],
                field_diffs=[{"field": "status", "from": crm.status, "to": "Needs Review"}, {"field": "note", "from": crm.note or "—", "to": note}],
                crm=crm,
                contacts=crm_contacts,
                related=successor,
            )
        )

    return MatchEngineResult(bellhaven_parent=bh_parent, proposals=proposals, matched_clean=matched_clean)
