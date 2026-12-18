---
name: collect-fire
description: Collect public WeChat Official Account article titles and reader-visible read-count snapshots for a curated set of materials, chemistry, energy, crystallography, microscopy, and research-methods accounts. Use when asked to discover peer accounts, harvest their public article titles, parse locally captured WeChat article statistics, or build a title-to-views dataset. Do not use for all-WeChat crawling or paid data services.
---

# collect-fire — WeChat title + views collection

## Goal

Build a narrow, reproducible dataset for accounts whose readers overlap with the **成核生长** audience. The core modeling fields are `title` and `views`; `account`, `publish_time`, `article_url`, `source`, `view_status`, and `captured_at` are provenance and matching fields.

This skill is deliberately not a general WeChat crawler. Keep a curated account allowlist and domain-specific search terms. Start with materials science, chemistry, electrochemistry, batteries/energy storage, catalysis, crystallization/nucleation, XRD/PDF, electron microscopy, computational materials, and phase-field simulation.

## Hard constraints

- No paid API, paid dataset, subscription, or credit purchase.
- Use public search pages and normal user-operated browsing only. Respect site terms, rate limits, and robots/access restrictions.
- If a site presents a CAPTCHA, login wall, rate-limit page, or anti-bot challenge, stop that source. Do not bypass it, rotate identities/proxies, spoof mobile clients, or replay private endpoints.
- Do not request, print, upload, commit, or send the user's WeChat cookies, `appmsg_token`, `key`, `uin`, HAR, browser profile, or other session material.
- HAR files can contain credentials. They must remain on the user's local machine, be excluded from Git, and be parsed locally. The parser reads the response's `appmsgstat.read_num` and uses request identifiers only to match the response to an article; it does not export request headers or tokens.
- Never infer a numeric read count from `10万+`, missing fields, search rank, likes, or third-party estimates. Preserve missing counts as blank and set `view_status` accordingly.
- Store only the fields needed for the user's stated analysis. Do not collect commenter identities or personal data.

## Workflow

### 1. Select peer accounts

1. Search public WeChat-indexed pages using one or more domain terms from `examples/target_keywords.txt`.
2. Build a human-reviewed account allowlist from accounts that publish recurring materials/chemistry/energy/research-methods content and target researchers or students.
3. Avoid broad entertainment, general news, recruitment aggregators, and unrelated medical/lifestyle accounts.
4. Use `--account` to constrain an exact or partial account name when collecting a known account. Do not silently mix unrelated search-result accounts into a training set.

### 2. Discover article titles and links

Install the small local dependencies:

```bash
python -m pip install -r requirements.txt
```

Run the discovery command (repeat `--query` as needed):

```bash
python .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search \
  --query "材料科学" --query "电化学" --query "晶体生长" \
  --pages 2 --out data/articles.csv
```

For a reviewed account:

```bash
python .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search \
  --query "公众号准确名称" --account "公众号准确名称" \
  --pages 5 --out data/articles.csv
```

The source is public Sogou Weixin search. It is best-effort, not a complete archive: it may omit accounts/articles, change its HTML, or return a challenge. The script stops on a detected challenge; do not try to evade it.

### 3. Collect a public read-count snapshot

The ordinary desktop article HTML does not reliably expose `read_num`. A value is available to this workflow only when it is actually present in a response captured during normal, user-operated article viewing.

1. Open the selected public article links through the user's normal WeChat/WeChat article browsing session.
2. Use a locally installed, user-approved debugging/export mechanism to save a HAR that includes response bodies. Do not install a root certificate or proxy tool automatically; ask the user to perform any local trust/security change themselves.
3. Keep the HAR in a local ignored directory such as `captures/`. Do not upload or attach it to issues/PRs.
4. Confirm that it contains `/mp/getappmsgext` entries with `appmsgstat.read_num`. If not present, mark the count unavailable. Do not call that endpoint directly or replay captured requests.

### 4. Merge locally captured counts

```bash
python .agents/skills/collect-fire/scripts/wechat_title_views_collector.py merge-har \
  --csv data/articles.csv --har captures/local_capture.har \
  --out data/articles_with_views.csv
```

The parser extracts only `read_num` and the capture timestamp, matching with `(__biz, mid, idx)`. It does not print or persist HAR request headers, cookies, tokens, or POST payloads.

### 5. Quality checks

- Check duplicate article URLs and empty titles.
- Keep `views` numeric only when a numeric `read_num` was present in the captured response.
- Keep unavailable values blank; never convert `10万+` to `100000` or any other guessed value.
- Keep source and capture timestamps so later re-captures can be distinguished.
- Do not combine counts captured at different article ages without retaining `captured_at`.
- Report: candidate accounts, article rows, matched read counts, unmatched rows, challenge/blocked sources, and CSV path.

## Output schema

`account,title,views,publish_time,article_url,source,view_status,captured_at,digest`

The modeling pair is `title` + `views`. The remaining columns are required provenance/matching metadata and should not be mistaken for additional model targets.

## Local acceptance

Run:

```bash
python -m unittest discover -s tests -v
```

Then perform a conservative live discovery smoke test (one query, one page). If public search is blocked, record the exact blocker and stop. Real `read_num` acceptance requires a user-operated local capture; fixture tests do not prove that WeChat will supply a read-count response in the current client/version.

See `.agents/tasks/local-agent-acceptance.md` for the required local-agent run and reporting format.
