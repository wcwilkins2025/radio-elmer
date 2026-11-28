"""Radio Elmer on the web: the desktop app's own Python (radio_app.py and friends), run in the page by Pyodide.

The page's api(path, body) calls dispatch() here instead of the local HTTP server, so the website is the
desktop app: same screens, same rules, same checks. The differences live only in this file:
  * the data folder is kept in the browser (IndexedDB) and, when signed in, in the ham's account (boot.js);
  * the programming cable is Web Serial (boot.js), seen by CHIRP through WebPipe;
  * jobs (read, send) run straight through instead of on a thread: Pyodide has no threads, and
    run_sync (JSPI) lets the page stay responsive while the radio talks;
  * desktop-only parts (online receivers' proxy, KiwiSDR scan, CHIRP updates) are switched off.
"""
import json
import os
import sys
import threading
import traceback
import types

os.environ.setdefault("RADIOELMER_DATA", "/data/local/Radio Elmer")   # boot.js sets it: per account, or this browser
os.environ["RADIOELMER_CHIRP"] = "/tmp/no-chirp-updates"

import js                                       # noqa: E402
from pyodide.ffi import run_sync, to_js         # noqa: E402

# waiting (for a radio to restart after a send) lets the page keep running, as a thread would on the desktop
import time as _time                            # noqa: E402
_time.sleep = lambda s: run_sync(js.RE_WEB.sleep(float(s)))

# desktop-only modules: present, but nothing in them is used on the web
for _name in ("kiwi_scan", "rx_proxy"):
    sys.modules.setdefault(_name, types.ModuleType(_name))


# ------------------------------------------------------------------ the cable
class WebPipe:
    """CHIRP's view of the serial port, backed by the page's cable (or a test radio)."""

    def __init__(self, src, baud):
        self.src, self.timeout, self.baudrate, self.parity = src, 0.5, baud, "N"
        run_sync(src.open(baud))
        src.reset()                             # like opening a fresh port on the desktop: nothing left over
        self._reads = 0

    def write(self, data):
        run_sync(self.src.write(to_js(bytes(data))))

    def read(self, n=1):
        self._reads += 1
        if self._reads % 40 == 0 and ra_job():  # keep the page's progress bar moving
            _status(ra_job())
        return bytes(run_sync(self.src.read(int(n), int((self.timeout or 0.5) * 1000))).to_py())

    def flush(self):
        pass

    def reset_input_buffer(self):
        self.src.reset()

    def close(self):
        pass


def ra_job():
    m = sys.modules.get("radio_app")
    return m.S.get("job") if m else None


class _Port:
    def __init__(self, label):
        self.device, self.description, self.manufacturer = "WEB", label, "USB SERIAL"


def _comports():
    src = js.RE_WEB.source
    return [_Port(str(src.label))] if src else []


import serial.tools                              # noqa: E402  (pyserial's own port list doesn't load in a browser)
_lp = types.ModuleType("serial.tools.list_ports")
_lp.comports = _comports
sys.modules["serial.tools.list_ports"] = serial.tools.list_ports = _lp

import radio_tool as rt                         # noqa: E402


def _open_serial(port, rclass):
    if not js.RE_WEB.source:
        raise OSError("No cable connected. Press ↻ next to the port list and pick the programming cable.")
    return WebPipe(js.RE_WEB.source, getattr(rclass, "BAUD_RATE", 9600))


rt.open_serial = _open_serial

import radio_app as ra                          # noqa: E402


# ------------------------------------------------------------------ online look-ups
# A web page may only read sites that allow it (CORS). callook.info (FCC licence records) and weather.gov do,
# so the app's own requests go straight to them through the browser. RepeaterBook data (CHIRP's mirror) goes
# through Radio Elmer's relay (web/relay), which fetches it as the desktop app does and keeps a copy.
# Anything else (the online receivers) says plainly that it isn't on the website yet.
import io                                       # noqa: E402
import urllib.error                             # noqa: E402
import urllib.parse                             # noqa: E402
import urllib.request                           # noqa: E402
import requests                                 # noqa: E402
from requests.structures import CaseInsensitiveDict   # noqa: E402

