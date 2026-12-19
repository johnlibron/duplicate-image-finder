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
cache stores absolute file paths, so a cache built by scanning your Mac's
drives is useless on a Windows laptop and vice versa. To use this on
Windows: run `run.bat` there, scan your Windows folders/drives once
through the browser app (so .dif_cache has Windows paths in it), then
run this script on that same machine.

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

Usage examples:
    python move_cached_duplicates.py --dest "D:\\DuplicatesToReview"
    python move_cached_duplicates.py --dest "D:\\Dupes" --dry-run
    python move_cached_duplicates.py --dest "D:\\Dupes" --keep oldest
    python move_cached_duplicates.py --list
    python move_cached_duplicates.py --dest "D:\\Dupes" --cache-dir "C:\\some\\other\\.dif_cache"

No external dependencies - just the Python standard library - so this
runs with a plain `python` install; no venv or `pip install` needed.
"""
import argparse
import hashlib
import json
import os
import shutil
import sys
import time


def load_all_caches(cache_dir):
    """Merges every cache file in cache_dir (except index.json) into one
    dict: {path: {"size": ..., "mtime": ..., "sha256": ...}}. Only entries
    that have a saved sha256 are kept - phash-only entries can't help with
    exact-duplicate matching."""
    merged = {}
    if not os.path.isdir(cache_dir):
        return merged
    for name in os.listdir(cache_dir):
        if not name.endswith(".json") or name == "index.json":
            continue
        full = os.path.join(cache_dir, name)
        try:
            with open(full, "r", encoding="utf-8") as f:
                data = json.load(f)
        except Exception as e:  # noqa: BLE001
            print(f"  (skipping unreadable cache file {name}: {e})")
            continue
        for path, entry in data.items():
            if "sha256" in entry:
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
    if not os.path.exists(target):
        return target
    stem, ext = os.path.splitext(filename)
    i = 1
    while True:
        candidate = os.path.join(dest_dir, f"{stem} ({i}){ext}")
        if not os.path.exists(candidate):
            return candidate
        i += 1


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
    args = parser.parse_args()

    script_dir = os.path.dirname(os.path.abspath(__file__))
    cache_dir = args.cache_dir or os.path.join(script_dir, ".dif_cache")

    if args.list:
        list_cached_scans(cache_dir)
        return

    dest = args.dest
    if not dest:
        dest = input("Destination folder for duplicate copies: ").strip().strip('"')
    if not dest:
        print("No destination given - nothing to do.")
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

    moved_count = 0
    skipped_missing = 0
    skipped_changed = 0
    freed_bytes = 0
    errors = []

    for group in candidate_groups:
        # Re-verify each candidate against the live file - it must still
        # exist and match the cached size; unless --trust-cache, it also
        # must still hash the same right now. This costs a fresh read per
        # candidate file, but only for actual duplicate candidates, not
        # your whole library.
        verified = []
        for path, entry in group:
            if not os.path.isfile(path):
                skipped_missing += 1
                continue
            try:
                st = os.stat(path)
            except OSError:
                skipped_missing += 1
                continue
            if st.st_size != entry.get("size"):
                skipped_changed += 1
                continue
            if args.trust_cache:
                real_hash = entry["sha256"]
            else:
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
            files.sort(key=lambda t: t[2])  # sort by mtime ascending
            keep_index = 0 if args.keep == "oldest" else len(files) - 1
            to_move = [f for i, f in enumerate(files) if i != keep_index]

            for path, size, mtime in to_move:
                base = os.path.basename(path)
                if args.dry_run:
                    print(f"  [dry-run] would move: {path}  ({human_size(size)})")
                    moved_count += 1
                    freed_bytes += size
                    continue
                target = unique_dest_path(dest, base)
                try:
                    shutil.move(path, target)
                    print(f"  moved: {path}\n      -> {target}")
                    moved_count += 1
                    freed_bytes += size
                except OSError as e:
                    errors.append(f"{path}: {e}")

    print()
    verb = "Would move" if args.dry_run else "Moved"
    freed_verb = "would free" if args.dry_run else "freed"
    print(f"{verb} {moved_count} file(s), {freed_verb} {human_size(freed_bytes)}.")
    if skipped_missing:
        print(f"Skipped {skipped_missing} file(s) that no longer exist on disk.")
    if skipped_changed:
        print(f"Skipped {skipped_changed} file(s) whose size changed since they were cached.")
    if errors:
        print(f"\n{len(errors)} error(s):")
        for e in errors[:20]:
            print(f"  {e}")
        if len(errors) > 20:
            print(f"  ...and {len(errors) - 20} more")


if __name__ == "__main__":
    main()
