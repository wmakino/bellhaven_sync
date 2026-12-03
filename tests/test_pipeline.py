import asyncio
import copy
from datetime import datetime, timezone
import threading
from typing import Any
import unittest
import httpx
import tornado.httpserver

from bellhaven_sync.app import (
    apply_proposal_to_crm,
    make_tornado_app,
    revert_proposal_in_crm,
    run_sync_pipeline,
)
from bellhaven_sync.crm import AppConfig, CrmAccount, CrmContact
from bellhaven_sync.matcher import run_match_engine
from bellhaven_sync.scraper import WebsiteCommunity, scrape_bellhaven_communities
from bellhaven_sync.store import ReviewStore


class FakeCrmClient:
    def __init__(
        self,
        accounts: list[CrmAccount],
        contacts: list[CrmContact] | None = None,
    ) -> None:
        self.accounts = copy.deepcopy(accounts)
        self.contacts = copy.deepcopy(contacts or [])
        self._seq = 1

    def _parent_name(self, parent_id: str) -> str:
        parent = next(
            (a for a in self.accounts if a.account_id == parent_id), None
        )
        return parent.name if parent else ""

    def list_accounts(self) -> list[CrmAccount]:
        return copy.deepcopy(self.accounts)

    def list_contacts(self) -> list[CrmContact]:
        return copy.deepcopy(self.contacts)

    def get_account(self, account_id: str) -> CrmAccount:
        for acct in self.accounts:
            if acct.account_id == account_id:
                return copy.deepcopy(acct)
        raise KeyError(f"Not found: {account_id}")

    def create_account(self, payload: dict[str, Any]) -> CrmAccount:
        created = CrmAccount(
            account_id=f"001NEWACCOUNT0000{self._seq}",
            name=payload["name"],
            parent_id=payload["parent_id"],
            parent_name=self._parent_name(payload["parent_id"]),
            billing_street=payload["billing_street"],
            billing_city=payload["billing_city"],
            billing_state=payload["billing_state"],
            billing_zip=payload["billing_zip"],
            care_type=payload["care_type"],
            status=payload["status"],
            phone=payload["phone"],
            lifetime_revenue=0,
            outstanding_ar=0,
            note=payload.get("note", ""),
            created_by_candidate=True,
            updated_at=datetime.now(timezone.utc).isoformat(),
        )
        self._seq += 1
        self.accounts.append(created)
        return copy.deepcopy(created)

    def update_account(
        self, account_id: str, payload: dict[str, Any]
    ) -> CrmAccount:
        for acct in self.accounts:
            if acct.account_id == account_id:
                for key, val in payload.items():
                    setattr(acct, key, val)
                if "parent_id" in payload:
                    acct.parent_name = self._parent_name(payload["parent_id"])
                acct.updated_at = datetime.now(timezone.utc).isoformat()
                return copy.deepcopy(acct)
        raise KeyError(f"Not found: {account_id}")


BH_PARENT = CrmAccount(
    account_id="001BHPARENT0000001",
    name="Bellhaven Senior Living (Parent Account)",
    parent_id="",
    parent_name="",
    billing_street="",
    billing_city="",
    billing_state="",
    billing_zip="",
    care_type="",
    status="Active",
    phone="(260) 328-5930",
    lifetime_revenue=0,
    outstanding_ar=0,
)

CEDAR_PARENT = CrmAccount(
    account_id="001CEDAR0000000002",
    name="Cedar Trail Communities (Parent Account)",
    parent_id="",
    parent_name="",
    billing_street="",
    billing_city="",
    billing_state="",
    billing_zip="",
    care_type="",
    status="Active",
    phone="(517) 353-4488",
    lifetime_revenue=0,
    outstanding_ar=0,
)

MILLSTONE_PARENT = CrmAccount(
    account_id="001MILLSTONE000003",
    name="Millstone Health Partners (Parent Account)",
    parent_id="",
    parent_name="",
    billing_street="",
    billing_city="",
    billing_state="",
    billing_zip="",
    care_type="",
    status="Active",
    phone="(517) 908-5310",
    lifetime_revenue=0,
    outstanding_ar=0,
)


def make_community(**overrides: Any) -> WebsiteCommunity:
    defaults: dict[str, Any] = {
        "slug": "/communities/bellhaven-of-test",
        "url": "https://example.test/communities/bellhaven-of-test",
        "name": "Bellhaven of Test",
        "street": "100 Main St",
        "city": "Columbus",
        "state": "OH",
        "zip": "43215",
        "care_offerings": ["Short-Term Rehabilitation & Nursing"],
        "primary_care_type": "Skilled Nursing",
        "administrator": "Jane Doe",
        "phone": "(614) 555-0100",
        "discovered_from": ["/communities"],
    }
    defaults.update(overrides)
    return WebsiteCommunity(**defaults)


