"""
Duplicate Image Finder
-----------------------
A local, browser-based tool for finding duplicate and visually-similar
images (and, for now, exact-duplicate videos) across local and external
drives. Runs entirely on your machine - nothing is uploaded anywhere.

Run with:  python app.py
Then open: http://127.0.0.1:5050
"""
import os
import io
import re
import csv
import json
import sys
import time
import uuid
import shutil
import ctypes
import hashlib
import string
import threading
import datetime
import subprocess
import webbrowser
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template

try:
    from PIL import Image
    # These are the user's own local photos, not untrusted uploads, so the
    # "decompression bomb" guard (which warns/errors on very large images,
    # e.g. panoramas or big scans) just adds noise here - disable it.
    Image.MAX_IMAGE_PIXELS = None
except ImportError:
    Image = None

try:
    import imagehash
except ImportError:
    imagehash = None

# Optional HEIC/HEIF support if the user has pillow-heif installed.
try:
    import pillow_heif
    pillow_heif.register_heif_opener()
    HEIC_SUPPORTED = True
except ImportError:
    HEIC_SUPPORTED = False

IMAGE_EXTS = {".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tiff", ".tif", ".webp", ".heic", ".heif"}
VIDEO_EXTS = {".mp4", ".mov", ".avi", ".mkv", ".webm", ".m4v", ".wmv", ".flv"}

# Real photos are almost always well above this on both dimensions; app
# icons, favicons, UI sprites, and cached thumbnails usually aren't.
MIN_PHOTO_DIMENSION = 150

# Name fragments that strongly suggest "this is a UI asset, not a photo".
ICON_NAME_HINTS = ("icon", "favicon", "logo", "sprite", "avatar", "emoji", "badge", "wordmark")

# Directories that are never someone's photo library - skip them outright
# so app/system clutter never shows up as "duplicate photos".
JUNK_DIR_NAMES = {
    "node_modules", ".git", ".svn", "__pycache__", ".cache", ".thumbnails",
    "@eadir", ".trash", "$recycle.bin", "system volume information",
    "program files", "program files (x86)", "programdata", "windows",
    "appdata", "site-packages", "dist-info", "egg-info",
}

PORT = 5050

app = Flask(__name__)

JOBS = {}
JOBS_LOCK = threading.Lock()

# On-disk hash caches, one file per unique set of scanned root folders, kept
# under .dif_cache/ next to app.py. Each cache file is a dict keyed by
# absolute path, recording the file's size/mtime at hash time plus its
# sha256 (exact-dup check) and/or phash (similarity check), so a later scan
# of the same folders can skip re-reading/re-hashing anything unchanged -
# the bulk of the time cost on a rescan. .dif_cache/index.json tracks which
# folders each cache file belongs to, when it was created/updated, and how
# many files it covers, so past scans (and their cache files) can be listed
# and picked from when warm-starting a new scan of related folders.
CACHE_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".dif_cache")
CACHE_INDEX_PATH = os.path.join(CACHE_DIR, "index.json")
CACHE_LOCK = threading.Lock()


# --- Windows volume identity (drive-letter auto-remap) -------------------
# External drives can come back under a different letter (D: -> E:). We tag
# each cache and move batch with the volume SERIAL of the drives involved, so
# we can find wherever that same physical volume is mounted now and remap the
# stored paths' drive letter. On non-Windows these all no-op gracefully.
def drive_of(path):
    """'D:' from 'D:\\a\\b', or '' if the path has no drive letter."""
    if len(path) >= 2 and path[1] == ":":
        return path[:2].upper()
    return ""


def swap_drive(path, new_letter):
    """Replace the leading 'X:' of path with new_letter (e.g. 'E:')."""
    if len(path) >= 2 and path[1] == ":":
        return new_letter + path[2:]
    return path


def volume_serial(drive_letter):
    """Volume serial number for a drive like 'D:' (stable across re-plugs and
    letter changes). None if it can't be read / not on Windows."""
    if not drive_letter:
        return None
    try:
        serial = ctypes.c_ulong(0)
        ok = ctypes.windll.kernel32.GetVolumeInformationW(
            ctypes.c_wchar_p(drive_letter + "\\"), None, 0,
            ctypes.byref(serial), None, None, None, 0)
        return serial.value if ok else None
    except Exception:
        return None  # non-Windows or unreadable


def drive_serials():
    """{serial: 'X:'} for every currently-mounted drive letter."""
    out = {}
    for c in string.ascii_uppercase:
        root = f"{c}:\\"
        if os.path.exists(root):
            s = volume_serial(f"{c}:")
            if s is not None:
                out[s] = f"{c}:"
    return out


def volumes_for_paths(paths):
    """{'D:': serial, ...} for the drive letters used by the given paths."""
    vols = {}
    for p in paths:
        d = drive_of(p)
        if d and d not in vols:
            s = volume_serial(d)
            if s is not None:
                vols[d] = s
    return vols


def remap_path(path, volumes, serials=None):
    """If path's drive letter now points at a different volume, move it to
    whatever letter currently holds the serial it was recorded under. Returns
    the path unchanged when no remap is needed/possible."""
    if not volumes:
        return path
    d = drive_of(path)
    if not d:
        return path
    recorded_serial = volumes.get(d)
    if recorded_serial is None:
        return path
    if serials is None:
        serials = drive_serials()
    cur_letter = serials.get(recorded_serial)
    if cur_letter and cur_letter != d:
        return swap_drive(path, cur_letter)
    return path


def cache_id_for_roots(roots):
    key = "|".join(sorted(os.path.normpath(r) for r in roots))
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def cache_file_path(cache_id):
    return os.path.join(CACHE_DIR, f"{cache_id}.json")


