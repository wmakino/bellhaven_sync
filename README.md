# Bellhaven CRM Sync & Review Workbench

Daily Python reconciliation pipeline and human-in-the-loop review app keeping **Meridian CRM** aligned with **Bellhaven Senior Living**'s live community directory.

## Structure (`bellhaven_sync/`)

- **`scraper.py`** — Crawls `/`, `/about`, and paginated `/communities?page=N` (capturing homepage-only communities like *Bellhaven Meadows of Findlay*) plus street/name/phone/care-type normalization.
- **`crm.py`** — Configuration loader (`.env`) and paginated Meridian CRM API client (`HttpCrmClient`).
- **`matcher.py`** — Identity-anchored matching, decoy exclusion, duplicate clustering, departed-account checks, and **CHOW Billing SOP** enforcement (`lifetime_revenue > 0 and outstanding_ar > 0` preserves the old account and links `chow_current_account`; otherwise re-parents directly).
- **`store.py`** — SQLite-backed (`sqlite3`) proposal queue and run log keyed by a date-independent SHA-256 `dedupeKey`.
- **`app.py` & `templates/review.html`** — Sync pipeline runner, approval-gated CRM executor, server-rendered Tornado HTML Review Workbench (`http://localhost:8787`, zero client-side JS), and CLI (`python -m bellhaven_sync sync|serve`).

## Quickstart

1. Install dependencies (Python 3.11+):
   ```bash
   pip install -r requirements.txt
   ```
2. Configure `.env`:
   ```bash
   cp .env.example .env
   # Set CRM_API_TOKEN in .env
   ```
3. Run the read-only sync pipeline to populate `data/sync.db`:
   ```bash
   python -m bellhaven_sync sync
   ```
4. Launch the Review Workbench UI:
   ```bash
   python -m bellhaven_sync serve
   ```
   Open [http://localhost:8787](http://localhost:8787) to review evidence, approve/reject proposals, and verify changes in Meridian CRM.

## Tests & Daily Schedule

```bash
python -m unittest discover -s tests -v
```

- **GitHub Actions:** [`.github/workflows/daily-sync.yml`](.github/workflows/daily-sync.yml) runs `python -m bellhaven_sync sync` daily at `06:00 UTC` with SQLite cache persistence.
- **Cron alternative:**
  ```cron
  0 6 * * * cd /opt/bellhaven-crm-sync && /usr/bin/python3 -m bellhaven_sync sync >> /var/log/bellhaven-sync.log 2>&1
  ```
