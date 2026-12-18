---
name: collect-fire
description: Collect public WeChat Official Account article titles and visible read counts for a curated set of materials, chemistry, energy, crystallography, microscopy, and research-methods accounts. Use when discovering peer accounts, collecting public article titles, reading visible WeChat in-app-browser article counters through Windows UI Automation, or building a title-to-views dataset. Never use paid APIs or bypass access controls.
---

# collect-fire — peer article title + views collection

## Goal

Build a narrow dataset for public accounts whose readers overlap with **成核生长**. The model's primary fields are `title` and `views`. Account name, publication date, article URL, source, capture timestamp, and matching status are provenance fields needed to deduplicate and compare counts fairly.

Scope: materials science, chemistry, electrochemistry, batteries/energy storage, catalysis, crystallization/nucleation, XRD/PDF, electron microscopy, computational materials, and phase-field simulation. Keep the curated peer allowlist in `data/accounts.csv`.

## Verified collection routes

1. **Article discovery:** Playwright + installed system Edge through the current public Sogou Weixin page `www.sogou.com/iweixin`. The 2026-12-18 local acceptance collected 401 unique article rows from 8 domain queries in a normal user-operated browser session. Headless automation can trigger CAPTCHA; stop on any challenge.
2. **Public collections/albums:** Playwright scrolls public album pages until item count stabilizes. Local acceptance retrieved DFT茶水间 108/108 and 芯的未来 10/10.
3. **Read count:** The proven current path is Windows UI Automation (UIA) reading the **visible article content in the Weixin in-app browser window**. The local acceptance read two public articles as 阅读 4 and 阅读 65 (one also displayed 赞 1). This is a user-visible UI snapshot, not a raw API response. The anonymous Edge `getappmsgext` HAR route returned no `appmsgstat.read_num` in 6 tested public article opens and is not the primary read-count method.

## Hard constraints

- No paid API, paid data, subscription, or credit purchase.
- Use public pages and normal user-operated WeChat browsing only. Respect source terms, rate limits, and access controls.
- Stop when Sogou or WeChat shows CAPTCHA, login gates, or anti-bot restrictions. Never bypass, rotate identities/proxies, spoof clients, replay private endpoints, or automate login.
- UIA must be scoped to the verified Weixin **article browser window** only. Never inspect the WeChat main/chat window, chat list, message content, contacts, notifications, or unrelated windows.
- Do not export, print, upload, commit, or transmit cookies, tokens, authorization headers, browser profiles, HAR files, or other session material.
- Do not install proxy root certificates, TLS interception tools, or alter WeChat/browser security settings.
- Do not infer a count when the UI does not show one. Keep `views` blank and record the reason.
- Do not interpret `10万+` as an exact 100,000. Preserve it as a threshold/censored display value and exclude it from exact-numeric regression unless using a censored-target method.
- Capture only article title and visible counter text needed for this task. Do not persist the full UIA tree or unrelated page text.

## Workflow

### 1. Discover and curate peer accounts

Use domain terms from `examples/target_keywords.txt`. Review candidate accounts and update `data/accounts.csv`. Do not treat every search result as a peer account. The current 140-account allowlist is a seed list that can be refined.

### 2. Collect article titles and URLs

Use the local collector with Playwright and the installed system Edge:

```powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search `
  --query "材料科学" --query "电化学" --query "电池" `
  --pages 1 --out data/articles.csv
```

Use `--whitelist data/accounts.csv` by default; use `--all` only for an intentional discovery pass. The old Requests endpoint `weixin.sogou.com/weixin` is deprecated. The current browser route is `www.sogou.com/iweixin`. The script stops with `BLOCKED` on CAPTCHA/login gates. Do not change browser identity or retry to evade them.

For a public album:

```powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py album `
  --url "<public album URL>" --max-scrolls 40 --out data/album_articles.csv