def make_account(**overrides: Any) -> CrmAccount:
    defaults: dict[str, Any] = {
        "account_id": "001ACCT00000000001",
        "name": "Bellhaven of Test",
        "parent_id": BH_PARENT.account_id,
        "parent_name": BH_PARENT.name,
        "billing_street": "100 Main St",
        "billing_city": "Columbus",
        "billing_state": "OH",
        "billing_zip": "43215",
        "care_type": "Skilled Nursing",
        "status": "Active",
        "phone": "(614) 555-0100",
        "lifetime_revenue": 0,
        "outstanding_ar": 0,
    }
    defaults.update(overrides)
    return CrmAccount(**defaults)


def make_community_html(
    name: str,
    street: str,
    city_state_zip: str,
    offerings: list[str],
    administrator: str,
    phone: str,
) -> str:
    badges = "".join(f'<span class="badge">{item}</span>' for item in offerings)
    return (
        f"<h1>{name}</h1>"
        '<dl class="detail">'
        f"<dt>Address</dt><dd>{street}<br>{city_state_zip}</dd>"
        f"<dt>Care Offerings</dt><dd>{badges}</dd>"
        f"<dt>Administrator</dt><dd>{administrator}</dd>"
        f"<dt>Phone</dt><dd>{phone}</dd>"
        "</dl>"
    )


