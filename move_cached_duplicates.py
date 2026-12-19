#!/usr/bin/env python3
"""
move_cached_duplicates.py
--------------------------
Standalone helper that reuses the hash caches built by Duplicate Image
Finder (the .dif_cache/*.json files next to app.py) to find EXACT
duplicate files and move all-but-one copy of each into a destination
folder - without opening the browser app or re-scanning anything.

It merges every cache file it finds, so it also catches duplicates
between two *different* scans (e.g. the same photo saved under both a
"Pictures" folder and an "iPhone backup" folder you scanned separately).

IMPORTANT - run this on the same machine where the cache was built. The
cache stores absolute file paths, so a cache built on a Mac (/Volumes/...)
means nothing on Windows (D:\\...) and vice versa. On each machine, start the
app (run.sh / run.command on macOS, run.bat on Windows), scan your folders
once through the browser, then run this script on that same machine.

COVERAGE NOTE: a file only ends up in the cache with a saved hash if it
shared its file size with at least one other file during the scan that
originally cached it (that's when Duplicate Image Finder bothers hashing
anything). A file that was completely alone - no same-size sibling - in
every scan that ever touched it won't have a cached hash, so it can't be
matched here. This makes the script fast (no re-reading your whole
library), but not a fully exhaustive substitute for a real scan that
covers all the relevant folders together in one go.

Every candidate duplicate found in the cache is re-verified against the
live file (still exists, same size, and - unless --trust-cache is used -
a freshly computed hash) before anything is moved, since the cache can go
stale if a file was edited or replaced since it was last scanned.

Every real (non --dry-run) move is recorded in the app's move log
(.dif_move_log.json next to this script), so the browser app's "Revert
moved files" button can put the files back.

Usage examples (macOS / Linux - or double-click move_cached_duplicates.command):
    python3 move_cached_duplicates.py --dest "/Volumes/Backup/DuplicatesToReview"
    python3 move_cached_duplicates.py --dest ~/Dupes --dry-run
    python3 move_cached_duplicates.py --dest ~/Dupes --keep oldest
    python3 move_cached_duplicates.py --list
    python3 move_cached_duplicates.py --dest ~/Dupes --cache-dir "/Volumes/Backup/.dif_cache"

Usage examples (Windows - or double-click move_cached_duplicates.bat):
    python move_cached_duplicates.py --dest "D:\\DuplicatesToReview"
    python move_cached_duplicates.py --dest "D:\\Dupes" --dry-run
    python move_cached_duplicates.py --dest "D:\\Dupes" --keep oldest
    python move_cached_duplicates.py --list
    python move_cached_duplicates.py --dest "D:\\Dupes" --cache-dir "C:\\some\\other\\.dif_cache"

No external dependencies - just the Python standard library - so this
runs with a plain `python` / `python3` install; no venv or `pip install`
needed.
"""
import argparse
import ctypes
import hashlib
import json
import os
import plistlib
import shutil
import string
import subprocess
import sys
import time
import uuid

# Same file the browser app uses, so its "Revert moved files" button can
# undo moves made by this script too.
MOVE_LOG_NAME = ".dif_move_log.json"


