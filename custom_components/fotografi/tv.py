"""📺 Vis på TV: billeder og diasshow på en Chromecast via Home Assistant.

Telefonen er kun fjernbetjening – Home Assistant skifter selv billede, så diasshowet kører videre,
selvom telefonen bliver låst.
"""

from __future__ import annotations

import asyncio
import logging
import random

from aiohttp import web

from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr, entity_registry as er

_LOGGER = logging.getLogger(__name__)


def cast_enheder(hass: HomeAssistant) -> list[dict]:
    """Chromecasts/Google TV'er – uden højttalere og grupper, som ikke kan vise billeder."""
    reg = er.async_get(hass)
    dreg = dr.async_get(hass)
    ud: dict[str, dict] = {}
    kun_lyd = ("mini", "google home", "nest audio", "group", "gruppe", "speaker", "højttaler", "audio")
    for e in reg.entities.values():
        if e.domain != "media_player" or e.platform != "cast" or e.disabled:
            continue
        st = hass.states.get(e.entity_id)
        if st is None or st.state in ("unavailable", "unknown"):
            continue
        navn = st.attributes.get("friendly_name") or e.entity_id
        enhed = dreg.async_get(e.device_id) if e.device_id else None
        model = ((enhed.model if enhed else "") or "").lower()
        if any(k in model for k in kun_lyd):
            continue
        cur = ud.get(navn.lower())
        if cur is None or (cur["state"] == "off" and st.state != "off"):
            ud[navn.lower()] = {"id": e.entity_id, "navn": navn, "state": st.state}
    return sorted(ud.values(), key=lambda x: x["navn"].lower())


class TvDias:
    """Et diasshow pr. TV. Billederne sendes som skærmudgaver (2048 px), videoer som originalfil."""

    def __init__(self, hass: HomeAssistant, foto) -> None:
        self.hass = hass
        self.foto = foto
        self.sessioner: dict[str, dict] = {}

    async def _send(self, eid: str, fid: str) -> None:
        rec = self.foto.fotos.get(fid) or {}
        if rec.get("t") == "v":
            cid, typ = f"/api/fotografi/fil/{fid}", "video/mp4"
        else:
            cid, typ = f"/api/fotografi/stor/{fid}.jpg", "image/jpeg"
        navn = (rec.get("r") or "").rpartition("/")[2]
        extra = {"metadata": {"metadataType": 4 if typ.startswith("image") else 0, "title": (rec.get("d") or "")[:10] or navn}}
        await self.hass.services.async_call(
            "media_player", "play_media",
            {"entity_id": eid, "media_content_id": cid, "media_content_type": typ, "extra": extra}, blocking=True)

    async def vis(self, eid: str, ids: list[str], start: int, interval: int, uid: str, bland: bool) -> str | None:
        if eid not in {x["id"] for x in cast_enheder(self.hass)}:
            return "TV'et er ikke tændt eller findes ikke"
        ids = [i for i in ids if i in self.foto.fotos]
        if not ids:
            return "Der er ingen billeder at vise"
        start = max(0, min(start, len(ids) - 1))
        if bland:
            foerste = ids[start]
            resten = ids[:start] + ids[start + 1:]
            random.shuffle(resten)
            ids, start = [foerste, *resten], 0
        self.stop(eid)
        s = {"ids": ids, "i": start, "interval": max(0, int(interval)), "pause": interval <= 0, "uid": uid, "task": None, "vent": None}
        self.sessioner[eid] = s
        await self._send(eid, ids[start])
        s["task"] = self.hass.async_create_background_task(self._loekke(eid, s), "fotografi_tv_dias")
        return None

    async def _loekke(self, eid: str, s: dict) -> None:
        try:
            while self.sessioner.get(eid) is s:
                rec = self.foto.fotos.get(s["ids"][s["i"]]) or {}
                vent = max(s["interval"], (rec.get("v") or 0) + 2) if rec.get("t") == "v" else s["interval"]
                s["vent"] = asyncio.Event()
                try:
                    await asyncio.wait_for(s["vent"].wait(), timeout=vent if not s["pause"] and vent > 0 else None)
                    continue  # nogen trykkede på næste/forrige/pause – vent forfra
                except asyncio.TimeoutError:
                    pass
                if self.sessioner.get(eid) is not s:
                    return
                st = self.hass.states.get(eid)
                indhold = (st.attributes.get("media_content_id") or "") if st else ""
                if st is None or st.state in ("off", "unavailable") or (indhold and "/api/fotografi/" not in indhold):
                    self.sessioner.pop(eid, None)  # TV'et er slukket eller bruges til noget andet
                    return
                s["i"] = (s["i"] + 1) % len(s["ids"])
                await self._send(eid, s["ids"][s["i"]])
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            _LOGGER.debug("Fotografi: diasshow på %s stoppede", eid, exc_info=True)
            self.sessioner.pop(eid, None)

    async def styr(self, eid: str, handling: str, interval: int | None = None) -> None:
        s = self.sessioner.get(eid)
        if s is None:
            raise KeyError(eid)
        if handling == "stop":
            self.stop(eid)
            await self.hass.services.async_call("media_player", "media_stop", {"entity_id": eid}, blocking=True)
            return
        if handling in ("naeste", "forrige"):
            s["i"] = (s["i"] + (1 if handling == "naeste" else -1)) % len(s["ids"])
            await self._send(eid, s["ids"][s["i"]])
        elif handling == "pause":
            s["pause"] = True
        elif handling == "play":
            s["pause"] = False
            if s["interval"] <= 0:
                s["interval"] = 8
        if interval:
            s["interval"] = max(3, int(interval))
        if s.get("vent"):
            s["vent"].set()

    def stop(self, eid: str) -> None:
        s = self.sessioner.pop(eid, None)
        if s and s.get("task"):
            s["task"].cancel()

    def stop_alle(self) -> None:
        for eid in list(self.sessioner):
            self.stop(eid)

    def status(self, eid: str) -> dict:
        s = self.sessioner.get(eid)
        if not s:
            return {"aktiv": False}
        st = self.hass.states.get(eid)
        return {"aktiv": True, "id": eid, "tv": (st.attributes.get("friendly_name") if st else eid), "i": s["i"], "n": len(s["ids"]),
                "foto": s["ids"][s["i"]], "pause": s["pause"], "interval": s["interval"]}

    def aktive(self, uid: str) -> list[dict]:
        return [self.status(eid) for eid, s in self.sessioner.items() if s["uid"] == uid]


