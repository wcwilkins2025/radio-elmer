#!/usr/bin/env python3
"""radio_app.py - Radio Elmer: a local browser app for the BTECH UV-50X2.

Start it with "Start Radio Elmer.bat" (double-click). It serves a page on
http://127.0.0.1:8750 that only this computer can reach.

It uses the same rules as radio_tool.py:
  * Nothing is sent to the radio until you review the changes and confirm.
  * You must read the radio in this run before you can send to it.
  * Every read and every send is saved in backups/ (never deleted).
  * Your data (licence, radios, backups, trips, settings) lives in your own
    Radio Elmer folder (Documents\\Radio Elmer), never next to this code.
  * Channels 0-19 are locked unless you unlock them for this run.
  * Only frequencies the user is licensed for are programmed (by licence
    class and mode, FCC Part 97), plus NOAA weather receive-only. Anything
    else is refused.
"""
import contextlib, hashlib, io, json, os, secrets, sys, threading, time
import traceback, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

import rd_paths
import radio_tool as rt
import radio_extras as rx
import kiwi_scan
import rx_proxy
import chirp_update
from chirp import chirp_common, directory, errors, settings as rs

KIT = rd_paths.APP                      # code only
DATA = rd_paths.DATA                    # the user's files
WORK_PATH = os.path.join(DATA, "working.img")
PREFS_PATH = os.path.join(DATA, "radio_elmer.json")
TRIPS_DIR = os.path.join(DATA, "trips")
PAGE = os.path.join(KIT, "radio_app.html")
HOST, PORT = "127.0.0.1", int(os.environ.get("RADIOELMER_PORT") or os.environ.get("RADIODESK_PORT") or 8750)   # another port for a test copy
TOKEN = secrets.token_urlsafe(24)
TONE_MODES = ["", "Tone", "TSQL"]

lock = threading.RLock()
S = {
    "work": None,          # radio object being edited (in memory)
    "source": None,        # where the working copy came from
    "ref": None,           # radio object as last read from / sent to the radio
    "ref_path": None,      # backup file matching what is in the radio
    "ref_time": None,
    "gen": "g1",
    "radio": None,         # which radio profile is being worked on (id)
    "unlock_home": False,
    "job": None,           # {"name","cur","max","msg","done","error","result","auto"}
    "rev": 0,              # bumps whenever the working copy or radio state changes
    "dirty": 0.0,          # time of the last user edit not yet sent (live mode)
    "monitor": "",         # what auto-connect / live mode is doing, for the page
}
LIVE_DELAY = 6            # seconds after the last edit before live mode sends
RADIO_REST = 12           # seconds after any read or send before Live or auto-connect tries again
PROBE_EVERY = 10          # seconds between "is the radio on?" checks


# Radio Elmer's own log (radio_elmer.log in the user's folder): what happened and any errors,
# for problem reports. Never holds call signs or locations.
import logging, logging.handlers
LOG = logging.getLogger("radiodesk")
LOG.propagate = False


def setup_log():
    try:
        h = logging.handlers.RotatingFileHandler(os.path.join(DATA, "radio_elmer.log"), maxBytes=512_000,
                                                 backupCount=2, encoding="utf-8")
        h.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        LOG.addHandler(h)
        LOG.setLevel(logging.INFO)
    except OSError:
        pass


def log_error(what):
    traceback.print_exc()
    LOG.exception(what)


class UserError(Exception):
    """A problem to show the user (HTTP 400)."""


