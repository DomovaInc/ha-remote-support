"""Household access: the family's own sign-ins (adults and kids), with rooms and device types per person.

Home Assistant itself has only admin and non-admin users, and a non-admin can still control every device
through its API. So household members get no Home Assistant account at all: they sign in here (adults with
a password, kids with a PIN), and this module calls Home Assistant for them, only for what their access allows.

  * Home app   LAN :8100 (http) and, with phone access, https://<name>-family.<domain> (port 443, picked by the
               name the browser asks for) or https://<name>:8443 over NetBird (same certificate).
  * Management in the add-on panel (HA ingress, admins only): people, access, sign-outs, activity.

Access check, for every card shown, every live update and every action:
  the entity's domain is one this module knows (CONTROL or VIEW), kids never get KID_NEVER,
  the person's "never" list wins, their "also allow" list comes next, and otherwise
  the entity must be in one of their rooms and of one of their device types.
Dashboards: each person gets an automatic one (their rooms, in sections). A saved dashboard (views ->
sections -> cards) can be assigned instead; cards they may not see are dropped on the server, never sent.
"""
import asyncio
import hashlib
import hmac
import itertools
import json
import os
import re
import secrets
import time
from datetime import datetime
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, WSMsgType, web

APP_PORT = int(os.environ.get("RS_HOME_PORT", "8100"))
APP_TLS_PORT = int(os.environ.get("RS_HOME_TLS_PORT", "8443"))
COOKIE = "domova_home"
JSON = "application/json"
HEADER = "X-Requested-With"  # every POST must carry it: a plain form or a page on another site cannot

# Services a person may call, per domain. Nothing else is ever forwarded.
CONTROL = {
    "light": {"turn_on", "turn_off", "toggle"},
    "switch": {"turn_on", "turn_off", "toggle"},
    "input_boolean": {"turn_on", "turn_off", "toggle"},
    "fan": {"turn_on", "turn_off", "toggle", "set_percentage"},
    "cover": {"open_cover", "close_cover", "stop_cover", "set_cover_position"},
    "media_player": {"turn_on", "turn_off", "media_play", "media_pause", "media_play_pause",
                     "media_next_track", "media_previous_track", "volume_set", "volume_mute"},
    "scene": {"turn_on"},
    "climate": {"set_temperature", "set_hvac_mode"},
    "lock": {"lock", "unlock"},
    "button": {"press"},
    "vacuum": {"start", "pause", "stop", "return_to_base"},
}
VIEW = {"sensor", "binary_sensor", "weather"}
DOMAINS = set(CONTROL) | VIEW
KID_NEVER = {"lock", "alarm_control_panel", "camera"}  # not even a parent can give these to a kid
KID_DEFAULT = ["light", "switch", "fan", "media_player", "scene", "cover"]
LABELS = {"light": "Lights", "switch": "Switches", "input_boolean": "Toggles", "fan": "Fans", "cover": "Blinds and covers",
          "media_player": "TV and speakers", "scene": "Scenes", "climate": "Heating and cooling", "lock": "Locks",
          "button": "Buttons", "vacuum": "Vacuums", "sensor": "Sensors (temperature, ...)",
          "binary_sensor": "Open / closed, motion", "weather": "Weather"}
# Extra fields a call may carry: service -> {field: check}
_pct = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and 0 <= v <= 100
FIELDS = {
    ("light", "turn_on"): {"brightness_pct": _pct,
                           "color_temp_kelvin": lambda v: isinstance(v, int) and 1500 <= v <= 9000},
    ("fan", "set_percentage"): {"percentage": _pct},
    ("cover", "set_cover_position"): {"position": _pct},
    ("media_player", "volume_set"): {"volume_level": lambda v: isinstance(v, (int, float)) and 0 <= v <= 1},
    ("media_player", "volume_mute"): {"is_volume_muted": lambda v: isinstance(v, bool)},
    ("climate", "set_temperature"): {"temperature": lambda v: isinstance(v, (int, float)) and 5 <= v <= 35},
    ("climate", "set_hvac_mode"): {"hvac_mode": lambda v: v in ("off", "heat", "cool", "heat_cool", "auto", "dry", "fan_only")},
}
ATTRS = ("friendly_name", "unit_of_measurement", "device_class", "icon", "brightness", "color_mode",
         "supported_color_modes", "percentage", "current_position", "current_temperature", "temperature",
         "hvac_mode", "hvac_modes", "min_temp", "max_temp", "target_temp_step", "media_title", "media_artist",
         "volume_level", "is_volume_muted", "source")

