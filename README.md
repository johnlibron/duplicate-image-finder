# Duplicate Image Finder

A local, browser-based app that scans folders on your local or external drives
for duplicate and visually-similar images, and (optionally) exact-duplicate
videos. Everything runs on your own machine — no files or file paths are
uploaded anywhere.

## Setup

Requires Python 3.9+. Dependencies are installed into a virtual environment
so they stay isolated from the rest of your system's Python.

Everything works the same on macOS, Windows and Linux; only the launcher
differs.

| | Double-click in Finder / Explorer | From a terminal |
|---|---|---|
| **macOS** | `run.command` | `./run.sh` |
| **Linux** | — | `./run.sh` |
| **Windows** | `run.bat` | `run.bat` |

```bash
# macOS / Linux
cd duplicate-image-finder
./run.sh
```

```bat
:: Windows
cd duplicate-image-finder
run.bat
```

On macOS, `run.command` opens a Terminal window running `run.sh`; the app
stops when you close that window. If macOS says the file can't be opened
because it's from an unidentified developer (only happens for downloaded
copies), right-click it → Open once.

Each script creates a `venv/` folder the first time you run it, installs
the dependencies into it, and starts the app. Later runs reuse the same
venv (skipping the install step) and just launch the app. If an earlier
install was interrupted, the script notices the missing packages and
installs them again.

A `venv/` only works on the operating system that created it. If you copy
the folder between Windows and macOS/Linux, the script will tell you to
delete `venv/` so it can build a fresh one for this machine.

If you'd rather do it by hand:

```bash
# macOS / Linux
python3 -m venv venv
source venv/bin/activate
pip install -r requirements.txt
python app.py
```

```bat
:: Windows
python -m venv venv
venv\Scripts\activate
pip install -r requirements.txt
python app.py
```

Your browser will open automatically to `http://127.0.0.1:5050`. If it
doesn't, open that address manually.

HEIC/HEIF (iPhone photo) support is installed by default via `pillow-heif`
in `requirements.txt` — no extra step needed.

## How it works

1. **Add folders** — click "Browse…" to open your OS's native folder picker
   (Finder/Explorer-style), or paste/type a full path directly and click
   "Add path". On macOS and Linux (with `zenity`), Cmd/Ctrl-click to select
   several folders at once in the same dialog; on Windows, click "Browse…"
   again to add more folders one at a time. Add as many folders as you like,
   including external drives. If you add a folder that's already inside one
   you've added, it's skipped; if you add a folder that's a *parent* of ones
   already added, those are replaced by it automatically (no double-scanning).
2. **Set options**:
   - *Only scan actual photos* (on by default) — skips app icons, favicons,
     UI sprites, and cached thumbnails, so results only show your real
     pictures. Images under 150px are skipped; a name
     like `icon`/`logo`/`avatar` only counts when the image is also under
     1024px, so a real photo called `Silicon Valley.jpg` is still scanned.
   - Whatever this option is set to, system and app folders are always
     skipped: `node_modules`, caches and hidden folders everywhere; `AppData`,
     `Program Files`, `$Recycle.Bin` on Windows; `~/Library`, Time Machine
     backups, app bundles, and Photos / Lightroom / Aperture libraries on
     macOS (they contain their own thumbnails and previews, and deleting
     files inside them would damage the library — add one as a folder
     explicitly if you really want it scanned). macOS `._name.jpg` metadata
     files on external drives are ignored too.
   - *Detect visually similar photos* — finds resized, re-compressed, or
     lightly edited copies of the same photo, not just byte-identical files.
     Uses perceptual hashing (pHash); the sensitivity slider controls how
     different two images can be and still count as "similar" (the app
     explains each level as you move the slider).
   - *Scan videos too* — adds video files to the scan for **exact**
     duplicates only (identical files, e.g. two copies of the same clip).
     Similar-video detection (different resolution/encode of the same
     footage) isn't built yet — see Limitations.
3. **Start Scan** — progress is shown live (files hashed / photos compared).
   You can cancel at any time.
4. **Review results** — duplicate/similar groups are collapsed by default
   (use "Expand all" / "Collapse all" to navigate large result sets; large
   result lists are paginated, 20 groups per page). Each group shows
   thumbnails, full paths, sizes, and modified dates. Click a thumbnail, or
   the "Compare" button on a group, to open a larger side-by-side view of
   every file in that group — handy for judging how similar two "similar"
   photos actually are before deleting anything. Each group also has its own
   "Deselect all" button for backing out a selection within just that group.
   "Select all but oldest" checks every file except the oldest one in every
   group, the usual cleanup pattern; "Deselect all" in the bar at the bottom
   (shown once something is checked) clears the whole selection at once.
