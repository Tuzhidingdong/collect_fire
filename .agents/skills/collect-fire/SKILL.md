---
name: collect-fire
description: Collect public WeChat Official Account article titles and reader-visible read-count snapshots for a curated set of materials, chemistry, energy, crystallography, microscopy, and research-methods accounts. Use when asked to discover peer accounts, harvest their public article titles, parse locally captured WeChat article statistics, or build a title-to-views dataset. Do not use for all-WeChat crawling or paid data services.
---

# collect-fire — WeChat title + views collection

## Goal

Build a narrow, reproducible dataset for accounts whose readers overlap with the **成核生长** audience. The core modeling fields are `title` and `views`; `account`, `publish_time`, `article_url`, `source`, `view_status`, and `captured_at` are provenance and matching fields.

This skill is deliberately not a general WeChat crawler. Keep a curated account allowlist (`data/accounts.csv`) and domain-specific search terms. Start with materials science, chemistry, electrochemistry, batteries/energy storage, catalysis, crystallization/nucleation, XRD/PDF, electron microscopy, computational materials, and phase-field simulation.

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

1. Search public WeChat-indexed pages using domain terms from `examples/target_keywords.txt`.
2. Review results and extend `data/accounts.csv` with accounts that publish recurring materials/chemistry/energy/research-methods content for researchers or students.
3. Avoid broad entertainment, general news, recruitment aggregators, libraries, and unrelated medical/lifestyle accounts.
4. Use the whitelist (default) or `--account` to constrain collection. Use `--all` only for a deliberate discovery pass, then review before adding accounts.

### 2. Discover article titles and links

Install the local dependencies:

```bash
python -m pip install -r requirements.txt
```

Search with a normal Playwright-driven browser using the installed system Edge:

```bash
python .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search \
  --query "材料科学" --query "电化学" --query "电池" \
  --pages 1 --out data/articles.csv
```

The source is the current public Sogou Weixin vertical page (`www.sogou.com/iweixin`). The old `weixin.sogou.com/weixin` requests path is deprecated because it returns an empty body to non-browser clients. Sogou may show a login gate or CAPTCHA; the command stops with `BLOCKED` and exit code 2. Never try to evade it.

Resume is automatic: `--state data/collect_state.json` records completed queries and seen article keys. Re-running skips completed work and dedupes by account + title + publish date.

### 3. Collect public album articles

Public album pages list articles continuously and can be scrolled without a WeChat login:

```bash
python .agents/skills/collect-fire/scripts/wechat_title_views_collector.py album \
  --url "https://mp.weixin.qq.com/mp/appmsgalbum?__biz=...&action=getalbum&album_id=..." \
  --max-scrolls 40 --out data/album_articles.csv
```

The collector scrolls until the item count is stable, parses `li.album__list-item` (`data-title`, `data-link`, `data-msgid`, `data-pos_num`) and writes CSV. Album dates are `MM/DD`; the year is inferred and the raw value is kept in `digest` (`album_date_raw=...`).

Full account history at `mp.weixin.qq.com/mp/profile_ext` requires the WeChat client and is not collected by this skill.

### 4. Collect a public read-count snapshot

The ordinary desktop article HTML does not reliably expose `read_num`. A value is available to this workflow only when it is actually present in a response captured during normal, user-operated article viewing.

1. Open the selected public article links through the user's normal WeChat/WeChat article browsing session.
2. Use a locally installed, user-approved debugging/export mechanism to save a HAR that includes response bodies. Do not install a root certificate or proxy tool automatically; ask the user to perform any local trust/security change themselves.
3. Keep the HAR in a local ignored directory such as `captures/`. Do not upload or attach it to issues/PRs.
4. Confirm that it contains `/mp/getappmsgext` entries with `appmsgstat.read_num`. If not present, mark the count unavailable. Do not call that endpoint directly or replay captured requests.

An anonymous Edge HAR that merely contains `/mp/getappmsgext` is **not** a successful read-count capture. Current anonymous desktop responses omit `appmsgstat` entirely.

### 5. Merge locally captured counts

```bash
python .agents/skills/collect-fire/scripts/wechat_title_views_collector.py merge-har \
  --csv data/articles.csv --har captures/local_capture.har \
  --out data/articles_with_views.csv
```

The parser extracts only `read_num` and the capture timestamp, matching with `(__biz, mid, idx)`. It does not print or persist HAR request headers, cookies, tokens, or POST payloads.

### 6. Quality checks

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
