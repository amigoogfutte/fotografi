"""Stednavne til GPS-positioner – hentes fra OpenStreetMap (Nominatim) og gemmes, så hvert sted kun slås op én gang."""

from __future__ import annotations

import asyncio
import logging
import math

import aiohttp

from .const import NOMINATIM_URL, STED_GITTER, USER_AGENT

_LOGGER = logging.getLogger(__name__)


def felt(g: list[float]) -> str:
    """Positionen rundet til et felt på ca. 2×2 km, fx '56.14,8.98'."""
    la = math.floor(g[0] / STED_GITTER) * STED_GITTER + STED_GITTER / 2
    lo = math.floor(g[1] / STED_GITTER) * STED_GITTER + STED_GITTER / 2
    return f"{la:.3f},{lo:.3f}"


def _navn(adr: dict) -> dict:
    by = (adr.get("city") or adr.get("town") or adr.get("village") or adr.get("hamlet") or adr.get("suburb")
          or adr.get("municipality") or adr.get("island") or adr.get("county") or adr.get("state") or "")
    omraade = adr.get("municipality") or adr.get("county") or adr.get("state_district") or adr.get("state") or ""
    land = adr.get("country") or ""
    if not by and not land:
        by = "Til søs" if not adr else "Ukendt sted"
    return {"by": by, "omr": omraade if omraade != by else "", "land": land}


class Stedopslag:
    def __init__(self, session: aiohttp.ClientSession) -> None:
        self.session = session

    async def slaa_op(self, noegle: str) -> dict | None:
        la, lo = noegle.split(",")
        params = {"format": "jsonv2", "lat": la, "lon": lo, "zoom": "12", "addressdetails": "1", "accept-language": "da"}
        try:
            async with self.session.get(NOMINATIM_URL, params=params, headers={"User-Agent": USER_AGENT},
                                        timeout=aiohttp.ClientTimeout(total=20)) as r:
                if r.status == 429:
                    await asyncio.sleep(30)
                    return None
                if r.status != 200:
                    return None
                j = await r.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError, ValueError) as err:
            _LOGGER.debug("Fotografi: stedopslag fejlede for %s: %s", noegle, err)
            return None
        if isinstance(j, dict) and j.get("error"):
            return {"by": "Til søs", "omr": "", "land": ""}
        return _navn((j or {}).get("address") or {})
