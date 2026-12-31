"""Personer og dyr: sender billeder til tilføjelsen 'Fotografi AI', samler ens ansigter/dyr i grupper og husker navne.

Data i /config/fotografi/:
  ai.json      {foto-id: {"m": ændret-tid, "a": [ansigter], "y": [dyr]}}  – hvert fund: {"b": boks, "e": aftryk, "g": gruppe, "s": størrelse}
  grupper.json {gruppe-id: {"t": "person"|"hund"|…, "navn": str|None, "c": centroid(b64), "n": antal, "skjult": bool}}
"""

from __future__ import annotations

import asyncio
import base64
import logging
import os
import secrets
import time
from pathlib import Path

import aiohttp
import numpy as np

from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession

_LOGGER = logging.getLogger(__name__)

PORT = 8199
MODEL_VERSION = 1
GRAENSE = {"person": 0.42}  # ansigter: samme person over 0,42
GRAENSE_DYR = 0.84          # dyr: samme dyr over 0,84 (og samme slags)
DYR_IKON = {"hund": "🐕", "kat": "🐈", "hest": "🐎", "fugl": "🐦", "får": "🐑", "ko": "🐄"}


def _vec(s: str) -> np.ndarray:
    return np.frombuffer(base64.b64decode(s), dtype=np.float16).astype(np.float32)


def _b64(v: np.ndarray) -> str:
    return base64.b64encode(v.astype(np.float16).tobytes()).decode("ascii")


def _norm(v: np.ndarray) -> np.ndarray:
    return v / (np.linalg.norm(v) + 1e-9)