5. **Delete, move, or export** — check the files you want to act on. Click
   "Delete Selected" for a confirmation dialog with the file count and space
   to be freed before anything is removed (this is permanent, not a move to
   trash/recycle bin). If your selection includes *every* remaining copy in
   a group, the dialog warns you that no copy of that photo would be left.
   Or click "Move Selected…" to relocate the checked files into a different
   folder instead — type a path or click "Browse…" to pick one; if a file
   with the same name already exists there, the moved copy is renamed (e.g.
   `photo (1).jpg`) rather than overwriting it. Moves can be undone with
   "Revert moved files". The move dialog suggests the last folder you moved
   to, or `~/DuplicatesToReview` the first time (set the `DIF_MOVE_DEST`
   environment variable to change that default). Click "Export CSV" for a
   report you can review or archive.

## Organize into folders

The "Organize into folders" card moves media from the selected folders into
`<target>/<Year>/<YYYY-MM> <Event>` folders. The date comes from the
filename (`IMG_20190512_…`), then the photo's EXIF capture date, then the
file's modified time; files with no trustworthy date go to `_Unknown date`.
The event name is taken from the deepest meaningful folder the file was in
(`Singapore [July 2017]` → `Singapore`), skipping generic names like
`DCIM`, `Camera`, `WhatsApp`, or phone-model folders. Preview the plan
first; applying it is revertable like any other move.

To treat more folder names as generic (for example a folder named after
the person whose phone it came from), list them, one per line, in
`.dif_generic_folders.txt` next to `app.py`. That file is git-ignored.

## Fix dates & names

Copying photos to another drive, downloading them, or exporting from
Google Takeout often leaves files with the wrong dates: the copy or download
date instead of when the photo was taken, so they sort in the wrong place in
Finder, Explorer and photo apps. The "Fix dates & names" card checks the
folders from step 1 and lists every photo and video whose:

- **modified or created date** doesn't match when it was taken,
- **name contains a different date** (e.g. `IMG_20200101_101010.jpg` taken
  in 2019),
- **extension doesn't match what the file really is** (a HEIC or PNG named
  `.jpg`), or
- optionally, **name has no date at all** (`DSC_1234.jpg`).

The original date comes from, in order: the photo's EXIF capture date (with
its time zone when the camera recorded one), the video's own metadata (the
iPhone creation date, or the MP4/MOV header), a Google Takeout `.json`
sidecar, or a date in the file name (`IMG_20190512_123456`,
`WhatsApp Image 2019-05-12 at 12.34.56`, `IMG-20190512-WA0001`). Files with
no date anywhere are left alone.

Tick files one by one or "Select all", choose what to fix (dates, names,
extensions), then "Fix selected". Renamed files are named after when they
were taken: `20190512_123456.jpg` (`YYYYMMDD_HHMMSS`).

Photos and videos from **iPhone** and **Samsung** phones keep the names the
phone gave them (`IMG_1234.HEIC`, `20190512_123456.mp4`); only their dates
are fixed. They're recognised by the camera maker recorded in the photo or
video (and every HEIC photo counts as iPhone). A Live Photo's other half
keeps its name too, so the pair stays together.

- Only the file's dates and name change; the photo or video itself is never
  rewritten.
- A renamed photo takes its same-name partner files (a `.MOV`, an `.AAE`
  edit file or an `.XMP` sidecar) along to the new name.
- A name already in use gets ` (1)` added; nothing is overwritten.
- A date that differs by a whole time-zone step from a photo without a
  recorded time zone isn't reported: it's usually right, just taken in
  another zone.
- "Undo last fix" puts back the previous names and dates (the log is
  `.dif_fix_log.json`, git-ignored). A file edited after the fix is left
  alone.
- Created dates are set on macOS and Windows. Linux has no settable created
  date, so only the modified date changes there.

## External drives that come back somewhere else

External drives don't always mount at the same path: on Windows a drive can
come back as `E:` instead of `D:`; on macOS it mounts at `/Volumes/<name>`,
which changes if you rename the drive or plug in two drives with the same
name (`/Volumes/My Passport 1`). Caches and the move log remember each
drive's ID (the volume serial number on Windows, the volume UUID on macOS),
so rescans still reuse their cached hashes and "Revert moved files" still
finds your files at the drive's new location.

## Rescans are faster automatically

Every scan writes its own hash cache file under `.dif_cache/`, named after
the exact set of folders you scanned (so scanning the same folders again
always finds and reuses the same cache file). Each entry records a file's
size, modified time, and its hash(es), so a later scan of those same folders
recognizes any unchanged file straight from the cache instead of re-reading
and re-hashing it — only new or modified files cost scan time. The results
screen always shows a "Re-used from previous scan" count (0 the first time
you scan a given folder set) plus the path to the cache file it used.

If you scan an overlapping-but-different set of folders (e.g. just a
subfolder of something you scanned before, or the same drive remounted at a
slightly different path), the "Cached scans" section above the Start Scan
button lists every cache file you've built so far — which folders it covers,
how many files, and when it was last updated. Check any of those before
starting a scan to pull their hashes in as a warm start, so files identical
to ones you've already hashed are recognized immediately even though this is
technically a "new" folder combination.

Cache files only ever store paths, sizes, modified times, and hashes — never
file contents or thumbnails — so they're safe to delete, back up, or ignore.
Deleting `.dif_cache/` entirely just resets everything; the next scan of any
folder rebuilds its cache from scratch.

## Bulk-moving duplicates from the command line

