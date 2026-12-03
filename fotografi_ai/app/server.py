"""Lille webserver som Fotografi-integrationen spørger: 'hvilke ansigter og dyr er der i dette billede?'"""

import asyncio
import json
import logging
import os
import time
from concurrent.futures import ThreadPoolExecutor

from aiohttp import web

VERSION = "1.0.1"
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
log = logging.getLogger("fotografi_ai")

try:
    with open("/data/options.json", encoding="utf-8") as f:
        os.environ["TRAADE"] = str(json.load(f).get("traade", 1))
except OSError:
    pass
try:
    os.nice(10)  # lav prioritet – Home Assistant går forrest
except OSError:
    pass

from analyse import Analyse  # noqa: E402

TILLADT = tuple(os.environ.get("FOTOGRAFI_TILLADT", "/media/,/share/").split(","))
analyse = Analyse()
pulje = ThreadPoolExecutor(1)
taeller = {"analyseret": 0, "start": time.time()}
log.info("Fotografi AI %s klar (tråde: %s)", VERSION, os.environ.get("TRAADE", "1"))


async def status(_req):
    return web.json_response({"ok": True, "version": VERSION, "model": 1, **taeller})


async def analyser(req):
    try:
        data = await req.json()
        sti = os.path.realpath(str(data["sti"]))
        rot = int(data.get("rot") or 0)
    except (ValueError, KeyError, TypeError):
        return web.json_response({"fejl": "forkert indhold"}, status=400)
    if not sti.startswith(TILLADT):
        return web.json_response({"fejl": "kun /media og /share"}, status=403)
    if not os.path.isfile(sti):
        return web.json_response({"fejl": "filen findes ikke"}, status=404)
    try:
        res = await asyncio.get_running_loop().run_in_executor(pulje, analyse.analyser, sti, rot)
    except Exception as err:  # noqa: BLE001
        log.info("Kunne ikke analysere %s: %s", sti, err)
        return web.json_response({"fejl": str(err)[:200]}, status=422)
    taeller["analyseret"] += 1
    return web.json_response(res)


app = web.Application(client_max_size=64 * 1024)
app.router.add_get("/status", status)
app.router.add_post("/analyser", analyser)
web.run_app(app, host="0.0.0.0", port=8199, print=None)