def load_all_caches(cache_dir):
    """Merges every cache file in cache_dir (except index.json) into one
    dict: {path: {"size": ..., "mtime": ..., "sha256": ...}}. Only entries
    that have a saved sha256 are kept - phash-only entries can't help with
    exact-duplicate matching."""
    merged = {}
    if not os.path.isdir(cache_dir):
        return merged
    for name in sorted(os.listdir(cache_dir)):
        if not name.endswith(".json") or name == "index.json":
            continue
        full = os.path.join(cache_dir, name)
        try:
            with open(full, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:  # noqa: BLE001
            print(f"  (skipping unreadable cache file {name}: {e})")
            continue
        if not isinstance(data, dict):
            print(f"  (skipping cache file {name}: unexpected format)")
            continue
        for path, entry in data.items():
            if not isinstance(entry, dict) or not isinstance(entry.get("sha256"), str):
                continue
            if not entry.get("size"):
                continue  # empty files all "match" each other - not real duplicates
            # The same path can appear in several caches (overlapping scans).
            # Keep the most recently hashed version of it.
            prev = merged.get(path)
            if prev is None or (entry.get("mtime") or 0) > (prev.get("mtime") or 0):
                merged[path] = entry
    return merged


def list_cached_scans(cache_dir):
    index_path = os.path.join(cache_dir, "index.json")
    try:
        with open(index_path, "r", encoding="utf-8") as f:
            index = json.load(f)
    except Exception:
        index = {}
    if not index:
        print(f"No cached scans found in {cache_dir}")
        return
    print(f"Cached scans in {cache_dir}:\n")
    for cid, meta in index.items():
        roots = ", ".join(meta.get("roots", [])) or "(unknown folders)"
        updated = meta.get("updated")
        updated_str = time.strftime("%Y-%m-%d %H:%M", time.localtime(updated)) if updated else "unknown"
        print(f"  {cid}  ({meta.get('file_count', 0)} files cached, updated {updated_str})")
        print(f"      {roots}\n")


def sha256_file(path, block_size=1 << 20):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(block_size), b""):
            h.update(chunk)
    return h.hexdigest()


def human_size(n):
    units = ["B", "KB", "MB", "GB", "TB"]
    n = float(n)
    i = 0
    while n >= 1024 and i < len(units) - 1:
        n /= 1024
        i += 1
    return f"{n:.0f}{units[i]}" if i == 0 else f"{n:.1f}{units[i]}"


def unique_dest_path(dest_dir, filename):
    """Picks a filename in dest_dir that won't overwrite anything already
    there, appending " (1)", " (2)", etc. if needed."""
    target = os.path.join(dest_dir, filename)
    if not os.path.lexists(target):
        return target
    stem, ext = os.path.splitext(filename)
    i = 1
    while True:
        candidate = os.path.join(dest_dir, f"{stem} ({i}){ext}")
        if not os.path.lexists(candidate):
            return candidate
        i += 1


def is_under(path, folder):
    """True if path lives anywhere inside `folder` (any spelling of it)."""
    if not os.path.isdir(folder):
        return False
    cur = os.path.dirname(os.path.abspath(path))
    while True:
        try:
            if os.path.samefile(cur, folder):
                return True
        except OSError:
            pass
        parent = os.path.dirname(cur)
        if parent == cur:
            return False
        cur = parent


# --- Move log shared with the browser app -----------------------------------
def _volume_root(path):
    """'D:' for 'D:\\a', '/Volumes/Name' for '/Volumes/Name/a', else ''."""
    if len(path) >= 2 and path[1] == ":" and path[0] in string.ascii_letters:
        return path[:2].upper()
    parts = path.split("/")
    if len(parts) >= 3 and parts[0] == "" and parts[1] == "Volumes" and parts[2]:
        return "/Volumes/" + parts[2]
    return ""


def _volume_serial(root):
    """Stable ID of the external volume at root - the Windows volume serial
    or the macOS volume UUID - so the app can still revert these moves after
    the drive comes back under a new letter or /Volumes name. None if it
    can't be read."""
    if len(root) == 2 and root[1] == ":":
        if not hasattr(ctypes, "windll"):
            return None
        try:
            serial = ctypes.c_ulong(0)
            ok = ctypes.windll.kernel32.GetVolumeInformationW(
                ctypes.c_wchar_p(root + "\\"), None, 0,
                ctypes.byref(serial), None, None, None, 0)
            return serial.value if ok else None
        except Exception:  # noqa: BLE001
            return None
    if sys.platform == "darwin" and root.startswith("/Volumes/"):
        try:
            out = subprocess.run(["diskutil", "info", "-plist", root],
                                 capture_output=True, timeout=10)
            if out.returncode == 0:
                return plistlib.loads(out.stdout).get("VolumeUUID") or None
        except Exception:  # noqa: BLE001
            return None
    return None


def _volumes_for_paths(paths):
    vols = {}
    for p in paths:
        d = _volume_root(p)
        if d and d not in vols:
            s = _volume_serial(d)
            if s is not None:
                vols[d] = s
    return vols


