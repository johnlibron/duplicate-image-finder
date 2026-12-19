"""
Original capture dates for photos and videos, and the file-system side of
putting them back: reading a file's "created" time, setting it, and naming a
file after its capture time.

Where an original date can come from, best first:
  1. Photo EXIF DateTimeOriginal (with its OffsetTimeOriginal time zone when
     the camera wrote one - iPhones and newer Androids do).
  2. Video metadata: the QuickTime creation date with time zone (iPhone), or
     the MP4/MOV movie header creation time (UTC; most phones and cameras).
  3. A Google Takeout sidecar (IMG_1234.jpg.json) - Takeout downloads carry
     the download date as their file date, and keep the real one here.
  4. A date (and maybe time) in the file name, e.g. IMG_20190512_123456,
     "WhatsApp Image 2019-05-12 at 12.34.56", IMG-20190512-WA0001.
"""
import os
import re
import sys
import json
import time
import ctypes
import struct
import datetime

try:
    from PIL import Image
except ImportError:
    Image = None

MIN_VALID_YEAR = 2000
EXIF_IFD_POINTER = 0x8769
TAG_DATETIME_ORIGINAL = 36867
TAG_DATETIME_DIGITIZED = 36868
TAG_OFFSET_TIME_ORIGINAL = 36881
TAG_OFFSET_TIME_DIGITIZED = 36882

SOURCE_LABELS = {
    "exif": "photo metadata (EXIF)",
    "video": "video metadata",
    "takeout": "Google Takeout .json",
    "name": "file name",
}


class OriginalDate:
    """wall: naive local clock time the photo/video was taken (used for
    names). epoch: the actual moment, used to set file dates. tz_known: False
    when the source has no time zone and `epoch` assumes this computer's
    zone. has_time: False when only the day is known."""
    __slots__ = ("wall", "epoch", "source", "tz_known", "has_time")

    def __init__(self, wall, epoch, source, tz_known, has_time=True):
        self.wall, self.epoch, self.source = wall, epoch, source
        self.tz_known, self.has_time = tz_known, has_time

    def to_list(self):
        return [self.wall.isoformat(), self.epoch, self.source, self.tz_known, self.has_time]

    @classmethod
    def from_list(cls, v):
        try:
            return cls(datetime.datetime.fromisoformat(v[0]), float(v[1]), str(v[2]), bool(v[3]), bool(v[4]))
        except (TypeError, ValueError, IndexError):
            return None


def _plausible(dt):
    """Rejects placeholder dates (0000:00:00, 1970, 1904, 1980 FAT default)
    and dates in the future (a camera with its clock unset)."""
    if dt is None or dt.year < MIN_VALID_YEAR:
        return False
    return dt <= datetime.datetime.now() + datetime.timedelta(days=2)


def local_epoch(wall):
    """Epoch for a naive wall-clock time read as this computer's local time."""
    try:
        return time.mktime(wall.timetuple()) + wall.microsecond / 1e6
    except (OverflowError, ValueError):
        return None


# --- Photos -----------------------------------------------------------------
_EXIF_DT = re.compile(r"^\s*(\d{4}):(\d{2}):(\d{2})[ T](\d{2}):(\d{2}):(\d{2})")
_TZ = re.compile(r"^\s*([+-])(\d{2}):?(\d{2})\s*$")


def _parse_exif_datetime(val):
    if isinstance(val, bytes):
        val = val.decode("ascii", "ignore")
    m = _EXIF_DT.match(str(val or "").replace("\x00", ""))
    if not m:
        return None
    try:
        dt = datetime.datetime(*(int(x) for x in m.groups()))
    except ValueError:
        return None
    return dt if _plausible(dt) else None


def _parse_offset(val):
    """'+08:00' -> 28800 seconds, or None."""
    if isinstance(val, bytes):
        val = val.decode("ascii", "ignore")
    m = _TZ.match(str(val or "").replace("\x00", ""))
    if not m:
        return None
    secs = int(m.group(2)) * 3600 + int(m.group(3)) * 60
    if secs > 14 * 3600:
        return None
    return -secs if m.group(1) == "-" else secs


def _from_wall(wall, offset, source):
    if offset is not None:
        epoch = (wall - datetime.datetime(1970, 1, 1)).total_seconds() - offset
        return OriginalDate(wall, epoch, source, True)
    epoch = local_epoch(wall)
    return OriginalDate(wall, epoch, source, False) if epoch is not None else None


TAG_MAKE = 271


