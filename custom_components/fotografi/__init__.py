"""Fotografi: billeder og videoer fra NAS'en – sorteret efter år, måneder, steder, mapper og kameraer.

Billedmappen læses via Home Assistants netværkslager (fx /media/film/Billeder). Dato, GPS og kamera læses
fra billedernes EXIF-data. Stednavne hentes fra OpenStreetMap. Miniaturer gemmes i /media/.fotografi-cache,
så de ikke fylder i Home Assistants backups.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import threading
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote

from aiohttp import web

from homeassistant.components import frontend
from homeassistant.components.http import HomeAssistantView, StaticPathConfig
from homeassistant.components.http.auth import async_sign_path
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STARTED
from homeassistant.core import CoreState, HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.util import dt as dt_util

from . import ai as ai_mod, scanner, steder as steder_mod, tv as tv_mod
from .const import APP_URL, BILLED_MAPPENAVNE, DOMAIN, PANEL_URL_PATH, SCAN_HVER_TIME, STORAGE_DIR, UDELUK_STANDARD, VERSION

_LOGGER = logging.getLogger(__name__)
WWW = Path(__file__).parent / "www"
ID_RE = re.compile(r"^[0-9a-f]{16}$")
_ALBUM_RE = re.compile(r"^[0-9a-f]{10}$")
HEIF_KRAV = ["pillow-heif"]
MAX_KOPI = 60 * 1024 * 1024
_REDIGERET_RE = re.compile(r"-redigeret(-\d+)?$", re.I)


def _laes_json(f: Path, standard):
    try:
        return json.loads(f.read_text(encoding="utf-8")) if f.exists() else standard
    except (OSError, ValueError):
        _LOGGER.warning("Fotografi: kunne ikke læse %s", f)
        return standard


def _skriv_json(f: Path, data) -> None:
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(f.suffix + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, f)


def find_billedmappe() -> str | None:
    """Led efter en mappe der hedder Billeder/Fotos/Photos … på de netværkslagre Home Assistant kender."""
    for base in ("/media", "/share"):
        try:
            lagre = [e for e in os.scandir(base) if e.is_dir() and not e.name.startswith(".")]
        except OSError:
            continue
        for lager in lagre:
            if lager.name.lower() in BILLED_MAPPENAVNE:
                return lager.path
            try:
                for u in os.scandir(lager.path):
                    if u.is_dir() and u.name.lower() in BILLED_MAPPENAVNE:
                        return u.path
            except OSError:
                continue
    return None


class Fotografi:
    """Oversigten over alle billeder, stednavne, albums og favoritter."""

    def __init__(self, hass: HomeAssistant, root: str) -> None:
        self.hass = hass
        self.root = Path(root)
        self._laas = threading.Lock()
        self._kopilaas = threading.Lock()
        self._nyligt: dict[str, dict] = {}
        self._koerer = asyncio.Lock()
        self._mini_sem = asyncio.Semaphore(3)
        self._laver: dict[str, asyncio.Future] = {}
        self.indst: dict = {}
        self.fotos: dict[str, dict] = {}
        self.steder: dict[str, dict] = {}
        self.albums: list[dict] = []
        self.ver = 0
        self.scannet = 0
        self.cache = self.root / "cache"
        self.status = {"scanner": False, "meta": False, "metaFaerdig": 0, "metaIalt": 0, "steder": False, "stederFaerdig": 0,
                       "stederIalt": 0, "mini": False, "miniFaerdig": 0, "miniIalt": 0, "fejl": "", "heif": False}
        self._cache_bib: tuple[str, bytes] | None = None
        self.tz = dt_util.get_time_zone(hass.config.time_zone) or dt_util.UTC

    # ---------------------------------------------------------------- opstart / indstillinger
    def load(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True)
        # Miniaturer i /media, så de ikke kommer med i Home Assistants backup
        for c in (Path("/media/.fotografi-cache"), self.root / "cache"):
            try:
                c.mkdir(parents=True, exist_ok=True)
                (c / ".test").write_text("ok")
                (c / ".test").unlink()
                self.cache = c
                break
            except OSError:
                continue
        self.indst = _laes_json(self.root / "indstillinger.json", {})
        if not self.indst.get("hemmelig"):
            self.indst["hemmelig"] = secrets.token_hex(16)
        if not self.indst.get("sti"):
            self.indst["sti"] = find_billedmappe() or ""
        # "sti" er den første billedmappe (billederne derfra beholder deres id'er); "stier" er alle mapperne
        if not isinstance(self.indst.get("stier"), list):
            self.indst["stier"] = [self.indst["sti"]] if self.indst["sti"] else []
        self.indst.setdefault("udeluk", list(UDELUK_STANDARD))
        self.indst.setdefault("steder", True)
        _skriv_json(self.root / "indstillinger.json", self.indst)
        gemt = _laes_json(self.root / "fotos.json", {})
        if isinstance(gemt, dict) and isinstance(gemt.get("fotos"), dict):
            self.fotos = gemt["fotos"]
            for r in self.fotos.values():
                if "g" in r and not scanner.gyldig_gps(r["g"]):
                    del r["g"]
            self.scannet = gemt.get("scannet", 0)
        self.steder = _laes_json(self.root / "steder.json", {})
        self.albums = _laes_json(self.root / "albums.json", [])
        self.soegeord = _laes_json(self.root / "soegeord.json", {})
        if not isinstance(self.soegeord, dict):
            self.soegeord = {}
        self.aistyr = ai_mod.AiStyring(self.hass, self, _laes_json, _skriv_json)
        self.aistyr.load()

    def _id(self, rod: str, rel: str) -> str:
        noegle = rel if rod == self.indst.get("sti") else rod + "|" + rel
        return hashlib.sha1((self.indst["hemmelig"] + "|" + noegle).encode("utf-8")).hexdigest()[:16]

    def rod(self, rec: dict) -> str:
        return rec.get("q") or self.indst.get("sti") or ""

    def fuld_sti(self, rec: dict) -> str:
        return os.path.join(self.rod(rec), rec["r"])

    def navne(self) -> dict[str, str]:
        """Kort navn til hver billedmappe (fx 'Billeder', 'OneDrive'), brugt som øverste mappe i appen."""
        ud: dict[str, str] = {}
        brugt: set[str] = set()
        for st in self.indst.get("stier") or []:
            n = os.path.basename(st.rstrip("/")) or st
            base, i = n, 2
            while n.lower() in brugt:
                n = f"{base} {i}"
                i += 1
            brugt.add(n.lower())
            ud[st] = n
        return ud

    def gem_indstillinger(self, nye: dict) -> None:
        with self._laas:
            if "stier" in nye and isinstance(nye["stier"], list):
                stier = []
                for x in nye["stier"]:
                    x = str(x).strip().rstrip("/")
                    if x and x not in stier:
                        stier.append(x)
                self.indst["stier"] = stier[:20]
                if stier and not self.indst.get("sti"):
                    self.indst["sti"] = stier[0]
            elif "sti" in nye:  # gammel app
                x = str(nye["sti"]).strip().rstrip("/")
                self.indst["stier"] = [x] if x else []
                if not self.indst.get("sti") or not self.fotos:
                    self.indst["sti"] = x
            if "udeluk" in nye and isinstance(nye["udeluk"], list):
                self.indst["udeluk"] = [str(u).strip() for u in nye["udeluk"] if str(u).strip()]
            if "steder" in nye:
                self.indst["steder"] = bool(nye["steder"])
            _skriv_json(self.root / "indstillinger.json", self.indst)

    def mapper_i_sti(self) -> dict:
        navne = self.navne()
        antal: dict[str, int] = {}
        for rec in list(self.fotos.values()):
            antal[self.rod(rec)] = antal.get(self.rod(rec), 0) + 1
        kilder = [{"sti": st, "navn": navne[st], "findes": os.path.isdir(st), "antal": antal.get(st, 0)} for st in self.indst.get("stier") or []]
        sti = kilder[0]["sti"] if kilder else ""
        ok = any(k["findes"] for k in kilder)
        forslag = []
        for base in ("/media", "/share"):
            try:
                for e in sorted(os.scandir(base), key=lambda x: x.name.lower()):
                    if e.is_dir() and not e.name.startswith("."):
                        forslag.append(e.path)
                        try:
                            forslag += sorted(u.path for u in os.scandir(e.path) if u.is_dir() and not u.name.startswith((".", "@", "#")))[:40]
                        except OSError:
                            pass
            except OSError:
                pass
        return {"sti": sti, "findes": ok, "kilder": kilder, "forslag": forslag[:100]}

    def _gem_fotos(self) -> None:
        with self._laas:
            data = {"scannet": self.scannet, "fotos": dict(self.fotos)}
        _skriv_json(self.root / "fotos.json", data)

    def _aendret(self) -> None:
        self.ver += 1
        self._cache_bib = None

    # ---------------------------------------------------------------- scanning
    def _gennemgaa(self) -> list[str]:
        """Find alle filer. Returnerer de id'er der mangler dato/GPS osv."""
        stier = self.indst.get("stier") or []
        if not stier:
            raise FileNotFoundError("Der er ikke valgt nogen billedmappe endnu")
        heif = scanner.aktiver_heif()
        nye: dict[str, dict] = {}
        mangler: list[tuple[int, str]] = []
        utilgaengelige = []
        for rod in stier:
            try:
                liste = scanner.gennemgaa(rod, self.indst.get("udeluk") or [])
            except FileNotFoundError:
                # Mappen kan ikke nås lige nu (fx PC'en er slukket) – behold dens billeder til næste gang
                utilgaengelige.append(rod)
                for fid, g in self.fotos.items():
                    if self.rod(g) == rod:
                        nye[fid] = g
                continue
            for rel, (s, m) in liste.items():
                fid = self._id(rod, rel)
                if fid in nye:
                    continue
                g = self.fotos.get(fid)
                if g and g.get("s") == s and g.get("m") == m and g.get("d") and not (g.get("fejl") and heif and rel.lower().endswith((".heic", ".heif"))):
                    nye[fid] = g
                    continue
                rec = {"r": rel, "s": s, "m": m}
                if g and g.get("rot"):
                    rec["rot"] = g["rot"]
                if rod != self.indst.get("sti"):
                    rec["q"] = rod
                nye[fid] = rec
                mangler.append((m, fid))
        if len(utilgaengelige) == len(stier):
            raise FileNotFoundError("Billedmappen kan ikke findes: " + ", ".join(utilgaengelige))
        self.status["utilgaengelige"] = utilgaengelige
        with self._laas:
            # Redigerede kopier, der er gemt mens gennemgangen kørte, må ikke forsvinde fra oversigten
            for fid, rec in self._nyligt.items():
                nye.setdefault(fid, rec)
            self._nyligt.clear()
            self.fotos = nye
            self.scannet = int(time.time() * 1000)
            self._aendret()
        self._gem_fotos()
        _LOGGER.info("Fotografi: fandt %s billeder/videoer i %s (%s nye)", len(nye), ", ".join(stier), len(mangler))
        mangler.sort(reverse=True)  # nyeste først
        return [f for _, f in mangler]

    def _laes_meta(self, ids: list[str]) -> None:
        for fid in ids:
            rec = self.fotos.get(fid)
            if not rec:
                continue
            meta = scanner.laes_meta(self.fuld_sti(rec), rec["r"], rec["m"], self.tz)
            if "g" in meta and not scanner.gyldig_gps(meta["g"]):
                del meta["g"]
            ny = {"r": rec["r"], "s": rec["s"], "m": rec["m"], **meta}
            if rec.get("q"):
                ny["q"] = rec["q"]
            if rec.get("rot"):
                ny["rot"] = rec["rot"]
            with self._laas:
                if fid in self.fotos:
                    self.fotos[fid] = ny

    async def _heif(self) -> None:
        """iPhone-billeder (HEIC) kræver pillow-heif – installeres første gang."""
        if await self.hass.async_add_executor_job(scanner.aktiver_heif):
            self.status["heif"] = True
            return
        try:
            from homeassistant.requirements import async_process_requirements

            await async_process_requirements(self.hass, DOMAIN, HEIF_KRAV)
        except Exception as err:  # noqa: BLE001
            _LOGGER.warning("Fotografi: kunne ikke installere pillow-heif (iPhone HEIC-billeder): %s", err)
        self.status["heif"] = await self.hass.async_add_executor_job(scanner.aktiver_heif)

    async def opdater(self) -> None:
        """Scan NAS'en, læs dato/GPS fra nye billeder, slå steder op og lav miniaturer. Kører kun én ad gangen."""
        if self._koerer.locked():
            return
        async with self._koerer:
            await self._heif()
            self.status.update(scanner=True, fejl="")
            try:
                mangler = await self.hass.async_add_executor_job(self._gennemgaa)
            except FileNotFoundError as err:
                self.status["fejl"] = str(err)
                _LOGGER.warning("Fotografi: %s", err)
                return
            except Exception as err:  # noqa: BLE001
                self.status["fejl"] = f"Gennemgangen fejlede: {err}"
                _LOGGER.exception("Fotografi: gennemgang fejlede")
                return
            finally:
                self.status["scanner"] = False
            # Dato, GPS og kamera fra de nye filer
            self.status.update(meta=True, metaFaerdig=0, metaIalt=len(mangler))
            try:
                sidst_gemt = time.monotonic()
                for i in range(0, len(mangler), 40):
                    del_ = mangler[i:i + 40]
                    await self.hass.async_add_executor_job(self._laes_meta, del_)
                    self.status["metaFaerdig"] = min(len(mangler), i + len(del_))
                    self._aendret()
                    if time.monotonic() - sidst_gemt > 30:
                        await self.hass.async_add_executor_job(self._gem_fotos)
                        sidst_gemt = time.monotonic()
            finally:
                await self.hass.async_add_executor_job(self._gem_fotos)
                self.status["meta"] = False
                self._aendret()
            # Ansigter og dyr (tilføjelsen 'Fotografi AI') kører side om side med stednavne og miniaturer
            self.hass.async_create_background_task(self.aistyr.koer(), "fotografi_ai")
            await self._hent_steder()
            await self._lav_miniaturer()

    async def _hent_steder(self) -> None:
        if not self.indst.get("steder", True):
            return
        felter = {steder_mod.felt(r["g"]) for r in list(self.fotos.values()) if r.get("g")}
        mangler = sorted(f for f in felter if f not in self.steder)
        if not mangler:
            return
        opslag = steder_mod.Stedopslag(async_get_clientsession(self.hass))
        self.status.update(steder=True, stederFaerdig=0, stederIalt=len(mangler))
        fejl_i_traek = 0
        try:
            for i, f in enumerate(mangler):
                if not self.indst.get("steder", True):
                    break
                res = await opslag.slaa_op(f)
                if res is None:
                    fejl_i_traek += 1
                    if fejl_i_traek >= 10:
                        _LOGGER.warning("Fotografi: OpenStreetMap svarer ikke – prøver igen ved næste gennemgang")
                        break
                else:
                    fejl_i_traek = 0
                    self.steder[f] = res
                self.status["stederFaerdig"] = i + 1
                if i % 15 == 14:
                    self._aendret()
                    await self.hass.async_add_executor_job(_skriv_json, self.root / "steder.json", self.steder)
                await asyncio.sleep(1.1)  # OpenStreetMaps regler: højst ét opslag i sekundet
        finally:
            await self.hass.async_add_executor_job(_skriv_json, self.root / "steder.json", self.steder)
            self.status["steder"] = False
            self._aendret()

    # ---------------------------------------------------------------- miniaturer
    def _cache_fil(self, art: str, fid: str) -> Path:
        return self.cache / art / fid[:2] / f"{fid}.jpg"

    def _lav(self, art: str, fid: str) -> Path | None:
        rec = self.fotos.get(fid)
        if not rec:
            return None
        maal = self._cache_fil(art, fid)
        if maal.exists():
            return maal
        kilde = self.fuld_sti(rec)
        video = rec.get("t") == "v" or scanner.type_af(rec["r"]) == "v"
        try:
            ok = scanner.lav_billede(kilde, str(maal), 300 if art == "mini" else 2048, kort_side=art == "mini", video=video, rot=rec.get("rot") or 0)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Fotografi: kunne ikke lave %s af %s: %s", art, rec["r"], err)
            ok = False
        return maal if ok and maal.exists() else None

    async def billede(self, art: str, fid: str) -> Path | None:
        """Miniature ('mini') eller skærmudgave ('stor'). Laves første gang og gemmes."""
        maal = self._cache_fil(art, fid)
        if await self.hass.async_add_executor_job(maal.exists):
            return maal
        noegle = f"{art}/{fid}"
        if noegle in self._laver:
            return await asyncio.shield(self._laver[noegle])
        fut = self.hass.loop.create_future()
        self._laver[noegle] = fut
        try:
            async with self._mini_sem:
                res = await self.hass.async_add_executor_job(self._lav, art, fid)
            fut.set_result(res)
            return res
        except Exception as err:  # noqa: BLE001
            fut.set_result(None)
            _LOGGER.debug("Fotografi: %s", err)
            return None
        finally:
            self._laver.pop(noegle, None)

    async def _lav_miniaturer(self) -> None:
        """Lav miniaturer til alle billeder i baggrunden (nyeste først), så det går hurtigt at bladre."""
        def mangler_liste():
            ud = []
            for fid, r in list(self.fotos.items()):
                if not self._cache_fil("mini", fid).exists():
                    ud.append((r.get("d") or "", fid))
            ud.sort(reverse=True)
            return [f for _, f in ud]

        mangler = await self.hass.async_add_executor_job(mangler_liste)
        if not mangler:
            return
        self.status.update(mini=True, miniFaerdig=0, miniIalt=len(mangler))
        try:
            for i, fid in enumerate(mangler):
                await self.billede("mini", fid)
                self.status["miniFaerdig"] = i + 1
                if i % 10 == 9:
                    await asyncio.sleep(0.05)
        finally:
            self.status["mini"] = False

    def roter(self, fid: str, grader: int) -> int | None:
        """Drej et billede (gemmes, så det vender rigtigt overalt). Miniaturerne laves forfra."""
        with self._laas:
            rec = self.fotos.get(fid)
            if not rec or rec.get("t") == "v":
                return None
            rot = ((rec.get("rot") or 0) + grader) % 360
            if rot:
                rec["rot"] = rot
            else:
                rec.pop("rot", None)
            self._aendret()
        for art in ("mini", "stor"):
            try:
                self._cache_fil(art, fid).unlink()
            except OSError:
                pass
        for f in (self.cache / "udsnit" / fid[:2]).glob(f"{fid}-*.jpg") if (self.cache / "udsnit" / fid[:2]).exists() else []:
            try:
                f.unlink()
            except OSError:
                pass
        self._gem_fotos()
        return rot

    def gem_kopi(self, fid: str, tmp: Path) -> dict:
        """Læg en redigeret JPEG ved siden af originalen. Der laves altid en ny fil; intet bliver overskrevet."""
        from PIL import Image

        org = self.fotos.get(fid)
        if not org or org.get("t") == "v":
            raise KeyError(fid)
        try:
            with Image.open(tmp) as im:
                if im.format != "JPEG":
                    raise ValueError("ikke JPEG")
                im.verify()
        except OSError as err:  # Pillows "ukendt billede" er også en OSError
            raise ValueError(str(err)) from err
        kilde = self.fuld_sti(org)
        if not os.path.isdir(os.path.dirname(kilde)):
            raise FileNotFoundError(os.path.dirname(kilde))
        rel_mappe, _, navn = org["r"].rpartition("/")
        stamme = _REDIGERET_RE.sub("", os.path.splitext(navn)[0])
        with self._kopilaas:
            for n in range(1, 1000):
                nyt = f"{stamme}-redigeret{'' if n == 1 else f'-{n}'}.jpg"
                maal = os.path.join(os.path.dirname(kilde), nyt)
                try:
                    ud = open(maal, "xb")  # "x": fejler, hvis filen findes i forvejen
                except FileExistsError:
                    continue
                break
            else:
                raise OSError("for mange kopier")
            try:
                with ud, open(tmp, "rb") as ind:
                    shutil.copyfileobj(ind, ud, 1024 * 1024)
                if os.path.getsize(maal) != os.path.getsize(tmp):
                    raise OSError("filen blev ikke skrevet helt")
            except OSError:
                try:
                    os.unlink(maal)  # kun den halve fil, vi selv lige har lavet
                except OSError:
                    pass
                raise
        try:  # samme tid som originalen, så billeder uden dato i filen stadig sorteres rigtigt
            t = os.stat(kilde)
            os.utime(maal, (t.st_atime, t.st_mtime))
        except OSError:
            pass
        st = os.stat(maal)
        rec = {"r": f"{rel_mappe}/{nyt}" if rel_mappe else nyt, "s": st.st_size, "m": int(st.st_mtime)}
        meta = scanner.laes_meta(maal, rec["r"], rec["m"], self.tz)
        if "g" in meta and not scanner.gyldig_gps(meta["g"]):
            del meta["g"]
        if meta.get("dk") != "e" and org.get("d"):
            meta["d"], meta["dk"] = org["d"], org.get("dk") or "f"
        if not meta.get("g") and org.get("g"):
            meta["g"] = org["g"]
        rec.update(meta)
        if org.get("q"):
            rec["q"] = org["q"]
        nid = self._id(self.rod(org), rec["r"])
        with self._laas:
            self.fotos[nid] = rec
            self._nyligt[nid] = rec
            self._aendret()
        self._gem_fotos()
        return {"id": nid, "navn": nyt}

    def _lav_udsnit(self, noegle: str) -> Path | None:
        """Et lille kvadratisk billede af et ansigt/dyr (til Personer og dyr)."""
        fid, _, rest = noegle.partition("-")
        try:
            art, i = rest[0], int(rest[1:])
        except (IndexError, ValueError):
            return None
        boks = self.aistyr.udsnit_boks(fid, art, i)
        if not boks:
            return None
        maal = self.cache / "udsnit" / fid[:2] / f"{noegle}.jpg"
        if maal.exists():
            return maal
        stor = self._lav("stor", fid)
        if not stor:
            return None
        from PIL import Image

        with Image.open(stor) as im:
            w, h = im.size
            x1, y1, x2, y2 = boks[0] * w, boks[1] * h, boks[2] * w, boks[3] * h
            cx, cy = (x1 + x2) / 2, (y1 + y2) / 2
            side = max(x2 - x1, y2 - y1) * (1.5 if art == "a" else 1.1)
            side = min(side, w, h)
            l = min(max(0, cx - side / 2), w - side)
            t = min(max(0, cy - side / 2), h - side)
            ud = im.crop((int(l), int(t), int(l + side), int(t + side))).convert("RGB").resize((240, 240), Image.LANCZOS)
            maal.parent.mkdir(parents=True, exist_ok=True)
            ud.save(maal, "JPEG", quality=85)
        return maal

    # ---------------------------------------------------------------- til appen
    def etag(self) -> str:
        return f"{self.scannet}-{self.ver}"

    def bibliotek(self) -> bytes:
        tag = self.etag()
        if self._cache_bib and self._cache_bib[0] == tag:
            return self._cache_bib[1]
        with self._laas:
            poster = list(self.fotos.items())
        mapper: dict[str, int] = {}
        kameraer: dict[str, int] = {}
        stedliste: dict[str, int] = {}
        steder: list[dict] = []
        fotos = []
        grupper, pr_foto = self.aistyr.til_bibliotek()
        navne = self.navne()
        flere = len(navne) > 1
        for fid, r in poster:
            if not r.get("d"):
                continue
            mappe, _, navn = r["r"].rpartition("/")
            if flere:  # øverste mappe i appen = billedmappens navn (fx "Billeder" og "OneDrive")
                top = navne.get(self.rod(r)) or os.path.basename(self.rod(r))
                mappe = f"{top}/{mappe}" if mappe else top
            mi = mapper.setdefault(mappe, len(mapper))
            ki = kameraer.setdefault(r["k"], len(kameraer)) if r.get("k") else -1
            si = -1
            g = r.get("g")
            if g:
                st = self.steder.get(steder_mod.felt(g))
                if st:
                    noegle = f"{st['by']}|{st['land']}"
                    if noegle not in stedliste:
                        stedliste[noegle] = len(steder)
                        steder.append(st)
                    si = stedliste[noegle]
            typ = {"v": 1, "s": 2}.get(r.get("t"), 0)
            rot = r.get("rot") or 0
            w, h = (r.get("h") or 0, r.get("w") or 0) if rot in (90, 270) else (r.get("w") or 0, r.get("h") or 0)
            fotos.append([fid, mi, navn, r["d"], w, h, si, ki, typ, r.get("v") or 0,
                          g[0] if g else None, g[1] if g else None, r.get("s") or 0, r.get("dk") or "f", rot,
                          self.soegeord.get(fid) or 0, pr_foto.get(fid) or 0])
        fotos.sort(key=lambda x: x[3], reverse=True)
        data = json.dumps({"etag": tag, "fotos": fotos, "mapper": list(mapper), "kameraer": list(kameraer), "steder": steder,
                           "grupper": grupper, "scannet": self.scannet}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        self._cache_bib = (tag, data)
        return data

    # ---------------------------------------------------------------- favoritter (pr. bruger) og albums (fælles)
    def _bruger_fil(self, uid: str) -> Path:
        return self.root / "brugere" / f"{uid}.json"

    def mine(self, uid: str) -> dict:
        d = _laes_json(self._bruger_fil(uid), {})
        return {"favoritter": d.get("favoritter") or []}

    def saet_favoritter(self, uid: str, tilfoej: list, fjern: list) -> dict:
        with self._laas:
            d = _laes_json(self._bruger_fil(uid), {})
            fav = [f for f in d.get("favoritter") or [] if f not in set(fjern)]
            for f in tilfoej:
                if isinstance(f, str) and ID_RE.match(f) and f not in fav:
                    fav.append(f)
            d["favoritter"] = fav
            _skriv_json(self._bruger_fil(uid), d)
            return {"favoritter": fav}

    def saet_soegeord(self, ids: list, tilfoej: list, fjern: list) -> dict:
        """Søgeord på billeder – fælles for alle i familien. Returnerer de valgte billeders søgeord."""
        rens = lambda x: " ".join(str(x).split())[:40]  # noqa: E731
        nye = [rens(x) for x in tilfoej if rens(x)]
        fj = {rens(x).lower() for x in fjern}
        ud = {}
        with self._laas:
            for fid in ids:
                if not isinstance(fid, str) or fid not in self.fotos:
                    continue
                ord_ = [o for o in self.soegeord.get(fid) or [] if o.lower() not in fj]
                for o in nye:
                    if o.lower() not in {x.lower() for x in ord_} and len(ord_) < 30:
                        ord_.append(o)
                if ord_:
                    self.soegeord[fid] = ord_
                else:
                    self.soegeord.pop(fid, None)
                ud[fid] = ord_
            self._aendret()
            _skriv_json(self.root / "soegeord.json", self.soegeord)
        return ud

    def ret_album(self, aid: str | None, navn: str | None, tilfoej: list, fjern: list, slet: bool, af: str) -> dict | None:
        with self._laas:
            if aid is None:
                a = {"id": secrets.token_hex(5), "navn": (navn or "Nyt album")[:60], "fotos": [], "oprettet": int(time.time() * 1000), "af": af}
                self.albums.append(a)
            else:
                a = next((x for x in self.albums if x["id"] == aid), None)
                if a is None:
                    return None
                if slet:
                    self.albums.remove(a)
                    _skriv_json(self.root / "albums.json", self.albums)
                    return {"slettet": True}
                if navn:
                    a["navn"] = navn.strip()[:60]
            fj = set(fjern)
            a["fotos"] = [f for f in a["fotos"] if f not in fj]
            for f in tilfoej:
                if isinstance(f, str) and ID_RE.match(f) and f not in a["fotos"]:
                    a["fotos"].append(f)
            a["aendret"] = int(time.time() * 1000)
            _skriv_json(self.root / "albums.json", self.albums)
            return a


# ==================================================================== HTTP


class _View(HomeAssistantView):
    requires_auth = True

    def __init__(self, hass: HomeAssistant, foto: Fotografi) -> None:
        self.hass = hass
        self.foto = foto


async def _json(request: web.Request):
    try:
        obj = await request.json()
    except ValueError:
        return None
    return obj if isinstance(obj, dict) else None


class BibliotekView(_View):
    url = "/api/fotografi/bibliotek"
    name = "api:fotografi:bibliotek"

    async def get(self, request: web.Request) -> web.Response:
        if request.query.get("har") == self.foto.etag():
            return self.json({"uaendret": True})
        data = await self.hass.async_add_executor_job(self.foto.bibliotek)
        r = web.Response(body=data, content_type="application/json")
        r.enable_compression()
        return r


class StatusView(_View):
    url = "/api/fotografi/status"
    name = "api:fotografi:status"

    async def get(self, request: web.Request) -> web.Response:
        admin = bool(request["hass_user"].is_admin)
        mapper = await self.hass.async_add_executor_job(self.foto.mapper_i_sti)
        fotos = list(self.foto.fotos.values())
        ud = {"version": VERSION, "status": {**self.foto.status, **self.foto.aistyr.status}, "ialt": len(fotos),
              "videoer": sum(1 for r in fotos if r.get("t") == "v"), "medGps": sum(1 for r in fotos if r.get("g")),
              "steder": len({(s["by"], s["land"]) for s in self.foto.steder.values()}), "scannet": self.foto.scannet,
              "sti": mapper["sti"], "stiFindes": mapper["findes"], "kilder": mapper["kilder"], "udeluk": self.foto.indst.get("udeluk") or [],
              "stednavne": self.foto.indst.get("steder", True), "admin": admin, "etag": self.foto.etag(),
              "cache": str(self.foto.cache)}
        if admin:
            ud["forslag"] = mapper["forslag"]
        return self.json(ud)


class IndstillingerView(_View):
    url = "/api/fotografi/indstillinger"
    name = "api:fotografi:indstillinger"

    async def post(self, request: web.Request) -> web.Response:
        if not request["hass_user"].is_admin:
            return self.json_message("Kun for administratorer", 403)
        obj = await _json(request)
        if obj is None:
            return self.json_message("Forkert indhold", 400)
        gammel = (list(self.foto.indst.get("stier") or []), self.foto.indst.get("udeluk"))
        await self.hass.async_add_executor_job(self.foto.gem_indstillinger, obj)
        if gammel != (list(self.foto.indst.get("stier") or []), self.foto.indst.get("udeluk")) or obj.get("steder"):
            self.hass.async_create_background_task(self.foto.opdater(), "fotografi_opdater")
        return self.json({"ok": True})


class ScanView(_View):
    url = "/api/fotografi/scan"
    name = "api:fotografi:scan"

    async def post(self, request: web.Request) -> web.Response:
        self.hass.async_create_background_task(self.foto.opdater(), "fotografi_opdater")
        return self.json({"ok": True})


class BilledeView(HomeAssistantView):
    """Miniaturer og skærmudgaver. Id'erne kan ikke gættes (de er lavet med en hemmelig nøgle)."""

    url = "/api/fotografi/{art:mini|stor}/{fid}"
    name = "api:fotografi:billede"
    requires_auth = False

    def __init__(self, hass: HomeAssistant, foto: Fotografi) -> None:
        self.hass = hass
        self.foto = foto

    async def get(self, request: web.Request, art: str, fid: str) -> web.StreamResponse:
        fid = fid.removesuffix(".jpg")
        if not ID_RE.match(fid) or fid not in self.foto.fotos:
            return web.Response(status=404)
        f = await self.foto.billede(art, fid)
        if f is None:
            return web.Response(status=404)
        return web.FileResponse(f, headers={"Cache-Control": "public, max-age=31536000, immutable", "Content-Type": "image/jpeg"})


class UdsnitView(HomeAssistantView):
    """Udsnit af et ansigt/dyr, fx /api/fotografi/udsnit/<foto-id>-a0.jpg."""

    url = "/api/fotografi/udsnit/{noegle}"
    name = "api:fotografi:udsnit"
    requires_auth = False

    def __init__(self, hass: HomeAssistant, foto: Fotografi) -> None:
        self.hass = hass
        self.foto = foto

    async def get(self, request: web.Request, noegle: str) -> web.StreamResponse:
        noegle = noegle.removesuffix(".jpg")
        if not re.match(r"^[0-9a-f]{16}-[ay]\d{1,3}$", noegle) or noegle[:16] not in self.foto.fotos:
            return web.Response(status=404)
        async with self.foto._mini_sem:
            f = await self.hass.async_add_executor_job(self.foto._lav_udsnit, noegle)
        if f is None:
            return web.Response(status=404)
        return web.FileResponse(f, headers={"Cache-Control": "public, max-age=604800", "Content-Type": "image/jpeg"})


class GrupperView(_View):
    """Personer og dyr: navngiv, flet, 'det er ikke …', skjul."""

    url = "/api/fotografi/grupper"
    name = "api:fotografi:grupper"

    async def post(self, request: web.Request) -> web.Response:
        obj = await _json(request)
        if obj is None:
            return self.json_message("Forkert indhold", 400)
        st = self.foto.aistyr
        h = obj.get("handling")
        if h == "saet":  # svar fra "Lær at kende"
            fid, k = obj.get("fid"), obj.get("k")
            if not isinstance(fid, str) or not isinstance(k, str) or not re.match(r"^[ay]\d{1,3}$", k):
                return self.json_message("Forkert indhold", 400)
            til = obj.get("til") if isinstance(obj.get("til"), str) else None
            navn = obj.get("navn") if isinstance(obj.get("navn"), str) else None
            res = await self.hass.async_add_executor_job(st.saet, fid, k, til, navn, bool(obj.get("ukendt")), bool(obj.get("forkert")), bool(obj.get("fjern")))
            if res is False:
                return self.json_message("Findes ikke", 404)
            if obj.get("gem"):
                await self.hass.async_add_executor_job(st.afslut)
            return self.json({"ok": True, "g": res if isinstance(res, str) else None})
        if h == "omplacer":
            obj["g"] = ""
        if not isinstance(obj.get("g"), str):
            return self.json_message("Forkert indhold", 400)
        if h == "navngiv" and isinstance(obj.get("navn"), str):
            res = await self.hass.async_add_executor_job(st.navngiv, obj["g"], obj["navn"])
        elif h == "flet" and isinstance(obj.get("til"), str):
            res = await self.hass.async_add_executor_job(st.flet, obj["g"], obj["til"])
        elif h == "ikke" and isinstance(obj.get("fotos"), list) and len(obj["fotos"]) <= 20000:
            res = await self.hass.async_add_executor_job(st.ikke, obj["g"], [str(x) for x in obj["fotos"]])
        elif h in ("skjul", "vis"):
            res = await self.hass.async_add_executor_job(st.skjul, obj["g"], h == "skjul")
        elif h == "omplacer":
            antal = await self.hass.async_add_executor_job(st.omplacer)
            await self.hass.async_add_executor_job(st.afslut)
            return self.json({"ok": True, "flyttet": antal, "etag": self.foto.etag()})
        else:
            return self.json_message("Ukendt handling", 400)
        if res in (None, False):
            return self.json_message("Gruppen findes ikke", 404)
        return self.json({"ok": True, "g": res if isinstance(res, str) else obj["g"], "etag": self.foto.etag()})


class FundView(_View):
    url = "/api/fotografi/fund/{fid}"
    name = "api:fotografi:fund"

    async def get(self, request: web.Request, fid: str) -> web.Response:
        if not ID_RE.match(fid) or fid not in self.foto.fotos:
            return self.json_message("Findes ikke", 404)
        a = self.foto.aistyr.ai.get(fid)
        return self.json({"fund": self.foto.aistyr.fund(fid), "analyseret": a is not None})


class LaerView(_View):
    url = "/api/fotografi/laer"
    name = "api:fotografi:laer"

    async def get(self, request: web.Request) -> web.Response:
        slags = "person" if request.query.get("slags") == "person" else "dyr"
        liste = await self.hass.async_add_executor_job(self.foto.aistyr.laer_liste, slags)
        return self.json({"liste": liste})


class OriginalLinkView(_View):
    """Tidsbegrænset adresse til originalfilen (til video-afspilning og 'Hent original')."""

    url = "/api/fotografi/link/{fid}"
    name = "api:fotografi:link"

    async def get(self, request: web.Request, fid: str) -> web.Response:
        if not ID_RE.match(fid) or fid not in self.foto.fotos:
            return self.json_message("Findes ikke", 404)
        sti = f"/api/fotografi/fil/{fid}" + ("?hent=1" if request.query.get("hent") else "")
        url = async_sign_path(self.hass, sti, timedelta(hours=6))
        return self.json({"url": url})


class FilView(_View):
    url = "/api/fotografi/fil/{fid}"
    name = "api:fotografi:fil"

    async def get(self, request: web.Request, fid: str) -> web.StreamResponse:
        rec = self.foto.fotos.get(fid) if ID_RE.match(fid) else None
        if not rec:
            return self.json_message("Findes ikke", 404)
        sti = self.foto.fuld_sti(rec)
        if not await self.hass.async_add_executor_job(os.path.isfile, sti):
            return self.json_message("Filen findes ikke på NAS'en", 404)
        headers = {"Cache-Control": "private, max-age=3600"}
        if request.query.get("hent"):
            navn = os.path.basename(rec["r"]).replace('"', "")
            headers["Content-Disposition"] = f"attachment; filename*=UTF-8''{quote(navn)}"
        return web.FileResponse(sti, chunk_size=256 * 1024, headers=headers)


class MineView(_View):
    url = "/api/fotografi/mine"
    name = "api:fotografi:mine"

    async def get(self, request: web.Request) -> web.Response:
        return self.json(await self.hass.async_add_executor_job(self.foto.mine, request["hass_user"].id))

    async def post(self, request: web.Request) -> web.Response:
        obj = await _json(request)
        if obj is None:
            return self.json_message("Forkert indhold", 400)
        t, f = obj.get("tilfoej") or [], obj.get("fjern") or []
        if not isinstance(t, list) or not isinstance(f, list):
            return self.json_message("Forkert indhold", 400)
        return self.json(await self.hass.async_add_executor_job(self.foto.saet_favoritter, request["hass_user"].id, t, f))


class AlbumsView(_View):
    url = "/api/fotografi/albums"
    name = "api:fotografi:albums"

    async def get(self, request: web.Request) -> web.Response:
        return self.json({"albums": self.foto.albums})

    async def post(self, request: web.Request) -> web.Response:
        obj = await _json(request)
        if obj is None:
            return self.json_message("Forkert indhold", 400)
        aid = obj.get("id")
        if aid is not None and (not isinstance(aid, str) or not _ALBUM_RE.match(aid)):
            return self.json_message("Ukendt album", 400)
        t, f = obj.get("tilfoej") or [], obj.get("fjern") or []
        navn = obj.get("navn")
        if not isinstance(t, list) or not isinstance(f, list) or (navn is not None and not isinstance(navn, str)) or len(t) > 20000:
            return self.json_message("Forkert indhold", 400)
        a = await self.hass.async_add_executor_job(self.foto.ret_album, aid, navn, t, f, bool(obj.get("slet")), request["hass_user"].name or "")
        if a is None:
            return self.json_message("Albummet findes ikke", 404)
        return self.json({"album": a, "albums": self.foto.albums})


class SoegeordView(_View):
    url = "/api/fotografi/soegeord"
    name = "api:fotografi:soegeord"

    async def post(self, request: web.Request) -> web.Response:
        obj = await _json(request)
        if obj is None:
            return self.json_message("Forkert indhold", 400)
        ids, t, f = obj.get("ids"), obj.get("tilfoej") or [], obj.get("fjern") or []
        if not isinstance(ids, list) or not isinstance(t, list) or not isinstance(f, list) or len(ids) > 20000 or len(t) > 30 or len(f) > 30:
            return self.json_message("Forkert indhold", 400)
        ud = await self.hass.async_add_executor_job(self.foto.saet_soegeord, ids, t, f)
        return self.json({"soegeord": ud, "etag": self.foto.etag()})


class GemKopiView(_View):
    """Modtager et færdigt billede fra Foto Rediger og lægger det ved siden af originalen på NAS'en."""

    url = "/api/fotografi/gem_kopi/{fid}"
    name = "api:fotografi:gem_kopi"

    async def post(self, request: web.Request, fid: str) -> web.Response:
        if not ID_RE.match(fid) or fid not in self.foto.fotos:
            return self.json_message("Billedet findes ikke", 404)
        job = self.hass.async_add_executor_job
        tmp = self.foto.cache / f".upload-{secrets.token_hex(8)}"
        try:
            f = await job(open, tmp, "wb")
            try:
                n = 0
                async for del_ in request.content.iter_chunked(1024 * 1024):
                    n += len(del_)
                    if n > MAX_KOPI:
                        return self.json_message("Billedet fylder for meget", 413)
                    await job(f.write, del_)
            finally:
                await job(f.close)
            svar = await job(self.foto.gem_kopi, fid, tmp)
        except KeyError:
            return self.json_message("Billedet findes ikke", 404)
        except FileNotFoundError:
            return self.json_message("Mappen på NAS'en kan ikke nås lige nu", 503)
        except OSError as err:
            _LOGGER.warning("Fotografi: kunne ikke gemme redigeret billede: %s", err)
            if err.errno in (errno.EACCES, errno.EPERM, errno.EROFS):
                return self.json_message("Home Assistant har ikke lov til at skrive i mappen på NAS'en", 403)
            if err.errno in (errno.ENOSPC, errno.EDQUOT):
                return self.json_message("Der er ikke plads på NAS'en", 507)
            return self.json_message("Billedet kunne ikke gemmes på NAS'en", 500)
        except Exception as err:  # noqa: BLE001 – ødelagt eller forkert fil
            _LOGGER.warning("Fotografi: modtog et ugyldigt billede: %s", err)
            return self.json_message("Billedet kunne ikke læses", 400)
        finally:
            await job(lambda: tmp.unlink(missing_ok=True))
        self.hass.async_create_background_task(self.foto.aistyr.koer(), "fotografi_ai")
        return self.json(svar)


class RoterView(_View):
    url = "/api/fotografi/roter"
    name = "api:fotografi:roter"

    async def post(self, request: web.Request) -> web.Response:
        obj = await _json(request)
        if obj is None or not isinstance(obj.get("id"), str) or not ID_RE.match(obj["id"]) or obj.get("grader") not in (90, -90, 180):
            return self.json_message("Forkert indhold", 400)
        rot = await self.hass.async_add_executor_job(self.foto.roter, obj["id"], obj["grader"])
        if rot is not None:  # ansigter/dyr skal findes igen i det drejede billede
            self.hass.async_create_background_task(self.foto.aistyr.koer(), "fotografi_ai")
        if rot is None:
            return self.json_message("Billedet findes ikke", 404)
        return self.json({"rot": rot, "etag": self.foto.etag()})


class MigView(_View):
    url = "/api/fotografi/mig"
    name = "api:fotografi:mig"

    async def get(self, request: web.Request) -> web.Response:
        u = request["hass_user"]
        return self.json({"id": u.id, "navn": u.name, "admin": bool(u.is_admin)})


class AppRedirectView(HomeAssistantView):
    """Kort adresse: /fotografi-start → appen."""

    url = "/fotografi-start"
    name = "fotografi:start"
    requires_auth = False

    async def get(self, request: web.Request) -> web.Response:
        raise web.HTTPFound(f"{APP_URL}/index.html")


GITHUB_REPO = "amigoogfutte/fotografi"
_MANIFEST_URL = f"https://raw.githubusercontent.com/{GITHUB_REPO}/main/custom_components/fotografi/manifest.json"


def _vtup(v: str) -> tuple:
    return tuple(int(x) for x in re.findall(r"\d+", v or "0"))


class OpdateringView(_View):
    """Søg efter en ny version på GitHub, og installér den via Markedspladsen (HACS) + genstart."""

    url = "/api/fotografi/opdatering"
    name = "api:fotografi:opdatering"

    async def _nyeste(self) -> str | None:
        try:
            s = async_get_clientsession(self.hass)
            async with s.get(_MANIFEST_URL, params={"t": str(int(time.time()))}, timeout=15) as r:
                if r.status != 200:
                    return None
                return json.loads(await r.text()).get("version")
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Fotografi: kunne ikke hente nyeste version", exc_info=True)
            return None

    async def get(self, request: web.Request) -> web.Response:
        nyeste = await self._nyeste()
        return self.json({"nu": VERSION, "nyeste": nyeste, "ny": bool(nyeste and _vtup(nyeste) > _vtup(VERSION)),
                          "kan": bool(request["hass_user"].is_admin)})

    async def _via_hacs(self) -> bool:
        hacs = self.hass.data.get("hacs")
        if hacs is None:
            return False
        repo = None
        for navn in (GITHUB_REPO, GITHUB_REPO.lower(), "amigoogfutte/Fotografi"):
            try:
                repo = hacs.repositories.get_by_full_name(navn)
            except Exception:  # noqa: BLE001
                repo = None
            if repo:
                break
        if repo is None:
            return False
        try:
            await repo.update_repository(ignore_issues=True, force=True)
        except TypeError:
            await repo.update_repository()
        await repo.async_install()
        return True

    async def _via_update_entitet(self) -> bool:
        from homeassistant.helpers import entity_registry as er

        reg = er.async_get(self.hass)
        for e in list(reg.entities.values()):
            if e.domain == "update" and e.platform == "hacs" and "fotografi" in (e.original_name or e.name or e.entity_id).lower():
                await self.hass.services.async_call("homeassistant", "update_entity", {"entity_id": e.entity_id}, blocking=True)
                await self.hass.services.async_call("update", "install", {"entity_id": e.entity_id}, blocking=True)
                return True
        return False

    async def post(self, request: web.Request) -> web.Response:
        if not request["hass_user"].is_admin:
            return self.json({"fejl": "Kun en administrator kan installere opdateringer"}, status_code=403)
        ok = False
        for metode in (self._via_hacs, self._via_update_entitet):
            try:
                if await metode():
                    ok = True
                    break
            except Exception:  # noqa: BLE001
                _LOGGER.warning("Fotografi: opdatering via %s fejlede", metode.__name__, exc_info=True)
        if not ok:
            return self.json({"fejl": "Kunne ikke hente opdateringen via Markedspladsen"}, status_code=500)

        async def _genstart() -> None:
            await asyncio.sleep(2)
            await self.hass.services.async_call("homeassistant", "restart", {})

        self.hass.async_create_background_task(_genstart(), "fotografi_genstart")
        return self.json({"ok": True})


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Sæt integrationen op."""
    data = hass.data.setdefault(DOMAIN, {})
    foto: Fotografi | None = data.get("foto")
    if foto is None:
        foto = Fotografi(hass, hass.config.path(STORAGE_DIR))
        await hass.async_add_executor_job(foto.load)
        data["foto"] = foto
        tv = tv_mod.TvDias(hass, foto)
        data["tv"] = tv
        # HTTP-ruter kan ikke fjernes igen, så de registreres kun én gang pr. opstart.
        await hass.http.async_register_static_paths([StaticPathConfig(APP_URL, str(WWW), False)])
        for view in (BibliotekView(hass, foto), StatusView(hass, foto), IndstillingerView(hass, foto), ScanView(hass, foto),
                     BilledeView(hass, foto), OriginalLinkView(hass, foto), FilView(hass, foto), MineView(hass, foto),
                     AlbumsView(hass, foto), MigView(hass, foto), RoterView(hass, foto), GemKopiView(hass, foto), SoegeordView(hass, foto), UdsnitView(hass, foto), GrupperView(hass, foto), LaerView(hass, foto), FundView(hass, foto), OpdateringView(hass, foto), AppRedirectView(), *tv_mod.views(hass, foto, tv, _View)):
            hass.http.register_view(view)

    frontend.async_register_built_in_panel(
        hass,
        component_name="iframe",
        sidebar_title="Fotografi",
        sidebar_icon="mdi:image-multiple",
        frontend_url_path=PANEL_URL_PATH,
        config={"url": f"{APP_URL}/index.html"},
        require_admin=False,
        update=True,
    )

    async def _start(_=None) -> None:
        hass.async_create_background_task(foto.opdater(), "fotografi_opdater")

    if hass.state is CoreState.running:
        await _start()
    else:
        entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STARTED, _start))
    entry.async_on_unload(async_track_time_interval(hass, _start, timedelta(hours=SCAN_HVER_TIME)))

    async def _ai(_=None) -> None:  # tilføjelsen kan være startet senere end Home Assistant
        hass.async_create_background_task(foto.aistyr.koer(), "fotografi_ai")

    entry.async_on_unload(async_track_time_interval(hass, _ai, timedelta(minutes=30)))
    entry.async_on_unload(data["tv"].stop_alle)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Fjern sidepanelet."""
    frontend.async_remove_panel(hass, PANEL_URL_PATH)
    return True