def load_cache_file(cache_id):
    try:
        with open(cache_file_path(cache_id), "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cache_file(cache_id, data):
    with CACHE_LOCK:
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            tmp_path = cache_file_path(cache_id) + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(data, f)
            os.replace(tmp_path, cache_file_path(cache_id))
        except OSError:
            pass  # the cache is a pure speed optimization - never fail a scan over it


def load_cache_index():
    try:
        with open(CACHE_INDEX_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_cache_index(index):
    with CACHE_LOCK:
        try:
            os.makedirs(CACHE_DIR, exist_ok=True)
            tmp_path = CACHE_INDEX_PATH + ".tmp"
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(index, f, indent=2)
            os.replace(tmp_path, CACHE_INDEX_PATH)
        except OSError:
            pass


def _roots_signature(roots, vols):
    """A drive-letter-independent fingerprint of a root set: sorted
    (volume-serial, path-without-drive) pairs. Returns None if any root's
    volume serial is unknown (so we don't risk a wrong match)."""
    sig = []
    for r in roots:
        d = drive_of(r)
        serial = vols.get(d) if vols else None
        if serial is None:
            return None
        sig.append((serial, os.path.normpath(r)[2:].lower()))
    return sorted(sig)


def try_migrate_cache(roots, target_cache_id):
    """If this root set is the same physical volume(s) as a previously-cached
    scan that used different drive letters, migrate that cache to the current
    letters (rewrite every path + the index entry) and return its data.
    Returns None when there's nothing to migrate."""
    cur_vols = volumes_for_paths(roots)
    cur_sig = _roots_signature(roots, cur_vols)
    if not cur_sig:
        return None
    index = load_cache_index()
    serials = drive_serials()
    for old_id, meta in list(index.items()):
        if old_id == target_cache_id:
            continue
        old_vols = meta.get("volumes")
        old_roots = meta.get("roots", [])
        if not old_vols or not old_roots:
            continue
        if _roots_signature(old_roots, old_vols) != cur_sig:
            continue
        # Same volumes + same relative roots -> relocate the old cache.
        old_data = load_cache_file(old_id)
        new_data = {remap_path(p, old_vols, serials): e for p, e in old_data.items()}
        save_cache_file(target_cache_id, new_data)
        new_meta = dict(meta)
        new_meta["roots"] = [remap_path(r, old_vols, serials) for r in old_roots]
        new_meta["volumes"] = volumes_for_paths(new_meta["roots"])
        index.pop(old_id, None)
        index[target_cache_id] = new_meta
        save_cache_index(index)
        # Non-destructive: leave the old cache FILE on disk (orphaned) so a
        # mistaken remap can never lose hash data - only the index entry moves.
        return new_data
    return None


# --- Move log (undo/revert of file moves) --------------------------------
# Every /api/move batch is recorded here so the UI can put files back where
# they came from. Stored next to the caches; survives app restarts.
MOVE_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".dif_move_log.json")
MOVE_LOG_LOCK = threading.Lock()
DEFAULT_MOVE_DEST = r"E:\DuplicatesToReview"


def read_move_log():
    try:
        with open(MOVE_LOG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def write_move_log(batches):
    with MOVE_LOG_LOCK:
        try:
            tmp = MOVE_LOG_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(batches, f, indent=2)
            os.replace(tmp, MOVE_LOG_PATH)
        except OSError:
            pass


def append_move_batch(dest, moves):
    """moves is a list of {"from":..., "to":...} dicts."""
    if not moves:
        return
    # Record the volume serial of every drive letter involved so a revert can
    # still find the files if a drive later comes back under a new letter.
    all_paths = [dest] + [m["from"] for m in moves] + [m["to"] for m in moves]
    batches = read_move_log()
    batches.append({
        "id": str(uuid.uuid4()),
        "time": time.time(),
        "dest": dest,
        "moves": moves,
        "volumes": volumes_for_paths(all_paths),
    })
    write_move_log(batches)


def job_log(job, msg, cap=60):
    """Append a line to a job's rolling per-file log (keeps only the last
    `cap` entries so status polling stays cheap)."""
    lg = job.setdefault("log", [])
    lg.append(msg)
    if len(lg) > cap:
        del lg[:-cap]


# --- Background file operations (move / delete / revert) -----------------
# These run in a thread like scanning does, so the UI can show a live
# per-file progress log instead of blocking on one big request.
def run_move(job_id, paths, dest):
    job = JOBS[job_id]
    job["status"] = "running"
    job["total"] = len(paths)
    moved, failed = [], []
    try:
        os.makedirs(dest, exist_ok=True)
    except OSError as e:
        job["status"] = "error"
        job["error"] = f"Could not create destination: {e}"
        return
    for p in paths:
        if job.get("cancel"):
            break
        job["current"] = p
        try:
            base = os.path.basename(p)
            target = os.path.join(dest, base)
            if os.path.abspath(target) == os.path.abspath(p):
                failed.append({"path": p, "error": "source and destination are the same"})
                job["failed"] += 1
                job_log(job, f"SKIP (same location): {base}")
            else:
                if os.path.exists(target):
                    stem, ext = os.path.splitext(base)
                    i = 1
                    while os.path.exists(target):
                        target = os.path.join(dest, f"{stem} ({i}){ext}")
                        i += 1
                shutil.move(p, target)
                moved.append({"from": p, "to": target})
                job["ok"] += 1
                job_log(job, f"moved: {p}")
        except OSError as e:
            failed.append({"path": p, "error": str(e)})
            job["failed"] += 1
            job_log(job, f"FAILED: {p} ({e})")
        job["done"] += 1
    append_move_batch(dest, moved)
    job["failed_list"] = failed
    job["dest"] = dest
    job["status"] = "done"


def run_delete(job_id, paths):
    job = JOBS[job_id]
    job["status"] = "running"
    job["total"] = len(paths)
    failed = []
    for p in paths:
        if job.get("cancel"):
            break
        job["current"] = p
        try:
            os.remove(p)
            job["ok"] += 1
            job_log(job, f"deleted: {p}")
        except OSError as e:
            failed.append({"path": p, "error": str(e)})
            job["failed"] += 1
            job_log(job, f"FAILED: {p} ({e})")
        job["done"] += 1
    job["failed_list"] = failed
    job["status"] = "done"


def run_revert(job_id, batch_id=None):
    job = JOBS[job_id]
    batches = read_move_log()
    if not batches:
        job["status"] = "error"
        job["error"] = "Nothing to revert."
        return
    # Pick the batch to revert: a specific one by id, or the most recent.
    if batch_id:
        idx = next((i for i, b in enumerate(batches) if b.get("id") == batch_id), None)
        if idx is None:
            job["status"] = "error"
            job["error"] = "That move batch no longer exists."
            return
    else:
        idx = len(batches) - 1
    batch = batches[idx]
    moves = batch.get("moves", [])
    vols = batch.get("volumes") or {}
    serials = drive_serials() if vols else None
    job["status"] = "running"
    job["total"] = len(moves)
    failed, reverted_tos = [], set()
    for m in moves:
        if job.get("cancel"):
            break
        orig_to = m.get("to")
        src = remap_path(orig_to, vols, serials)       # where the file sits now
        dst = remap_path(m.get("from"), vols, serials)  # original location (current letter)
        job["current"] = dst
        try:
            if not os.path.isfile(src):
                failed.append({"path": src, "error": "file no longer at the destination"})
                job["failed"] += 1
                job_log(job, f"MISSING: {src}")
            elif os.path.exists(dst):
                failed.append({"path": dst, "error": "original location already occupied"})
                job["failed"] += 1
                job_log(job, f"OCCUPIED: {dst}")
            else:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(src, dst)
                reverted_tos.add(orig_to)
                job["ok"] += 1
                job_log(job, f"restored: {dst}")
        except OSError as e:
            failed.append({"path": src, "error": str(e)})
            job["failed"] += 1
            job_log(job, f"FAILED: {src} ({e})")
        job["done"] += 1
    remaining = [m for m in moves if m.get("to") not in reverted_tos]
    if remaining:
        batch["moves"] = remaining
        batches[idx] = batch
    else:
        del batches[idx]
    write_move_log(batches)
    job["failed_list"] = failed
    job["status"] = "done"


def run_revert_all(job_id):
    """Reverts every pending move batch in one job (newest first)."""
    job = JOBS[job_id]
    batches = read_move_log()
    if not batches:
        job["status"] = "error"
        job["error"] = "Nothing to revert."
        return
    all_moves = [(b, m) for b in reversed(batches) for m in b.get("moves", [])]
    serials = drive_serials()
    job["status"] = "running"
    job["total"] = len(all_moves)
    failed, reverted_ids = [], set()
    for b, m in all_moves:
        if job.get("cancel"):
            break
        vols = b.get("volumes") or {}
        src = remap_path(m.get("to"), vols, serials)
        dst = remap_path(m.get("from"), vols, serials)
        job["current"] = dst
        try:
            if not os.path.isfile(src):
                failed.append({"path": src, "error": "file no longer at the destination"})
                job["failed"] += 1
                job_log(job, f"MISSING: {src}")
            elif os.path.exists(dst):
                failed.append({"path": dst, "error": "original location already occupied"})
                job["failed"] += 1
                job_log(job, f"OCCUPIED: {dst}")
            else:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(src, dst)
                reverted_ids.add(id(m))
                job["ok"] += 1
                job_log(job, f"restored: {dst}")
        except OSError as e:
            failed.append({"path": src, "error": str(e)})
            job["failed"] += 1
            job_log(job, f"FAILED: {src} ({e})")
        job["done"] += 1
    # Keep only moves that were NOT successfully reverted.
    new_batches = []
    for b in batches:
        rem = [m for m in b.get("moves", []) if id(m) not in reverted_ids]
        if rem:
            b["moves"] = rem
            new_batches.append(b)
    write_move_log(new_batches)
    job["failed_list"] = failed
    job["status"] = "done"


def run_revert_paths(job_id, paths):
    """Reverts only the moves whose original ('from') path is in `paths` -
    used by the per-group 'Revert moved' button."""
    job = JOBS[job_id]
    want = set(paths)
    batches = read_move_log()
    targets = [(b, m) for b in batches for m in b.get("moves", []) if m.get("from") in want]
    if not targets:
        job["status"] = "error"
        job["error"] = "Those files are not in the move log."
        return
    serials = drive_serials()
    job["status"] = "running"
    job["total"] = len(targets)
    failed, done_ids = [], set()
    for b, m in targets:
        if job.get("cancel"):
            break
        vols = b.get("volumes") or {}
        src = remap_path(m.get("to"), vols, serials)
        dst = remap_path(m.get("from"), vols, serials)
        job["current"] = dst
        try:
            if not os.path.isfile(src):
                failed.append({"path": src, "error": "file no longer at the destination"})
                job["failed"] += 1
                job_log(job, f"MISSING: {src}")
            elif os.path.exists(dst):
                failed.append({"path": dst, "error": "original location already occupied"})
                job["failed"] += 1
                job_log(job, f"OCCUPIED: {dst}")
            else:
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(src, dst)
                done_ids.add(id(m))
                job["ok"] += 1
                job_log(job, f"restored: {dst}")
        except OSError as e:
            failed.append({"path": src, "error": str(e)})
            job["failed"] += 1
            job_log(job, f"FAILED: {src} ({e})")
        job["done"] += 1
    new_batches = []
    for b in batches:
        rem = [m for m in b.get("moves", []) if id(m) not in done_ids]
        if rem:
            b["moves"] = rem
            new_batches.append(b)
    write_move_log(new_batches)
    job["failed_list"] = failed
    job["status"] = "done"


def start_op_job(kind, target, *args):
    job_id = str(uuid.uuid4())
    with JOBS_LOCK:
        JOBS[job_id] = {"status": "starting", "cancel": False, "kind": kind,
                        "total": 0, "done": 0, "ok": 0, "failed": 0, "log": [], "current": ""}
    threading.Thread(target=target, args=(job_id, *args), daemon=True).start()
    return job_id


# --- Organize into Year\YYYY-MM Event folders ----------------------------
# Folder names that are device dumps / generic containers, not events.
GENERIC_FOLDERS = {
    "storage", "pictures", "picture", "photos", "photo", "images", "image", "camera",
    "dcim", "iphone", "iphonedata", "iphone data", "movies", "movie", "videos", "video",
    "downloads", "download", "screenshots", "screenshot", "whatsapp", "viber", "messenger",
    "telegram", "instagram", "facebook", "backup", "backups", "new folder", "untitled",
    "samsung a31", "iphone 8 photos", "iphone pics",
}
_DATE_FROM_NAME = re.compile(r"(19|20)\d{2}[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])")
_EXIF_DATE = re.compile(r"^(\d{4}):(\d{2}):(\d{2})")
_BRACKET = re.compile(r"\s*[\[(].*?[\])]\s*$")           # trailing "[July 2017]"
_DCIM_SUB = re.compile(r"^\d{3}[a-z_]", re.I)            # 107_FUJI, 100GOPRO
_DATEISH = re.compile(r"^(19|20)\d{2}([-_. ]|$)")        # 2019-08-22, 2020...
MIN_VALID_YEAR = 2000


def exif_date(path):
    """Capture date (datetime) from a JPEG/HEIC's EXIF, or None."""
    if Image is None:
        return None
    try:
        with Image.open(path) as im:
            ex = im.getexif()
            if not ex:
                return None
            # 36867 DateTimeOriginal, 306 DateTime
            for tag in (36867, 306):
                val = ex.get(tag)
                if val:
                    m = _EXIF_DATE.match(str(val))
                    if m:
                        y, mo, d = (int(x) for x in m.groups())
                        if y >= MIN_VALID_YEAR:
                            return datetime.datetime(y, mo, max(1, d))
    except Exception:
        pass
    return None


def date_from_name(path):
    m = _DATE_FROM_NAME.search(os.path.basename(path))
    if m:
        try:
            y, mo, d = int(m.group(0)[:4]), int(m.group(2)), int(m.group(3))
            if y >= MIN_VALID_YEAR:
                return datetime.datetime(y, mo, d)
        except ValueError:
            return None
    return None


def capture_date(path, is_img, mtime):
    """Best capture date. Filename date FIRST (free - phone cameras name files
    by capture time), then EXIF (opens the image, so only when needed), then
    file mtime if plausible."""
    d = date_from_name(path)
    if d:
        return d
    if is_img:
        d = exif_date(path)
        if d:
            return d
    try:
        dt = datetime.datetime.fromtimestamp(mtime)
        if dt.year >= MIN_VALID_YEAR:
            return dt
    except (OverflowError, OSError, ValueError):
        pass
    return None


def event_name_from_path(path, root):
    """Pull an event/location label from the deepest meaningful folder BELOW
    the scanned root (e.g. 'Singapore [July 2017]' -> 'Singapore'). None for
    device dumps / date folders / the root itself."""
    try:
        rel = os.path.relpath(os.path.dirname(path), root)
    except ValueError:
        return None
    if rel in (".", ""):
        return None
    parts = [p for p in rel.split(os.sep) if p not in ("", ".", "..")]
    for name in reversed(parts):
        base = _BRACKET.sub("", name).strip()
        low = base.lower()
        if not base or low in GENERIC_FOLDERS:
            continue
        if _DATEISH.match(base) or _DCIM_SUB.match(base):
            continue
        if not re.search(r"[a-z]", base, re.I):  # needs at least one letter
            continue
        if re.search(r"samsung|iphone|ipad|pixel|galaxy|redmi|huawei|oppo|vivo", low) \
                and re.search(r"\bultra\b|\bplus\b|\bpro\b|\d", low):
            continue  # device model folder, not an event
        return base
    return None


def sanitize_folder(name):
    return re.sub(r'[<>:"/\\|?*]', "", name).strip().rstrip(".") or "Untitled"


def month_bucket(cache_data, path, is_img, size, mtime):
    """'YYYY-MM' capture month for a file, or '' if unknown. Cached (keyed by
    path+size+mtime) so previewing the same folders again - or a folder already
    scanned - skips the EXIF read entirely."""
    ym = get_cached_hash(cache_data, path, size, mtime, "ym")
    if ym is None:
        dt = capture_date(path, is_img, mtime)
        ym = f"{dt.year:04d}-{dt.month:02d}" if dt else ""
        set_cached_hash(cache_data, path, size, mtime, ym=ym)
    return ym


def build_organize_plan(job, roots, target_root):
    """Walk roots, assign each media file to Year\\YYYY-MM[ Event]. Returns
    (moves, folders_summary). Files without a reliable date go to _Unknown date.
    Capture months are cached so a repeat preview is fast."""
    cache_id = cache_id_for_roots(roots)
    cache_data = load_cache_file(cache_id)
    seen, moves = set(), []
    folders = {}  # target_dir -> {count, size}
    for root in roots:
        for dirpath, dirnames, filenames in os.walk(root):
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and not is_junk_dir(d)]
            for fn in filenames:
                ext = os.path.splitext(fn)[1].lower()
                if ext not in IMAGE_EXTS and ext not in VIDEO_EXTS:
                    continue
                full = os.path.join(dirpath, fn)
                norm = os.path.normcase(os.path.abspath(full))
                if norm in seen:
                    continue
                seen.add(norm)
                job["found"] = len(seen)
                job["current"] = full
                try:
                    st = os.stat(full)
                except OSError:
                    continue
                is_img = ext in IMAGE_EXTS
                ym = month_bucket(cache_data, full, is_img, st.st_size, st.st_mtime)
                if not ym:
                    sub = "_Unknown date"
                else:
                    year = ym[:4]
                    ev = event_name_from_path(full, root)
                    sub = os.path.join(year, f"{ym} {sanitize_folder(ev)}" if ev else ym)
                target_dir = os.path.join(target_root, sub)
                # avoid moving a file that's already in its target
                if os.path.normcase(os.path.abspath(dirpath)) == os.path.normcase(os.path.abspath(target_dir)):
                    continue
                moves.append({"from": full, "dir": target_dir, "name": fn})
                f = folders.setdefault(target_dir, {"count": 0, "size": 0})
                f["count"] += 1
                f["size"] += st.st_size
            if job.get("cancel"):
                raise Cancelled()
    save_cache_file(cache_id, cache_data)  # persist the ym cache for next time
    summary = [{"dir": d, "count": v["count"], "size": v["size"]} for d, v in folders.items()]
    summary.sort(key=lambda x: x["dir"])
    return moves, summary


def run_organize_plan(job_id, roots, target_root):
    job = JOBS[job_id]
    job["status"] = "scanning"
    job["phase"] = "planning"
    job["found"] = 0
    try:
        moves, summary = build_organize_plan(job, roots, target_root)
        job["plan"] = {"moves": moves, "target_root": target_root}
        job["result"] = {"folders": summary, "total_files": len(moves), "folder_count": len(summary)}
        job["status"] = "done"
    except Cancelled:
        job["status"] = "cancelled"
    except Exception as e:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = str(e)


def run_organize_apply(job_id, plan):
    job = JOBS[job_id]
    moves_in = plan.get("moves", [])
    job["status"] = "running"
    job["total"] = len(moves_in)
    moved, failed = [], []
    for m in moves_in:
        if job.get("cancel"):
            break
        src, target_dir, name = m["from"], m["dir"], m["name"]
        job["current"] = src
        try:
            if not os.path.isfile(src):
                failed.append({"path": src, "error": "file no longer exists"})
                job["failed"] += 1
                job["done"] += 1
                continue
            os.makedirs(target_dir, exist_ok=True)
            target = os.path.join(target_dir, name)
            if os.path.exists(target):
                stem, ext = os.path.splitext(name)
                i = 1
                while os.path.exists(target):
                    target = os.path.join(target_dir, f"{stem} ({i}){ext}")
                    i += 1
            shutil.move(src, target)
            moved.append({"from": src, "to": target})
            job["ok"] += 1
            job_log(job, f"organized: {src}")
        except OSError as e:
            failed.append({"path": src, "error": str(e)})
            job["failed"] += 1
            job_log(job, f"FAILED: {src} ({e})")
        job["done"] += 1
    append_move_batch(plan.get("target_root", ""), moved)  # revertable like any move
    try:
        carry_hashes_to_organized(plan.get("target_root", ""), moved)
    except Exception:
        pass  # cache carry-over is an optimization - never fail the organize
    job["failed_list"] = failed
    job["status"] = "done"


def carry_hashes_to_organized(target_root, moved):
    """After organizing, copy each moved file's cached hash entry to its NEW
    path in a cache keyed to the target root, so a later scan of the organized
    folder reuses the hashes (size+mtime are preserved by the move) instead of
    re-hashing. Purely additive - existing caches are left untouched."""
    if not target_root or not moved:
        return
    index = load_cache_index()
    src_caches = [load_cache_file(cid) for cid in index]
    tid = cache_id_for_roots([target_root])
    tdata = load_cache_file(tid)
    added = 0
    for m in moved:
        for data in src_caches:
            entry = data.get(m["from"])
            if entry is not None:
                tdata[m["to"]] = entry
                added += 1
                break
    if not added:
        return
    save_cache_file(tid, tdata)
    now = time.time()
    prev = index.get(tid, {})
    roots = prev.get("roots") or [target_root]
    if target_root not in roots:
        roots = roots + [target_root]
    index[tid] = {
        "roots": roots,
        "created": prev.get("created", now),
        "updated": now,
        "last_used": now,
        "file_count": len(tdata),
        "volumes": volumes_for_paths(roots),
    }
    save_cache_index(index)


def get_cached_hash(cache_data, path, size, mtime, kind):
    """kind is 'sha256' or 'phash'. Returns the cached value, or None if
    there's no entry yet, or the file's size/mtime no longer match what was
    cached (i.e. the file was modified/replaced since we last hashed it)."""
    entry = cache_data.get(path)
    if not entry or entry.get("size") != size or abs(entry.get("mtime", 0) - mtime) > 1e-6:
        return None
    return entry.get(kind)


def set_cached_hash(cache_data, path, size, mtime, **kwargs):
    entry = cache_data.get(path)
    if not entry or entry.get("size") != size or abs(entry.get("mtime", 0) - mtime) > 1e-6:
        entry = {"size": size, "mtime": mtime}
    entry.update(kwargs)
    cache_data[path] = entry


def get_image_dims(cache_data, path, size, mtime):
    """Pixel dimensions (w, h) for an image, cached like the hashes. Only read
    for files that land in a similar-image group, so it's a bounded cost.
    Returns (0, 0) if the image can't be read."""
    w = get_cached_hash(cache_data, path, size, mtime, "w")
    h = get_cached_hash(cache_data, path, size, mtime, "h")
    if w is None or h is None:
        if Image is None:
            return 0, 0
        try:
            with Image.open(path) as im:
                w, h = im.size
        except Exception:
            w, h = 0, 0
        set_cached_hash(cache_data, path, size, mtime, w=w, h=h)
    return w, h


class Cancelled(Exception):
    pass


class UnionFind:
    def __init__(self, n):
        self.parent = list(range(n))

    def find(self, x):
        while self.parent[x] != x:
            self.parent[x] = self.parent[self.parent[x]]
            x = self.parent[x]
        return x

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[ra] = rb


@app.route("/")
def index():
    return render_template(
        "index.html",
        heic_supported=HEIC_SUPPORTED,
        pillow_available=Image is not None,
        imagehash_available=imagehash is not None,
    )


def pick_folder_dialog():
    """Open a native OS "choose folder" dialog and return the selected path,
    or None if the user cancelled. Raises RuntimeError if no dialog tool is
    available on this system (e.g. headless Linux without zenity/kdialog)."""
    if sys.platform == "darwin":
        script = 'POSIX path of (choose folder with prompt "Select a folder to scan")'
        try:
            result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=300)
        except FileNotFoundError:
            raise RuntimeError("osascript is not available on this system.")
        if result.returncode != 0:
            return None  # user cancelled
        return result.stdout.strip() or None

    if sys.platform.startswith("win"):
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$f = New-Object System.Windows.Forms.FolderBrowserDialog;"
            "$f.Description = 'Select a folder to scan';"
            "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $f.SelectedPath }"
        )
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True, text=True, timeout=300,
            )
        except FileNotFoundError:
            raise RuntimeError("PowerShell is not available on this system.")
        return result.stdout.strip() or None

    # Linux / other Unix: try common GUI dialog tools.
    candidates = [
        ["zenity", "--file-selection", "--directory", "--title=Select a folder to scan"],
        ["kdialog", "--getexistingdirectory", str(Path.home())],
    ]
    for cmd in candidates:
        if shutil.which(cmd[0]):
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
            if result.returncode != 0:
                return None  # user cancelled
            return result.stdout.strip() or None
    raise RuntimeError(
        "No graphical folder picker found (tried zenity, kdialog). "
        "Type or paste the folder path instead."
    )


