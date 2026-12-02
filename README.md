# synty_sync

Sync your Synty Store library to a local folder. Detects new packs, version bumps, and skips files you already have.

> **Windows only.** Tested on Windows 11 with PowerShell. May work on macOS/Linux but has not yet been verified.

## WHY

Built this mostly for myself, I'm a bit of a digital hoarder and wanted a way to keep my full Synty library on disk and in sync without manually clicking through dozens of packs every time something updates.

THIS IS A TOOL FOR DOWNLOADING LEGALLY ACQUIRED SYNTY PACKS FROM THE OFFICIAL SYNTY WEBSITE (https://syntystore.com). SYNTY'S TERMS OF SERVICE APPLY TO THE ASSETS; THE SCRIPT DOES NOT CHANGE ANYTHING ABOUT LICENSING OR ATTRIBUTION.

## HOW

### Quick start

```powershell
git clone https://github.com/rustamismagilov/synty_sync.git
cd synty_sync
pip install -r requirements.txt
python synty_sync.py --path "path/to/folder" --dry-run
```

The first run with `--dry-run` shows you exactly what will be downloaded and where, without touching the filesystem. Drop `--dry-run` to actually download.

### Cookies setup

The script authenticates by reading cookies your browser already has after you log into syntystore.com. There is no automated login.

1. Log into https://syntystore.com in your browser.
2. Install **Get cookies.txt LOCALLY** for [Firefox](https://addons.mozilla.org/en-US/firefox/addon/get-cookies-txt-locally/) or [Chrome](https://chromewebstore.google.com/detail/get-cookiestxt-locally/cclelndahbckbenkjhflpdbgdldlbecc).
3. While on syntystore.com, click the extension and export cookies as `cookies.txt`.
4. Save it next to `synty_sync.py` (or pass `--cookies "path/to/cookies.txt"`).

If Synty returns a sign-in page or HTTP 401, open your downloads library in the browser and re-export cookies there, including session and HttpOnly cookies (and account.syntystore.com cookies when needed). Network/TLS failures, rate limits, access refusals, server errors, and unrecognized pages are reported separately. Customer-ID detection failures include diagnostics for each checked URL, without cookie values or signed query strings.

### CLI flags

| Flag | Description |
|---|---|
| `--path "path/to/folder"` | **Required.** Local folder where pack subfolders live. |
| `--cookies "path/to/cookies.txt"` | Path to `cookies.txt` (Netscape format). Defaults to `cookies.txt` next to the script. |
| `--dry-run` | Print the plan and exit. No files written. |
| `--force` | Re-download every file, ignoring local versions. |
| `--pack "substring"` | Only sync packs whose title contains this substring. Repeatable. |
| `--no-icons` | Skip ICON `.png` / `.jpg` files. |
| `--formats unity,unreal,godot,source` | Comma-separated engine variants to include. Omit to include all. |
| `--latest-only` | Per pack, keep only the newest version of each engine family. |
| `--prune-old` | Keep only the newest version of each build. Older copies go to the Recycle Bin. Combine with `--dry-run` to preview. |
| `--verify` | Check downloaded files against the checksums in `manifest.json`, then exit. Needs no cookies or network. Combine with `--pack` to check specific packs. |
| `--workers N` | Concurrent downloads. Default 4. |

### Common workflows

```powershell
# Preview
python synty_sync.py --path "path/to/folder" --dry-run
```

```powershell
# Preview if there is something new to download/upgrade in packs with "Sci-Fi" in the title
python synty_sync.py --path "path/to/folder" --pack "Sci-Fi" --dry-run
```

```powershell
# Preview if there is something new to download/upgrade for the latest Unity packs without icons
python synty_sync.py --path "path/to/folder" --formats unity --latest-only --no-icons --dry-run
```

```powershell
# Preview packs with "Battle Royale" in the title using 1 worker
python synty_sync.py --path "path/to/folder" --pack "Battle Royale" --workers 1 --dry-run
```

```powershell
# Sync everything to a specified folder
python synty_sync.py --path "path/to/folder"
```

```powershell
# Sync everything to a specified folder with 8 workers (faster, but can hit download limits)
python synty_sync.py --path "path/to/folder" --workers 8
```

```powershell
# Sync everything with a custom cookies file path (can be in a different folder/disk)
python synty_sync.py --path "path/to/folder" --cookies "C:/secrets/cookies.txt"
```

```powershell
# Sync only the specified pack to a specified folder (e.g. POLYGON - City pack)
python synty_sync.py --path "path/to/folder" --pack "POLYGON - City"
```

```powershell
# Sync packs whose title contains "POLYGON" OR "SIMPLE"
python synty_sync.py --path "path/to/folder" --pack "POLYGON" --pack "SIMPLE"
```

```powershell
# Sync only latest Unity packs to a specified folder
python synty_sync.py --path "path/to/folder" --formats unity --latest-only
```

```powershell
# Sync only source files without icons to a specified folder
python synty_sync.py --path "path/to/folder" --formats source --no-icons
```

```powershell
# Sync only Unity and Unreal files without icons to a specified folder
python synty_sync.py --path "path/to/folder" --formats unity,unreal --no-icons
```

```powershell
# Sync only latest Unity packs without icons to a specified folder
python synty_sync.py --path "path/to/folder" --formats unity --latest-only --no-icons
```

```powershell
# Force re-download EVERY file (useful if something seems corrupted)
python synty_sync.py --path "path/to/folder" --force
```

```powershell
# Re-download EVERY file from only "POLYGON - City pack" to a specified folder
python synty_sync.py --path "path/to/folder" --pack "POLYGON - City" --force
```

```powershell
# Check that downloaded files still match their recorded checksums (works offline)
python synty_sync.py --path "path/to/folder" --verify
```

```powershell
# Check only the specified pack
python synty_sync.py --path "path/to/folder" --pack "POLYGON - City" --verify
```

### Upgrade detection

For each remote file the script identifies a **slot** based on `(base_name, engine_family)`. All builds for one engine share a slot, whatever their engine version. For example:

- `POLYGON_BattleRoyale_Unity_2021_3` and `POLYGON_BattleRoyale_Unity_2022_3` share one slot
- `POLYGON_BattleRoyale_Unreal_5_4` is a different slot
- `POLYGON_BattleRoyale_Source_Files` is another, and each distinct source variant has its own

Within a slot, builds are ordered by engine version first and pack version second, so `Unity_2022_3_v1_1_0` is an upgrade of `Unity_2021_3_v1_0_4`. The local pack folder is scanned for files of the same slot. Three actions can result:

- **`first-download`**: no file in this slot exists locally; download it.
- **`new-version`**: a same-slot file exists locally with a different version; download the new one. The old file is **kept by default**. Pass `--prune-old` to delete it after the new file lands.
- **`skip`**: same version (or a newer one) is already on disk. Nothing happens.

Because a slot covers every engine version, a build is skipped once a newer build of the same engine is on disk, even when the store still lists the older one. `--prune-old` then removes the older builds already on disk.

With `--prune-old`, the script also cleans up older versions sitting in your pack folders. For each slot, only the newest file stays on disk. Everything older is sent to the OS trash (Recycle Bin on Windows, Trash on macOS / Linux). Nothing is permanently deleted — you can restore from the trash if you change your mind. The output adds a **PRUNE LIST** showing exactly which files will be removed, plus a `prune` row in the summary with the total count and size. Always run with `--dry-run` first to preview.

Want to keep an old version forever? Rename it to include `_ARCHIVED`, `_BACKUP`, or `_KEEP` anywhere in the name (any case) — those files are skipped on every future prune.

If any pack scan or download fails, pruning is skipped for the entire run so existing copies are preserved. Incomplete `.part` downloads never count as installed files. Distinct source variants such as `Source_Files` and `Source_Sprites` are tracked separately, including with `--latest-only` and `--prune-old`.

`--latest-only` collapses engine versions into one group per **engine family** (Unity / Unreal / Godot), while keeping distinct source variants separate. The newest `(engine_version, pack_version)` wins within each group. So an asset with Unreal 4.25, 5.0, and 5.4 builds will plan only the 5.4 build under `--latest-only`.

`--no-icons` excludes ICON files. `--formats` excludes engine variants you don't want, but never affects icons, so use both flags together if needed.

### Recognized filename patterns

Synty's file naming is inconsistent across packs, but this tool handles every variant. Examples:

| Example | Notes |
|---|---|
| `POLYGON_BattleRoyale_Unity_2022_3_v1_9_0.unitypackage` | Named engine + pack version |
| `POLYGON_Halloween_Masks_2022_3_v1_2_0.unitypackage` | Bare engine version (no `Unity_` prefix). Engine identified from the file |
| `SIMPLE_Space_Interiors_4_15_v1_1_0.zip` | Bare engine version (no `Unreal_` prefix). Engine identified from the file |
| `POLYGON_WaterGuns_Unity_SourceFiles_v2.zip` | Anything with `Source` in the variant is source, even after an engine name |
| `SIMPLE_Space_Unreal_4.15_v1_0_0.zip` | Engine version with a `.` separator |
| `POLYGON_BattleRoyale_Source_Files_v4.zip` | Source files with version |
| `SIMPLE_Cars_SourceFiles.zip` | Source files without version |
| `INTERFACE_Apocalypse_HUD_Source_Sprites_v3.zip` | Any `Source_*` variant, not just `Source_Files` |
| `SidekickCharacterTool_0_4_0_UE53.zip` | UE family, no `_v…` version suffix |
| `POLYGON_Fantasy_Characters_ICON.jpg` | Icon, any common image extension (`.png` / `.jpg` / `.jpeg` / `.webp`) |

### Engine recognition

The engine of a file is taken from its name when the name states it: `Unity`, `Unreal`, `UE`, `Godot`, or anything containing `Source`. When the name does not say, the script looks at the file itself instead of guessing from the naming pattern.

1. A copy already in the pack folder is checked first. This needs no network.
2. Otherwise the download link is followed to the real file and only its end is read, which is where a zip keeps its file listing. That takes one or two small requests. Nothing is downloaded in full.

A `.unitypackage` is Unity. A zip holding Unreal project files (`.uproject`, `.uasset`) is Unreal, one holding Godot project files (`project.godot`, `.tscn`) is Godot, and any other file counts as source. If the link or the archive listing cannot be read, that pack's scan is reported as failed instead of the engine being guessed.

### Output

After parsing, you will be able to see a table of every planned file with columns `Status / Pack / New file / Destination`, and a summary table showing per-action count and total size. Rows follow the order of the packs in your library, so two runs list them the same way. For example:

```
SUMMARY:
╭──────────────────────┬─────────────╮
│ Action               │ Count       │
├──────────────────────┼─────────────┤
│ first-download       │ 43 (2.3GB)  │
├──────────────────────┼─────────────┤
│ new-version          │ 1 (0.1GB)   │
├──────────────────────┼─────────────┤
│ skip                 │ 357 (25GB)  │
├──────────────────────┼─────────────┤
│ TOTAL TO DOWNLOAD:   │ 44 (2.4GB)  │
╰──────────────────────┴─────────────╯
```

In `--dry-run` the script stops after parsing the library. In normal mode it prompts if you actually want to download files (after previewing summary and all files):

```
[•] Download 44 files (2.4GB)? [Y/n]:
```

Press `Y` or `Enter` to start the download, anything else to abort.

During downloads, the overall `Files` counter stays at the top and each active worker has a separate progress row showing its current filename, bytes transferred, speed, and ETA. Rows are reused as files finish. Progress bars are disabled when output is redirected rather than displayed in a terminal.

Temporary network failures and HTTP 429/500/502/503/504 responses are retried up to three times automatically. Retry delays increase between attempts and honor `Retry-After` up to 60 seconds. The manual retry prompt remains available after these attempts are exhausted.

Interrupted downloads retain their `.part` file and a small `.synty-*.part.json` record. On retry or a later run, the script resumes when the server supports byte ranges and provides an ETag or Last-Modified validator. If the file changes, resume is unsupported, or no validator is available, the download restarts. Legacy partial files without resume metadata also restart. Completed files are only replaced after the transfer finishes and its advertised size has been checked.

After download finishes:

- If all files are OK, you will see: `[✓] Done.`
- If some files failed, you will see an interactive prompt `[•] N download(s) failed. Retry? [Y/n]:`. Press `Y` or `Enter` to re-run only the failed items, press anything else to cancel. It will loop until everything is downloaded or you interrupt (with `Ctrl+C`).

Incomplete runs report the failed scan, download, and prune counts and exit with code 1. Successful runs exit with code 0; interruption with `Ctrl+C` exits with code 130. A dry run also exits with code 1 if any pack scan fails.

A `manifest.json` is written into `--path` recording every successful download (sha256, size, version, action).

Manifest and resume records are saved through a temporary file in the same directory, flushed to disk, and replaced atomically. A failed save preserves the previous record. If an existing manifest is malformed, the script stops with a repair message instead of overwriting it.

### Verifying downloads

`--verify` re-hashes every file recorded in `manifest.json` and compares it with the sha256 saved at download time. It works offline, needs no cookies, and changes nothing on disk.

- Corrupted or unreadable files are listed and the run exits with code 1. Re-download them with `--pack "<pack title>" --force`.
- Files that are recorded but no longer on disk are listed without affecting the exit code.
- Files the script did not download itself have no recorded checksum. They are counted but not checked.

### Known issues

- **Repeated HTTP 429/503 failures**: after automatic retries are exhausted, wait a few minutes, then use the retry prompt or rerun with `--workers 2` to reduce concurrency.
- **`[WinError 32]` on rename**: Windows antivirus briefly locks the freshly downloaded `.part` file. The retry prompt at the end of the run almost always clears it.
- **`Could not detect your customer ID`**: check the per-page diagnostics. A changed page layout can also cause this; cookie expiry is not assumed.
- **Empty/unrecognized library page**: the script stops rather than claiming the library is up to date. An actually empty library may also trigger this message; check it in the browser.
