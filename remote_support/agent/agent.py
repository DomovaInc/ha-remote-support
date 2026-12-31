#!/usr/bin/env python3
"""Remote Support agent (Home Assistant add-on).

Two listeners:
  * panel   0.0.0.0:8099, reached only through HA ingress (owner, HA admins):
            agreement, pause/resume, link status, audit log.
  * support <netbird ip>:8765, reached only over NetBird: a fixed allowlist of
            maintenance calls. Nothing here returns camera, alarm, notification,
            location or sensor values; there is no generic proxy to HA.

The supporter authenticates with the token inside the enrollment code. NetBird
connects only after the owner accepted the agreement and while support is not paused.
"""
import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import ssl
import tempfile
import time
from datetime import datetime
from urllib.parse import urlsplit
from pathlib import Path

from aiohttp import ClientError, ClientSession, ClientTimeout, web

import household
import dashboards

SUP = os.environ.get("RS_SUPERVISOR", "http://supervisor")
def _token():
    """SUPERVISOR_TOKEN from the environment, or from s6's saved container environment."""
    tok = os.environ.get("SUPERVISOR_TOKEN", "")
    if not tok:
        for f in ("/run/s6/container_environment/SUPERVISOR_TOKEN", "/var/run/s6/container_environment/SUPERVISOR_TOKEN"):
            try:
                tok = Path(f).read_text().strip()
                break
            except OSError:
                pass
    if not tok:
        print("WARNING: no SUPERVISOR_TOKEN - Home Assistant calls will fail")
    return tok


TOKEN = _token()
DATA = Path(os.environ.get("RS_DATA", "/data"))
HERE = Path(__file__).parent
OPTIONS = json.loads((DATA / "options.json").read_text())
STATE_FILE = DATA / "state.json"
AUDIT_FILE = DATA / "audit.log"
AGREEMENT_FILE = HERE / "agreement.md"
AGENT_VERSION = "0.8.0"
AGREEMENT_VERSION = "8"  # 2: Marketplace updates, 3: removing add-ons and integrations, 4: waiting mode, 5: phone access,
# 6: support manages household people, 8: Remote Support keeps itself up to date
IFACE = os.environ.get("RS_IFACE", "wt0")
SUPPORT_PORT = 8765
# Phone access: the owner's phones (NetBird app) reach Home Assistant through this add-on. A plain TCP
# relay on the NetBird address only, so Home Assistant's own HTTPS and login stay end to end.
PHONE = bool(OPTIONS.get("phone_access"))
HOUSEHOLD = bool(OPTIONS.get("household", True))  # the family's own sign-ins (household.py)
HA_HOST = os.environ.get("RS_HA_HOST", "homeassistant")
HA_PORT = int(os.environ.get("RS_HA_PORT", "8123"))
PHONE_PORT = int(os.environ.get("RS_PHONE_PORT", str(HA_PORT)))
# With a certificate from the provider (name like akta.home.domova.ca), phones use https://<name> on 443:
# this add-on ends TLS with that certificate and passes the bytes on to Home Assistant. The private key is
# made here and never leaves the box; the provider only gets a certificate request.
PHONE_TLS_PORT = int(os.environ.get("RS_PHONE_TLS_PORT", "443"))
PHONE_DIR = DATA / "phone"
FQDN_RE = re.compile(r"^(?=.{4,253}$)([a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}$")
PANEL_PORT = 8099
INGRESS_IPS = {"172.30.32.2", "127.0.0.1"}
JSON = "application/json"

# Entities in these domains are never named in any answer.
HIDDEN_DOMAINS = {
    "camera", "image", "alarm_control_panel", "alert", "device_tracker", "person",
    "notify", "persistent_notification", "lock", "calendar", "todo", "tts", "stt",
    "conversation", "assist_satellite", "event",
}
BLOCKED = {d.strip().lower() for d in OPTIONS.get("blocked_integrations", [])}
INSTALLABLE = set(OPTIONS.get("installable_addons", []))
SLUG_RE = re.compile(r"^[a-z0-9_]{2,64}$")
UPDATE_ENTITY_RE = re.compile(r"^update\.[a-z0-9_]{1,200}$")
ID_RE = re.compile(r"^[A-Za-z0-9_-]{4,64}$")


# --------------------------------------------------------------- helpers
def now():
    return datetime.now().astimezone().isoformat(timespec="seconds")


def jresp(data, status=200):
    return web.json_response(data, status=status)


def fail(status, msg):
    cls = {400: web.HTTPBadRequest, 401: web.HTTPUnauthorized, 403: web.HTTPForbidden,
           404: web.HTTPNotFound, 409: web.HTTPConflict, 429: web.HTTPTooManyRequests, 502: web.HTTPBadGateway}[status]
    return cls(text=json.dumps({"error": msg}), content_type=JSON)


def pick(d, *keys):
    return {k: d.get(k) for k in keys if k in d}


def parse_enrollment(code):
    """HARS1.<base64url json {m: management url, k: setup key, t: token, n: peer name}>"""
    code = (code or "").strip()
    if not code.startswith("HARS1."):
        return None
    try:
        raw = code[6:]
        d = json.loads(base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)))
        if all(d.get(k) for k in ("m", "k", "t")):
            return d
    except (ValueError, json.JSONDecodeError):
        pass
    return None


ENROLL = parse_enrollment(OPTIONS.get("enrollment_code"))


class State:
    def __init__(self):
        try:
            self.d = json.loads(STATE_FILE.read_text())
        except (OSError, json.JSONDecodeError):
            self.d = {}

    def save(self):
        tmp = STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(self.d, indent=1))
        tmp.replace(STATE_FILE)

    @property
    def agreed(self):
        return self.d.get("agreement", {}).get("version") == AGREEMENT_VERSION

    @property
    def paused(self):
        return bool(self.d.get("paused"))

    @property
    def enabled(self):
        return self.agreed and not self.paused and ENROLL is not None

    @property
    def waiting(self):
        """The owner accepted an earlier agreement and a newer one waits. The link stays up, but support
        only sees that it waits (and can remind the owner). Never for a box that never agreed, or paused."""
        return bool(self.d.get("agreement")) and not self.agreed and not self.paused and ENROLL is not None


STATE = State()
# A box that joined by asking (no code pasted) keeps the code its provider sent in its own state file.
if ENROLL is None:
    ENROLL = parse_enrollment(STATE.d.get("enrollment_code"))
# Where a new box asks to join. The add-on is Domova's; another provider sets support_portal.
DEFAULT_PORTAL = "https://support.domova.ca"
JOBS = {}
TASKS = set()


def bg(coro):
    t = asyncio.create_task(coro)
    TASKS.add(t)
    t.add_done_callback(TASKS.discard)
    return t


def audit(who, action, result="ok", **extra):
    rec = {"at": now(), "who": who, "action": action, "result": result, **extra}
    with AUDIT_FILE.open("a") as f:
        f.write(json.dumps(rec) + "\n")
    # keep the file small
    try:
        if AUDIT_FILE.stat().st_size > 2_000_000:
            lines = AUDIT_FILE.read_text().splitlines()[-5000:]
            AUDIT_FILE.write_text("\n".join(lines) + "\n")
    except OSError:
        pass


def read_audit(limit=300):
    try:
        lines = AUDIT_FILE.read_text().splitlines()[-limit:]
    except OSError:
        return []
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            pass
    return out


