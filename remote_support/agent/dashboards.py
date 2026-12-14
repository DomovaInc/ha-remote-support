"""Simple, bilingual dashboards for the family, edited by the owner (panel) or support (portal).

One description of the home (languages, floors, the devices worth showing with a label per language)
is kept in /data/dashboards.json. Publishing turns it into Home Assistant dashboards with dashgen.py,
one per language, and saves them through Core's websocket.

Rules:
  * Support sees names, types, rooms and floors only: never states or sensor readings, never pictures.
  * Remote Support writes only dashboards it created itself (their url paths are remembered). An
    existing dashboard with the same address that it did not create is never overwritten.
  * Every change is in the owner's activity log, and publishing raises a Home Assistant notification.
"""
import json
import os
import re
import time
from pathlib import Path

from aiohttp import web

import dashgen

CFG = {}          # set by configure(): ws, data, audit, notify, owner
LANGS = ("en", "fr")
KINDS = {"light", "climate", "temperature", "humidity", "air", "climate_extra", "blind", "lock", "garage",
         "door", "water", "motion", "camera", "media", "appliance"}
RESERVED = {"home", "system", "lights", "climate", "blinds", "security", "cameras", "media", "appliances"}
FLOOR_ID = re.compile(r"^[a-z][a-z0-9-]{0,30}$")
URL_PATH = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)+$")
ICON_RE = re.compile(r"^mdi:[a-z0-9-]{1,60}$")
DOMAINS = {"light", "switch", "fan", "cover", "climate", "lock", "binary_sensor", "sensor", "media_player",
           "camera", "input_number", "script", "person", "device_tracker", "weather"}


def configure(ws, data_dir, audit, notify, owner):
    CFG.update(ws=ws, data=Path(data_dir), audit=audit, notify=notify, owner=owner)


def fail(status, msg):
    cls = {400: web.HTTPBadRequest, 403: web.HTTPForbidden, 409: web.HTTPConflict, 502: web.HTTPBadGateway}[status]
    return cls(text=json.dumps({"error": msg}), content_type="application/json")


def jresp(d, status=200):
    return web.json_response(d, status=status)


# --------------------------------------------------------------- store
def store_path():
    return CFG["data"] / "dashboards.json"


def load():
    try:
        return json.loads(store_path().read_text())
    except (OSError, ValueError):
        return {"spec": None, "managed": [], "published": None}


def save_store(d):
    tmp = store_path().with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False))
    os.chmod(tmp, 0o600)
    os.replace(tmp, store_path())


# --------------------------------------------------------------- what the home has (names and types only)
def guess_kind(domain, device_class):
    dc = device_class or ""
    if domain in ("light", "switch", "fan"):
        return "light"
    if domain == "cover":
        return "garage" if dc in ("garage", "gate") else "blind"
    if domain == "binary_sensor":
        return {"door": "door", "window": "door", "opening": "door", "garage_door": "door", "moisture": "water",
                "motion": "motion", "occupancy": "motion", "presence": "motion"}.get(dc)
    if domain == "sensor":
        if dc == "temperature":
            return "temperature"
        if dc == "humidity":
            return "humidity"
        if dc in ("carbon_dioxide", "pm25", "pm10", "volatile_organic_compounds", "aqi"):
            return "air"
        return None
    return {"climate": "climate", "lock": "lock", "media_player": "media", "camera": "camera",
            "input_number": "climate_extra", "script": None}.get(domain)


async def inventory():
    """Every device worth a button, with its room and floor. Attributes for typing only, no states."""
    ws = CFG["ws"]
    reg = await ws("config/entity_registry/list")
    devs = {d["id"]: d for d in await ws("config/device_registry/list")}
    areas = {a["area_id"]: a for a in await ws("config/area_registry/list")}
    try:
        floors = await ws("config/floor_registry/list")
    except web.HTTPException:
        floors = []
    attrs = {s["entity_id"]: s.get("attributes") or {} for s in await ws("get_states")}
    out = []
    for e in reg:
        eid = e["entity_id"]
        domain = eid.split(".", 1)[0]
        if domain not in DOMAINS or e.get("disabled_by") or e.get("hidden_by") or e.get("entity_category"):
            continue
        a = attrs.get(eid, {})
        area = e.get("area_id") or (devs.get(e.get("device_id")) or {}).get("area_id")
        out.append({"entity_id": eid, "domain": domain, "name": a.get("friendly_name") or e.get("name") or eid,
                    "device_class": a.get("device_class"), "area": area,
                    "floor": (areas.get(area) or {}).get("floor_id"),
                    "kind": guess_kind(domain, a.get("device_class"))})
    return {"entities": sorted(out, key=lambda x: x["entity_id"]),
            "areas": [{"id": k, "name": v["name"], "floor": v.get("floor_id")} for k, v in areas.items()],
            "floors": [{"id": f["floor_id"], "name": f["name"], "level": f.get("level")} for f in floors]}