def views(hass: HomeAssistant, foto, tv: TvDias, base_view):
    class TvListeView(base_view):
        url = "/api/fotografi/tv"
        name = "api:fotografi:tv"

        async def get(self, request: web.Request) -> web.Response:
            return self.json({"tv": cast_enheder(hass), "aktive": tv.aktive(request["hass_user"].id)})

    class TvVisView(base_view):
        url = "/api/fotografi/tv/vis"
        name = "api:fotografi:tv:vis"

        async def post(self, request: web.Request) -> web.Response:
            try:
                obj = await request.json()
            except ValueError:
                return self.json_message("Ugyldig JSON", 400)
            if not isinstance(obj, dict) or not isinstance(obj.get("tv"), str) or not isinstance(obj.get("fotos"), list) or len(obj["fotos"]) > 50000:
                return self.json_message("Forkert indhold", 400)
            try:
                fejl = await tv.vis(obj["tv"], [str(x) for x in obj["fotos"]], int(obj.get("start") or 0), int(obj.get("interval") or 0),
                                    request["hass_user"].id, bool(obj.get("bland")))
            except Exception as err:  # noqa: BLE001
                _LOGGER.warning("Fotografi: kunne ikke vise på TV: %s", err)
                return self.json_message(f"TV'et svarede ikke: {err}", 502)
            if fejl:
                return self.json_message(fejl, 400)
            return self.json(tv.status(obj["tv"]))

    class TvStyrView(base_view):
        url = "/api/fotografi/tv/styr"
        name = "api:fotografi:tv:styr"

        async def post(self, request: web.Request) -> web.Response:
            try:
                obj = await request.json()
            except ValueError:
                return self.json_message("Ugyldig JSON", 400)
            if not isinstance(obj, dict) or obj.get("handling") not in ("pause", "play", "stop", "naeste", "forrige", "interval") or not isinstance(obj.get("tv"), str):
                return self.json_message("Forkert indhold", 400)
            try:
                await tv.styr(obj["tv"], obj["handling"], obj.get("interval"))
            except KeyError:
                return self.json_message("Diasshowet kører ikke længere", 404)
            except Exception as err:  # noqa: BLE001
                return self.json_message(f"TV'et svarede ikke: {err}", 502)
            return self.json(tv.status(obj["tv"]))

    return [TvListeView(hass, foto), TvVisView(hass, foto), TvStyrView(hass, foto)]
