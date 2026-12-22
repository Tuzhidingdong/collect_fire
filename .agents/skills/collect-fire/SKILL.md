---
name: collect-fire
description: Collect public WeChat Official Account article cards and visible counters. The verified primary metric-collection route is profile-collect through the WeChat embedded browser window on Windows. Never access chats or bypass CAPTCHAs or login gates.
---

# collect-fire — public account article collection

## Goal

Build a quality dataset from public Official Account article cards. The primary fields are article title and the counters actually visible in the profile card: reads, likes, in-viewing (在看), shares/forwards, and favorites. Account, capture timestamp, source, and availability status preserve provenance and missingness.

Keep the curated peer allowlist in data/accounts.csv. Scope includes materials science, chemistry, electrochemistry, batteries/energy storage, catalysis, crystallization/nucleation, XRD/PDF, electron microscopy, computational materials, and phase-field simulation.

## Current verified collection routes

1. **Primary metric collection — profile-collect (verified).** On Windows with Weixin 4.x, profile-collect is the current verified main path. Starting from the selected WeChat embedded-browser window, it focuses the in-app search field, searches the Official Account name, opens the account entry, switches to the 文章 tab, and scrolls article cards until the visible card count stabilizes. It records the card title and each counter exposed in the accessible card name. This is the batch path; do not make the user open every article one by one.
   
   The current observed UI variants include 成核生长 (js_article_card) and 芯的未来 (article-item / article_item variants). Other accounts may render a different layout and remain best-effort until verified.

2. **Single-article supplement — uia-read.** Use uia-read only to supplement or verify one already-open public article when a card does not provide the required visible detail or an exact-title match is needed. It is not the primary batch collection route.

3. **Diagnostic only — merge-har.** Use merge-har only to inspect a HAR file that the user already captured locally. It is not a collection fallback and must not call or replay private endpoints. Anonymous Edge HARs tested on public article opens did not expose appmsgstat.read_num.

4. **Article discovery and public albums.** Playwright + installed system Edge can discover public article titles/URLs through www.sogou.com/iweixin and scroll public album pages. This is an optional title-discovery/curation route, not a replacement for profile-collect when collecting the visible profile-card counters. Stop on CAPTCHA or login/anti-bot gates.

## Hard boundaries

- **Read only the WeChat embedded article-browser window.** Run profile-collect only with the HWND of the WeChat in-app browser window (WeChatAppEx.exe), selected from the uia-windows output. Do not pass the Weixin.exe main/chat window HWND. The collector traverses only the explicitly supplied window subtree.
- **Never collect chats.** Do not inspect the WeChat main window, chat list, message content, contacts, notifications, moments, or unrelated windows. Do not dump or persist the full UI Automation tree.
- **Never bypass CAPTCHA or login gates.** The user handles normal login/security prompts. If CAPTCHA, a login gate, or an anti-bot restriction appears, stop the run. Do not retry to evade it, automate login, rotate identities/proxies, spoof clients, replay private endpoints, or bypass access controls.
- Use public pages and normal user-operated WeChat browsing only. Respect source terms, rate limits, and access controls.
- Do not export, print, upload, commit, or transmit cookies, tokens, authorization headers, browser profiles, HAR files, or other session material.
- Do not install proxy root certificates, TLS interception tools, or alter browser/WeChat security settings.
- Never infer a counter. Missing values remain NULL with not_visible status; 10万+ remains censored, not the exact integer 100000.
- Persist only article-card fields and the observations needed for the dataset.

## Workflow

### 1. Install

~~~~powershell
py -m pip install -r requirements.txt
~~~~

The uiautomation dependency is installed only on Windows through the platform marker in requirements.txt.

### 2. Select the embedded-browser window

~~~~powershell
py .agents/skills/collect-fire/scripts/collectfire_cli.py uia-windows
~~~~

Choose the row whose process is WeChatAppEx.exe and use its HWND. Do not choose the Weixin.exe main/chat window. If there is no embedded-browser window, stop; do not substitute the main window.

### 3. Run the primary profile collection path

~~~~powershell
py .agents/skills/collect-fire/scripts/collectfire_cli.py profile-collect --hwnd <HWND> --account "成核生长" --max-scrolls 6
~~~~

Use --db to select another SQLite path, or --no-save for a read-only dry run. Example:

~~~~powershell
py .agents/skills/collect-fire/scripts/collectfire_cli.py profile-collect --hwnd <HWND> --account "芯的未来" --max-scrolls 6 --db data/collectfire.sqlite3
~~~~

The command searches the account and collects its 文章 cards automatically. It does not require manually opening each target article. A successful run reports card count, visible numeric views, censored views, UI variant, and any save error. A metric absent from a card stays not_visible with value NULL.

### 4. Supplement one already-open article when needed

~~~~powershell
py .agents/skills/collect-fire/scripts/collectfire_cli.py uia-read --hwnd <HWND> --title "exact article title"
~~~~

Use this only for one-article supplementation. Require an exact unique title match and stable visible values; missing or ambiguous titles remain unmatched.

### 5. HAR diagnostics only

~~~~powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py merge-har --csv data/articles.csv --har captures/local_capture.har --out data/articles_with_views.csv
~~~~

This parses an existing local HAR only. Do not directly call or replay getappmsgext or other private endpoints. HAR output is not evidence that the live route exposes a read count.

### 6. Optional title discovery and album collection

~~~~powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search --query "材料科学" --query "电化学" --query "电池" --pages 1 --out data/articles.csv
~~~~

~~~~powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py album --url "<public album URL>" --max-scrolls 40 --out data/album_articles.csv
~~~~

Use data/accounts.csv as the default peer allowlist. Use --all only for an intentional discovery pass. The legacy Requests endpoint weixin.sogou.com/weixin is deprecated; the current browser route is www.sogou.com/iweixin.

## Data quality

- Keep one article identity and append a new metrics observation for each capture session. Do not overwrite historical observations.
- Retain captured_at, source, match_status, and availability for each metric.
- Store exact numeric counters as integers; keep their original display text where provided.
- Keep 10万+ censored and exclude it from exact-numeric regression unless using an appropriate censored-target method.
- Missing counters are not zero. Use not_visible with value NULL.
- A visible counter is an observation at capture time, not a permanent lifetime total. Compare articles at similar ages where possible.

## Acceptance

Run the offline suite:

~~~~powershell
py -m unittest discover -s tests -v
~~~~

For live acceptance, confirm the selected HWND is WeChatAppEx.exe, then run profile-collect against public accounts with supported layouts. Record article-card count, metrics visible, unmatched/unsupported layouts, and blocked runs in GitHub Issue #2. A fixture test is not live evidence.
