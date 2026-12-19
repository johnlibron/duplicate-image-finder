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
import plistlib
import string
import threading
import datetime
import subprocess
import webbrowser
from pathlib import Path

from flask import Flask, request, jsonify, send_file, render_template

import media_dates as md

try:
    from PIL import Image, ImageOps
    # These are the user's own local photos, not untrusted uploads, so the
    # "decompression bomb" guard (which warns/errors on very large images,
    # e.g. panoramas or big scans) just adds noise here - disable it.
    Image.MAX_IMAGE_PIXELS = None
except ImportError:
    Image = None
    ImageOps = None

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
# A name hint alone isn't enough to skip a file ("Silicon Valley.jpg",
# "iconic view.jpg"): it's only treated as a UI asset if it's also below this
# size. Real icons/logos/sprites are rarely this big.
ICON_HINT_MAX_DIMENSION = 1024

# Directories that are never someone's photo library - skip them outright
# so app/system clutter never shows up as "duplicate photos".
JUNK_DIR_NAMES = {
    # any OS
    "node_modules", ".git", ".svn", "__pycache__", ".cache", ".thumbnails",
    "@eadir", ".trash", "site-packages", "dist-info", "egg-info",
    # Windows
    "$recycle.bin", "system volume information",
    "program files", "program files (x86)", "programdata", "windows", "appdata",
    # macOS (most system folders start with "." and are skipped anyway)
    ".trashes", ".spotlight-v100", ".fseventsd", ".documentrevisions-v100",
    ".temporaryitems", "backups.backupdb",
}
# macOS packages: folders that look like single files in Finder. A Photos or
# Lightroom library holds originals PLUS its own thumbnails and previews, which
# would all show up as "duplicates" - and deleting files inside one corrupts
# it. App bundles are full of icons. Skip them unless added as a scan root.
JUNK_DIR_SUFFIXES = (
    ".photoslibrary", ".photolibrary", ".aplibrary", ".lrdata", ".lrlibrary",
    ".app", ".bundle", ".framework", ".backup",
)
# The per-user equivalent of Windows' AppData: caches, app data, mail
# attachments. A folder named "Library" anywhere else is left alone.
HOME_LIBRARY = os.path.normcase(os.path.join(os.path.expanduser("~"), "Library"))

PORT = 5050

app = Flask(__name__)

JOBS = {}
JOBS_LOCK = threading.Lock()

# --- Local-only request guard ---------------------------------------------
# The server binds to 127.0.0.1, but any web page open in the same browser can
# still send requests to it. Without a check, a malicious site could POST to
# /api/delete/start (a text/plain "simple" request needs no CORS preflight)
# and delete files, or use DNS rebinding to read /api/file. So: only accept
# requests addressed to our own host name, and reject state-changing requests
# whose Origin is some other site.
ALLOWED_HOSTS = {f"127.0.0.1:{PORT}", f"localhost:{PORT}", f"[::1]:{PORT}"}
ALLOWED_ORIGINS = {f"http://{h}" for h in ALLOWED_HOSTS}


@app.before_request
def local_only_guard():
    if (request.host or "").lower() not in ALLOWED_HOSTS:
        return jsonify({"error": "Forbidden host"}), 403
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        origin = request.headers.get("Origin")
        # Browsers always send Origin on cross-site POSTs; same-origin fetches
        # send ours. No Origin at all means a non-browser client (curl, tests).
        if origin is not None and origin.rstrip("/").lower() not in ALLOWED_ORIGINS:
            return jsonify({"error": "Forbidden origin"}), 403
    return None


def json_body():
    """The request's JSON object, or {} if it's missing or not an object."""
    data = request.get_json(force=True, silent=True)
    return data if isinstance(data, dict) else {}


def str_list(value):
    """Keep only the non-empty strings of a list from a request body."""
    if not isinstance(value, list):
        return []
    return [v for v in value if isinstance(v, str) and v]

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


# --- External-drive identity (auto-remap when a drive's path changes) -----
# External drives don't always come back at the same path:
#   - Windows: a drive can get a different letter (D: -> E:).
#   - macOS: a drive mounts at /Volumes/<name>, which changes if it's renamed
#     or if another drive with the same name is already plugged in
#     ("/Volumes/My Passport 1").
# Each cache and move batch is tagged with the ID of the volumes involved (the
# volume serial on Windows, the volume UUID on macOS), so we can find wherever
# that same physical volume is mounted now and rewrite the stored paths.
# Paths on the system drive, and platforms without either ID, are left as-is.
MAC_VOLUMES_DIR = "/Volumes"


def volume_root(path):
    """The part of a path that names its external volume: 'D:' for
    'D:\\a\\b', '/Volumes/My Passport' for '/Volumes/My Passport/a', or ''
    when the path isn't on a drive letter or a /Volumes mount."""
    if not isinstance(path, str):
        return ""
    if len(path) >= 2 and path[1] == ":" and path[0].isalpha():
        return path[:2].upper()
    parts = path.split("/")
    if len(parts) >= 3 and parts[0] == "" and parts[1] == "Volumes" and parts[2]:
        return f"{MAC_VOLUMES_DIR}/{parts[2]}"
    return ""


def swap_volume(path, old_root, new_root):
    """Replace path's leading old_root ('D:' or '/Volumes/Old') with new_root."""
    if old_root and path[:len(old_root)].upper() == old_root.upper():
        return new_root + path[len(old_root):]
    return path


_MAC_UUID_CACHE = {}  # (mount path, st_dev) -> UUID; st_dev changes per mount


def _mac_volume_uuid(root):
    try:
        key = (root, os.stat(root).st_dev)
    except OSError:
        return None
    if key in _MAC_UUID_CACHE:
        return _MAC_UUID_CACHE[key]
    uuid_str = None
    try:
        out = subprocess.run(["diskutil", "info", "-plist", root],
                             capture_output=True, timeout=10)
        if out.returncode == 0:
            uuid_str = plistlib.loads(out.stdout).get("VolumeUUID") or None
    except (OSError, ValueError, subprocess.SubprocessError, plistlib.InvalidFileException):
        uuid_str = None
    _MAC_UUID_CACHE[key] = uuid_str
    return uuid_str