def load_prefs():
    try:
        with open(PREFS_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def replace_file(tmp, path, tries=8):
    """os.replace that waits out the brief locks a file-sync service (or a virus scanner) puts on a file
    while it syncs or scans it."""
    for i in range(tries):
        try:
            return os.replace(tmp, path)
        except PermissionError:
            if i == tries - 1:
                raise
            time.sleep(0.25 * (i + 1))


def save_prefs(**kw):
    with lock:
        p = load_prefs()
        for k, v in kw.items():
            if isinstance(v, dict) and isinstance(p.get(k), dict):
                p[k] = dict(p[k], **v)
            else:
                p[k] = v
        tmp = PREFS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(p, f, indent=2)
        replace_file(tmp, PREFS_PATH)


# ------------------------------------------------------------ radio profiles
# The user's radios are listed in radio_elmer.json "radios": [{id, label, kind,
# model, role, sync}]. "model" is a CHIRP driver id (e.g. Baofeng_UV-5R).
# kind "uv50x2" = BTECH UV-50X2 (has extra tools: four windows, range test,
# recommended setup); everything else is "generic". Each radio has its own
# working copy and backups in radios/<id>/ (the original "uv50x2" profile
# keeps working.img and backups/ at the top of the data folder).
UV50X2_MODELS = set(rt.MODEL_IDS.values())


# GMRS radios (Part 95E certified) work under the GMRS licence, amateur radios under the ham
# licence. Any radio can be a base station; the others follow a base with the same licence.
# Recognised from the CHIRP model. Any radio can also keep its own channels (role "own").
GMRS_MODELS = ("Baofeng_GM-15Pro", "Baofeng_GM-5RH", "Baofeng_UV-5G_Mini", "Baofeng_UV-5G_Pro",
               "Radioddity_DB20-G", "Radioddity_DB25-G", "Radioddity_UV-5G", "Radioddity_UV-5G_Plus",
               "Radioddity_GM-30", "Radioddity_GM-30_Plus", "Radioddity_GM-30_Pro", "Midland_DBR2500")


def is_gmrs_model(model):
    m = str(model or "")
    return "GMRS" in m.upper() or m in GMRS_MODELS


SERVICE_NAME = {"ham": "amateur", "gmrs": "GMRS"}


def service_of(x):
    """"gmrs" for a GMRS radio, "ham" for an amateur radio."""
    return "gmrs" if is_gmrs_model((x or {}).get("model")) else "ham"


def use_service(x):
    rt.SERVICE = service_of(x)


def radios():
    saved = load_prefs().get("radios")
    if not isinstance(saved, list):
        return []
    out = []
    for x in saved:
        x = dict(x)
        if x.get("kind") == "handheld":
            x["kind"] = "generic"
        x["service"] = service_of(x)
        if x.get("role") == "own":
            x["sync"] = False
        out.append(x)
    return out


def model_name(x):
    if x.get("kind") == "uv50x2":
        return "BTECH UV-50X2"
    try:
        c = directory.get_radio(x.get("model"))
        return f"{c.VENDOR} {c.MODEL} {getattr(c, 'VARIANT', '')}".strip()
    except Exception:                       # noqa: BLE001 - driver gone in a newer CHIRP
        return str(x.get("model") or "")


def bases_for(x, rs=None):
    """Base stations radio x could follow: other bases under the same licence."""
    fam = service_of(x)
    return [y for y in (rs if rs is not None else radios())
            if y.get("role") == "base" and service_of(y) == fam and y["id"] != (x or {}).get("id")]


def base_for(x):
    """The base station radio x follows: the one picked for it, or the only one with its licence."""
    if not x:
        return None
    bs = bases_for(x)
    return next((y for y in bs if y["id"] == x.get("follows")), None) or (bs[0] if len(bs) == 1 else None)


def active():
    rs = radios()
    if not rs:
        raise UserError("Add your radio first (Equipment → My radios, or the setup assistant).")
    return next((x for x in rs if x["id"] == S["radio"]), rs[0])


def is_big():
    """True for the BTECH UV-50X2, which has extra tools in Radio Elmer."""
    rs = radios()
    return bool(rs) and active()["kind"] == "uv50x2"


def radio_paths(rid):
    if rid == "uv50x2":
        return os.path.join(DATA, "working.img"), os.path.join(DATA, "backups")
    d = os.path.join(DATA, "radios", rid)
    return os.path.join(d, "working.img"), os.path.join(d, "backups")


def model_id():
    a = active()
    return rt.MODEL_IDS[S["gen"]] if a["kind"] == "uv50x2" else a["model"]


def radio_port(rid):
    p = load_prefs()
    return p.get("port") if rid == "uv50x2" else (p.get("ports") or {}).get(rid)


def active_port():
    return radio_port(S["radio"])


def port_owner(port, except_id=None):
    """Label of a radio of a *different model* whose cable this port is.
    Radios of the same model (the two UV-5Rs) share one cable, so that's fine."""
    me = next((x for x in radios() if x["id"] == except_id), {})
    for x in radios():
        if (x["id"] != except_id and port and radio_port(x["id"]) == port
                and x.get("kind") != me.get("kind")):
            return x["label"]
    return None


def likely_ports():
    from serial.tools import list_ports
    return [p.device for p in list_ports.comports()
            if any(k in f"{p.description} {p.manufacturer or ''}".upper()
                   for k in ("FTDI", "USB SERIAL", "USB-SERIAL", "PROLIFIC", "CH340", "CP210", "UART"))
            or any(k in p.device for k in ("ttyUSB", "usbserial", "usbmodem"))]   # Linux / macOS


def select_radio(rid, startup=False):
    """Switch which radio Radio Elmer works on (its working copy and backups)."""
    global WORK_PATH
    if not any(x["id"] == rid for x in radios()):
        raise UserError("Unknown radio.")
    with lock:
        if not startup:
            check_busy()
        S["radio"] = rid
        WORK_PATH, rt.BACKUP_DIR = radio_paths(rid)
        os.makedirs(rt.BACKUP_DIR, exist_ok=True)
        S.update(work=None, source=None, ref=None, ref_path=None, ref_time=None,
                 unlock_home=False, dirty=0.0, monitor="", job=None)
        if os.path.exists(WORK_PATH):
            try:
                S["work"] = rt.load_img(WORK_PATH)
                S["work"].get_features()        # some drivers need this before get_memory
                S["source"] = "Working copy from last time"
            except Exception:                   # noqa: BLE001
                print(f"Couldn't reopen {WORK_PATH}; starting empty.")
        S["rev"] += 1
        S["sync_note"] = None
        if not startup and not radio_port(rid):
            try:
                free = [d for d in likely_ports() if not port_owner(d, rid)]
            except Exception:                   # noqa: BLE001
                free = []
            if len(free) == 1:
                save_prefs(ports={rid: free[0]})
        a = active()
        use_service(a)
        b = base_for(a)
        if (not startup and S["work"] is not None and a.get("role") == "portable"
                and a.get("sync") and b and b["id"] != rid):
            try:
                base = other_radio_image(b["id"])
                plan, notes, changed = sync_plan(base, S["work"], rid)
                if changed:
                    apply_plan(S["work"], plan, allow_home=True)
                    save_work(edited=True)
                    S["source"] = f"Synced from {b['label']} (base) — review and send"
                S["sync_note"] = {"base": b["label"], "changed": changed, "notes": notes}
            except UserError:
                pass
            src, chg = sync_settings(rid, S["work"])
            if chg:
                save_work(edited=True)
                S["source"] = f"Synced from {b['label']} (base) and {src} (settings) — review and send"
                if S.get("sync_note"):
                    S["sync_note"]["notes"] = S["sync_note"]["notes"] + [f"Settings from {src}: {len(chg)} changed."]
    if not startup:
        save_prefs(active_radio=rid)


def trip_hi(r):
    return min(199, r.get_features().memory_bounds[1])


def need_big(what):
    if not is_big():
        raise UserError(f"{what} is only available for the BTECH UV-50X2 so far.")


# ---------------------------------------------------------------- helpers
def save_work(edited=True):
    S["work"].save_mmap(WORK_PATH)
    S["rev"] += 1
    if edited:
        S["dirty"] = time.time()


def latest_radio_backup(exclude=None):
    """Newest backup that records what was actually in the radio (other than exclude)."""
    best = None
    if os.path.isdir(rt.BACKUP_DIR):
        for name in os.listdir(rt.BACKUP_DIR):
            if re_radio_backup(name):
                p = os.path.join(rt.BACKUP_DIR, name)
                if exclude and os.path.normcase(os.path.abspath(p)) == os.path.normcase(os.path.abspath(exclude)):
                    continue
                if best is None or os.path.getmtime(p) > os.path.getmtime(best):
                    best = p
    return best


def re_radio_backup(name):
    return name.lower().endswith(".img") and any(
        t in name for t in ("-download", "-upload", "-verify"))


def mmap_bytes(r):
    return bytes(r._mmap.get_byte_compatible().get_packed())


def need_work():
    if S["work"] is None:
        raise UserError("Read the radio (or open a backup) first.")
    return S["work"]


def check_busy():
    j = S["job"]
    if j and not j["done"]:
        raise UserError(f"Busy: {j['name']} in progress.")


def check_home(numbers):
    hit = sorted(n for n in numbers if n in rt.HOME_RANGE)
    if hit and not S["unlock_home"]:
        raise UserError(f"Channels {hit} are home channels and are locked. "
                        "Tick 'Unlock home channels' first if you mean it.")


def mem_dict(m):
    d = {"number": m.number, "empty": m.empty}
    if m.empty:
        return d
    d.update(freq=round(m.freq / 1e6, 6), name=m.name.rstrip(),
             duplex=m.duplex, offset=round(m.offset / 1e6, 6),
             tmode=m.tmode, rtone=m.rtone, ctone=m.ctone, dtcs=m.dtcs,
             mode=m.mode, power=str(m.power) if m.power else "",
             skip=m.skip == "S",
             tx_ok=m.duplex != "off")
    return d


def features(r):
    f = r.get_features()
    lo, hi = f.memory_bounds
    return {"bounds": [lo, hi], "name_length": f.valid_name_length,
            "tones": list(f.valid_tones), "tone_modes": TONE_MODES,
            "modes": list(f.valid_modes),
            "powers": [str(p) for p in f.valid_power_levels],
            "bands": [[a / 1e6, b / 1e6] for a, b in f.valid_bands],
            "ham_tx": [[a / 1e6, b / 1e6] for a, b in rt.tx_ranges()],
            "home": [rt.HOME_RANGE.start, rt.HOME_RANGE.stop - 1],
            "trip": [100, min(199, hi)], "big": is_big(),
            "model": f"{r.VENDOR} {r.MODEL} {getattr(r, 'VARIANT', '')}".strip()}


def all_mems(r):
    lo, hi = r.get_features().memory_bounds
    return [r.get_memory(i) for i in range(lo, hi + 1)]


# ------------------------------------------------------------- settings
def setting_value(s):
    if len(s) != 1:
        return {"kind": "multi", "value": ", ".join(str(v) for v in s.value),
                "mutable": False}
    v = s.value
    out = {"mutable": bool(v.get_mutable())}
    if isinstance(v, rs.RadioSettingValueBoolean):
        out.update(kind="bool", value=bool(v.get_value()))
    elif isinstance(v, rs.RadioSettingValueList):
        out.update(kind="list", value=str(v.get_value()),
                   options=[str(o) for o in v.get_options()])
    elif isinstance(v, rs.RadioSettingValueInteger):
        out.update(kind="int", value=v.get_value(), min=v.get_min(),
                   max=v.get_max(), step=v.get_step())
    elif isinstance(v, rs.RadioSettingValueFloat):
        out.update(kind="float", value=v.get_value(), min=v.get_min(),
                   max=v.get_max())
    elif isinstance(v, rs.RadioSettingValueString):
        out.update(kind="str", value=str(v.get_value()).rstrip(),
                   maxlength=getattr(v, "_maxlength", None))
    else:
        out.update(kind="other", value=str(v), mutable=False)
    return out


def settings_tree(group, path=()):
    out = []
    for e in group:
        p = list(path) + [e.get_name()]
        if isinstance(e, rs.RadioSetting):
            item = {"type": "setting", "path": p, "label": e.get_shortname()}
            item.update(setting_value(e))
            out.append(item)
        else:
            out.append({"type": "group", "path": p, "label": e.get_shortname(),
                        "children": settings_tree(e, p)})
    return out


def find_setting(group, path):
    node = group
    for name in path:
        match = None
        for e in node:
            if e.get_name() == name:
                match = e
                break
        if match is None:
            raise UserError(f"Unknown setting {'/'.join(path)}")
        node = match
    if not isinstance(node, rs.RadioSetting):
        raise UserError("That is a group, not a setting.")
    return node


# ----------------------------------------------------------------- diff
def compute_diff():
    work, ref = S["work"], S["ref"]
    chans, sets = [], []
    if work is not None and ref is not None:
        chans, sets = rx.diff_radios(ref, work)
    h = hashlib.sha256()
    if work is not None:
        h.update(mmap_bytes(work))
    h.update(str(S["ref_path"]).encode())
    return {"channels": chans, "settings": sets,
            "count": len(chans) + len(sets), "token": h.hexdigest()[:32]}


# ------------------------------------------------------------- channels
def spec_to_mem(r, spec, merge=True):
    """Validate a channel edit with radio_tool's rules; return (mem, notes)."""
    s = dict(spec)
    if s.get("tone_mode", "") == "":
        s.pop("tone", None)
    if s.get("duplex") not in ("+", "-"):
        s["offset"] = 0
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            m = rt.build_mem(r, s)
    except (ValueError, KeyError, StopIteration) as e:
        raise UserError(str(e) or "Invalid channel")
    notes = [line.replace("note: ", "") for line in buf.getvalue().splitlines()]
    lo, hi = r.get_features().memory_bounds
    if not lo <= m.number <= hi:
        raise UserError(f"Channel {m.number} doesn't exist on this radio (it has {lo}–{hi}).")
    old = r.get_memory(m.number)
    if merge and not old.empty:             # keep driver-specific extras
        for f in ("freq", "name", "duplex", "offset", "tmode", "rtone",
                  "ctone", "mode", "power", "skip"):
            setattr(old, f, getattr(m, f))
        m = old
    msgs = r.validate_memory(m)
    errs = [str(x) for x in msgs if isinstance(x, chirp_common.ValidationError)]
    if errs:
        raise UserError("; ".join(errs))
    notes += [f"ch {m.number}: {x}" for x in msgs]
    return m, notes


def apply_plan(r, plan, allow_home=False):
    """Same behaviour as `radio_tool.py apply`, on the working copy."""
    lo_b, hi_b = r.get_features().memory_bounds
    fit_notes = []
    clear = [(max(int(a), lo_b), min(int(b), hi_b)) for a, b in plan.get("clear", [])
             if int(a) <= hi_b]
    chans = list(plan.get("channels", []))
    if any(int(c["channel"]) > hi_b for c in chans):
        # smaller radio (e.g. UV-5R, 0-127): pack trip channels 100+ into 100..hi
        keep = [c for c in chans if int(c["channel"]) < 100]
        trip = sorted((c for c in chans if int(c["channel"]) >= 100), key=lambda c: int(c["channel"]))
        room = max(0, hi_b - 100 + 1)
        packed = [dict(c, channel=100 + i) for i, c in enumerate(trip[:room])]
        if len(trip) > room:
            fit_notes.append(f"This radio's trip block is 100–{hi_b} ({room} channels); "
                             f"left out {len(trip) - room}: " +
                             ", ".join(str(c.get("name") or c["freq"]) for c in trip[room:][:10]) +
                             (" …" if len(trip) - room > 10 else ""))
        elif trip and any(int(c["channel"]) != 100 + i for i, c in enumerate(trip)):
            fit_notes.append(f"Trip channels renumbered to fit 100–{hi_b}.")
        chans = keep + packed
    touched = {int(c["channel"]) for c in chans}
    for lo, hi in clear:
        touched.update(range(int(lo), int(hi) + 1))
    touched.update(int(n) for n in plan.get("skip", []) + plan.get("unskip", [])
                   if int(n) in rt.HOME_RANGE)
    if not allow_home:
        check_home(touched)
    cleared = {n for lo, hi in clear for n in range(int(lo), int(hi) + 1)}
    built, notes = [], []
    for spec in chans:                      # validate everything first
        built.append(spec_to_mem(r, spec, merge=int(spec["channel"]) not in cleared))
    for n in cleared:
        r.erase_memory(n)
    for m, n in built:
        r.set_memory(m)
        notes += n
    notes += fit_notes
    for key, val in (("skip", "S"), ("unskip", "")):
        for n in plan.get(key, []):
            m = r.get_memory(int(n))
            if not m.empty:
                m.skip = val
                r.set_memory(m)
    if cleared:
        notes += fix_display_channels(r)
    return notes


DISPLAY_CHANNELS = {"MR A Channel": "A side (top line)", "MR B Channel": "B side (bottom line)"}


def fix_display_channels(r):
    """Radios like the UV-5R remember which channel each display line shows. If that channel is
    now empty the radio moves itself to the next one, which then shows up as a difference after
    sending. Move it ourselves, to the next programmed channel (as the radio would)."""
    try:
        st = r.get_settings()
    except Exception:                       # noqa: BLE001
        return []
    lo, hi = r.get_features().memory_bounds
    used = [n for n in range(lo, hi + 1) if not r.get_memory(n).empty]
    if not used:
        return []
    notes, changed = [], False

    def walk(group):
        nonlocal changed
        for e in group:
            if not isinstance(e, rs.RadioSetting):
                walk(e)
                continue
            side = DISPLAY_CHANNELS.get(e.get_shortname())
            if not side or not isinstance(e.value, rs.RadioSettingValueInteger):
                continue
            n = int(e.value)
            if lo <= n <= hi and n not in used:
                new = next((u for u in used if u > n), used[0])
                e.value.set_value(new)
                changed = True
                m = r.get_memory(new)
                notes.append(f"The {side} was on channel {n}, which is now empty; it now starts on "
                             f"{new} ({(m.name or '').strip() or m.freq / 1e6}).")
    walk(st)
    if changed:
        r.set_settings(st)
    return notes


# ------------------------------------------------------------ radio I/O
def friendly_io_error(e):
    msg = str(e)
    if isinstance(e, PermissionError) or "Access is denied" in msg or "PermissionError" in msg:
        return ("The COM port is busy. Close the CHIRP app (or anything else "
                "using the cable) and try again.")
    if "could not open port" in msg or "FileNotFoundError" in msg:
        return "That COM port isn't there. Check the cable and refresh the port list."
    return (f"{msg}\n\nChecks: programming cable pushed fully into the radio's "
            "programming jack, radio turned on, right COM port, CHIRP app closed.")


def run_job(name, fn, auto=False):
    with lock:
        check_busy()
        S["job_seq"] = S.get("job_seq", 0) + 1
        S["job"] = {"name": name, "cur": 0, "max": 100, "msg": "Starting",
                    "done": False, "error": None, "result": None, "auto": auto,
                    "id": S["job_seq"]}
    job = S["job"]

    def status(st):
        job.update(cur=st.cur, max=st.max or 100, msg=st.msg)

    def target():
        try:
            job["result"] = fn(status)
            LOG.info("%s: done (%s)", name, active().get("model") or active().get("kind"))
        except Exception as e:              # noqa: BLE001 - shown to the user
            if not auto:
                log_error(f"{name} failed")
            else:
                LOG.info("%s (automatic): %s", name, e)
            job["error"] = friendly_io_error(e)
            job["raw_error"] = str(e)
        finally:
            job["done"] = True
            S["io_done"] = time.time()      # the radio needs a rest before the next automatic try
            S["rev"] += 1
    threading.Thread(target=target, daemon=True).start()


def say_status(status, msg):
    status(type("St", (), {"cur": 0, "max": 100, "msg": msg})())


def _read_radio(port, rclass, status, tag="download"):
    """Clone the radio into a new backup file; return (path, radio)."""
    pipe = rt.open_serial(port, rclass)
    try:
        radio = rclass(pipe)
        radio.status_fn = status
        radio.sync_in()
    finally:
        pipe.close()
    path = rt.backup_name(tag)
    radio.save_mmap(path)
    return path, rt.load_img(path)


def _write_and_verify(port, rclass, image, status):
    """Send `image` to the radio, then read it back and compare."""
    sending = rt.backup_name("sending")
    image.save_mmap(sending)
    for attempt, wait in enumerate((0, 3, 5), 1):
        if wait:
            say_status(status, f"The radio didn't answer yet; trying again in {wait}s ({attempt}/3)")
            time.sleep(wait)
        pipe = rt.open_serial(port, rclass)
        try:
            radio = rclass(pipe)
            radio.status_fn = status
            radio.load_mmap(sending)
            radio.sync_out()
            break
        except errors.RadioError as e:
            if attempt == 3 or "no response" not in str(e).lower():
                raise
        finally:
            pipe.close()
    sent = sending.replace("-sending", "-upload")   # only now is it in the radio
    replace_file(sending, sent)
    with lock:
        S["ref"] = rt.load_img(sent)
        S["ref_path"], S["ref_time"] = sent, time.time()
    result = {"backup": os.path.basename(sent)}
    # The UV-50X2 reboots itself after an upload, so give it time and retry.
    last_err = None
    for attempt, wait in enumerate((6, 6, 10), 1):
        say_status(status, f"Waiting for the radio to restart, then reading back ({attempt}/3)")
        time.sleep(wait)
        try:
            check, back = _read_radio(port, rclass, status, "verify")
            chans, sets = rx.diff_radios(S["ref"], back)
            result["verified"] = not chans and not sets
            result["mismatch"] = [c["number"] for c in chans] + [s["label"] for s in sets]
            with lock:
                S["ref"], S["ref_path"], S["ref_time"] = back, check, time.time()
            return result
        except Exception as e:          # noqa: BLE001 - radio still rebooting
            last_err = e
    result["verified"] = None
    result["verify_error"] = friendly_io_error(last_err)
    return result


# ------------------------------------------------------ name tags (several radios of one model)
# Radios of the same model (two UV-5Rs) share one cable and look identical to it. Radio Elmer
# writes each one's name into its power-on message ("UV-5R" / "#1"), so it can tell which
# radio it has just read, and you can see it when you turn the radio on.
TAG_LINES = ("poweron_msg.line1", "poweron_msg.line2")
TAG_LEN = 7


def siblings(rid):
    """The other radios of the same model as rid."""
    me = next((x for x in radios() if x["id"] == rid), None)
    if not me or me.get("kind") == "uv50x2":
        return []
    return [x for x in radios() if x["id"] != rid and x.get("kind") == me.get("kind")
            and x.get("model") == me.get("model")]


def tag_text(label):
    """A radio's name as the two 7-character lines of its power-on message."""
    import re
    words = re.sub(r"[^A-Za-z0-9 #\-./+]", " ", str(label).replace("'", "").replace("’", "")).split()
    lines = ["", ""]
    i = 0
    for w in words:
        while w and i < 2:
            room = TAG_LEN - len(lines[i]) - (1 if lines[i] else 0)
            if len(w) <= room:
                lines[i] = (lines[i] + " " + w).strip()
                w = ""
            elif not lines[i]:
                lines[i], w = w[:TAG_LEN], w[TAG_LEN:]
                i += 1
            else:
                i += 1
    return (lines[0], lines[1])


def _setting_named(group, name):
    for e in group:
        if isinstance(e, rs.RadioSetting):
            if e.get_name() == name:
                return e
        else:
            found = _setting_named(e, name)
            if found is not None:
                return found
    return None


def read_tag(r):
    """The radio's name tag (power-on message lines), or None if this model has no such setting."""
    try:
        st = r.get_settings()
    except Exception:                       # noqa: BLE001
        return None
    els = [_setting_named(st, n) for n in TAG_LINES]
    if any(e is None for e in els):
        return None
    return tuple(str(e.value).strip() for e in els)


def apply_tag(r, label):
    """Put label in the radio's power-on message and show it at power-on. True if anything changed."""
    want = tag_text(label)
    st = r.get_settings()
    # "ponmsg" on the UV-5R, "settings.ponmsg" on the BTECH GMRS-V2 and similar models
    show = _setting_named(st, "ponmsg") or _setting_named(st, "settings.ponmsg")
    showing = show is None or str(show.value) == "Message"
    if read_tag(r) == want and showing:
        return False
    for name, text in zip(TAG_LINES, want):
        _setting_named(st, name).value.set_value(text.ljust(TAG_LEN))
    if not showing:
        try:
            show.value.set_value("Message")
        except Exception:                   # noqa: BLE001 - not every firmware offers it
            pass
    r.set_settings(st)
    return True


def whose_tag(r, rid):
    """(radio, tag) for the radio among rid and its siblings whose name tag r carries."""
    tag = read_tag(r)
    if tag is None or not any(tag):
        return None, tag
    me = next(x for x in radios() if x["id"] == rid)
    return next((x for x in [me] + siblings(rid) if tag_text(x["label"]) == tag), None), tag


def _which_radio(fresh, backup):
    """After a read: if the name tag says this is another radio of the same model, switch to it
    (and file the new backup with that radio). Returns (backup path, notes for the page)."""
    import shutil
    rid = S["radio"]
    if is_big() or not siblings(rid):
        return backup, {}
    who, tag = whose_tag(fresh, rid)
    if tag is None:
        return backup, {"untaggable": True, "as": active()["label"]}
    if who is None:
        return backup, {"untagged": True, "as": active()["label"]}
    if who["id"] == rid:
        return backup, {"identified": who["label"]}
    was = active()["label"]
    job = S.get("job")
    select_radio(who["id"], startup=True)
    S["job"] = job                          # keep the running job visible to the page
    save_prefs(active_radio=who["id"])
    moved = os.path.join(rt.BACKUP_DIR, os.path.basename(backup))
    shutil.move(backup, moved)              # the backup belongs to this radio (kept, not deleted)
    return moved, {"identified": who["label"], "switched_from": was}


# ------------------------------------------------ settings shared by radios of one model
# A portable in sync can also take its settings (squelch, beeps, display, VFO/channel mode...)
# from another radio of the same model, e.g. UV-5R #2 from UV-5R #1. Settings that belong to
# one radio are never copied: name tags, factory calibration, band limits and ID codes.
import re as _re
SETTINGS_SKIP = _re.compile(r"service|calibrat|factory|limit|power-on message|poweron|ponmsg|firmware|"
                            r"serial|range override|allrange|\bani\b|\bid\b|password", _re.I)


def _flat_settings(group, path=()):
    for e in group:
        if isinstance(e, rs.RadioSetting):
            yield path, e
        else:
            yield from _flat_settings(e, path + (e.get_shortname(),))


START_MANAGED = _re.compile(r"^(VFO/MR( [A-D])? mode|MR [A-D] channel|VFO [A-D] frequency)$", _re.I)


def settings_source(rid):
    """The radio whose settings rid copies when it syncs (same model), or None."""
    me = next((x for x in radios() if x["id"] == rid), None)
    if not me or me.get("role") != "portable" or not me.get("sync"):
        return None
    sibs = siblings(rid)
    if not sibs:
        return None
    pick = me.get("settings_from")
    if pick == "":
        return None                         # keeps its own settings
    if pick:
        return next((x for x in sibs if x["id"] == pick), None)
    first = next(x for x in radios() if x["id"] == rid or any(x["id"] == y["id"] for y in sibs))
    return None if first["id"] == rid else first


def copy_settings(src, dst, apply=True):
    """Settings of src (same model) that differ in dst, as "Group > Setting: value" lines.
    With apply, dst takes them."""
    want = {e.get_name(): e for _, e in _flat_settings(src.get_settings())}
    start_managed = safe_start_prefs()["on"]      # those are set by the start-up position instead
    st = dst.get_settings()
    out = []
    for path, e in _flat_settings(st):
        label = " > ".join(path + (e.get_shortname(),))
        if (not e.value.get_mutable() or SETTINGS_SKIP.search(label) or SETTINGS_SKIP.search(e.get_name())
                or (start_managed and START_MANAGED.match(e.get_shortname()))):
            continue
        s_ = want.get(e.get_name())
        if s_ is None or str(s_.value) == str(e.value):
            continue
        if apply:
            try:
                e.value.set_value(s_.value.get_value())
            except Exception:               # noqa: BLE001 - leave anything the driver refuses
                continue
        out.append(f"{label}: {str(s_.value).strip()}")
    if apply and out:
        dst.set_settings(st)
    return out


def sync_settings(rid, r, apply=True):
    """(source label, settings changed) for a portable that takes another radio's settings."""
    src = settings_source(rid)
    if not src:
        return None, []
    try:
        img = radio_image(src["id"])
    except UserError:
        return src["label"], []
    if (img.VENDOR, img.MODEL) != (r.VENDOR, r.MODEL):
        return src["label"], []
    changed = copy_settings(img, r, apply)
    if apply and changed:
        fix_display_channels(r)
    return src["label"], changed


# ------------------------------------------------------------- start-up position
# Radios come back on whatever they were left on; none of ours has a "start on channel X"
# setting. So each time a radio is read, Radio Elmer puts it back in a safe place (sent with the
# next Send): channel mode on every line, line A and line B on chosen channels, and frequency
# mode parked on simplex you're licensed for, never somewhere you may not transmit.
SAFE_START_DEFAULT = {"on": True, "a": 0, "b": 20, "vfo_2m": "146.520000", "vfo_70": "446.000000"}


def safe_start_prefs():
    d = dict(SAFE_START_DEFAULT)
    d.update({k: v for k, v in (load_prefs().get("safe_start") or {}).items() if k in d})
    return d


def apply_safe_start(r):
    """Put r in the start-up position. Returns "Setting: value" lines for what changed."""
    p = safe_start_prefs()
    if not p["on"]:
        return []
    try:
        st = r.get_settings()
    except Exception:                       # noqa: BLE001
        return []
    lo, hi = r.get_features().memory_bounds
    used = {n for n in range(lo, hi + 1) if not r.get_memory(n).empty}
    out = []
    for path, e in _flat_settings(st):
        v, sn = e.value, e.get_shortname()
        if not v.get_mutable():
            continue
        label = " > ".join(path + (sn,))
        if _re.match(r"^VFO/MR( [A-D])? mode$", sn, _re.I):
            if isinstance(v, rs.RadioSettingValueList) and "Channel" in v.get_options() and str(v) != "Channel":
                v.set_value("Channel")
                out.append(f"{label}: Channel")
            continue
        m = _re.match(r"^MR ([A-D]) channel$", sn, _re.I)
        if m and isinstance(v, rs.RadioSettingValueInteger):
            want = {"A": p["a"], "B": p["b"]}.get(m.group(1).upper())
            if want is not None and int(want) in used and int(v) != int(want):
                v.set_value(int(want))
                ch = r.get_memory(int(want))
                out.append(f"{label}: {want} ({(ch.name or '').strip() or ch.freq / 1e6})")
            continue
        m = _re.match(r"^VFO ([A-D]) frequency$", sn, _re.I)
        if m:
            try:
                hz = int(round(float(str(v).strip()) * 1e6))
            except ValueError:
                continue
            if not rt.licence_problem(hz, hz, "", "FM"):
                continue
            for cand in ((p["vfo_2m"], p["vfo_70"]) if m.group(1).upper() in "AC" else (p["vfo_70"], p["vfo_2m"])):
                try:
                    v.set_value(str(cand) if isinstance(v, rs.RadioSettingValueString) else float(cand))
                    out.append(f"{label}: {float(cand):.3f} (was {hz / 1e6:.3f}, outside your licence)")
                    break
                except Exception:           # noqa: BLE001 - band not on this radio/VFO
                    continue
    if out:
        try:
            r.set_settings(st)
        except Exception as e:              # noqa: BLE001
            LOG.info("Start-up position not applied: %s", e)
            return []
    return out


def api_safe_start(b):
    """GET the start-up position (with the current radio's channel names); POST to change it."""
    if b:
        cur = safe_start_prefs()
        if "on" in b:
            cur["on"] = bool(b["on"])
        for k in ("a", "b"):
            if k in b:
                try:
                    cur[k] = max(0, min(999, int(b[k])))
                except (TypeError, ValueError):
                    raise UserError("Start-up channels are channel numbers, like 0 or 20.")
        save_prefs(safe_start=cur)
    p = safe_start_prefs()
    names = {}
    if S["work"] is not None:
        for k in ("a", "b"):
            try:
                m = S["work"].get_memory(int(p[k]))
                names[k] = "(empty on this radio)" if m.empty else f"{(m.name or '').strip() or ''} {m.freq / 1e6:.4f}".strip()
            except Exception:               # noqa: BLE001
                names[k] = "(not on this radio)"
    return dict(p, names=names, radio=active()["label"] if radios() else "")


def _after_read_tag_and_sync():
    """Name-tag a radio that has same-model siblings, and bring a synced portable in line with
    the base. Changes the working copy only; you review and send."""
    out = {}
    a = active()
    if not is_big() and siblings(a["id"]) and read_tag(S["work"]) is not None:
        if apply_tag(S["work"], a["label"]):
            out["tag_set"] = " / ".join(t for t in tag_text(a["label"]) if t)
            save_work(edited=True)
    b = base_for(a)
    if a.get("role") == "portable" and a.get("sync") and b and b["id"] != a["id"]:
        try:
            base = other_radio_image(b["id"])
        except UserError:
            base = None
        if base is not None:
            plan, notes, changed = sync_plan(base, S["work"], a["id"])
            if changed:
                notes = apply_plan(S["work"], plan, allow_home=True) + notes
                save_work(edited=True)
                S["source"] = f"Read from radio, then matched to {b['label']} (base) — review and send"
            out.update(synced=changed, base=b["label"], sync_notes=notes)
    src, changed = sync_settings(a["id"], S["work"])
    if changed:
        save_work(edited=True)
        out.update(settings_from=src, settings_synced=len(changed))
    start = apply_safe_start(S["work"])
    if start:
        save_work(edited=True)
        out["safe_start"] = start
    return out


def do_download(port, gen, auto=False):
    def fn(status):
        rclass = directory.get_radio(rt.MODEL_IDS[gen] if is_big() else active()["model"])
        backup, fresh = _read_radio(port, rclass, status)
        with lock:
            backup, who = _which_radio(fresh, backup)
            base_path = latest_radio_backup(exclude=backup)   # what the radio held before
            old = S["work"]
            kept = (0, 0)
            if old is not None:
                base = rt.load_img(base_path) if base_path else rt.load_img(backup)
                kept = rx.rebase(base, old, fresh)   # keep unsent edits
            S["ref"] = rt.load_img(backup)
            S["work"] = fresh
            S["ref_path"], S["ref_time"] = backup, time.time()
            if is_big():
                S["gen"] = gen
            S["source"] = "Read from radio" + (" + your unsent edits" if any(kept) else "")
            save_work(edited=any(kept))
            who.update(_after_read_tag_and_sync())
        return dict(who, backup=os.path.basename(backup), kept_channels=kept[0],
                    kept_settings=kept[1], radio=active()["label"])
    run_job("Reading radio", fn, auto=auto)


def do_upload(port, token):
    with lock:
        work = need_work()
        if S["ref"] is None:
            raise UserError("Read the radio first in this session, so the "
                            "changes can be checked against what is in it.")
        if (work.VENDOR, work.MODEL) != (S["ref"].VENDOR, S["ref"].MODEL):
            raise UserError("The working copy is for a different radio model.")
        d = compute_diff()
        if token != d["token"]:
            raise UserError("The changes were edited after you reviewed them. "
                            "Review again before sending.")
        snapshot = rt.load_img(WORK_PATH)
        rclass = type(S["ref"])
        S["dirty"] = 0

    run_job("Sending to radio", lambda status: _write_and_verify(port, rclass, snapshot, status))


LIVE_SETTLE = 3        # seconds between Live mode's read and its send (UV-5Rs need it)
LIVE_MAX_FAILS = 3     # then Live mode turns itself off instead of retrying forever


def do_live_send(port):
    """Live mode: re-read the radio, put the edits on top, check, send, verify."""
    def fn(status):
        rclass = type(S["ref"])
        say_status(status, "Reading the radio first")
        backup, fresh = _read_radio(port, rclass, status)
        with lock:
            if siblings(S["radio"]):
                who, _ = whose_tag(fresh, S["radio"])
                if who is not None and who["id"] != S["radio"]:
                    raise UserError(f"The radio on the cable is {who['label']} (its name tag says so), "
                                    f"not {active()['label']}. Live mode didn't send anything. "
                                    f"Pick {who['label']} at the top and read it.")
            n = rx.rebase(S["ref"], S["work"], fresh)
            S["ref"] = rt.load_img(backup)
            S["ref_path"], S["ref_time"] = backup, time.time()
            S["work"] = fresh
            save_work(edited=False)
            S["dirty"] = 0
            errs = [f for f in rx.health(fresh) if f["level"] == "error"]
            if not any(n):
                return {"nothing": True}
            if errs:
                S["monitor"] = "Live mode paused: fix the problems in the Check tab."
                return {"blocked": [f"{f['ch']}: {f['msg']}" for f in errs]}
            image = rt.load_img(WORK_PATH)
        say_status(status, "Giving the radio a moment after reading")
        time.sleep(LIVE_SETTLE)
        result = _write_and_verify(port, rclass, image, status)
        result["live"] = True
        return result
    run_job("Live update", fn, auto=True)


def port_present(port):
    from serial.tools import list_ports
    return any(p.device == port for p in list_ports.comports())


def monitor():
    """Background: find the radio when it's turned on; send edits in live mode."""
    last_probe = 0.0
    while True:
        time.sleep(1)
        try:
            prefs = load_prefs()
            port = active_port()
            with lock:
                j = S["job"]
                if j and not j["done"]:
                    continue
                if j and j.get("auto") and j["done"] and not j.get("seen"):
                    j["seen"] = True
                    if j["name"] == "Reading radio" and j["error"]:
                        raw = j.get("raw_error", "")
                        S["monitor"] = (f"{port} is in use by another program (close CHIRP)."
                                        if "denied" in raw.lower() or "PermissionError" in raw
                                        else "Waiting for the radio — turn it on.")
                    elif j["name"] == "Live update" and j["error"]:
                        S["live_fails"] = S.get("live_fails", 0) + 1
                        S["ref"] = None       # radio went away; find it again
                        if S["live_fails"] >= LIVE_MAX_FAILS:
                            save_prefs(live=False)
                            S["live_fails"] = 0
                            S["monitor"] = (f"Live mode turned off: the radio didn't accept {LIVE_MAX_FAILS} sends "
                                            f"in a row ({j['error'].splitlines()[0]}). Your changes are kept; "
                                            "use Send to radio… when it's ready.")
                        else:
                            S["monitor"] = "Live update didn't go through. Trying again shortly."
                    elif j["name"] == "Live update":
                        S["live_fails"] = 0
                    elif j["name"] == "Reading radio":
                        S["monitor"] = "Radio connected."
            if not port:
                S["monitor"] = "Pick the cable's COM port."
                continue
            now = time.time()
            if now - S.get("io_done", 0) < RADIO_REST:
                continue                    # let the radio recover from the last read or send
            if S["ref"] is None:
                if not prefs.get("auto_connect", True):
                    continue
                if now - last_probe < PROBE_EVERY:
                    continue
                last_probe = now
                if not port_present(port):
                    S["monitor"] = f"Cable not found on {port}."
                    continue
                do_download(port, S["gen"], auto=True)
                continue
            if prefs.get("live") and S["dirty"] and now - S["dirty"] >= LIVE_DELAY:
                with lock:
                    pending = compute_diff()["count"]
                if pending:
                    S["monitor"] = "Live: sending your changes…"
                    do_live_send(port)
                else:
                    S["dirty"] = 0
            elif prefs.get("live") and S["dirty"]:
                S["monitor"] = f"Live: sending in {int(LIVE_DELAY - (now - S['dirty'])) + 1}s…"
            elif prefs.get("live") and S["ref"] is not None and not S["monitor"].startswith("Live mode paused"):
                S["monitor"] = "Live: radio up to date." if not compute_diff()["count"] else S["monitor"]
        except UserError:
            pass
        except Exception:                   # noqa: BLE001 - keep monitoring
            log_error("background monitor")


# ------------------------------------------------------------- handlers
def api_state(_):
    with lock:
        work = S["work"]
        out = {"loaded": work is not None, "source": S["source"],
               "radio_read": S["ref"] is not None, "ref_time": S["ref_time"],
               "ref_backup": os.path.basename(S["ref_path"]) if S["ref_path"] else None,
               "gen": S["gen"], "unlock_home": S["unlock_home"], "job": S["job"],
               "radio": S["radio"], "radios": [dict(x, model_name=model_name(x)) for x in radios()],
               "big": is_big(), "port": active_port() if radios() else None,
               # the setup assistant opens until it's been finished once (a radio is optional)
               "needs_setup": not load_prefs().get("setup_done") and (not radios() or not os.path.exists(rd_paths.MARKER)),
               "sync_note": S.pop("sync_note", None),
               "prefs": load_prefs(), "rev": S["rev"], "monitor": S["monitor"],
               "me": {"call": rd_paths.callsign(), "data_dir": DATA}, "chirp_news": _chirp_news()}
        if work is not None:
            out["features"] = features(work)
            ref = {m.number: rt.fmt(m) for m in all_mems(S["ref"])} if S["ref"] else {}
            chans = []
            for m in all_mems(work):
                d = mem_dict(m)
                d["changed"] = bool(ref) and ref.get(m.number) != rt.fmt(m)
                chans.append(d)
            out["channels"] = chans
            out["pending"] = compute_diff()["count"] if S["ref"] else None
        return out


def api_ports(_):
    from serial.tools import list_ports
    ports = []
    for p in list_ports.comports():
        desc = f"{p.description} {p.manufacturer or ''}".strip()
        ports.append({"device": p.device, "desc": desc, "owner": port_owner(p.device, S["radio"]),
                      "likely": any(k in desc.upper() for k in ("FTDI", "USB SERIAL", "PROLIFIC", "CH340", "CP210"))})
    return {"ports": ports}


def api_channel(b):
    with lock:
        r = need_work()
        n = int(b["number"])
        check_home([n])
        if b.get("delete"):
            r.erase_memory(n)
            notes = []
        else:
            spec = dict(b["spec"], channel=n)
            m, notes = spec_to_mem(r, spec)
            r.set_memory(m)
        save_work()
        return {"ok": True, "notes": notes}


def api_plan(b):
    with lock:
        r = need_work()
        plan = b.get("plan")
        if isinstance(plan, str):
            try:
                plan = json.loads(plan)
            except json.JSONDecodeError as e:
                raise UserError(f"That isn't valid plan JSON: {e}")
        if not isinstance(plan, dict):
            raise UserError("Plan must be a JSON object.")
        notes = apply_plan(r, plan)
        save_work()
        return {"ok": True, "notes": notes}


def api_settings(_):
    with lock:
        return {"tree": settings_tree(need_work().get_settings())}


def api_setting(b):
    with lock:
        r = need_work()
        st = r.get_settings()
        s = find_setting(st, b["path"])
        if len(s) != 1 or not s.value.get_mutable():
            raise UserError("That setting can't be changed.")
        v = s.value
        try:
            if isinstance(v, rs.RadioSettingValueBoolean):
                v.set_value(bool(b["value"]))
            else:
                v.set_value(b["value"])
            r.set_settings(st)
        except (rs.InvalidValueError, ValueError, TypeError) as e:
            raise UserError(str(e))
        save_work()
        return {"ok": True, "value": setting_value(find_setting(r.get_settings(), b["path"]))}


def api_unlock(b):
    with lock:
        S["unlock_home"] = bool(b.get("on"))
        return {"ok": True}


def api_diff(_):
    with lock:
        if S["ref"] is None:
            raise UserError("Read the radio first in this session.")
        need_work()
        return compute_diff()


def api_download(b):
    with lock:
        check_busy()
        if not b.get("port"):
            raise UserError("Pick the cable's COM port first.")
        other = port_owner(b["port"], S["radio"])
        if other:
            raise UserError(f"{b['port']} is the {other}'s cable. Pick {active()['label']}'s cable "
                            "in the port list (or plug it in and press ↻).")
        gen = b.get("gen", "g1") if is_big() else S["gen"]
        if gen not in rt.MODEL_IDS:
            raise UserError("Unknown radio generation.")
    if is_big():
        save_prefs(gen=gen, port=b["port"])
    else:
        save_prefs(ports={S["radio"]: b["port"]})
    do_download(b["port"], gen)
    return {"ok": True}


def api_upload(b):
    if not b.get("port"):
        raise UserError("Pick the cable's COM port first.")
    other = port_owner(b["port"], S["radio"])
    if other:
        raise UserError(f"{b['port']} is the {other}'s cable, not {active()['label']}'s.")
    if b.get("confirm") is not True:
        raise UserError("Upload needs confirmation.")
    do_upload(b["port"], b.get("token"))
    return {"ok": True}


def api_revert(_):
    with lock:
        check_busy()
        if S["ref_path"] is None:
            raise UserError("Nothing to go back to: read the radio first.")
        S["work"] = rt.load_img(S["ref_path"])
        S["source"] = "What's in the radio"
        save_work(edited=False)
        S["dirty"] = 0
        return {"ok": True}


def list_backups():
    if not os.path.isdir(rt.BACKUP_DIR):
        return []
    items = []
    for name in os.listdir(rt.BACKUP_DIR):
        p = os.path.join(rt.BACKUP_DIR, name)
        if name.lower().endswith(".img") and os.path.isfile(p):
            st = os.stat(p)
            items.append({"name": name, "size": st.st_size, "mtime": st.st_mtime,
                          "kind": "sent to radio" if "-upload" in name else
                                  "read from radio" if "-download" in name else
                                  "checked after sending" if "-verify" in name else
                                  "send that didn't finish" if "-sending" in name else "saved"})
    return sorted(items, key=lambda x: x["mtime"], reverse=True)


def api_backups(_):
    extra = [{"name": os.path.basename(p), "path": "kit"} for p in
             (os.path.join(DATA, f) for f in os.listdir(DATA))
             if p.lower().endswith(".img") and os.path.basename(p) != "working.img"]
    return {"backups": list_backups(), "kit_images": extra}


def check_image(path):
    try:
        r = rt.load_img(path)
    except Exception as e:                  # noqa: BLE001
        raise UserError(f"CHIRP couldn't open that image: {e}")
    want = ("BTECH", "UV-50X2") if is_big() else (lambda c: (c.VENDOR, c.MODEL))(
        directory.get_radio(active()["model"]))
    if (r.VENDOR, r.MODEL) != want:
        raise UserError(f"That image is for a {r.VENDOR} {r.MODEL}, not the {active()['label']} "
                        f"({want[0]} {want[1]}). Pick the matching radio at the top first.")
    r.get_features()
    return r


def load_image_checked(path, label):
    S["work"], S["source"] = check_image(path), label
    save_work(edited=False)        # opening a backup is never sent automatically


def api_open(b):
    with lock:
        check_busy()
        name = os.path.basename(str(b.get("name", "")))
        base = rt.BACKUP_DIR if b.get("where") != "kit" else DATA
        path = os.path.join(base, name)
        if not name.lower().endswith(".img") or not os.path.isfile(path):
            raise UserError("No such image.")
        load_image_checked(path, f"Opened {name}")
        return {"ok": True}


def api_open_upload(raw, filename):
    with lock:
        check_busy()
        if len(raw) > 2_000_000:
            raise UserError("That file is too big to be a radio image.")
        safe = "".join(c for c in os.path.basename(filename) if c.isalnum() or c in "._-")[:60]
        tmp = os.path.join(DATA, ".import-check.img")
        with open(tmp, "wb") as f:
            f.write(raw)
        try:
            check_image(tmp)
            path = rt.backup_name("imported-" + os.path.splitext(safe)[0])
            replace_file(tmp, path)           # keep a copy of what was opened
        finally:
            if os.path.exists(tmp):
                os.remove(tmp)
        load_image_checked(path, f"Opened {filename}")
        return {"ok": True}


def api_kit_plan(_):
    p = os.path.join(DATA, "plan.json")
    if not os.path.isfile(p):
        raise UserError(f"No plan.json in your Radio Elmer folder ({DATA}) yet.")
    with open(p, encoding="utf-8") as f:
        return {"text": f.read()}


# ------------------------------------------------------------ extra tools
def edit(fn):
    """Run fn(radio) on the working copy under the lock, then save it.

    Edits are allowed while the radio is being read or written: reads merge
    the working copy's edits, and sends work from a snapshot.
    """
    with lock:
        r = need_work()
        out = fn(r) or {}
        save_work()
        return dict({"ok": True}, **out)


def api_health(_):
    with lock:
        return {"findings": rx.health(need_work())}


def home_weather_specs():
    """Weather block for home: nearest NOAA stations first, else the standard 7."""
    try:
        stations = rx.find_weather(station()["home"])["stations"]
    except Exception:                       # noqa: BLE001 - offline is fine
        stations = []
    return rx.weather_specs(stations)


def _fix(r, finding, weather_cache):
    if finding["code"] == "wx_freq" and weather_cache.get("specs") is None:
        weather_cache["specs"] = home_weather_specs()
    reach = rx.reach_by_freq(load_reach().get(station()["key"], {}))
    return rx.apply_fix(r, finding, weather_cache.get("specs"), reach)


def api_fix(b):
    """Fix one finding (by code + channel). Home channels need home_ok."""
    code, ch = b.get("code"), b.get("ch")

    def fn(r):
        for f in rx.health(r):
            if f["code"] == code and str(f["ch"]) == str(ch) and f["fix"]:
                if f["home"] and not (b.get("home_ok") or S["unlock_home"]):
                    raise UserError("That's a home channel; confirm to change it.")
                return {"notes": [_fix(r, f, {})]}
        raise UserError("That problem is already gone, or has no automatic fix.")
    return edit(fn)


def api_fix_all(_):
    """Fix everything that has an automatic fix, except home channels (unless unlocked)."""
    def fn(r):
        notes, tried, cache, skipped_home = [], set(), {}, 0
        for _ in range(100):
            todo = [f for f in rx.health(r) if f["fix"] and (f["code"], str(f["ch"])) not in tried]
            if not S["unlock_home"]:
                skipped_home = sum(1 for f in todo if f["home"])
                todo = [f for f in todo if not f["home"]]
            if not todo:
                break
            todo.sort(key=lambda f: f["code"] != "wx_freq")   # rebuild weather first
            f = todo[0]
            tried.add((f["code"], str(f["ch"])))
            try:
                notes.append(_fix(r, f, cache))
            except (rx.LookupError_, UserError) as e:
                notes.append(f"{f['ch']}: {e}")
        if skipped_home:
            notes.append(f"Left {skipped_home} home-channel item(s) for you — use their Fix buttons.")
        return {"notes": notes, "fixed": len(tried)}
    return edit(fn)


def api_move(b):
    op = b.get("op")
    if op not in ("copy", "move", "swap"):
        raise UserError("Unknown channel operation.")
    src, dst, count = int(b["src"]), int(b["dst"]), int(b.get("count", 1))
    if op == "swap":
        count = 1

    def fn(r):
        check_home(rx.touched_by_move(op, src, dst, count))
        rx.move_channels(r, op, src, dst, count)
    return edit(fn)


def api_bulk(b):
    nums = sorted({int(n) for n in b.get("numbers", [])})
    action, value = b.get("action"), b.get("value")
    if not nums:
        raise UserError("Select some channels first.")

    def fn(r):
        check_home(nums)
        f = r.get_features()
        if action not in ("delete", "power", "skip", "mode", "rx_only"):
            raise UserError("Unknown bulk action.")
        if action == "power" and value not in [str(p) for p in f.valid_power_levels]:
            raise UserError("Unknown power level.")
        if action == "mode" and value not in f.valid_modes:
            raise UserError("Unknown mode.")
        for n in nums:
            m = r.get_memory(n)
            if m.empty:
                continue
            if action == "delete":
                r.erase_memory(n)
                continue
            if action == "power":
                m.power = next(p for p in f.valid_power_levels if str(p) == value)
            elif action == "skip":
                m.skip = "S" if value else ""
            elif action == "mode":
                m.mode = value
            elif action == "rx_only":
                m.duplex, m.offset = "off", 0
            r.set_memory(m)
        return {"count": len(nums)}
    return edit(fn)


def api_csv(b):
    mems = rx.read_csv(b.get("text", ""))
    if b.get("preview"):
        return {"rows": [rt.fmt(m) for m in mems]}
    pick = b.get("pick")
    if pick is not None:
        mems = [mems[i] for i in pick if 0 <= i < len(mems)]
    start = int(b.get("start", 100))
    # Only frequencies the user is licensed for (NOAA weather allowed receive-only)
    skipped = [m for m in mems if rt.licence_problem(m.freq, rx.tx_freq(m), m.duplex, m.mode)]
    mems = [m for m in mems if m not in skipped]
    if not mems:
        raise UserError("None of those channels are on frequencies you're licensed for "
                        f"({rt.licensed_msg()}), so nothing was imported.")

    def fn(r):
        lo, hi = r.get_features().memory_bounds
        if start < lo or start + len(mems) - 1 > hi:
            raise UserError(f"{len(mems)} channels starting at {start} won't fit.")
        notes = apply_plan(r, {"channels": rx.csv_specs(r, mems, start)})
        if skipped:
            notes = list(notes) + [f"Skipped {len(skipped)} channel(s) you're not licensed for: " +
                                   ", ".join(f"{m.name.strip() or '?'} {m.freq / 1e6:.4f}" for m in skipped[:12]) +
                                   (" …" if len(skipped) > 12 else "")]
        return {"notes": notes}
    return edit(fn)


def trip_path(name):
    return os.path.join(TRIPS_DIR, rx.safe_name(name) + ".json")


def api_trips(_):
    out = []
    if os.path.isdir(TRIPS_DIR):
        for fn in sorted(os.listdir(TRIPS_DIR)):
            if fn.lower().endswith(".json"):
                try:
                    with open(os.path.join(TRIPS_DIR, fn), encoding="utf-8") as f:
                        p = json.load(f)
                except (OSError, ValueError):
                    continue
                out.append({"name": fn[:-5], "channels": len(p.get("channels", [])),
                            "saved": p.get("saved", ""), "description": p.get("description", "")})
    return {"trips": out}


def api_trip_save(b):
    os.makedirs(TRIPS_DIR, exist_ok=True)
    path = trip_path(b.get("name"))
    if b.get("text"):
        try:
            plan = json.loads(b["text"])
        except json.JSONDecodeError as e:
            raise UserError(f"That isn't valid plan JSON: {e}")
        plan.setdefault("saved", time.strftime("%Y-%m-%d"))
    else:
        with lock:
            w = need_work()
            plan = rx.trip_from_range(w, rx.safe_name(b.get("name")), 100, trip_hi(w))
        if not plan["channels"]:
            raise UserError("The trip block (100–199) is empty; nothing to save.")
    if os.path.exists(path) and not b.get("overwrite"):
        raise UserError("A trip with that name exists. Pick another name or overwrite it.")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(plan, f, indent=1)
    return {"ok": True, "name": os.path.basename(path)[:-5]}


def api_trip_load(b):
    path = trip_path(b.get("name"))
    if not os.path.isfile(path):
        raise UserError("No such trip.")
    with open(path, encoding="utf-8") as f:
        plan = json.load(f)
    return edit(lambda r: {"notes": apply_plan(r, plan)})


def api_trip_delete(b):
    path = trip_path(b.get("name"))
    if not os.path.isfile(path):
        raise UserError("No such trip.")
    os.remove(path)
    return {"ok": True}


def image_by_name(name):
    if name == "working":
        return need_work(), "Working copy"
    if name == "radio":
        if S["ref"] is None:
            raise UserError("Read the radio first.")
        return S["ref"], "In the radio"
    base = os.path.basename(str(name))
    path = os.path.join(rt.BACKUP_DIR, base)
    if not base.lower().endswith(".img") or not os.path.isfile(path):
        raise UserError(f"No backup called {base}.")
    return check_image(path), base


def api_compare(b):
    with lock:
        a, la = image_by_name(b.get("a"))
        c, lc = image_by_name(b.get("b"))
        chans, sets = rx.diff_radios(a, c)
        return {"a": la, "b": lc, "channels": chans, "settings": sets}


REACH_PATH = os.path.join(DATA, "reach_log.json")
EQUIP_PATH = os.path.join(DATA, "station_equipment.json")

# Starting equipment list for a new station (each user edits theirs in the Equipment
# tab; saved to station_equipment.json in their Radio Elmer folder).
# Connectors: "female" = socket (SO-239), "male" = plug (PL-259).
EQUIP_DEFAULT = {
    "chain": "Radio (SO-239) → short jumper (PL-259/PL-259) → SWR meter → coax (PL-259/PL-259) → antenna",
    "swr": {"2m": "", "70cm": "", "date": "", "antenna": ""},
    "swr_history": [],
    "items": [
        {"item": "Radio", "model": "", "role": "Transceiver", "connectors": "", "from": "", "link": "",
         "status": "In use", "qty": 1, "notes": "Use Low power until the antenna's SWR is checked."},
        {"item": "Antenna", "model": "", "role": "For the bands you'll use (e.g. 2 m / 70 cm)", "connectors": "",
         "from": "", "link": "", "status": "To order", "qty": 1, "notes": ""},
        {"item": "Coax", "model": "", "role": "Feed line from radio to antenna; keep it short and low-loss",
         "connectors": "", "from": "", "link": "", "status": "To order", "qty": 1, "notes": ""},
        {"item": "SWR meter", "model": "", "role": "Checks the antenna before you transmit at full power",
         "connectors": "", "from": "", "link": "", "status": "If needed", "qty": 1, "notes": ""},
        {"item": "Power supply", "model": "", "role": "13.8 V DC for a mobile or base radio", "connectors": "",
         "from": "", "link": "", "status": "If needed", "qty": 1, "notes": ""},
        {"item": "Programming cable", "model": "", "role": "USB cable for your radio (FTDI chip recommended)",
         "connectors": "", "from": "", "link": "", "status": "If needed", "qty": 1, "notes": ""},
    ],
}


SWR_KEYS = ("date", "antenna", "swr2", "swr70", "w2", "w70", "note")


def _swr_history(hist):
    """Clean a list of SWR readings (newest first)."""
    out = []
    for r in hist if isinstance(hist, list) else []:
        if isinstance(r, dict):
            e = {k: str(r.get(k, "") or "").strip()[:300 if k == "note" else 200 if k == "antenna" else 20]
                 for k in SWR_KEYS}
            if e["swr2"] or e["swr70"]:
                out.append(e)
    return out[:500]


def _swr_latest(hist):
    """The summary used elsewhere (High-power check, printed sheet): each band's newest reading."""
    if not hist:
        return None
    return {"2m": next((r["swr2"] for r in hist if r["swr2"]), ""),
            "70cm": next((r["swr70"] for r in hist if r["swr70"]), ""),
            "date": hist[0]["date"], "antenna": hist[0]["antenna"]}


def load_equipment():
    try:
        with open(EQUIP_PATH, encoding="utf-8") as f:
            d = json.load(f)
    except (OSError, ValueError):
        return json.loads(json.dumps(EQUIP_DEFAULT))
    if "swr_history" not in d:          # lists from before the history: start it with the old reading
        s = d.get("swr") or {}
        d["swr_history"] = _swr_history([{"date": s.get("date"), "antenna": s.get("antenna"),
                                          "swr2": s.get("2m"), "swr70": s.get("70cm")}])
    return d


LICENSE_PATH = os.path.join(DATA, "license.json")


def _privileges():
    cls = rt.ham_class()
    return {"class": cls, "class_name": rt.CLASS_NAMES.get(cls, ""),
            "segments": [[lo, hi, k] for lo, hi, k in sorted(rt.PRIVILEGES.get(cls, []))]}   # kHz


def api_license(_b):
    """Licence details for the Licenses tab (license.json in the user's Radio Elmer folder).
    What may be transmitted comes from the licence *class* and the FCC tables in radio_tool."""
    out = {"gmrs_listen": bool(load_prefs().get("gmrs_listen")), "gmrs_licensed": rt.gmrs_licensed(),
           "licence_rule": rt.licence_rule(),
           "privileges": _privileges(), "classes": rt.CLASS_NAMES}
    try:
        with open(LICENSE_PATH, encoding="utf-8") as f:
            out["license"] = json.load(f) or None
    except (OSError, ValueError):
        out["license"] = None
    return out


def _clean_call(c):
    c = "".join(ch for ch in str(c or "").upper() if ch.isalnum())
    if not (3 <= len(c) <= 8):
        raise UserError("That doesn't look like a call sign.")
    return c


def _clean_date(d):
    import datetime
    d = str(d or "").strip()
    if not d:
        return ""
    try:
        return datetime.date.fromisoformat(d).isoformat()
    except ValueError:
        raise UserError(f"Dates look like 2031-11-04 (got {d!r}).")


def api_license_lookup(b):
    """Look an amateur call sign up (callook.info, which mirrors the FCC ULS database)."""
    call = _clean_call(b.get("call"))
    try:
        d = json.loads(_fetch(f"https://callook.info/{call}/json", timeout=15))
    except (OSError, ValueError):
        raise UserError("Couldn't reach the call sign lookup. Enter the details by hand instead.")
    if d.get("status") != "VALID":
        raise UserError(f"{call} wasn't found as a current US amateur licence. Check the call sign, or enter it by hand.")

    def iso(us):
        try:
            m, dd, y = str(us).split("/")
            return f"{int(y):04d}-{int(m):02d}-{int(dd):02d}"
        except ValueError:
            return ""
    oc = str((d.get("current") or {}).get("operClass") or "").lower()
    o = d.get("otherInfo") or {}
    return {"amateur": {"call": (d.get("current") or {}).get("callsign") or call,
                        "name": d.get("name", ""), "class": rt.CLASS_NAMES.get(oc, oc.title()),
                        "status": "Active", "type": str(d.get("type", "")).title(),
                        "granted": iso(o.get("grantDate")), "expires": iso(o.get("expiryDate")),
                        "frn": o.get("frn", ""), "checked": time.strftime("%Y-%m-%d"),
                        "source": "FCC ULS via callook.info"}}


def api_license_save(b):
    """Save (or remove) the amateur and/or GMRS licence."""
    try:
        with open(LICENSE_PATH, encoding="utf-8") as f:
            cur = json.load(f) or {}
    except (OSError, ValueError):
        cur = {}
    for kind in ("amateur", "gmrs"):
        if kind not in b:
            continue
        x = b[kind]
        if not x:
            cur.pop(kind, None)
            continue
        rec = {k: str(x.get(k, "") or "").strip()[:120] for k in
               ("name", "status", "type", "frn", "file_number", "group", "service", "source", "address")}
        rec = {k: v for k, v in rec.items() if v}
        rec["call"] = _clean_call(x.get("call"))
        rec["status"] = rec.get("status") or "Active"
        for k in ("granted", "expires", "checked"):
            v = _clean_date(x.get(k))
            if v:
                rec[k] = v
        if kind == "amateur":
            cls = str(x.get("class", "")).strip().lower().replace("amateur ", "")
            if cls not in rt.PRIVILEGES:
                raise UserError("Pick the licence class (Technician, General, Amateur Extra…).")
            rec["class"] = rt.CLASS_NAMES[cls]
        else:
            rec["service"] = rec.get("service") or "ZA - General Mobile Radio (GMRS)"
        cur[kind] = rec
    tmp = LICENSE_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(cur, f, indent=1)
    replace_file(tmp, LICENSE_PATH)
    if not rt.gmrs_licensed() and load_prefs().get("gmrs_listen"):
        save_prefs(gmrs_listen=False)
    S["rev"] += 1
    return api_license(None)


RECEIVERS_PATH = os.path.join(DATA, "web_receivers.json")
RX_TYPES = ("openwebrx", "kiwisdr", "websdr")


def api_receivers(b):
    """GET: the web receiver list. POST {"receivers": [...]}: save an edited list.
    Listening only; nothing here touches the radio."""
    if b and isinstance(b.get("receivers"), list):
        out = []
        for x in b["receivers"][:50]:
            if not isinstance(x, dict):
                continue
            url = str(x.get("url", "")).strip()[:300]
            typ = str(x.get("type", "")).lower()
            if typ not in RX_TYPES or not url.startswith(("http://", "https://")):
                raise UserError(f"Receiver {x.get('name', '?')}: needs a type ({', '.join(RX_TYPES)}) "
                                "and an http:// or https:// address.")
            bands = []
            for bd in (x.get("bands") or [])[:40]:
                try:
                    lo, hi = float(bd["lo"]), float(bd["hi"])
                except (KeyError, TypeError, ValueError):
                    continue
                if 0 < lo < hi < 10000:
                    bands.append({"name": str(bd.get("name", ""))[:40], "lo": lo, "hi": hi})
            out.append({"name": str(x.get("name", "Receiver"))[:60], "type": typ,
                        "url": url if url.endswith("/") else url + "/",
                        "location": str(x.get("location", ""))[:80],
                        "shared_band": bool(x.get("shared_band")), "bands": bands,
                        "enabled": x.get("enabled", True) is not False,
                        "lat": x.get("lat"), "lon": x.get("lon")})
        try:
            with open(RECEIVERS_PATH, encoding="utf-8") as f:
                note = json.load(f).get("note", "")
        except (OSError, ValueError):
            note = ""
        tmp = RECEIVERS_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"note": note, "receivers": out}, f, indent=1, ensure_ascii=False)
        replace_file(tmp, RECEIVERS_PATH)
        return {"ok": True, "receivers": out}
    try:
        with open(RECEIVERS_PATH, encoding="utf-8") as f:
            return {"receivers": json.load(f).get("receivers", [])}
    except (OSError, ValueError):
        return {"receivers": []}