REDACT = [
    (re.compile(r"eyJ[\w-]{8,}\.[\w-]{8,}\.[\w-]{8,}"), "<jwt>"),
    (re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+"), "<email>"),
    (re.compile(r"(?i)\b(password|passwd|pwd|token|api[_-]?key|secret|psk|auth)(\"?'?\s*[:=]\s*)[^\s,;\"'}]+"),
     r"\1\2<hidden>"),
    (re.compile(r"\b[A-Za-z0-9_\-+/]{40,}={0,2}"), "<long-value>"),
]


def redact(text):
    for rx, rep in REDACT:
        text = rx.sub(rep, text)
    return text


# --------------------------------------------------------------- HA clients
class HA:
    http: ClientSession = None

    @classmethod
    async def sup(cls, method, path, body=None, timeout=120):
        try:
            async with cls.http.request(method, SUP + path, json=body, timeout=ClientTimeout(total=timeout),
                                        headers={"Authorization": f"Bearer {TOKEN}"}) as r:
                raw = await r.text()
        except (asyncio.TimeoutError, ClientError) as e:
            raise fail(502, f"supervisor {path}: {e.__class__.__name__}")
        try:
            data = json.loads(raw) if raw else {}
        except json.JSONDecodeError:
            raise fail(502, f"supervisor {path}: {r.status} {raw[:200]}")
        if r.status >= 400 or (isinstance(data, dict) and data.get("result") == "error"):
            msg = data.get("message") if isinstance(data, dict) else str(data)
            raise fail(502, f"supervisor {path}: {msg or r.status}")
        return data.get("data", data) if isinstance(data, dict) else data

    @classmethod
    async def sup_text(cls, path, lines):
        # Supervisor reads ?lines=N (newest N journal lines); a Range header is for cursors.
        headers = {"Authorization": f"Bearer {TOKEN}", "Accept": "text/plain"}
        async with cls.http.get(SUP + path, headers=headers, params={"lines": str(lines)},
                                timeout=ClientTimeout(total=60)) as r:
            if r.status >= 400:
                raise fail(502, f"supervisor {path}: {r.status}")
            # The log is streamed: read(n) returns only the first chunk, so read to the end.
            buf = bytearray()
            async for chunk in r.content.iter_chunked(65536):
                buf += chunk
                if len(buf) > 5_000_000:
                    del buf[:-5_000_000]
            raw = bytes(buf)
        text = raw.decode("utf-8", "replace").splitlines()[-lines:]
        return redact("\n".join(text))

    @classmethod
    async def core(cls, method, path, body=None, timeout=60):
        try:
            async with cls.http.request(method, SUP + "/core/api" + path, json=body,
                                        timeout=ClientTimeout(total=timeout),
                                        headers={"Authorization": f"Bearer {TOKEN}"}) as r:
                data = await r.json(content_type=None) if r.content_type == JSON else await r.text()
                if r.status >= 400:
                    # Home Assistant puts the reason in "message"; pass that on as plain text.
                    msg = data.get("message") if isinstance(data, dict) and data.get("message") else data
                    raise fail(502, f"Home Assistant refused ({r.status}): {msg}")
                return data
        except (asyncio.TimeoutError, ClientError) as e:
            raise fail(502, f"core {path}: {e.__class__.__name__}")

    @classmethod
    async def ws(cls, msg_type, **kw):
        async with cls.http.ws_connect(SUP.replace("http", "ws") + "/core/websocket",
                                       timeout=30, max_msg_size=64 * 1024 * 1024) as ws:
            await ws.receive_json(timeout=30)
            await ws.send_json({"type": "auth", "access_token": TOKEN})
            r = await ws.receive_json(timeout=30)
            if r.get("type") != "auth_ok":
                raise fail(502, "core websocket auth failed")
            await ws.send_json({"id": 1, "type": msg_type, **kw})
            while True:
                r = await ws.receive_json(timeout=60)
                if r.get("id") == 1:
                    if not r.get("success"):
                        raise fail(502, f"core {msg_type}: {r.get('error')}")
                    return r.get("result")

    @classmethod
    async def notify(cls, message, notification_id=None, title="Remote support"):
        """Tell the owner in HA. Retries, because Core may be restarting after an update.
        A fixed notification_id replaces the earlier one with that id instead of adding another."""
        body = {"title": title, "message": message,
                "notification_id": notification_id or f"remote_support_{int(time.time())}"}
        for _ in range(20):
            try:
                await cls.core("POST", "/services/persistent_notification/create", body, timeout=15)
                return
            except Exception:
                await asyncio.sleep(15)


AGREEMENT_NOTE = "remote_support_agreement"  # one notification while the agreement waits, gone once accepted


async def tell_agreement_waiting(reminder=False):
    first = not STATE.d.get("agreement")
    msg = ("Remote Support is installed. To let your support provider look after this box, open "
           "**Remote Support** in the sidebar, read the support agreement and click Accept." if first else
           "The remote support agreement was updated. Support is paused until you read and accept it: open "
           "**Remote Support** in the sidebar (or Settings → Add-ons → Remote Support → Open Web UI).")
    if reminder:
        msg = "Your support provider is waiting for you. " + msg
    await HA.notify(msg, AGREEMENT_NOTE, "Remote Support: agreement waiting")


async def agreement_accepted():
    bg(keep_auto_update())
    try:
        await HA.core("POST", "/services/persistent_notification/dismiss", {"notification_id": AGREEMENT_NOTE},
                      timeout=15)
    except web.HTTPException:
        pass


# --------------------------------------------------------------- NetBird link
# NetBird server names that moved. A box enrolled under an old name follows the move when it starts
# this version, so the owner only clicks Update. (RS_MOVED_SERVERS adds entries, for tests.)
MOVED_SERVERS = {"netbird.aktasolutions.com": "network.domova.ca"}
MOVED_SERVERS.update(json.loads(os.environ.get("RS_MOVED_SERVERS") or "{}"))
SERVER_RE = re.compile(r"^https://[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+(:\d{1,5})?/?$")


def management_url():
    """The NetBird server to use: a later move from support, else the enrollment code's, renamed if it moved."""
    url = STATE.d.get("management_url") or ENROLL["m"]
    host = urlsplit(url).hostname or ""
    if host in MOVED_SERVERS:
        url = url.replace(host, MOVED_SERVERS[host], 1)
    return url


class Link:
    ip = None
    support_site = None
    phone_server = None
    phone_ip = None
    tls_server = None
    family = None  # <name>-family.<domain> when the certificate covers it: the household app on port 443
    tls_ip = None
    ha_ssl = False
    link_ip = None
    lock = asyncio.Lock()

    @staticmethod
    async def run(*args, env=None, timeout=90):
        p = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT,
            env={**os.environ, **(env or {})})
        try:
            out, _ = await asyncio.wait_for(p.communicate(), timeout)
        except asyncio.TimeoutError:
            p.kill()
            return 124, "timeout"
        return p.returncode, out.decode("utf-8", "replace")

    @classmethod
    async def status(cls):
        rc, out = await cls.run("netbird", "status", "--json", timeout=15)
        if rc != 0:
            return {"connected": False, "detail": out.strip()[-300:]}
        try:
            s = json.loads(out)
        except json.JSONDecodeError:
            return {"connected": False, "detail": out.strip()[-300:]}
        return {
            "connected": bool(s.get("management", {}).get("connected")),
            "ip": (s.get("netbirdIp") or "").split("/")[0],
            "name": s.get("fqdn"),
            "management": s.get("management", {}).get("url"),
        }

    @classmethod
    async def iface_ip(cls):
        rc, out = await cls.run("ip", "-4", "-o", "addr", "show", "dev", IFACE, timeout=5)
        m = re.search(r"inet (\d+\.\d+\.\d+\.\d+)/", out) if rc == 0 else None
        return m.group(1) if m else None

    @staticmethod
    def wanted():
        """The link is up for support (agreed, or a newer agreement waiting) or for the owner's phones."""
        return STATE.enabled or STATE.waiting or (PHONE and ENROLL is not None)

    @classmethod
    async def apply(cls, app):
        """Bring the link and its listeners up or down to match the owner's choices."""
        async with cls.lock:
            if not cls.wanted():
                await cls.stop_site()
                await cls.stop_phone()
                await cls.stop_tls()
                await cls.run("netbird", "down", timeout=30)
                return
            target = management_url()
            now_url = (await cls.status()).get("management") or ""
            if now_url and urlsplit(now_url).hostname != urlsplit(target).hostname:
                # the client keeps the server it enrolled with; take it down to switch
                await cls.run("netbird", "down", timeout=30)
                print(f"NetBird server: {urlsplit(now_url).hostname} -> {urlsplit(target).hostname}")
            env = {"NB_SETUP_KEY": ENROLL["k"]}
            args = ["netbird", "up", "--management-url", target, "--disable-dns"]
            if ENROLL.get("n"):
                args += ["--hostname", ENROLL["n"]]
            rc, out = await cls.run(*args, env=env)
            if rc != 0:
                print("netbird up failed:", out.strip()[-500:])
            for _ in range(60):
                ip = await cls.iface_ip()
                if ip:
                    break
                await asyncio.sleep(2)
            else:
                print("no address on", IFACE)
                return
            # support: only while agreed (or waiting); a pause closes it even when phones keep the link
            if STATE.enabled or STATE.waiting:
                if not (cls.support_site and cls.ip == ip):
                    await cls.stop_site()
                    runner = web.AppRunner(make_support_app(), access_log=None)
                    await runner.setup()
                    site = web.TCPSite(runner, ip, SUPPORT_PORT)
                    await site.start()
                    cls.support_site, cls.ip = runner, ip
                    print(f"support API on {ip}:{SUPPORT_PORT}")
            else:
                await cls.stop_site()
            if PHONE:
                if not (cls.phone_server and cls.phone_ip == ip):
                    await cls.stop_phone()
                    try:
                        cls.phone_server = await asyncio.start_server(relay_to_ha, ip, PHONE_PORT)
                        cls.phone_ip = ip
                        print(f"phone access on {ip}:{PHONE_PORT} -> {HA_HOST}:{HA_PORT}")
                    except OSError as e:
                        print("phone access could not start:", e)
                await cls.start_tls(ip)
            cls.link_ip = ip

    @classmethod
    async def start_tls(cls, ip, restart=False):
        """https://<name> for phones, once the provider has delivered a certificate."""
        cert, key = PHONE_DIR / "cert.pem", PHONE_DIR / "key.pem"
        if not (PHONE and cert.exists() and key.exists()):
            return
        if cls.tls_server and cls.tls_ip == ip and not restart:
            return
        await cls.stop_tls()
        await cls.refresh_ha_ssl()
        try:
            ctx = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
            ctx.minimum_version = ssl.TLSVersion.TLSv1_2
            ctx.load_cert_chain(cert, key)
            names = cert_info(cert)["names"]
            cls.family = family_name() if family_name() in names else None
            ctx.sni_callback = remember_sni
            cls.tls_server = await asyncio.get_running_loop().create_server(ByName, ip, PHONE_TLS_PORT, ssl=ctx)
            cls.tls_ip = ip
            if HOUSEHOLD:
                await household.Server.start_tls(ip, ctx)
            asyncio.create_task(external_url_if_empty())
            print(f"phone https on {ip}:{PHONE_TLS_PORT} ({phone_name()}) -> {HA_HOST}:{HA_PORT}"
                  f"{f'; {cls.family} -> household app' if cls.family else ''}"
                  f"{' (TLS)' if cls.ha_ssl else ''}")
        except (OSError, ssl.SSLError) as e:
            print("phone https could not start:", e)

    @classmethod
    async def refresh_ha_ssl(cls):
        """Whether Home Assistant itself speaks HTTPS; the owner may turn it on or off at any time."""
        try:
            core = await HA.sup("GET", "/core/info", timeout=15)
        except web.HTTPException:
            return False
        was, cls.ha_ssl = cls.ha_ssl, bool(core.get("ssl"))
        if was != cls.ha_ssl:
            print(f"Home Assistant HTTPS is now {'on' if cls.ha_ssl else 'off'}")
        return was != cls.ha_ssl

    @classmethod
    async def stop_tls(cls):
        if cls.tls_server:
            cls.tls_server.close()
            cls.tls_server, cls.tls_ip = None, None
        await household.Server.stop_tls()

    @classmethod
    async def stop_site(cls):
        if cls.support_site:
            await cls.support_site.cleanup()
            cls.support_site, cls.ip = None, None

    @classmethod
    async def stop_phone(cls):
        if cls.phone_server:
            cls.phone_server.close()
            cls.phone_server, cls.phone_ip = None, None

    @classmethod
    async def watch(cls, app):
        """Re-bind if the NetBird address changes or the interface comes back."""
        while True:
            await asyncio.sleep(60)
            if cls.wanted() and (await cls.iface_ip()) != cls.link_ip:
                await cls.apply(app)
            if cls.tls_server:
                await cls.refresh_ha_ssl()


