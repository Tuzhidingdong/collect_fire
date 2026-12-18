# collect-fire usage

## Install

```powershell
py -m pip install -r requirements.txt
```

The search/album collector uses Playwright and the installed system Edge. It does not download a browser.

## Discover public article titles and URLs

```powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search `
  --query "材料科学" --query "电化学" --query "电池" `
  --pages 1 --out data/articles.csv
```

- `--whitelist data/accounts.csv` is the default peer-account filter.
- `--all` disables the whitelist for a deliberate discovery pass.
- `--account "公众号名称"` filters one account.
- `--state data/collect_state.json` enables resume/dedupe.
- A CAPTCHA/login gate returns `BLOCKED`; stop without retries or bypass attempts.

## Collect public album articles

```powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py album `
  --url "<public album URL>" --max-scrolls 40 --out data/album_articles.csv
```

The collector scrolls until the item count stabilizes. Previously verified results: DFT茶水间 108/108 and 芯的未来 10/10.

## Read visible counters from Weixin in-app browser

The live-tested method is Windows UI Automation against the **Weixin embedded article-browser window**, not anonymous Edge HAR.

Current manual proof:
- Article A: visible UI text `阅读 4`.
- Article B: visible UI text `阅读 65`, `赞 1`.

The next local helper should attach only to the selected article-browser window, inspect only its article content pane, extract the visible title and `阅读 N`, wait for stable values, then match the title to a unique article row. It must not inspect the WeChat main window or chats. If the URL is not exposed, use the pending article URL only as provenance after exact visible-title confirmation.

No UIA helper is marked shipped until it has been tested against at least five real articles in the current Weixin client.

## HAR diagnostic command

The existing HAR parser can still be used when a local HAR already exists:

```powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py merge-har `
  --csv data/articles.csv --har captures/local_capture.har `
  --out data/articles_with_views.csv
```

This is diagnostic only. Anonymous Edge HARs tested on public pages contained `getappmsgext` but did not expose `appmsgstat.read_num`. Do not directly call/replay private endpoints or install proxy/root certificates.

## Data fields

The primary model inputs are `title` and `views`. Keep `account`, `publish_time`, `article_url`, `view_source`, `view_status`, `captured_at`, and `match_status` for matching and quality control.

- Exact numeric `阅读 N` becomes numeric `views`.
- `阅读 10万+` is a censored display value; never convert it to exact 100000.
- Missing/ambiguous title or counter remains blank/unmatched.