# A first French label from the English name: the common words of a home. Staff or the owner fix the rest.
FR = [("main floor", "rez-de-chaussée"), ("ground floor", "rez-de-chaussée"), ("2nd floor", "2e étage"),
      ("second floor", "2e étage"), ("dining room", "salle à manger"), ("living room", "salon"),
      ("bathroom", "salle de bain"), ("bedroom", "chambre"), ("kitchen", "cuisine"), ("office", "bureau"),
      ("hallway", "corridor"), ("stairway", "escalier"), ("stairs", "escalier"), ("basement", "sous-sol"),
      ("outside", "extérieur"), ("outdoor", "extérieur"), ("porch", "perron"), ("lobby", "entrée"),
      ("entrance", "entrée"), ("front door", "porte avant"), ("back door", "porte arrière"), ("door", "porte"),
      ("window", "fenêtre"), ("garage", "garage"), ("spots", "lumières encastrées"), ("lights", "lumières"),
      ("light", "lumière"), ("lamp", "lampe"), ("fan", "ventilateur"), ("blind", "store"), ("shade", "store"),
      ("temperature", "température"), ("humidity", "humidité"), ("thermostat", "thermostat"), ("speaker", "haut-parleur"),
      ("tv", "télé"), ("washer", "laveuse"), ("dryer", "sécheuse"), ("leak", "fuite"), ("water", "eau"),
      ("motion", "mouvement"), ("lock", "serrure"), ("camera", "caméra"), ("doorbell", "sonnette"), ("room", "chambre"),
      ("switch", "interrupteur"), ("plug", "prise"), ("floodlight", "projecteur"), ("side", "côté")]


def to_french(text):
    out = " " + text.lower() + " "
    for en, fr in FR:
        out = re.sub(rf"(?<![a-zà-ÿ]){re.escape(en)}(?![a-zà-ÿ])", fr, out)
    out = out.strip()
    return out[:1].upper() + out[1:] if out else text