def volume_serial(root):
    """A stable ID for the volume at root ('D:' or '/Volumes/Name'): the
    volume serial number on Windows, the volume UUID on macOS. It survives
    re-plugging, letter changes and renames. None if it can't be read."""
    if not root:
        return None
    if len(root) == 2 and root[1] == ":":
        try:
            serial = ctypes.c_ulong(0)
            ok = ctypes.windll.kernel32.GetVolumeInformationW(
                ctypes.c_wchar_p(root + "\\"), None, 0,
                ctypes.byref(serial), None, None, None, 0)
            return serial.value if ok else None
        except Exception:
            return None  # not on Windows, or unreadable
    if sys.platform == "darwin" and root.startswith(MAC_VOLUMES_DIR + "/"):
        return _mac_volume_uuid(root)
    return None


def mounted_volumes():
    """{volume ID: root} for every external volume mounted right now."""
    out = {}
    if sys.platform.startswith("win"):
        for c in string.ascii_uppercase:
            if os.path.exists(f"{c}:\\"):
                s = volume_serial(f"{c}:")
                if s is not None:
                    out[s] = f"{c}:"
    elif sys.platform == "darwin":
        try:
            names = os.listdir(MAC_VOLUMES_DIR)
        except OSError:
            names = []
        for name in names:
            root = f"{MAC_VOLUMES_DIR}/{name}"
            if os.path.islink(root):
                continue  # "Macintosh HD" -> / (the system drive)
            s = volume_serial(root)
            if s is not None:
                out[s] = root
    return out


def volumes_for_paths(paths):
    """{root: volume ID, ...} for the external volumes used by the paths."""
    vols = {}
    for p in paths:
        d = volume_root(p)
        if d and d not in vols:
            s = volume_serial(d)
            if s is not None:
                vols[d] = s
    return vols


def remap_path(path, volumes, serials=None):
    """If the volume path was recorded on is now mounted somewhere else (a new
    drive letter, or a new /Volumes name), rewrite path to that location.
    Returns the path unchanged when no remap is needed/possible."""
    if not volumes:
        return path
    d = volume_root(path)
    if not d:
        return path
    recorded_serial = volumes.get(d)
    if recorded_serial is None:
        return path
    if serials is None:
        serials = mounted_volumes()
    cur_root = serials.get(recorded_serial)
    if cur_root and cur_root != d:
        return swap_volume(path, d, cur_root)
    return path


def cache_id_for_roots(roots):
    key = "|".join(sorted(os.path.normpath(r) for r in roots))
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


_CACHE_ID_RE = re.compile(r"^[0-9a-f]{16}$")


def is_valid_cache_id(cache_id):
    """Cache ids come back from the browser, and are turned into file paths -
    only accept the exact shape cache_id_for_roots produces, so an id like
    '../../x' or 'index' can never read or delete some other file."""
    return isinstance(cache_id, str) and bool(_CACHE_ID_RE.match(cache_id))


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
    """A mount-point-independent fingerprint of a root set: sorted
    (volume ID, path-inside-the-volume) pairs. Returns None if any root's
    volume ID is unknown (so we don't risk a wrong match)."""
    sig = []
    for r in roots:
        r = os.path.normpath(r)
        d = volume_root(r)
        serial = vols.get(d) if (vols and d) else None
        if serial is None:
            return None
        sig.append((str(serial), r[len(d):].replace("\\", "/").lower()))
    return sorted(sig)


def try_migrate_cache(roots, target_cache_id):
    """If this root set is the same physical volume(s) as a previously-cached
    scan that used different drive letters or /Volumes names, migrate that
    cache to the current mount points (rewrite every path + the index entry) and return its data.
    Returns None when there's nothing to migrate."""
    cur_vols = volumes_for_paths(roots)
    cur_sig = _roots_signature(roots, cur_vols)
    if not cur_sig:
        return None
    index = load_cache_index()
    serials = mounted_volumes()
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
# Re-entrant: read-modify-write helpers hold it around write_move_log too.
MOVE_LOG_LOCK = threading.RLock()
# Pre-fill for the "Move Selected" dialog until a move has been made (after
# that, the last destination used is offered instead). Override with the
# DIF_MOVE_DEST environment variable, e.g. DIF_MOVE_DEST=E:\DuplicatesToReview
DEFAULT_MOVE_DEST = os.environ.get("DIF_MOVE_DEST") or os.path.join(
    os.path.expanduser("~"), "DuplicatesToReview")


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
    batch = {
        "id": str(uuid.uuid4()),
        "time": time.time(),
        "dest": dest,
        "moves": moves,
        "volumes": volumes_for_paths(all_paths),
    }
    # Read-modify-write under the lock: two move jobs finishing at the same
    # moment must not overwrite each other's batch (that batch would then be
    # impossible to revert).
    with MOVE_LOG_LOCK:
        batches = read_move_log()
        batches.append(batch)
        write_move_log(batches)


def drop_reverted_moves(done_keys):
    """Remove successfully reverted moves from the log. done_keys holds
    (batch_id, from, to) tuples. Re-reads the log under the lock so a batch
    appended by another job while the revert was running is kept."""
    if not done_keys:
        return
    with MOVE_LOG_LOCK:
        new_batches = []
        for b in read_move_log():
            rem = [m for m in b.get("moves", [])
                   if (b.get("id"), m.get("from"), m.get("to")) not in done_keys]
            if rem:
                b["moves"] = rem
                new_batches.append(b)
        write_move_log(new_batches)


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
def same_path(a, b):
    """True when a and b name the same file - including different spellings
    of one file on a case-insensitive drive ('D:\\X\\a.jpg' vs 'd:\\x\\A.JPG',
    or the same on a default macOS volume)."""
    try:
        return os.path.samefile(a, b)
    except OSError:  # one of them doesn't exist
        return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


def unique_target(dest_dir, name):
    """A path in dest_dir for `name` that doesn't overwrite anything already
    there - appends ' (1)', ' (2)', ... to the name if needed."""
    target = os.path.join(dest_dir, name)
    stem, ext = os.path.splitext(name)
    i = 1
    while os.path.lexists(target):
        target = os.path.join(dest_dir, f"{stem} ({i}){ext}")
        i += 1
    return target


