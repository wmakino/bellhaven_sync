import asyncio
import copy
from datetime import datetime, timezone
import json
from pathlib import Path
import sys
from typing import Any
from urllib.parse import urlencode
import tornado.ioloop
import tornado.web

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    __package__ = "bellhaven_sync"

from .crm import AppConfig, CrmClient, HttpCrmClient, load_config
from .matcher import run_match_engine
from .scraper import HttpFetcher, scrape_bellhaven_communities
from .store import ReviewStore

TEMPLATE_DIR = (Path(__file__).resolve().parent / "templates").resolve()

ACTION_OPTIONS = [
    ("all", "All proposal types"),
    ("chow_create_and_link", "CHOW (Billing Hold)"),
    ("chow_link_existing", "Outbound CHOW"),
    ("create_account", "New Community"),
    ("mark_duplicate", "Duplicate Account"),
    ("update_account", "Account Update / Re-parent"),
    ("departed_review", "Missing from Website"),
]


def run_sync_pipeline(
    *,
    bellhaven_base_url: str,
    crm: CrmClient,
    store: ReviewStore,
    fetcher: HttpFetcher | None = None,
    today_iso_date: str | None = None,
) -> dict[str, Any]:
    started_at = datetime.now(timezone.utc).isoformat()
    communities = scrape_bellhaven_communities(bellhaven_base_url, fetcher=fetcher)
    accounts = crm.list_accounts()
    contacts = crm.list_contacts()
    result = run_match_engine(communities, accounts, contacts, today_iso_date=today_iso_date)
    return store.record_sync_run(
        started_at=started_at,
        finished_at=datetime.now(timezone.utc).isoformat(),
        scraped_count=len(communities),
        crm_account_count=len(accounts),
        crm_contact_count=len(contacts),
        proposals=result.proposals,
        matched_clean=result.matched_clean,
    )


def apply_proposal_to_crm(
    proposal: dict[str, Any], crm: CrmClient, overrides: dict[str, Any] | None = None
) -> tuple[str, dict[str, Any]]:
    if proposal["status"] != "pending":
        raise ValueError(f"Proposal #{proposal['id']} is already {proposal['status']}.")

    ops = copy.deepcopy(proposal["operations"])
    overrides = overrides or {}
    if overrides.get("note"):
        note = overrides["note"]
        if "createAccount" in ops:
            ops["createAccount"]["note"] = note
        if "patchAccount" in ops:
            ops["patchAccount"]["changes"]["note"] = note
        if "postCreateLinkOldAccount" in ops:
            ops["postCreateLinkOldAccount"]["note"] = note

    if overrides.get("status") and "patchAccount" in ops and proposal["actionType"] == "departed_review":
        ops["patchAccount"]["changes"]["status"] = overrides["status"]

    if proposal["actionType"] == "chow_create_and_link":
        created = crm.create_account(ops["createAccount"])
        link_old = ops["postCreateLinkOldAccount"]
        linked = crm.update_account(
            link_old["oldAccountId"],
            {"chow_current_account": created.account_id, "note": link_old["note"]},
        )
        ops["createdAccountId"] = created.account_id
        return (
            f"Created {created.account_id} under Bellhaven and linked old account {linked.account_id} (parent preserved).",
            ops,
        )

    if "createAccount" in ops:
        created = crm.create_account(ops["createAccount"])
        ops["createdAccountId"] = created.account_id
        return f'Created CRM account {created.account_id} ("{created.name}").', ops

    if "patchAccount" in ops:
        patch = ops["patchAccount"]
        updated = crm.update_account(patch["accountId"], patch["changes"])
        return f'Updated CRM account {updated.account_id} ("{updated.name}").', ops

    raise ValueError(f"Proposal #{proposal['id']} has no executable operations.")