def phone_maker(make):
    """'iphone' / 'samsung' / '' from a camera Make string."""
    low = (make or "").strip().lower()
    if low.startswith("apple"):
        return "iphone"
    if "samsung" in low:
        return "samsung"
    return ""


def read_image_info(path):
    """(Pillow format name or None, OriginalDate from EXIF or None,
    phone maker 'iphone' / 'samsung' / ''). Only reads the header - the
    pixels are never decoded."""
    if Image is None:
        return None, None, ""
    try:
        with Image.open(path) as im:
            fmt = im.format
            try:
                ex = im.getexif()
            except Exception:
                return fmt, None, ""
            if not ex:
                return fmt, None, ""
            make = ex.get(TAG_MAKE)
            maker = phone_maker(make.decode("ascii", "ignore") if isinstance(make, bytes) else make)
            try:
                sub = ex.get_ifd(EXIF_IFD_POINTER)
            except Exception:
                sub = {}
            # IFD0 DateTime (306) is deliberately NOT used: editors update it,
            # so it's the last-edited time, not when the photo was taken.
            for tag, off_tag in ((TAG_DATETIME_ORIGINAL, TAG_OFFSET_TIME_ORIGINAL),
                                 (TAG_DATETIME_DIGITIZED, TAG_OFFSET_TIME_DIGITIZED)):
                wall = _parse_exif_datetime(sub.get(tag) or ex.get(tag))
                if wall:
                    return fmt, _from_wall(wall, _parse_offset(sub.get(off_tag) or ex.get(off_tag)), "exif"), maker
            return fmt, None, maker
    except Exception:
        return None, None, ""


# Pillow format -> extensions that are correct for it (first one is used
# when the extension has to change).
FORMAT_EXTS = {
    "JPEG": (".jpg", ".jpeg", ".jpe", ".jfif"),
    "MPO": (".jpg", ".jpeg", ".jpe"),       # multi-picture JPEG from some cameras
    "PNG": (".png",),
    "GIF": (".gif",),
    "WEBP": (".webp",),
    "BMP": (".bmp", ".dib"),
    "TIFF": (".tif", ".tiff"),
    "HEIF": (".heic", ".heif", ".hif"),
}


def correct_extension(fmt, ext):
    """None when `ext` suits the real format `fmt` (or the format is not one
    we know); otherwise the extension the file should have, in the same
    upper/lower case style as the current one."""
    good = FORMAT_EXTS.get(fmt or "")
    if not good or ext.lower() in good:
        return None
    new = good[0]
    return new.upper() if ext[1:].isupper() else new


# --- Videos (MP4 / MOV / M4V / 3GP) -------------------------------------------
MP4_EPOCH_OFFSET = 2082844800  # seconds from 1904-01-01 to 1970-01-01
_ISO_TZ = re.compile(r"^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2}):(\d{2})(?:\.\d+)?(Z|[+-]\d{2}:?\d{2})?")


def _boxes(f, start, end):
    """Yields (type, payload_start, payload_end) for ISO-BMFF boxes in
    [start, end). Stops at anything malformed instead of raising."""
    pos = start
    while pos + 8 <= end:
        f.seek(pos)
        hdr = f.read(8)
        if len(hdr) < 8:
            return
        size, typ = struct.unpack(">I4s", hdr)
        head = 8
        if size == 1:
            big = f.read(8)
            if len(big) < 8:
                return
            size = struct.unpack(">Q", big)[0]
            head = 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            return
        yield typ, pos + head, pos + size
        pos += size


def _child(f, start, end, typ):
    for t, s, e in _boxes(f, start, end):
        if t == typ:
            return s, e
    return None


def _quicktime_keys(f, moov):
    """QuickTime metadata from moov/meta (keys + ilst) as {key: text}, e.g.
    com.apple.quicktime.creationdate -> '2019-05-12T12:34:56+0800' and
    com.apple.quicktime.make -> 'Apple'."""
    out = {}
    meta = _child(f, moov[0], moov[1], b"meta")
    if not meta:
        return out
    # QuickTime 'meta' has no version/flags header; ISO 'meta' does.
    start = meta[0]
    f.seek(start)
    if f.read(4) == b"\x00\x00\x00\x00":
        start += 4
    keys = _child(f, start, meta[1], b"keys")
    ilst = _child(f, start, meta[1], b"ilst")
    if not keys or not ilst:
        return out
    f.seek(keys[0] + 4)
    count = struct.unpack(">I", f.read(4))[0]
    names, pos = {}, keys[0] + 8
    for i in range(1, min(count, 512) + 1):
        f.seek(pos)
        raw = f.read(8)
        if len(raw) < 8:
            break
        ksize = struct.unpack(">I", raw[:4])[0]
        if ksize < 8:
            break
        names[i] = f.read(ksize - 8).decode("utf-8", "ignore")
        pos += ksize
    wanted = {"com.apple.quicktime.creationdate", "com.apple.quicktime.make"}
    for t, s, e in _boxes(f, ilst[0], ilst[1]):
        name = names.get(struct.unpack(">I", t)[0])
        if name not in wanted:
            continue
        data = _child(f, s, e, b"data")
        if not data or data[1] - data[0] < 8:
            continue
        f.seek(data[0] + 8)  # skip type + locale
        out[name] = f.read(min(64, data[1] - data[0] - 8)).decode("utf-8", "ignore").strip("\x00 ")
    return out