@app.route("/api/pick_folder", methods=["POST"])
def api_pick_folder():
    try:
        path = pick_folder_dialog()
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Folder picker failed: {e}"}), 500
    if path is None:
        return jsonify({"path": None})
    if not os.path.isdir(path):
        return jsonify({"error": "Selected path is not a folder"}), 400
    return jsonify({"path": path})


def pick_folders_dialog():
    """Like pick_folder_dialog, but lets the user select multiple folders in
    a single dialog where the OS supports it. Returns a list of paths
    (possibly empty if cancelled). Raises RuntimeError if no dialog tool is
    available on this system."""
    if sys.platform == "darwin":
        script = (
            'set thePaths to {}\n'
            'set theFolders to choose folder with prompt '
            '"Select folders to scan (Cmd-click to select multiple)" '
            'with multiple selections allowed\n'
            'repeat with f in theFolders\n'
            '    set end of thePaths to POSIX path of f\n'
            'end repeat\n'
            'set AppleScript\'s text item delimiters to linefeed\n'
            'return thePaths as text'
        )
        try:
            result = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=300)
        except FileNotFoundError:
            raise RuntimeError("osascript is not available on this system.")
        if result.returncode != 0:
            return []  # user cancelled
        out = result.stdout.strip()
        return [p for p in out.split("\n") if p]

    if sys.platform.startswith("win"):
        # The built-in FolderBrowserDialog doesn't support selecting
        # multiple folders in one go - fall back to a single selection
        # (the "Browse..." button can still be clicked repeatedly to add
        # more folders one at a time).
        ps_script = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            "$f = New-Object System.Windows.Forms.FolderBrowserDialog;"
            "$f.Description = 'Select a folder to scan';"
            "if ($f.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $f.SelectedPath }"
        )
        try:
            result = subprocess.run(
                ["powershell", "-NoProfile", "-Command", ps_script],
                capture_output=True, text=True, timeout=300,
            )
        except FileNotFoundError:
            raise RuntimeError("PowerShell is not available on this system.")
        out = result.stdout.strip()
        return [out] if out else []

    # Linux / other Unix.
    if shutil.which("zenity"):
        result = subprocess.run(
            ["zenity", "--file-selection", "--directory", "--multiple", "--separator=\n",
             "--title=Select folders to scan"],
            capture_output=True, text=True, timeout=300,
        )
        if result.returncode != 0:
            return []  # user cancelled
        out = result.stdout.strip()
        return [p for p in out.split("\n") if p]
    if shutil.which("kdialog"):
        # kdialog only supports a single folder per call.
        result = subprocess.run(
            ["kdialog", "--getexistingdirectory", str(Path.home())],
            capture_output=True, text=True, timeout=300,
        )
        if result.returncode != 0:
            return []
        out = result.stdout.strip()
        return [out] if out else []
    raise RuntimeError(
        "No graphical folder picker found (tried zenity, kdialog). "
        "Type or paste folder paths instead."
    )


