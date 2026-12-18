# Local Agent Task: execute collect-fire acceptance

Repository: `Tuzhidingdong/collect_fire`
Branch: `feat/collect-fire-agent-skill`

## Objective

Sync this branch to the local Windows workspace, load `.agents/skills/collect-fire/SKILL.md` as a project Agent Skill, execute its acceptance commands, and verify whether current public search pages and the local WeChat browser workflow can produce usable `title,views` rows.

## Required execution

1. `git fetch origin && git checkout feat/collect-fire-agent-skill && git pull --ff-only`.
2. Read `.agents/skills/collect-fire/SKILL.md` and `.agents/skills/collect-fire/USAGE.md`.
3. Create/use a Python 3.10+ virtual environment; install `requirements.txt`.
4. Run `python -m unittest discover -s tests -v` and preserve the full test summary.
5. Run a conservative live discovery smoke test from the repository root:

   ```powershell
   python .agents/skills/collect-fire/scripts/wechat_title_views_collector.py search --query "材料科学" --pages 1 --out data/smoke_materials.csv
   ```

   Report the exact result: rows collected, account names seen, whether the source returned a challenge, and output path. If challenged/rate-limited, stop; do not bypass it.
6. For read-count validation, use only a currently available, user-operated WeChat/WeChat article browsing session and an already approved local HAR export method. Open one public article from the smoke CSV, export a HAR with response bodies, and run:

   ```powershell
   python .agents/skills/collect-fire/scripts/wechat_title_views_collector.py merge-har --csv data/smoke_materials.csv --har captures/local_capture.har --out data/smoke_with_views.csv
   ```

   Never upload or commit the HAR. Do not paste cookies, tokens, authorization headers, browser profile data, or raw HAR into GitHub. Do not install a root certificate/proxy or alter browser/WeChat security settings without explicit user action. Do not directly replay `/mp/getappmsgext` requests.
7. If no approved local capture method or usable `appmsgstat.read_num` response exists, report that as a concrete blocker. Do not fabricate a count or mark the live read-count path as passed.
8. Report results in the GitHub issue created for this task, including repository, branch, tested commit SHA, Windows/Python versions, test pass count, live search row count, and matched read-count count. Attach only redacted logs and a small sanitized CSV sample; never attach HAR/session material.

## Acceptance criteria

- Unit tests pass.
- Public discovery command produces at least one valid article row or reports a reproducible source-side block/challenge without bypass attempts.
- Read-count capture is reported as PASS only if a real user-operated HAR response contains `appmsgstat.read_num` and the parser matches it to the exact article. Fixture-only success does not count as live read-count validation.
- No credentials, tokens, cookies, or HAR files enter Git history or GitHub artifacts.