def _udta_make(f, moov):
    """Camera make from the older moov/udta '\xa9mak' tag, or ''."""
    udta = _child(f, moov[0], moov[1], b"udta")
    mak = udta and _child(f, udta[0], udta[1], b"\xa9mak")
    if not mak or mak[1] - mak[0] < 4:
        return ""
    f.seek(mak[0])
    n = struct.unpack(">H", f.read(2))[0]
    f.read(2)  # language
    return f.read(min(n, 64)).decode("utf-8", "ignore").strip("\x00 ")


def _qt_date(text):
    m = _ISO_TZ.match(text or "")
    if not m:
        return None
    try:
        wall = datetime.datetime(*(int(x) for x in m.groups()[:6]))
    except ValueError:
        return None
    if not _plausible(wall):
        return None
    tz = m.group(7)
    offset = 0 if tz == "Z" else (_parse_offset(tz[:3] + ":" + tz[-2:]) if tz else None)
    return _from_wall(wall, offset, "video")


def _samsung_video(f, moov, size):
    """Samsung phones add their own boxes: 'smta' inside moov/udta, and a
    'sefd' box at the top level (slow-motion / edit data)."""
    udta = _child(f, moov[0], moov[1], b"udta")
    if udta and (_child(f, udta[0], udta[1], b"smta") or _child(f, udta[0], udta[1], b"smrd")):
        return True
    return bool(_child(f, 0, size, b"sefd"))


def read_video_info(path):
    """(OriginalDate or None, phone maker 'iphone' / 'samsung' / '') for an
    MP4/MOV-family file. Seeks to the 'moov' box - never reads the video."""
    try:
        size = os.path.getsize(path)
        with open(path, "rb") as f:
            moov = _child(f, 0, size, b"moov")
            if not moov:
                return None, ""
            meta = _quicktime_keys(f, moov)
            maker = phone_maker(meta.get("com.apple.quicktime.make") or _udta_make(f, moov))
            if not maker and _samsung_video(f, moov, size):
                maker = "samsung"
            qt = _qt_date(meta.get("com.apple.quicktime.creationdate"))
            if qt:
                return qt, maker
            mvhd = _child(f, moov[0], moov[1], b"mvhd")
            if not mvhd:
                return None, maker
            f.seek(mvhd[0])
            version = f.read(4)[0]
            raw = f.read(8 if version == 1 else 4)
            secs = struct.unpack(">Q" if version == 1 else ">I", raw)[0]
            if not secs:
                return None, maker
            epoch = secs - MP4_EPOCH_OFFSET
            # The movie header is UTC; show it as this computer's local time.
            wall = datetime.datetime.fromtimestamp(epoch)
            if not _plausible(wall):
                return None, maker
            return OriginalDate(wall, float(epoch), "video", True), maker
    except (OSError, struct.error, IndexError, OverflowError, ValueError):
        return None, ""


def read_video_date(path):
    return read_video_info(path)[0]


# --- Google Takeout sidecars ------------------------------------------------
_DUP_SUFFIX = re.compile(r"^(.*)(\(\d+\))(\.[^.]+)$")