@app.route("/api/pick_folders", methods=["POST"])
def api_pick_folders():
    try:
        paths = pick_folders_dialog()
    except RuntimeError as e:
        return jsonify({"error": str(e)}), 400
    except Exception as e:  # noqa: BLE001
        return jsonify({"error": f"Folder picker failed: {e}"}), 500
    valid = [p for p in paths if os.path.isdir(p)]
    invalid = [p for p in paths if p and p not in valid]
    return jsonify({"paths": valid, "invalid": invalid})


# ---------------------------------------------------------------------------
# Scan logic
# ---------------------------------------------------------------------------

def sha256_file(path, block_size=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(block_size), b""):
            h.update(chunk)
    return h.hexdigest()


def is_probably_real_photo(path):
    """Best-effort filter to exclude app icons, UI sprites, favicons, and
    cached thumbnails so only actual photos get scanned."""
    name = os.path.splitext(os.path.basename(path))[0].lower()
    if any(hint in name for hint in ICON_NAME_HINTS):
        return False
    if Image is None:
        return True  # can't check dimensions without Pillow - don't over-filter
    try:
        with Image.open(path) as im:
            w, h = im.size
        return max(w, h) >= MIN_PHOTO_DIMENSION
    except Exception:
        return True  # unreadable - let the rest of the pipeline decide