```

### 3. Capture the visible read count through Weixin UIA

This is the preferred read-count route, based on the 2026-12-18 Windows acceptance.

1. Use the already running, user-authenticated Weixin client. The user must handle login and any security prompt.
2. Navigate to a public article in the Weixin **in-app article browser** using normal UI actions.
3. Locate the exact top-level article-browser window and verify its owning process/window identity. Read only the article content pane within that window.
4. Use Windows UI Automation to obtain visible text nodes. Extract:
   - article title (visible page heading or article window title);
   - visible counter matching `阅读\s*([0-9,]+|10万\+)`;
   - capture timestamp.
5. Wait for page navigation to settle. Require the title and counter to remain stable across at least two consecutive UIA reads. Do not accidentally capture the previous article's stale counter.
6. Match the visible title to the current target CSV row. If it is not an exact unique match, leave the row unmatched; do not guess from sequence alone. If URL is not exposed by UIA, preserve the preselected target URL as provenance only after the visible title confirms the target title.
7. Append only the selected title, counter, capture timestamp, source `wechat_inapp_uia`, and match status to the local CSV.

**Important:** The current client exposed visible title/counter through UIA but did not expose the article URL or raw network response. This is sufficient for title + visible-read-count collection when the title uniquely identifies the queued article. It is not proof of access to hidden backend metrics.

### 4. UIA implementation contract

The local Windows helper should:

- Attach only to the explicitly selected Weixin in-app article-browser window (HWND); verify PID/process name and window title before reading.
- Enumerate only the article content subtree. Never dump all descendant text from the WeChat process or main window.
- Parse visible strings such as `阅读 4`, `阅读 65`, `阅读 1,234`, and `阅读 10万+`. Store numeric values exactly; store `10万+` as a censored display value, not an exact integer.
- Extract title from the visible article heading and require exact match against a unique pending target title. Duplicate or missing title => unmatched.
- Wait until title/counter are stable in at least two polls.
- Avoid taking screenshots or persisting full UI trees unless required for debugging; any debug output must be restricted to selected article-pane controls and redacted.
- Leave the browser window visible and restore/focus only the user-selected article-browser window. Do not touch the WeChat main/chat window.
- Provide a dry-run/read-current-page mode before batch navigation.
- Never send UI text, screenshots, process memory, credentials, or browser state to external services.

### 5. HAR is diagnostic only

The `merge-har` command remains for parsing an already locally captured HAR if the user explicitly has one. Anonymous Edge captures tested on 6 public article opens contained `/mp/getappmsgext` but no `appmsgstat.read_num`. Do not use fixture success as evidence of live read-count access. Do not directly call or replay private endpoints.

### 6. Data quality

- Dedupe article rows and preserve one row per distinct article.
- Read-count rows must include `captured_at`, `view_source`, and `view_status`.
- Compare articles at similar age where possible; retain `publish_time` and capture timestamp so article age can be calculated.
- Keep unavailable counts blank, not zero.
- A page-visible count is an actual observation at capture time, not a permanent count. Re-captures are separate time-series observations, not overwrites.
- Report candidate accounts, discovered articles, unique titles, UIA matched counts, ambiguous/unmatched titles, blocked sources, and output paths.

## Output

Primary modeling pair: `title,views`.

Recommended CSV fields:
`account,title,views,views_display,publish_time,article_url,source,view_source,view_status,captured_at,match_status`.

Keep title and views central. The other fields support identity, provenance, censoring, and time normalization.

## Acceptance

Run the existing offline suite:

```powershell
py -m unittest discover -s tests -v
```

Then verify live:
- Sogou title discovery in a normal browser session (stop on challenge);
- public album scrolling;
- UIA read-count capture for at least 5 public articles in the Weixin in-app browser;
- exact title matching and stable counter reads;
- no main-window/chat content read;
- no HAR, cookies, tokens, or browser-profile data uploaded or committed.

A UIA fixture test is not live evidence. Record actual matched count and failures in GitHub Issue #2.
