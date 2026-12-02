"""Gennemgår billedmappen på NAS'en og læser dato, GPS og kamera fra billeder og videoer.

Ingen Home Assistant-afhængigheder her, så den kan testes for sig.
"""

from __future__ import annotations

import json
import math
import logging
import os
import re
import shutil
import subprocess
import unicodedata
from datetime import datetime, timezone

_LOGGER = logging.getLogger(__name__)

BILLED_EXT = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".webp", ".tif", ".tiff", ".bmp"}
VIDEO_EXT = {".mp4", ".mov", ".m4v", ".3gp", ".avi", ".mkv", ".mts", ".m2ts", ".wmv", ".mpg", ".mpeg", ".webm"}
SPRING_OVER = re.compile(r"^(\.|@|#recycle$|\$RECYCLE\.BIN$|System Volume Information$|Thumbs\.db$)", re.I)
SKAERM_RE = re.compile(r"screenshot|screen shot|skærmbillede|skaermbillede|screen_?cap|scrnli", re.I)

# Dato i filnavne: IMG_20230514_123011, 2023-05-14 12.30.11, VID-20230514-WA0003, PXL_20230514_103011123 …
_NAVN_DATO = re.compile(
    r"(?<!\d)((?:19[7-9]|20[0-4])\d)[-_.]?(0[1-9]|1[0-2])[-_.]?(0[1-9]|[12]\d|3[01])"
    r"(?:[ _T.-]?([01]\d|2[0-3])[-_.:h]?([0-5]\d)[-_.:m]?([0-5]\d)(?:\d{1,3})?)?"
)

_heif_klar = False


def aktiver_heif() -> bool:
    """iPhone-billeder (HEIC) kræver pillow-heif. Returnerer om det virker."""
    global _heif_klar
    if _heif_klar:
        return True
    try:
        import importlib

        importlib.invalidate_caches()  # pakken kan lige være installeret, mens Home Assistant kører
        from pillow_heif import register_heif_opener  # type: ignore

        register_heif_opener()
        _heif_klar = True
    except Exception as err:  # noqa: BLE001
        _LOGGER.debug("Fotografi: HEIC-understøttelse ikke klar: %s", err)
        _heif_klar = False
    return _heif_klar


def nfc(s: str) -> str:
    return unicodedata.normalize("NFC", s)


def type_af(navn: str) -> str | None:
    ext = os.path.splitext(navn)[1].lower()
    if ext in BILLED_EXT:
        return "b"
    if ext in VIDEO_EXT:
        return "v"
    return None


# ---------------------------------------------------------------- gennemgang af mapper


def gennemgaa(rod: str, udeluk: list[str] | None = None) -> dict[str, tuple[int, int]]:
    """Alle billeder og videoer under rod: {relativ sti: (størrelse, ændret-tid)}."""
    if not os.path.isdir(rod):
        raise FileNotFoundError(f"Mappen {rod} findes ikke")
    ud_set = {u.strip().lower() for u in (udeluk or []) if u.strip()}
    ud: dict[str, tuple[int, int]] = {}

    def gaa(mappe: str, rel: str) -> None:
        try:
            poster = list(os.scandir(mappe))
        except OSError as err:
            _LOGGER.debug("Fotografi: kan ikke læse %s: %s", mappe, err)
            return
        for e in poster:
            navn = nfc(e.name)
            if SPRING_OVER.match(navn) or navn.lower() in ud_set:
                continue
            r = f"{rel}/{navn}" if rel else navn
            try:
                if e.is_dir(follow_symlinks=False):
                    gaa(e.path, r)
                elif e.is_file() and type_af(navn):
                    st = e.stat()
                    if st.st_size > 0:
                        ud[r] = (st.st_size, int(st.st_mtime))
            except OSError:
                continue

    gaa(rod, "")
    return ud


# ---------------------------------------------------------------- datoer


def _dato_str(dt: datetime) -> str:
    return dt.strftime("%Y-%m-%d %H:%M:%S")


def dato_fra_navn(navn: str) -> str | None:
    m = _NAVN_DATO.search(navn)
    if not m:
        return None
    a, mo, d, h, mi, s = m.groups()
    try:
        dt = datetime(int(a), int(mo), int(d), int(h or 12), int(mi or 0), int(s or 0))
    except ValueError:
        return None
    if dt.year < 1970 or dt > datetime.now():
        return None
    return _dato_str(dt)


def _exif_dato(v) -> str | None:
    if not v:
        return None
    if isinstance(v, bytes):
        v = v.decode("ascii", "ignore")
    v = str(v).strip().replace("\x00", "")
    m = re.match(r"(\d{4})[:\-](\d\d)[:\-](\d\d)[ T](\d\d):(\d\d):?(\d\d)?", v)
    if not m:
        return None
    try:
        dt = datetime(*(int(x or 0) for x in m.groups()))
    except ValueError:
        return None
    if dt.year < 1900:
        return None
    return _dato_str(dt)