def record_moves(log_path, dest, moves):
    """Append one batch to the app's move log, in the app's format."""
    if not moves:
        return
    try:
        with open(log_path, "r", encoding="utf-8") as f:
            batches = json.load(f)
        if not isinstance(batches, list):
            batches = []
    except (OSError, ValueError):
        batches = []
    all_paths = [dest] + [m["from"] for m in moves] + [m["to"] for m in moves]
    batches.append({
        "id": str(uuid.uuid4()),
        "time": time.time(),
        "dest": dest,
        "moves": moves,
        "volumes": _volumes_for_paths(all_paths),
    })
    tmp = log_path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(batches, f, indent=2)
    os.replace(tmp, log_path)


def main():
    parser = argparse.ArgumentParser(
        description="Move exact-duplicate files (found via Duplicate Image Finder's "
                     "cached scans) into a destination folder, keeping one copy of each."
    )
    parser.add_argument("--dest", help="Destination folder for the duplicate copies (created if missing).")
    parser.add_argument("--cache-dir", default=None,
                         help="Path to the .dif_cache folder (default: next to this script).")
    parser.add_argument("--keep", choices=["oldest", "newest"], default="newest",
                         help="Which copy in each duplicate group to leave in place (default: newest).")
    parser.add_argument("--trust-cache", action="store_true",
                         help="Skip re-hashing candidate files before moving - faster, but risks "
                              "moving a file whose content changed (same size) since it was cached.")
    parser.add_argument("--dry-run", action="store_true",
                         help="Show what would be moved without actually moving anything.")
    parser.add_argument("--list", action="store_true",
                         help="List the cached scans found and exit (no moving).")
    parser.add_argument("--no-log", action="store_true",
                         help="Don't record the moves in the app's move log (they then can't be "
                              "reverted from the browser app).")
    args = parser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    cache_dir = args.cache_dir or os.path.join(script_dir, ".dif_cache")

    if args.list:
        list_cached_scans(cache_dir)
        return

    if not os.path.isdir(cache_dir):
        print(f"No cache folder at {cache_dir} - scan some folders in the browser app first, "
              "or point --cache-dir at an existing .dif_cache folder.")
        sys.exit(1)

    dest = args.dest
    if not dest:
        try:
            dest = input("Destination folder for duplicate copies: ")
        except EOFError:  # run non-interactively without --dest
            dest = ""
    dest = (dest or "").strip().strip('"').strip()
    if not dest:
        print("No destination given - nothing to do.")
        sys.exit(1)
    # Absolute, so the move log (and the app's revert) don't depend on the
    # folder this happened to be run from.
    dest = os.path.abspath(os.path.expanduser(dest))
    if os.path.exists(dest) and not os.path.isdir(dest):
        print(f"Destination exists but is not a folder: {dest}")
        sys.exit(1)

    print(f"Loading cached scans from: {cache_dir}")
    merged = load_all_caches(cache_dir)
    print(f"  {len(merged)} file(s) with a cached hash across all scans found there.\n")

    hash_map = {}
    for path, entry in merged.items():
        hash_map.setdefault(entry["sha256"], []).append((path, entry))
    candidate_groups = [v for v in hash_map.values() if len(v) > 1]
    print(f"Found {len(candidate_groups)} candidate duplicate group(s) from the cache.\n")

    if not candidate_groups:
        print("Nothing to do.")
        return

    if not args.dry_run:
        os.makedirs(dest, exist_ok=True)

    counters = {"moved": 0, "missing": 0, "changed": 0, "same_file": 0, "freed": 0}
    errors = []
    moves = []  # {"from", "to"} for the app's move log
    try:
        move_groups(candidate_groups, args, dest, moves, errors, counters)
    except KeyboardInterrupt:
        print("\nInterrupted - stopping. Files moved so far are still recorded for revert.")
    finally:
        # Record whatever moved, even after Ctrl+C or an unexpected error.
        if moves and not args.no_log:
            try:
                record_moves(os.path.join(script_dir, MOVE_LOG_NAME), dest, moves)
            except OSError as e:
                print(f"\nWARNING: could not write the move log ({e}). Moved files:")
                for m in moves:
                    print(f"  {m['from']} -> {m['to']}")
    moved_count, freed_bytes = counters["moved"], counters["freed"]
    skipped_missing, skipped_changed = counters["missing"], counters["changed"]
    skipped_same_file = counters["same_file"]

    print()
    verb = "Would move" if args.dry_run else "Moved"
    freed_verb = "would free" if args.dry_run else "freed"
    print(f"{verb} {moved_count} file(s), {freed_verb} {human_size(freed_bytes)}.")
    if moves and not args.no_log:
        print("These moves can be undone from the browser app (\"Revert moved files\").")
    if skipped_missing:
        print(f"Skipped {skipped_missing} file(s) that no longer exist on disk.")
    if skipped_changed:
        print(f"Skipped {skipped_changed} file(s) whose size changed since they were cached.")
    if skipped_same_file:
        print(f"Ignored {skipped_same_file} path(s) that are another name for a file already counted "
              "(symlink, hard link, or different letter case) - not real duplicates.")
    if errors:
        print(f"\n{len(errors)} error(s):")
        for e in errors[:20]:
            print(f"  {e}")
        if len(errors) > 20:
            print(f"  ...and {len(errors) - 20} more")


