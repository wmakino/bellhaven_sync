from datetime import datetime, timezone
import json
from pathlib import Path
import sqlite3
from typing import Any

from .matcher import ProposalDraft


class ReviewStore:
    def __init__(self, db_path: str) -> None:
        if db_path != ":memory:":
            Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode = WAL;")
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS sync_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                started_at TEXT NOT NULL,
                finished_at TEXT NOT NULL,
                scraped_count INTEGER NOT NULL,
                crm_account_count INTEGER NOT NULL,
                crm_contact_count INTEGER NOT NULL,
                matched_clean_count INTEGER NOT NULL,
                proposals_created INTEGER NOT NULL,
                proposals_skipped_decided INTEGER NOT NULL,
                proposals_skipped_pending INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS proposals (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                dedupe_key TEXT NOT NULL UNIQUE,
                run_id INTEGER NOT NULL,
                action_type TEXT NOT NULL,
                category_label TEXT NOT NULL,
                title TEXT NOT NULL,
                subtitle TEXT NOT NULL,
                severity TEXT NOT NULL,
                target_account_id TEXT,
                website_slug TEXT,
                operations_json TEXT NOT NULL,
                evidence_json TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                reviewer_note TEXT,
                created_at TEXT NOT NULL,
                decided_at TEXT,
                applied_result TEXT
            );
            CREATE TABLE IF NOT EXISTS latest_matched_clean (
                website_slug TEXT PRIMARY KEY,
                payload_json TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            """
        )
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    @staticmethod
    def _row_to_proposal(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "dedupeKey": row["dedupe_key"],
            "runId": row["run_id"],
            "actionType": row["action_type"],
            "categoryLabel": row["category_label"],
            "title": row["title"],
            "subtitle": row["subtitle"],
            "severity": row["severity"],
            "targetAccountId": row["target_account_id"],
            "websiteSlug": row["website_slug"],
            "operations": json.loads(row["operations_json"]),
            "evidence": json.loads(row["evidence_json"]),
            "status": row["status"],
            "reviewerNote": row["reviewer_note"],
            "createdAt": row["created_at"],
            "decidedAt": row["decided_at"],
            "appliedResult": row["applied_result"],
        }

    def _upsert_proposal(
        self, cur: sqlite3.Cursor, p: ProposalDraft, run_id: int, finished_at: str
    ) -> str:
        existing = cur.execute(
            "SELECT id, status FROM proposals WHERE dedupe_key = ?", (p.dedupe_key,)
        ).fetchone()
        if existing:
            if existing["status"] == "pending":
                cur.execute(
                    """
                    UPDATE proposals
                    SET run_id = ?, category_label = ?, title = ?, subtitle = ?,
                        severity = ?, operations_json = ?, evidence_json = ?
                    WHERE id = ?
                    """,
                    (
                        run_id, p.category_label, p.title, p.subtitle,
                        p.severity, json.dumps(p.operations), json.dumps(p.evidence),
                        existing["id"],
                    ),
                )
                return "pending"
            return "decided"

        cur.execute(
            """
            INSERT INTO proposals (
                dedupe_key, run_id, action_type, category_label, title, subtitle,
                severity, target_account_id, website_slug, operations_json,
                evidence_json, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (
                p.dedupe_key, run_id, p.action_type, p.category_label, p.title,
                p.subtitle, p.severity, p.target_account_id, p.website_slug,
                json.dumps(p.operations), json.dumps(p.evidence), finished_at,
            ),
        )
        return "created"

    def record_sync_run(
        self,
        *,
        started_at: str,
        finished_at: str,
        scraped_count: int,
        crm_account_count: int,
        crm_contact_count: int,
        proposals: list[ProposalDraft],
        matched_clean: list[dict[str, Any]],
    ) -> dict[str, Any]:
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO sync_runs (
                started_at, finished_at, scraped_count, crm_account_count,
                crm_contact_count, matched_clean_count, proposals_created,
                proposals_skipped_decided, proposals_skipped_pending
            ) VALUES (?, ?, ?, ?, ?, ?, 0, 0, 0)
            """,
            (started_at, finished_at, scraped_count, crm_account_count, crm_contact_count, len(matched_clean)),
        )
        run_id = int(cur.lastrowid)

        outcomes = {"created": 0, "decided": 0, "pending": 0}
        active_pending: set[str] = set()
        for p in proposals:
            outcome = self._upsert_proposal(cur, p, run_id, finished_at)
            outcomes[outcome] += 1
            if outcome in ("created", "pending"):
                active_pending.add(p.dedupe_key)

        for row in cur.execute("SELECT id, dedupe_key FROM proposals WHERE status = 'pending'").fetchall():
            if row["dedupe_key"] not in active_pending:
                cur.execute("DELETE FROM proposals WHERE id = ?", (row["id"],))

        cur.execute("DELETE FROM latest_matched_clean")
        for rec in matched_clean:
            cur.execute(
                "INSERT INTO latest_matched_clean (website_slug, payload_json, updated_at) VALUES (?, ?, ?)",
                (rec["websiteCommunity"]["slug"], json.dumps(rec), finished_at),
            )

        cur.execute(
            """
            UPDATE sync_runs
            SET proposals_created = ?, proposals_skipped_decided = ?, proposals_skipped_pending = ?
            WHERE id = ?
            """,
            (outcomes["created"], outcomes["decided"], outcomes["pending"], run_id),
        )
        self.conn.commit()
        return {
            "id": run_id,
            "startedAt": started_at,
            "finishedAt": finished_at,
            "scrapedCount": scraped_count,
            "crmAccountCount": crm_account_count,
            "crmContactCount": crm_contact_count,
            "matchedCleanCount": len(matched_clean),
            "proposalsCreated": outcomes["created"],
            "proposalsSkippedDecided": outcomes["decided"],
            "proposalsSkippedPending": outcomes["pending"],
        }

    def list_proposals(self, status: str | None = None) -> list[dict[str, Any]]:
        if status:
            rows = self.conn.execute(
                "SELECT * FROM proposals WHERE status = ? ORDER BY CASE severity WHEN 'high' THEN 0 WHEN 'medium' THEN 1 ELSE 2 END, id ASC",
                (status,),
            ).fetchall()
        else:
            rows = self.conn.execute("SELECT * FROM proposals ORDER BY id DESC").fetchall()
        return [self._row_to_proposal(r) for r in rows]

    def get_proposal(self, proposal_id: int) -> dict[str, Any] | None:
        row = self.conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
        return self._row_to_proposal(row) if row else None

    def mark_approved(
        self,
        proposal_id: int,
        applied_result: str,
        reviewer_note: str | None,
        updated_operations: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        ops_json = json.dumps(updated_operations) if updated_operations is not None else None
        self.conn.execute(
            """
            UPDATE proposals
            SET status = 'approved', reviewer_note = ?, decided_at = ?,
                applied_result = ?, operations_json = COALESCE(?, operations_json)
            WHERE id = ?
            """,
            (reviewer_note, now, applied_result, ops_json, proposal_id),
        )
        self.conn.commit()
        return self.get_proposal(proposal_id)  # type: ignore[return-value]

    def mark_rejected(self, proposal_id: int, reviewer_note: str | None) -> dict[str, Any]:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "UPDATE proposals SET status = 'rejected', reviewer_note = ?, decided_at = ? WHERE id = ?",
            (reviewer_note, now, proposal_id),
        )
        self.conn.commit()
        return self.get_proposal(proposal_id)  # type: ignore[return-value]

    def mark_reverted(
        self, proposal_id: int, revert_summary: str, cleaned_operations: dict[str, Any]
    ) -> dict[str, Any]:
        self.conn.execute(
            """
            UPDATE proposals
            SET status = 'pending', reviewer_note = NULL, decided_at = NULL,
                applied_result = ?, operations_json = ?
            WHERE id = ?
            """,
            (revert_summary, json.dumps(cleaned_operations), proposal_id),
        )
        self.conn.commit()
        return self.get_proposal(proposal_id)  # type: ignore[return-value]

    def list_matched_clean(self) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT payload_json FROM latest_matched_clean ORDER BY website_slug ASC").fetchall()
        return [json.loads(r["payload_json"]) for r in rows]

    def list_runs(self, limit: int = 20) -> list[dict[str, Any]]:
        rows = self.conn.execute("SELECT * FROM sync_runs ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [
            {
                "id": r["id"],
                "startedAt": r["started_at"],
                "finishedAt": r["finished_at"],
                "scrapedCount": r["scraped_count"],
                "crmAccountCount": r["crm_account_count"],
                "crmContactCount": r["crm_contact_count"],
                "matchedCleanCount": r["matched_clean_count"],
                "proposalsCreated": r["proposals_created"],
                "proposalsSkippedDecided": r["proposals_skipped_decided"],
                "proposalsSkippedPending": r["proposals_skipped_pending"],
            }
            for r in rows
        ]

    def get_counts(self) -> dict[str, int]:
        counts = {"pending": 0, "approved": 0, "rejected": 0, "matchedClean": 0}
        for r in self.conn.execute("SELECT status, COUNT(*) AS cnt FROM proposals GROUP BY status").fetchall():
            counts[r["status"]] = int(r["cnt"])
        clean_row = self.conn.execute("SELECT COUNT(*) AS cnt FROM latest_matched_clean").fetchone()
        counts["matchedClean"] = int(clean_row["cnt"]) if clean_row else 0
        return counts