def other_radio_image(rid):
    """Another radio's working copy (or its newest backup), for copying channels."""
    work, bdir = radio_paths(rid)
    path = work if os.path.exists(work) else None
    if path is None and os.path.isdir(bdir):
        imgs = [os.path.join(bdir, n) for n in os.listdir(bdir) if re_radio_backup(n)]
        path = max(imgs, key=os.path.getmtime) if imgs else None
    if path is None:
        raise UserError("That radio has nothing saved yet — read it first.")
    r = rt.load_img(path)
    r.get_features()
    return r


def short_name(name, n):
    """Fit a name into n characters, keeping a trailing ' U' (70 cm) marker."""
    name = name.rstrip()
    if len(name) <= n:
        return name
    return name[:n - 2].rstrip() + " U" if name.endswith(" U") else name[:n]


def mirror_specs(base, target, max_miles=None):
    """What the target should hold to match the base, where their ranges overlap. With
    max_miles, repeaters farther than that from home are left out (handhelds can't reach them)."""
    tf, bf = target.get_features(), base.get_features()
    lo, hi = tf.memory_bounds
    bands, nlen, modes = tf.valid_bands, tf.valid_name_length, tf.valid_modes
    inband = lambda f: any(a <= f < b for a, b in bands)
    specs, trip, skipped, far = [], [], [], []
    dist = {}
    if max_miles:
        try:
            dist = repeater_miles(base).get("miles", {})
        except Exception:                   # noqa: BLE001 - no listing: copy everything
            dist = {}
    for n in range(bf.memory_bounds[0], bf.memory_bounds[1] + 1):
        m = base.get_memory(n)
        if m.empty:
            continue
        tx = rx.tx_freq(m)
        if (not inband(m.freq) or (m.duplex != "off" and not inband(tx))
                or rt.licence_problem(m.freq, tx, m.duplex, m.mode)):
            skipped.append(f"{n} {m.name.strip()}")
            continue
        if max_miles and m.duplex in ("+", "-") and n in dist and dist[n]["mi"] > max_miles:
            far.append(f"{m.name.strip() or n} ({dist[n]['mi']:.0f} mi)")
            continue
        s = rx.mem_to_spec(m)
        s["name"] = short_name(s["name"], nlen)
        s["power"] = rx.power_name(target, m.power)
        if s.get("mode") not in modes:
            s["mode"] = "FM" if "FM" in modes else modes[0]
        if n >= 100:
            trip.append(s)
        elif lo <= n <= hi:
            specs.append(dict(s, channel=n))
        else:
            skipped.append(f"{n} {m.name.strip()}")
    room = max(0, min(hi, 199) - 100 + 1)
    for i, s in enumerate(trip[:room]):
        specs.append(dict(s, channel=100 + i))
    notes = []
    if far:
        notes.append(f"Left out {len(far)} repeater(s) farther than {max_miles} miles from home: " +
                     ", ".join(far[:10]) + (" …" if len(far) > 10 else ""))
    if len(trip) > room:
        notes.append(f"Trip block holds {room} here; left out {len(trip) - room}: " +
                     ", ".join(s["name"] for s in trip[room:][:10]) + (" …" if len(trip) - room > 10 else ""))
    if skipped:
        notes.append(f"Not copied ({len(skipped)}; outside this radio's range or your licence): " +
                     ", ".join(skipped[:10]) + (" …" if len(skipped) > 10 else ""))
    return specs, notes, (lo, min(hi, 199))


