# Duplicate Image Finder

A local, browser-based app that scans folders on your local or external drives
for duplicate and visually-similar images, and (optionally) exact-duplicate
videos. Everything runs on your own machine — no files or file paths are
uploaded anywhere.

## Setup

Requires Python 3.9+. Dependencies are installed into a virtual environment
so they stay isolated from the rest of your system's Python.

**macOS / Linux**

```bash
cd duplicate-image-finder
./run.sh
```

**Windows**

```bat
cd duplicate-image-finder
run.bat
```

Either script creates a `venv/` folder the first time you run it, installs
the dependencies into it, and starts the app. Later runs reuse the same
venv (skipping the install step) and just launch the app.

If you'd rather do it by hand:

```bash
python3 -m venv venv
source venv/bin/activate        # Windows: venv\Scripts\activate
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
     UI sprites, and cached thumbnails, plus known non-photo folders
     (`node_modules`, `AppData`, `Program Files`, caches, etc.), so results
     only show your real pictures.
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
   trash/recycle bin). Or click "Move Selected…" to relocate the checked
   files into a different folder instead — type a path or click "Browse…"
   to pick one; if a file with the same name already exists there, the moved
   copy is renamed (e.g. `photo (1).jpg`) rather than overwriting it. Click
   "Export CSV" for a report you can review or archive.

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

`move_cached_duplicates.py` is a standalone script (Windows batch wrapper:
`move_cached_duplicates.bat`) that reuses everything already in `.dif_cache/`
to move exact duplicates straight to a folder of your choice, without
opening the browser app. It merges *every* cache file it finds, so unlike a
single scan in the app, it also catches duplicates between two different
scans (e.g. the same photo saved under both a "Pictures" folder and an
"iPhone backup" folder you scanned separately).

```bash
python move_cached_duplicates.py --dest "D:\DuplicatesToReview"      # move all-but-newest copy of each duplicate
python move_cached_duplicates.py --dest "D:\Dupes" --dry-run          # preview only, moves nothing
python move_cached_duplicates.py --dest "D:\Dupes" --keep oldest      # keep the oldest copy instead
python move_cached_duplicates.py --list                              # just list cached scans, no moving
```

Double-clicking `move_cached_duplicates.bat` on Windows runs it interactively
(it'll prompt for a destination folder) and keeps the window open afterward
so you can read the summary. It only needs the Python standard library - no
`pip install` required.

A couple of things worth knowing:

- **Run it on the same machine that built the cache.** Cache files store
  absolute paths, so a cache built by scanning your Mac's drives won't mean
  anything on a Windows laptop. To use this on Windows, run `run.bat` there
  first to scan your Windows folders through the browser app (building
  Windows-path cache files), then run this script on that same machine.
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
- For very large photo collections (30,000+ images) in a single scan,
  similarity comparison switches to a faster approximate mode (bucketing by
  hash prefix) that may miss a small number of borderline matches, in
  exchange for not taking hours to run.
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
  files you explicitly select for deletion or move.