DIRECT = ("callook.info", "www.weather.gov", "api.weather.gov")
NO_NET = ("That online look-up isn't on the website yet. It works in the Radio Elmer desktop app; "
          "here you can type the details by hand.")


class _NoNet(ra.UserError, ra.rx.LookupError_):
    """Raised for a look-up the website can't make; callers that can carry on without it do."""


def _route(url):
    u = urllib.parse.urlsplit(url)
    if u.hostname in DIRECT:
        return url, False
    relay = str(getattr(js, "RE_RELAY", "") or "")
    if u.hostname == "data.chirpmyradio.com" and u.path.startswith("/rb/") and relay:
        return relay.rstrip("/") + u.path, True
    raise _NoNet(NO_NET if u.hostname != "data.chirpmyradio.com"
                 else "Repeater search isn't on the website yet. It works in the Radio Elmer desktop app; "
                      "here you can add repeaters by hand on the Channels tab.")


def _get(url):
    """GET through the browser: (status, reason, headers, body)."""
    to, relayed = _route(url)
    r = run_sync(js.RE_WEB.fetch(to))
    if int(r.status) == 0:
        raise _NoNet("Couldn't reach " + urllib.parse.urlsplit(to).hostname + ". Check your internet connection.")
    hdrs = CaseInsensitiveDict(json.loads(str(r.headers)))
    return int(r.status), str(r.reason), hdrs, bytes(r.body.to_py())


class _Resp(io.BytesIO):
    def __init__(self, status, reason, headers, body, url):
        super().__init__(body)
        self.status, self.reason, self.headers, self.url = status, reason, headers, url

    def getcode(self):
        return self.status


def _urlopen(req, data=None, timeout=None, **k):
    url = req.get_full_url() if hasattr(req, "get_full_url") else str(req)
    status, reason, hdrs, body = _get(url)
    if status >= 400:
        raise urllib.error.HTTPError(url, status, reason, hdrs, io.BytesIO(body))
    return _Resp(status, reason, hdrs, body, url)


def _request(self, method, url, **kw):
    status, reason, hdrs, body = _get(url)
    r = requests.Response()
    r.status_code, r.reason, r.headers, r.url = status, reason, hdrs, url
    r._content, r._content_consumed, r.encoding = body, True, requests.utils.get_encoding_from_headers(hdrs)
    return r


urllib.request.urlopen = _urlopen
requests.Session.request = _request


# ------------------------------------------------------------------ Ask Elmer
# Elmer's conversation and tools run here, as on the desktop. Only the call to the AI provider goes to Radio Elmer's
# relay (/ai/...), which adds the site's AI key (stored sealed with AES-256-GCM, never sent to a browser) for a
# signed-in user, under a daily limit. AI setup is the site admin's, on the relay; nobody's key is kept in a browser.
import radio_ai                                 # noqa: E402


class _Attr(dict):
    """A provider reply that reads like the SDK's objects (b.type, resp.usage.input_tokens) and still turns
    back into JSON when it goes into the next request."""
    def __getattr__(self, k):
        return self.get(k)


def _attr(x):
    if isinstance(x, dict):
        return _Attr({k: _attr(v) for k, v in x.items()})
    if isinstance(x, list):
        return [_attr(v) for v in x]
    return x


def _ai(path, body):
    r = json.loads(str(run_sync(js.RE_WEB.ai(path, json.dumps(body)))))
    if int(r.get("status", 0)) != 200:
        raise radio_ai.AIError(str((r.get("body") or {}).get("error") or "Ask Elmer had a problem. Try again shortly."))
    return r["body"]


AI_STATUS = {}


def _load_cfg(path):
    """What Elmer needs to know about the site's AI setup (never the key itself)."""
    try:
        st = _ai("status", {})
    except radio_ai.AIError as e:
        AI_STATUS.clear(); AI_STATUS.update(error=str(e))
        return radio_ai.defaults({})
    AI_STATUS.clear(); AI_STATUS.update(st)
    p = st.get("provider") or "anthropic"
    return radio_ai.defaults({"provider": p, "tier": st.get("tier") or "low",
                              "models": {p: st["model"]} if st.get("model") else {},
                              "keys": {p: "(kept on Radio Elmer's server)"} if st.get("configured") else {}})