`move_cached_duplicates.py` is a standalone script (double-click launchers:
`move_cached_duplicates.command` on macOS, `move_cached_duplicates.bat` on
Windows) that reuses everything already in `.dif_cache/`
to move exact duplicates straight to a folder of your choice, without
opening the browser app. Its moves are recorded in the same move log as the
app's, so "Revert moved files" in the app can undo them (pass `--no-log` to
skip that). It merges *every* cache file it finds, so unlike a
single scan in the app, it also catches duplicates between two different
scans (e.g. the same photo saved under both a "Pictures" folder and an
"iPhone backup" folder you scanned separately).

```bash
# macOS / Linux
python3 move_cached_duplicates.py --dest "/Volumes/Backup/DuplicatesToReview"  # move all-but-newest copy of each duplicate
python3 move_cached_duplicates.py --dest ~/Dupes --dry-run                      # preview only, moves nothing
python3 move_cached_duplicates.py --dest ~/Dupes --keep oldest                  # keep the oldest copy instead
python3 move_cached_duplicates.py --list                                        # just list cached scans, no moving
```

```bat
:: Windows
python move_cached_duplicates.py --dest "D:\DuplicatesToReview"
python move_cached_duplicates.py --dest "D:\Dupes" --dry-run
python move_cached_duplicates.py --dest "D:\Dupes" --keep oldest
python move_cached_duplicates.py --list
```

Double-clicking `move_cached_duplicates.command` (macOS) or
`move_cached_duplicates.bat` (Windows) runs it interactively (it'll prompt
for a destination folder) and keeps the window open afterward so you can
read the summary. Both launchers also accept the same arguments as the
`.py` file and use the app's `venv` Python if there is one. It only needs
the Python standard library - no `pip install` required.

A couple of things worth knowing:

- **Run it on the same kind of machine that built the cache.** Cache files
  store absolute paths, so a cache built on a Mac (`/Volumes/...`) means
  nothing on Windows (`D:\...`) and vice versa. On each machine, scan your
  folders through the browser app first, then run this script there.
- **Coverage caveat:** a file only gets a cached hash if it shared its file
  size with at least one other file during the scan that originally cached
  it (that's the only time the app bothers hashing anything). A file that
  was completely alone - no same-size sibling - in every scan that ever
  touched it won't be in the cache and can't be matched here. This makes the
  script very fast, but it isn't a fully exhaustive substitute for a real
  scan covering all the relevant folders together in one pass.
- **Safety check:** every candidate duplicate the cache turns up is
  re-verified against the live file before anything is moved - it must
  still exist, match its cached size, and (unless you pass `--trust-cache`
  for speed) re-hash to the same value - since a file can change on disk
  after it was cached. Anything that fails this check is skipped and
  reported, not moved.
- Name collisions at the destination are handled the same way as "Move
  Selected…" in the app: renamed to `photo (1).jpg`, `photo (2).jpg`, etc.,
  never overwritten.
- Copies already inside the destination folder (from an earlier run) are
  ignored, so the last copy in your library is never moved out. Two cached
  paths that point at the same physical file (a symlink, hard link, or a
  different letter case on Windows/macOS drives) aren't treated as
  duplicates of each other. Empty files are ignored.

## Notes & limitations

- **Exact duplicates** are found via SHA-256 content hashing, so they're
  100% reliable (byte-for-byte identical files, regardless of filename).
- **Similar images** use perceptual hashing on downscaled grayscale
  versions, which catches resizes, re-saves/compression, and minor edits,
  but not, e.g., heavily cropped or rotated versions of a photo.
- **Photo-only filtering** is a heuristic (image dimensions + filename hints
  + known junk folders). It can occasionally skip a genuinely small photo,
  or (rarely) let through a large graphic that isn't a photo. Turn off
  "Only scan actual photos" if you want everything included.
- Similar-photo comparison is exact at any library size: every photo's hash
  is compared against every other one (vectorised with numpy, so tens of
  thousands of photos take seconds, not hours).
- The same file reached through two paths (symlink, hard link, or a
  different letter case on a case-insensitive drive) is counted once, so it
  is never reported as a duplicate of itself. Empty (0-byte) files are
  skipped.
- Deletion is permanent (`os.remove`) — files are not sent to the system
  trash/recycle bin. Review selections carefully before confirming. If you'd
  rather not delete anything yet, use "Move Selected…" to set duplicates
  aside in another folder first.
- Video support today is limited to exact-duplicate detection (identical
  files). Detecting visually-similar videos (e.g. same footage at a
  different resolution or re-encode) would need frame-sampling and is a
  natural next step if you want it added.
- The native folder picker uses `osascript` (macOS), PowerShell (Windows),
  or `zenity`/`kdialog` (Linux). If none of those are available on your
  system, use the path input field instead.
- The scan reads files to hash them but never modifies anything except
  files you explicitly select for deletion, moving, or fixing dates & names.
- The app only listens on `127.0.0.1:5050` and rejects requests from other
  websites open in your browser (checked via the `Host` and `Origin`
  headers), so a web page can't use it to read or delete your files.
