# collect-fire usage

## Install

```powershell
py -m pip install -r requirements.txt
```

Playwright drives the **already installed system Edge** (`channel="msedge"`); no browser download is needed. Use `--headed` to watch the browser, and `--profile-dir` only for a user-controlled persistent profile.

## Discover public article titles and URLs

```powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search `
  --query "材料科学" --query "电化学" --query "电池" `
  --pages 1 --out data/articles.csv
```

- `--whitelist data/accounts.csv` is the default peer-account filter.
- `--all` disables the whitelist for a deliberate discovery pass.
- `--account "公众号名称"` keeps one exact account.
- `--state data/collect_state.json` records completed queries and seen keys, so a re-run resumes and dedupes.
- `--pages` is the number of result scroll rounds to attempt. Sogou currently exposes one result batch per query.

If Sogou returns a login gate or CAPTCHA, the command prints `BLOCKED` and exits with code 2. Stop there; do not retry with a different identity, proxy, or browser mode to evade the challenge.

## Collect a public album

Public album pages (`mp.weixin.qq.com/mp/appmsgalbum`) list articles continuously and load more on scroll:

```powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py album `
  --url "https://mp.weixin.qq.com/mp/appmsgalbum?__biz=...&action=getalbum&album_id=..." `
  --max-scrolls 40 --out data/album_articles.csv
```

The collector scrolls until the count is stable and writes `account,title,views,publish_time,article_url,source,view_status,captured_at,digest`. Album dates are `MM/DD`; the year is inferred and the raw value is retained in `digest`.

The account history page (`mp/profile_ext`) requires the WeChat client and is not collected.

## Extract read counts from a local HAR

Only open the public article in the user's normal WeChat/WeChat article session. Export a local HAR with response bodies through a currently approved debugging tool already available on the machine. Do not install a root CA/proxy automatically and do not replay network requests.

Keep the HAR under `captures/` (ignored by Git), then run:

```powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py merge-har `
  --csv data/articles.csv --har captures/local_capture.har `
  --out data/articles_with_views.csv
```

The parser reads `/mp/getappmsgext` response JSON and extracts only `appmsgstat.read_num`. It matches an article using `__biz`, `mid`, and `idx`. HAR files may contain session credentials: never upload, share, print, or commit them.

An anonymous desktop HAR with a `getappmsgext` request but no `appmsgstat` is not a successful read-count capture.

## Output

CSV fields: `account,title,views,publish_time,article_url,source,view_status,captured_at,digest`.

- `title`: article title.
- `views`: numeric count only when present in the captured response; otherwise blank.
- `view_status`: `not_collected` or `captured_getappmsgext`.
- `captured_at`: timestamp of the statistics response.

The command stops when Sogou returns a CAPTCHA/anti-bot challenge. It does not bypass challenges, login walls, rate limits, or other access controls.