def _chan_key(s):
    dup = s.get("duplex") or ""
    return (round(float(s["freq"]), 5), (s.get("name") or "").strip(), dup,
            round(float(s.get("offset", 0)), 4) if dup in ("+", "-") else 0,
            s.get("tone_mode", ""), s.get("tone") if s.get("tone_mode") else None)


def sync_plan(base, target, rid=None):
    """(plan, notes, number of channels that differ) to make target match base."""
    me = next((x for x in radios() if x["id"] == rid), {}) if rid else {}
    was = rt.SERVICE
    if me:
        use_service(me)
    try:
        specs, notes, (lo, hi) = mirror_specs(base, target, me.get("max_miles"))
    finally:
        rt.SERVICE = was
    want = {int(s["channel"]): _chan_key(s) for s in specs}
    have = {}
    for n in range(lo, hi + 1):
        m = target.get_memory(n)
        if not m.empty:
            have[n] = _chan_key(rx.mem_to_spec(m))
    changed = sum(1 for n in set(want) | set(have) if want.get(n) != have.get(n))
    return {"clear": [[lo, hi]], "channels": specs}, notes, changed


def radio_image(rid):
    """Live working copy for the active radio, else that radio's saved copy."""
    if rid == S["radio"]:
        return need_work()
    return other_radio_image(rid)