def run_move(job_id, paths, dest):
    job = JOBS[job_id]
    job["status"] = "running"
    job["total"] = len(paths)
    moved, failed, succeeded = [], [], []
    try:
        os.makedirs(dest, exist_ok=True)
    except OSError as e:
        job["status"] = "error"
        job["error"] = f"Could not create destination: {e}"
        return
    try:
        for p in paths:
            if job.get("cancel"):
                break
            job["current"] = p
            try:
                base = os.path.basename(p)
                if same_path(os.path.join(dest, base), p):
                    failed.append({"path": p, "error": "source and destination are the same"})
                    job["failed"] += 1
                    job_log(job, f"SKIP (same location): {base}")
                else:
                    target = unique_target(dest, base)
                    shutil.move(p, target)
                    moved.append({"from": p, "to": target})
                    succeeded.append(p)
                    job["ok"] += 1
                    job_log(job, f"moved: {p}")
            except OSError as e:
                failed.append({"path": p, "error": str(e)})
                job["failed"] += 1
                job_log(job, f"FAILED: {p} ({e})")
            job["done"] += 1
    finally:
        # Always record what DID move - even if something unexpected stopped
        # the loop - so those files stay revertable.
        append_move_batch(dest, moved)
        job["failed_list"] = failed
        job["succeeded"] = succeeded
        job["dest"] = dest
    job["status"] = "done"


def run_delete(job_id, paths):
    job = JOBS[job_id]
    job["status"] = "running"
    job["total"] = len(paths)
    failed, succeeded = [], []
    for p in paths:
        if job.get("cancel"):
            break
        job["current"] = p
        try:
            os.remove(p)
            succeeded.append(p)
            job["ok"] += 1
            job_log(job, f"deleted: {p}")
        except OSError as e:
            failed.append({"path": p, "error": str(e)})
            job["failed"] += 1
            job_log(job, f"FAILED: {p} ({e})")
        job["done"] += 1
    job["failed_list"] = failed
    job["succeeded"] = succeeded  # only these are gone (cancel leaves the rest)
    job["status"] = "done"


def revert_moves(job, targets):
    """Move each (batch, move) in targets back from its 'to' path to its
    original 'from' path, then drop the reverted moves from the log. Moves
    that fail stay in the log so a retry can finish them."""
    serials = mounted_volumes() if any(b.get("volumes") for b, _ in targets) else None
    job["status"] = "running"
    job["total"] = len(targets)
    failed, restored, done_keys = [], [], set()
    try:
        for b, m in targets:
            if job.get("cancel"):
                break
            vols = b.get("volumes") or {}
            orig_from, orig_to = m.get("from"), m.get("to")
            if not orig_from or not orig_to:  # malformed log entry
                job["failed"] += 1
                job["done"] += 1
                continue
            src = remap_path(orig_to, vols, serials)    # where the file sits now
            dst = remap_path(orig_from, vols, serials)  # original location (current letter)
            job["current"] = dst
            try:
                if not os.path.isfile(src):
                    failed.append({"path": orig_from, "error": f"file no longer at the destination ({src})"})
                    job["failed"] += 1
                    job_log(job, f"MISSING: {src}")
                elif os.path.lexists(dst):
                    failed.append({"path": orig_from, "error": "original location already occupied"})
                    job["failed"] += 1
                    job_log(job, f"OCCUPIED: {dst}")
                else:
                    os.makedirs(os.path.dirname(dst), exist_ok=True)
                    shutil.move(src, dst)
                    done_keys.add((b.get("id"), orig_from, orig_to))
                    restored.append(orig_from)
                    job["ok"] += 1
                    job_log(job, f"restored: {dst}")
            except OSError as e:
                failed.append({"path": orig_from, "error": str(e)})
                job["failed"] += 1
                job_log(job, f"FAILED: {src} ({e})")
            job["done"] += 1
    finally:
        drop_reverted_moves(done_keys)
        # failed_list/restored use the ORIGINAL paths, which is what the UI
        # tracks as "moved", so it can un-grey exactly the restored files.
        job["failed_list"] = failed
        job["restored"] = restored
    job["status"] = "done"


def run_revert(job_id, batch_id=None):
    """Reverts one batch: a specific one by id, or the most recent."""
    job = JOBS[job_id]
    batches = read_move_log()
    if not batches:
        job["status"] = "error"
        job["error"] = "Nothing to revert."
        return
    if batch_id:
        batch = next((b for b in batches if b.get("id") == batch_id), None)
        if batch is None:
            job["status"] = "error"
            job["error"] = "That move batch no longer exists."
            return
    else:
        batch = batches[-1]
    revert_moves(job, [(batch, m) for m in batch.get("moves", [])])


def run_revert_all(job_id):
    """Reverts every pending move batch in one job (newest first)."""
    job = JOBS[job_id]
    batches = read_move_log()
    if not batches:
        job["status"] = "error"
        job["error"] = "Nothing to revert."
        return
    revert_moves(job, [(b, m) for b in reversed(batches) for m in b.get("moves", [])])


def run_revert_paths(job_id, paths):
    """Reverts only the moves whose original ('from') path is in `paths` -
    used by the per-group 'Revert moved' button."""
    job = JOBS[job_id]
    want = set(paths)
    targets = [(b, m) for b in read_move_log() for m in b.get("moves", []) if m.get("from") in want]
    if not targets:
        job["status"] = "error"
        job["error"] = "Those files are not in the move log."
        return
    revert_moves(job, targets)


def start_op_job(kind, target, *args):
    job_id = str(uuid.uuid4())
    with JOBS_LOCK:
        JOBS[job_id] = {"status": "starting", "cancel": False, "kind": kind,
                        "total": 0, "done": 0, "ok": 0, "failed": 0, "log": [], "current": ""}

    def runner():
        try:
            target(job_id, *args)
        except Exception as e:  # noqa: BLE001
            # Never leave the UI polling a job that silently died.
            job = JOBS[job_id]
            job["status"] = "error"
            job["error"] = f"{type(e).__name__}: {e}"

    threading.Thread(target=runner, daemon=True).start()
    return job_id


# --- Organize into Year\YYYY-MM Event folders ----------------------------
# Folder names that are device dumps / generic containers, not events.
GENERIC_FOLDERS = {
    "storage", "pictures", "picture", "photos", "photo", "images", "image", "camera",
    "dcim", "iphone", "iphonedata", "iphone data", "movies", "movie", "videos", "video",
    "downloads", "download", "screenshots", "screenshot", "whatsapp", "viber", "messenger",
    "telegram", "instagram", "facebook", "backup", "backups", "new folder", "untitled",
    "iphone pics",
}
# Personal additions (e.g. a folder named after the person whose phone it
# was) can go in .dif_generic_folders.txt next to app.py - one folder name per
# line, '#' for comments. That file is git-ignored so names stay private.
GENERIC_FOLDERS_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".dif_generic_folders.txt")