def revert_proposal_in_crm(
    proposal: dict[str, Any], crm: CrmClient
) -> tuple[str, dict[str, Any]]:
    """Reverts an approved proposal using the stored pre-write `crmAccount` snapshot."""
    if proposal["status"] != "approved":
        raise ValueError(f"Only approved proposals can be reverted (current: {proposal['status']}).")

    ops = copy.deepcopy(proposal["operations"])
    created_id = ops.pop("createdAccountId", None)
    old_crm = proposal["evidence"].get("crmAccount") or {}
    revert_note = f"Reverted proposal #{proposal['id']} ({proposal['actionType']})."

    if proposal["actionType"] == "chow_create_and_link":
        old_id = ops["postCreateLinkOldAccount"]["oldAccountId"]
        crm.update_account(
            old_id,
            {
                "chow_current_account": old_crm.get("chow_current_account", ""),
                "note": old_crm.get("note", ""),
            },
        )
        if created_id:
            crm.update_account(created_id, {"status": "Inactive", "note": revert_note})
        return (
            f"Reverted: cleared chow_current_account on {old_id}"
            + (f" and marked created account {created_id} Inactive." if created_id else "."),
            ops,
        )

    if "createAccount" in ops:
        if not created_id:
            raise ValueError(f"Cannot revert proposal #{proposal['id']}: missing createdAccountId.")
        crm.update_account(created_id, {"status": "Inactive", "note": revert_note})
        return f"Reverted: marked created account {created_id} Inactive (API has no delete).", ops

    if "patchAccount" in ops:
        patch = ops["patchAccount"]
        restore = {k: old_crm[k] for k in patch["changes"] if k in old_crm}
        if not restore:
            raise ValueError(f"Proposal #{proposal['id']} has no snapshot fields to restore.")
        crm.update_account(patch["accountId"], restore)
        return f"Reverted: restored {', '.join(restore.keys())} on {patch['accountId']}.", ops

    raise ValueError(f"Proposal #{proposal['id']} has no revertible operations.")


def _badge_class(action_type: str) -> str:
    return {
        "chow_create_and_link": "b-chow",
        "chow_link_existing": "b-chow",
        "create_account": "b-create",
        "mark_duplicate": "b-dup",
        "departed_review": "b-dep",
    }.get(action_type, "b-upd")


def _default_note(proposal: dict[str, Any] | None) -> str:
    if not proposal:
        return ""
    ops = proposal["operations"]
    return (
        ops.get("createAccount", {}).get("note")
        or ops.get("patchAccount", {}).get("changes", {}).get("note")
        or ops.get("postCreateLinkOldAccount", {}).get("note")
        or ""
    )


def _format_ts(iso_str: str | None) -> str:
    if not iso_str:
        return "—"
    try:
        dt = datetime.fromisoformat(iso_str.replace("Z", "+00:00")).astimezone()
        hour = dt.hour % 12 or 12
        ampm = "AM" if dt.hour < 12 else "PM"
        return f"{dt:%b} {dt.day}, {dt.year}, {hour}:{dt:%M:%S} {ampm}"
    except ValueError:
        return iso_str


class _ReviewHandler(tornado.web.RequestHandler):
    def get(self) -> None:
        store: ReviewStore = self.application.settings["store"]
        tab = self.get_argument("tab", "pending")
        if tab not in ("pending", "approved", "rejected", "clean", "runs"):
            tab = "pending"
        q = self.get_argument("q", "").strip()
        action = self.get_argument("action", "all")
        selected_id = self.get_argument("id", "")
        msg = self.get_argument("msg", "")
        err = self.get_argument("err", "") == "1"

        q_low = q.lower()
        proposals = store.list_proposals(tab) if tab in ("pending", "approved", "rejected") else []
        filtered_proposals = [
            p
            for p in proposals
            if (action == "all" or p["actionType"] == action)
            and (
                not q_low
                or q_low
                in " ".join(
                    [
                        p["title"],
                        p["subtitle"],
                        p["categoryLabel"],
                        p["targetAccountId"] or "",
                    ]
                ).lower()
            )
        ]

        selected = None
        if filtered_proposals:
            if selected_id.isdigit():
                selected = next((p for p in filtered_proposals if p["id"] == int(selected_id)), None)
            if selected is None:
                selected = filtered_proposals[0]

        clean_rows = store.list_matched_clean()
        filtered_clean = [
            r
            for r in clean_rows
            if not q_low
            or q_low
            in " ".join(
                [
                    r["websiteCommunity"]["name"],
                    r["crmAccount"]["name"],
                    r["crmAccount"]["account_id"],
                    r["websiteCommunity"]["city"],
                ]
            ).lower()
        ]

        runs = store.list_runs(20)
        self.set_header("Cache-Control", "no-store")
        self.render(
            "review.html",
            tab=tab,
            q=q,
            action=action,
            msg=msg,
            err=err,
            counts=store.get_counts(),
            runs=runs,
            last_run=runs[0] if runs else None,
            filtered_proposals=filtered_proposals,
            selected=selected,
            pretty_ops=json.dumps(selected["operations"], indent=2) if selected else "",
            default_note=_default_note(selected),
            filtered_clean=filtered_clean,
            action_options=ACTION_OPTIONS,
            badge_class=_badge_class,
            format_ts=_format_ts,
            crm_browser_base=self.application.settings["crm_browser_base"],
        )