def api_radios(b):
    """GET: radios with role and sync status. POST {"radios": [...]}: save labels/roles/sync."""
    if b and isinstance(b.get("radios"), list):
        cur = {x["id"]: x for x in radios()}
        out = []
        for x in b["radios"]:
            rid = str(x.get("id", ""))
            if rid not in cur:
                continue
            role = "base" if x.get("role") == "base" else "own" if x.get("role") == "own" else "portable"
            row = dict(cur[rid], label=str(x.get("label") or cur[rid]["label"])[:30],
                       role=role, sync=bool(x.get("sync")) and role == "portable")
            if "max_miles" in x:                     # handhelds: leave out repeaters farther than this
                try:
                    mm = int(x.get("max_miles") or 0)
                except (TypeError, ValueError):
                    mm = 0
                if mm > 0:
                    row["max_miles"] = mm
                else:
                    row.pop("max_miles", None)
            if "follows" in x:                       # which base station it follows ("" = the only one)
                if x.get("follows"):
                    row["follows"] = str(x["follows"])
                else:
                    row.pop("follows", None)
            if "settings_from" in x:                 # "" = its own settings, or another radio's id
                pick = x.get("settings_from")
                if pick is None:
                    row.pop("settings_from", None)
                else:
                    row["settings_from"] = str(pick)
            out.append(row)
        for x in out:                       # a radio follows a base with the same licence
            if x["role"] != "portable" or not x.get("follows"):
                continue
            f = next((y for y in out if y["id"] == x["follows"]), None)
            if f is None or f["role"] != "base":
                x.pop("follows", None)      # that radio isn't a base any more
            elif service_of(f) != service_of(x):
                raise UserError(f"{x['label']} is {'a GMRS' if service_of(x) == 'gmrs' else 'an amateur'} radio, so it "
                                f"can only follow a {SERVICE_NAME[service_of(x)]} base station, not {f['label']}.")
        for x in out:                       # twins are told apart by their name tags
            for y in siblings(x["id"]):
                y = next((o for o in out if o["id"] == y["id"]), y)
                if tag_text(y["label"]) == tag_text(x["label"]):
                    raise UserError(f"\"{x['label']}\" and \"{y['label']}\" are the same model, so Radio Elmer "
                                    "tells them apart by name. Give them names that differ, e.g. #1 and #2.")
        save_prefs(radios=out)
        S["rev"] += 1
    imgs = {}

    def base_img(bx):
        if bx["id"] not in imgs:
            try:
                imgs[bx["id"]] = radio_image(bx["id"])
            except UserError:
                imgs[bx["id"]] = None
        return imgs[bx["id"]]

    rows = []
    with lock:
        all_r = radios()
        for x in all_r:
            row = dict(x, status="", model_name=model_name(x), service=service_of(x),
                       service_name=SERVICE_NAME[service_of(x)])
            row["base_choices"] = [{"id": y["id"], "label": y["label"]} for y in bases_for(x, all_r)]
            b_ = base_for(x) if x["role"] == "portable" else None
            row["follows"] = b_["id"] if b_ else ""
            base = base_img(b_) if b_ else None
            if x["role"] == "base":
                n = sum(1 for y in all_r if y["role"] == "portable" and (base_for(y) or {}).get("id") == x["id"])
                row["status"] = (f"{ {'ham': 'Amateur', 'gmrs': 'GMRS'}[service_of(x)]} base station — "
                                 + (f"{n} radio(s) follow it" if n else "no radios follow it yet")
                                 + ("" if base_img(x) else " (not read yet)"))
            elif x["role"] == "own":
                row["status"] = "Its own channels: not synced with a base"
                rows.append(row)
                continue
            elif not b_:
                row["status"] = (f"Pick which {SERVICE_NAME[service_of(x)]} base station it follows" if row["base_choices"]
                                 else f"No {SERVICE_NAME[service_of(x)]} base station yet: make one of your "
                                      f"{SERVICE_NAME[service_of(x)]} radios a base")
            elif base is None:
                row["status"] = f"Waiting for {b_['label']} (its base) to be read"
            else:
                try:
                    img = radio_image(x["id"])
                    _, notes, changed = sync_plan(base, img, x["id"])
                    src, sdiff = sync_settings(x["id"], img, apply=False)
                    row["changed"] = changed + len(sdiff)
                    parts = ([f"{changed} channel(s) differ from {b_['label']}"] if changed else []) + \
                            ([f"{len(sdiff)} setting(s) differ from {src}"] if sdiff else [])
                    row["status"] = "; ".join(parts) or (f"In sync with {b_['label']}" + (f" and {src}" if src else ""))
                except UserError:
                    row["status"] = "Not read yet"
            row["settings_from"] = x.get("settings_from")
            row["settings_choices"] = [{"id": y["id"], "label": y["label"]} for y in siblings(x["id"])]
            row["settings_source"] = (settings_source(x["id"]) or {}).get("id", "")
            rows.append(row)
    return {"radios": rows, "active": S["radio"]}


_MODELS = None


def api_models(_b):
    """Every radio CHIRP can program by cable (clone mode), for the radio picker."""
    global _MODELS
    if _MODELS is None:
        out = []
        for rid, cls in directory.DRV_TO_RADIO.items():
            try:
                if not issubclass(cls, chirp_common.CloneModeRadio) or issubclass(cls, chirp_common.LiveRadio):
                    continue
                if getattr(cls, "VENDOR", "") in ("Generic", "Repeaterbook", "") or "CSV" in rid:
                    continue
                out.append({"id": rid, "vendor": cls.VENDOR, "model": cls.MODEL,
                            "variant": getattr(cls, "VARIANT", "") or "",
                            "tested": rid in UV50X2_MODELS or rid == "Baofeng_UV-5R"})
            except TypeError:
                continue
        _MODELS = sorted(out, key=lambda m: (m["vendor"].lower(), m["model"].lower(), m["variant"]))
    return {"models": _MODELS}


def _new_radio_id(model):
    base = "".join(c if c.isalnum() else "-" for c in model.lower()).strip("-")[:24] or "radio"
    have = {x["id"] for x in radios()}
    n = 1
    while f"{base}-{n}" in have or os.path.exists(os.path.join(DATA, "radios", f"{base}-{n}")):
        n += 1                              # never reuse a folder (it may hold old backups)
    return f"{base}-{n}"


def api_radio_add(b):
    model = str(b.get("model", ""))
    if model not in directory.DRV_TO_RADIO:
        raise UserError("Pick your radio's make and model from the list.")
    rs = radios()
    fam = service_of({"model": model})
    same = [x for x in rs if service_of(x) == fam]
    role = "base" if not same or (b.get("role") == "base") else "own" if b.get("role") == "own" else "portable"
    kind = "uv50x2" if model in UV50X2_MODELS else "generic"
    if kind == "uv50x2" and any(x.get("kind") == "uv50x2" for x in rs):
        raise UserError("Radio Elmer handles one UV-50X2 so far.")
    rid = "uv50x2" if kind == "uv50x2" and not os.path.exists(os.path.join(DATA, "working.img")) else _new_radio_id(model)
    c = directory.get_radio(model)
    label = str(b.get("label") or "").strip()[:30] or f"{c.MODEL}" + (f" #{sum(1 for x in rs if x.get('model') == model) + 1}"
                                                                     if any(x.get("model") == model for x in rs) else "")
    rs.append({"id": rid, "label": label, "kind": kind, "model": None if kind == "uv50x2" else model,
               "role": role, "sync": role == "portable"})
    if kind == "uv50x2":
        S["gen"] = "g2" if model.endswith("_G2") else "g1"
        save_prefs(gen=S["gen"])
    save_prefs(radios=rs)
    if b.get("port"):
        save_prefs(**({"port": str(b["port"])} if rid == "uv50x2" else {"ports": {rid: str(b["port"])}}))
    if S["radio"] is None or len(rs) == 1:
        select_radio(rid)
    S["rev"] += 1
    return {"ok": True, "id": rid, "radios": radios()}


def api_radio_remove(b):
    """Take a radio off the list. Its files and backups stay in the data folder."""
    rid = str(b.get("id", ""))
    rs = radios()
    if not any(x["id"] == rid for x in rs):
        raise UserError("Unknown radio.")
    with lock:
        check_busy()
        gone = next(x for x in rs if x["id"] == rid)
        rs = [x for x in rs if x["id"] != rid]
        if gone.get("role") == "base" and rs:
            rs[0] = dict(rs[0], role="base", sync=False)
        save_prefs(radios=rs)
        if S["radio"] == rid:
            if rs:
                select_radio(rs[0]["id"], startup=True)
                save_prefs(active_radio=rs[0]["id"])
            else:
                S.update(radio=None, work=None, source=None, ref=None, ref_path=None, ref_time=None)
        S["rev"] += 1
    return {"ok": True, "radios": rs, "kept": os.path.dirname(radio_paths(rid)[0])}


def api_sync(b):
    """Make one portable match the base station (its working copy; you still send it)."""
    rid = str(b.get("id", ""))
    x = next((r for r in radios() if r["id"] == rid), None)
    if not x or x.get("role") != "portable":
        raise UserError("Pick a portable radio to sync.")
    bb = base_for(x)
    if not bb:
        raise UserError(f"Pick which {SERVICE_NAME[service_of(x)]} base station {x['label']} follows first."
                        if bases_for(x) else
                        f"Make one of your {SERVICE_NAME[service_of(x)]} radios a base station first.")
    base = radio_image(bb["id"])
    def both(r):
        plan, notes, changed = sync_plan(base, r, rid)
        if changed:
            notes = apply_plan(r, plan, allow_home=True) + notes
        src, chg = sync_settings(rid, r)
        if chg:
            notes = notes + [f"Settings from {src} ({len(chg)}): " + "; ".join(chg[:12]) + (" …" if len(chg) > 12 else "")]
        return changed, len(chg), notes
    if rid == S["radio"]:
        def fn(r):
            changed, nset, notes = both(r)
            return {"changed": changed + nset, "channels": changed, "settings": nset, "notes": notes}
        return edit(fn)
    with lock:
        target = other_radio_image(rid)
        changed, nset, notes = both(target)
        if changed or nset:
            target.save_mmap(radio_paths(rid)[0])
    return {"ok": True, "changed": changed + nset, "channels": changed, "settings": nset, "notes": notes,
            "send_hint": f"Pick {x['label']} at the top and Send to radio to put it in the radio."}


def api_copy_from(b):
    """Copy home+weather (0-29) or the trip block from another radio into this one."""
    src_id, what = str(b.get("from", "")), b.get("what")
    if src_id == S["radio"]:
        raise UserError("Pick a different radio to copy from.")
    if what not in ("home", "trip"):
        raise UserError("Choose what to copy.")
    src = other_radio_image(src_id)
    s_hi = src.get_features().memory_bounds[1]

    def fn(r):
        lo, hi = (0, 29) if what == "home" else (100, min(199, s_hi))
        specs = []
        for n in range(lo, min(hi, s_hi) + 1):
            m = src.get_memory(n)
            if m.empty:
                continue
            s = rx.mem_to_spec(m)
            s["power"] = rx.power_name(r, m.power)
            if s.get("mode") not in r.get_features().valid_modes:
                s["mode"] = "FM" if "FM" in r.get_features().valid_modes else s.get("mode")
            specs.append(s)
        if not specs:
            raise UserError("Nothing to copy in that range on the other radio.")
        clear = [[0, 29]] if what == "home" else [[100, 199]]
        notes = apply_plan(r, {"clear": clear, "channels": specs})
        return {"notes": notes, "copied": len(specs)}
    return edit(fn)


# ------------------------------------------------------------ Listen: receivers + stations
RXDIR_CACHE = rd_paths.cache("rx_directory.json")
STATIONS_CACHE = rd_paths.cache("stations.json")


def _fetch(url, timeout=25, enc="utf-8"):
    import urllib.request
    req = urllib.request.Request(url, headers={"User-Agent": rd_paths.USER_AGENT + " (+https://radioelmer.org)"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode(enc, "replace")


def _cached(path, max_age, build, refresh=False):
    if not refresh and os.path.exists(path) and time.time() - os.path.getmtime(path) < max_age:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    try:
        data = build()
    except (OSError, ValueError, KeyError):
        data = None
    if not data:
        if os.path.exists(path):
            with open(path, encoding="utf-8") as f:
                return json.load(f)
        raise UserError("Couldn't download the list. Check the internet connection.")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f)
    return data


def build_rx_directory():
    """KiwiSDR receivers (own tuner each, 0-30 MHz) from the public KiwiSDR list."""
    import re as _re
    t = _fetch("http://rx.linkfanel.net/kiwisdr_com.js")
    rows = json.loads(_re.sub(r",\s*([\]}])", r"\1", t[t.index("["): t.rindex("]") + 1]))
    out = []
    for k in rows:
        if k.get("offline") == "yes" or k.get("status") != "active":
            continue
        m = _re.match(r"\(\s*([-\d.]+)\s*,\s*([-\d.]+)", k.get("gps", ""))
        url = str(k.get("url", "")).strip()
        if not m or not url.startswith("http"):
            continue
        hi = 30.0
        try:
            hi = max(int(p.partition("-")[2]) for p in str(k.get("bands", "")).split(",")) / 1e6
        except ValueError:
            pass
        out.append({"name": str(k.get("name", "KiwiSDR"))[:90], "type": "kiwisdr",
                    "url": url.rstrip("/") + "/", "lat": float(m.group(1)), "lon": float(m.group(2)),
                    "place": str(k.get("loc", ""))[:60], "hi": hi,
                    "users": int(k.get("users") or 0), "users_max": int(k.get("users_max") or 4),
                    "pwd": "pwd" in str(k.get("sdr_hw", "")).lower()})
    return {"receivers": out, "fetched": time.strftime("%Y-%m-%d %H:%M")}


def api_rx_directory(b):
    return _cached(RXDIR_CACHE, 3600, build_rx_directory, bool(b and b.get("refresh")))


def build_stations():
    """EiBi shortwave schedule (eibispace.de): frequency, UTC times, days, station, language, target."""
    import csv
    import io
    y = time.gmtime()
    season = ("a" if 4 <= y.tm_mon <= 10 else "b") + f"{(y.tm_year - (1 if y.tm_mon < 4 else 0)) % 100:02d}"
    t = _fetch(f"http://www.eibispace.de/dx/sked-{season}.csv", 40, "latin-1")
    out = []
    for r in list(csv.reader(io.StringIO(t), delimiter=";"))[1:]:
        if len(r) < 8 or not r[0].strip():
            continue
        try:
            khz = float(r[0])
            a, _, z = r[1].partition("-")
            start, stop = int(a), int(z)
        except ValueError:
            continue
        lang = r[5].strip()
        if lang.startswith("-") or khz < 150:          # utility / data / longwave codes
            continue
        out.append([khz, start, stop, r[2].strip(), r[3].strip(), r[4].strip()[:40], lang, r[6].strip()])
    return {"season": season.upper(), "fetched": time.strftime("%Y-%m-%d"), "rows": out}


def api_stations(b):
    return _cached(STATIONS_CACHE, 7 * 86400, build_stations, bool(b and b.get("refresh")))


LISTEN_LOG = os.path.join(DATA, "listen_debug.log")


def api_listen_log(b):
    """The Listen tab reports connect/close events here so problems can be diagnosed."""
    lines = [str(x)[:400] for x in (b or {}).get("lines", [])][:50]
    if lines:
        with open(LISTEN_LOG, "a", encoding="utf-8") as f:
            for ln in lines:
                f.write(time.strftime("%H:%M:%S ") + ln + "\n")
    return {"ok": True}


def api_kiwi_scan(b):
    """Seek: which frequencies in a band have a signal right now on this receiver."""
    url = str(b.get("url", ""))
    known = {r["url"] for r in (api_rx_directory(None).get("receivers") or [])}
    known |= {r["url"] for r in api_receivers(None)["receivers"]}
    if url not in known:
        raise UserError("Unknown receiver.")
    lo, hi = float(b["lo"]), float(b["hi"])
    if not (0 < lo < hi <= 32000 and hi - lo <= 3000):
        raise UserError("Band out of range.")
    try:
        return kiwi_scan.scan(url, lo, hi, float(b.get("spacing", 3)), ident=rd_paths.callsign() or "RadioElmer")
    except (OSError, ValueError) as e:
        raise UserError(f"Couldn't look at the band on that receiver ({e}).")


def api_listen_favs(b):
    """GET: favorite stations. POST {"favs": [...]}: save them."""
    if b and isinstance(b.get("favs"), list):
        favs = [{"name": str(x.get("name", ""))[:50], "khz": float(x["khz"]), "mode": str(x.get("mode", ""))[:4]}
                for x in b["favs"][:200] if isinstance(x, dict) and "khz" in x]
        save_prefs(listen_favs=favs)
    return {"favs": load_prefs().get("listen_favs", [])}


def api_equipment(b):
    """GET (empty body) returns the list; POST with {"equipment": {...}} saves it."""
    if b and isinstance(b.get("equipment"), dict):
        eq = b["equipment"]
        cur = os.path.getmtime(EQUIP_PATH) if os.path.exists(EQUIP_PATH) else 0
        if b.get("base") is not None and abs(float(b["base"]) - cur) > 0.001:
            raise UserError("Your equipment list was changed somewhere else since this page loaded. "
                            "Press F5 to reload it, then make your change again.")
        items = [{k: (str(v)[:400] if k != "qty" else int(v or 1) if str(v or 1).isdigit() else 1)
                  for k, v in it.items() if k in ("item", "model", "role", "connectors", "from",
                                                   "link", "status", "qty", "notes")}
                 for it in eq.get("items", []) if isinstance(it, dict)][:100]
        hist = _swr_history(eq.get("swr_history"))
        swr = _swr_latest(hist) or {k: str((eq.get("swr") or {}).get(k, ""))[:200 if k == "antenna" else 20]
                                    for k in ("2m", "70cm", "date", "antenna")}
        data = {"chain": str(eq.get("chain", ""))[:600], "swr": swr, "swr_history": hist, "items": items}
        tmp = EQUIP_PATH + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, indent=1, ensure_ascii=False)
        replace_file(tmp, EQUIP_PATH)
        note = None
        try:                                # good readings on both bands = SWR checked
            a, c = float(swr["2m"]), float(swr["70cm"])
            ok = a <= 1.5 and c <= 1.5
            if ok != bool(load_prefs().get("swr_ok")):
                save_prefs(swr_ok=ok)
                note = ("Both readings are 1.5 or better, so High power is OK now." if ok else
                        "A reading is above 1.5:1, so Radio Elmer keeps recommending Low power.")
        except ValueError:
            pass
        return {"ok": True, "note": note, "equipment": data, "swr_ok": bool(load_prefs().get("swr_ok")),
                "base": os.path.getmtime(EQUIP_PATH)}
    return {"equipment": load_equipment(), "swr_ok": bool(load_prefs().get("swr_ok")),
            "default": EQUIP_DEFAULT,
            "base": os.path.getmtime(EQUIP_PATH) if os.path.exists(EQUIP_PATH) else 0}