def is_junk_dir(name):
    return name.lower() in JUNK_DIR_NAMES


def run_scan(job_id, roots, options):
    job = JOBS[job_id]

    cache_id = cache_id_for_roots(roots)
    cache_data = load_cache_file(cache_id)
    if not cache_data:
        # Maybe this drive came back under a new letter - reuse the old cache.
        migrated = try_migrate_cache(roots, cache_id)
        if migrated:
            cache_data = migrated
    for extra_id in (options.get("extra_cache_ids") or []):
        if extra_id == cache_id:
            continue
        for p, entry in load_cache_file(extra_id).items():
            cache_data.setdefault(p, entry)

    try:
        job["status"] = "scanning"
        job["phase"] = "enumerating"
        job["current"] = ""
        job["log"] = []
        job["found"] = 0

        include_videos = bool(options.get("include_videos"))
        detect_similar = bool(options.get("detect_similar"))
        threshold = int(options.get("similarity_threshold", 5))

        photos_only = options.get("photos_only", True)

        # Phase 1: enumerate candidate files by extension only. The expensive
        # "is this a real photo?" check (which opens each image) is deferred to
        # the stat phase below so its result can be cached per file.
        candidates = []  # (full_path, is_image)
        seen_paths = set()  # dedupe: overlapping roots must not list a file twice
        for root in roots:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and not is_junk_dir(d)]
                for fn in filenames:
                    ext = os.path.splitext(fn)[1].lower()
                    is_img = ext in IMAGE_EXTS
                    is_vid = ext in VIDEO_EXTS and include_videos
                    if is_img or is_vid:
                        full = os.path.join(dirpath, fn)
                        norm = os.path.normcase(os.path.abspath(full))
                        if norm in seen_paths:
                            continue  # same physical file reached via another root
                        seen_paths.add(norm)
                        candidates.append((full, is_img))
                        job["current"] = full  # a file, not the folder
                        job["found"] = len(candidates)
                if job.get("cancel"):
                    raise Cancelled()

        job["phase"] = "hashing"

        # Phase 2: stat each file and (for images) apply the photo filter,
        # reusing a cached decision when the file's size+mtime are unchanged so
        # warm re-scans don't re-open every image. Bucket by size at the same
        # time - only files sharing a size can be exact duplicates.
        files = []  # (full_path, is_image) - accepted files only
        skipped_non_photo = 0
        size_map = {}
        file_meta = {}
        for full, is_img in candidates:
            try:
                stat = os.stat(full)
            except OSError:
                continue
            size, mtime = stat.st_size, stat.st_mtime
            if is_img and photos_only:
                cached_photo = get_cached_hash(cache_data, full, size, mtime, "photo")
                if cached_photo is None:
                    cached_photo = is_probably_real_photo(full)
                    set_cached_hash(cache_data, full, size, mtime, photo=cached_photo)
                if not cached_photo:
                    skipped_non_photo += 1
                    continue
            files.append((full, is_img))
            size_map.setdefault(size, []).append((full, is_img))
            file_meta[full] = {"size": size, "mtime": mtime, "is_img": is_img}

        job["total"] = len(files)
        job["scanned"] = 0

        hash_map = {}
        cache_hits = 0
        for size, group in size_map.items():
            for full, is_img in group:
                job["current"] = full
                if len(group) > 1:
                    meta = file_meta[full]
                    try:
                        h = get_cached_hash(cache_data, full, meta["size"], meta["mtime"], "sha256")
                        if h is None:
                            h = sha256_file(full)
                            set_cached_hash(cache_data, full, meta["size"], meta["mtime"], sha256=h)
                            job_log(job, f"hashed: {full}")
                        else:
                            cache_hits += 1
                            job_log(job, f"cached: {full}")
                        hash_map.setdefault(h, []).append(full)
                    except OSError:
                        pass
                job["scanned"] += 1
                if job.get("cancel"):
                    raise Cancelled()

        exact_groups = []
        for h, paths in hash_map.items():
            if len(paths) > 1:
                paths_sorted = sorted(paths, key=lambda p: file_meta[p]["mtime"])
                exact_groups.append({
                    "hash": h,
                    "files": [
                        {"path": p, "size": file_meta[p]["size"], "mtime": file_meta[p]["mtime"]}
                        for p in paths_sorted
                    ],
                })
        exact_groups.sort(key=lambda g: -(g["files"][0]["size"] * len(g["files"])))

        similar_groups = []
        if detect_similar and imagehash is not None and Image is not None:
            job["phase"] = "analyzing similarity"
            exact_dup_paths = set()
            for g in exact_groups:
                # keep the first (oldest) copy out of similarity scan noise,
                # the rest are already known exact duplicates of it.
                for f in g["files"][1:]:
                    exact_dup_paths.add(f["path"])

            img_files = [full for full, is_img in files if is_img and full not in exact_dup_paths]
            job["phash_total"] = len(img_files)
            job["phash_done"] = 0

            phashes = []
            valid_files = []
            for full in img_files:
                job["current"] = full
                try:
                    meta = file_meta[full]
                    cached_ph = get_cached_hash(cache_data, full, meta["size"], meta["mtime"], "phash")
                    if cached_ph is not None:
                        ph = imagehash.hex_to_hash(cached_ph)
                        cache_hits += 1
                    else:
                        with Image.open(full) as im:
                            iw, ih = im.size  # capture dimensions for free while open
                            im = im.convert("L").resize((32, 32))
                            ph = imagehash.phash(im, hash_size=8)
                        set_cached_hash(cache_data, full, meta["size"], meta["mtime"],
                                        phash=str(ph), w=iw, h=ih)
                    phashes.append(ph)
                    valid_files.append(full)
                    job_log(job, f"compared: {full}")
                except Exception:
                    pass
                job["phash_done"] += 1
                if job.get("cancel"):
                    raise Cancelled()

            n = len(phashes)
            uf = UnionFind(n)
            if n <= 3000:
                for i in range(n):
                    for j in range(i + 1, n):
                        if phashes[i] - phashes[j] <= threshold:
                            uf.union(i, j)
            else:
                # Approximate but much faster: only compare images whose
                # hashes share the same top 16 bits.
                buckets = {}
                for i, ph in enumerate(phashes):
                    key = int(str(ph), 16) >> 48
                    buckets.setdefault(key, []).append(i)
                for idxs in buckets.values():
                    for a in range(len(idxs)):
                        for b in range(a + 1, len(idxs)):
                            i, j = idxs[a], idxs[b]
                            if phashes[i] - phashes[j] <= threshold:
                                uf.union(i, j)

            clusters = {}
            for i in range(n):
                root_i = uf.find(i)
                clusters.setdefault(root_i, []).append(i)

            for idxs in clusters.values():
                if len(idxs) > 1:
                    idxs_sorted = sorted(idxs, key=lambda i: file_meta[valid_files[i]]["mtime"])
                    files_out = []
                    for i in idxs_sorted:
                        p = valid_files[i]
                        m = file_meta[p]
                        w, h = get_image_dims(cache_data, p, m["size"], m["mtime"])
                        files_out.append({"path": p, "size": m["size"], "mtime": m["mtime"], "w": w, "h": h})
                    similar_groups.append({"files": files_out})
            similar_groups.sort(key=lambda g: -len(g["files"]))

        wasted = sum(g["files"][0]["size"] * (len(g["files"]) - 1) for g in exact_groups)

        job["result"] = {
            "exact_groups": exact_groups,
            "similar_groups": similar_groups,
            "stats": {
                "files_scanned": len(files),
                "exact_group_count": len(exact_groups),
                "similar_group_count": len(similar_groups),
                "wasted_bytes": wasted,
                "skipped_non_photo": skipped_non_photo,
                "cache_hits": cache_hits,
                "cache_id": cache_id,
                "cache_path": cache_file_path(cache_id),
            },
        }
        job["status"] = "done"
    except Cancelled:
        job["status"] = "cancelled"
    except Exception as e:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = str(e)
    finally:
        save_cache_file(cache_id, cache_data)
        now = time.time()
        index = load_cache_index()
        prev = index.get(cache_id, {})
        index[cache_id] = {
            "roots": roots,
            "created": prev.get("created", now),
            "updated": now,
            "last_used": now,
            "file_count": len(cache_data),
            "volumes": volumes_for_paths(roots),  # for drive-letter remap
        }
        for extra_id in (options.get("extra_cache_ids") or []):
            if extra_id != cache_id and extra_id in index:
                index[extra_id]["last_used"] = now
        save_cache_index(index)