class PipelineTests(unittest.TestCase):
    def test_scraper_discovers_paginated_and_homepage_links(self) -> None:
        pages = {
            "https://example.test/": '<a href="/communities/bellhaven-meadows-of-findlay">Findlay</a>',
            "https://example.test/about": "<p>About us</p>",
            "https://example.test/communities": (
                '<a href="/communities/bellhaven-of-maplewood">Maplewood</a>'
                '<div class="pager"><a href="/communities?page=2">Next &rarr;</a></div>'
            ),
            "https://example.test/communities?page=2": '<a href="/communities/bellhaven-of-wooster">Wooster</a>',
            "https://example.test/communities/bellhaven-meadows-of-findlay": make_community_html(
                "Bellhaven Meadows of Findlay",
                "1800 N Blanchard St",
                "Findlay, OH 45840",
                ["Assisted Living", "Memory Support"],
                "Sam Pruitt",
                "(231) 533-2969",
            ),
            "https://example.test/communities/bellhaven-of-maplewood": make_community_html(
                "Bellhaven of Maplewood",
                "210 Orchard Lane",
                "Maplewood, OH 44280",
                ["Assisted Living"],
                "Nadia Duval",
                "(614) 250-9447",
            ),
            "https://example.test/communities/bellhaven-of-wooster": make_community_html(
                "Bellhaven of Wooster",
                "2301 Cleveland Road",
                "Wooster, OH 44691",
                ["Short-Term Rehabilitation &amp; Nursing"],
                "Lorna Sorensen",
                "(517) 712-7557",
            ),
        }

        results = scrape_bellhaven_communities(
            "https://example.test", fetcher=lambda u: pages[u]
        )
        self.assertEqual(len(results), 3)
        findlay = next(r for r in results if r.city == "Findlay")
        self.assertEqual(findlay.discovered_from, ["/"])
        self.assertEqual(findlay.primary_care_type, "Assisted Living")
        self.assertEqual(
            findlay.care_offerings, ["Assisted Living", "Memory Support"]
        )

    def test_chow_sop_preserves_old_account_with_revenue_and_ar(self) -> None:
        old_tiffin = make_account(
            account_id="001TIFFINOLD000001",
            name="Bellhaven of Tiffin",
            parent_id=CEDAR_PARENT.account_id,
            parent_name=CEDAR_PARENT.name,
            billing_street="45 St Lawrence Dr",
            billing_city="Tiffin",
            billing_state="OH",
            billing_zip="44883",
            lifetime_revenue=84000,
            outstanding_ar=12400,
        )
        crm = FakeCrmClient([BH_PARENT, CEDAR_PARENT, old_tiffin])
        store = ReviewStore(":memory:")
        self.addCleanup(store.close)

        def fetcher(url: str) -> str:
            if url.endswith("/communities/bellhaven-of-tiffin"):
                return make_community_html(
                    "Bellhaven of Tiffin",
                    "45 St Lawrence Dr",
                    "Tiffin, OH 44883",
                    ["Short-Term Rehabilitation &amp; Nursing"],
                    "Walt Osei",
                    "(260) 589-2589",
                )
            if url.endswith("/communities"):
                return '<a href="/communities/bellhaven-of-tiffin">Tiffin</a>'
            return ""

        run = run_sync_pipeline(
            bellhaven_base_url="https://example.test",
            crm=crm,
            store=store,
            fetcher=fetcher,
        )
        self.assertEqual(run["proposalsCreated"], 1)
        pending = store.list_proposals("pending")
        self.assertEqual(len(pending), 1)
        self.assertEqual(pending[0]["actionType"], "chow_create_and_link")
        self.assertEqual(len(crm.accounts), 3)

        summary, ops = apply_proposal_to_crm(pending[0], crm)
        store.mark_approved(pending[0]["id"], summary, "Verified AR hold", ops)

        self.assertEqual(len(crm.accounts), 4)
        old_after = crm.get_account(old_tiffin.account_id)
        self.assertEqual(old_after.parent_id, CEDAR_PARENT.account_id)
        self.assertTrue(
            old_after.chow_current_account.startswith("001NEWACCOUNT")
        )
        new_acct = crm.get_account(old_after.chow_current_account)
        self.assertEqual(new_acct.parent_id, BH_PARENT.account_id)
        self.assertEqual(new_acct.name, "Bellhaven of Tiffin")

        # Revert CHOW write: clears chow_current_account on old account and marks created Inactive.
        approved_prop = store.get_proposal(pending[0]["id"])
        rev_summary, cleaned_ops = revert_proposal_in_crm(approved_prop, crm)
        store.mark_reverted(approved_prop["id"], rev_summary, cleaned_ops)
        old_reverted = crm.get_account(old_tiffin.account_id)
        self.assertEqual(old_reverted.chow_current_account, "")
        self.assertEqual(crm.get_account(new_acct.account_id).status, "Inactive")
        self.assertEqual(store.get_counts()["pending"], 1)

        # Subsequent sync ignores the reverted Inactive copy and keeps CHOW proposal clean.
        run2 = run_sync_pipeline(
            bellhaven_base_url="https://example.test",
            crm=crm,
            store=store,
            fetcher=fetcher,
        )
        self.assertEqual(run2["proposalsCreated"], 0)
        self.assertEqual(run2["proposalsSkippedPending"], 1)

    def test_chow_sop_reparents_directly_when_ar_is_zero(self) -> None:
        web = make_community(
            slug="/communities/bellhaven-crossings-of-lima",
            name="Bellhaven Crossings of Lima",
            street="3115 N Cole St",
            city="Lima",
            state="OH",
            zip="45801",
            care_offerings=["Assisted Living"],
            primary_care_type="Assisted Living",
            phone="(231) 539-3617",
        )
        lima = make_account(
            account_id="001LIMA00000000001",
            name="Bellhaven Crossings of Lima",
            parent_id=CEDAR_PARENT.account_id,
            parent_name=CEDAR_PARENT.name,
            billing_street="3115 N Cole St",
            billing_city="Lima",
            billing_state="OH",
            billing_zip="45801",
            care_type="Assisted Living",
            phone="(734) 872-9575",
            lifetime_revenue=47000,
            outstanding_ar=0,
        )
        result = run_match_engine([web], [BH_PARENT, CEDAR_PARENT, lima], [])
        self.assertEqual(len(result.proposals), 1)
        self.assertEqual(result.proposals[0].action_type, "update_account")
        self.assertEqual(
            result.proposals[0].operations["patchAccount"]["changes"]["parent_id"],
            BH_PARENT.account_id,
        )

    def test_false_positive_decoy_in_other_state_is_excluded(self) -> None:
        amberly_oh = make_community(
            slug="/communities/amberly-manor",
            name="Amberly Manor",
            street="4390 Darrow Rd",
            city="Hudson",
            state="OH",
            zip="44236",
            care_offerings=["Assisted Living"],
            primary_care_type="Assisted Living",
            phone="(330) 228-4392",
        )
        amberly_co = make_account(
            account_id="001COAMBERLY000001",
            name="Amberly Manor",
            parent_id=CEDAR_PARENT.account_id,
            parent_name=CEDAR_PARENT.name,
            billing_street="918 S Nevada Ave",
            billing_city="Colorado Springs",
            billing_state="CO",
            billing_zip="80903",
            care_type="Assisted Living",
        )
        result = run_match_engine(
            [amberly_oh], [BH_PARENT, CEDAR_PARENT, amberly_co], []
        )
        self.assertEqual(len(result.proposals), 1)
        self.assertEqual(result.proposals[0].action_type, "create_account")
        decoys = result.proposals[0].evidence["rejectedDecoys"]
        self.assertEqual(len(decoys), 1)
        self.assertEqual(decoys[0]["accountId"], amberly_co.account_id)

    def test_multi_duplicate_cluster_picks_survivor_and_marks_loser(self) -> None:
        monroe = make_community(
            slug="/communities/bellhaven-gardens-of-monroe",
            name="Bellhaven Gardens of Monroe",
            street="750 Stewart Rd",
            city="Monroe",
            state="MI",
            zip="48162",
            care_offerings=["Assisted Living"],
            primary_care_type="Assisted Living",
            phone="(814) 412-2218",
        )
        survivor = make_account(
            account_id="001MONROE_BH",
            name="Bellhaven Gardens of Monroe",
            parent_id=BH_PARENT.account_id,
            parent_name=BH_PARENT.name,
            billing_street="750 Stewart Rd",
            billing_city="Monroe",
            billing_state="MI",
            billing_zip="48162",
            care_type="Assisted Living",
            phone="(814) 412-2218",
        )
        loser = make_account(
            account_id="001MONROE_CEDAR",
            name="Cedar Trail of Monroe",
            parent_id=CEDAR_PARENT.account_id,
            parent_name=CEDAR_PARENT.name,
            billing_street="750 Stewart Road",
            billing_city="Monroe",
            billing_state="MI",
            billing_zip="48162",
            care_type="Assisted Living",
            phone="(216) 748-7799",
        )
        result = run_match_engine(
            [monroe], [BH_PARENT, CEDAR_PARENT, survivor, loser], []
        )
        self.assertEqual(len(result.matched_clean), 1)
        self.assertEqual(len(result.proposals), 1)
        self.assertEqual(result.proposals[0].action_type, "mark_duplicate")
        changes = result.proposals[0].operations["patchAccount"]["changes"]
        self.assertEqual(changes["duplicate_of_account"], survivor.account_id)
        self.assertEqual(changes["status"], "Inactive")

    def test_outbound_chow_and_departed_bellhaven_accounts(self) -> None:
        sandusky_old = make_account(
            account_id="001SANDUSKY_BH",
            name="Bellhaven of Sandusky",
            parent_id=BH_PARENT.account_id,
            parent_name=BH_PARENT.name,
            billing_street="2715 Columbus Ave",
            billing_city="Sandusky",
            billing_state="OH",
            billing_zip="44870",
            lifetime_revenue=130000,
            outstanding_ar=5200,
        )
        sandusky_ms = make_account(
            account_id="001SANDUSKY_MS",
            name="Millstone Care of Sandusky",
            parent_id=MILLSTONE_PARENT.account_id,
            parent_name=MILLSTONE_PARENT.name,
            billing_street="2715 Columbus Ave",
            billing_city="Sandusky",
            billing_state="OH",
            billing_zip="44870",
        )
        coldwater = make_account(
            account_id="001COLDWATER",
            name="Bellhaven of Coldwater",
            parent_id=BH_PARENT.account_id,
            parent_name=BH_PARENT.name,
            billing_street="90 N Michigan Ave",
            billing_city="Coldwater",
            billing_state="MI",
            billing_zip="49036",
        )
        result = run_match_engine(
            [],
            [BH_PARENT, MILLSTONE_PARENT, sandusky_old, sandusky_ms, coldwater],
            [],
        )
        chow = next(
            p
            for p in result.proposals
            if p.target_account_id == sandusky_old.account_id
        )
        self.assertEqual(chow.action_type, "chow_link_existing")
        self.assertEqual(
            chow.operations["patchAccount"]["changes"]["chow_current_account"],
            sandusky_ms.account_id,
        )

        departed = next(
            p
            for p in result.proposals
            if p.target_account_id == coldwater.account_id
        )
        self.assertEqual(departed.action_type, "departed_review")
        self.assertEqual(
            departed.operations["patchAccount"]["changes"]["status"],
            "Needs Review",
        )

    def test_daily_rerun_idempotency_never_reproposes_rejected_items(
        self,
    ) -> None:
        coldwater = make_account(
            account_id="001COLDWATER",
            name="Bellhaven of Coldwater",
            parent_id=BH_PARENT.account_id,
            parent_name=BH_PARENT.name,
            billing_street="90 N Michigan Ave",
            billing_city="Coldwater",
            billing_state="MI",
            billing_zip="49036",
        )
        crm = FakeCrmClient([BH_PARENT, coldwater])
        store = ReviewStore(":memory:")
        self.addCleanup(store.close)

        run1 = run_sync_pipeline(
            bellhaven_base_url="https://example.test",
            crm=crm,
            store=store,
            fetcher=lambda _u: "",
            today_iso_date="2026-12-02",
        )
        self.assertEqual(run1["proposalsCreated"], 1)
        p = store.list_proposals("pending")[0]
        store.mark_rejected(p["id"], "Confirmed temporarily offline")

        run2 = run_sync_pipeline(
            bellhaven_base_url="https://example.test",
            crm=crm,
            store=store,
            fetcher=lambda _u: "",
            today_iso_date="2026-12-03",
        )
        self.assertEqual(run2["proposalsCreated"], 0)
        self.assertEqual(run2["proposalsSkippedDecided"], 1)
        self.assertEqual(len(store.list_proposals("pending")), 0)
        self.assertEqual(len(store.list_proposals("rejected")), 1)