# Saved copies of the equipment list (made before a reset or restore; never deleted here)
EQUIP_SAVES = os.path.join(DATA, "equipment_saves")


def _write_equipment(data):
    tmp = EQUIP_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
    replace_file(tmp, EQUIP_PATH)


def _save_equipment_copy(why):
    """Copy the current list into equipment_saves/ before it's replaced. Returns the file name."""
    if not os.path.exists(EQUIP_PATH):
        return None
    os.makedirs(EQUIP_SAVES, exist_ok=True)
    stem = time.strftime("station_equipment-%Y%m%d-%H%M%S-") + why
    name, n = stem + ".json", 1
    while os.path.exists(os.path.join(EQUIP_SAVES, name)):
        name, n = f"{stem}-{n}.json", n + 1
    import shutil
    shutil.copy2(EQUIP_PATH, os.path.join(EQUIP_SAVES, name))
    return name


def api_equipment_reset(b):
    """Replace the item list and "how it connects" with the starter list (SWR readings kept).
    A copy of the current list is saved first."""
    if b.get("confirm") is not True:
        raise UserError("Not confirmed.")
    cur = load_equipment()
    saved = _save_equipment_copy("before-reset")
    data = {"chain": EQUIP_DEFAULT["chain"], "swr": cur.get("swr") or dict(EQUIP_DEFAULT["swr"]),
            "swr_history": cur.get("swr_history") or [],
            "items": json.loads(json.dumps(EQUIP_DEFAULT["items"]))}
    _write_equipment(data)
    return {"ok": True, "saved": saved, "folder": EQUIP_SAVES}


def api_equipment_saves(_b):
    out = []
    if os.path.isdir(EQUIP_SAVES):
        for fn in sorted(os.listdir(EQUIP_SAVES), reverse=True):
            if not fn.endswith(".json"):
                continue
            try:
                with open(os.path.join(EQUIP_SAVES, fn), encoding="utf-8") as f:
                    d = json.load(f)
                items = d.get("items") or []
                out.append({"name": fn, "when": os.path.getmtime(os.path.join(EQUIP_SAVES, fn)), "count": len(items),
                            "sample": [f"{it.get('item', '')} {('— ' + it['model']) if it.get('model') else ''}".strip()
                                       for it in items[:6]]})
            except (OSError, ValueError):
                continue
    return {"saves": out, "folder": EQUIP_SAVES}


def api_equipment_restore(b):
    name = os.path.basename(str(b.get("name", "")))
    p = os.path.join(EQUIP_SAVES, name)
    if not name.endswith(".json") or not os.path.isfile(p):
        raise UserError("That saved list isn't there any more.")
    with open(p, encoding="utf-8") as f:
        d = json.load(f)
    if not isinstance(d.get("items"), list):
        raise UserError("That file isn't an equipment list.")
    cur = load_equipment()                  # SWR readings stay as they are: they're a log, not part of the list
    saved = _save_equipment_copy("before-restore")
    _write_equipment({"chain": str(d.get("chain", "")), "swr": cur.get("swr") or d.get("swr"),
                      "swr_history": cur.get("swr_history") or [], "items": d["items"]})
    return {"ok": True, "saved": saved}


def load_reach():
    try:
        with open(REACH_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_reach(log):
    tmp = REACH_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(log, f, indent=1)
    replace_file(tmp, REACH_PATH)


def station():
    st = load_prefs().get("station") or {}
    info = rx.setup_info(st.get("setup", "indoor"))
    info["home"] = st.get("home") or ""
    return info


_MILES_INDEX = {}


def api_channel_miles(_b):
    with lock:
        work = S["work"]
    return repeater_miles(work)


def repeater_miles(work):
    """How far each programmed repeater in a radio image is from home, matched in the repeater
    listing by frequency, then call sign (from the channel name) and tone. Simplex and
    receive-only channels have no distance."""
    home = station()["home"]
    if not home:
        return {"home": "", "miles": {}}
    try:
        place = rx.parse_place(home)
        rb = {place["st"]: rx.rb_state(place["st"])} if place.get("st") else {}
        here = rx.locate(place, rb)
    except rx.LookupError_ as e:
        return {"home": home, "miles": {}, "note": str(e)}
    index = _MILES_INDEX.get(home)
    if index is None:
        index = {}
        for st_rows in rb.values():
            for r in st_rows:
                try:
                    f, lat, lon = round(float(r["Frequency"]), 4), float(r["Lat"]), float(r["Long"])
                except (KeyError, TypeError, ValueError):
                    continue
                index.setdefault(f, []).append((r, lat, lon))
        _MILES_INDEX.clear()
        _MILES_INDEX[home] = index
    out = {}
    mems = [m for m in all_mems(work)] if work is not None else []
    for m in mems:
        if m.empty or m.duplex not in ("+", "-"):
            continue
        cands = index.get(round(m.freq / 1e6, 4))
        if not cands:
            continue
        word = (m.name or "").strip().upper().split(" ")[0][:6]
        tone = m.rtone if m.tmode in ("Tone", "TSQL") else None

        def rank(c):
            r, lat, lon = c
            call = str(r.get("Callsign") or "").upper()
            same_call = bool(word) and len(word) >= 4 and (call.startswith(word) or word.startswith(call[:len(word)]))
            try:
                same_tone = tone is not None and abs(float(r.get("PL") or 0) - tone) < 0.05
            except ValueError:
                same_tone = False
            return (not same_call, not same_tone, rx.miles(here["lat"], here["lon"], lat, lon))
        best = min(cands, key=rank)
        rnk = rank(best)
        if rnk[0] and rnk[1] and rnk[2] > 75:          # nothing matches but the frequency, and it's far
            continue
        out[m.number] = {"mi": round(rnk[2], 1), "call": best[0].get("Callsign"),
                         "city": (best[0].get("Nearest City") or "").strip(),
                         "sure": not rnk[0] or not rnk[1]}
    return {"home": here.get("label", home), "miles": out}


def annotate_reach(results, setup_key, radius):
    log = load_reach().get(setup_key, {})
    for r in results:
        r["reach"] = rx.reach_class(r["miles"], radius)
        r["log"] = log.get(rx.reach_key(r["callsign"], r["freq"]))
    return results


def api_repeaters(b):
    gmrs = rt.SERVICE == "gmrs"
    out = rx.find_repeaters(b.get("places", ""), b.get("states", ""),
                            b.get("radius", 15), b.get("bands", ["2m", "70cm"]),
                            bool(b.get("open_only", True)) and not gmrs, "gmrs" if gmrs else "")
    out["service"] = "gmrs" if gmrs else "ham"
    st = station()
    annotate_reach(out["results"], st["key"], st["miles"])
    out["station"] = st
    return out


def api_station(b):
    if b:
        cur = load_prefs().get("station") or {}
        if "setup" in b:
            if b["setup"] not in rx.SETUPS:
                raise UserError("Unknown station setup.")
            cur["setup"] = b["setup"]
        if "home" in b:
            cur["home"] = str(b["home"])[:80]
        save_prefs(station=cur)
        if "swr_ok" in b:
            save_prefs(swr_ok=bool(b["swr_ok"]))
    test = load_prefs().get("range_test")
    setup = (test or {}).get("setup") or station()["key"]
    return {"station": station(), "setups": {k: {"label": v[0], "miles": v[1]}
                                             for k, v in rx.SETUPS.items()},
            "test": test, "log": load_reach().get(setup, {}),
            "swr_ok": bool(load_prefs().get("swr_ok"))}


# ------------------------------------------------------------ setup guides
# setup_guides.json in the data folder lists the user's guides:
#   {"id", "name", "kind": "built", "spec": {...}}  - made with the builder (drawn by the page)
#   {"id", "name", "kind": "html", "file": "setup_guides/x.html", "mode": ...} - a saved page
GUIDES_PATH = os.path.join(DATA, "setup_guides.json")


def load_guides():
    try:
        with open(GUIDES_PATH, encoding="utf-8") as f:
            g = json.load(f).get("guides", [])
        return [x for x in g if isinstance(x, dict) and x.get("id")]
    except (OSError, ValueError):
        return []


def save_guides(guides):
    tmp = GUIDES_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump({"guides": guides}, f, indent=1, ensure_ascii=False)
    replace_file(tmp, GUIDES_PATH)


def _safe_html(t):
    """Saved guide pages are the user's own files; still drop scripts and inline handlers."""
    import re
    t = re.sub(r"(?is)<script.*?</script>", "", t)
    t = re.sub(r"(?is)</?(iframe|object|embed)\b[^>]*>", "", t)
    return re.sub(r"""(?i)\son\w+\s*=\s*("[^"]*"|'[^']*'|[^\s>]+)""", "", t)


def api_guides(_b):
    out = []
    for g in load_guides():
        g = dict(g)
        if g.get("kind") == "html":
            p = os.path.normpath(os.path.join(DATA, str(g.get("file", ""))))
            if not p.startswith(os.path.normpath(DATA) + os.sep) or not os.path.isfile(p):
                continue
            with open(p, encoding="utf-8") as f:
                g["html"] = _safe_html(f.read())
        out.append(g)
    return {"guides": out}


def api_guide_save(b):
    g = b.get("guide") or {}
    spec = g.get("spec")
    if not isinstance(spec, dict):
        raise UserError("Nothing to save.")
    name = str(g.get("name") or "").strip()[:40]
    if not name:
        raise UserError("Give the guide a name, e.g. Home, Car or Field.")
    clean = {k: (str(v)[:600] if not isinstance(v, bool) else v) for k, v in spec.items()
             if isinstance(k, str) and len(k) < 30 and isinstance(v, (str, int, float, bool))}
    guides = load_guides()
    gid = str(g.get("id") or "")
    if not gid:
        base = "".join(c if c.isalnum() else "-" for c in name.lower()).strip("-")[:20] or "guide"
        gid, n = base, 2
        while any(x["id"] == gid for x in guides):
            gid, n = f"{base}-{n}", n + 1
    rec = {"id": gid, "name": name, "kind": "built", "spec": clean}
    for i, x in enumerate(guides):
        if x["id"] == gid:
            if x.get("kind") != "built":
                raise UserError("Saved pages can't be edited here; make a new guide instead.")
            guides[i] = rec
            break
    else:
        guides.append(rec)
    save_guides(guides)
    return {"ok": True, "id": gid}


def api_guide_remove(b):
    """Take a guide off the list (a saved page's file stays in the data folder)."""
    gid = str(b.get("id", ""))
    guides = load_guides()
    if not any(x["id"] == gid for x in guides):
        raise UserError("Unknown guide.")
    save_guides([x for x in guides if x["id"] != gid])
    return {"ok": True}


def api_home(b):
    """Set home: a "City, ST" (or "lat, lon") used for weather, repeaters and the Listen tab."""
    place = str(b.get("place", "")).strip()[:80]
    lat, lon = b.get("lat"), b.get("lon")
    try:
        p = rx.parse_place(place) if place else None
    except rx.LookupError_ as e:
        raise UserError(str(e))
    if (lat is None or lon is None) and not p:
        raise UserError("Type your town as City, ST (e.g. Waco, TX).")
    if (lat is None or lon is None) and "lat" not in p:
        try:
            p = rx.locate(p, {p["st"]: rx.rb_state(p["st"])})
        except rx.LookupError_ as e:
            # The town's position comes from the repeater list; if that can't be had, still
            # keep the town (weather and repeater searches use the name) and say what's missing.
            st = dict(load_prefs().get("station") or {})
            st["home"] = p["label"]
            save_prefs(station=st)
            S["rev"] += 1
            return {"ok": True, "home": p["label"], "lat": None, "lon": None,
                    "note": f"Saved {p['label']}, but couldn't look up where it is ({e}). "
                            "Use “Use this computer's location” or type latitude, longitude to set it for the Listen tab."}
    if lat is None or lon is None:
        lat, lon = p["lat"], p["lon"]
    lat, lon = round(float(lat), 3), round(float(lon), 3)
    name = (p or {}).get("label") or f"{lat}, {lon}"
    st = dict(load_prefs().get("station") or {})
    st["home"] = name if p else f"{lat}, {lon}"
    save_prefs(station=st, listen_home={"lat": lat, "lon": lon, "name": name.split(",")[0]})
    S["rev"] += 1
    return {"ok": True, "home": st["home"], "lat": lat, "lon": lon}


def api_range_candidates(b):
    st = station()
    home = b.get("home") or st["home"]
    radius = min(60, round(st["miles"] * 1.6))
    out = rx.find_repeaters(home, "", radius, ["2m", "70cm"], True)
    res = sorted(out["results"], key=lambda r: r["miles"])
    annotate_reach(res, st["key"], st["miles"])
    lo, hi = rx.TEST_BLOCK
    return {"results": res, "radius": radius, "station": st, "slots": hi - lo + 1,
            "places": out["places"]}


def scan_only_test(r):
    """Skip every channel outside the test block and turn quad watch off.

    Returns what to restore afterwards: channels we skipped, and the old
    multi-watch mode. Nothing is deleted.
    """
    lo, hi = rx.TEST_BLOCK
    skipped = []
    for i in range(*rx.bounds(r)):
        if lo <= i <= hi:
            continue
        m = r.get_memory(i)
        if not m.empty and m.skip != "S":
            m.skip = "S"
            r.set_memory(m)
            skipped.append(i)
    st = r.get_settings()
    tmr = rx.find_named(st, "basic", "settings.tmr")
    old_tmr = str(tmr.value) if tmr else None
    if tmr and old_tmr != "OFF":
        tmr.value.set_value("OFF")
        r.set_settings(st)
    return {"skipped": skipped, "tmr": old_tmr}


def restore_after_test(r, restore):
    """Undo scan_only_test (only channels still skipped by us are touched)."""
    for i in restore.get("skipped", []):
        m = r.get_memory(i)
        if not m.empty and m.skip == "S":
            m.skip = ""
            r.set_memory(m)
    if restore.get("tmr") and restore["tmr"] != "OFF":
        st = r.get_settings()
        tmr = rx.find_named(st, "basic", "settings.tmr")
        if tmr and str(tmr.value) == "OFF":
            tmr.value.set_value(restore["tmr"])
            r.set_settings(st)


def api_range_load(b):
    need_big("The range test (channels 150–199)")
    items = b.get("items") or []
    lo, hi = rx.TEST_BLOCK
    if not items:
        raise UserError("Tick the repeaters to test first.")

    def fn(r):
        old = load_prefs().get("range_test") or {}
        if old.get("restore"):              # a previous test is still running
            restore_after_test(r, old["restore"])
        specs, notes = rx.repeater_specs(items, lo, hi, power="Low")   # test on Low
        notes += apply_plan(r, {"clear": [[lo, hi]], "channels": specs})
        restore = scan_only_test(r) if b.get("scan_only", True) else None
        save_prefs(range_test={"setup": station()["key"], "started": time.strftime("%Y-%m-%d %H:%M"),
                               "restore": restore,
                               "items": [{"channel": s["channel"], "callsign": it["callsign"],
                                          "freq": it["freq"], "miles": it["miles"],
                                          "city": it.get("city", ""), "name": s["name"]}
                                         for s, it in zip(specs, items)]})
        if restore:
            notes.append(f"Scanning only the test channels: {len(restore['skipped'])} other "
                         "channel(s) skipped and quad watch off until you press Finish.")
        return {"notes": notes, "first": lo}
    return edit(fn)


def api_range_scan_only(_):
    """Turn on test-only scanning for a test that's already loaded."""
    test = load_prefs().get("range_test")
    if not test:
        raise UserError("No listening test is running.")
    if test.get("restore"):
        raise UserError("Already scanning only the test channels.")

    def fn(r):
        restore = scan_only_test(r)
        save_prefs(range_test=dict(test, restore=restore))
        return {"notes": [f"{len(restore['skipped'])} other channel(s) skipped and quad watch "
                          "off until you press Finish."]}
    return edit(fn)


def api_reach_mark(b):
    st = station()
    setup = b.get("setup") or st["key"]
    field = b.get("field")
    if field not in ("heard", "got_in"):
        raise UserError("Unknown mark.")
    val = b.get("value")
    if val not in (True, False, None):
        raise UserError("Mark must be yes, no or clear.")
    with lock:
        log = load_reach()
        entries = log.setdefault(setup, {})
        key = rx.reach_key(b.get("callsign"), b.get("freq"))
        e = entries.setdefault(key, {"callsign": b.get("callsign"), "freq": b.get("freq")})
        e[field] = val
        if field == "got_in" and val:
            e["heard"] = True
        e["date"] = time.strftime("%Y-%m-%d")
        save_reach(log)
    return {"ok": True, "entry": e}


def api_range_finish(b):
    test = load_prefs().get("range_test")
    if not test:
        raise UserError("No listening test is running.")
    keep = bool(b.get("keep_heard"))
    log = load_reach().get(test.get("setup") or station()["key"], {})

    def fn(r):
        removed = 0
        if test.get("restore"):
            restore_after_test(r, test["restore"])
        for it in test["items"]:
            heard = (log.get(rx.reach_key(it["callsign"], it["freq"])) or {}).get("heard")
            if not keep or not heard:
                m = r.get_memory(it["channel"])
                if not m.empty and abs(m.freq / 1e6 - float(it["freq"])) < 0.0005:
                    r.erase_memory(it["channel"])
                    removed += 1
        save_prefs(range_test=None)
        return {"removed": removed}
    return edit(fn)


def api_repeaters_add(b):
    items = b.get("items") or []
    if not items:
        raise UserError("Tick the repeaters to add first.")
    replace = b.get("replace", True)

    def fn(r):
        start = 100
        if not replace:
            used = [m.number for m in (r.get_memory(i) for i in range(100, trip_hi(r) + 1)) if not m.empty]
            start = (max(used) + 1) if used else 100
        indoor = station()["key"] in ("indoor", "window") and not load_prefs().get("swr_ok")
        specs, notes = rx.repeater_specs(items, start, trip_hi(r), power="Low" if indoor else "High")
        plan = {"channels": specs}
        if replace:
            plan["clear"] = [[100, 199]]
        return {"notes": notes + apply_plan(r, plan), "first": start}
    return edit(fn)


def api_weather(b):
    return rx.find_weather(b.get("place", ""), b.get("radius", 60))


def api_weather_apply(b):
    specs = rx.weather_specs(b.get("stations") or [])
    return edit(lambda r: {"notes": apply_plan(r, {"clear": [[20, 29]], "channels": specs})})


def low_power_advised():
    """Indoor/window antenna whose SWR hasn't been confirmed: suggest Low power."""
    return station()["key"] in ("indoor", "window") and not load_prefs().get("swr_ok")


def api_recommend(b):
    need_big("Recommended setup")
    cs = b.get("callsign")
    if cs is not None:
        save_prefs(callsign=str(cs).strip().upper()[:8])
    with lock:
        return {"recs": rx.recommendations(need_work(), load_prefs().get("callsign", ""), low_power_advised()),
                "callsign": load_prefs().get("callsign", "")}


def api_recommend_apply(b):
    need_big("Recommended setup")
    ids = set(b.get("ids") or [])
    if not ids:
        raise UserError("Tick at least one suggestion.")

    def fn(r):
        recs = [x for x in rx.recommendations(r, load_prefs().get("callsign", ""), low_power_advised())
                if x["id"] in ids]
        try:
            rx.apply_recommendations(r, recs)
        except (rs.InvalidValueError, ValueError) as e:
            raise UserError(str(e))
        return {"applied": [x["label"] for x in recs]}
    return edit(fn)


def api_windows(_):
    need_big("The four-window display")
    with lock:
        r = need_work()
        reach = rx.reach_by_freq(load_reach().get(station()["key"], {}))
        return {"state": rx.windows_state(r), "reach_tested": len(reach),
                "suggest": {"home": rx.windows_suggest(r, "home", reach),
                            "trip": rx.windows_suggest(r, "trip", reach)}}


def api_windows_apply(b):
    need_big("The four-window display")
    def fn(r):
        try:
            notes = rx.apply_windows(r, b.get("channels") or {}, b.get("main", "A"),
                                     bool(b.get("quad", True)), bool(b.get("lock_tx", True)))
        except (rs.InvalidValueError, ValueError) as e:
            raise UserError(str(e))
        return {"notes": notes}
    return edit(fn)


def api_prefs(b):
    kw = {k: b[k] for k in ("gen", "port") if k in b}
    if kw.get("port") and port_owner(kw["port"], S["radio"]):
        raise UserError(f"{kw['port']} is the {port_owner(kw['port'], S['radio'])}'s cable.")
    if "port" in kw and not is_big():
        kw["ports"] = {S["radio"]: kw.pop("port")}
    for k in ("live", "auto_connect", "gmrs_listen"):
        if k in b:
            kw[k] = bool(b[k])
    if "licence_rule" in b:
        if b["licence_rule"] not in rt.LICENCE_RULES:
            raise UserError("Unknown setting.")
        kw["licence_rule"] = b["licence_rule"]
        S["rev"] += 1
    if kw.get("gmrs_listen") and not rt.gmrs_licensed():
        raise UserError("GMRS listen-only needs an active GMRS licence in license.json.")
    if isinstance(b.get("ui"), dict):
        kw["ui"] = {str(k)[:40]: v for k, v in b["ui"].items()
                    if isinstance(v, (str, int, float, bool)) and len(str(v)) < 500}
    if kw.get("gen") and kw["gen"] not in rt.MODEL_IDS:
        raise UserError("Unknown radio generation.")
    if "gen" in kw:
        S["gen"] = kw["gen"]
    if kw.get("live"):
        S["monitor"] = ""
    save_prefs(**kw)
    return {"ok": True}


# ------------------------------------------------------------ CHIRP driver updates
def _radio_images():
    """Each radio's working copy, for checking a new CHIRP version against."""
    out = []
    for x in radios():
        p = radio_paths(x["id"])[0]
        if os.path.exists(p):
            out.append([x["label"], p])
    return out


def api_chirp(_b):
    v = chirp_update.versions()
    v["problem"] = rd_paths.CHIRP_PROBLEM
    return v


def api_chirp_check(b):
    """Look again for a newer CHIRP (normally done once at start)."""
    chirp_update.check_latest()
    time.sleep(3)                           # CHIRP's check answers in the background
    return api_chirp(None)


def _chirp_news():
    """Mention a newer CHIRP at most once a week (as CHIRP itself does)."""
    latest, mine = chirp_update.LATEST["version"], chirp_update.running_version()
    if not latest or latest == mine:
        return None
    last = load_prefs().get("chirp_notice_at") or 0
    if time.time() - last < 7 * 86400:
        return None
    return {"latest": latest, "mine": mine, "site": chirp_update.SITE}


def api_chirp_file(raw, filename):
    name = "".join(c for c in os.path.basename(filename) if c.isalnum() or c in "._-+")[:120]
    if "chirp" not in name.lower() or not name.lower().endswith((".whl", ".tar.gz", ".zip")):
        raise UserError("Pick a CHIRP package file (its name starts with chirp and ends in .whl or .tar.gz).")
    if len(raw) > 80_000_000:
        raise UserError("That file is too big to be a CHIRP package.")
    d = os.path.join(rd_paths.CHIRP_ROOT, "downloads")
    os.makedirs(d, exist_ok=True)
    path = os.path.join(d, name)
    with open(path, "wb") as f:
        f.write(raw)
    try:
        chirp_update.start(_radio_images(), path)
    except RuntimeError as e:
        raise UserError(str(e))
    return {"ok": True}


def api_chirp_use(b):
    try:
        chirp_update.use(str(b.get("id") or ""))
    except ValueError as e:
        raise UserError(str(e))
    return {"ok": True, "restart": True}


# ------------------------------------------------------------ problem reports
def load_license_raw():
    try:
        with open(LICENSE_PATH, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def api_problem_report(b):
    """Zip what's needed to look into a problem: versions, radio models, settings, recent
    logs, the Check results. Call signs, names, addresses and home location are left out."""
    import platform, zipfile
    lic_all = load_license_raw() or {}
    calls = [c for c in {rd_paths.callsign(), str((lic_all.get("gmrs") or {}).get("call", ""))} if c]

    def scrub(t):
        for c in calls:
            t = t.replace(c, "<call sign>").replace(c.lower(), "<call sign>")
        return t
    p = load_prefs()
    lines = [f"Radio Elmer {rd_paths.VERSION}",
             f"CHIRP {chirp_update.running_version()}" + (f" (installed version {rd_paths.CHIRP_ACTIVE})"
                                                         if rd_paths.CHIRP_ACTIVE else " (installed with Radio Elmer)"),
             f"Python {platform.python_version()} on {platform.platform()}",
             f"Report made {time.strftime('%Y-%m-%d %H:%M:%S')}", "", "Radios:"]
    for x in radios():
        lines.append(f"  {model_name(x)} ({x.get('kind')}, {x.get('role')})"
                     + ("  <- selected" if x["id"] == S["radio"] else ""))
    lic = lic_all.get("amateur") or {}
    lines += ["", f"Licence class: {lic.get('class') or 'none saved'}; GMRS licence saved: {bool(lic_all.get('gmrs'))}",
              f"What Radio Elmer may program: {rt.licence_rule()}",
              f"Live: {bool(p.get('live'))}; Auto-connect: {p.get('auto_connect', True)}; "
              f"colour scheme: {(p.get('ui') or {}).get('theme', 'auto')}", "", "Serial ports:"]
    try:
        from serial.tools import list_ports
        lines += [f"  {x.device}: {x.description} [{x.manufacturer or ''}]" for x in list_ports.comports()] or ["  none"]
    except Exception as e:                  # noqa: BLE001
        lines.append(f"  (couldn't list them: {e})")
    j = S.get("job") or {}
    lines += ["", f"Last radio job: {j.get('name', 'none')}; error: {j.get('raw_error') or j.get('error') or 'none'}"]
    if S["work"] is not None:
        try:
            lines += ["", "Check results for the selected radio's working copy:"]
            lines += [f"  [{f['level']}] ch {f['ch']}: {f['msg']}" for f in rx.health(S["work"])] or ["  no problems found"]
        except Exception as e:              # noqa: BLE001
            lines.append(f"  (Check couldn't run: {e})")
    folder = os.path.join(DATA, "problem_reports")
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, time.strftime("radio-elmer-problem-%Y%m%d-%H%M%S.zip"))
    included = ["report.txt"]
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("report.txt", scrub("\n".join(lines)) + "\n")
        for name in ("radio_elmer.log", "radio_elmer.log.1", "radio_elmer.log.2", "listen_debug.log"):
            fp = os.path.join(DATA, name)
            if os.path.exists(fp):
                with open(fp, encoding="utf-8", errors="replace") as f:
                    text = "".join(f.readlines()[-400:])
                z.writestr(name, scrub(text))
                included.append(name)
        if b.get("image") and S["work"] is not None and os.path.exists(WORK_PATH):
            z.write(WORK_PATH, "radio-working-copy.img")
            included.append("radio-working-copy.img")
    LOG.info("Problem report saved: %s", os.path.basename(path))
    return {"ok": True, "path": path, "folder": folder, "included": included}


def api_show_folder(b):
    """Open a folder inside the user's Radio Elmer folder in the file manager."""
    import subprocess
    path = os.path.normpath(os.path.join(DATA, str(b.get("sub", ""))))
    root = os.path.normpath(DATA)
    if not (path == root or path.startswith(root + os.sep)) or not os.path.isdir(path):
        raise UserError("That folder isn't there.")
    if sys.platform == "win32":
        os.startfile(path)                  # the user's own folder
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])
    return {"ok": True}