def load_extra_generic_folders(path=GENERIC_FOLDERS_FILE):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return {ln.strip().lower() for ln in f if ln.strip() and not ln.lstrip().startswith("#")}
    except OSError:
        return set()


GENERIC_FOLDERS |= load_extra_generic_folders()
# (?<!\d): don't pick a "date" out of the middle of a longer number, e.g. a
# millisecond timestamp like 1563201905123 is not 2019-05-12.
_DATE_FROM_NAME = re.compile(r"(?<!\d)(19|20)\d{2}[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])")
_EXIF_DATE = re.compile(r"^(\d{4}):(\d{2}):(\d{2})")
_BRACKET = re.compile(r"\s*[\[(].*?[\])]\s*$")           # trailing "[July 2017]"
_DCIM_SUB = re.compile(r"^\d{3}[a-z_]", re.I)            # 107_FUJI, 100GOPRO
_DATEISH = re.compile(r"^(19|20)\d{2}([-_. ]|$)")        # 2019-08-22, 2020...
MIN_VALID_YEAR = 2000
EXIF_IFD_POINTER = 0x8769   # sub-IFD that holds DateTimeOriginal
TAG_DATETIME_ORIGINAL = 36867
TAG_DATETIME = 306          # IFD0 "last modified" - only a fallback


def parse_exif_date(val):
    """datetime from an EXIF 'YYYY:MM:DD HH:MM:SS' string, or None for
    blank/placeholder/invalid values like '0000:00:00 00:00:00'."""
    m = _EXIF_DATE.match(str(val or "").strip())
    if not m:
        return None
    y, mo, d = (int(x) for x in m.groups())
    if y < MIN_VALID_YEAR:
        return None
    try:
        return datetime.datetime(y, mo, max(1, d))
    except ValueError:
        return None


def exif_date(path):
    """Capture date (datetime) from a JPEG/HEIC's EXIF, or None."""
    if Image is None:
        return None
    try:
        with Image.open(path) as im:
            ex = im.getexif()
            if not ex:
                return None
            # DateTimeOriginal lives in the Exif sub-IFD, not IFD0 - getexif()
            # alone only exposes IFD0, where 306 is the *modification* time.
            try:
                original = ex.get_ifd(EXIF_IFD_POINTER).get(TAG_DATETIME_ORIGINAL)
            except Exception:
                original = None
            for val in (original, ex.get(TAG_DATETIME_ORIGINAL), ex.get(TAG_DATETIME)):
                dt = parse_exif_date(val)
                if dt:
                    return dt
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


_WINDOWS_RESERVED = {"con", "prn", "aux", "nul",
                     *(f"com{i}" for i in range(1, 10)), *(f"lpt{i}" for i in range(1, 10))}


def sanitize_folder(name):
    """Make an event label safe as a folder name on every OS: no reserved
    characters, no control characters, no trailing dots/spaces (Windows strips
    them), and not a reserved device name like CON or NUL."""
    clean = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "", name).strip().rstrip(". ")
    if clean.lower() in _WINDOWS_RESERVED:
        clean = f"{clean}_"
    return clean or "Untitled"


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
            dirnames[:] = [d for d in dirnames if not d.startswith(".") and not is_junk_dir(d, dirpath)]
            for fn in filenames:
                if is_junk_file(fn):
                    continue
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
    try:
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
                target = unique_target(target_dir, name)
                shutil.move(src, target)
                moved.append({"from": src, "to": target})
                job["ok"] += 1
                job_log(job, f"organized: {src}")
            except OSError as e:
                failed.append({"path": src, "error": str(e)})
                job["failed"] += 1
                job_log(job, f"FAILED: {src} ({e})")
            job["done"] += 1
    finally:
        append_move_batch(plan.get("target_root", ""), moved)  # revertable like any move
        job["failed_list"] = failed
    try:
        carry_hashes_to_organized(plan.get("target_root", ""), moved)
    except Exception:
        pass  # cache carry-over is an optimization - never fail the organize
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


# --- Fix dates & names ------------------------------------------------------
# Finds photos/videos whose file dates (modified / created) or names don't
# match when they were actually taken, or whose extension doesn't match what
# the file really is, and puts them right. Only file-system details change -
# the photo or video itself is never rewritten. Every fix is logged so it can
# be undone.
FIX_LOG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".dif_fix_log.json")
FIX_LOG_LOCK = threading.RLock()
FILEINFO_CACHE_KEY = "fi2"  # [format, original date, phone maker]
# Files renamed together with a photo so pairs stay pairs: the video half of
# an iPhone Live Photo (IMG_0001.HEIC + IMG_0001.MOV), Apple edit files
# (.AAE) and XMP sidecars from Lightroom and others.
COMPANION_EXTS = IMAGE_EXTS | VIDEO_EXTS | {".aae", ".xmp"}
FIX_KINDS = ("dates", "names", "ext")


def fix_options(raw, keys):
    raw = raw if isinstance(raw, dict) else {}
    return {k: raw.get(k) is True for k in keys}


def original_info(path, st, is_img, cache_data=None, dir_names=None):
    """(real image format, OriginalDate or None, phone maker) for a file,
    cached by path+size+mtime alongside the scan hashes."""
    if cache_data is not None:
        hit = get_cached_hash(cache_data, path, st.st_size, st.st_mtime, FILEINFO_CACHE_KEY)
        if isinstance(hit, list) and len(hit) == 3:
            return hit[0], (md.OriginalDate.from_list(hit[1]) if hit[1] else None), hit[2] or ""
    if is_img:
        fmt, orig, maker = md.read_image_info(path)
    else:
        fmt, (orig, maker) = None, md.read_video_info(path)
    if orig is None:
        orig = md.read_takeout_date(path, dir_names)
    if orig is None:
        orig = md.original_from_name(os.path.basename(path))
    if cache_data is not None:
        set_cached_hash(cache_data, path, st.st_size, st.st_mtime,
                        **{FILEINFO_CACHE_KEY: [fmt, orig.to_list() if orig else None, maker]})
    return fmt, orig, maker


def phone_of(path, fmt, maker):
    """'iphone' / 'samsung' when the file came from one of those phones (its
    name is then kept as the phone made it), else ''. HEIC photos count as
    iPhone even without a camera make: that's where they almost always come
    from (Samsung HEICs say 'samsung' in their make)."""
    if maker:
        return maker
    if fmt == "HEIF" or os.path.splitext(path)[1].lower() in md.HEIF_EXTS:
        return "iphone"
    return ""