class WebUiTests(unittest.TestCase):
    def test_renders_queue_and_handles_reject_post(self) -> None:
        crm = FakeCrmClient(
            [
                BH_PARENT,
                make_account(
                    account_id="001COLDWATER",
                    name="Bellhaven of Coldwater",
                    billing_street="90 N Michigan Ave",
                    billing_city="Coldwater",
                    billing_state="MI",
                    billing_zip="49036",
                ),
            ]
        )
        store = ReviewStore(":memory:")
        self.addCleanup(store.close)
        run_sync_pipeline(
            bellhaven_base_url="https://example.test",
            crm=crm,
            store=store,
            fetcher=lambda _u: "",
        )
        cfg = AppConfig(
            crm_api_base="https://example.test/api/v1",
            crm_api_token="tok",
            bellhaven_base_url="https://example.test",
            port=0,
            db_path=":memory:",
        )
        app = make_tornado_app(config=cfg, crm=crm, store=store)

        ready = threading.Event()
        holder: dict[str, Any] = {}

        def run_server() -> None:
            loop = asyncio.SelectorEventLoop()
            asyncio.set_event_loop(loop)
            server = tornado.httpserver.HTTPServer(app)
            server.listen(0, address="127.0.0.1")
            port = next(iter(server._sockets.values())).getsockname()[1]
            holder["loop"] = loop
            holder["server"] = server
            holder["port"] = port
            ready.set()
            try:
                loop.run_forever()
            finally:
                server.stop()
                loop.run_until_complete(server.close_all_connections())
                loop.close()

        t = threading.Thread(target=run_server, daemon=True)
        t.start()
        self.assertTrue(ready.wait(timeout=5))

        def stop_server() -> None:
            holder["loop"].call_soon_threadsafe(holder["loop"].stop)
            t.join(timeout=2)

        self.addCleanup(stop_server)
        base = f"http://127.0.0.1:{holder['port']}"

        with httpx.Client(base_url=base, follow_redirects=False) as client:
            runs_resp = client.get("/?tab=runs")
            self.assertEqual(runs_resp.status_code, 200)
            self.assertNotRegex(runs_resp.text, r"\d{4}-\d{2}-\d{2}T\d{2}:")

            resp = client.get("/")
            self.assertEqual(resp.status_code, 200)
            self.assertIn("Bellhaven of Coldwater", resp.text)
            self.assertIn("Pending Review (1)", resp.text)

            pid = store.list_proposals("pending")[0]["id"]
            approve_resp = client.post(
                f"/proposals/{pid}/approve",
                data={"status": "Needs Review", "note": "Check Coldwater"},
            )
            self.assertEqual(approve_resp.status_code, 303)
            self.assertEqual(crm.get_account("001COLDWATER").status, "Needs Review")

            revert_resp = client.post(f"/proposals/{pid}/revert")
            self.assertEqual(revert_resp.status_code, 303)
            self.assertEqual(crm.get_account("001COLDWATER").status, "Active")
            self.assertEqual(store.get_counts()["pending"], 1)

            post_resp = client.post(
                f"/proposals/{pid}/reject",
                data={"reviewerNote": "Test reject"},
            )
            self.assertEqual(post_resp.status_code, 303)
            self.assertEqual(store.get_counts()["rejected"], 1)


if __name__ == "__main__":
    unittest.main()