@app.route("/api/scan/start", methods=["POST"])
def api_scan_start():
    data = request.get_json(force=True) or {}
    roots = [r for r in data.get("roots", []) if os.path.isdir(r)]
    options = data.get("options", {})
    if not roots:
        return jsonify({"error": "No valid folders selected"}), 400
    job_id = str(uuid.uuid4())
    with JOBS_LOCK:
        JOBS[job_id] = {"status": "starting", "cancel": False}
    t = threading.Thread(target=run_scan, args=(job_id, roots, options), daemon=True)
    t.start()
    return jsonify({"job_id": job_id})


@app.route("/api/scan/status/<job_id>")
def api_scan_status(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return jsonify({k: v for k, v in job.items() if k != "result"})


@app.route("/api/scan/result/<job_id>")
def api_scan_result(job_id):
    job = JOBS.get(job_id)
    if not job or "result" not in job:
        return jsonify({"error": "not ready"}), 404
    return jsonify(job["result"])


@app.route("/api/scan/cancel/<job_id>", methods=["POST"])
def api_scan_cancel(job_id):
    job = JOBS.get(job_id)
    if job:
        job["cancel"] = True
    return jsonify({"ok": True})


@app.route("/api/cache/list")
def api_cache_list():
    index = load_cache_index()
    items = []
    for cid, meta in index.items():
        items.append({
            "id": cid,
            "roots": meta.get("roots", []),
            "created": meta.get("created"),
            "updated": meta.get("updated"),
            "last_used": meta.get("last_used"),
            "file_count": meta.get("file_count", 0),
            "path": cache_file_path(cid),
        })
    items.sort(key=lambda x: -(x.get("updated") or 0))
    return jsonify({"caches": items})


@app.route("/api/cache/delete", methods=["POST"])
def api_cache_delete():
    """Deletes one or more cached-scan hash files. This only removes the
    saved hashes for that folder combination - it never touches your actual
    photos/videos. The next scan of those folders just rebuilds its cache
    from scratch (a bit slower that one time)."""
    data = request.get_json(force=True) or {}
    ids = data.get("ids", [])
    index = load_cache_index()
    deleted, failed = [], []
    for cid in ids:
        try:
            path = cache_file_path(cid)
            if os.path.exists(path):
                os.remove(path)
            index.pop(cid, None)
            deleted.append(cid)
        except OSError as e:
            failed.append({"id": cid, "error": str(e)})
    save_cache_index(index)
    return jsonify({"deleted": deleted, "failed": failed})


@app.route("/api/thumbnail")
def api_thumbnail():
    path = request.args.get("path", "")
    if not path or not os.path.isfile(path) or Image is None:
        return "", 404
    try:
        with Image.open(path) as im:
            im.thumbnail((160, 160))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=70)
            buf.seek(0)
            return send_file(buf, mimetype="image/jpeg")
    except Exception:
        return "", 404