class _SyncHandler(tornado.web.RequestHandler):
    async def post(self) -> None:
        try:
            run = await asyncio.to_thread(
                run_sync_pipeline,
                bellhaven_base_url=self.application.settings["config"].bellhaven_base_url,
                crm=self.application.settings["crm"],
                store=self.application.settings["store"],
            )
            msg = (
                f"Sync #{run['id']} complete: {run['proposalsCreated']} new, "
                f"{run['proposalsSkippedDecided']} decided skipped, {run['matchedCleanCount']} matched clean."
            )
            self.redirect("/?" + urlencode({"tab": "pending", "msg": msg}), status=303)
        except Exception as exc:
            self.redirect("/?" + urlencode({"tab": "pending", "msg": str(exc), "err": "1"}), status=303)


class _DecisionHandler(tornado.web.RequestHandler):
    async def post(self, proposal_id_str: str, action: str) -> None:
        store: ReviewStore = self.application.settings["store"]
        proposal_id = int(proposal_id_str)
        try:
            existing = store.get_proposal(proposal_id)
            if not existing:
                raise ValueError(f"Proposal #{proposal_id} not found.")

            note = self.get_body_argument("note", "").strip() or None
            status = self.get_body_argument("status", "").strip() or None
            reviewer_note = self.get_body_argument("reviewerNote", "").strip() or None

            if action == "reject":
                if existing["status"] != "pending":
                    raise ValueError(f"Proposal #{proposal_id} is already {existing['status']}.")
                store.mark_rejected(proposal_id, reviewer_note)
                msg = f"Rejected proposal #{proposal_id}. Future sync runs will skip it."
                redirect_tab = "pending"
            elif action == "revert":
                summary, cleaned_ops = await asyncio.to_thread(
                    revert_proposal_in_crm, existing, self.application.settings["crm"]
                )
                store.mark_reverted(proposal_id, summary, cleaned_ops)
                msg = summary
                redirect_tab = "approved"
            else:
                summary, updated_ops = await asyncio.to_thread(
                    apply_proposal_to_crm,
                    existing,
                    self.application.settings["crm"],
                    {"note": note, "status": status},
                )
                store.mark_approved(proposal_id, summary, reviewer_note, updated_ops)
                msg = summary
                redirect_tab = "pending"

            self.redirect("/?" + urlencode({"tab": redirect_tab, "msg": msg}), status=303)
        except Exception as exc:
            err_tab = "approved" if action == "revert" else "pending"
            self.redirect(
                "/?" + urlencode({"tab": err_tab, "id": proposal_id, "msg": str(exc), "err": "1"}),
                status=303,
            )


def make_tornado_app(*, config: AppConfig, crm: CrmClient | None, store: ReviewStore) -> tornado.web.Application:
    return tornado.web.Application(
        [
            (r"/", _ReviewHandler),
            (r"/sync", _SyncHandler),
            (r"/proposals/(\d+)/(approve|reject|revert)", _DecisionHandler),
        ],
        template_path=str(TEMPLATE_DIR),
        config=config,
        crm=crm,
        store=store,
        crm_browser_base=f"{config.bellhaven_base_url}/crm/{config.crm_api_token}/accounts",
    )


def main(argv: list[str] | None = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    command = args[0] if args else "serve"
    config = load_config()
    crm = HttpCrmClient(config.crm_api_base, config.crm_api_token)
    store = ReviewStore(config.db_path)

    try:
        if command == "sync":
            run = run_sync_pipeline(bellhaven_base_url=config.bellhaven_base_url, crm=crm, store=store)
            print(json.dumps({"run": run, "counts": store.get_counts()}, indent=2))
            return 0
        if command == "serve":
            make_tornado_app(config=config, crm=crm, store=store).listen(config.port, address="localhost")
            print(f"Bellhaven CRM Review Workbench running at http://localhost:{config.port}", flush=True)
            print(f"SQLite store: {config.db_path}", flush=True)
            try:
                tornado.ioloop.IOLoop.current().start()
            except KeyboardInterrupt:
                pass
            return 0
        print(f'Unknown command "{command}". Use "sync" or "serve".', file=sys.stderr)
        return 1
    finally:
        store.close()


if __name__ == "__main__":
    raise SystemExit(main())
