# collect_fire — WeChat peer-account title + visible read-count collection

Project Agent Skill: `.agents/skills/collect-fire/SKILL.md`.

Scope is limited to peer WeChat Official Accounts relevant to materials science, chemistry, batteries/energy, catalysis, crystallization, microscopy, XRD/PDF, and computational research. Core modeling fields are **title** and **views**.

## Verified capabilities

- Playwright + installed Edge: public Sogou Weixin searches and article-card extraction in a normal browser session.
- Public album collection with scroll-to-stable loading.
- 140-account curated seed list in `data/accounts.csv`.
- Local acceptance on 2026-12-18: 401 unique articles from 8 keywords; DFT茶水间 album 108/108; 芯的未来 album 10/10; 11/11 tests passed.
- Windows UI Automation: a user-operated Weixin in-app article-browser window exposed visible article title/read counters for two public articles (4 and 65). A batch UIA collector is the next implementation task.

## Important limitations

- Headless Sogou search may trigger CAPTCHA; stop, do not bypass.
- Full account history pages may require the WeChat client; public albums are partial sources, not complete history.
- Anonymous Edge HAR did not expose `appmsgstat.read_num` in six public article opens. HAR parsing is diagnostic only.
- UIA reads only the visible article browser pane. It is not a raw backend metric and does not expose the article URL in the current test. Exact title matching is required.
- The local UIA reader must not inspect WeChat chats/main window or export credentials.
- No paid APIs, proxies, root certificates, login automation, or private request replay.

## Quick start

```powershell
py -m pip install -r requirements.txt
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search --query "材料科学" --query "电化学" --pages 1 --out data/articles.csv
```

See `.agents/skills/collect-fire/USAGE.md` and `.agents/tasks/uia-read-count-collector.md`.

## Training-data collection system (`collectfire/`)

Local SQLite pipeline that keeps public article metadata and append-only metric
observations. Real data stays in gitignored `data/`; only code, tests and the
sanitized report are committed.

```powershell
# schema + CSV export
py .agents/skills/collect-fire/scripts/collectfire_cli.py init-db
py .agents/skills/collect-fire/scripts/collectfire_cli.py export-csv --out-dir data/export

# public discovery (normal headed Edge session; stops on CAPTCHA)
py .agents/skills/collect-fire/scripts/collectfire_cli.py discover `
  --query "电化学" --out data/discovery.csv

# ingest discovered rows (content fetch respects WeChat gates)
py .agents/skills/collect-fire/scripts/collectfire_cli.py ingest --csv data/discovery.csv

# Weixin in-app browser read counts (manual open required; UIA only)
py .agents/skills/collect-fire/scripts/collectfire_cli.py uia-windows
py .agents/skills/collect-fire/scripts/collectfire_cli.py uia-read --hwnd <HWND> --title "<exact title>"

# Automated profile collection: magnifier -> account search -> 公众号 profile -> 文章 tab
py .agents/skills/collect-fire/scripts/collectfire_cli.py profile-collect `
  --hwnd <HWND> --account "成核生长" --max-scrolls 6

# real benchmark (per-article timings, percentiles, 100/500 projections)
py .agents/skills/collect-fire/scripts/collectfire_cli.py benchmark `
  --csv data/discovery.csv --limit 20 --discovery-per-article 5.1
```

Design rules: `metrics` is append-only; a metric that is not visible is stored
as NULL with `availability_status=not_visible` (never 0); `10万+` is stored as
`censored`; CAPTCHA/login gates are reported as `blocked` and never bypassed.
The 2026-12-18 acceptance is in `reports/acceptance_20261218.json`.