@app.route("/api/preview")
def api_preview():
    """Larger version of an image, for the side-by-side comparison modal.
    Pass ?max=N (clamped 300..2400) for the click-to-enlarge lightbox. Serves
    a server-rendered JPEG so even HEIC/HEIF display in the browser."""
    path = request.args.get("path", "")
    if not path or not os.path.isfile(path) or Image is None:
        return "", 404
    try:
        max_dim = max(300, min(2400, int(request.args.get("max", 900))))
    except ValueError:
        max_dim = 900
    try:
        with Image.open(path) as im:
            im.thumbnail((max_dim, max_dim))
            buf = io.BytesIO()
            im.convert("RGB").save(buf, "JPEG", quality=85)
            buf.seek(0)
            return send_file(buf, mimetype="image/jpeg")
    except Exception:
        return "", 404


@app.route("/api/file")
def api_file():
    """Streams the raw file with HTTP range support so the compare view can
    play videos (and seek within them). Also usable for full-res images."""
    path = request.args.get("path", "")
    if not path or not os.path.isfile(path):
        return "", 404
    try:
        return send_file(path, conditional=True)
    except Exception:
        return "", 404


@app.route("/api/validate_folder")
def api_validate_folder():
    """Lightweight check used by the manual path input / native folder
    picker - just confirms the path exists and is a directory."""
    path = request.args.get("path", "")
    if not path:
        return jsonify({"error": "No path given"}), 400
    if not os.path.isdir(path):
        return jsonify({"error": "Not a folder (or it doesn't exist)"}), 404
    return jsonify({"path": path})


@app.route("/api/delete", methods=["POST"])
def api_delete():
    data = request.get_json(force=True) or {}
    paths = data.get("paths", [])
    deleted, failed = [], []
    for p in paths:
        try:
            os.remove(p)
            deleted.append(p)
        except OSError as e:
            failed.append({"path": p, "error": str(e)})
    return jsonify({"deleted": deleted, "failed": failed})


@app.route("/api/move", methods=["POST"])
def api_move():
    """Moves the given local files into a destination folder (creating it if
    needed). Used for relocating exact duplicates instead of deleting them.
    Name collisions at the destination are resolved by appending " (1)",
    " (2)", etc. - existing files there are never overwritten."""
    data = request.get_json(force=True) or {}
    paths = data.get("paths", [])
    dest = (data.get("dest") or "").strip()
    if not dest:
        return jsonify({"error": "No destination folder given"}), 400
    if not os.path.isdir(dest):
        try:
            os.makedirs(dest, exist_ok=True)
        except OSError as e:
            return jsonify({"error": f"Could not create destination folder: {e}"}), 400

    moved, failed = [], []
    for p in paths:
        try:
            base = os.path.basename(p)
            target = os.path.join(dest, base)
            if os.path.abspath(target) == os.path.abspath(p):
                failed.append({"path": p, "error": "Source and destination are the same file"})
                continue
            if os.path.exists(target):
                stem, ext = os.path.splitext(base)
                i = 1
                while os.path.exists(target):
                    target = os.path.join(dest, f"{stem} ({i}){ext}")
                    i += 1
            shutil.move(p, target)
            moved.append({"from": p, "to": target})
        except OSError as e:
            failed.append({"path": p, "error": str(e)})
    append_move_batch(dest, moved)
    return jsonify({"moved": moved, "failed": failed})