def phone_partner(path, dir_names=None):
    """The phone maker of a same-name partner file (e.g. the .HEIC of a Live
    Photo whose .MOV this is), so a pair is never half-renamed."""
    for c in companions_of(path, dir_names):
        ext = os.path.splitext(c)[1].lower()
        if ext in IMAGE_EXTS:
            fmt, _, maker = md.read_image_info(c)
        elif ext in VIDEO_EXTS:
            fmt, (_, maker) = None, md.read_video_info(c)
        else:
            continue
        found = phone_of(c, fmt, maker)
        if found:
            return found
    return ""


def inspect_media(path, st, check, cache_data=None, dir_names=None):
    """Everything wrong with one file's dates/name, as a dict for the UI.
    check: {"dates", "names", "ext", "undated"} booleans."""
    fn = os.path.basename(path)
    ext = os.path.splitext(fn)[1]
    is_img = ext.lower() in IMAGE_EXTS
    fmt, orig, maker = original_info(path, st, is_img, cache_data, dir_names)
    phone = phone_of(path, fmt, maker)
    birth = md.birth_time(st)
    issues, name_date, new_ext = [], None, None
    if orig is not None and check.get("dates"):
        if not md.time_matches(st.st_mtime, orig):
            issues.append("modified")
        # Created later than taken (a copy), or a placeholder like 1980.
        if birth is not None and not md.time_matches(birth, orig) and \
                (birth > orig.epoch or birth < 946684800):
            issues.append("created")
    # iPhone and Samsung files keep the phone's own names - only their dates
    # (and a wrong extension) are fixed.
    if orig is not None and orig.source != "name" and orig.has_time and not phone and \
            (check.get("names") or check.get("undated")):
        nd = md.parse_name_date(fn)
        name_issue = None
        if nd is not None:
            name_date = nd.wall.isoformat(sep=" ") if nd.has_time else nd.wall.date().isoformat()
            if check.get("names") and not md.name_date_matches(nd, orig):
                name_issue = "name"
        elif check.get("undated"):
            name_issue = "undated"
        if name_issue:
            phone = phone_partner(path, dir_names)
            if not phone:
                issues.append(name_issue)
    if is_img and check.get("ext"):
        new_ext = md.correct_extension(fmt, ext)
        if new_ext:
            issues.append("ext")
    return {
        "path": path, "name": fn, "is_img": is_img, "size": st.st_size,
        "mtime": st.st_mtime, "birth": birth, "issues": issues,
        "orig": None if orig is None else {
            "ts": orig.epoch, "wall": orig.wall.isoformat(), "source": orig.source,
            "tz_known": orig.tz_known, "has_time": orig.has_time},
        "name_date": name_date, "format": fmt, "new_ext": new_ext, "phone": phone,
        "_orig": orig,
    }


def run_fix_check(job_id, roots, check):
    job = JOBS[job_id]
    job["status"] = "scanning"
    cache_id = cache_id_for_roots(roots)
    cache_data = load_cache_file(cache_id)
    if not isinstance(cache_data, dict):
        cache_data = {}
    items, seen = [], set()
    counts = {"modified": 0, "created": 0, "name": 0, "undated": 0, "ext": 0}
    sources = {k: 0 for k in md.SOURCE_LABELS}
    no_date = 0
    try:
        for root in roots:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and not is_junk_dir(d, dirpath)]
                for fn in filenames:
                    if is_junk_file(fn):
                        continue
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
                    if st.st_size == 0:
                        continue
                    info = inspect_media(full, st, check, cache_data, filenames)
                    orig = info.pop("_orig")
                    if orig is None:
                        no_date += 1
                    else:
                        sources[orig.source] += 1
                    for i in info["issues"]:
                        counts[i] += 1
                    if info["issues"]:
                        items.append(info)
                    if job.get("cancel"):
                        raise Cancelled()
        items.sort(key=lambda x: x["path"].lower())
        job["result"] = {"items": items, "checked": len(seen), "no_date": no_date,
                         "counts": counts, "sources": sources}
        job["status"] = "done"
    except Cancelled:
        job["status"] = "cancelled"
    except Exception as e:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = str(e)
    finally:
        save_cache_file(cache_id, cache_data)  # keep what was read, even after Cancel


