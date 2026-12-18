# Local Agent Task: implement Weixin embedded-browser UIA read-count collector

Repository: `Tuzhidingdong/collect_fire`  
Branch: `feat/collect-fire-agent-skill`  
Base evidence commit: `c5aab355ff6bff66bd22abc33bcf95edaa44a584`

## Objective

Turn the already demonstrated Windows UI Automation method into a repeatable, safe local collector. Two public articles have already been read from the Weixin embedded article-browser window:
- `技术研究 | JHM：废弃锂离子电池的双赢回收策略：优先选择性提锂，进而触发内在催化活性—Yifan Sui` → 阅读 4
- `技术研究丨氟化铵循环实现锂辉石全组分资源化—Chiang` → 阅读 65（赞 1）

The method reads visible UI text only. It does not obtain `appmsgstat.read_num`, the article URL, or any raw HTTP response. Do not revert to HAR/proxy/root-certificate approaches.

## Required design

### A. Safe window scoping

1. Reuse the exact Windows UIA approach from the previous successful local acceptance.
2. Identify the Weixin embedded article-browser top-level window and its HWND/PID/process identity.
3. Require an explicit target window selection/confirmation.
4. Read only the article-content subtree in that selected browser window.
5. Never enumerate or inspect the WeChat main/chat window, message list, contacts, notification pane, or unrelated windows.
6. Do not persist full UIA trees or unrelated strings. Debug output may include only selected article title, visible counter strings, control type, and control path.

### B. Read visible article title and count

1. Extract article title from the visible article heading.
2. Extract `阅读 N` where N is an integer with optional thousands separators; also recognize `阅读 10万+` as censored.
3. Optionally parse `赞 N` for diagnostics only; it is not required for this user's target dataset.
4. Require title and counter to remain unchanged over at least two consecutive reads (e.g. 500–1000 ms apart).
5. Do not accept stale previous-page text while navigation is in progress.
6. Exact-match the visible title against the pending CSV target title. A duplicate, truncated, missing, or non-unique title must be marked ambiguous/unmatched. Do not pair based solely on queue order.
7. The article URL may be taken from the pending target row only after the visible title confirms an exact unique match. Never claim UIA exposed the URL.

### C. Batch/navigation mode

Start with a read-current-page mode that does not navigate or click anything. Then test a controlled batch of five target articles:
- The local Agent may open the public article URLs only through normal, user-approved UI interaction within the existing Weixin browser session.
- Keep the selected browser window visible.
- Do not submit or send any message, use chat as a transfer channel, or manipulate account settings.
- If normal UI navigation to a target URL is not exposed, stop at the manual-open/read-current-page stage and report the constraint; do not invent a URL deep link or fallback to private API calls.

### D. Output

Create a local UIA helper (prefer Python reusing installed UIA library; if unavailable, evaluate a standard Windows UIAutomation/.NET implementation; do not install security proxies/certificates).

Provide commands such as:
```powershell
py .agents/skills/collect-fire/scripts/wechat_uia_reader.py inspect
py .agents/skills/collect-fire/scripts/wechat_uia_reader.py read-current --out data/uia_snapshot.csv
py .agents/skills/collect-fire/scripts/wechat_uia_reader.py collect --csv data/targets.csv --out data/with_views.csv --limit 5
```

CSV must preserve:
`account,title,views,views_display,publish_time,article_url,view_source,view_status,captured_at,match_status`.

- Numeric visible count: fill `views`.
- `10万+`: keep exact display in `views_display`, leave numeric `views` blank, set status `censored`.
- No count/title, stale page, or ambiguous title: blank `views`, set an explicit status.
- Set `view_source=wechat_inapp_uia` only when actual UIA text was read.
- Local data stays in ignored `data/`; no raw UI tree or personal data uploaded.

### E. Tests and live acceptance

- Add unit tests for `阅读 4`, `阅读 65 赞 1`, `阅读 1,234`, `阅读 10万+`, missing counts, stale snapshots, duplicate titles, and exact matching.
- Retain all existing tests.
- On the current Windows/Weixin client, repeat the two known examples and capture at least three additional public articles (five total).
- Report exact rows read, title-match count, ambiguous/missing count, and per-row views.
- Confirm explicitly that no WeChat main-window/chat content was read.
- Do not upload HAR, screenshots, cookies, tokens, UI tree dumps, or browser-profile data.
- Report results in GitHub Issue #2 and include the tested commit SHA.
- Keep PR #1 Draft and unmerged.