NAME_RE = re.compile(r"^[^\W\d_][\w .'-]{0,31}$")
ENTITY_RE = re.compile(r"^[a-z_]{2,40}\.[a-z0-9_]{1,200}$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
PIN_RE = re.compile(r"^\d{4,6}$")
SESSION_DAYS = {"kid": 180, "adult": 30}  # a kid's tablet stays signed in; an adult signs in again monthly

CFG = {}  # set by configure()
HTTP: ClientSession = None


def configure(sup, token, data_dir, here, now, owner, link_ip, phone_url, family_url=lambda: None):
    """Wiring from the agent: Supervisor URL + token, /data, the page folder, clock, the ingress user's name,
    the current NetBird address (callable) and the phone https base URL (callable, or None)."""
    CFG.update(sup=sup, token=token, data=Path(data_dir), here=Path(here), now=now, owner=owner,
               link_ip=link_ip, phone_url=phone_url, family_url=family_url)
    Store.load()


def fail(status, msg):
    cls = {400: web.HTTPBadRequest, 401: web.HTTPUnauthorized, 403: web.HTTPForbidden, 404: web.HTTPNotFound,
           429: web.HTTPTooManyRequests, 502: web.HTTPBadGateway}[status]
    return cls(text=json.dumps({"error": msg}), content_type=JSON)


def jresp(data, status=200, **kw):
    return web.json_response(data, status=status, **kw)


def today():
    return datetime.now().date().isoformat()


# --------------------------------------------------------------- storage
class Store:
    d = {}

    @classmethod
    def path(cls):
        return CFG["data"] / "household.json"

    @classmethod
    def load(cls):
        try:
            cls.d = json.loads(cls.path().read_text())
        except (OSError, json.JSONDecodeError):
            cls.d = {}
        for k in ("users", "sessions", "dashboards"):
            cls.d.setdefault(k, {})

    @classmethod
    def save(cls):
        p = cls.path()
        tmp = p.with_suffix(".tmp")
        tmp.write_text(json.dumps(cls.d, indent=1))
        os.chmod(tmp, 0o600)
        tmp.replace(p)

    @classmethod
    def users(cls):
        return cls.d["users"]


def log(who, action, result="ok", **extra):
    p = CFG["data"] / "household.log"
    with p.open("a") as f:
        f.write(json.dumps({"at": CFG["now"](), "who": who, "action": action, "result": result, **extra}) + "\n")
    try:
        if p.stat().st_size > 1_000_000:
            p.write_text("\n".join(p.read_text().splitlines()[-3000:]) + "\n")
    except OSError:
        pass


def read_log(limit=200, uid=None):
    try:
        lines = (CFG["data"] / "household.log").read_text().splitlines()
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            e = json.loads(line)
        except json.JSONDecodeError:
            continue
        if uid is None or e.get("uid") == uid:
            out.append(e)
            if len(out) >= limit:
                break
    return out


def hash_secret(secret, salt=None):
    salt = salt or secrets.token_bytes(16)
    h = hashlib.scrypt(secret.encode(), salt=salt, n=2 ** 14, r=8, p=1, dklen=32)
    return {"salt": salt.hex(), "hash": h.hex()}


def check_secret(user, secret):
    s = user.get("secret") or {}
    try:
        h = hashlib.scrypt(secret.encode(), salt=bytes.fromhex(s["salt"]), n=2 ** 14, r=8, p=1, dklen=32)
    except (KeyError, ValueError):
        return False
    return hmac.compare_digest(h.hex(), s["hash"])


def active(u):
    return not u.get("disabled") and (not u.get("expires") or today() <= u["expires"])


def public(u):
    locked = u.get("locked_until", 0) > time.time()
    return {k: u.get(k) for k in ("id", "name", "role", "areas", "domains", "allow", "deny", "expires",
                                  "disabled", "dashboard", "created")} | {
        "kind": "pin" if u["role"] == "kid" else "password", "locked": locked, "active": active(u),
        "sessions": sum(1 for s in Store.d["sessions"].values() if s["uid"] == u["id"])}


# --------------------------------------------------------------- live Home Assistant state
class Live:
    states = {}
    areas = {}      # area_id -> name
    ent = {}        # entity_id -> {"area", "device", "hidden"}
    dev_area = {}   # device_id -> area_id
    subs = set()
    connected = False

    @classmethod
    async def run(cls):
        while True:
            try:
                await cls._session()
            except Exception as e:  # noqa: BLE001 - keep reconnecting whatever went wrong
                print("household: Home Assistant connection:", e.__class__.__name__, str(e)[:200])
            cls.connected = False
            await asyncio.sleep(5)

    @classmethod
    async def _session(cls):
        url = CFG["sup"].replace("http", "ws", 1) + "/core/websocket"
        async with HTTP.ws_connect(url, heartbeat=30, max_msg_size=64 * 1024 * 1024) as ws:
            await ws.receive_json(timeout=30)
            await ws.send_json({"type": "auth", "access_token": CFG["token"]})
            if (await ws.receive_json(timeout=30)).get("type") != "auth_ok":
                raise RuntimeError("auth failed")
            ids, pending = itertools.count(1), {}

            async def send(t, **kw):
                i = next(ids)
                pending[i] = t
                await ws.send_json({"id": i, "type": t, **kw})

            lists = {"area_registry_updated": "config/area_registry/list",
                     "device_registry_updated": "config/device_registry/list",
                     "entity_registry_updated": "config/entity_registry/list"}
            for t in ("get_states", *lists.values()):
                await send(t)
            for ev in ("state_changed", *lists):
                await send("subscribe_events", event_type=ev)
            async for msg in ws:
                if msg.type != WSMsgType.TEXT:
                    break
                data = json.loads(msg.data)
                for m in data if isinstance(data, list) else [data]:
                    if m.get("type") == "result":
                        t = pending.pop(m.get("id"), None)
                        if t and m.get("success"):
                            cls._result(t, m.get("result"))
                    elif m.get("type") == "event":
                        e = m.get("event") or {}
                        et = e.get("event_type")
                        if et == "state_changed":
                            cls._changed(e.get("data") or {})
                        elif et in lists:
                            await send(lists[et])

    @classmethod
    def _result(cls, t, res):
        if t == "get_states":
            cls.states = {s["entity_id"]: s for s in res or []}
            cls.connected = True
        elif t == "config/area_registry/list":
            cls.areas = {a["area_id"]: a.get("name") or a["area_id"] for a in res or []}
        elif t == "config/device_registry/list":
            cls.dev_area = {d["id"]: d.get("area_id") for d in res or []}
        elif t == "config/entity_registry/list":
            cls.ent = {e["entity_id"]: {"area": e.get("area_id"), "device": e.get("device_id"),
                                        "hidden": bool(e.get("hidden_by") or e.get("disabled_by")
                                                       or e.get("entity_category"))} for e in res or []}

    @classmethod
    def _changed(cls, data):
        eid = data.get("entity_id")
        if not eid:
            return
        new = data.get("new_state")
        if new:
            cls.states[eid] = new
        else:
            cls.states.pop(eid, None)
        for sub in list(cls.subs):
            u = Store.users().get(sub.uid)
            if not u or not active(u):
                sub.close()
                continue
            if eid in sub.shown or can_see(u, eid):
                c = card(u, eid)
                if c is None and eid not in sub.shown:
                    continue
                sub.push({"entity_id": eid, "card": c})

    @classmethod
    def area_of(cls, eid):
        e = cls.ent.get(eid) or {}
        return e.get("area") or cls.dev_area.get(e.get("device"))


class Sub:
    """One open live-updates stream (one browser tab)."""

    def __init__(self, uid, shown):
        self.uid, self.shown = uid, set(shown)
        self.q = asyncio.Queue(maxsize=500)

    def push(self, item):
        try:
            self.q.put_nowait(item)
        except asyncio.QueueFull:
            self.close()

    def close(self):
        Live.subs.discard(self)
        try:
            self.q.put_nowait(None)
        except asyncio.QueueFull:
            pass


def close_streams(uid):
    for s in list(Live.subs):
        if s.uid == uid:
            s.close()


# --------------------------------------------------------------- access
def can_see(u, eid):
    if not active(u) or not ENTITY_RE.match(eid):
        return False
    domain = eid.split(".", 1)[0]
    if domain not in DOMAINS or (u["role"] == "kid" and domain in KID_NEVER):
        return False
    if eid in (u.get("deny") or []):
        return False
    if eid in (u.get("allow") or []):
        return True
    if (Live.ent.get(eid) or {}).get("hidden"):
        return False
    areas = u.get("areas") or []
    return domain in (u.get("domains") or []) and ("*" in areas or Live.area_of(eid) in areas)


def actions(u, eid):
    domain = eid.split(".", 1)[0]
    return sorted(CONTROL.get(domain, ())) if can_see(u, eid) else []


def card(u, eid):
    st = Live.states.get(eid)
    if st is None or not can_see(u, eid):
        return None
    a = st.get("attributes") or {}
    area = Live.area_of(eid)
    return {"entity_id": eid, "domain": eid.split(".", 1)[0], "name": a.get("friendly_name") or eid,
            "state": st.get("state"), "attr": {k: a[k] for k in ATTRS if k in a},
            "area": Live.areas.get(area) if area else None, "actions": actions(u, eid)}


def auto_dashboard(u):
    """Their rooms, one section each (sorted by name), and "Other" for devices without a room."""
    by_area = {}
    for eid in sorted(Live.states):
        if can_see(u, eid):
            by_area.setdefault(Live.area_of(eid), []).append(eid)
    order = sorted((a for a in by_area if a), key=lambda a: Live.areas.get(a, a).lower())
    sections = [{"title": Live.areas.get(a, a), "cards": [{"type": "entity", "entity_id": e} for e in by_area[a]]}
                for a in order]
    if by_area.get(None):
        sections.append({"title": "Other", "cards": [{"type": "entity", "entity_id": e} for e in by_area[None]]})
    return {"id": None, "name": "Home", "views": [{"title": "Home", "sections": sections}]}


def resolve(u, dash=None):
    """The dashboard this person sees (or would see with `dash`), every card checked against their access."""
    dash = dash or Store.d["dashboards"].get(u.get("dashboard") or "") or auto_dashboard(u)
    views = []
    for v in dash.get("views", []):
        sections = []
        for s in v.get("sections", []):
            cards, seen = [], set()
            for c in s.get("cards", []):
                eids = [c.get("entity_id")] if c.get("type") == "entity" else [
                    e for e in sorted(Live.states) if c.get("type") == "area" and Live.area_of(e) == c.get("area_id")]
                for eid in eids:
                    x = card(u, eid) if eid and eid not in seen else None
                    if x:
                        seen.add(eid)
                        if c.get("name"):
                            x["name"] = c["name"]
                        cards.append(x)
            if cards:
                sections.append({"title": s.get("title") or "", "cards": cards})
        if sections:
            views.append({"title": v.get("title") or "", "sections": sections})
    return {"name": dash.get("name") or "Home", "custom": bool(dash.get("id")), "views": views}


# --------------------------------------------------------------- validation (management)
def clean_user(b, cur=None):
    out = dict(cur or {})
    if cur is None or "name" in b:
        name = str(b.get("name") or "").strip()
        if not NAME_RE.match(name):
            raise fail(400, "name: 1-32 letters, spaces, dots, dashes; starts with a letter")
        if any(x["name"].lower() == name.lower() and x["id"] != out.get("id") for x in Store.users().values()):
            raise fail(400, f"{name} is already in the household")
        out["name"] = name
    if cur is None:
        if b.get("role") not in ("adult", "kid"):
            raise fail(400, "role: adult or kid")
        out["role"] = b["role"]
    kid = out["role"] == "kid"
    if cur is None or "areas" in b:
        areas = b.get("areas", ["*"] if not kid else [])
        if not isinstance(areas, list) or not all(isinstance(a, str) and (a == "*" or a in Live.areas or ID_RE.match(a)
                                                                         or re.match(r"^[a-z0-9_]{1,64}$", a)) for a in areas):
            raise fail(400, "areas: a list of room ids, or [\"*\"] for every room")
        out["areas"] = ["*"] if "*" in areas else sorted(set(areas))
    if cur is None or "domains" in b:
        doms = b.get("domains", KID_DEFAULT if kid else sorted(DOMAINS))
        if not isinstance(doms, list) or not set(doms) <= DOMAINS:
            raise fail(400, f"domains: some of {', '.join(sorted(DOMAINS))}")
        if kid and set(doms) & KID_NEVER:
            raise fail(400, "kids never get locks, alarms or cameras")
        out["domains"] = sorted(set(doms))
    for k in ("allow", "deny"):
        if cur is None or k in b:
            v = b.get(k) or []
            if not isinstance(v, list) or len(v) > 500 or not all(isinstance(e, str) and ENTITY_RE.match(e) for e in v):
                raise fail(400, f"{k}: a list of entity ids")
            if kid and k == "allow" and any(e.split(".", 1)[0] in KID_NEVER for e in v):
                raise fail(400, "kids never get locks, alarms or cameras")
            out[k] = sorted(set(v))
    if "expires" in b or cur is None:
        e = b.get("expires") or None
        if e is not None and not (isinstance(e, str) and DATE_RE.match(e)):
            raise fail(400, "expires: YYYY-MM-DD or empty")
        out["expires"] = e
    if "disabled" in b:
        out["disabled"] = bool(b["disabled"])
    if "dashboard" in b:
        d = b.get("dashboard") or None
        if d is not None and d not in Store.d["dashboards"]:
            raise fail(400, "no such dashboard")
        out["dashboard"] = d
    if set(out.get("allow", [])) & set(out.get("deny", [])):
        raise fail(400, "a device can't be both allowed and blocked")
    return out


def clean_secret(role, b):
    s = b.get("pin") if role == "kid" else b.get("password")
    if role == "kid":
        if not (isinstance(s, str) and PIN_RE.match(s)):
            raise fail(400, "PIN: 4 to 6 digits")
        if len(set(s)) == 1 or s in "0123456789" or s in "9876543210":
            raise fail(400, "PIN too easy to guess (all the same digit, or a run like 1234)")
    elif not (isinstance(s, str) and 8 <= len(s) <= 200):
        raise fail(400, "password: at least 8 characters")
    return hash_secret(s)


def clean_dashboard(b, did=None):
    name = str(b.get("name") or "").strip()
    if not 1 <= len(name) <= 40:
        raise fail(400, "name: 1-40 characters")
    views = b.get("views")
    if not isinstance(views, list) or not 1 <= len(views) <= 10:
        raise fail(400, "views: 1 to 10")
    out_v = []
    for v in views:
        secs = v.get("sections") if isinstance(v, dict) else None
        if not isinstance(secs, list) or len(secs) > 30:
            raise fail(400, "sections: up to 30 per view")
        out_s = []
        for s in secs:
            cards = s.get("cards") if isinstance(s, dict) else None
            if not isinstance(cards, list) or len(cards) > 100:
                raise fail(400, "cards: up to 100 per section")
            out_c = []
            for c in cards:
                if isinstance(c, dict) and c.get("type") == "entity" and ENTITY_RE.match(str(c.get("entity_id"))):
                    label = str(c.get("name") or "").strip()[:40]
                    out_c.append({"type": "entity", "entity_id": c["entity_id"], **({"name": label} if label else {})})
                elif isinstance(c, dict) and c.get("type") == "area" and re.match(r"^[a-z0-9_]{1,64}$", str(c.get("area_id"))):
                    out_c.append({"type": "area", "area_id": c["area_id"]})
                else:
                    raise fail(400, "card: {type: entity, entity_id} or {type: area, area_id}")
            out_s.append({"title": str(s.get("title") or "")[:40], "cards": out_c})
        out_v.append({"title": str(v.get("title") or "")[:40], "sections": out_s})
    return {"id": did or secrets.token_hex(6), "name": name, "views": out_v}


# --------------------------------------------------------------- management (ingress, HA admins)
async def body(request):
    try:
        b = await request.json()
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise fail(400, "JSON body expected")
    if not isinstance(b, dict):
        raise fail(400, "JSON object expected")
    return b


def actor(request):
    """Who made a change: the owner (ingress) or, through the support API, "support (<staff name>)"."""
    return request.get("hh_actor") or CFG["owner"](request)


def user_or_404(request):
    u = Store.users().get(request.match_info["uid"])
    if not u:
        raise fail(404, "no such person")
    return u


def revoke(uid):
    for k in [k for k, s in Store.d["sessions"].items() if s["uid"] == uid]:
        del Store.d["sessions"][k]
    close_streams(uid)


async def lan_url():
    """http://<box LAN address>:<published port>, as the owner set it in the add-on's Network tab."""
    try:
        h = {"Authorization": f"Bearer {CFG['token']}"}
        async with HTTP.get(CFG["sup"] + "/addons/self/info", headers=h, timeout=ClientTimeout(total=10)) as r:
            port = ((await r.json()).get("data", {}).get("network") or {}).get("8100/tcp")  # as in config.yaml
        if not port:
            return None
        async with HTTP.get(CFG["sup"] + "/network/info", headers=h, timeout=ClientTimeout(total=10)) as r:
            ifaces = (await r.json()).get("data", {}).get("interfaces") or []
        for i in sorted(ifaces, key=lambda i: not i.get("primary")):
            for a in (i.get("ipv4") or {}).get("address") or []:
                return f"http://{a.split('/')[0]}:{port}"
    except (ClientError, asyncio.TimeoutError, ValueError, AttributeError):
        pass
    return None


async def app_urls():
    phone = CFG["phone_url"]()
    # https://<name>-family.<domain> on the normal port once the certificate covers it, else :8443
    return {"lan": await lan_url(), "remote": CFG["family_url"]() or (f"{phone}:{APP_TLS_PORT}" if phone else None)}


async def a_get(request):
    ents = [{"entity_id": e, "name": (s.get("attributes") or {}).get("friendly_name") or e,
             "domain": e.split(".", 1)[0], "area": Live.area_of(e)}
            for e, s in sorted(Live.states.items()) if e.split(".", 1)[0] in DOMAINS]
    phone = CFG["phone_url"]()
    return jresp({
        "connected": Live.connected,
        "people": sorted((public(u) for u in Store.users().values()), key=lambda u: (u["role"], u["name"].lower())),
        "areas": sorted(({"id": k, "name": v} for k, v in Live.areas.items()), key=lambda a: a["name"].lower()),
        "domains": [{"id": d, "label": LABELS.get(d, d), "control": d in CONTROL, "kid_never": d in KID_NEVER}
                    for d in sorted(DOMAINS, key=lambda d: LABELS.get(d, d))],
        "kid_default": KID_DEFAULT,
        "entities": ents,
        "dashboards": list(Store.d["dashboards"].values()),
        "urls": await app_urls(),
        "log": read_log(),
    })


async def s_get(request):
    """For support: who is set up and what they may use. Never device states, previews or the activity log."""
    names = {e: (st.get("attributes") or {}).get("friendly_name") or e for e, st in Live.states.items()}
    ents = [{"entity_id": e, "name": names[e], "domain": e.split(".", 1)[0], "area": Live.area_of(e)}
            for e in sorted(names) if e.split(".", 1)[0] in DOMAINS]
    return jresp({
        "people": sorted((public(u) for u in Store.users().values()), key=lambda u: (u["role"], u["name"].lower())),
        "areas": sorted(({"id": k, "name": v} for k, v in Live.areas.items()), key=lambda a: a["name"].lower()),
        "domains": [{"id": d, "label": LABELS.get(d, d), "control": d in CONTROL, "kid_never": d in KID_NEVER}
                    for d in sorted(DOMAINS, key=lambda d: LABELS.get(d, d))],
        "kid_default": KID_DEFAULT,
        "entities": ents,
        "dashboards": [{"id": d["id"], "name": d["name"]} for d in Store.d["dashboards"].values()],
        "urls": await app_urls(),
    })


async def a_user_add(request):
    b = await body(request)
    u = clean_user(b)
    u["secret"] = clean_secret(u["role"], b)
    u["id"] = secrets.token_hex(6)
    u["created"] = CFG["now"]()
    Store.users()[u["id"]] = u
    Store.save()
    log(actor(request), f"added {u['role']} {u['name']}", uid=u["id"])
    return jresp(public(u))


async def a_user_set(request):
    u = user_or_404(request)
    new = clean_user(await body(request), u)
    Store.users()[u["id"]] = new
    if not active(new):
        revoke(u["id"])
    Store.save()
    for s in list(Live.subs):  # open screens re-check every card on their next update
        if s.uid == u["id"]:
            s.close()
    log(actor(request), f"changed access for {new['name']}", uid=u["id"])
    return jresp(public(new))


async def a_user_secret(request):
    u = user_or_404(request)
    u["secret"] = clean_secret(u["role"], await body(request))
    u.pop("failed", None)
    u.pop("locked_until", None)
    revoke(u["id"])
    Store.save()
    log(actor(request), f"set a new {'PIN' if u['role'] == 'kid' else 'password'} for {u['name']}", uid=u["id"])
    return jresp({"ok": True})


async def a_user_signout(request):
    u = user_or_404(request)
    revoke(u["id"])
    u.pop("locked_until", None)
    u.pop("failed", None)
    Store.save()
    log(actor(request), f"signed {u['name']} out everywhere", uid=u["id"])
    return jresp({"ok": True})


async def a_user_del(request):
    u = user_or_404(request)
    revoke(u["id"])
    del Store.users()[u["id"]]
    Store.save()
    log(actor(request), f"removed {u['name']}", uid=u["id"])
    return jresp({"ok": True})


async def a_preview(request):
    """What this person sees, exactly as their screen gets it."""
    return jresp(resolve(user_or_404(request)))


async def a_dash_set(request):
    did = request.match_info.get("did")
    if did and did not in Store.d["dashboards"]:
        raise fail(404, "no such dashboard")
    d = clean_dashboard(await body(request), did)
    Store.d["dashboards"][d["id"]] = d
    Store.save()
    log(actor(request), f"saved dashboard {d['name']}")
    return jresp(d)


async def a_dash_preview(request):
    """What a person would see with an unsaved dashboard, before the owner saves or assigns it."""
    b = await body(request)
    u = Store.users().get(str(b.get("uid") or ""))
    if not u:
        raise fail(404, "no such person")
    d = b.get("dashboard") if isinstance(b.get("dashboard"), dict) else {}
    return jresp(resolve(u, clean_dashboard({**d, "name": d.get("name") or "Preview"}, "preview")))


async def a_dash_del(request):
    did = request.match_info["did"]
    d = Store.d["dashboards"].pop(did, None)
    if not d:
        raise fail(404, "no such dashboard")
    for u in Store.users().values():
        if u.get("dashboard") == did:
            u["dashboard"] = None
    Store.save()
    log(actor(request), f"removed dashboard {d['name']}")
    return jresp({"ok": True})


async def a_page(request):
    return web.Response(text=(CFG["here"] / "household.html").read_text(), content_type="text/html",
                        headers={"Cache-Control": "no-store, max-age=0"})


def add_admin_routes(r):
    r.add_get("/household", a_page)
    r.add_get("/api/household", a_get)
    r.add_post("/api/household/people", a_user_add)
    r.add_post("/api/household/people/{uid}", a_user_set)
    r.add_post("/api/household/people/{uid}/secret", a_user_secret)
    r.add_post("/api/household/people/{uid}/signout", a_user_signout)
    r.add_delete("/api/household/people/{uid}", a_user_del)
    r.add_get("/api/household/people/{uid}/preview", a_preview)
    r.add_post("/api/household/dashboards/preview", a_dash_preview)  # before {did}
    r.add_post("/api/household/dashboards", a_dash_set)
    r.add_post("/api/household/dashboards/{did}", a_dash_set)
    r.add_delete("/api/household/dashboards/{did}", a_dash_del)


def add_support_routes(r, wrap):
    """The same people management for support (the agent's support API, under /v1). `wrap` checks the owner's
    option and records who did it. Support gets no preview, no dashboards editor and no activity log."""
    r.add_get("/v1/household", wrap(s_get))
    r.add_post("/v1/household/people", wrap(a_user_add))
    r.add_post("/v1/household/people/{uid}", wrap(a_user_set))
    r.add_post("/v1/household/people/{uid}/secret", wrap(a_user_secret))
    r.add_post("/v1/household/people/{uid}/signout", wrap(a_user_signout))
    r.add_delete("/v1/household/people/{uid}", wrap(a_user_del))


# --------------------------------------------------------------- home app (LAN :8100, NetBird https :8443)
FAILS_BY_IP = {}


def throttle_ip(ip):
    now = time.time()
    xs = [t for t in FAILS_BY_IP.get(ip, []) if now - t < 600]
    FAILS_BY_IP[ip] = xs
    if len(xs) >= 20:
        raise fail(429, "Too many tries from this device. Wait a few minutes.")


@web.middleware
async def app_guard(request, handler):
    sock = request.transport.get_extra_info("sockname") if request.transport else None
    # The LAN port listens on every address of the add-on, so on the NetBird one too. NetBird's policy
    # already blocks it there; refuse it here as well (the NetBird side is https on APP_TLS_PORT).
    if sock and sock[1] == APP_PORT and sock[0] == CFG["link_ip"]() and not sock[0].startswith("127."):
        return web.Response(status=403, text="use the https address")
    if request.method not in ("GET", "HEAD") and request.headers.get(HEADER) != "domova":
        return jresp({"error": "missing header"}, status=403)
    try:
        resp = await handler(request)
    except web.HTTPException as e:
        if e.content_type != JSON:  # aiohttp's own 404/405: same JSON shape as ours
            return jresp({"error": e.reason}, status=e.status)
        raise
    resp.headers.setdefault("Cache-Control", "no-store")
    resp.headers["X-Frame-Options"] = "DENY"
    resp.headers["Referrer-Policy"] = "no-referrer"
    return resp


def session_user(request):
    tok = request.cookies.get(COOKIE)
    if not tok:
        raise fail(401, "sign in")
    key = hashlib.sha256(tok.encode()).hexdigest()
    s = Store.d["sessions"].get(key)
    u = Store.users().get(s["uid"]) if s else None
    if not s or s["exp"] < time.time() or not u or not active(u):
        if s:
            Store.d["sessions"].pop(key, None)
            Store.save()
        raise fail(401, "sign in")
    days = SESSION_DAYS[u["role"]]
    if s["exp"] - time.time() < (days - 1) * 86400:  # slide the expiry, at most one write a day
        s["exp"] = time.time() + days * 86400
        Store.save()
    return u, key


async def h_page(request):
    return web.Response(text=(CFG["here"] / "home.html").read_text(), content_type="text/html")


async def h_people(request):
    """The sign-in screen's name tiles. Names only, active people only."""
    return jresp([{"id": u["id"], "name": u["name"], "kind": "pin" if u["role"] == "kid" else "password"}
                  for u in sorted(Store.users().values(), key=lambda u: u["name"].lower()) if active(u)])


async def h_login(request):
    ip = request.remote or "?"
    throttle_ip(ip)
    b = await body(request)
    u = Store.users().get(str(b.get("id") or ""))
    secret = str(b.get("secret") or "")
    if not u or not active(u):
        FAILS_BY_IP.setdefault(ip, []).append(time.time())
        raise fail(401, "Not found. Ask a parent.")
    if u.get("locked_until", 0) > time.time():
        raise fail(429, f"Too many wrong tries. Try again in {int(u['locked_until'] - time.time()) // 60 + 1} min.")
    if not check_secret(u, secret):
        FAILS_BY_IP.setdefault(ip, []).append(time.time())
        u["failed"] = u.get("failed", 0) + 1
        if u["failed"] >= 5:
            u["locked_until"] = time.time() + min(3600, 60 * 2 ** (u["failed"] - 5))
            log(u["name"], "locked out after wrong tries", "refused", uid=u["id"])
        Store.save()
        raise fail(401, "Wrong PIN." if u["role"] == "kid" else "Wrong password.")
    u.pop("failed", None)
    u.pop("locked_until", None)
    tok = secrets.token_urlsafe(32)
    days = SESSION_DAYS[u["role"]]
    # drop this person's oldest sign-ins past 20 devices
    mine = sorted((k for k, s in Store.d["sessions"].items() if s["uid"] == u["id"]),
                  key=lambda k: Store.d["sessions"][k]["created"])
    for k in mine[:-19]:
        del Store.d["sessions"][k]
    Store.d["sessions"][hashlib.sha256(tok.encode()).hexdigest()] = {
        "uid": u["id"], "created": time.time(), "exp": time.time() + days * 86400,
        "agent": (request.headers.get("User-Agent") or "")[:120]}
    Store.save()
    log(u["name"], "signed in", uid=u["id"])
    resp = jresp({"name": u["name"], "role": u["role"]})
    resp.set_cookie(COOKIE, tok, max_age=days * 86400, httponly=True, samesite="Strict", secure=request.secure, path="/")
    return resp


async def h_logout(request):
    tok = request.cookies.get(COOKIE)
    if tok:
        Store.d["sessions"].pop(hashlib.sha256(tok.encode()).hexdigest(), None)
        Store.save()
    resp = jresp({"ok": True})
    resp.del_cookie(COOKIE, path="/")
    return resp


async def h_me(request):
    u, _ = session_user(request)
    return jresp({"name": u["name"], "role": u["role"], "connected": Live.connected})


async def h_dashboard(request):
    u, _ = session_user(request)
    return jresp(resolve(u))


async def h_events(request):
    """Live updates for what this person may see (server-sent events)."""
    u, key = session_user(request)
    d = resolve(u)
    shown = {c["entity_id"] for v in d["views"] for s in v["sections"] for c in s["cards"]}
    sub = Sub(u["id"], shown)
    Live.subs.add(sub)
    resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store",
                                       "X-Accel-Buffering": "no"})
    await resp.prepare(request)
    try:
        while True:
            try:
                item = await asyncio.wait_for(sub.q.get(), 25)
            except asyncio.TimeoutError:
                await resp.write(b": ping\n\n")
                if key not in Store.d["sessions"]:
                    break
                continue
            if item is None:
                await resp.write(b"event: reload\ndata: {}\n\n")
                break
            await resp.write(f"data: {json.dumps(item)}\n\n".encode())
    except (ConnectionResetError, asyncio.CancelledError):
        pass
    finally:
        Live.subs.discard(sub)
    return resp