def takeout_sidecar(path, dir_names=None):
    """Path of the Takeout .json that describes `path`, or None. dir_names:
    the folder's file names, if the caller already listed it."""
    folder, fn = os.path.split(path)
    cands = [fn + ".json", fn + ".supplemental-metadata.json"]
    m = _DUP_SUFFIX.match(fn)  # Takeout names IMG(1).jpg's file IMG.jpg(1).json
    if m:
        cands.append(m.group(1) + m.group(3) + m.group(2) + ".json")
    if dir_names is None:
        try:
            dir_names = os.listdir(folder)
        except OSError:
            return None
    lower = {n.lower(): n for n in dir_names if n.lower().endswith(".json")}
    for c in cands:
        if c.lower() in lower:
            return os.path.join(folder, lower[c.lower()])
    # Newer Takeouts cut long names short: IMG_1234.jpg.supplemental-metad.json
    prefix = (fn + ".").lower()
    for low, real in lower.items():
        if low.startswith(prefix) and low.startswith(prefix + "supp"):
            return os.path.join(folder, real)
    return None


def read_takeout_date(path, dir_names=None):
    side = takeout_sidecar(path, dir_names)
    if not side:
        return None
    try:
        if os.path.getsize(side) > 1 << 20:
            return None
        with open(side, "r", encoding="utf-8") as f:
            data = json.load(f)
        ts = float(data["photoTakenTime"]["timestamp"])
    except (OSError, ValueError, KeyError, TypeError):
        return None
    try:
        wall = datetime.datetime.fromtimestamp(ts)
    except (OverflowError, OSError, ValueError):
        return None
    return OriginalDate(wall, ts, "takeout", True) if _plausible(wall) else None


# --- Dates in file names ------------------------------------------------------
_NAME_DT = re.compile(
    r"(?<!\d)((?:19|20)\d{2})[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
    r"(?:(?:[ _T-]|\s+at\s+)(\d{2})[-_.:h]?(\d{2})[-_.:m]?(\d{2})(?:\s*([AaPp])[Mm])?)?",
)
_WA_SEQ = re.compile(r"-WA(\d{4})", re.I)


class NameDate:
    __slots__ = ("wall", "has_time", "is_utc", "span")

    def __init__(self, wall, has_time, is_utc, span):
        self.wall, self.has_time, self.is_utc, self.span = wall, has_time, is_utc, span


def parse_name_date(filename):
    """The date (and time, when there is one) written in a file name."""
    stem = os.path.splitext(filename)[0]
    for m in _NAME_DT.finditer(stem):
        y, mo, d, hh, mi, ss, ap = m.groups()
        try:
            if hh is not None:
                h = int(hh)
                if ap:
                    if not 1 <= h <= 12:
                        continue
                    h = h % 12 + (12 if ap.lower() == "p" else 0)
                wall = datetime.datetime(int(y), int(mo), int(d), h, int(mi), int(ss))
                has_time = True
            else:
                wall = datetime.datetime(int(y), int(mo), int(d))
                has_time = False
        except ValueError:
            # 12:34:99 is not a time - fall back to just the date part
            try:
                wall = datetime.datetime(int(y), int(mo), int(d))
                has_time = False
            except ValueError:
                continue
        if not _plausible(wall):
            continue
        # Google Pixel names (PXL_20190512_123456789) are in UTC.
        is_utc = has_time and stem.upper().startswith("PXL_")
        return NameDate(wall, has_time, is_utc, m.span())
    return None


def original_from_name(filename):
    """OriginalDate from a file name. A name with only a day (WhatsApp's
    IMG-20190512-WA0001) gets 12:00 that day, plus the WA number as seconds
    so the files keep their order."""
    nd = parse_name_date(filename)
    if not nd:
        return None
    if nd.has_time:
        if nd.is_utc:
            epoch = (nd.wall - datetime.datetime(1970, 1, 1)).total_seconds()
            return OriginalDate(datetime.datetime.fromtimestamp(epoch), epoch, "name", True)
        return _from_wall(nd.wall, None, "name")
    wall = nd.wall.replace(hour=12)
    seq = _WA_SEQ.search(filename)
    if seq:
        wall += datetime.timedelta(seconds=min(int(seq.group(1)), 3599))
    epoch = local_epoch(wall)
    return OriginalDate(wall, epoch, "name", False, has_time=False) if epoch is not None else None


# --- Comparing --------------------------------------------------------------
TOLERANCE = 120  # seconds; FAT/exFAT keep times to 2 s, copies can drift a little
MAX_TZ_SHIFT = 14 * 3600


def time_matches(actual, orig):
    """Does a file time agree with the original date? Without a known time
    zone, the original is only known as a wall-clock time, so a file date
    that differs by a whole time-zone step (photo taken abroad, or the
    computer in another zone) still counts as right."""
    if actual is None or orig is None:
        return True
    if not orig.has_time:
        try:
            return datetime.datetime.fromtimestamp(actual).date() == orig.wall.date()
        except (OverflowError, OSError, ValueError):
            return False
    diff = abs(actual - orig.epoch)
    if diff <= TOLERANCE:
        return True
    if not orig.tz_known and diff <= MAX_TZ_SHIFT + TOLERANCE:
        r = diff % 900  # zones are whole quarter hours
        return min(r, 900 - r) <= TOLERANCE
    return False