def api_about(_b):
    return {"version": rd_paths.VERSION, "chirp": chirp_update.running_version(), "chirp_active": rd_paths.CHIRP_ACTIVE}


def api_status(_):
    """Cheap poll for the page: radio activity and whether anything changed."""
    p = load_prefs()
    return {"rev": S["rev"], "job": S["job"], "monitor": S["monitor"],
            "live": bool(p.get("live")), "auto_connect": p.get("auto_connect", True),
            "radio_read": S["ref"] is not None}



# ----------------------------------------------------------------- Elmer (optional AI helper)
# Off until the person adds a key in AI setup. The key lives in ai.json in the local app folder
# (next to the CHIRP drivers, not in the synced Documents folder) and goes only to that provider.
# Elmer's suggestions are cards; applying one changes the working copy only (Send to radio is
# still the person's step), and every card passes the same checks as a hand edit.
import radio_ai
AI_PATH = os.environ.get("RADIOELMER_AI") or os.path.join(os.path.dirname(rd_paths.CHIRP_ROOT), "ai.json")
CHAT_PATH = os.path.join(DATA, "elmer_chat.json")
_ai_lock = threading.Lock()


def load_chat():
    try:
        with open(CHAT_PATH, encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d.get("messages"), list) else {"messages": []}
    except (OSError, ValueError, AttributeError):
        return {"messages": []}


def save_chat(d):
    d["messages"] = d["messages"][-200:]
    tmp = CHAT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1, ensure_ascii=False)
    replace_file(tmp, CHAT_PATH)


def _ai_flat_settings(group, path=(), out=None):
    """Changeable settings as "path = value (options)" lines for Elmer, without the protected ones."""
    out = [] if out is None else out
    for e in group:
        pth = list(path) + [e.get_name()]
        if isinstance(e, rs.RadioSetting):
            if len(e) != 1 or not e.value.get_mutable():
                continue
            if SETTINGS_SKIP.search(e.get_shortname()) or SETTINGS_SKIP.search(e.get_name()):
                continue
            v = setting_value(e)
            if v["kind"] == "list":
                opts = v["options"]
                extra = " | ".join(opts[:14]) + (" | …" if len(opts) > 14 else "")
            elif v["kind"] == "bool":
                extra = "on | off"
            elif v["kind"] in ("int", "float"):
                extra = f"{v.get('min')}..{v.get('max')}"
            elif v["kind"] == "str":
                extra = f"text, up to {v.get('maxlength') or '?'} characters"
            else:
                continue
            val = ("on" if v["value"] else "off") if v["kind"] == "bool" else v["value"]
            out.append(f"{'/'.join(pth)} [{e.get_shortname()}] = {val}   ({extra})")
        else:
            _ai_flat_settings(e, pth, out)
    return out


def _chan_line(m):
    if m.empty:
        return None
    tone = (f"Tone {m.rtone}" if m.tmode == "Tone" else f"TSQL {m.ctone}" if m.tmode == "TSQL" else
            f"DTCS {m.dtcs}" if m.tmode == "DTCS" else "")
    dup = "simplex" if m.duplex == "" else "receive-only" if m.duplex == "off" else f"{m.duplex}{m.offset / 1e6:g}"
    return " ".join(x for x in [str(m.number), m.name.strip() or "-", f"{m.freq / 1e6:.4f}", dup, tone,
                                str(m.power).split(" ")[0] if m.power else "", "skip" if m.skip == "S" else ""] if x)


def ai_context():
    """The fresh station summary sent with each message (no call sign, no file paths)."""
    lic = api_license(None)
    pv = lic["privileges"]
    st = station()
    lvl = (load_prefs().get("ui") or {}).get("level")
    ctx = {"today": time.strftime("%Y-%m-%d"),
           "experience": {1: "1 of 4, new to radio", 2: "2 of 4, learning", 3: "3 of 4, comfortable",
                          4: "4 of 4, expert"}.get(lvl if lvl in (1, 2, 3, 4) else 3),
           "licences": {"amateur_class": pv.get("class_name") or "none on file",
                        "amateur_transmit_mhz": [[round(lo / 1000, 4), round(hi / 1000, 4), k] for lo, hi, k in pv.get("segments", [])],
                        "gmrs_licence": bool(lic["gmrs_licensed"]), "licence_check": lic["licence_rule"]},
           "home": st.get("home") or "not set", "antenna_setup": st.get("label"), "typical_reach_miles": st.get("miles")}
    with lock:
        rlist = radios()
        a = next((x for x in rlist if x["id"] == S["radio"]), rlist[0] if rlist else None)
        ctx["radios"] = [{"name": x["label"], "model": model_name(x), "licence": SERVICE_NAME[service_of(x)], "role": x.get("role"),
                          **({"follows": (base_for(x) or {}).get("label") or "no base picked", "keep_in_sync": bool(x.get("sync"))}
                             if x.get("role") == "portable" else {}),
                          **({"repeaters_within_miles": x["max_miles"]} if x.get("max_miles") else {})} for x in rlist]
        if a is None:
            ctx["picked_radio"] = None
            return ctx
        pr = {"name": a["label"], "model": model_name(a), "licence": SERVICE_NAME[service_of(a)], "read": S["work"] is not None}
        w = S["work"]
        if w is not None:
            f = features(w)
            pr.update(channels_range=f["bounds"], bands_mhz=f["bands"], power_levels=f["powers"], name_length=f["name_length"],
                      home_channels=f"{f['home'][0]}-{f['home'][1]} ({'unlocked' if S['unlock_home'] else 'locked'})",
                      trip_block=f"{f['trip'][0]}-{f['trip'][1]}",
                      unsent_changes=(compute_diff()["count"] if S["ref"] else "not read from the radio yet"))
            mems = [_chan_line(m) for m in all_mems(w)]
            pr["channels"] = [x for x in mems if x]
            pr["empty_channels"] = sum(1 for x in mems if x is None)
            try:
                pr["settings"] = _ai_flat_settings(w.get_settings())[:250]
            except Exception:                   # noqa: BLE001
                pr["settings"] = []
            try:
                pr["check_findings"] = [x.get("msg") for x in rx.health(w)][:25]
            except Exception:                   # noqa: BLE001
                pass
        else:
            pr["note"] = "Not read yet: they need to read it (or open a backup) before channels or settings can change."
        ctx["picked_radio"] = pr
    eq = load_equipment()
    ctx["equipment"] = {"feed_line": eq.get("chain", ""), "swr_latest": eq.get("swr"),
                        "swr_history": (eq.get("swr_history") or [])[-6:],
                        "items": [{k: it.get(k) for k in ("item", "model", "role", "status") if it.get(k)} for it in eq.get("items", [])][:40]}
    try:
        log = load_reach().get(st.get("key"), {})
        ctx["range_test"] = [{k: v.get(k) for k in ("callsign", "freq", "heard", "got_in", "date")} for v in log.values()][:60]
    except Exception:                       # noqa: BLE001
        pass
    return ctx


def _need_picked(card_radio=None):
    if S["work"] is None:
        raise ValueError("the picked radio hasn't been read yet; ask them to read it (or open a backup) first")
    if card_radio and card_radio != S["radio"]:
        raise ValueError("a different radio is picked now")


def _card_channel(inp):
    with lock:
        _need_picked()
        r = S["work"]
        lo, hi = r.get_features().memory_bounds
        n = int(inp.get("channel"))
        if not lo <= n <= hi:
            raise ValueError(f"channel {n} doesn't exist on this radio (it has {lo}-{hi})")
        if n in rt.HOME_RANGE and not S["unlock_home"]:
            raise ValueError(f"channel {n} is a home channel ({rt.HOME_RANGE.start}-{rt.HOME_RANGE.stop - 1}) and they're locked; "
                             "pick a free channel outside the home block")
        d = inp.get("duplex") or ""
        if d not in ("", "+", "-", "off"):
            raise ValueError("duplex must be \"\", +, - or off")
        spec = {"channel": n, "freq": round(float(inp.get("freq_mhz")), 6), "name": str(inp.get("name") or "").strip(),
                "duplex": d, "power": inp.get("power") if inp.get("power") in ("High", "Low") else "High", "mode": "FM"}
        if d in ("+", "-"):
            spec["offset"] = round(float(inp.get("offset_mhz") or 0), 6)
        if inp.get("tone_mode") in ("Tone", "TSQL") and float(inp.get("tone") or 0) > 0:
            spec["tone_mode"], spec["tone"] = inp["tone_mode"], float(inp["tone"])
        if spec["power"] not in [str(x).split(" ")[0] for x in r.get_features().valid_power_levels]:
            spec["power"] = str(r.get_features().valid_power_levels[0]).split(" ")[0] if r.get_features().valid_power_levels else "High"
        try:
            m, notes = spec_to_mem(r, spec)         # the same checks as a hand edit; changes nothing
        except UserError as e:
            raise ValueError(str(e))
        old = r.get_memory(n)
        if not old.empty and _chan_line(old) == _chan_line(m):
            raise ValueError(f"channel {n} already holds exactly that, so there's nothing to change")
        return {"id": secrets.token_hex(6), "tool": "add_channel", "radio": S["radio"], "radio_label": active()["label"],
                "title": f"Channel {n}: {m.name.strip() or spec['freq']}", "detail": _chan_line(m),
                "replaces": "" if old.empty else _chan_line(old), "notes": notes, "spec": spec,
                "why": str(inp.get("why") or "")[:300], "status": "new"}