def fit(text, n):
    """A label cut to n characters at a word where it can be (Home Assistant names can be long)."""
    t = re.sub(r"\s+", " ", str(text or "")).strip()
    if len(t) <= n:
        return t
    cut = t[:n].rsplit(" ", 1)[0]
    return (cut if len(cut) >= n // 2 else t[:n]).rstrip(" -,·")


def slug(text, taken):
    s = re.sub(r"[^a-z0-9]+", "-", (text or "").lower()).strip("-")[:24] or "floor"
    s = s if s[0].isalpha() else f"f-{s}"
    base, n = s, 2
    while s in taken or s in RESERVED:
        s, n = f"{base}-{n}", n + 1
    taken.add(s)
    return s


def suggest(inv):
    """A first description: Home Assistant's floors (areas without a floor count as one), devices by type."""
    taken, floors, where = set(), [], {}
    for f in sorted(inv["floors"], key=lambda f: (f.get("level") is None, f.get("level") or 0, f["name"])):
        fid = slug(f["name"], taken)
        floors.append({"id": fid, "en": fit(f["name"], 40), "fr": fit(to_french(f["name"]), 40), "items": []})
        where.update({a["id"]: fid for a in inv["areas"] if a["floor"] == f["id"]})
    for a in inv["areas"]:
        if a["id"] not in where:
            fid = slug(a["name"], taken)
            floors.append({"id": fid, "en": fit(a["name"], 40), "fr": fit(to_french(a["name"]), 40), "items": []})
            where[a["id"]] = fid
    other = None
    by_id = {f["id"]: f for f in floors}
    spec = {"languages": ["en", "fr"], "title": {"en": "Home", "fr": "Maison"},
            "url_path": {"en": "home-en", "fr": "home-fr"}, "people": [], "floors": floors}
    for e in inv["entities"]:
        if e["domain"] in ("person", "device_tracker"):
            if e["domain"] == "person":
                spec["people"].append({"entity": e["entity_id"], "en": fit(e["name"], 60), "fr": fit(e["name"], 60)})
            continue
        if e["domain"] == "weather":
            spec.setdefault("weather", e["entity_id"])
            continue
        if not e["kind"]:
            continue
        fid = where.get(e["area"])
        if not fid:
            if not other:
                other = {"id": slug("elsewhere", taken), "en": "Elsewhere", "fr": "Ailleurs", "items": []}
                floors.append(other)
                by_id[other["id"]] = other
            fid = other["id"]
        by_id[fid]["items"].append({"entity": e["entity_id"], "kind": e["kind"], "en": fit(e["name"], 60), "fr": fit(to_french(e["name"]), 60)})
    spec["floors"] = [f for f in floors if f["items"]]
    return spec


# --------------------------------------------------------------- checking what the editor sends
def clean(spec, inv):
    """Keep only what the generator knows, every device one that exists here; refuse anything malformed."""
    if not isinstance(spec, dict):
        raise fail(400, "spec must be an object")
    known = {e["entity_id"]: e for e in inv["entities"]}
    dropped = []

    def text(v, n, what):
        if not isinstance(v, str) or not v.strip():
            raise fail(400, f"{what}: 1 to {n} characters")
        return fit(v, n)

    langs = [x for x in spec.get("languages") or [] if x in LANGS]
    if not langs:
        raise fail(400, "pick at least one language (en, fr)")
    out = {"languages": langs, "title": {}, "url_path": {}}
    for lang in langs:
        out["title"][lang] = text((spec.get("title") or {}).get(lang), 40, f"title ({lang})")
        up = (spec.get("url_path") or {}).get(lang) or f"home-{lang}"
        if not URL_PATH.match(up) or len(up) > 40:
            raise fail(400, f"address ({lang}): lower-case words joined by -, like home-{lang}")
        out["url_path"][lang] = up
    if len(set(out["url_path"].values())) != len(langs):
        raise fail(400, "each language needs its own address")

    def item(i, kinds=KINDS):
        if not isinstance(i, dict) or i.get("entity") not in known:
            dropped.append(i.get("entity") if isinstance(i, dict) else str(i))
            return None
        k = i.get("kind")
        if kinds is not None and k not in kinds:
            raise fail(400, f"{i['entity']}: unknown type {k!r}")
        r = {"entity": i["entity"]}
        if k:
            r["kind"] = k
        for lang in LANGS:
            if isinstance(i.get(lang), str) and i[lang].strip():
                r[lang] = fit(i[lang], 60)
        if i.get("icon"):
            if not ICON_RE.match(str(i["icon"])):
                raise fail(400, f"{i['entity']}: icons look like mdi:lightbulb")
            r["icon"] = i["icon"]
        if i.get("all") in ("both", "off"):
            r["all"] = i["all"]
        if i.get("dim") is True:
            r["dim"] = True
        return r

    floors, seen = [], set()
    for f in (spec.get("floors") or [])[:20]:
        fid = str(f.get("id") or "")
        if not FLOOR_ID.match(fid) or fid in RESERVED or fid in seen:
            raise fail(400, f"floor id {fid!r}: lower-case letters, digits and -, unique, not a page name")
        seen.add(fid)
        fl = {"id": fid, "items": [x for x in (item(i) for i in (f.get("items") or [])[:200]) if x]}
        for lang in LANGS:
            if isinstance(f.get(lang), str) and f[lang].strip():
                fl[lang] = fit(f[lang], 40)
        if f.get("icon"):
            if not ICON_RE.match(str(f["icon"])):
                raise fail(400, "floor icons look like mdi:home-floor-1")
            fl["icon"] = f["icon"]
        floors.append(fl)
    out["floors"] = floors
    out["house"] = [x for x in (item(i) for i in (spec.get("house") or [])[:50]) if x]
    out["people"] = [x for x in (item(i, None) for i in (spec.get("people") or [])[:20]) if x
                     and x["entity"].split(".")[0] in ("person", "device_tracker")]
    if spec.get("weather") in known and spec["weather"].startswith("weather."):
        out["weather"] = spec["weather"]
    system = []
    for p in (spec.get("system") or [])[:10]:
        title = text(p.get("title"), 40, "system group title")
        items = [x for x in (item(i, None) for i in (p.get("items") or [])[:50]) if x]
        part = {"title": title, "items": items}
        if p.get("icon") and ICON_RE.match(str(p["icon"])):
            part["icon"] = p["icon"]
        if items:
            system.append(part)
    if system:
        out["system"] = system
    return out, dropped


def outline(spec):
    """What publishing would make, as page and group titles: the editor's preview."""
    res = {}
    for lang in spec["languages"]:
        cfg = dashgen.build(spec, lang)
        res[lang] = {"title": cfg["title"], "pages": [
            {"title": v["title"], "groups": [
                next((c.get("heading") or c.get("title") for c in s["cards"] if c.get("heading") or c.get("title")), "")
                for s in v["sections"]]} for v in cfg["views"]]}
    return res


# --------------------------------------------------------------- publishing
async def publish(spec, take_over=False):
    """take_over: the owner said yes to replacing dashboards Remote Support did not make (never support)."""
    ws = CFG["ws"]
    st = load()
    existing = {d["url_path"]: d for d in await ws("lovelace/dashboards/list")}
    theirs = [spec["url_path"][lang] for lang in spec["languages"]
              if spec["url_path"][lang] in existing and spec["url_path"][lang] not in st["managed"]]
    if theirs and not take_over:
        where = ", ".join("/" + up for up in theirs)
        raise fail(409, f"{'a dashboard' if len(theirs) == 1 else 'dashboards'} at {where} already exist"
                        f"{'s' if len(theirs) == 1 else ''} and Remote Support did not create "
                        f"{'it' if len(theirs) == 1 else 'them'}; pick another address or replace "
                        f"{'it' if len(theirs) == 1 else 'them'}")
    if theirs:
        st["managed"] = sorted(set(st["managed"]) | set(theirs))
        save_store({**load(), "managed": st["managed"]})
    for lang in spec["languages"]:
        up, cfg = spec["url_path"][lang], dashgen.build(spec, lang)
        if up not in existing:
            await ws("lovelace/dashboards/create", url_path=up, title=cfg["title"], icon="mdi:home",
                     show_in_sidebar=True, require_admin=False, mode="storage")
            st["managed"] = sorted(set(st["managed"]) | {up})
            save_store({**load(), "managed": st["managed"]})
        elif existing[up].get("title") != cfg["title"]:
            await ws("lovelace/dashboards/update", dashboard_id=existing[up]["id"], title=cfg["title"])
        await ws("lovelace/config/save", url_path=up, config={"views": cfg["views"]})
    return [spec["url_path"][lang] for lang in spec["languages"]]


# --------------------------------------------------------------- routes (owner panel and support API)
def actor(request):
    return request.get("dash_actor") or CFG["owner"](request)


async def body(request):
    try:
        return await request.json() if request.body_exists else {}
    except ValueError:
        raise fail(400, "body must be JSON")


async def h_get(request):
    inv = await inventory()
    st = load()
    return jresp({"spec": st["spec"], "suggestion": suggest(inv), "inventory": inv, "managed": st["managed"],
                  "published": st["published"], "kinds": sorted(KINDS), "languages": list(LANGS)})


async def h_save(request):
    spec, dropped = clean((await body(request)).get("spec"), await inventory())
    st = load()
    st["spec"] = spec
    save_store(st)
    CFG["audit"](actor(request), "saved the dashboards", dropped=dropped)
    return jresp({"ok": True, "spec": spec, "dropped": dropped})


async def h_preview(request):
    spec, dropped = clean((await body(request)).get("spec"), await inventory())
    return jresp({"outline": outline(spec), "dropped": dropped})


async def h_publish(request):
    b = await body(request)
    spec, dropped = clean(b.get("spec") or load()["spec"], await inventory())
    take_over = bool(b.get("take_over")) and not request.get("dash_actor")   # the owner only, never support
    paths = await publish(spec, take_over)
    if take_over:
        CFG["audit"](actor(request), "let Remote Support replace existing dashboards", paths=paths)
    st = load()
    st.update(spec=spec, published={"at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "by": actor(request), "paths": paths})
    save_store(st)
    names = ", ".join(spec["title"][lang] for lang in spec["languages"])
    CFG["audit"](actor(request), f"published the dashboards ({names})", dropped=dropped)
    CFG["notify"](f"Dashboards: {actor(request)} published {names}.")
    return jresp({"ok": True, "paths": paths, "dropped": dropped, "published": st["published"]})


def add_owner_routes(r, here):
    async def page(request):
        return web.Response(text=(here / "dashboards.html").read_text(), content_type="text/html",
                            headers={"Cache-Control": "no-store, max-age=0"})

    async def editor_js(request):
        return web.Response(text=(here / "dash-editor.js").read_text(), content_type="application/javascript",
                            headers={"Cache-Control": "no-store, max-age=0"})
    r.add_get("/dashboards", page)
    r.add_get("/dash-editor.js", editor_js)
    r.add_get("/api/dashboards", h_get)
    r.add_post("/api/dashboards", h_save)
    r.add_post("/api/dashboards/preview", h_preview)
    r.add_post("/api/dashboards/publish", h_publish)


def add_support_routes(r, wrap):
    r.add_get("/v1/dashboards", wrap(h_get))
    r.add_post("/v1/dashboards", wrap(h_save))
    r.add_post("/v1/dashboards/preview", wrap(h_preview))
    r.add_post("/v1/dashboards/publish", wrap(h_publish))
