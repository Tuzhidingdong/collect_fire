# Windows Sandbox setup for collect_fire

## Isolation model

- `C:\collect_fire` is a **read-only** mapping of the repository. The sandbox cannot edit the host checkout through this mapping.
- `C:\collect_fire_data` is the **read/write** mapping of the host repository's `data/` directory. SQLite is never opened directly on this mapped drive.
- Collection runs from a writable sandbox-local copy at `C:\work`; its database and resume state live at `C:\work\data\`.
- The generated `data/sandbox/collect_fire.wsb` contains the machine's absolute host path. It is ignored by Git and must never be committed or shared as a portable config.

## Prepare on the Windows host

1. Ensure Windows Sandbox is enabled and close any other process that may write `data/collectfire.sqlite3`.
2. From the repository root, generate the local configuration:

   ~~~powershell
   py scripts/sandbox/generate_wsb.py
   ~~~

   This creates `data/sandbox/collect_fire.wsb`. Open that file to start the sandbox.
3. Put the Python 3.12 Windows installer, any offline dependency wheels, and optionally the WeChat installer under `data/sandbox/installers/`. The mapped location inside the sandbox is `C:\collect_fire_data\sandbox\installers\`. Wheel files may be placed in subdirectories. If no wheel cache is present (or it is incomplete), bootstrap falls back to online `pip install`.
4. The sandbox logon command runs `bootstrap_sandbox.ps1`. It silently installs Python 3.12 and dependencies, installs/starts WeChat when an installer is supplied, then displays the setup prompt.

## First login and collection

1. In the sandbox, scan the normal WeChat login QR code.
2. Open the WeChat built-in browser once so the `WeChatAppEx.exe` browser window exists.
3. Keep that embedded browser window **visible but covered/occluded by another window** while collecting. **Do not minimize it**: foreground UI Automation needs the browser window to remain in a usable, non-minimized state.
4. Double-click `C:\collect_fire\scripts\sandbox\run_in_sandbox.ps1`, or run it from PowerShell. Optional parameters are `-MaxScrolls 8` and `-Limit N`.
5. The runner copies the read-only repository into `C:\work`, imports the shared database and `profile_batch_state.json` into `C:\work\data`, then invokes `profile-batch --resume --no-minimize`. SQLite therefore reads/writes only on the sandbox's local disk.
6. After the batch ends, it checkpoints SQLite, runs `export-csv`, then atomically replaces each completed output in `C:\collect_fire_data\sandbox_sync\`:
   - `collectfire.sqlite3`
   - `profile_batch_state.json`
   - `articles.csv`
   - `metrics.csv`

## Repeat runs and safety notes

- Close the previous sandbox before starting a new one so the host-side database snapshot is not concurrently modified.
- The next run prefers `data/sandbox_sync/collectfire.sqlite3` and `data/sandbox_sync/profile_batch_state.json`; on the first run it falls back to `data/collectfire.sqlite3` and `data/profile_batch_state.json`. The runner resumes completed-account tracking.
- A non-zero collection exit can still have partial valid output. The runner exports and synchronizes the database/state before returning the collection exit code.
- Do not put cookies, browser profiles, HAR files, or credentials into the installers or sync folders.
- If WeChat presents a CAPTCHA, login gate, or anti-bot challenge, handle the normal user prompt and stop collection; do not attempt to bypass it.