def move_groups(candidate_groups, args, dest, moves, errors, counters):
    """Re-verify each cached duplicate group against the live files and move
    all but one copy of each into dest. Appends to moves/errors and updates
    counters in place, so partial progress survives an interruption."""
    seen_inodes = {}  # (dev, ino) -> first path seen for that physical file
    for group in candidate_groups:
        # Re-verify each candidate against the live file - it must still
        # exist and match the cached size; unless --trust-cache, it also
        # must still hash the same right now. This costs a fresh read per
        # candidate file, but only for actual duplicate candidates, not
        # your whole library.
        verified = []
        for path, entry in group:
            # Copies already set aside in the destination (by an earlier run)
            # don't count: otherwise one of them could be "kept" and the last
            # copy in the library moved out as well.
            if is_under(path, dest):
                continue
            if not os.path.isfile(path):
                counters["missing"] += 1
                continue
            try:
                st = os.stat(path)
            except OSError:
                counters["missing"] += 1
                continue
            if st.st_size != entry.get("size"):
                counters["changed"] += 1
                continue
            # One physical file reachable by two cached paths (symlink, hard
            # link, or D:/Pics vs d:/pics) is not a duplicate of itself.
            if st.st_ino:
                key = (st.st_dev, st.st_ino)
                if key in seen_inodes and seen_inodes[key] != path:
                    counters["same_file"] += 1
                    continue
                seen_inodes[key] = path
            mtime_matches = abs((entry.get("mtime") or 0) - st.st_mtime) <= 1e-6
            if args.trust_cache and mtime_matches:
                real_hash = entry["sha256"]
            else:
                # Not trusting the cache, or the file was modified since it
                # was hashed (same size, new mtime): hash it fresh.
                try:
                    real_hash = sha256_file(path)
                except OSError as e:
                    errors.append(f"{path}: {e}")
                    continue
            verified.append((path, st.st_size, st.st_mtime, real_hash))

        # Re-group by the (possibly freshly computed) hash, in case the
        # cache had grouped files that no longer actually match.
        fresh_groups = {}
        for path, size, mtime, real_hash in verified:
            fresh_groups.setdefault(real_hash, []).append((path, size, mtime))

        for files in fresh_groups.values():
            if len(files) < 2:
                continue
            files.sort(key=lambda t: (t[2], t[0]))  # mtime ascending; path breaks ties
            keep_index = 0 if args.keep == "oldest" else len(files) - 1
            to_move = [f for i, f in enumerate(files) if i != keep_index]

            for path, size, mtime in to_move:
                base = os.path.basename(path)
                if args.dry_run:
                    print(f"  [dry-run] would move: {path}  ({human_size(size)})")
                    counters["moved"] += 1
                    counters["freed"] += size
                    continue
                target = unique_dest_path(dest, base)
                try:
                    shutil.move(path, target)
                    moves.append({"from": path, "to": target})
                    print(f"  moved: {path}\n      -> {target}")
                    counters["moved"] += 1
                    counters["freed"] += size
                except OSError as e:
                    errors.append(f"{path}: {e}")


if __name__ == "__main__":
    main()