@app.route("/api/move_log")
def api_move_log():
    """Reports whether there's a revertable move batch, and the default/last
    destination folder for pre-filling the move dialog."""
    batches = read_move_log()
    last = batches[-1] if batches else None
    moves = last.get("moves", []) if last else []
    return jsonify({
        "batches": len(batches),
        "total_files": sum(len(b.get("moves", [])) for b in batches),
        "default_dest": DEFAULT_MOVE_DEST,
        "last_dest": (last.get("dest") if last else None),
        "last_count": len(moves),
        "last_time": (last.get("time") if last else None),
        "last_preview": [m.get("from") for m in moves[:8]],
    })


@app.route("/api/move_log/list")
def api_move_log_list():
    """Full list of pending move batches (newest first) so the UI can offer a
    per-batch revert manager. `present` = how many of a batch's files are still
    sitting at the destination (i.e. actually revertable right now)."""
    batches = read_move_log()
    serials = drive_serials()
    out = []
    for b in batches:
        moves = b.get("moves", [])
        vols = b.get("volumes") or {}
        present = sum(1 for m in moves if os.path.isfile(remap_path(m.get("to", ""), vols, serials)))
        out.append({
            "id": b.get("id"),
            "dest": b.get("dest"),
            "time": b.get("time"),
            "count": len(moves),
            "present": present,
            "preview": [m.get("from") for m in moves[:6]],
        })
    out.reverse()  # newest first
    return jsonify({"batches": out})


@app.route("/api/revert", methods=["POST"])
def api_revert():
    """Reverts the most recent move batch - moves each file from where it was
    put back to its original location. Partial success keeps the leftover
    moves in the log so a retry can finish them."""
    batches = read_move_log()
    if not batches:
        return jsonify({"error": "Nothing to revert."}), 400
    batch = batches[-1]
    reverted, failed, reverted_tos = [], [], set()
    for m in batch.get("moves", []):
        src, dst = m.get("to"), m.get("from")  # undo: destination -> original
        try:
            if not os.path.isfile(src):
                failed.append({"path": src, "error": "file no longer at the destination"})
                continue
            if os.path.exists(dst):
                failed.append({"path": dst, "error": "original location already occupied"})
                continue
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(src, dst)
            reverted.append({"from": src, "to": dst})
            reverted_tos.add(src)
        except OSError as e:
            failed.append({"path": src, "error": str(e)})
    remaining = [m for m in batch.get("moves", []) if m.get("to") not in reverted_tos]
    if remaining:
        batch["moves"] = remaining
        batches[-1] = batch
    else:
        batches.pop()
    write_move_log(batches)
    return jsonify({"reverted": len(reverted), "failed": failed, "batches_left": len(batches)})


# --- Background versions of move / delete / revert (with live per-file log) --
@app.route("/api/move/start", methods=["POST"])
def api_move_start():
    data = request.get_json(force=True) or {}
    paths = data.get("paths", [])
    dest = (data.get("dest") or "").strip()
    if not dest:
        return jsonify({"error": "No destination folder given"}), 400
    if not paths:
        return jsonify({"error": "No files selected"}), 400
    return jsonify({"job_id": start_op_job("move", run_move, paths, dest)})


@app.route("/api/delete/start", methods=["POST"])
def api_delete_start():
    data = request.get_json(force=True) or {}
    paths = data.get("paths", [])
    if not paths:
        return jsonify({"error": "No files selected"}), 400
    return jsonify({"job_id": start_op_job("delete", run_delete, paths)})


@app.route("/api/revert/start", methods=["POST"])
def api_revert_start():
    if not read_move_log():
        return jsonify({"error": "Nothing to revert."}), 400
    data = request.get_json(silent=True) or {}
    if data.get("all"):
        return jsonify({"job_id": start_op_job("revert", run_revert_all)})
    if data.get("paths"):
        return jsonify({"job_id": start_op_job("revert", run_revert_paths, data["paths"])})
    batch_id = data.get("batch_id")  # None -> most recent batch
    return jsonify({"job_id": start_op_job("revert", run_revert, batch_id)})


@app.route("/api/op/status/<job_id>")
def api_op_status(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return jsonify({k: v for k, v in job.items() if k != "cancel"})


@app.route("/api/op/cancel/<job_id>", methods=["POST"])
def api_op_cancel(job_id):
    job = JOBS.get(job_id)
    if job:
        job["cancel"] = True
    return jsonify({"ok": True})


@app.route("/api/organize/plan/start", methods=["POST"])
def api_organize_plan_start():
    data = request.get_json(force=True) or {}
    roots = [r for r in data.get("roots", []) if os.path.isdir(r)]
    target_root = (data.get("target_root") or "").strip()
    if not roots:
        return jsonify({"error": "No valid source folders."}), 400
    if not target_root:
        return jsonify({"error": "No target folder given."}), 400
    job_id = str(uuid.uuid4())
    with JOBS_LOCK:
        JOBS[job_id] = {"status": "starting", "cancel": False, "phase": "planning",
                        "found": 0, "current": ""}
    threading.Thread(target=run_organize_plan, args=(job_id, roots, target_root), daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/api/organize/plan/status/<job_id>")
def api_organize_plan_status(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return jsonify({k: v for k, v in job.items() if k not in ("result", "plan")})


@app.route("/api/organize/plan/result/<job_id>")
def api_organize_plan_result(job_id):
    job = JOBS.get(job_id)
    if not job or "result" not in job:
        return jsonify({"error": "not ready"}), 404
    return jsonify(job["result"])


@app.route("/api/organize/apply/start", methods=["POST"])
def api_organize_apply_start():
    data = request.get_json(force=True) or {}
    plan_job = JOBS.get(data.get("plan_job_id"))
    if not plan_job or "plan" not in plan_job:
        return jsonify({"error": "Plan expired - please preview again."}), 400
    return jsonify({"job_id": start_op_job("organize", run_organize_apply, plan_job["plan"])})


@app.route("/api/export/csv/<job_id>")
def api_export_csv(job_id):
    job = JOBS.get(job_id)
    if not job or "result" not in job:
        return "", 404
    result = job["result"]
    output = io.StringIO()
    writer = csv.writer(output)
    writer.writerow(["Group Type", "Group #", "File Path", "Size (bytes)", "Last Modified"])
    for i, g in enumerate(result["exact_groups"], start=1):
        for f in g["files"]:
            writer.writerow(["Exact duplicate", i, f["path"], f["size"], time.ctime(f["mtime"])])
    for i, g in enumerate(result["similar_groups"], start=1):
        for f in g["files"]:
            writer.writerow(["Similar image", i, f["path"], f["size"], time.ctime(f["mtime"])])
    mem = io.BytesIO(output.getvalue().encode("utf-8"))
    return send_file(mem, mimetype="text/csv", as_attachment=True, download_name="duplicate_report.csv")


@app.route("/api/capabilities")
def api_capabilities():
    return jsonify({
        "pillow_available": Image is not None,
        "imagehash_available": imagehash is not None,
        "heic_supported": HEIC_SUPPORTED,
    })


if __name__ == "__main__":
    url = f"http://127.0.0.1:{PORT}"
    if os.environ.get("DIF_NO_BROWSER") != "1":
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()
    print(f"Duplicate Image Finder running at {url}")
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True)