RATE = {}


async def h_call(request):
    u, _ = session_user(request)
    now = time.time()
    xs = [t for t in RATE.get(u["id"], []) if now - t < 60]
    if len(xs) >= 120:
        raise fail(429, "Slow down a little.")
    RATE[u["id"]] = xs + [now]
    b = await body(request)
    eid, service, data = str(b.get("entity_id") or ""), str(b.get("service") or ""), b.get("data") or {}
    domain = eid.split(".", 1)[0]
    if not isinstance(data, dict) or service not in actions(u, eid):
        log(u["name"], f"{domain}.{service}", "refused", uid=u["id"], entity=eid)
        raise fail(403, "Not allowed.")
    allowed = FIELDS.get((domain, service), {})
    for k, v in data.items():
        if k not in allowed or not allowed[k](v):
            raise fail(400, f"{k}: not accepted here")
    try:
        async with HTTP.post(f"{CFG['sup']}/core/api/services/{domain}/{service}", json={"entity_id": eid, **data},
                             headers={"Authorization": f"Bearer {CFG['token']}"},
                             timeout=ClientTimeout(total=20)) as r:
            ok = r.status < 400
    except (ClientError, asyncio.TimeoutError):
        ok = False
    log(u["name"], f"{domain}.{service}", "ok" if ok else "failed", uid=u["id"], entity=eid)
    if not ok:
        raise fail(502, "Home Assistant didn't answer. Try again.")
    return jresp({"ok": True})