# ---------------------------------------------------------------- billeder


def _rationel(x) -> float:
    try:
        return float(x)
    except (TypeError, ValueError, ZeroDivisionError):
        try:
            return x[0] / x[1]
        except Exception:  # noqa: BLE001
            return 0.0


def gyldig_gps(g) -> bool:
    """Rigtig position? Afviser NaN (fx 0/0 i EXIF), 0,0 og tal uden for kortet."""
    try:
        la, lo = float(g[0]), float(g[1])
    except (TypeError, ValueError, IndexError):
        return False
    if not (math.isfinite(la) and math.isfinite(lo)):
        return False
    if abs(la) < 0.0001 and abs(lo) < 0.0001:
        return False
    return abs(la) <= 90 and abs(lo) <= 180


def _gps(gps: dict) -> list[float] | None:
    try:
        lat, lon = gps.get(2), gps.get(4)
        if not lat or not lon:
            return None
        f = lambda t: _rationel(t[0]) + _rationel(t[1]) / 60 + _rationel(t[2]) / 3600  # noqa: E731
        la, lo = f(lat), f(lon)
        if str(gps.get(1, "N")).upper().startswith("S"):
            la = -la
        if str(gps.get(3, "E")).upper().startswith("W"):
            lo = -lo
        if not gyldig_gps([la, lo]):
            return None
        return [round(la, 5), round(lo, 5)]
    except Exception:  # noqa: BLE001
        return None


def kamera_navn(maerke, model) -> str | None:
    rens = lambda s: re.sub(r"\s+", " ", (s.decode("ascii", "ignore") if isinstance(s, bytes) else str(s or "")).replace("\x00", "")).strip()  # noqa: E731
    mk, md = rens(maerke), rens(model)
    if not md and not mk:
        return None
    if not md:
        return mk[:1].upper() + mk[1:]
    forste = mk.split(" ")[0].lower()
    if not mk or md.lower().startswith(forste) or forste in ("apple",):
        navn = md
    else:
        navn = f"{mk.split(' ')[0].capitalize() if mk.isupper() or mk.islower() else mk.split(' ')[0]} {md}"
    return navn[:50]


def _laes_billede(sti: str) -> dict:
    from PIL import Image

    m: dict = {}
    with Image.open(sti) as im:
        w, h = im.size
        ex = im.getexif()
        orient = ex.get(0x0112)
        if orient in (5, 6, 7, 8):
            w, h = h, w
        m["w"], m["h"] = w, h
        try:
            sub = ex.get_ifd(0x8769)
        except Exception:  # noqa: BLE001
            sub = {}
        d = _exif_dato(sub.get(0x9003)) or _exif_dato(sub.get(0x9004)) or _exif_dato(ex.get(0x0132))
        if d:
            m["d"], m["dk"] = d, "e"
        k = kamera_navn(ex.get(0x010F), ex.get(0x0110))
        if k:
            m["k"] = k
        try:
            g = _gps(ex.get_ifd(0x8825))
        except Exception:  # noqa: BLE001
            g = None
        if g:
            m["g"] = g
        if getattr(im, "n_frames", 1) > 1 and (im.format or "").upper() in ("GIF", "WEBP"):
            m["a"] = 1  # animeret
    return m


# ---------------------------------------------------------------- videoer

_ISO6709 = re.compile(r"([+-]\d+(?:\.\d+)?)([+-]\d+(?:\.\d+)?)")


def har_ffprobe() -> bool:
    return bool(shutil.which("ffprobe"))