def _card_setting(inp):
    with lock:
        _need_picked()
        r = S["work"]
        path = [x for x in str(inp.get("path") or "").split("/") if x]
        try:
            sset = find_setting(r.get_settings(), path)
        except UserError as e:
            raise ValueError(f"{e}; use a path exactly as listed in the summary")
        if SETTINGS_SKIP.search(sset.get_shortname()) or SETTINGS_SKIP.search(sset.get_name()):
            raise ValueError(f"{sset.get_shortname()} is protected (calibration, limits, IDs and power-on text aren't changed)")
        if len(sset) != 1 or not sset.value.get_mutable():
            raise ValueError("that setting can't be changed")
        cur = setting_value(sset)
        want = str(inp.get("value") or "").strip()
        kind = cur["kind"]
        if kind == "list":
            hit = next((o for o in cur["options"] if o.lower() == want.lower()), None)
            if hit is None:
                raise ValueError(f"{want!r} isn't one of its options: {', '.join(cur['options'][:30])}")
            value, shown_new, shown_old = hit, hit, cur["value"]
        elif kind == "bool":
            if want.lower() not in ("on", "off", "true", "false", "yes", "no", "1", "0"):
                raise ValueError("this setting is on or off")
            value = want.lower() in ("on", "true", "yes", "1")
            shown_new, shown_old = ("on" if value else "off"), ("on" if cur["value"] else "off")
        elif kind in ("int", "float"):
            try:
                value = int(float(want)) if kind == "int" else float(want)
            except ValueError:
                raise ValueError("this setting takes a number")
            if not (cur.get("min") is None or cur["min"] <= value <= cur["max"]):
                raise ValueError(f"this setting goes from {cur['min']} to {cur['max']}")
            shown_new, shown_old = str(value), str(cur["value"])
        elif kind == "str":
            if cur.get("maxlength") and len(want) > cur["maxlength"]:
                raise ValueError(f"at most {cur['maxlength']} characters")
            value, shown_new, shown_old = want, want, cur["value"]
        else:
            raise ValueError("that setting can't be changed here")
        if shown_new == shown_old:
            raise ValueError(f"{sset.get_shortname()} is already {shown_old}")
        return {"id": secrets.token_hex(6), "tool": "change_setting", "radio": S["radio"], "radio_label": active()["label"],
                "title": f"{sset.get_shortname()}: {shown_old} → {shown_new}", "detail": "/".join(path),
                "path": path, "value": value, "why": str(inp.get("why") or "")[:300], "status": "new"}


def _ai_check_card(name, inp):
    try:
        return _card_channel(inp) if name == "add_channel" else _card_setting(inp)
    except (TypeError, KeyError) as e:
        raise ValueError(f"missing or wrong value ({e})")


def _ai_lookup(name, inp):
    places = str(inp.get("places") or "").strip()
    if not places:
        raise ValueError("give a place, e.g. \"Waco, TX\"")
    radius = max(1, min(100, int(inp.get("radius_miles") or 15)))
    gmrs = rt.SERVICE == "gmrs"
    try:
        out = rx.find_repeaters(places, "", radius, ["2m", "70cm"], not gmrs, "gmrs" if gmrs else "")
    except rx.LookupError_ as e:
        raise ValueError(str(e))
    rows = out["results"][:20]
    if not rows:
        return f"No on-air {'GMRS' if gmrs else 'open amateur'} repeaters within {radius} miles of {places}."
    lines = [f"{len(out['results'])} on-air {'GMRS' if gmrs else 'FM'} repeaters within {radius} mi of {places} (nearest first):"]
    for r in rows:
        tone = f"tone {r['tone']}" if r["tone"] else f"DCS {r['tone_raw']}" if r["dcs"] else "no tone listed"
        lines.append(f"{r['callsign']} {r['freq']:.4f} {r['duplex'] + str(r['offset']) if r['duplex'] else 'simplex'} {tone}, "
                     f"{r['city']} {r['miles']} mi, use {r['use']}, listing updated {r['updated'] or 'unknown'}"
                     + (f", {' '.join(r['tags'])}" if r["tags"] else ""))
    return "\n".join(lines)


def api_ai(_b):
    with _ai_lock:
        cfg = radio_ai.load_cfg(AI_PATH)
    return {"config": radio_ai.public_config(cfg), "chat": load_chat()}


def api_ai_setup(b):
    try:
        with _ai_lock:
            return radio_ai.setup_action(AI_PATH, b or {})
    except radio_ai.AIError as e:
        raise UserError(str(e))


def api_ai_chat(b):
    text = str(b.get("text") or "").strip()[:4000]
    if not text:
        raise UserError("Type a question first.")
    with _ai_lock:
        cfg = radio_ai.load_cfg(AI_PATH)
    if not radio_ai.configured(cfg):
        raise UserError("Elmer is off. Open AI setup and paste a key to turn it on.")
    chat = load_chat()
    chat["messages"].append({"role": "user", "content": text, "at": time.strftime("%Y-%m-%d %H:%M")})
    try:
        out = radio_ai.run_turn(cfg, chat["messages"], ai_context(), _ai_check_card, _ai_lookup)
    except radio_ai.AIError as e:
        save_chat(chat)
        raise UserError(str(e))
    with _ai_lock:                              # keep this month's use; reload so a setup change in between isn't lost
        fresh = radio_ai.load_cfg(AI_PATH)
        fresh["usage"] = cfg["usage"]
        radio_ai.save_cfg(AI_PATH, fresh)
    reply = "\n\n".join(out["replies"]) or ("Elmer declined to answer that one." if out["refused"] else "(no answer — try asking again)")
    chat["messages"].append({"role": "assistant", "content": reply, "cards": out["cards"], "model": out["model"],
                             "at": time.strftime("%Y-%m-%d %H:%M")})
    save_chat(chat)
    LOG.info("Elmer replied (%s, %d card(s))", out["model"], len(out["cards"]))
    return {"chat": chat}


def api_ai_card(b):
    """Apply or dismiss one of Elmer's cards. Applying changes the working copy only."""
    cid, act = str(b.get("id") or ""), str(b.get("action") or "")
    chat = load_chat()
    card = next((c for m in chat["messages"] for c in (m.get("cards") or []) if c.get("id") == cid), None)
    if card is None:
        raise UserError("That suggestion isn't in the conversation any more.")
    if card.get("status") != "new":
        raise UserError("That suggestion was already " + str(card.get("status")) + ".")
    if act == "dismiss":
        card["status"] = "dismissed"
    elif act == "apply":
        if card["radio"] != S["radio"]:
            raise UserError(f"This suggestion is for {card['radio_label']}. Pick that radio at the top first.")
        if card["tool"] == "add_channel":
            res = api_channel({"number": card["spec"]["channel"], "spec": card["spec"]})
            card["notes"] = res.get("notes") or []
        else:
            api_setting({"path": card["path"], "value": card["value"]})
        card["status"] = "applied"
        S["rev"] += 1
    else:
        raise UserError("Unknown action.")
    save_chat(chat)
    return {"chat": chat}


def api_ai_clear(_b):
    save_chat({"messages": []})
    return {"chat": {"messages": []}}


GET_ROUTES = {"/api/state": api_state, "/api/ports": api_ports, "/api/safe-start": api_safe_start, "/api/channel-miles": api_channel_miles,
              "/api/kit-plan": api_kit_plan, "/api/health": api_health,
              "/api/trips": api_trips, "/api/windows": api_windows,
              "/api/status": api_status, "/api/equipment": api_equipment,
              "/api/license": api_license, "/api/receivers": api_receivers,
              "/api/radios": lambda b: api_radios(b), "/api/rx-directory": lambda b: api_rx_directory(b),
              "/api/stations": lambda b: api_stations(b), "/api/listen-favs": lambda b: api_listen_favs(b),
              "/api/settings": api_settings, "/api/backups": api_backups,
              "/api/diff": api_diff, "/api/models": api_models, "/api/guides": api_guides,
              "/api/chirp": api_chirp, "/api/equipment-saves": api_equipment_saves, "/api/about": api_about,
              "/api/ai": api_ai}
POST_ROUTES = {"/api/channel": api_channel, "/api/plan": api_plan,
               "/api/setting": api_setting, "/api/unlock": api_unlock,
               "/api/download": api_download, "/api/upload": api_upload,
               "/api/revert": api_revert, "/api/open": api_open,
               "/api/move": api_move, "/api/bulk": api_bulk, "/api/csv": api_csv,
               "/api/trip-save": api_trip_save, "/api/trip-load": api_trip_load,
               "/api/trip-delete": api_trip_delete, "/api/compare": api_compare,
               "/api/repeaters": api_repeaters, "/api/repeaters-add": api_repeaters_add,
               "/api/weather": api_weather, "/api/weather-apply": api_weather_apply,
               "/api/prefs": api_prefs, "/api/safe-start": api_safe_start, "/api/recommend": api_recommend,
               "/api/recommend-apply": api_recommend_apply,
               "/api/windows-apply": api_windows_apply,
               "/api/station": api_station, "/api/range-candidates": api_range_candidates,
               "/api/range-load": api_range_load, "/api/reach-mark": api_reach_mark,
               "/api/range-finish": api_range_finish,
               "/api/fix": api_fix, "/api/fix-all": api_fix_all,
               "/api/range-scan-only": api_range_scan_only,
               "/api/equipment": api_equipment, "/api/receivers": api_receivers,
               "/api/radio-select": lambda b: (select_radio(str(b.get("id", ""))), {"ok": True})[1],
               "/api/copy-from": lambda b: api_copy_from(b),
               "/api/radios": lambda b: api_radios(b), "/api/sync": lambda b: api_sync(b),
               "/api/rx-directory": lambda b: api_rx_directory(b), "/api/stations": lambda b: api_stations(b),
               "/api/listen-favs": lambda b: api_listen_favs(b), "/api/listen-log": lambda b: api_listen_log(b),
               "/api/kiwi-scan": lambda b: api_kiwi_scan(b),
               "/api/license-lookup": api_license_lookup, "/api/license-save": api_license_save,
               "/api/radio-add": api_radio_add, "/api/radio-remove": api_radio_remove, "/api/home": api_home,
               "/api/guide-save": api_guide_save, "/api/guide-remove": api_guide_remove,
               "/api/equipment-reset": api_equipment_reset, "/api/equipment-restore": api_equipment_restore,
               "/api/problem-report": api_problem_report, "/api/show-folder": api_show_folder,
               "/api/chirp-check": api_chirp_check, "/api/chirp-use": api_chirp_use,
               "/api/chirp-notice-seen": lambda b: (save_prefs(chirp_notice_at=time.time()), {"ok": True})[1],
               "/api/setup-done": lambda b: (save_prefs(setup_done=True), {"ok": True})[1],
               "/api/ai-setup": api_ai_setup, "/api/ai-chat": api_ai_chat, "/api/ai-card": api_ai_card,
               "/api/ai-clear": api_ai_clear}


class Handler(BaseHTTPRequestHandler):
    server_version = "RadioElmer"

    def log_message(self, fmt, *args):     # keep the console quiet
        pass

    def _host_ok(self):
        return self.headers.get("Host", "") in (f"{HOST}:{PORT}", f"localhost:{PORT}")

    def _send(self, code, body, ctype="application/json", extra=None):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(data)

    def _authed(self):
        return self._host_ok() and secrets.compare_digest(
            self.headers.get("X-Token", ""), TOKEN)

    def _run(self, fn, arg):
        try:
            self._send(200, fn(arg))
        except (UserError, rx.LookupError_) as e:
            self._send(400, {"error": str(e)})
        except Exception as e:              # noqa: BLE001
            log_error(f"request {self.path}")
            self._send(500, {"error": f"Unexpected error: {e}"})

    def do_GET(self):
        path = urlparse(self.path).path
        if not self._host_ok():
            return self._send(403, {"error": "forbidden"})
        if path == "/":
            # The page loaded at startup, so it always matches this server's code.
            return self._send(200, PAGE_HTML, "text/html; charset=utf-8")
        if path in ("/learn.js", "/pools.js"):
            # Learn radio lessons and the exam question pools (shared with the website).
            with open(os.path.join(KIT, path[1:]), "rb") as f:
                return self._send(200, f.read(), "text/javascript; charset=utf-8")
        if path == "/manual":
            # The user manual ships with the app (manual.html next to the code).
            with open(os.path.join(KIT, "manual.html"), "rb") as f:
                return self._send(200, f.read(), "text/html; charset=utf-8")
        if path == "/api/export.csv":
            if urlparse(self.path).query != "t=" + TOKEN:
                return self._send(403, {"error": "forbidden"})
            with lock:
                if S["work"] is None:
                    return self._send(400, {"error": "Nothing loaded"})
                tmp = os.path.join(DATA, ".export.csv")
                rx.export_csv(S["work"], tmp)
                data = open(tmp, "rb").read()
                os.remove(tmp)
            name = time.strftime("UV-50X2-%Y%m%d-%H%M.csv")
            return self._send(200, data, "text/csv",
                              {"Content-Disposition": f'attachment; filename="{name}"'})
        if path == "/api/export.img":
            if urlparse(self.path).query != "t=" + TOKEN:
                return self._send(403, {"error": "forbidden"})
            with lock:
                if S["work"] is None:
                    return self._send(400, {"error": "Nothing loaded"})
                save_work()
                data = open(WORK_PATH, "rb").read()
            name = time.strftime("UV-50X2-%Y%m%d-%H%M.img")
            return self._send(200, data, "application/octet-stream",
                              {"Content-Disposition": f'attachment; filename="{name}"'})
        if path == "/api/status":
            LAST_PAGE_SEEN[0] = time.time()
        if not self._authed():
            return self._send(403, {"error": "forbidden"})
        fn = GET_ROUTES.get(path)
        if fn is None:
            return self._send(404, {"error": "not found"})
        self._run(fn, None)

    def do_POST(self):
        path = urlparse(self.path).path
        if not self._authed():
            return self._send(403, {"error": "forbidden"})
        raw = self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
        if path == "/api/open-file":
            return self._run(lambda r: api_open_upload(r, self.headers.get("X-Filename", "image.img")), raw)
        if path == "/api/chirp-file":
            return self._run(lambda r: api_chirp_file(r, self.headers.get("X-Filename", "")), raw)
        fn = POST_ROUTES.get(path)
        if fn is None:
            return self._send(404, {"error": "not found"})
        try:
            body = json.loads(raw or b"{}")
        except json.JSONDecodeError:
            return self._send(400, {"error": "bad request"})
        self._run(fn, body)


PAGE_HTML = b""
LAST_PAGE_SEEN = [0.0]          # when a Radio Elmer page last talked to us


def open_window(url):
    """Open Radio Elmer in its own Edge app window (no tabs, so Edge's
    restored tabs don't add a second copy); fall back to the default browser."""
    import shutil
    import subprocess
    cands = [shutil.which("msedge"),
             os.path.expandvars(r"%ProgramFiles(x86)%\Microsoft\Edge\Application\msedge.exe"),
             os.path.expandvars(r"%ProgramFiles%\Microsoft\Edge\Application\msedge.exe")]
    edge = next((c for c in cands if c and os.path.isfile(c)), None)
    if edge:
        try:
            subprocess.Popen([edge, f"--app={url}"], close_fds=True)
            return
        except OSError:
            pass
    webbrowser.open(url)


def open_window_unless_open(url, started):
    """Skip opening if a Radio Elmer page (e.g. one the browser restored) has
    already connected since we started."""
    if LAST_PAGE_SEEN[0] >= started:
        print("A Radio Elmer page is already open; not opening another.")
        return
    open_window(url)


def main():
    global PAGE_HTML
    rd_paths.setup()
    os.makedirs(os.path.join(DATA, "backups"), exist_ok=True)
    setup_log()
    import platform
    LOG.info("Radio Elmer %s starting | CHIRP %s%s | Python %s | %s", rd_paths.VERSION, chirp_update.running_version(),
             f" (installed version {rd_paths.CHIRP_ACTIVE})" if rd_paths.CHIRP_ACTIVE else "",
             platform.python_version(), platform.platform())
    print(f"Radio Elmer {rd_paths.VERSION}")
    print(f"Your Radio Elmer folder: {DATA}")
    with open(PAGE, encoding="utf-8") as f:
        PAGE_HTML = f.read().replace("__TOKEN__", TOKEN).encode()
    S["gen"] = load_prefs().get("gen", "g1")
    rs = radios()
    if rs:
        start_radio = load_prefs().get("active_radio")
        if not any(x["id"] == start_radio for x in rs):
            start_radio = rs[0]["id"]
        select_radio(start_radio, startup=True)
    url = f"http://{HOST}:{PORT}/"
    try:
        class Server(ThreadingHTTPServer):
            # Windows lets a 2nd copy share the port if this is on, so it stays off there;
            # on Linux/macOS it only allows a quick restart, and a 2nd copy is still refused.
            allow_reuse_address = os.name != "nt"
            daemon_threads = True
        srv = Server((HOST, PORT), Handler)
    except OSError:
        print(f"Radio Elmer already seems to be running at {url}")
        if "--no-browser" not in sys.argv:
            open_window(url)
        return
    threading.Thread(target=monitor, daemon=True).start()

    def rx_allowed(origin):
        """Only pass through receivers from the public list or your saved ones."""
        urls = []
        try:
            with open(RXDIR_CACHE, encoding="utf-8") as f:
                urls += [r["url"] for r in json.load(f).get("receivers", [])]
        except (OSError, ValueError):
            pass
        urls += [r["url"] for r in api_receivers(None)["receivers"]]
        return any(u.rstrip("/").lower() == origin.lower() or u.lower().startswith(origin.lower() + "/") for u in urls)
    rx_proxy.start(rx_allowed)
    threading.Thread(target=chirp_update.check_latest, daemon=True).start()   # like CHIRP: on each start
    print(f"Radio Elmer is running at {url}")
    print("Leave this window open while you use it. Close it to quit.")
    if "--no-browser" not in sys.argv:
        started = time.time()
        threading.Timer(2.5, open_window_unless_open, args=(url, started)).start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
