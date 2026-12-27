# GitHub Activity Automation

A Python-based automation system for tracking genuine coding and learning progress, generating honest daily and weekly Markdown reports, and safely interacting with Git and the GitHub REST API.

> **No fake activity:** This project never generates dummy commits, artificial timestamps, empty commits, or fabricated learning entries.

---

## Implemented Modules (Phases 1–8)

- [config.py](config.py) — Centralized environment loading via `python-dotenv`, input validation, timezone handling (`zoneinfo` + `tzdata`), and secret-redacting logging.
- [automation/progress_tracker.py](automation/progress_tracker.py) — Validated CRUD progress tracker backed by atomic JSON writes to `data/learning_log.json`.
- [automation/daily_report.py](automation/daily_report.py) — Daily Markdown report generator saving to `reports/daily/YYYY-MM-DD.md` with overwrite protection.
- [automation/weekly_summary.py](automation/weekly_summary.py) — Monday–Sunday weekly summary generator saving to `reports/weekly/YYYY-MM-DD_to_YYYY-MM-DD.md` with overwrite protection.
- [automation/git_automation.py](automation/git_automation.py) — Safe `subprocess`-based Git helper (`shell=False`, selective staging, sensitive-file guards, explicit confirmation for remote ops).
- [automation/github_api.py](automation/github_api.py) — Read-only GitHub REST API client with HTTPS Bearer auth, pagination bounds, rate-limit handling, and token redaction.
- [.github/workflows/daily-automation.yml](.github/workflows/daily-automation.yml) — Scheduled daily GitHub Actions workflow.
- [.github/workflows/weekly-summary.yml](.github/workflows/weekly-summary.yml) — Scheduled weekly GitHub Actions workflow.

---

## Requirements & Local Setup (Windows)

- Python 3.12+ (developed and verified on Python 3.14.3)
- Git installed and available in `PATH`

```powershell
Set-Location "C:\Users\mb967\github-activity-automation"
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -r requirements.txt
python -m pytest -v
```

For optional read-only GitHub API queries locally, copy `.env.example` to `.env` (never commit `.env`) and configure `GITHUB_TOKEN` and `GITHUB_REPOSITORY`.

---

## GitHub Actions Workflows

Both workflows run on GitHub-hosted `ubuntu-latest` runners, install dependencies from `requirements.txt`, execute `python -m pytest -v` **before** generating reports, and upload the generated Markdown report as a workflow artifact.

By default, workflows use **read-only permissions (`contents: read`)** and do **not** automatically commit or push generated reports back into the repository.

### Workflows & Schedules

| Workflow | File | UTC Cron | IST Equivalent (`Asia/Kolkata`) | Artifact Name | Retention |
| :--- | :--- | :--- | :--- | :--- | :--- |
| Daily Activity Automation | `.github/workflows/daily-automation.yml` | `20 18 * * *` | Daily at **11:50 PM IST** | `daily-report-YYYY-MM-DD` | 30 days |
| Weekly Summary Automation | `.github/workflows/weekly-summary.yml` | `20 18 * * 0` | Sunday at **11:50 PM IST** | `weekly-summary-YYYY-MM-DD_to_YYYY-MM-DD` | 30 days |

Both workflows set `TIMEZONE: Asia/Kolkata` so default dates match IST rather than the runner's default UTC clock. On Sunday at 23:50 IST, the weekly workflow produces the Monday–Sunday summary ending that Sunday.

### Manual Execution (`workflow_dispatch`)

1. Open your repository on GitHub.
2. Go to the **Actions** tab.
3. Select **Daily Activity Automation** or **Weekly Summary Automation** in the left sidebar.
4. Click **Run workflow**.
5. Optional inputs:
   - **Daily:** `report_date` (`YYYY-MM-DD`, blank = today in IST) and `overwrite` (boolean).
   - **Weekly:** `week_start` (any `YYYY-MM-DD` inside the target Monday–Sunday week, blank = current week in IST) and `overwrite` (boolean).
6. Click **Run workflow** to start the job.

### Finding Generated Artifacts

1. Open the completed workflow run under the **Actions** tab.
2. Scroll to the **Artifacts** section at the bottom of the run summary.
3. Download the zip containing the Markdown report (`reports/daily/YYYY-MM-DD.md` or `reports/weekly/YYYY-MM-DD_to_YYYY-MM-DD.md`).
4. Artifacts are retained for **30 days**.

### Repository Setup

- Push the repository (including `.github/workflows/`, `requirements.txt`, `config.py`, `automation/`, `tests/`, and `data/learning_log.json`) to GitHub on your default branch (`main`).
- Do **not** push `.env`, `.venv/`, or `logs/*.log` (all are ignored by `.gitignore`).
- No extra repository secrets are required for the current artifact-only workflows.

---

## Troubleshooting Workflows

- **Workflow does not appear in the Actions tab:** Ensure both `.yml` files are committed to the repository's default branch (`main`) under `.github/workflows/`.
- **Scheduled run is slightly delayed:** GitHub Actions cron jobs can experience queueing delays during peak UTC periods; use **Run workflow** for immediate testing.
- **Test step fails:** Open the **Run automated test suite** step log in Actions to inspect the failing pytest output; report generation is intentionally blocked when tests fail.
- **Invalid manual date input:** Use strict `YYYY-MM-DD` format (e.g., `2026-12-27`).
- **Report already exists error:** Re-run the manual workflow with `overwrite` enabled if a report for that exact date/week is already tracked in the repository.
- **Artifact upload fails with "no files found":** Confirm the report generator step succeeded and wrote the expected `.md` file under `reports/daily/` or `reports/weekly/`.