def _laes_video(sti: str, tz) -> dict:
    m: dict = {}
    if not har_ffprobe():
        return m
    try:
        res = subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format", "-show_streams", sti],
                             capture_output=True, timeout=30, check=False)
        j = json.loads(res.stdout or b"{}")
    except (subprocess.SubprocessError, ValueError, OSError):
        return m
    fmt = j.get("format") or {}
    tags = {k.lower(): v for k, v in (fmt.get("tags") or {}).items()}
    try:
        m["v"] = round(float(fmt.get("duration") or 0), 1)
    except ValueError:
        pass
    vs = next((s for s in j.get("streams") or [] if s.get("codec_type") == "video"), None)
    if vs:
        w, h = vs.get("width") or 0, vs.get("height") or 0
        rot = str((vs.get("tags") or {}).get("rotate") or "")
        for sd in vs.get("side_data_list") or []:
            if "rotation" in sd:
                rot = str(sd["rotation"])
        if rot.strip("-") in ("90", "270"):
            w, h = h, w
        if w and h:
            m["w"], m["h"] = w, h
    # Apple skriver lokal tid med tidszone; ellers er creation_time i UTC
    lokal = tags.get("com.apple.quicktime.creationdate")
    d = None
    if lokal:
        d = _exif_dato(lokal[:19].replace("T", " "))
    if not d and tags.get("creation_time"):
        try:
            dt = datetime.fromisoformat(tags["creation_time"].replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            if dt.year > 1971:
                d = _dato_str(dt.astimezone(tz).replace(tzinfo=None))
        except ValueError:
            pass
    if d:
        m["d"], m["dk"] = d, "e"
    loc = tags.get("com.apple.quicktime.location.iso6709") or tags.get("location") or tags.get("location-eng")
    if loc:
        mm = _ISO6709.match(loc)
        if mm:
            la, lo = float(mm.group(1)), float(mm.group(2))
            if gyldig_gps([la, lo]):
                m["g"] = [round(la, 5), round(lo, 5)]
    k = kamera_navn(tags.get("com.apple.quicktime.make") or tags.get("make"), tags.get("com.apple.quicktime.model") or tags.get("model"))
    if k:
        m["k"] = k
    return m


# ---------------------------------------------------------------- samlet


def laes_meta(sti: str, rel: str, mtime: int, tz) -> dict:
    """Dato (d), dato-kilde (dk: e=exif/n=navn/f=fil), w, h, g=[lat,lon], k=kamera, v=varighed, t=type."""
    navn = os.path.basename(rel)
    typ = type_af(navn)
    m: dict = {}
    try:
        if typ == "v":
            m = _laes_video(sti, tz)
        else:
            m = _laes_billede(sti)
    except Exception as err:  # noqa: BLE001 – ødelagte filer må ikke stoppe gennemgangen
        _LOGGER.debug("Fotografi: kunne ikke læse %s: %s", rel, err)
        m = {"fejl": 1}
    if not m.get("d"):
        d = dato_fra_navn(navn)
        if d:
            m["d"], m["dk"] = d, "n"
        else:
            m["d"], m["dk"] = _dato_str(datetime.fromtimestamp(mtime, tz).replace(tzinfo=None)), "f"
    if typ == "v":
        m["t"] = "v"
    elif SKAERM_RE.search(navn) or (navn.lower().endswith(".png") and not m.get("k")):
        m["t"] = "s"
    else:
        m["t"] = "b"
    return m


# ---------------------------------------------------------------- miniaturer


def lav_billede(kilde: str, maal: str, maks: int, kort_side: bool = False, video: bool = False, rot: int = 0) -> bool:
    """Lav en JPEG-udgave af billedet/videoen. kort_side: maks gælder den korte side (til miniaturer)."""
    os.makedirs(os.path.dirname(maal), exist_ok=True)
    tmp = maal + ".tmp"
    if video:
        if not shutil.which("ffmpeg"):
            return False
        skala = f"scale='if(gt(iw,ih),-2,min({maks},iw))':'if(gt(iw,ih),min({maks},ih),-2)'" if kort_side else f"scale='min({maks},iw)':-2"
        for ss in ("1", "0"):
            try:
                subprocess.run(["ffmpeg", "-v", "quiet", "-y", "-ss", ss, "-i", kilde, "-frames:v", "1", "-vf", skala, "-q:v", "4", "-f", "image2", tmp],
                               capture_output=True, timeout=60, check=False)
            except (subprocess.SubprocessError, OSError):
                continue
            if os.path.exists(tmp) and os.path.getsize(tmp) > 0:
                os.replace(tmp, maal)
                return True
        return False

    from PIL import Image, ImageOps

    with Image.open(kilde) as im:
        if (im.format or "").upper() == "JPEG":
            im.draft("RGB", (maks, maks) if not kort_side else (maks * 3, maks * 3))
        im = ImageOps.exif_transpose(im)
        if rot % 360:  # drejet med ↻ i appen (med uret)
            im = im.rotate(-(rot % 360), expand=True)
        if im.mode in ("RGBA", "LA", "P"):
            im = im.convert("RGBA")
            bag = Image.new("RGB", im.size, (24, 26, 32))
            bag.paste(im, mask=im.split()[-1])
            im = bag
        elif im.mode != "RGB":
            im = im.convert("RGB")
        w, h = im.size
        if kort_side:
            f = maks / min(w, h)
            f = min(f, 1.0, 1000 / max(w, h)) if max(w, h) * f > 1000 else min(f, 1.0)
            ny = (max(1, round(w * f)), max(1, round(h * f)))
            if ny != (w, h):
                im = im.resize(ny, Image.LANCZOS)
        else:
            im.thumbnail((maks, maks), Image.LANCZOS)
        im.save(tmp, "JPEG", quality=80 if kort_side else 86, optimize=True, progressive=not kort_side)
    os.replace(tmp, maal)
    return True