def remember_sni(ssl_obj, server_name, ctx):
    """TLS handshake: keep the name the browser asked for, so the connection can be routed by it."""
    ssl_obj.sni = (server_name or "").lower()


class ByName(asyncio.Protocol):
    """Port 443 over NetBird: https://<name>-family.<domain> is the household app, every other name is
    relayed to Home Assistant. Decided once per connection, after the handshake, by the name asked for;
    the two are different sites, so a browser never mixes their connections or their cookies."""

    def connection_made(self, transport):
        sni = getattr(transport.get_extra_info("ssl_object"), "sni", "")
        runner = household.Server.runner if HOUSEHOLD else None
        if Link.family and sni == Link.family and runner:
            inner = runner.server()
        else:
            inner = asyncio.StreamReaderProtocol(asyncio.StreamReader(), relay_to_ha_tls)
        transport.set_protocol(inner)
        inner.connection_made(transport)


async def relay_to_ha_tls(reader, writer):
    up = await connect_ha(Link.ha_ssl)
    if up is None and await Link.refresh_ha_ssl():
        up = await connect_ha(Link.ha_ssl)  # Home Assistant's HTTPS was just turned on or off
    if up is None:
        writer.close()
        return
    await pipe_both(reader, writer, *up)


def _upstream_ctx():
    # Home Assistant's own certificate is for its public name, not the internal host; the hop stays
    # inside the box (add-on network to Core), so it is encrypted but not name-checked.
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


async def connect_ha(upstream_tls):
    try:
        return await asyncio.wait_for(asyncio.open_connection(
            HA_HOST, HA_PORT, ssl=_upstream_ctx() if upstream_tls else None), 10)
    except (OSError, asyncio.TimeoutError, ssl.SSLError):
        return None


async def relay_to_ha(reader, writer, upstream_tls=False):
    """One phone connection: bytes both ways to Home Assistant, nothing read or kept."""
    up = await connect_ha(upstream_tls)
    if up is None:
        writer.close()
        return
    await pipe_both(reader, writer, *up)


async def pipe_both(reader, writer, up_r, up_w):
    async def pipe(src, dst):
        try:
            while data := await src.read(65536):
                dst.write(data)
                await dst.drain()
        except (OSError, asyncio.IncompleteReadError):
            pass
        finally:
            try:
                dst.close()
            except OSError:
                pass

    await asyncio.gather(pipe(reader, up_w), pipe(up_r, writer))


# --------------------------------------------------------------- phone certificate
def phone_name():
    f = PHONE_DIR / "name"
    return f.read_text().strip() if f.exists() else None


def cert_info(path):
    """Names and expiry of a PEM certificate (first one in the file)."""
    d = ssl._ssl._test_decode_cert(str(path))
    names = [v for k, v in d.get("subjectAltName", ()) if k == "DNS"]
    return {"names": names, "expires": datetime.fromtimestamp(ssl.cert_time_to_seconds(d["notAfter"])).astimezone()
            .isoformat(timespec="seconds")}


def family_name():
    """<name>-family.<domain>: the household app's own address, next to Home Assistant's."""
    n = phone_name()
    return f"{n.split('.', 1)[0]}-family.{n.split('.', 1)[1]}" if n and "." in n else None


def family_url():
    return f"https://{Link.family}" if PHONE and Link.tls_server and Link.family and HOUSEHOLD else None


def phone_url():
    """https://<name> while phone https is serving, else None."""
    return f"https://{phone_name()}" if PHONE and Link.tls_server and phone_name() else None


def phone_status():
    cert = PHONE_DIR / "cert.pem"
    out = {"on": PHONE, "name": phone_name(), "https": Link.tls_server is not None, "expires": None,
           "family": Link.family if Link.tls_server else None}
    if cert.exists():
        try:
            out["expires"] = cert_info(cert)["expires"]
        except (ssl.SSLError, OSError, ValueError, KeyError):
            pass
    return out


async def ha_external_url():
    try:
        return ((await HA.ws("get_config")) or {}).get("external_url")
    except Exception:
        return None


async def external_url_if_empty():
    """Home Assistant's External URL is what its apps and notification links use away from home.
    Fill it with the phone address when the owner left it empty; never replace one they set."""
    url = phone_url()
    if not url or await ha_external_url():
        return
    try:
        await HA.ws("config/core/update", external_url=url)
        audit("remote support", f"set Home Assistant's external address to {url} (it was empty)")
        await HA.notify(f"Home Assistant's external address is now {url}, the address your phones use "
                        "through Remote Support. You can change it in Settings → System → Network.",
                        notification_id="remote_support_external_url")
    except Exception as e:
        print("could not set the external address:", e)


async def p_external(request):
    """The owner asks to use the phone address as Home Assistant's External URL (replacing theirs)."""
    url = phone_url()
    if not url:
        raise fail(409, "the phone address is not ready yet")
    await HA.ws("config/core/update", external_url=url)
    audit(owner(request), f"set Home Assistant's external address to {url}")
    return jresp({"ok": True, "external_url": url})


