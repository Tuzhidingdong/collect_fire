# collect_fire — Agent Skill for WeChat article title/read-count collection

This repository packages `.agents/skills/collect-fire/SKILL.md` as a project Agent Skill and provides a local helper for collecting a narrow dataset of peer WeChat Official Account articles relevant to materials science, chemistry, energy, crystallization, microscopy, XRD/PDF, and computational research.

The dataset's modeling fields are **article title** and **read count**. Account name, publication time, article URL, source, and capture time are retained only for filtering, matching, and provenance.

## What it does

- Discovers public WeChat article results from the current Sogou Weixin vertical page with a normal Playwright-driven browser (system Edge).
- Filters by a reviewed peer-account whitelist (`data/accounts.csv`).
- Collects public album pages by scrolling until all items load.
- Dedupes by account + title + publish date, resumes from a state file, and exports CSV.
- Parses locally exported HAR files and extracts only `appmsgstat.read_num` from captured `/mp/getappmsgext` responses.
- Matches read-count snapshots to article URLs using `__biz`, `mid`, and `idx`.
- Exports CSV and preserves missing values as blank.

## Quick start

```bash
python -m pip install -r requirements.txt
python .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search \
  --query "材料科学" --query "电化学" --pages 1 --out data/articles.csv
```

Public album collection:

```bash
python .agents/skills/collect-fire/scripts/wechat_title_views_collector.py album \
  --url "https://mp.weixin.qq.com/mp/appmsgalbum?__biz=...&action=getalbum&album_id=..." \
  --out data/album_articles.csv
```

After the user manually opens selected articles in their normal WeChat session and exports a local HAR containing response bodies:

```bash
python .agents/skills/collect-fire/scripts/wechat_title_views_collector.py merge-har \
  --csv data/articles.csv --har captures/local_capture.har \
  --out data/articles_with_views.csv
```

## Validation

```bash
python -m unittest discover -s tests -v
```

The tests cover the current Sogou result-card DOM, album items, whitelist filtering, state resume, CSV dedupe, and the HAR read-count parser.

## Important limits

- Public search indexing is incomplete and may change, rate-limit, or challenge automated requests.
- Ordinary desktop HTML does not reliably expose actual read counts. Anonymous Edge captures contain `/mp/getappmsgext` but omit `appmsgstat`.
- A numeric read count is included only when a local captured response actually contains `appmsgstat.read_num`.
- Full account history (`mp/profile_ext`) requires the WeChat client.
- Do not bypass CAPTCHA, login, rate limits, or access controls; do not replay private requests.
- HAR files can contain session credentials. Keep them local and never commit/upload/share them.
- The tool is free and local; it does not call paid APIs.

The local Agent execution instructions are in `.agents/tasks/local-agent-acceptance.md`.