def _fetch_json(url, key, body=None, method="POST"):
    if str(url).endswith("/chat/completions"):
        return _ai("call", {"kind": "openai", "body": body})
    raise radio_ai.AIError("On the website, AI setup is done by the site admin.")


radio_ai.load_cfg = _load_cfg
radio_ai.setup_action = lambda path, body: _ai("setup", body or {})
radio_ai.record_usage = lambda *a, **k: None                       # the relay keeps the usage log
radio_ai.save_cfg = lambda *a, **k: None                           # and the settings: nothing about AI is kept in the browser
radio_ai._anthropic_create = lambda key, params: _attr(_ai("call", {"kind": "anthropic", "params": params}))
radio_ai._fetch_json = _fetch_json


def ai_status():
    """For the page: is Elmer on, am I the admin, requests left today (JSON)."""
    return json.dumps(AI_STATUS or {})


def read_file(path):
    """A file the app made (a problem report), for the page to download."""
    with open(str(path), "rb") as f:
        return to_js(f.read())


class _NowThread:
    """Runs the job straight away (Pyodide has no threads)."""

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._f, self._a, self._k = target, args, kwargs or {}

    def start(self):
        self._f(*self._a, **self._k)


ra.threading = types.SimpleNamespace(Thread=_NowThread, Timer=lambda *a, **k: types.SimpleNamespace(start=lambda: None),
                                     RLock=threading.RLock, Lock=threading.Lock)


def _status(job):
    try:
        js.RE_WEB.progress(job.get("cur") or 0, job.get("max") or 100, job.get("msg") or "")
    except Exception:                           # noqa: BLE001
        pass


# ------------------------------------------------------------------ start-up (the parts of main() that apply)
def start():
    import rd_paths
    rd_paths.setup()
    os.makedirs(os.path.join(ra.DATA, "backups"), exist_ok=True)
    ra.setup_log()
    ra.S["gen"] = ra.load_prefs().get("gen", "g1")
    rs = ra.radios()
    if rs:
        pick = ra.load_prefs().get("active_radio")
        if not any(x["id"] == pick for x in rs):
            pick = rs[0]["id"]
        ra.select_radio(pick, startup=True)
    return rd_paths.VERSION


# ------------------------------------------------------------------ requests from the page
def dispatch(path, body_json, raw=None, filename=""):
    """One request from the page. Returns JSON text: {"status": code, "body": ...}."""
    try:
        if path == "/api/open-file":
            out = ra.api_open_upload(bytes(raw.to_py()), filename or "image.img")
        elif path == "/api/chirp-file":
            out = ra.api_chirp_file(bytes(raw.to_py()), filename)
        elif body_json is None:
            fn = ra.GET_ROUTES.get(path)
            if fn is None:
                return json.dumps({"status": 404, "body": {"error": "not found"}})
            out = fn(None)
        else:
            fn = ra.POST_ROUTES.get(path)
            if fn is None:
                return json.dumps({"status": 404, "body": {"error": "not found"}})
            out = fn(json.loads(body_json or "{}"))
        job = ra.S.get("job")
        if job:
            _status(job)
        return json.dumps({"status": 200, "body": out})
    except (ra.UserError, ra.rx.LookupError_) as e:
        return json.dumps({"status": 400, "body": {"error": str(e)}})
    except Exception as e:                      # noqa: BLE001
        traceback.print_exc()
        return json.dumps({"status": 500, "body": {"error": f"Unexpected error: {e}"}})


def export_file(kind):
    """The working copy as a download: (name, bytes)."""
    with ra.lock:
        if ra.S["work"] is None:
            raise ra.UserError("Nothing loaded")
        tmp = os.path.join(ra.DATA, ".export." + kind)
        if kind == "csv":
            ra.rx.export_csv(ra.S["work"], tmp)
        else:
            ra.S["work"].save_mmap(tmp)
        with open(tmp, "rb") as f:
            data = f.read()
        os.remove(tmp)
    return to_js(data)