class AiStyring:
    def __init__(self, hass: HomeAssistant, foto, laes_json, skriv_json) -> None:
        self.hass = hass
        self.foto = foto
        self._laes, self._skriv = laes_json, skriv_json
        self.root: Path = foto.root
        self.ai: dict[str, dict] = {}
        self.grupper: dict[str, dict] = {}
        self._c: dict[str, np.ndarray] = {}  # centroider som tal
        self.vaert: str | None = None
        self.status = {"ai": False, "aiFaerdig": 0, "aiIalt": 0, "aiFundet": False, "aiFejl": ""}
        self._koerer = asyncio.Lock()

    # ------------------------------------------------------------ gem/indlæs
    def load(self) -> None:
        self.ai = self._laes(self.root / "ai.json", {}) or {}
        self.grupper = self._laes(self.root / "grupper.json", {}) or {}
        self._c = {g: _vec(x["c"]) for g, x in self.grupper.items() if x.get("c")}

    def gem(self) -> None:
        with self.foto._laas:
            for g, c in self._c.items():
                if g in self.grupper:
                    self.grupper[g]["c"] = _b64(c)
            ai, gr = dict(self.ai), dict(self.grupper)
        self._skriv(self.root / "ai.json", ai)
        self._skriv(self.root / "grupper.json", gr)

    # ------------------------------------------------------------ find tilføjelsen
    async def find_vaert(self) -> str | None:
        kandidater = []
        try:
            from homeassistant.components.hassio import get_addons_info

            info = get_addons_info(self.hass) or {}
            for slug, a in info.items():
                if slug.endswith("fotografi_ai") and (a or {}).get("state", "started") == "started":
                    kandidater.append(slug.replace("_", "-"))
        except Exception:  # noqa: BLE001 – ikke Home Assistant OS
            pass
        kandidater += ["local-fotografi-ai", "127.0.0.1"]
        s = async_get_clientsession(self.hass)
        for v in dict.fromkeys(kandidater):
            try:
                async with s.get(f"http://{v}:{PORT}/status", timeout=aiohttp.ClientTimeout(total=5)) as r:
                    if r.status == 200 and (await r.json()).get("ok"):
                        self.vaert = v
                        self.status["aiFundet"] = True
                        return v
            except (aiohttp.ClientError, asyncio.TimeoutError, ValueError):
                continue
        self.vaert = None
        self.status["aiFundet"] = False
        return None

    # ------------------------------------------------------------ analyse af alle billeder
    def _mangler(self) -> list[str]:
        ud = []
        for fid, r in list(self.foto.fotos.items()):
            if r.get("t") == "v" or not r.get("d"):
                continue
            a = self.ai.get(fid)
            if a and a.get("m") == r.get("m") and a.get("rot", 0) == (r.get("rot") or 0) and a.get("v") == MODEL_VERSION:
                continue
            ud.append((r.get("d") or "", fid))
        ud.sort(reverse=True)  # nyeste først
        return [f for _, f in ud]

    async def koer(self) -> None:
        if self._koerer.locked():
            return
        async with self._koerer:
            if not await self.find_vaert():
                return
            mangler = await self.hass.async_add_executor_job(self._mangler)
            if not mangler:
                return
            self.status.update(ai=True, aiFaerdig=0, aiIalt=len(mangler), aiFejl="")
            s = async_get_clientsession(self.hass)
            sidst = time.monotonic()
            fejl_i_traek = 0
            try:
                for i, fid in enumerate(mangler):
                    rec = self.foto.fotos.get(fid)
                    if not rec:
                        continue
                    try:
                        async with s.post(f"http://{self.vaert}:{PORT}/analyser", json={"sti": self.foto.fuld_sti(rec), "rot": rec.get("rot") or 0},
                                          timeout=aiohttp.ClientTimeout(total=120)) as r:
                            if r.status == 200:
                                res = await r.json()
                            elif r.status in (404, 422, 403):
                                res = {"ansigter": [], "dyr": [], "fejl": True}
                            else:
                                raise aiohttp.ClientError(f"HTTP {r.status}")
                        fejl_i_traek = 0
                    except (aiohttp.ClientError, asyncio.TimeoutError) as err:
                        fejl_i_traek += 1
                        if fejl_i_traek >= 5:
                            self.status["aiFejl"] = f"Fotografi AI svarer ikke ({err})"
                            _LOGGER.warning("Fotografi: Fotografi AI svarer ikke – prøver igen senere: %s", err)
                            break
                        await asyncio.sleep(5)
                        continue
                    await self.hass.async_add_executor_job(self._indsaet, fid, rec, res)
                    self.status["aiFaerdig"] = i + 1
                    if time.monotonic() - sidst > 60:
                        await self.hass.async_add_executor_job(self.gem)
                        self.foto._aendret()
                        sidst = time.monotonic()
            finally:
                await self.hass.async_add_executor_job(self.gem)
                self.status["ai"] = False
                self.foto._aendret()

    # ------------------------------------------------------------ gruppering
    def _graense(self, typ: str) -> float:
        return GRAENSE.get(typ, GRAENSE_DYR)

    def _ny_gruppe(self, typ: str, e: np.ndarray) -> str:
        g = secrets.token_hex(5)
        self.grupper[g] = {"t": typ, "navn": None, "n": 0}
        self._c[g] = e.copy()
        return g

    def _placer(self, typ: str, e: np.ndarray, ikke: set | None = None) -> str:
        """Find den gruppe aftrykket ligner mest – eller lav en ny."""
        bedst, bedst_s = None, -1.0
        ids = [g for g, x in self.grupper.items() if x["t"] == typ and g in self._c and g not in (ikke or ())]
        if ids:
            M = np.stack([self._c[g] for g in ids])
            sims = M @ e
            # navngivne grupper får en lille fordel
            bonus = np.array([0.03 if self.grupper[g].get("navn") else 0.0 for g in ids])
            j = int(np.argmax(sims + bonus))
            bedst, bedst_s = ids[j], float(sims[j])
        if bedst is None or bedst_s < self._graense(typ):
            bedst = self._ny_gruppe(typ, e)
        n = self.grupper[bedst].get("n", 0)
        self._c[bedst] = _norm(self._c[bedst] * n + e) if n else e.copy()
        self.grupper[bedst]["n"] = n + 1
        return bedst

    def _fjern_fra_gruppe(self, g: str | None, e: np.ndarray) -> None:
        if not g or g not in self.grupper:
            return
        n = self.grupper[g].get("n", 1)
        if n > 1 and g in self._c:
            self._c[g] = _norm(self._c[g] * n - e)
        self.grupper[g]["n"] = max(0, n - 1)

    def _ryd_tom(self, g: str | None) -> None:
        """Glem en gruppe, når det sidste fund er flyttet – ellers får nye billeder stadig det forkerte navn."""
        if not g or g not in self.grupper:
            return
        for a in self.ai.values():
            for d in (a.get("a") or []) + (a.get("y") or []):
                if d.get("g") == g:
                    return
        self.grupper.pop(g, None)
        self._c.pop(g, None)

    def _indsaet(self, fid: str, rec: dict, res: dict) -> None:
        with self.foto._laas:
            gammel = self.ai.get(fid)
            if gammel:  # billedet er ændret/drejet – fjern de gamle fund
                for d in (gammel.get("a") or []) + (gammel.get("y") or []):
                    self._fjern_fra_gruppe(d.get("g"), _vec(d["e"]))
            ny = {"m": rec.get("m"), "rot": rec.get("rot") or 0, "v": MODEL_VERSION, "a": [], "y": []}
            for a in res.get("ansigter") or []:
                e = _vec(a["emb"])
                ny["a"].append({"b": a["boks"], "e": a["emb"], "s": a.get("str", 0), "g": self._placer("person", e)})
            for d in res.get("dyr") or []:
                e = _vec(d["emb"])
                ny["y"].append({"b": d["boks"], "e": d["emb"], "art": d["art"], "g": self._placer(d["art"], e)})
            self.ai[fid] = ny

    # ------------------------------------------------------------ handlinger fra appen
    def navngiv(self, g: str, navn: str) -> str | None:
        """Giv en gruppe navn. Findes navnet allerede (samme slags), flettes grupperne."""
        navn = " ".join(str(navn).split())[:40]
        with self.foto._laas:
            if g not in self.grupper:
                return None
            if not navn:  # fjern navnet igen – fundene må så gerne spørges om på ny
                self.grupper[g]["navn"] = None
                for a in self.ai.values():
                    for d in (a.get("a") or []) + (a.get("y") or []):
                        if d.get("g") == g:
                            d.pop("fast", None)
            else:
                typ = self.grupper[g]["t"]
                anden = next((x for x, v in self.grupper.items() if x != g and v["t"] == typ and (v.get("navn") or "").lower() == navn.lower()), None)
                if anden:
                    self._flet(g, anden)
                    g = anden
                self.grupper[g]["navn"] = navn
                self.grupper[g].pop("skjult", None)
        self.gem()
        self.foto._aendret()
        return g

    def _flet(self, fra: str, til: str) -> None:
        nf, nt = self.grupper[fra].get("n", 0), self.grupper[til].get("n", 0)
        if fra in self._c and til in self._c:
            self._c[til] = _norm(self._c[til] * nt + self._c[fra] * nf)
        self.grupper[til]["n"] = nf + nt
        for a in self.ai.values():
            for d in (a.get("a") or []) + (a.get("y") or []):
                if d.get("g") == fra:
                    d["g"] = til
                if d.get("ikke"):  # "det er ikke …" skal også gælde den samlede gruppe
                    d["ikke"] = sorted({til if x == fra else x for x in d["ikke"]} - {d.get("g")})
        self.grupper.pop(fra, None)
        self._c.pop(fra, None)

    def flet(self, fra: str, til: str) -> bool:
        with self.foto._laas:
            if fra == til or fra not in self.grupper or til not in self.grupper or self.grupper[fra]["t"] != self.grupper[til]["t"]:
                return False
            if not self.grupper[til].get("navn") and self.grupper[fra].get("navn"):
                self.grupper[til]["navn"] = self.grupper[fra]["navn"]
            self._flet(fra, til)
        self.gem()
        self.foto._aendret()
        return True

    def ikke(self, g: str, fotos: list[str]) -> int:
        """'Det er ikke Nanna': fundene af gruppe g på de billeder flyttes til en anden (eller ny) gruppe."""
        antal = 0
        with self.foto._laas:
            if g not in self.grupper:
                return 0
            for fid in fotos:
                a = self.ai.get(fid)
                if not a:
                    continue
                for d in (a.get("a") or []) + (a.get("y") or []):
                    if d.get("g") != g:
                        continue
                    e = _vec(d["e"])
                    self._fjern_fra_gruppe(g, e)
                    typ = self.grupper[g]["t"]
                    ikke = set(d.get("ikke") or []) | {g}
                    d["ikke"] = sorted(ikke)
                    d["g"] = self._placer(typ, e, ikke)
                    d.pop("fast", None)
                    antal += 1
            self._ryd_tom(g)
        self.gem()
        self.foto._aendret()
        return antal

    def skjul(self, g: str, skjult: bool) -> bool:
        with self.foto._laas:
            if g not in self.grupper:
                return False
            if skjult:
                self.grupper[g]["skjult"] = True
            else:
                self.grupper[g].pop("skjult", None)
        self.gem()
        self.foto._aendret()
        return True

    # ------------------------------------------------------------ "Lær at kende": ét fund ad gangen
    def laer_liste(self, slags: str, antal: int = 200) -> list[dict]:
        """Fund (ansigter eller dyr) uden navn, som brugeren ikke har svaret på. Største grupper først, højst 3 fra hver."""
        felt = "a" if slags == "person" else "y"
        pr_gruppe: dict[str, list] = {}
        for fid, a in list(self.ai.items()):
            if fid not in self.foto.fotos:
                continue
            for i, d in enumerate(a.get(felt) or []):
                g = d.get("g")
                if not g or d.get("fast") or d.get("ukendt") or g not in self.grupper or self.grupper[g].get("navn"):
                    continue
                kval = d.get("s", 0) if felt == "a" else (d["b"][2] - d["b"][0]) * (d["b"][3] - d["b"][1])
                pr_gruppe.setdefault(g, []).append((kval, fid, i, d.get("art")))
        orden = sorted(pr_gruppe.items(), key=lambda x: -len(x[1]))
        ud: list[dict] = []
        runde = 0
        while len(ud) < antal and runde < 3:
            for g, l in orden:
                l.sort(reverse=True)
                if runde < len(l):
                    _, fid, i, art = l[runde]
                    ud.append({"fid": fid, "k": f"{felt}{i}", "g": g, "art": art, "n": len(l)})
                    if len(ud) >= antal:
                        break
            runde += 1
        return ud

    def _fund(self, fid: str, k: str) -> dict | None:
        try:
            return self.ai[fid]["a" if k[0] == "a" else "y"][int(k[1:])]
        except (KeyError, IndexError, ValueError, TypeError):
            return None

    def saet(self, fid: str, k: str, til: str | None = None, navn: str | None = None, ukendt: bool = False, forkert: bool = False,
             fjern: bool = False) -> str | bool:
        """Svar på ét fund: hvem det er (til/navn), 'kender ikke', 'ikke et ansigt/dyr' eller fjern et forkert navn."""
        with self.foto._laas:
            d = self._fund(fid, k)
            if d is None:
                return False
            if ukendt:
                d["ukendt"] = True
                return True
            e = _vec(d["e"])
            typ = "person" if k[0] == "a" else d.get("art") or "hund"
            gl = d.get("g")
            if fjern:
                if not gl:
                    return False
                self._fjern_fra_gruppe(gl, e)
                ikke = set(d.get("ikke") or []) | {gl}
                d["ikke"] = sorted(ikke)
                # fundet skal stå uden navn bagefter – ikke straks få en andens
                d["g"] = self._placer(typ, e, ikke | {g for g, v in self.grupper.items() if v.get("navn")})
                d.pop("fast", None)
                d.pop("ukendt", None)
                self._ryd_tom(gl)
                return d["g"]
            self._fjern_fra_gruppe(gl, e)
            if forkert:
                d["g"] = None
                d["skjult"] = True
                self._ryd_tom(gl)
                return True
            if navn:
                navn = " ".join(navn.split())[:40]
                til = next((g for g, v in self.grupper.items() if (v.get("navn") or "").lower() == navn.lower()
                            and ((v["t"] == "person") == (typ == "person"))), None)
                if til is None:
                    til = self._ny_gruppe(typ, e)
                    self.grupper[til]["navn"] = navn
                    self.grupper[til]["n"] = 0
            if not til or til not in self.grupper:
                return False
            n = self.grupper[til].get("n", 0)
            self._c[til] = _norm(self._c[til] * n + e) if n and til in self._c else e.copy()
            self.grupper[til]["n"] = n + 1
            self.grupper[til].pop("skjult", None)
            d["g"] = til
            d["fast"] = True
            d.pop("ukendt", None)
            if d.get("ikke"):
                d["ikke"] = [x for x in d["ikke"] if x != til]
            if gl != til:
                self._ryd_tom(gl)
            return til

    def omplacer(self) -> int:
        """Efter 'Lær at kende': flyt fund uden navn til en navngiven gruppe, hvis de ligner den nok."""
        flyttet = 0
        with self.foto._laas:
            navngivne = {g: v for g, v in self.grupper.items() if v.get("navn") and g in self._c}
            if not navngivne:
                return 0
            for a in self.ai.values():
                for felt in ("a", "y"):
                    for d in a.get(felt) or []:
                        g = d.get("g")
                        if not g or d.get("fast") or g in navngivne or d.get("skjult"):
                            continue
                        person = felt == "a"
                        kand = [x for x, v in navngivne.items() if (v["t"] == "person") == person and x not in (d.get("ikke") or [])]
                        if not kand:
                            continue
                        e = _vec(d["e"])
                        sims = np.stack([self._c[x] for x in kand]) @ e
                        j = int(np.argmax(sims))
                        if sims[j] >= (GRAENSE["person"] if person else GRAENSE_DYR - 0.02):
                            self._fjern_fra_gruppe(g, e)
                            ny = kand[j]
                            n = self.grupper[ny].get("n", 0)
                            self._c[ny] = _norm(self._c[ny] * n + e)
                            self.grupper[ny]["n"] = n + 1
                            d["g"] = ny
                            flyttet += 1
        return flyttet

    def afslut(self) -> None:
        self.gem()
        self.foto._aendret()

    # ------------------------------------------------------------ til biblioteket
    def til_bibliotek(self) -> tuple[dict, dict]:
        """(grupper til appen, {foto-id: [gruppe-id'er]}). Kun grupper med navn eller mindst 2 billeder."""
        fotos = self.foto.fotos
        antal: dict[str, int] = {}
        forside: dict[str, tuple] = {}
        pr_foto: dict[str, list] = {}
        for fid, a in list(self.ai.items()):
            if fid not in fotos:
                continue
            gs = []
            for i, d in enumerate(a.get("a") or []):
                g = d.get("g")
                if not g:
                    continue
                gs.append(g)
                kval = d.get("s", 0)
                if g not in forside or kval > forside[g][0]:
                    forside[g] = (kval, fid, "a", i)
            for i, d in enumerate(a.get("y") or []):
                g = d.get("g")
                if not g:
                    continue
                gs.append(g)
                b = d["b"]
                kval = (b[2] - b[0]) * (b[3] - b[1]) * 1000
                if g not in forside or kval > forside[g][0]:
                    forside[g] = (kval, fid, "y", i)
            for g in set(gs):
                antal[g] = antal.get(g, 0) + 1
            if gs:
                pr_foto[fid] = sorted(set(gs))
        ud = {}
        for g, x in self.grupper.items():
            n = antal.get(g, 0)
            if not n or (not x.get("navn") and n < 2):
                continue
            f = forside.get(g)
            ud[g] = {"t": x["t"], "navn": x.get("navn"), "n": n, "skjult": bool(x.get("skjult")),
                     "f": f"{f[1]}-{f[2]}{f[3]}" if f else None}
        pr_foto = {fid: [g for g in gs if g in ud] for fid, gs in pr_foto.items()}
        return ud, {k: v for k, v in pr_foto.items() if v}

    def fund(self, fid: str) -> list[dict]:
        """Ansigter og dyr fundet på ét billede (til fremviseren)."""
        a = self.ai.get(fid) or {}
        ud = []
        for felt in ("a", "y"):
            for i, d in enumerate(a.get(felt) or []):
                if d.get("skjult"):
                    continue
                g = d.get("g")
                x = self.grupper.get(g) or {}
                ud.append({"k": f"{felt}{i}", "b": d["b"], "g": g, "navn": x.get("navn"), "t": x.get("t") or ("person" if felt == "a" else d.get("art")),
                           "art": d.get("art"), "fast": bool(d.get("fast"))})
        return ud

    def udsnit_boks(self, fid: str, art: str, i: int) -> list | None:
        a = self.ai.get(fid)
        try:
            return (a or {})["a" if art == "a" else "y"][i]["b"]
        except (KeyError, IndexError, TypeError):
            return None