def make_app():
    app = web.Application(middlewares=[app_guard], client_max_size=64 * 1024)
    r = app.router
    r.add_get("/", h_page)
    r.add_get("/api/people", h_people)
    r.add_post("/api/login", h_login)
    r.add_post("/api/logout", h_logout)
    r.add_get("/api/me", h_me)
    r.add_get("/api/dashboard", h_dashboard)
    r.add_get("/api/events", h_events)
    r.add_post("/api/call", h_call)
    return app


class Server:
    runner = None
    lan = None
    tls = None
    tls_ip = None
    live = None

    @classmethod
    async def start(cls):
        global HTTP
        HTTP = ClientSession()
        cls.live = asyncio.create_task(Live.run())
        cls.runner = web.AppRunner(make_app(), access_log=None)
        await cls.runner.setup()
        cls.lan = web.TCPSite(cls.runner, "0.0.0.0", APP_PORT)
        await cls.lan.start()
        print(f"household app on :{APP_PORT}")

    @classmethod
    async def start_tls(cls, ip, ctx):
        """The same app over NetBird, with the phone certificate (https://<name>:8443; port 443 is routed by name)."""
        if not cls.runner:
            return
        await cls.stop_tls()
        try:
            cls.tls = web.TCPSite(cls.runner, ip, APP_TLS_PORT, ssl_context=ctx)
            await cls.tls.start()
            cls.tls_ip = ip
            print(f"household app https on {ip}:{APP_TLS_PORT}")
        except OSError as e:
            cls.tls = None
            print("household https could not start:", e)

    @classmethod
    async def stop_tls(cls):
        if cls.tls:
            await cls.tls.stop()
            cls.tls, cls.tls_ip = None, None

    @classmethod
    async def stop(cls):
        for s in list(Live.subs):
            s.close()
        if cls.live:
            cls.live.cancel()
        if cls.runner:
            await cls.runner.cleanup()
        if HTTP:
            await HTTP.close()
