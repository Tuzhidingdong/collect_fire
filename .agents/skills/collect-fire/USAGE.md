# collect-fire usage

## Install

~~~~powershell
py -m pip install -r requirements.txt
~~~~

The Playwright discovery route uses the installed system Edge; it does not download another browser. The Windows-only UI Automation dependency is installed through the platform marker.

## Primary path: collect account profile cards

The verified batch metric-collection route is profile-collect. It searches the account, opens the Official Account profile, selects 文章, and scrolls the visible article cards. You do not need to open every article manually.

First list windows:

~~~~powershell
py .agents/skills/collect-fire/scripts/collectfire_cli.py uia-windows
~~~~

Use the HWND on the row whose process is WeChatAppEx.exe (the embedded browser). Never pass the Weixin.exe main/chat window HWND.

Then collect:

~~~~powershell
py .agents/skills/collect-fire/scripts/collectfire_cli.py profile-collect --hwnd <HWND> --account "成核生长" --max-scrolls 6
~~~~

For another account or an explicit database path:

~~~~powershell
py .agents/skills/collect-fire/scripts/collectfire_cli.py profile-collect --hwnd <HWND> --account "芯的未来" --max-scrolls 6 --db data/collectfire.sqlite3
~~~~

Use --no-save for a run that should not write to SQLite. The command reports collected card count, numeric/censored views, detected UI variant, and save errors. Other visible metrics (赞、在看、分享/转发、收藏) are stored when present. Missing metrics remain not_visible with NULL values.

The currently verified profile layouts include 成核生长 and 芯的未来 on Weixin 4.x / Windows. Other account layouts are best-effort and may yield no recognized cards.

## Supplement one article: uia-read

Use uia-read only for one already-open public article when you need to supplement or verify its visible counters:

~~~~powershell
py .agents/skills/collect-fire/scripts/collectfire_cli.py uia-read --hwnd <HWND> --title "exact article title"
~~~~

It requires an exact unique title match and stable visible values. It is not the batch collection path.

## HAR: diagnostic only

~~~~powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py merge-har --csv data/articles.csv --har captures/local_capture.har --out data/articles_with_views.csv
~~~~

This only parses a HAR file already captured locally. It is not a live collection route. Do not call or replay private endpoints.

## Optional title discovery and public albums

~~~~powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search --query "材料科学" --query "电化学" --query "电池" --pages 1 --out data/articles.csv
~~~~

~~~~powershell
py .agents/skills/collect-fire/scripts/wechat_title_views_collector.py album --url "<public album URL>" --max-scrolls 40 --out data/album_articles.csv
~~~~

- The peer whitelist data/accounts.csv is enabled by default.
- Use --all only for a deliberate account-discovery pass.
- A CAPTCHA, login gate, or anti-bot restriction means stop. Do not retry to evade it.

## Known boundaries

- Read only the WeChat embedded browser window (WeChatAppEx.exe) selected by HWND.
- Do not inspect chats, the Weixin.exe main/chat window, contacts, moments, or unrelated windows.
- Do not bypass CAPTCHA, login gates, or other access controls. The user handles normal login/security prompts; stop when a challenge appears.
- Do not infer counters that are not visible. 10万+ is censored, and missing values are NULL rather than zero.
- Each collection is a timestamped observation; later captures append history instead of replacing earlier metric rows.

## Tests

~~~~powershell
py -m unittest discover -s tests -v
~~~~