def read_fix_log():
    try:
        with open(FIX_LOG_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
            return data if isinstance(data, list) else []
    except Exception:
        return []


def write_fix_log(batches):
    with FIX_LOG_LOCK:
        try:
            tmp = FIX_LOG_PATH + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(batches, f, indent=2)
            os.replace(tmp, FIX_LOG_PATH)
        except OSError:
            pass


def append_fix_batch(items):
    if not items:
        return
    paths = [i["from"] for i in items] + [i["to"] for i in items]
    batch = {"id": str(uuid.uuid4()), "time": time.time(), "items": items,
             "volumes": volumes_for_paths(paths)}
    with FIX_LOG_LOCK:
        batches = read_fix_log()
        batches.append(batch)
        write_fix_log(batches)


def retarget_cache_entries(changes):
    """After a rename or date change, move each file's cached hashes to its
    new path and modified time, so the next scan doesn't re-hash files whose
    contents never changed."""
    if not changes:
        return
    for cid in list(load_cache_index()):
        data = load_cache_file(cid)
        if not isinstance(data, dict):
            continue
        hit = False
        for c in changes:
            e = data.get(c["from"])
            if isinstance(e, dict) and e.get("size") == c["size"] and \
                    abs(e.get("mtime", 0) - c["old_mtime"]) <= 1e-6:
                del data[c["from"]]
                e["mtime"] = c["new_mtime"]
                data[c["to"]] = e
                hit = True
        if hit:
            save_cache_file(cid, data)


def rename_in_place(path, new_name):
    """Renames within the same folder without overwriting anything; returns
    the new path. A case-only change (a.JPG -> a.jpg) is allowed."""
    folder = os.path.dirname(path)
    target = os.path.join(folder, new_name)
    if os.path.lexists(target) and not same_path(target, path):
        target = unique_target(folder, new_name)
    os.rename(path, target)
    return target


def companions_of(path, dir_names=None):
    """Other files in the same folder with the same name but a different
    extension that belong with this one (Live Photo video, .AAE, .XMP)."""
    folder, fn = os.path.split(path)
    stem = os.path.splitext(fn)[0].lower()
    out = []
    names = dir_names
    if names is None:
        try:
            names = os.listdir(folder)
        except OSError:
            return out
    for n in names:
        s, e = os.path.splitext(n)
        if n != fn and s.lower() == stem and e.lower() in COMPANION_EXTS and not n.startswith("._"):
            out.append(os.path.join(folder, n))
    return out


def _undo_record(old_path, new_path, st_before):
    st_after = os.stat(new_path)
    return {"from": old_path, "to": new_path,
            "atime_ns": st_before.st_atime_ns, "mtime_ns": st_before.st_mtime_ns,
            "birth": md.birth_time(st_before), "new_mtime_ns": st_after.st_mtime_ns,
            "size": st_before.st_size, "new_mtime": st_after.st_mtime, "old_mtime": st_before.st_mtime}


def run_fix_apply(job_id, paths, fix, undated):
    job = JOBS[job_id]
    job["status"] = "running"
    job["total"] = len(paths)
    check = {"dates": fix["dates"], "names": fix["names"], "ext": fix["ext"],
             "undated": undated and fix["names"]}
    records, failed, fixed = [], [], []
    moved_to = {}  # normcase(original path) -> where a companion rename put it
    try:
        for p in paths:
            if job.get("cancel"):
                break
            cur = moved_to.get(os.path.normcase(p), p)
            already_renamed = cur != p
            job["current"] = cur
            try:
                st = os.stat(cur)
                if not os.path.isfile(cur):
                    raise FileNotFoundError(cur)
            except OSError:
                failed.append({"path": p, "error": "file no longer exists"})
                job["failed"] += 1
                job["done"] += 1
                job_log(job, f"MISSING: {p}")
                continue
            # Re-read the file now rather than trusting what the page shows:
            # it may have changed since it was checked.
            info = inspect_media(cur, st, check)
            orig, issues = info["_orig"], set(info["issues"])
            want_dates = fix["dates"] and bool(issues & {"modified", "created"})
            want_stem = fix["names"] and bool(issues & {"name", "undated"}) and not already_renamed
            want_ext = info["new_ext"] if fix["ext"] and "ext" in issues else None
            new_path, err = cur, None
            try:
                if want_dates:
                    md.set_file_dates(cur, orig.epoch)
                if want_stem or want_ext:
                    stem, ext = os.path.splitext(os.path.basename(cur))
                    if want_stem:
                        stem = md.name_for(orig.wall)
                    new_name = stem + (want_ext or ext)
                    if new_name != os.path.basename(cur):
                        partners = companions_of(cur) if want_stem else []
                        new_path = rename_in_place(cur, new_name)
                        new_stem = os.path.splitext(os.path.basename(new_path))[0]
                        for c in partners:
                            cst = os.stat(c)
                            c_new = rename_in_place(c, new_stem + os.path.splitext(c)[1])
                            records.append(_undo_record(c, c_new, cst))
                            moved_to[os.path.normcase(c)] = c_new
                            job_log(job, f"renamed with it: {os.path.basename(c)} -> {os.path.basename(c_new)}")
            except OSError as e:
                err = e
                failed.append({"path": p, "error": str(e)})
                job["failed"] += 1
                job_log(job, f"FAILED: {cur} ({e})")
            finally:
                # Log whatever did change (even if a later step failed) so
                # it can be undone.
                if (want_dates or new_path != cur) and os.path.exists(new_path):
                    records.append(_undo_record(cur, new_path, st))
            if not want_dates and not want_stem and not want_ext:
                job_log(job, f"already right: {cur}")
            elif err is None:
                fixed.append({"path": p, "new_path": new_path})
                job["ok"] += 1
                what = []
                if want_dates:
                    what.append("dates")
                if new_path != cur:
                    what.append(f"name -> {os.path.basename(new_path)}")
                job_log(job, f"fixed {', '.join(what) or 'nothing'}: {cur}")
            job["done"] += 1
    finally:
        append_fix_batch(records)
        job["failed_list"] = failed
        job["fixed"] = fixed
        try:
            retarget_cache_entries(records)
        except Exception:
            pass  # cache upkeep is an optimization only
    job["status"] = "done"


def run_fix_undo(job_id, undo_all):
    """Undoes the most recent fix batch (or all of them, newest first):
    original names back, original modified/created dates back."""
    job = JOBS[job_id]
    batches = read_fix_log()
    if not batches:
        job["status"] = "error"
        job["error"] = "Nothing to undo."
        return
    chosen = list(reversed(batches)) if undo_all else [batches[-1]]
    targets = [(b, it) for b in chosen for it in reversed(b.get("items", []))]
    serials = mounted_volumes() if any(b.get("volumes") for b in chosen) else None
    job["status"] = "running"
    job["total"] = len(targets)
    done_keys, failed, restored, changes = set(), [], [], []
    try:
        for b, it in targets:
            if job.get("cancel"):
                break
            vols = b.get("volumes") or {}
            src = remap_path(it.get("to", ""), vols, serials)
            dst = remap_path(it.get("from", ""), vols, serials)
            job["current"] = dst
            try:
                if not os.path.isfile(src):
                    raise RuntimeError(f"file is no longer at {src}")
                st = os.stat(src)
                if abs(st.st_mtime_ns - int(it.get("new_mtime_ns", 0))) > 2_000_000_000:
                    raise RuntimeError("file was changed after the fix, so it was left alone")
                if src != dst:
                    if os.path.lexists(dst) and not same_path(dst, src):
                        raise RuntimeError("another file now has the original name")
                    os.rename(src, dst)
                os.utime(dst, ns=(int(it["atime_ns"]), int(it["mtime_ns"])))
                if it.get("birth") is not None:
                    md.set_birth_time(dst, float(it["birth"]))
                done_keys.add((b.get("id"), it.get("from"), it.get("to")))
                restored.append({"path": it.get("to"), "new_path": dst})
                changes.append({"from": src, "to": dst, "size": st.st_size,
                                "old_mtime": st.st_mtime, "new_mtime": os.stat(dst).st_mtime})
                job["ok"] += 1
                job_log(job, f"restored: {dst}")
            except (OSError, RuntimeError, KeyError, ValueError) as e:
                failed.append({"path": it.get("from"), "error": str(e)})
                job["failed"] += 1
                job_log(job, f"FAILED: {dst} ({e})")
            job["done"] += 1
    finally:
        with FIX_LOG_LOCK:
            kept = []
            for b in read_fix_log():
                rem = [it for it in b.get("items", [])
                       if (b.get("id"), it.get("from"), it.get("to")) not in done_keys]
                if rem:
                    b["items"] = rem
                    kept.append(b)
            write_fix_log(kept)
        job["failed_list"] = failed
        job["restored"] = restored
        try:
            retarget_cache_entries(changes)
        except Exception:
            pass
    job["status"] = "done"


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


def has_icon_name_hint(path):
    name = os.path.splitext(os.path.basename(path))[0].lower()
    return any(hint in name for hint in ICON_NAME_HINTS)


def is_probably_real_photo(path):
    """Best-effort filter to exclude app icons, UI sprites, favicons, and
    cached thumbnails so only actual photos get scanned."""
    hinted = has_icon_name_hint(path)
    if Image is None:
        # Can't check dimensions without Pillow: go by name alone, but don't
        # otherwise over-filter.
        return not hinted
    try:
        with Image.open(path) as im:
            w, h = im.size
    except Exception:
        return True  # unreadable - let the rest of the pipeline decide
    biggest = max(w, h)
    if biggest < MIN_PHOTO_DIMENSION:
        return False
    # "icon"/"logo"/... in the name only counts for smallish images, so a
    # real photo called "Silicon Valley.jpg" isn't silently skipped.
    return not (hinted and biggest < ICON_HINT_MAX_DIMENSION)


def link_similar(phashes, threshold, uf, should_cancel=None):
    """Union every pair of 64-bit perceptual hashes within `threshold` bits.

    Exact for any library size: compares each hash against all later ones
    with numpy (vectorised XOR + popcount), which handles tens of thousands
    of images in seconds. (The old fallback for >3000 images only compared
    hashes sharing their top 16 bits, silently missing most matches.)"""
    import numpy as np  # imagehash depends on numpy, so it's always present here
    n = len(phashes)
    if n < 2:
        return
    vals = np.array([int(str(ph), 16) for ph in phashes], dtype=np.uint64)
    popcount = getattr(np, "bitwise_count", None)  # numpy >= 2.0
    if popcount is None:
        lut = np.array([bin(i).count("1") for i in range(256)], dtype=np.uint8)

        def popcount(x):
            return lut[x.view(np.uint8)].reshape(-1, 8).sum(axis=1)
    for i in range(n - 1):
        dist = popcount(vals[i + 1:] ^ vals[i])
        for j in np.flatnonzero(dist <= threshold):
            uf.union(i, i + 1 + int(j))
        if should_cancel is not None and i % 256 == 0 and should_cancel():
            raise Cancelled()


def is_junk_dir(name, parent=None):
    low = name.lower()
    if low in JUNK_DIR_NAMES or low.endswith(JUNK_DIR_SUFFIXES):
        return True
    return parent is not None and os.path.normcase(os.path.join(parent, name)) == HOME_LIBRARY


def is_junk_file(name):
    """macOS writes '._<name>' metadata files (AppleDouble) next to every file
    on exFAT/FAT drives, with the same extension - e.g. '._IMG_0001.jpg'.
    They're 4 KB of metadata, not photos."""
    return name.startswith("._")


def run_scan(job_id, roots, options):
    job = JOBS[job_id]

    cache_id = cache_id_for_roots(roots)
    cache_data = {}
    cache_loaded = False  # never overwrite a cache file we didn't manage to read
    extra_ids = [c for c in str_list(options.get("extra_cache_ids")) if is_valid_cache_id(c)]

    try:
        job["status"] = "scanning"
        job["phase"] = "enumerating"
        job["current"] = ""
        job["log"] = []
        job["found"] = 0

        # Inside the try: a corrupt cache must end in a reported error, not a
        # dead thread with the UI stuck on "starting".
        cache_data = load_cache_file(cache_id)
        if not isinstance(cache_data, dict):
            cache_data = {}
        cache_loaded = True
        if not cache_data:
            # Maybe this drive came back under a new letter - reuse the old cache.
            migrated = try_migrate_cache(roots, cache_id)
            if migrated:
                cache_data = migrated
        for extra_id in extra_ids:
            if extra_id == cache_id:
                continue
            extra = load_cache_file(extra_id)
            if isinstance(extra, dict):
                for p, entry in extra.items():
                    cache_data.setdefault(p, entry)

        include_videos = bool(options.get("include_videos"))
        detect_similar = bool(options.get("detect_similar"))
        try:
            threshold = int(options.get("similarity_threshold", 5))
        except (TypeError, ValueError):
            threshold = 5
        threshold = max(0, min(64, threshold))  # a 64-bit hash: 0..64 bits apart

        photos_only = options.get("photos_only", True)

        # Phase 1: enumerate candidate files by extension only. The expensive
        # "is this a real photo?" check (which opens each image) is deferred to
        # the stat phase below so its result can be cached per file.
        candidates = []  # (full_path, is_image)
        seen_paths = set()  # dedupe: overlapping roots must not list a file twice
        for root in roots:
            for dirpath, dirnames, filenames in os.walk(root):
                dirnames[:] = [d for d in dirnames if not d.startswith(".") and not is_junk_dir(d, dirpath)]
                for fn in filenames:
                    if is_junk_file(fn):
                        continue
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
        seen_inodes = set()
        for full, is_img in candidates:
            job["current"] = full
            if job.get("cancel"):
                raise Cancelled()  # this phase opens every image on a cold scan
            try:
                stat = os.stat(full)
            except OSError:
                continue
            size, mtime = stat.st_size, stat.st_mtime
            if size == 0:
                continue  # empty/corrupt file - not a photo, and not a "duplicate"
            # The same physical file reached by two different paths (a symlink,
            # a hard link, or a case-variant path on a case-insensitive drive)
            # must not be reported as its own duplicate - deleting "one copy"
            # would delete the only copy.
            if stat.st_ino:
                inode = (stat.st_dev, stat.st_ino)
                if inode in seen_inodes:
                    continue
                seen_inodes.add(inode)
            if is_img and photos_only:
                cached_photo = get_cached_hash(cache_data, full, size, mtime, "photo")
                # Re-check old "not a photo" verdicts that came from the name
                # hint alone - that rule is now size-aware.
                if cached_photo is None or (cached_photo is False and has_icon_name_hint(full)):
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
            link_similar(phashes, threshold, uf, should_cancel=lambda: job.get("cancel"))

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
        if cache_loaded:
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
            for extra_id in extra_ids:
                if extra_id != cache_id and extra_id in index:
                    index[extra_id]["last_used"] = now
            save_cache_index(index)


@app.route("/api/scan/start", methods=["POST"])
def api_scan_start():
    data = json_body()
    roots = list(dict.fromkeys(r for r in str_list(data.get("roots")) if os.path.isdir(r)))
    options = data.get("options")
    if not isinstance(options, dict):
        options = {}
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
    data = json_body()
    ids = str_list(data.get("ids"))
    index = load_cache_index()
    deleted, failed = [], []
    for cid in ids:
        if not is_valid_cache_id(cid):
            failed.append({"id": cid, "error": "not a cache id"})
            continue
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
        return send_file(render_jpeg(path, 160, 70), mimetype="image/jpeg")
    except Exception:
        return "", 404


def render_jpeg(path, max_dim, quality):
    """Downscaled JPEG of an image, upright (phone photos store rotation as
    an EXIF flag, so without exif_transpose they show sideways) and with any
    transparency flattened onto white rather than black."""
    with Image.open(path) as im:
        im.thumbnail((max_dim, max_dim))
        im = ImageOps.exif_transpose(im)
        if im.mode in ("RGBA", "LA") or (im.mode == "P" and "transparency" in im.info):
            im = im.convert("RGBA")
            bg = Image.new("RGB", im.size, (255, 255, 255))
            bg.paste(im, mask=im.getchannel("A"))
            im = bg
        buf = io.BytesIO()
        im.convert("RGB").save(buf, "JPEG", quality=quality)
        buf.seek(0)
        return buf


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
        return send_file(render_jpeg(path, max_dim, 85), mimetype="image/jpeg")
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
    serials = mounted_volumes()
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


# --- Background versions of move / delete / revert (with live per-file log) --
@app.route("/api/move/start", methods=["POST"])
def api_move_start():
    data = json_body()
    paths = list(dict.fromkeys(str_list(data.get("paths"))))
    dest = data.get("dest") if isinstance(data.get("dest"), str) else ""
    dest = dest.strip()
    if not dest:
        return jsonify({"error": "No destination folder given"}), 400
    if not paths:
        return jsonify({"error": "No files selected"}), 400
    return jsonify({"job_id": start_op_job("move", run_move, paths, dest)})


@app.route("/api/delete/start", methods=["POST"])
def api_delete_start():
    data = json_body()
    paths = list(dict.fromkeys(str_list(data.get("paths"))))
    if not paths:
        return jsonify({"error": "No files selected"}), 400
    return jsonify({"job_id": start_op_job("delete", run_delete, paths)})


@app.route("/api/revert/start", methods=["POST"])
def api_revert_start():
    if not read_move_log():
        return jsonify({"error": "Nothing to revert."}), 400
    data = json_body()
    if data.get("all"):
        return jsonify({"job_id": start_op_job("revert", run_revert_all)})
    paths = str_list(data.get("paths"))
    if paths:
        return jsonify({"job_id": start_op_job("revert", run_revert_paths, paths)})
    batch_id = data.get("batch_id") if isinstance(data.get("batch_id"), str) else None  # None -> most recent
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
    data = json_body()
    roots = list(dict.fromkeys(r for r in str_list(data.get("roots")) if os.path.isdir(r)))
    target_root = data.get("target_root") if isinstance(data.get("target_root"), str) else ""
    target_root = target_root.strip()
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
    data = json_body()
    plan_id = data.get("plan_job_id")
    with JOBS_LOCK:
        # pop: a plan can be applied once. A double-click (or a second tab)
        # would otherwise start two jobs racing to move the same files.
        plan_job = JOBS.get(plan_id) if isinstance(plan_id, str) else None
        plan = plan_job.pop("plan", None) if plan_job else None
    if not plan:
        return jsonify({"error": "Plan expired or already applied - please preview again."}), 400
    return jsonify({"job_id": start_op_job("organize", run_organize_apply, plan)})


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
    # utf-8-sig: the BOM makes Excel read non-ASCII paths correctly.
    mem = io.BytesIO(output.getvalue().encode("utf-8-sig"))
    return send_file(mem, mimetype="text/csv", as_attachment=True, download_name="duplicate_report.csv")


@app.route("/api/fixinfo/check/start", methods=["POST"])
def api_fixinfo_check_start():
    data = json_body()
    roots = list(dict.fromkeys(r for r in str_list(data.get("roots")) if os.path.isdir(r)))
    if not roots:
        return jsonify({"error": "No valid folders to check."}), 400
    check = fix_options(data.get("check"), ("dates", "names", "ext", "undated"))
    if not any(check.values()):
        return jsonify({"error": "Pick at least one thing to check."}), 400
    job_id = str(uuid.uuid4())
    with JOBS_LOCK:
        JOBS[job_id] = {"status": "starting", "cancel": False, "found": 0, "current": ""}
    threading.Thread(target=run_fix_check, args=(job_id, roots, check), daemon=True).start()
    return jsonify({"job_id": job_id})


@app.route("/api/fixinfo/check/status/<job_id>")
def api_fixinfo_check_status(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": "not found"}), 404
    return jsonify({k: v for k, v in job.items() if k not in ("result", "cancel")})


@app.route("/api/fixinfo/check/result/<job_id>")
def api_fixinfo_check_result(job_id):
    job = JOBS.get(job_id)
    if not job or "result" not in job:
        return jsonify({"error": "not ready"}), 404
    return jsonify(job["result"])


@app.route("/api/fixinfo/apply/start", methods=["POST"])
def api_fixinfo_apply_start():
    data = json_body()
    paths = list(dict.fromkeys(str_list(data.get("paths"))))
    if not paths:
        return jsonify({"error": "No files selected"}), 400
    fix = fix_options(data.get("fix"), FIX_KINDS)
    if not any(fix.values()):
        return jsonify({"error": "Pick at least one kind of fix."}), 400
    undated = data.get("undated") is True
    return jsonify({"job_id": start_op_job("fix", run_fix_apply, paths, fix, undated)})


@app.route("/api/fixinfo/log")
def api_fixinfo_log():
    batches = read_fix_log()
    last = batches[-1] if batches else None
    return jsonify({
        "batches": len(batches),
        "total_files": sum(len(b.get("items", [])) for b in batches),
        "last_count": len(last.get("items", [])) if last else 0,
        "last_time": last.get("time") if last else None,
    })


@app.route("/api/fixinfo/undo/start", methods=["POST"])
def api_fixinfo_undo_start():
    if not read_fix_log():
        return jsonify({"error": "Nothing to undo."}), 400
    data = json_body()
    return jsonify({"job_id": start_op_job("unfix", run_fix_undo, data.get("all") is True)})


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