def name_date_matches(nd, orig):
    """Does the date written in a name agree with the original date?"""
    if nd.has_time:
        name_epoch = ((nd.wall - datetime.datetime(1970, 1, 1)).total_seconds()
                      if nd.is_utc else local_epoch(nd.wall))
        if name_epoch is None:
            return True
        # Names are written in whatever zone the phone was in, so allow any
        # zone difference - a wrong name is usually off by days or years.
        return abs(name_epoch - orig.epoch) <= MAX_TZ_SHIFT + TOLERANCE
    return abs((nd.wall.date() - orig.wall.date()).days) <= 1


# --- New names ------------------------------------------------------------
HEIF_EXTS = {".heic", ".heif", ".hif"}


def name_for(wall):
    """New name (without extension) for a file taken at `wall`, e.g.
    20190512_123456. Files from iPhone and Samsung phones are never renamed
    - they keep the phone's own naming."""
    return wall.strftime("%Y%m%d_%H%M%S")


# --- Created ("birth") time ---------------------------------------------------
def birth_time(st):
    """The file's created time, or None where the system doesn't keep one
    (most Linux setups)."""
    bt = getattr(st, "st_birthtime", None)
    if bt is not None:
        return bt
    if os.name == "nt":
        return st.st_ctime  # on Windows, ctime IS the creation time
    return None


class _AttrList(ctypes.Structure):
    _fields_ = [("bitmapcount", ctypes.c_ushort), ("reserved", ctypes.c_uint16),
                ("commonattr", ctypes.c_uint32), ("volattr", ctypes.c_uint32),
                ("dirattr", ctypes.c_uint32), ("fileattr", ctypes.c_uint32),
                ("forkattr", ctypes.c_uint32)]


class _Timespec(ctypes.Structure):
    _fields_ = [("tv_sec", ctypes.c_long), ("tv_nsec", ctypes.c_long)]


class _FileTime(ctypes.Structure):
    _fields_ = [("low", ctypes.c_uint32), ("high", ctypes.c_uint32)]


_libc = None


def set_birth_time(path, ts):
    """Sets the created time. Returns False where that isn't possible
    (Linux), raises OSError when the system refuses."""
    global _libc
    if sys.platform == "darwin":
        if _libc is None:
            _libc = ctypes.CDLL("/usr/lib/libc.dylib", use_errno=True)
        al = _AttrList(5, 0, 0x00000200, 0, 0, 0, 0)  # ATTR_BIT_MAP_COUNT, ATTR_CMN_CRTIME
        sec = int(ts // 1)
        spec = _Timespec(sec, int(round((ts - sec) * 1e9)) % 1_000_000_000)
        if _libc.setattrlist(os.fsencode(path), ctypes.byref(al), ctypes.byref(spec),
                             ctypes.c_size_t(ctypes.sizeof(spec)), ctypes.c_ulong(0)) != 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err), path)
        return True
    if os.name == "nt":
        k32 = ctypes.windll.kernel32
        k32.CreateFileW.restype = ctypes.c_void_p
        handle = k32.CreateFileW(str(path), 0x100,  # FILE_WRITE_ATTRIBUTES
                                 7, None, 3,         # share all, OPEN_EXISTING
                                 0x02000000, None)   # FILE_FLAG_BACKUP_SEMANTICS
        if handle in (None, ctypes.c_void_p(-1).value):
            raise ctypes.WinError()
        try:
            ticks = int((ts + 11644473600) * 10_000_000)
            ft = _FileTime(ticks & 0xFFFFFFFF, ticks >> 32)
            if not k32.SetFileTime(ctypes.c_void_p(handle), ctypes.byref(ft), None, None):
                raise ctypes.WinError()
        finally:
            k32.CloseHandle(ctypes.c_void_p(handle))
        return True
    return False


def set_file_dates(path, ts, atime=None):
    """Sets modified (and created, where the system has one) to `ts`.
    Access time is kept as it was unless `atime` is given."""
    st = os.stat(path)
    ns = int(round(ts * 1e9))
    os.utime(path, ns=(st.st_atime_ns if atime is None else int(round(atime * 1e9)), ns))
    set_birth_time(path, ts)
