# collect-fire usage

## Install

```powershell
py -m pip install -r requirements.txt
```

## Discover public article titles and URLs

```powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search `
  --query "材料科学" --query "电化学" --query "晶体生长" `
  --pages 2 --out data/articles.csv
```

Constrain results to one reviewed account:

```powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search `
  --query "公众号准确名称" --account "公众号准确名称" `
  --pages 5 --out data/articles.csv
```

## Extract read counts from a local HAR

Only open the public article in the user's normal WeChat/WeChat article session. Export a local HAR with response bodies through a currently approved debugging tool already available on the machine. Do not install a root CA/proxy automatically and do not replay network requests.

Keep the HAR under `captures/` (ignored by Git), then run:

```powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py merge-har `
  --csv data/articles.csv --har captures/local_capture.har `
  --out data/articles_with_views.csv
```

The parser reads `/mp/getappmsgext` response JSON and extracts only `appmsgstat.read_num`. It matches an article using `__biz`, `mid`, and `idx`. HAR files may contain session credentials: never upload, share, print, or commit them.

## Output

CSV fields: `account,title,views,publish_time,article_url,source,view_status,captured_at,digest`.

- `title`: article title.
- `views`: numeric count only when present in the captured response; otherwise blank.
- `view_status`: `not_collected` or `captured_getappmsgext`.
- `captured_at`: timestamp of the statistics response.

The script stops when Sogou returns a CAPTCHA/anti-bot challenge. It does not bypass challenges, login walls, rate limits, or other access controls.