async def openssl(*args, data=None):
    p = await asyncio.create_subprocess_exec("openssl", *args, stdin=asyncio.subprocess.PIPE,
                                             stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    out, err = await asyncio.wait_for(p.communicate(data), 60)
    if p.returncode != 0:
        raise fail(502, f"openssl {args[0]}: {err.decode('utf-8', 'replace').strip()[-200:]}")
    return out


async def h_phone_csr(request):
    """A new private key (kept here) and a certificate request for the provider to sign."""
    if not PHONE:
        raise fail(409, "the owner turned Phone access off")
    b = await body_of(request)
    name = str(b.get("name", "")).strip().lower()
    if not FQDN_RE.match(name):
        raise fail(400, "name must be a host name like home.example.com")
    extra = [str(x).strip().lower() for x in (b.get("names") or [])][:3]
    if any(not FQDN_RE.match(x) for x in extra):
        raise fail(400, "names must be host names like home.example.com")
    names = [name] + [x for x in dict.fromkeys(extra) if x != name]
    PHONE_DIR.mkdir(mode=0o700, exist_ok=True)
    key = PHONE_DIR / "key.next"
    await openssl("genpkey", "-algorithm", "EC", "-pkeyopt", "ec_paramgen_curve:P-256", "-out", str(key))
    os.chmod(key, 0o600)
    (PHONE_DIR / "name.next").write_text(name)
    csr = await openssl("req", "-new", "-key", str(key), "-subj", f"/CN={name}",
                        "-addext", "subjectAltName=" + ",".join(f"DNS:{x}" for x in names))
    return jresp({"name": name, "names": names, "csr": csr.decode()})


async def h_phone_cert(request):
    """The signed certificate (full chain) for the last request; it must match the key made for it."""
    chain = str((await body_of(request)).get("cert", ""))
    key, name_f = PHONE_DIR / "key.next", PHONE_DIR / "name.next"
    if not (key.exists() and name_f.exists()):
        raise fail(409, "no certificate request is waiting")
    if not chain.startswith("-----BEGIN CERTIFICATE-----") or len(chain) > 50000:
        raise fail(400, "cert must be a PEM certificate chain")
    with tempfile.NamedTemporaryFile("w", dir=PHONE_DIR, suffix=".pem", delete=False) as f:
        f.write(chain)
        tmp = Path(f.name)
    try:
        cert_pub = await openssl("x509", "-noout", "-pubkey", "-in", str(tmp))
        key_pub = await openssl("pkey", "-pubout", "-in", str(key))
        if cert_pub.strip() != key_pub.strip():
            raise fail(400, "the certificate does not match the key made for it")
        info = cert_info(tmp)
        name = name_f.read_text().strip()
        if name not in info["names"]:
            raise fail(400, f"the certificate is not for {name}")
        os.replace(key, PHONE_DIR / "key.pem")
        os.replace(tmp, PHONE_DIR / "cert.pem")
        os.replace(name_f, PHONE_DIR / "name")
    finally:
        tmp.unlink(missing_ok=True)
    if Link.link_ip:
        await Link.start_tls(Link.link_ip, restart=True)
    return jresp({**phone_status(), "names": info["names"]})


# --------------------------------------------------------------- support API
def who(request):
    return f"support@{request.remote}"


def need(perm):
    if not OPTIONS.get(f"allow_{perm}", False):
        raise fail(403, f"the owner turned off '{perm}' in the add-on options")


STAFF_RE = re.compile(r"^[\w.@+-]{1,80}$")


def household_support(handler):
    """Support's side of the household app: the owner's option, the staff name in the log, a notification."""
    async def h(request):
        need("household")
        if not HOUSEHOLD:
            raise fail(403, "the household app is turned off on this box")
        staff = request.headers.get("X-Support-Staff", "")
        request["hh_actor"] = f"support ({staff})" if STAFF_RE.match(staff) else "support"
        resp = await handler(request)
        if request.method != "GET":
            last = household.read_log(1)
            if last:
                bg(HA.notify(f"Household: {last[0]['who']} {last[0]['action']}."))
        return resp
    return h


def dashboards_support(handler):
    """Support's side of the dashboards editor: the owner's option, the staff name in the activity log."""
    async def h(request):
        need("dashboards")
        staff = request.headers.get("X-Support-Staff", "")
        request["dash_actor"] = f"support ({staff})" if STAFF_RE.match(staff) else "support"
        return await handler(request)
    return h


def check_integration(domain):
    if (domain or "").lower() in BLOCKED:
        raise fail(403, f"integration '{domain}' is blocked on this box")


async def body_of(request):
    if not request.body_exists:
        return {}
    try:
        b = await request.json()
    except json.JSONDecodeError:
        raise fail(400, "body must be JSON")
    if not isinstance(b, dict):
        raise fail(400, "body must be a JSON object")
    return b


WAITING_PATHS = {"/v1/hello", "/v1/hello/remind"}  # all support may do while the owner has not accepted


@web.middleware
async def support_auth(request, handler):
    if not (STATE.enabled or STATE.waiting):
        return jresp({"error": "support is paused or not agreed on this box"}, 403)
    auth = request.headers.get("Authorization", "")
    given = auth[7:].strip() if auth[:7].lower() == "bearer " else ""
    if not hmac.compare_digest(hashlib.sha256(given.encode()).digest(),
                               hashlib.sha256(ENROLL["t"].encode()).digest()):
        audit(who(request), f"{request.method} {request.path}", "bad token")
        await asyncio.sleep(1)
        return jresp({"error": "bad token"}, 401)
    pu = request.headers.get("X-Portal-URL", "")  # where the owner's "Add a phone" asks for a code
    if pu != STATE.d.get("portal_url") and PORTAL_URL_RE.match(pu):
        STATE.d["portal_url"] = pu
        STATE.save()
    if not STATE.enabled and request.path not in WAITING_PATHS:
        return jresp({"error": "waiting for the owner to accept the updated agreement",
                      "waiting_for_agreement": True}, 403)
    try:
        resp = await handler(request)
        result = "ok"
    except web.HTTPException as e:
        resp, result = e, f"{e.status}"
    except Exception as e:  # noqa: BLE001 - a broken call must not leak a stack trace
        resp, result = fail(502, f"{e.__class__.__name__}: {e}"), "502"
    audit(who(request), f"{request.method} {request.path}", result)
    if isinstance(resp, web.HTTPException):
        raise resp
    return resp


def start_job(request, action, coro, tell_owner=True, target=None):
    jid = secrets.token_hex(5)
    job = {"id": jid, "action": action, "state": "running", "started": now(), "target": target}
    JOBS[jid] = job
    if len(JOBS) > 200:
        for k in list(JOBS)[:50]:
            JOBS.pop(k, None)
    actor = who(request)

    async def runner():
        try:
            job["result"] = await coro
            job["state"] = "done"
        except web.HTTPException as e:
            job.update(state="failed", error=json.loads(e.text).get("error", e.text))
        except Exception as e:  # noqa: BLE001 - reported to the supporter
            job.update(state="failed", error=str(e))
        job["finished"] = now()
        audit(actor, action, job["state"], job=jid, error=job.get("error"))
        if tell_owner:
            await HA.notify(f"Support: {action} - {job['state']}" +
                            (f" ({job['error']})" if job.get("error") else ""))

    bg(runner())
    return jresp(job, 202)


def _cpu_times():
    with open("/proc/stat") as f:
        v = [int(x) for x in f.readline().split()[1:]]
    idle = v[3] + (v[4] if len(v) > 4 else 0)
    return sum(v), idle


async def box_load():
    """Whole-box CPU and memory. /proc/stat and /proc/meminfo are not per container, so the add-on
    sees the host. CPU is measured over half a second."""
    try:
        t1, i1 = _cpu_times()
        await asyncio.sleep(0.5)
        t2, i2 = _cpu_times()
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, v = line.split(":", 1)
                mem[k] = int(v.split()[0]) * 1024
        total, avail = mem.get("MemTotal", 0), mem.get("MemAvailable", 0)
        return {"cpu_percent": round(100 * (1 - (i2 - i1) / max(1, t2 - t1)), 1), "cores": os.cpu_count(),
                "load": [round(x, 2) for x in os.getloadavg()],
                "mem_total": total, "mem_used": total - avail}
    except (OSError, ValueError) as e:
        return {"error": str(e)}


async def h_status(request):
    core, osinfo, supv, host, res, info = await asyncio.gather(
        HA.sup("GET", "/core/info"), HA.sup("GET", "/os/info"), HA.sup("GET", "/supervisor/info"),
        HA.sup("GET", "/host/info"), HA.sup("GET", "/resolution/info"), HA.sup("GET", "/info"),
        return_exceptions=True)

    def ok(x):
        return x if isinstance(x, dict) else {"error": str(getattr(x, "text", x))}

    core, osinfo, supv, host, res, info = map(ok, (core, osinfo, supv, host, res, info))
    return jresp({
        "agent": AGENT_VERSION,
        "core": pick(core, "version", "version_latest", "update_available", "boot", "machine", "error"),
        "os": pick(osinfo, "version", "version_latest", "update_available", "board", "boot", "error"),
        "supervisor": pick(supv, "version", "version_latest", "update_available", "channel", "healthy",
                           "supported", "error"),
        "host": pick(host, "hostname", "operating_system", "kernel", "disk_total", "disk_used", "disk_free",
                     "error"),
        "machine": info.get("machine"),
        "resolution": pick(res, "unsupported", "unhealthy", "issues", "suggestions", "error"),
        "permissions": {p: bool(OPTIONS.get(f"allow_{p}")) for p in
                        ("updates", "integration_setup", "logs", "restart", "marketplace", "household", "dashboards",
                         "self_update")},
        "installable_addons": sorted(INSTALLABLE),
        "blocked_integrations": sorted(BLOCKED),
        "management_url": management_url(),
        "load": await box_load(),
        "phone": phone_status(),
        "remote_support": await self_version(),
    })


def update_kind(platform, device_class, eid):
    """system / app updates come from Supervisor directly; entities only add firmware and other software."""
    if platform == "hassio" or eid.startswith(("update.home_assistant_", "update.hassos_")):
        return None  # OS, Core, Supervisor and add-ons: listed from Supervisor instead
    if device_class == "firmware":
        return "firmware"
    return "other"


async def h_updates(request):
    avail, addons, states, core, osinfo, supv = await asyncio.gather(
        HA.sup("GET", "/available_updates"), HA.sup("GET", "/addons"), HA.core("GET", "/states"),
        HA.sup("GET", "/core/info"), HA.sup("GET", "/os/info"), HA.sup("GET", "/supervisor/info"))
    try:
        registry = {e["entity_id"]: e for e in await HA.ws("config/entity_registry/list")
                    if e.get("entity_id", "").startswith("update.")}
    except web.HTTPException:
        registry = {}
    entities = []
    for s in states:
        eid = s.get("entity_id", "")
        if not eid.startswith("update.") or s.get("state") == "unavailable":
            continue
        a = s.get("attributes", {})
        reg = registry.get(eid, {})
        kind = update_kind(reg.get("platform"), a.get("device_class") or reg.get("device_class")
                           or reg.get("original_device_class"), eid)
        if not kind:
            continue
        entities.append({"entity_id": eid, "title": a.get("title") or a.get("friendly_name"),
                         "kind": kind, "platform": reg.get("platform"),
                         "installed": a.get("installed_version"), "latest": a.get("latest_version"),
                         "update_available": s.get("state") == "on", "in_progress": a.get("in_progress"),
                         "release_url": a.get("release_url")})
    return jresp({
        "available": avail.get("available_updates", avail),
        "system": {
            "core": pick(core, "version", "version_latest", "update_available"),
            "os": pick(osinfo, "version", "version_latest", "update_available", "board"),
            "supervisor": pick(supv, "version", "version_latest", "update_available", "channel"),
        },
        "addons": [pick(a, "name", "slug", "version", "version_latest", "update_available", "state",
                        "repository") for a in addons.get("addons", [])],
        "entities": sorted(entities, key=lambda e: (not e["update_available"], e["title"] or e["entity_id"])),
    })


async def h_refresh(request):
    need("updates")
    await HA.sup("POST", "/refresh_updates", timeout=300)
    return jresp({"ok": True})


async def h_update(request):
    need("updates")
    target = request.match_info["target"]
    b = await body_of(request)
    backup = bool(b.get("backup", True))
    if target == "core":
        return start_job(request, "update Home Assistant Core",
                         HA.sup("POST", "/core/update", {"backup": backup}, timeout=3600), target="core")
    if target == "os":
        return start_job(request, "update Home Assistant OS", HA.sup("POST", "/os/update", {}, timeout=3600), target="os")
    if target == "supervisor":
        return start_job(request, "update Supervisor", HA.sup("POST", "/supervisor/update", {}, timeout=1800),
                         target="supervisor")
    raise fail(404, "unknown target")


async def h_update_addon(request):
    need("updates")
    slug = request.match_info["slug"]
    if not SLUG_RE.match(slug):
        raise fail(400, "bad slug")
    if slug.endswith("remote_support"):
        raise fail(403, "Remote Support updates itself: use update/self")
    b = await body_of(request)
    return start_job(request, f"update add-on {slug}",
                     HA.sup("POST", f"/store/addons/{slug}/update", {"backup": bool(b.get("backup", True))},
                            timeout=3600), target=f"addon:{slug}")


# Community items (Home Assistant's Marketplace, formerly HACS). The Marketplace wants its first-run
# warning accepted by the user who installs; this add-on reaches Core as the Supervisor user.
MARKETPLACE_PLATFORMS = {"marketplace", "hacs"}


async def install_entity(eid, data, marketplace):
    if marketplace:
        info = await HA.ws("marketplace/info")
        if not (info or {}).get("warning_accepted"):
            await HA.ws("marketplace/warning/accept")
            audit("agreement", "accepted the Marketplace warning for support", "ok")
    return await HA.core("POST", "/services/update/install", data, timeout=3600)


async def h_update_entity(request):
    need("updates")
    eid = request.match_info["entity_id"]
    if not UPDATE_ENTITY_RE.match(eid):
        raise fail(400, "only update.* entities")
    try:
        platform = ((await HA.ws("config/entity_registry/get", entity_id=eid)) or {}).get("platform")
    except web.HTTPException:
        platform = None
    marketplace = platform in MARKETPLACE_PLATFORMS
    if marketplace and not OPTIONS.get("allow_marketplace", False):
        raise fail(403, "this is a Marketplace (community) item; the owner turned off "
                        "'Allow Marketplace updates' in the add-on options")
    b = await body_of(request)
    data = {"entity_id": eid}
    if "backup" in b:
        data["backup"] = bool(b["backup"])
    return start_job(request, f"install {eid}", install_entity(eid, data, marketplace),
                     target=f"entity:{eid}")


async def h_backups(request):
    d = await HA.sup("GET", "/backups")
    return jresp([pick(x, "slug", "name", "date", "type", "size", "protected") for x in d.get("backups", [])])


async def h_backup_new(request):
    need("updates")
    b = await body_of(request)
    name = str(b.get("name") or f"remote-support {time.strftime('%Y-%m-%d %H:%M')}")[:80]
    return start_job(request, "full backup", HA.sup("POST", "/backups/new/full", {"name": name}, timeout=3600),
                     target="backup")


LOG_SOURCES = {"core": "/core/logs", "supervisor": "/supervisor/logs", "host": "/host/logs"}


async def h_logs(request):
    need("logs")
    src = request.match_info["source"]
    try:
        lines = max(10, min(2000, int(request.query.get("lines", 300))))
    except ValueError:
        lines = 300
    if src.startswith("addon:"):
        slug = src[6:]
        if not SLUG_RE.match(slug):
            raise fail(400, "bad slug")
        path = f"/addons/{slug}/logs"
    elif src in LOG_SOURCES:
        path = LOG_SOURCES[src]
    else:
        raise fail(404, "sources: core, supervisor, host, addon:<slug>")
    return web.Response(text=await HA.sup_text(path, lines), content_type="text/plain")


# Live progress for running jobs: Supervisor's own job tree (stage, percent) for system, app and
# backup work; the update entity's update_percentage for firmware and other entity updates.
STEP_NAMES = {
    "backup_manager_full_backup": "Taking a backup", "backup_manager_partial_backup": "Taking a backup",
    "backup_manager_create_backup": "Taking a backup", "docker_interface_install": "Downloading",
    "home_assistant_core_update": "Updating Core", "home_assistant_core_start": "Starting Core",
    "home_assistant_core_restart": "Restarting Core", "home_assistant_core_stop": "Stopping Core",
    "os_manager_update": "Updating the OS", "supervisor_update": "Updating Supervisor",
}


def _sup_job_matches(target, j):
    name, ref = j.get("name") or "", j.get("reference")
    if target == "core":
        return name.startswith("home_assistant_core_update")
    if target == "os":
        return name.startswith("os_manager_update")
    if target == "supervisor":
        return name.startswith("supervisor_update")
    if target == "backup":
        return name.startswith("backup_manager_") and "backup" in name
    if target.startswith("addon:"):
        return "addon" in name and ref == target[6:]
    return False


def _step(j):
    name = j.get("name") or ""
    label = STEP_NAMES.get(name) or name.replace("_", " ").capitalize()
    stage = j.get("stage")
    return f"{label} ({str(stage).replace('_', ' ')})" if stage else label


async def live_progress(jobs):
    running = [j for j in jobs if j["state"] == "running" and j.get("target")]
    if not running:
        return
    sup_jobs = None
    for job in running:
        t = job["target"]
        try:
            if t.startswith("entity:"):
                st = await HA.core("GET", f"/states/{t[7:]}")
                a = st.get("attributes", {}) if isinstance(st, dict) else {}
                pct = a.get("update_percentage")
                if isinstance(pct, (int, float)):
                    job["progress"] = pct
                job["step"] = "Installing" if a.get("in_progress") else "Starting"
                continue
            if sup_jobs is None:
                sup_jobs = (await HA.sup("GET", "/jobs/info")).get("jobs") or []
            top = next((j for j in sup_jobs if not j.get("done") and _sup_job_matches(t, j)), None)
            if not top:
                continue
            chain, node = [top], top
            while True:  # follow the running child down to what is happening now
                kids = [c for c in node.get("child_jobs") or [] if not c.get("done")]
                if not kids:
                    break
                node = kids[-1]
                chain.append(node)
            job["step"] = _step(chain[-1])
            pct = next((x.get("progress") for x in reversed(chain) if x.get("progress")), None)
            if isinstance(pct, (int, float)):
                job["progress"] = round(pct, 1)
        except Exception:  # noqa: BLE001 - progress is best effort; the job itself goes on
            pass


async def h_jobs(request):
    jid = request.match_info.get("id")
    if jid:
        if jid not in JOBS:
            raise fail(404, "no such job (the add-on may have restarted)")
        await live_progress([JOBS[jid]])
        return jresp(JOBS[jid])
    jobs = list(reversed(JOBS.values()))[:50]
    await live_progress(jobs)
    return jresp(jobs)


async def h_integrations(request):
    entries, registry, states = await asyncio.gather(
        HA.core("GET", "/config/config_entries/entry"), HA.ws("config/entity_registry/list"),
        HA.core("GET", "/states"))
    state_of = {s["entity_id"]: s.get("state") for s in states}
    per = {}
    for e in registry:
        ce = e.get("config_entry_id")
        if not ce:
            continue
        d = per.setdefault(ce, {"entities": 0, "disabled": 0, "unavailable": [], "hidden_unavailable": 0})
        if e.get("disabled_by"):
            d["disabled"] += 1
            continue
        d["entities"] += 1
        eid = e["entity_id"]
        if state_of.get(eid, "unavailable") == "unavailable":
            if eid.split(".", 1)[0] in HIDDEN_DOMAINS:
                d["hidden_unavailable"] += 1
            else:
                d["unavailable"].append(eid)
    out = []
    for c in entries:
        blocked = c.get("domain", "").lower() in BLOCKED
        h = per.get(c["entry_id"], {"entities": 0, "disabled": 0, "unavailable": [], "hidden_unavailable": 0})
        if blocked:
            h = {"entities": h["entities"], "unavailable_count": len(h["unavailable"]) + h["hidden_unavailable"]}
        out.append({**pick(c, "entry_id", "domain", "title", "state", "reason", "disabled_by", "source"),
                    "blocked": blocked, "health": h})
    return jresp(sorted(out, key=lambda x: (x["state"] == "loaded", x["domain"])))


async def h_integration_reload(request):
    need("integration_setup")
    entry_id = request.match_info["entry_id"]
    if not ID_RE.match(entry_id):
        raise fail(400, "bad entry id")
    entries = await HA.core("GET", "/config/config_entries/entry")
    entry = next((c for c in entries if c["entry_id"] == entry_id), None)
    if not entry:
        raise fail(404, "no such integration entry")
    check_integration(entry["domain"])
    await HA.core("POST", f"/config/config_entries/entry/{entry_id}/reload")
    return jresp({"ok": True})


async def h_integrations_remove(request):
    """Remove integration entries that are no longer used. One backup of the Home Assistant
    configuration first (database left out), then each entry. Blocked (camera, alarm) ones are refused."""
    need("integration_setup")
    b = await body_of(request)
    ids = b.get("entry_ids")
    if not isinstance(ids, list) or not 1 <= len(ids) <= 50 or not all(isinstance(i, str) and ID_RE.match(i) for i in ids):
        raise fail(400, "entry_ids: 1 to 50 integration entry ids")
    entries = {c["entry_id"]: c for c in await HA.core("GET", "/config/config_entries/entry")}
    missing = [i for i in ids if i not in entries]
    if missing:
        raise fail(404, f"no such integration entry: {', '.join(missing)}")
    for i in ids:
        check_integration(entries[i]["domain"])
    names = [f"{entries[i]['title']} ({entries[i]['domain']})" for i in ids]

    async def go():
        bk = await HA.sup("POST", "/backups/new/partial",
                          {"name": "Before removing integrations (remote support)", "homeassistant": True,
                           "homeassistant_exclude_database": True}, timeout=3600)
        done, failed = [], []
        for i, name in zip(ids, names):
            try:
                await HA.core("DELETE", f"/config/config_entries/entry/{i}")
                done.append(name)
            except web.HTTPException as e:
                failed.append(f"{name}: {json.loads(e.text).get('error', e.text)}")
        if failed and not done:
            raise fail(502, "; ".join(failed))
        return {"removed": done, "failed": failed, "backup": (bk or {}).get("slug")}

    label = names[0] if len(names) == 1 else f"{len(names)} integrations"
    return start_job(request, f"remove {label}", go(), target="integrations")


async def h_link_server(request):
    """Move this box to another name of the same NetBird server (support Admin). The reply goes out
    first; then the link switches. If the box cannot reach the new name in 3 minutes, it goes back."""
    b = await body_of(request)
    url = str(b.get("management_url") or "").strip().lower()
    if not SERVER_RE.match(url):
        raise fail(400, "management_url: https://<name>[:port]")
    before = management_url()
    if urlsplit(before).hostname == urlsplit(url).hostname:
        return jresp({"ok": True, "unchanged": True, "management_url": before})
    who_ = who(request)

    async def move():
        await asyncio.sleep(2)
        STATE.d["management_url"] = url
        STATE.save()
        await Link.apply(request.app)
        for _ in range(36):
            await asyncio.sleep(5)
            if (await Link.status()).get("connected"):
                audit(who_, f"moved the private link to {urlsplit(url).hostname}", "ok")
                return
        STATE.d["management_url"] = before
        STATE.save()
        audit(who_, f"moved the private link to {urlsplit(url).hostname}", "failed",
              error="no connection in 3 minutes, went back")
        await Link.apply(request.app)

    bg(move())
    return jresp({"ok": True, "from": before, "to": url}, 202)


async def h_hello(request):
    """What support may always see: the agent version and whether the owner still has to accept."""
    return jresp({"agent": AGENT_VERSION, "state": "active" if STATE.enabled else "waiting_for_agreement",
                  "agreement": {"current": AGREEMENT_VERSION,
                                "accepted": (STATE.d.get("agreement") or {}).get("version")},
                  "remote_support": await self_version()})


# ------------------------------------------------------------------ keeping Remote Support itself up to date
# Option allow_self_update (on by default, in the agreement): Home Assistant's own "Auto update" switch is on
# for this add-on (the Supervisor installs a new version a day after it is released), and support may install
# one at once from the portal. Supervisor refuses an add-on updating itself, so support's update goes through
# Home Assistant's update entity for this add-on: the same as the owner clicking Update.
async def self_version():
    try:
        i = await HA.sup("GET", "/addons/self/info", timeout=10)
    except (web.HTTPException, asyncio.TimeoutError):
        return None
    return {"version": i.get("version"), "version_latest": i.get("version_latest"),
            "update_available": bool(i.get("update_available")), "auto_update": bool(i.get("auto_update")),
            "allowed": bool(OPTIONS.get("allow_self_update"))}


async def keep_auto_update():
    """Turn Home Assistant's Auto update switch on while the owner allows it (and accepted the agreement), off
    again if they stop allowing it, but only if we turned it on. Applied when that answer changes, so an
    owner who flips the switch in Home Assistant by hand is not overridden at every restart."""
    want = bool(OPTIONS.get("allow_self_update")) and STATE.agreed
    if STATE.d.get("auto_update_applied") == want:
        return
    try:
        info = await HA.sup("GET", "/addons/self/info")
        if want and not info.get("auto_update"):
            await HA.sup("POST", "/addons/self/options", {"auto_update": True})
            STATE.d["auto_update_by_us"] = True
            audit("agent", "turned on automatic updates of Remote Support (option allow_self_update)")
        elif not want and info.get("auto_update") and STATE.d.get("auto_update_by_us"):
            await HA.sup("POST", "/addons/self/options", {"auto_update": False})
            STATE.d.pop("auto_update_by_us", None)
            audit("agent", "turned off automatic updates of Remote Support")
        STATE.d["auto_update_applied"] = want
        STATE.save()
    except web.HTTPException as e:
        print("auto update:", e.text)


async def self_update_entity():
    slug = (await HA.sup("GET", "/addons/self/info")).get("slug") or ""
    for e in await HA.ws("config/entity_registry/list"):
        if (e.get("platform") == "hassio" and e["entity_id"].startswith("update.") and slug
                and str(e.get("unique_id") or "").startswith(slug)):
            return e["entity_id"]
    return None


async def h_update_self(request):
    """Support installs the waiting Remote Support version now (instead of a day later). The add-on restarts
    on the new version; the box is back on the portal within a few minutes."""
    need("self_update")
    info = await self_version()
    if not info:
        raise fail(502, "the Supervisor did not answer")
    if not info["update_available"]:
        raise fail(409, f"Remote Support {info['version']} is already the latest version")
    eid = await self_update_entity()
    if not eid:
        raise fail(502, "Home Assistant has no update entity for Remote Support yet: try again in a minute")
    who_ = who(request)
    audit(who_, f"started the update of Remote Support to {info['version_latest']}", target=eid)
    await HA.notify(f"Support is updating Remote Support to {info['version_latest']}. It restarts in a few minutes.")

    async def go():
        await asyncio.sleep(1)   # let the answer reach the portal first: this container stops during the update
        try:
            await HA.core("POST", "/services/update/install", {"entity_id": eid, "backup": False}, timeout=3600)
        except Exception as e:   # noqa: BLE001  (normally we are stopped before the answer comes)
            audit(who_, "Remote Support update", "failed", error=str(getattr(e, "text", e))[:300])

    bg(go())
    return jresp({"ok": True, "from": info["version"], "to": info["version_latest"]}, 202)


REMINDED = {"at": 0.0}


async def h_remind(request):
    """Remind the owner in Home Assistant to accept the updated agreement (at most every 10 minutes)."""
    if STATE.enabled:
        return jresp({"ok": True, "already_accepted": True})
    if time.time() - REMINDED["at"] < 600:
        raise fail(429, "the owner was reminded less than 10 minutes ago")
    REMINDED["at"] = time.time()
    bg(tell_agreement_waiting(reminder=True))
    return jresp({"ok": True})


def clean_flow(f):
    keep = ("flow_id", "handler", "type", "step_id", "data_schema", "errors", "description_placeholders",
            "reason", "title", "menu_options", "progress_action", "last_step")
    out = pick(f, *keep)
    if f.get("type") == "create_entry":
        out["entry"] = pick(f.get("result") or {}, "entry_id", "domain", "title", "state")
    return out


async def h_flows(request):
    progress = await HA.ws("config_entries/flow/progress")
    out = []
    for f in progress:
        if f.get("handler", "").lower() in BLOCKED:
            continue
        ctx = f.get("context") or {}
        out.append({"flow_id": f.get("flow_id"), "handler": f.get("handler"), "step_id": f.get("step_id"),
                    "source": ctx.get("source"), "name": (ctx.get("title_placeholders") or {}).get("name")})
    return jresp(out)


async def h_flow_start(request):
    need("integration_setup")
    b = await body_of(request)
    handler = str(b.get("handler", "")).strip().lower()
    if not SLUG_RE.match(handler):
        raise fail(400, "handler must be an integration domain")
    check_integration(handler)
    f = await HA.core("POST", "/config/config_entries/flow", {"handler": handler, "show_advanced_options": False})
    audit(who(request), f"start setup of {handler}")
    return jresp(clean_flow(f))


async def flow_handler(flow_id):
    if not ID_RE.match(flow_id):
        raise fail(400, "bad flow id")
    f = await HA.core("GET", f"/config/config_entries/flow/{flow_id}")
    check_integration(f.get("handler"))
    return f


async def h_flow_get(request):
    return jresp(clean_flow(await flow_handler(request.match_info["flow_id"])))


async def h_flow_step(request):
    need("integration_setup")
    fid = request.match_info["flow_id"]
    await flow_handler(fid)
    b = await body_of(request)
    f = await HA.core("POST", f"/config/config_entries/flow/{fid}", b, timeout=180)
    if f.get("type") == "create_entry":
        bg(HA.notify(f"Support added the integration {f.get('title') or f.get('handler')}."))
    return jresp(clean_flow(f))


async def h_flow_abort(request):
    need("integration_setup")
    fid = request.match_info["flow_id"]
    await flow_handler(fid)
    await HA.core("DELETE", f"/config/config_entries/flow/{fid}")
    return jresp({"ok": True})


async def h_addon_install(request):
    need("integration_setup")
    slug = request.match_info["slug"]
    if slug not in INSTALLABLE:
        raise fail(403, f"'{slug}' is not in this box's installable add-ons")

    async def go():
        await HA.sup("POST", f"/store/addons/{slug}/install", {}, timeout=3600)
        await HA.sup("POST", f"/addons/{slug}/start", {}, timeout=600)
        return {"installed": slug}

    return start_job(request, f"install add-on {slug}", go())


async def h_addon_uninstall(request):
    """Remove an installed add-on (app). A backup of just that app is taken first and stays on the box."""
    need("integration_setup")
    slug = request.match_info["slug"]
    if not SLUG_RE.match(slug):
        raise fail(400, "bad slug")
    if slug.endswith("remote_support"):
        raise fail(403, "Remote Support does not remove itself; the owner uninstalls it")
    installed = {a["slug"]: a for a in (await HA.sup("GET", "/addons")).get("addons", [])}
    if slug not in installed:
        raise fail(404, f"'{slug}' is not installed on this box")
    name = installed[slug].get("name") or slug
    b = await body_of(request)
    remove_config = bool(b.get("remove_config", False))

    async def go():
        bk = await HA.sup("POST", "/backups/new/partial",
                          {"name": f"Before removing {name} (remote support)", "addons": [slug],
                           "homeassistant": False}, timeout=3600)
        await HA.sup("POST", f"/addons/{slug}/uninstall", {"remove_config": remove_config}, timeout=1800)
        return {"uninstalled": slug, "backup": (bk or {}).get("slug"), "settings_removed": remove_config}

    return start_job(request, f"remove add-on {name}", go(), target=f"addon:{slug}")


async def h_addon_restart(request):
    need("integration_setup")
    slug = request.match_info["slug"]
    if slug not in INSTALLABLE:
        raise fail(403, f"'{slug}' is not in this box's installable add-ons")
    return start_job(request, f"restart add-on {slug}", HA.sup("POST", f"/addons/{slug}/restart", {}, timeout=600))


async def h_core_check(request):
    return jresp(await HA.sup("POST", "/core/check", {}, timeout=300) or {"ok": True})


async def h_core_restart(request):
    need("restart")
    return start_job(request, "restart Home Assistant", HA.sup("POST", "/core/restart", {}, timeout=900))


async def h_host_reboot(request):
    need("restart")
    return start_job(request, "reboot the box", HA.sup("POST", "/host/reboot", {}, timeout=600))


async def h_resolution_apply(request):
    need("updates")
    uuid = request.match_info["uuid"]
    if not re.match(r"^[0-9a-f]{32}$", uuid):
        raise fail(400, "bad suggestion id")
    return start_job(request, "apply repair suggestion",
                     HA.sup("POST", f"/resolution/suggestion/{uuid}", {}, timeout=1800))


async def h_resolution_check(request):
    """Run Supervisor's checks again (DNS, store, backups...) and return the fresh result."""
    await HA.sup("POST", "/resolution/healthcheck", {}, timeout=300)
    res = await HA.sup("GET", "/resolution/info")
    return jresp(pick(res, "unsupported", "unhealthy", "issues", "suggestions"))


async def h_issue_dismiss(request):
    """Dismiss a Supervisor issue that no longer applies (such as a store that was already removed)."""
    need("updates")
    uuid = request.match_info["uuid"]
    if not re.match(r"^[0-9a-f]{32}$", uuid):
        raise fail(400, "bad issue id")
    await HA.sup("DELETE", f"/resolution/issue/{uuid}")
    return jresp({"ok": True})


SELF_REPO = (os.environ.get("HOSTNAME") or "").split("-")[0]  # Supervisor names us <repo>-remote-support


async def h_repositories(request):
    repos = (await HA.sup("GET", "/store/repositories")) or []
    if isinstance(repos, dict):
        repos = repos.get("repositories", [])
    installed = [a["slug"] for a in (await HA.sup("GET", "/addons")).get("addons", [])]
    out = []
    for r in repos:
        slug = r.get("slug", "")
        out.append({**pick(r, "slug", "name", "source", "maintainer"),
                    "installed": [a for a in installed if a.startswith(slug + "_")] if slug else [],
                    "ours": bool(slug) and slug == SELF_REPO})
    return jresp(out)


async def h_repository_remove(request):
    """Remove an add-on repository (support Admin). Refused while add-ons from it are installed, and for
    the repository Remote Support comes from."""
    need("integration_setup")
    slug = request.match_info["slug"]
    if not re.match(r"^[a-z0-9_-]{1,40}$", slug):
        raise fail(400, "bad repository id")
    if slug == SELF_REPO:
        raise fail(403, "this is the repository Remote Support comes from")
    used = [a["slug"] for a in (await HA.sup("GET", "/addons")).get("addons", []) if a["slug"].startswith(slug + "_")]
    if used:
        raise fail(409, "remove these add-ons first: " + ", ".join(used))
    await HA.sup("DELETE", f"/store/repositories/{slug}")
    return jresp({"ok": True, "removed": slug})


def make_support_app():
    app = web.Application(middlewares=[support_auth], client_max_size=256 * 1024)
    r = app.router
    r.add_get("/v1/hello", h_hello)
    r.add_post("/v1/hello/remind", h_remind)
    r.add_get("/v1/status", h_status)
    r.add_get("/v1/updates", h_updates)
    r.add_post("/v1/updates/refresh", h_refresh)
    r.add_post("/v1/update/addon/{slug}", h_update_addon)
    r.add_post("/v1/update/self", h_update_self)
    r.add_post("/v1/update/entity/{entity_id}", h_update_entity)
    r.add_post("/v1/update/{target}", h_update)
    r.add_get("/v1/backups", h_backups)
    r.add_post("/v1/backups", h_backup_new)
    r.add_get("/v1/logs/{source}", h_logs)
    r.add_get("/v1/jobs", h_jobs)
    r.add_get("/v1/jobs/{id}", h_jobs)
    r.add_get("/v1/integrations", h_integrations)
    r.add_post("/v1/integrations/{entry_id}/reload", h_integration_reload)
    r.add_post("/v1/integrations/remove", h_integrations_remove)
    r.add_post("/v1/link/server", h_link_server)
    r.add_get("/v1/flows", h_flows)
    r.add_post("/v1/flows", h_flow_start)
    r.add_get("/v1/flows/{flow_id}", h_flow_get)
    r.add_post("/v1/flows/{flow_id}", h_flow_step)
    r.add_delete("/v1/flows/{flow_id}", h_flow_abort)
    r.add_post("/v1/addons/{slug}/install", h_addon_install)
    r.add_post("/v1/addons/{slug}/restart", h_addon_restart)
    r.add_post("/v1/addons/{slug}/uninstall", h_addon_uninstall)
    r.add_post("/v1/core/check", h_core_check)
    r.add_post("/v1/core/restart", h_core_restart)
    r.add_post("/v1/host/reboot", h_host_reboot)
    r.add_post("/v1/resolution/check", h_resolution_check)  # before {uuid}
    r.add_post("/v1/resolution/issue/{uuid}/dismiss", h_issue_dismiss)
    r.add_get("/v1/store/repositories", h_repositories)
    r.add_post("/v1/store/repositories/{slug}/remove", h_repository_remove)
    r.add_post("/v1/resolution/{uuid}", h_resolution_apply)
    r.add_post("/v1/phone/csr", h_phone_csr)
    r.add_post("/v1/phone/cert", h_phone_cert)
    household.add_support_routes(r, household_support)
    dashboards.add_support_routes(r, dashboards_support)
    return app


# --------------------------------------------------------------- owner panel (ingress)
@web.middleware
async def ingress_only(request, handler):
    if request.remote not in INGRESS_IPS:
        return web.Response(status=403, text="ingress only")
    return await handler(request)


def owner(request):
    return request.headers.get("X-Remote-User-Display-Name") or request.headers.get("X-Remote-User-Name") or "owner"


async def p_index(request):
    # Never cached: after an add-on update the owner must see the new panel, not the browser's old copy.
    return web.Response(text=(HERE / "panel.html").read_text(), content_type="text/html",
                        headers={"Cache-Control": "no-store, max-age=0"})


async def p_state(request):
    return jresp({
        "agent": AGENT_VERSION,
        "agreement": {"version": AGREEMENT_VERSION, "text": AGREEMENT_FILE.read_text(),
                      "accepted": STATE.d.get("agreement") if STATE.agreed else None,
                      "updated": bool(STATE.d.get("agreement")) and not STATE.agreed},
        "enrolled": ENROLL is not None,
        "enrollment_bad": bool(OPTIONS.get("enrollment_code")) and ENROLL is None,
        "join": join_status(),
        "owner": owner(request),
        "provider": (ENROLL or {}).get("p"),
        "paused": STATE.paused,
        "active": STATE.enabled and Link.support_site is not None,
        "phone_access": PHONE and Link.phone_server is not None,
        "phone": phone_status(),
        "household": HOUSEHOLD,
        "link": await Link.status(),
        "permissions": {p: bool(OPTIONS.get(f"allow_{p}")) for p in
                        ("updates", "integration_setup", "logs", "restart", "marketplace", "household", "dashboards",
                         "self_update")},
        "blocked_integrations": sorted(BLOCKED),
        "installable_addons": sorted(INSTALLABLE),
        "audit": read_audit(),
    })


async def p_accept(request):
    b = await body_of(request)
    if b.get("version") != AGREEMENT_VERSION:
        raise fail(400, "agreement changed, reload the page")
    STATE.d["agreement"] = {"version": AGREEMENT_VERSION, "by": owner(request), "at": now(),
                            "user_id": request.headers.get("X-Remote-User-Id")}
    STATE.d["paused"] = False
    STATE.save()
    audit(owner(request), "accepted the support agreement", version=AGREEMENT_VERSION)
    bg(Link.apply(request.app))
    bg(sidebar(False))
    bg(agreement_accepted())
    return jresp({"ok": True})


async def p_pause(request):
    b = await body_of(request)
    STATE.d["paused"] = bool(b.get("paused"))
    STATE.save()
    audit(owner(request), "paused support" if STATE.paused else "resumed support")
    bg(Link.apply(request.app))
    return jresp({"ok": True})


async def p_withdraw(request):
    STATE.d.pop("agreement", None)
    STATE.save()
    audit(owner(request), "withdrew the support agreement")
    bg(Link.apply(request.app))
    bg(keep_auto_update())
    return jresp({"ok": True})


async def sidebar(show):
    """Put "Remote Support" in the Home Assistant sidebar while the agreement waits (after install, or
    after an update that changed it), so the owner finds it. Removed after acceptance, but only if we
    added it: an owner who pinned it keeps it."""
    try:
        info = await HA.sup("GET", "/addons/self/info")
        on = bool(info.get("ingress_panel"))
        if show and not on:
            await HA.sup("POST", "/addons/self/options", {"ingress_panel": True})
            STATE.d["sidebar_by_us"] = True
            STATE.save()
        elif not show and on and STATE.d.get("sidebar_by_us"):
            await HA.sup("POST", "/addons/self/options", {"ingress_panel": False})
            STATE.d.pop("sidebar_by_us", None)
            STATE.save()
    except web.HTTPException as e:
        print("sidebar:", e.text)


async def on_startup(app):
    HA.http = ClientSession()
    if HOUSEHOLD:
        await household.Server.start()
    if not STATE.agreed and not STATE.paused:   # also a new box with no code: it asks from the panel
        bg(sidebar(True))
    # Agreement waiting (fresh install, or the text changed since the owner accepted): one notification that
    # stays until they accept. Its fixed id replaces itself, so restarts do not pile them up.
    if not STATE.agreed and not STATE.paused:
        STATE.d["told_version"] = AGREEMENT_VERSION
        STATE.save()
        bg(tell_agreement_waiting())
    bg(Link.apply(app))
    bg(Link.watch(app))
    bg(keep_auto_update())
    if ENROLL is None and (STATE.d.get("join") or {}).get("status") == "pending":
        bg(join_wait(app))


async def on_cleanup(app):
    await Link.stop_site()
    await Link.stop_tls()
    await household.Server.stop()
    await HA.http.close()


# --------------------------------------------------------------- owner's phones (panel)
# "Add a phone": the box asks its provider's portal (with its own token) for a one-time NetBird code and a
# join page, and shows the page as a QR code. No staff involved. The portal learns nothing new from it.
PORTAL_URL_RE = re.compile(r"^https?://[A-Za-z0-9.-]+(:\d{1,5})?$")


async def portal_call(method, path, body=None):
    base = STATE.d.get("portal_url")
    if ENROLL is None:
        raise fail(409, "not enrolled with a support provider")
    if not base:
        raise fail(409, "the provider's portal has not been in touch yet; try again in about 10 minutes")
    try:
        async with HA.http.request(method, f"{base}/api/box/{path}", json=body, timeout=ClientTimeout(total=40),
                                   headers={"Authorization": f"Bearer {ENROLL['t']}", "X-Box": ENROLL["n"]}) as r:
            d = await r.json(content_type=None)
            status = r.status
    except (ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
        raise fail(502, f"could not reach your provider: {e.__class__.__name__}")
    if status >= 300:
        raise fail(502 if status >= 500 else status if status in (400, 404, 409, 429) else 502,
                   (d or {}).get("error", f"provider answered {status}") if isinstance(d, dict) else f"provider answered {status}")
    return d


async def qr_svg(text):
    """QR code as SVG (qrencode from the image); None when it is missing - the panel then shows the link."""
    try:
        p = await asyncio.create_subprocess_exec("qrencode", "-t", "SVG", "-m", "2", "-l", "M", "-o", "-", text,
                                                 stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _ = await asyncio.wait_for(p.communicate(), 10)
        return out.decode() if p.returncode == 0 and b"<svg" in out[:400] else None
    except (OSError, asyncio.TimeoutError):
        return None


async def p_phones(request):
    if not PHONE:
        raise fail(409, "phone access is off (Configuration tab)")
    d = await portal_call("GET", "phones")
    d.update(external_url=await ha_external_url(), phone_url=phone_url(), family_url=family_url())
    return jresp(d)


async def p_phone_add(request):
    if not PHONE:
        raise fail(409, "phone access is off (Configuration tab)")
    b = await body_of(request)
    d = await portal_call("POST", "phones", {"name": str(b.get("name") or "")[:40]})
    audit(owner(request), f"made a one-time code for a phone ({b.get('name') or 'Phone'})")
    d["qr"] = await qr_svg(d["join_url"])
    return jresp(d)


async def p_phone_remove(request):
    d = await portal_call("POST", f"phones/{request.match_info['pid']}/remove")
    audit(owner(request), f"removed the phone {d.get('removed')}")
    return jresp(d)


# --------------------------------------------------------------- asking to join (no code to paste)
# The owner accepts the agreement and asks; the portal shows staff a short check code and, once they approve,
# hands this box its enrollment code. Only this box can collect it: it holds the secret behind secret_hash.
def join_portal():
    u = str(OPTIONS.get("support_portal") or DEFAULT_PORTAL).rstrip("/")
    return u if PORTAL_URL_RE.match(u) else DEFAULT_PORTAL


def join_status():
    j = STATE.d.get("join")
    if ENROLL is not None or not j:
        return None
    return {k: j.get(k) for k in ("check_code", "expires", "status", "error", "name")}


async def join_call(path, body):
    async with HA.http.post(f"{join_portal()}/api/box/{path}", json=body, timeout=ClientTimeout(total=30)) as r:
        d = await r.json(content_type=None)
        if r.status >= 300:
            raise fail(r.status if r.status in (400, 404, 429) else 502,
                       d.get("error", f"portal answered {r.status}") if isinstance(d, dict) else f"portal answered {r.status}")
        return d


async def p_join(request):
    if ENROLL is not None:
        raise fail(409, "already set up")
    b = await body_of(request)
    if not STATE.agreed:
        raise fail(409, "accept the agreement first")
    name = str(b.get("name") or "").strip()[:80]
    if not name:
        raise fail(400, "enter your name")
    secret = secrets.token_urlsafe(32)
    try:
        cfg = await HA.core("GET", "/api/config")
        ha_name = (cfg or {}).get("location_name", "")
    except web.HTTPException:
        ha_name = ""
    try:
        d = await join_call("join", {"name": name, "contact": str(b.get("contact") or "")[:120], "ha_name": ha_name,
                                     "secret_hash": hashlib.sha256(secret.encode()).hexdigest()})
    except (ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
        raise fail(502, f"could not reach {join_portal()}: {e.__class__.__name__}")
    STATE.d["join"] = {"id": d["id"], "secret": secret, "check_code": d["check_code"], "expires": d["expires"],
                       "status": "pending", "name": name}
    STATE.save()
    audit(owner(request), f"asked for support (check code {d['check_code']})")
    bg(join_wait(request.app))
    return jresp({"ok": True, "check_code": d["check_code"]})


async def p_join_cancel(request):
    j = STATE.d.pop("join", None)
    STATE.save()
    if j and j.get("status") == "pending":
        try:
            await join_call(f"join/{j['id']}", {"secret": j["secret"], "cancel": True})
        except (web.HTTPException, ClientError, asyncio.TimeoutError, OSError, ValueError):
            pass
        audit(owner(request), "cancelled the request for support")
    return jresp({"ok": True})


JOIN_WAITING = False


async def join_wait(app):
    """Ask the portal every few seconds (every 30 s after 10 minutes) until staff approve or decline."""
    global ENROLL, JOIN_WAITING
    if JOIN_WAITING:
        return
    JOIN_WAITING = True
    try:
        started = time.monotonic()
        while ENROLL is None:
            j = STATE.d.get("join")
            if not j or j.get("status") != "pending":
                return
            try:
                d = await join_call(f"join/{j['id']}", {"secret": j["secret"]})
                j.pop("error", None)
            except web.HTTPException as e:
                d = {"status": "expired"} if e.status == 404 else None
                j["error"] = None if d else json.loads(e.text).get("error")
            except (ClientError, asyncio.TimeoutError, OSError, ValueError) as e:
                d, j["error"] = None, f"cannot reach the portal ({e.__class__.__name__}), still trying"
            if d and d.get("status") == "approved" and parse_enrollment(d.get("enrollment_code")):
                STATE.d["enrollment_code"] = d["enrollment_code"]
                STATE.d.pop("join", None)
                STATE.d["portal_url"] = join_portal()
                STATE.save()
                ENROLL = parse_enrollment(d["enrollment_code"])
                audit("support", "approved this box; connecting the private link")
                await Link.apply(app)
                return
            if d and d.get("status") in ("declined", "expired", "cancelled"):
                j["status"] = d["status"]
            STATE.save()
            await asyncio.sleep(5 if time.monotonic() - started < 600 else 30)
    finally:
        JOIN_WAITING = False


def main():
    app = web.Application(middlewares=[ingress_only])
    app.router.add_post("/api/join", p_join)
    app.router.add_post("/api/join/cancel", p_join_cancel)
    app.router.add_get("/api/phones", p_phones)
    app.router.add_post("/api/phones", p_phone_add)
    app.router.add_post("/api/phones/{pid}/remove", p_phone_remove)
    app.router.add_post("/api/phone/external", p_external)
    app.router.add_get("/", p_index)
    app.router.add_get("/api/state", p_state)
    app.router.add_post("/api/accept", p_accept)
    app.router.add_post("/api/pause", p_pause)
    app.router.add_post("/api/withdraw", p_withdraw)
    dashboards.configure(HA.ws, DATA, audit, lambda m: bg(HA.notify(m)), owner)
    dashboards.add_owner_routes(app.router, HERE)
    if HOUSEHOLD:
        household.configure(SUP, TOKEN, DATA, HERE, now, owner, lambda: Link.link_ip, phone_url, family_url)
        household.add_admin_routes(app.router)
    app.on_startup.append(on_startup)
    app.on_cleanup.append(on_cleanup)
    if OPTIONS.get("enrollment_code") and ENROLL is None:
        print("The enrollment code is not valid - paste it again from your support provider.")
    web.run_app(app, host="0.0.0.0", port=PANEL_PORT, access_log=None, print=None)


if __name__ == "__main__":
    main()
