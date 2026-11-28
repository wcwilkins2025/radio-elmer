"""radio_extras.py - helpers behind Radio Elmer's extra features.

Health check, channel tools, CSV, trip library, repeater lookup
(RepeaterBook data through CHIRP) and NOAA Weather Radio lookup (weather.gov).
Pure functions on CHIRP radio objects; radio_app.py wires them to the page.
"""
import datetime, json, math, os, re, tempfile, time

import radio_tool as rt
import rd_paths
from chirp import chirp_common

# --------------------------------------------------------------- constants
NOAA = [162.550, 162.400, 162.475, 162.425, 162.450, 162.500, 162.525]  # WX1..WX7
NOAA_HZ = {int(round(f * 1e6)) for f in NOAA}
STATES = {
    "AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas",
    "CA": "California", "CO": "Colorado", "CT": "Connecticut", "DE": "Delaware",
    "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia",
    "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois", "IN": "Indiana",
    "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana",
    "ME": "Maine", "MD": "Maryland", "MA": "Massachusetts", "MI": "Michigan",
    "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
    "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey",
    "NM": "New Mexico", "NY": "New York", "NC": "North Carolina",
    "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon",
    "PA": "Pennsylvania", "RI": "Rhode Island", "SC": "South Carolina",
    "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
    "VT": "Vermont", "VA": "Virginia", "WA": "Washington",
    "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming",
}
CACHE = os.path.join(os.environ.get("LOCALAPPDATA") or tempfile.gettempdir(),
                     "RadioElmer", "cache")
NWR_URL = "https://www.weather.gov/source/nwr/JS/ccl-data.js"
UA = {"User-Agent": rd_paths.USER_AGENT + " (+https://radioelmer.org)"}


class LookupError_(Exception):
    """Shown to the user."""


# ------------------------------------------------------------------ basics
def mhz(hz):
    return round(hz / 1e6, 6)


def tx_freq(m):
    if m.duplex == "+":
        return m.freq + m.offset
    if m.duplex == "-":
        return m.freq - m.offset
    return m.freq


def mem_to_spec(m):
    """A CHIRP memory as a plan.json channel entry."""
    spec = {"channel": m.number, "freq": mhz(m.freq), "name": m.name.rstrip(),
            "duplex": m.duplex, "power": str(m.power).split(" ")[0] if m.power else "High",
            "mode": m.mode}
    if m.duplex in ("+", "-"):
        spec["offset"] = mhz(m.offset)
    if m.tmode in ("Tone", "TSQL"):
        spec["tone_mode"] = m.tmode
        spec["tone"] = m.rtone if m.tmode == "Tone" else m.ctone
    if m.skip == "S":
        spec["skip"] = True
    return spec


def power_name(r, p):
    """Map a power level from another radio/CSV (e.g. '5W') to High/Low."""
    names = [str(x) for x in r.get_features().valid_power_levels]
    s = str(p or "").strip()
    for n in names:
        if s.lower().startswith(n.lower()):
            return n
    mw = re.match(r"([\d.]+)\s*W", s, re.I)
    if mw:
        return names[0] if float(mw.group(1)) >= 25 else names[-1]
    return names[0]


# ------------------------------------------------------------ health check
def health(r):
    """Findings for a radio image: {level, ch, msg, code, fix?, home}.

    `fix` is a short label when the app can fix it automatically (apply_fix).
    """
    out = []

    def add(level, ch, msg, code="", fix=None):
        out.append({"level": level, "ch": ch, "msg": msg, "code": code, "fix": fix,
                    "home": isinstance(ch, int) and ch in rt.HOME_RANGE})
    mems = [m for m in (r.get_memory(i) for i in range(*bounds(r))) if not m.empty]
    rule = rt.licence_rule()
    checks = rule != "off"                  # "off" = no licence checks (Licenses tab)
    for m in mems:
        n, f = m.number, m.freq
        tx = tx_freq(m)
        if rt.SERVICE == "gmrs":            # a GMRS radio: GMRS rules only
            p = rt.licence_problem(f, tx, m.duplex, m.mode) if checks else None
            if p:
                add("error", n, f"{mhz(f):.4f} MHz ({m.name.strip() or 'no name'}): {p}.",
                    "tx_out" if f in rt.GMRS_FREQS or 162_400_000 <= f <= 162_550_000 else "unlicensed",
                    "Make receive-only" if f in rt.GMRS_FREQS or 162_400_000 <= f <= 162_550_000 else "Delete channel")
            continue
        if checks and not rt.in_privileges(f) and not rt.listen_only(f):
            hint = (" GMRS/FRS listen-only is off (Licenses → GMRS)."
                    if f in rt.GMRS_FREQS and rt.gmrs_licensed() else "")
            add("error", n, f"{mhz(f):.4f} MHz ({m.name.strip() or 'no name'}) isn't a frequency "
                            f"you're licensed for ({rt.licensed_msg()}).{hint}", "unlicensed", "Delete channel")
            continue
        if rt.listen_only(f) and m.duplex != "off":
            add("error", n, f"{mhz(f):.4f} MHz ({m.name.strip()}) can transmit; it must be receive-only "
                            "(Radio Elmer only programs it receive-only).", "tx_out", "Make receive-only")
        elif checks and m.duplex != "off" and not rt.is_ham(tx, m.mode):
            add("error", n, f"Can transmit {m.mode} on {mhz(tx):.4f} MHz, outside "
                             f"{rt.licensed_msg()}.", "tx_out", "Make receive-only")
        if 20 <= n <= 29:
            if f not in NOAA_HZ:
                add("warn", n, f"{mhz(f):.4f} MHz isn't a NOAA Weather Radio frequency "
                               "(162.400–162.550).", "wx_freq", "Rebuild weather channels")
            if m.skip != "S":
                add("info", n, "Weather channel isn't skipped during scan.", "wx_skip", "Skip in scan")
        if m.duplex in ("+", "-"):
            band2 = 144e6 <= f <= 148e6
            expect = 0.6e6 if band2 else 5e6
            if abs(m.offset - expect) > 1 and rt.in_privileges(f):
                add("info", n, f"Offset {mhz(m.offset):.3f} MHz is unusual for this band "
                               f"(normally {mhz(expect):.1f}). Fine if the repeater is odd-split.")
            if not m.tmode:
                add("info", n, "Repeater channel has no tone; most repeaters need one.")
        if not m.name.strip():
            add("info", n, "Channel has no name.")
    by_name = {}
    block = lambda n: "home" if n < 20 else "wx" if n < 30 else "test" if n >= TEST_BLOCK[0] else "trip"
    for m in mems:   # the same repeater in home and trip blocks is normal; only flag within a block
        if m.name.strip() and not 30 <= m.number <= 99:
            by_name.setdefault((block(m.number), m.name.strip()), []).append(m)
    for (_, name), ms in by_name.items():
        if len(ms) > 1:
            uhf = [m.number for m in ms if m.freq > 400e6]
            fixable = bool(uhf) and len(uhf) < len(ms)
            tip = f" Name 70 cm ones \"{name[:6]} U\"." if fixable else ""
            add("info", ms[0].number, f"Name {name} is used on channels "
                                      f"{', '.join(str(m.number) for m in ms)}.{tip}",
                "dup_name", "Rename 70 cm ones" if fixable else None)
            out[-1]["home"] = any(m.number in rt.HOME_RANGE for m in ms)
    for v in vfo_states(r):
        if rt.licence_rule() != "off" and v["tx"] is not None and not rt.is_ham(v["tx"] * 1e6):
            add("error", f"VFO {v['vfo']}", f"Frequency mode {v['vfo']} is set to "
                f"{v['freq']:.4f} MHz and would transmit on {v['tx']:.4f}, outside your "
                "ham privileges. The channel protections don't cover frequency mode.",
                "vfo_tx", "Move to " + ("446.000" if v["freq"] >= 300 else "146.520"))
    try:
        ws = windows_state(r)
    except Exception:  # noqa: BLE001 - radios without windows
        ws = None
    if ws and ws["tmr"] and ws["tmr"] != "OFF":
        watched = ws["tmr"].replace("M", ws["main"] or "").split("+")
        for w in ws["windows"]:
            if w["window"] in watched and w["mode"] == "Channel" and w["channel"] is not None:
                m = r.get_memory(w["channel"])
                if not m.empty and is_weather(m):
                    add("warn", "Windows", f"Window {w['window']} is a weather channel and "
                        "multi-watch is on; it broadcasts nonstop and will keep taking over.",
                        f"win_wx_{w['window']}", "Swap in a repeater")
        if ws["tmr_tx"] != "Fixed" or (ws["tmr_return"] or "Off") != "Off":
            add("info", "Windows", "With multi-watch on, the radio may transmit on whichever "
                "window last heard a signal.", "win_tx", "Always transmit on main window")
    order = {"error": 0, "warn": 1, "info": 2}
    return sorted(out, key=lambda x: (order[x["level"]], str(x["ch"]).zfill(4)))


def apply_fix(r, finding, weather=None, reach=None):
    """Apply the automatic fix for one health() finding. Returns a short note."""
    code, ch = finding["code"], finding["ch"]
    if code == "unlicensed":
        r.erase_memory(ch)
        return f"Ch {ch} deleted (not a frequency you're licensed for)."
    if code == "tx_out":
        m = r.get_memory(ch)
        m.duplex, m.offset = "off", 0
        r.set_memory(m)
        return f"Ch {ch} is now receive-only."
    if code in ("wx_freq",):
        specs = weather or weather_specs([])
        for n in range(20, 30):
            r.erase_memory(n)
        for s in specs:
            r.set_memory(rt.build_mem(r, s))
        return "Weather channels 20–29 rebuilt with real NOAA frequencies (receive-only, skipped)."
    if code == "wx_skip":
        m = r.get_memory(ch)
        m.skip = "S"
        r.set_memory(m)
        return f"Ch {ch} skipped in scan."
    if code == "dup_name":
        name = r.get_memory(ch).name.strip()
        blk = lambda n: "home" if n < 20 else "wx" if n < 30 else "test" if n >= TEST_BLOCK[0] else "trip"
        ms = [m for m in (r.get_memory(i) for i in range(*bounds(r)))
              if not m.empty and m.name.strip() == name and not 30 <= m.number <= 99
              and blk(m.number) == blk(ch)]
        uhf = [m for m in ms if m.freq > 400e6]
        for i, m in enumerate(uhf):
            m.name = f"{name[:6]} U" if i == 0 else f"{name[:5]}U{i + 1}"
            r.set_memory(m)
        return f"Renamed: {', '.join(f'ch {m.number} → {m.name.strip()}' for m in uhf)}."
    if code == "vfo_tx":
        v = ch.split()[-1].lower()
        st = r.get_settings()
        f, sh, _ = _vfo_settings(st, v)
        to = "446.000000" if float(str(f.value)) >= 300 else "146.520000"
        f.value.set_value(to)
        if sh is not None:
            sh.value.set_value("Off")
        r.set_settings(st)
        return f"Frequency mode {v.upper()} moved to {float(to):.3f} simplex."
    if code.startswith("win_wx_"):
        w = code[-1]
        ws = windows_state(r)
        current = {x["channel"] for x in ws["windows"] if x["channel"] is not None}
        cands = [p for p in windows_suggest(r, "home", reach) if p["channel"] not in current]
        if not cands:
            raise LookupError_("No repeater available to put in that window.")
        apply_windows(r, {w: cands[0]["channel"]}, main=ws["main"] or "A",
                      quad=None, lock_tx=False)
        return f"Window {w} now on ch {cands[0]['channel']} ({cands[0]['label']})."
    if code == "win_tx":
        st = r.get_settings()
        find_named(st, "basic", "settings.tmrtx").value.set_value("Fixed")
        find_named(st, "basic", "settings.tmrmr").value.set_value("Off")
        r.set_settings(st)
        return "Transmit locked to the main window."
    raise LookupError_("No automatic fix for that one.")


# --------------------------------------------------- settings by name
def find_named(settings, group, name):
    from chirp import settings as rs
    for g in settings:
        if g.get_name() == group:
            for s in g.walk() if hasattr(g, "walk") else g:
                if isinstance(s, rs.RadioSetting) and s.get_name() == name:
                    return s
    return None


VFO_NAMES = [("work", "vfo.{v}.freq", "vfo.{v}.shiftd", "vfo.{v}.offset"),       # BTECH UV-50X2
             ("workmode", "vfo{v}.freq", "vfo{v}.sftd", "vfo{v}.offset")]       # Baofeng UV-5R


def _vfo_settings(st, v):
    for grp, fn, sn, on in VFO_NAMES:
        f = find_named(st, grp, fn.format(v=v))
        if f is not None:
            return f, find_named(st, grp, sn.format(v=v)), find_named(st, grp, on.format(v=v))
    return None, None, None


def vfo_states(r):
    """Frequency-mode (VFO) A-D: receive freq and the transmit freq it implies."""
    try:
        st = r.get_settings()
    except Exception:  # noqa: BLE001 - radios without readable settings
        return []
    out = []
    for v in "abcd":
        f, sh, off = _vfo_settings(st, v)
        try:
            freq = float(str(f.value))
        except (AttributeError, ValueError):
            continue
        shift = str(sh.value) if sh else "Off"
        try:
            o = float(str(off.value)) if off else 0.0
        except ValueError:
            o = 0.0
        tx = freq + o if shift == "+" else freq - o if shift == "-" else freq
        out.append({"vfo": v.upper(), "freq": freq, "shift": shift, "offset": o,
                    "tx": round(tx, 6)})
    return out


# ------------------------------------------------ recommended mobile setup
def recommendations(r, callsign="", low_power=False):
    """Suggested settings for a 50 W radio. Only items that differ.

    low_power: suggest Low on every transmit channel and frequency mode
    (indoor antenna, SWR not yet checked).
    """
    st = r.get_settings()
    cur = lambda g, n: (lambda s: str(s.value).strip() if s else None)(find_named(st, g, n))
    recs = []
    if low_power:
        hi = [m.number for m in (r.get_memory(i) for i in range(*bounds(r)))
              if not m.empty and m.duplex != "off" and str(m.power) == "High"]
        vfo_hi = [v for v in "abcd" if cur("work", f"vfo.{v}.power") == "High"]
        if hi or vfo_hi:
            recs.append({"id": "low_power", "label": "Transmit power",
                         "current": f"High on {len(hi)} channel(s)" + (f" + frequency mode {', '.join(v.upper() for v in vfo_hi)}" if vfo_hi else ""),
                         "suggested": "Low (10 W) everywhere",
                         "reason": "Your antenna is indoors and its SWR hasn't been checked. Low "
                                   "power protects the radio and keeps RF exposure down. Tick "
                                   "\"I've checked SWR\" in Range test to stop this suggestion.",
                         "changes": [["mem_power", n, "Low"] for n in hi] +
                                    [["work", f"vfo.{v}.power", "Low"] for v in vfo_hi],
                         "safety": True})

    def rec(id_, label, current, suggested, reason, changes, safety=False):
        if current is not None and str(current) != str(suggested):
            recs.append({"id": id_, "label": label, "current": str(current),
                         "suggested": str(suggested), "reason": reason,
                         "changes": changes, "safety": safety})

    for v in vfo_states(r):
        if rt.licence_rule() != "off" and not rt.is_ham(v["tx"] * 1e6):
            uhf = v["freq"] >= 300
            to = "446.000000" if uhf else "146.520000"
            rec(f"vfo_{v['vfo']}", f"Frequency mode {v['vfo']}",
                f"{v['freq']:.4f} (transmits {v['tx']:.4f})", f"{float(to):.3f} simplex",
                "Would transmit outside your ham privileges. Moves it to the national "
                f"{'70 cm' if uhf else '2 m'} simplex calling frequency.",
                [["work", f"vfo.{v['vfo'].lower()}.freq", to],
                 ["work", f"vfo.{v['vfo'].lower()}.shiftd", "Off"]], safety=True)
    disp = [cur("basic", f"settings.c{x}mdf") for x in "abcd"]
    if any(d and d != "Name" for d in disp):
        rec("display", "Display mode A–D", " / ".join(d or "?" for d in disp), "Name",
            "Shows the channel name (e.g. K5PRK) instead of the frequency — easier to "
            "read at a glance while driving.",
            [["basic", f"settings.c{x}mdf", "Name"] for x in "abcd"])
    rec("scan", "Scan resume", cur("basic", "settings.screv"), "CO (carrier operated)",
        "Stays on a busy channel until the signal stops, so you hear both sides of a "
        "conversation instead of jumping away after a few seconds.",
        [["basic", "settings.screv", "CO (carrier operated)"]])
    sql = cur("basic", "settings.sql")
    if sql is not None and sql.isdigit() and int(sql) < 2:
        rec("squelch", "Squelch level", sql, "2",
            "Level 1 can open on ignition and road noise in a car. Lower it again if "
            "weak repeaters stop coming through.", [["basic", "settings.sql", 2]])
    rec("ste", "Squelch tail eliminate", cur("basic", "settings.ste"), "True",
        "Removes the burst of static at the end of simplex transmissions.",
        [["basic", "settings.ste", True]])
    cs = re.sub(r"[^A-Z0-9/]", "", str(callsign or "").upper())[:8]
    if cs:
        rec("callsign", "Power-on message", cur("advanced", "poweron_msg.line1"), cs,
            "Shows your call sign at power-on — handy if the radio is lost or borrowed.",
            [["advanced", "poweron_msg.line1", cs.ljust(8)]])
    return recs


# ------------------------------------------------------ four display windows
WINDOWS = "ABCD"


def is_weather(m):
    return 162.39e6 <= m.freq <= 162.56e6


def windows_state(r):
    st = r.get_settings()
    val = lambda g, n: (lambda s: str(s.value).strip() if s else None)(find_named(st, g, n))
    out = {"main": val("work", "settings2.dispab"), "tmr": val("basic", "settings.tmr"),
           "tmr_tx": val("basic", "settings.tmrtx"), "tmr_return": val("basic", "settings.tmrmr"),
           "windows": []}
    for w in WINDOWS:
        mode = val("work", f"settings2.vfomr{w.lower()}")
        ch = val("work", f"settings2.mrch{w.lower()}")
        item = {"window": w, "mode": mode, "channel": int(ch) if ch and ch.isdigit() else None}
        if mode == "Channel" and item["channel"] is not None:
            m = r.get_memory(item["channel"])
            item["label"] = "(empty)" if m.empty else f"{m.name.strip()} {mhz(m.freq):.4f}"
        else:
            item["label"] = f"frequency mode {val('work', f'vfo.{w.lower()}.freq')}"
        out["windows"].append(item)
    return out


def reach_by_freq(entries):
    """Range-test log entries -> {'147.1800': 'got_in'|'heard'|'not_heard'}."""
    rank = {"got_in": 0, "heard": 1, "not_heard": 2}
    out = {}
    for e in (entries or {}).values():
        try:
            f = f"{float(e.get('freq')):.4f}"
        except (TypeError, ValueError):
            continue
        s = "got_in" if e.get("got_in") else "heard" if e.get("heard") is True else \
            "not_heard" if e.get("heard") is False else None
        if s and (f not in out or rank[s] < rank[out[f]]):
            out[f] = s
    return out


def windows_suggest(r, where="home", reach=None):
    """Pick four channels: main repeater, 2nd repeater, simplex calling, 3rd repeater.

    With range-test results (`reach` from reach_by_freq), repeaters you got
    into come first, then ones you heard, then untested; ones you didn't hear
    are left out. At home, repeaters you heard outside 0-19 are included too.
    """
    reach = reach or {}
    status = lambda m: reach.get(f"{mhz(m.freq):.4f}")
    lo, hi = (0, 19) if where == "home" else (100, 199)
    mems = [m for m in (r.get_memory(i) for i in range(lo, hi + 1)) if not m.empty]
    if where == "home":
        mems += [m for m in (r.get_memory(i) for i in range(20, bounds(r)[1]))
                 if not m.empty and status(m) in ("got_in", "heard")]
    order = {"got_in": 0, "heard": 1, None: 2}
    rpt = [m for m in mems if m.duplex in ("+", "-") and not is_weather(m)
           and status(m) != "not_heard"]
    rpt.sort(key=lambda m: (order.get(status(m), 2), m.number))
    vhf = [m for m in rpt if m.freq < 300e6]
    uhf = [m for m in rpt if m.freq >= 300e6]
    if not rpt:
        return []
    picks, used = [], set()
    proof = {"got_in": " — you got in during the range test",
             "heard": " — you heard it in the range test"}

    freqs = set()

    def take(cands, why):
        for m in cands:
            if m.number not in used and m.freq not in freqs:   # never the same repeater twice
                used.add(m.number)
                freqs.add(m.freq)
                picks.append({"channel": m.number, "label": f"{m.name.strip()} {mhz(m.freq):.4f}",
                              "why": why + proof.get(status(m), ""), "reach": status(m)})
                return True
        return False
    block = "home block (0–19)" if where == "home" else "trip block (100–199)"
    take(vhf or rpt, ("Main: best 2 m repeater" if reach else "Main: the first 2 m repeater in your " + block))
    take(uhf or rpt, "Second repeater (70 cm if there is one)")
    calling = [m for i in range(*bounds(r)) for m in [r.get_memory(i)]
               if not m.empty and abs(m.freq - 146.52e6) < 1000]
    if not take(calling, "146.520 national simplex calling frequency"):
        take(rpt, "Another repeater (no 146.520 channel found)")
    take(rpt, "Another repeater")
    if len(picks) < 4:
        take([m for m in mems if not is_weather(m)], "Another channel")
    for w, p in zip(WINDOWS, picks):
        p["window"] = w
    return picks


def apply_windows(r, chans, main="A", quad=True, lock_tx=True):
    """chans: {'A': 0, 'B': 1, ...} channel numbers; None leaves a window alone."""
    from chirp import settings as rs
    notes = []
    st = r.get_settings()

    def put(group, name, value):
        s = find_named(st, group, name)
        if s is None:
            raise LookupError_(f"This radio has no setting {name}.")
        s.value.set_value(value)
    lo, hi = bounds(r)
    weather = set()                         # weather broadcasts nonstop: don't watch those lines
    for w in WINDOWS:
        ch = chans.get(w)
        if ch is None or ch == "":
            cur = find_named(st, "work", f"settings2.mrch{w.lower()}")
            mode = find_named(st, "work", f"settings2.vfomr{w.lower()}")
            if cur is not None and mode is not None and str(mode.value) == "Channel":
                m = r.get_memory(int(cur.value))
                if not m.empty and is_weather(m):
                    weather.add(w)
            continue
        ch = int(ch)
        if not lo <= ch < hi:
            raise LookupError_(f"Window {w}: channel {ch} doesn't exist.")
        m = r.get_memory(ch)
        if m.empty:
            raise LookupError_(f"Window {w}: channel {ch} is empty.")
        if is_weather(m):
            weather.add(w)
        if w == main and m.duplex == "off":
            notes.append(f"Main window {w} (ch {ch}) is receive-only, so you can't "
                         "transmit from it.")
        put("work", f"settings2.vfomr{w.lower()}", "Channel")
        put("work", f"settings2.mrch{w.lower()}", ch)
    if main not in WINDOWS:
        raise LookupError_("Main window must be A, B, C or D.")
    put("work", "settings2.dispab", main)
    if quad is not None:                    # None = leave multi-watch as it is
        others = [w for w in WINDOWS if w != main and w not in weather]
        tmr = ("A+B+C+D" if len(others) == 3 else "M+" + "+".join(others) if others else "OFF") if quad else "OFF"
        put("basic", "settings.tmr", tmr)
        if quad and weather - {main}:
            notes.append(f"Quad watch listens to {', '.join([main] + others)}; weather on "
                         f"{', '.join(sorted(weather - {main}))} is left out (it broadcasts nonstop). "
                         "Switch to that line to hear the forecast.")
    if lock_tx:
        put("basic", "settings.tmrtx", "Fixed")
        put("basic", "settings.tmrmr", "Off")
    r.set_settings(st)
    return notes


def apply_recommendations(r, recs):
    from chirp import settings as rs
    st = r.get_settings()
    levels = {str(p): p for p in r.get_features().valid_power_levels}
    for rec in recs:                        # channel power first (separate from settings)
        for kind, ch, value in rec["changes"]:
            if kind == "mem_power":
                m = r.get_memory(int(ch))
                if not m.empty:
                    m.power = levels[value]
                    r.set_memory(m)
    for rec in recs:
        for group, name, value in rec["changes"]:
            if group == "mem_power":
                continue
            s = find_named(st, group, name)
            if s is None:
                raise LookupError_(f"This radio has no setting {name}.")
            s.value.set_value(value)
    r.set_settings(st)


def bounds(r):
    lo, hi = r.get_features().memory_bounds
    return lo, hi + 1


# ------------------------------------------------------------ diff/compare
def settings_flat(r):
    from chirp import settings as rs
    flat = {}

    def walk(group, path, labels):
        for e in group:
            p, lab = path + (e.get_name(),), labels + (e.get_shortname(),)
            if isinstance(e, rs.RadioSetting):
                v = ", ".join(str(x) for x in e.value) if len(e) != 1 else str(e.value)
                flat["/".join(p)] = (" > ".join(lab), v.rstrip())
            else:
                walk(e, p, lab)
    walk(r.get_settings(), (), ())
    return flat


def diff_radios(a, b):
    chans = []
    for i in range(*bounds(a)):
        x, y = rt.fmt(a.get_memory(i)), rt.fmt(b.get_memory(i))
        if x != y:
            chans.append({"number": i, "old": x, "new": y})
    fa, fb = settings_flat(a), settings_flat(b)
    sets = [{"label": fb[k][0], "old": fa[k][1], "new": fb[k][1]}
            for k in fb if k in fa and fa[k][1] != fb[k][1]]
    return chans, sets


def _settings_by_path(st):
    from chirp import settings as rs
    out = {}

    def walk(group, path):
        for e in group:
            p = path + (e.get_name(),)
            if isinstance(e, rs.RadioSetting):
                out[p] = e
            else:
                walk(e, p)
    walk(st, ())
    return out


def rebase(base, work, fresh):
    """Carry the edits made in `work` (relative to `base`) onto `fresh`.

    `base` is what the radio held when editing started, `fresh` is what it
    holds now. Front-panel changes in `fresh` that the edits didn't touch are
    kept. Changes `fresh` in place; returns (channels, settings) carried.
    """
    n_ch = 0
    for i in range(*bounds(base)):
        b, w = base.get_memory(i), work.get_memory(i)
        if rt.fmt(b) != rt.fmt(w):
            n_ch += 1
            if w.empty:
                fresh.erase_memory(i)
            else:
                fresh.set_memory(w)
    sb = _settings_by_path(base.get_settings())
    sw = _settings_by_path(work.get_settings())
    fst = fresh.get_settings()
    sf = _settings_by_path(fst)
    n_set = 0
    for p, ws in sw.items():
        bs, fs = sb.get(p), sf.get(p)
        if bs is None or fs is None or len(ws) != 1 or len(fs) != 1:
            continue
        if str(ws.value) != str(bs.value) and str(fs.value) != str(ws.value):
            fs.value.set_value(ws.value.get_value())
            n_set += 1
    if n_set:
        fresh.set_settings(fst)
    return n_ch, n_set


# ----------------------------------------------------------- channel tools
def move_channels(r, op, src, dst, count=1):
    """copy / move a block of `count` channels from src to dst, or swap two."""
    lo, hi = bounds(r)
    count = int(count)
    if op == "swap":
        a, b = r.get_memory(src), r.get_memory(dst)
        for m, n in ((a, dst), (b, src)):
            if m.empty:
                r.erase_memory(n)
            else:
                m.number = n
                r.set_memory(m)
        return
    if count < 1 or src < lo or dst < lo or src + count > hi or dst + count > hi:
        raise LookupError_("That range runs past the end of the channel list.")
    mems = [r.get_memory(src + i) for i in range(count)]
    if op == "move":
        for i in range(count):
            r.erase_memory(src + i)
    for i, m in enumerate(mems):
        if m.empty:
            r.erase_memory(dst + i)
        else:
            m.number = dst + i
            r.set_memory(m)


def touched_by_move(op, src, dst, count):
    t = set(range(dst, dst + count))
    if op in ("move", "swap"):
        t |= set(range(src, src + (1 if op == "swap" else count)))
    if op == "swap":
        t |= {dst}
    return t


# --------------------------------------------------------------------- CSV
def export_csv(r, path):
    from chirp.drivers import generic_csv
    c = generic_csv.CSVRadio(None)
    for i in range(*bounds(r)):
        m = r.get_memory(i)
        if not m.empty:
            c.set_memory(m.dupe())
    c.save(path)


def read_csv(text):
    from chirp.drivers import generic_csv
    fd, path = tempfile.mkstemp(suffix=".csv")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as f:
            f.write(text)
        c = generic_csv.CSVRadio(None)
        try:
            c.load(path)
        except Exception as e:  # noqa: BLE001
            raise LookupError_(f"CHIRP couldn't read that CSV: {e}")
        return [m for m in c.get_memories() if not m.empty]
    finally:
        os.remove(path)


def csv_specs(r, mems, start):
    specs = []
    for i, m in enumerate(mems):
        s = mem_to_spec(m)
        s["channel"] = start + i
        s["power"] = power_name(r, m.power)
        if s.get("mode") not in r.get_features().valid_modes:
            s["mode"] = "FM"
        if m.tmode not in ("", "Tone", "TSQL"):
            s.pop("tone_mode", None)
            s.pop("tone", None)
        specs.append(s)
    return specs


# ------------------------------------------------------------ trip library
def safe_name(name):
    s = re.sub(r"[^A-Za-z0-9 _.-]", "", str(name or "")).strip(" .")[:60]
    if not s:
        raise LookupError_("Give the trip a name.")
    return s


def trip_from_range(r, name, lo=100, hi=199):
    chans = [mem_to_spec(m) for m in (r.get_memory(i) for i in range(lo, hi + 1))
             if not m.empty]
    return {"description": name, "saved": time.strftime("%Y-%m-%d"),
            "clear": [[lo, hi]], "channels": chans}


# --------------------------------------------------------------- geography
def miles(lat1, lon1, lat2, lon2):
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 3958.8 * 2 * math.asin(math.sqrt(a))


def route_position(pts, lat, lon):
    """(miles off the route, miles along it) for a point and a polyline."""
    best, along_total = (float("inf"), 0.0), 0.0
    for (a_lat, a_lon), (b_lat, b_lon) in zip(pts, pts[1:]):
        k = math.cos(math.radians((a_lat + b_lat) / 2))
        ax, ay = a_lon * 69.17 * k, a_lat * 69.0
        bx, by = b_lon * 69.17 * k, b_lat * 69.0
        px, py = lon * 69.17 * k, lat * 69.0
        dx, dy = bx - ax, by - ay
        seg = math.hypot(dx, dy) or 1e-9
        t = max(0.0, min(1.0, ((px - ax) * dx + (py - ay) * dy) / seg ** 2))
        d = math.hypot(px - (ax + t * dx), py - (ay + t * dy))
        if d < best[0]:
            best = (d, along_total + t * seg)
        along_total += seg
    return best


def parse_place(text):
    t = text.strip()
    m = re.match(r"^\s*(-?\d+(?:\.\d+)?)\s*,\s*(-?\d+(?:\.\d+)?)\s*$", t)
    if m:
        return {"label": t, "lat": float(m.group(1)), "lon": float(m.group(2)), "st": None}
    m = re.match(r"^(.+?)[,\s]+([A-Za-z]{2})$", t)
    if not m or m.group(2).upper() not in STATES:
        raise LookupError_(f'"{t}": write places as "City, ST" (e.g. "Waco, TX") '
                           "or as latitude, longitude.")
    return {"label": f"{m.group(1).strip().title()}, {m.group(2).upper()}",
            "city": m.group(1).strip(), "st": m.group(2).upper()}


def split_places(text):
    parts = [p for p in re.split(r"\s*(?:->|→|\bto\b|;|\n)\s*", text, flags=re.I) if p.strip()]
    if not parts:
        raise LookupError_("Enter a place, or a route like: Dallas, TX to Austin, TX")
    return [parse_place(p) for p in parts]


# -------------------------------------------------------------- RepeaterBook
class _Status:
    def __init__(self):
        self.fail = None

    def send_status(self, *a):
        pass

    def send_fail(self, msg):
        self.fail = msg
    set_fail = send_fail


def rb_state(st, service=""):
    """All RepeaterBook entries for a state (cached by CHIRP for 30 days). service "gmrs" gives
    the GMRS repeaters instead of the amateur ones."""
    from chirp.sources import base as chirp_sources, repeaterbook
    status = _Status()
    # Identify as Radio Elmer, not as the CHIRP app (agreed with CHIRP's author, who runs the mirror).
    chirp_ua = chirp_sources.HEADERS.get("User-Agent")
    chirp_sources.HEADERS["User-Agent"] = rd_paths.USER_AGENT
    try:
        path = repeaterbook.RepeaterBook().get_data(status, "United States", STATES[st], service)
    except Exception as e:  # noqa: BLE001
        raise LookupError_(f"Couldn't get RepeaterBook data for {st}: {e}")
    finally:
        chirp_sources.HEADERS["User-Agent"] = chirp_ua
    if not path:
        raise LookupError_(f"Couldn't get RepeaterBook data for {st}: "
                           f"{status.fail or 'no internet connection?'}")
    with open(path, encoding="utf-8") as f:
        return json.load(f).get("results", [])


def locate(place, rb_by_state):
    if "lat" in place:
        return place
    rows = [x for x in rb_by_state.get(place["st"], [])
            if (x.get("Nearest City") or "").strip().lower() == place["city"].lower()
            and x.get("Lat") and x.get("Long")]
    if not rows:
        raise LookupError_(f"Couldn't find {place['label']} in the repeater data. "
                           "Try a nearby larger town, or type latitude, longitude.")
    lat = sum(float(x["Lat"]) for x in rows) / len(rows)
    lon = sum(float(x["Long"]) for x in rows) / len(rows)
    return dict(place, lat=lat, lon=lon)


def _num(s):
    try:
        return float(s)
    except (TypeError, ValueError):
        return None


def find_repeaters(places_text, extra_states="", radius=15, bands=("2m", "70cm"),
                   open_only=True, service=""):
    places = split_places(places_text)
    states = {p["st"] for p in places if p.get("st")}
    states |= {s.strip().upper() for s in re.split(r"[,\s]+", extra_states or "") if s.strip()}
    bad = [s for s in states if s not in STATES]
    if bad:
        raise LookupError_(f"Unknown state code(s): {', '.join(bad)}")
    if not states:
        raise LookupError_('Add the state(s) to search, e.g. "TX".')
    data = {st: rb_state(st, service) for st in sorted(states)}
    if service:                             # few towns have a GMRS repeater: find places in both lists
        ham = {st: rb_state(st) for st in sorted(states)}
        pts = [locate(p, {st: data[st] + ham[st] for st in data}) for p in places]
    else:
        pts = [locate(p, data) for p in places]
    radius = float(radius)
    band_rng = {"2m": (144.1e6, 148e6), "70cm": (420e6, 450e6)}
    want = [band_rng[b] for b in bands if b in band_rng]
    if service == "gmrs":
        want = [(462.5e6, 462.75e6)]        # GMRS repeater outputs (channels 15-22)
    today = datetime.date.today()
    seen, out = set(), []
    for st, rows in data.items():
        for x in rows:
            if x.get("Operational Status") != "On-air" or x.get("FM Analog") != "Yes":
                continue
            if open_only and x.get("Use") != "OPEN":
                continue
            f = _num(x.get("Frequency"))
            lat, lon = _num(x.get("Lat")), _num(x.get("Long"))
            if not f or lat is None or lon is None:
                continue
            fhz = f * 1e6
            if not any(lo <= fhz <= hi for lo, hi in want):
                continue
            # only offer repeaters you can use: the input (where you transmit) must be licensed too
            if service == "gmrs":           # GMRS repeaters always listen 5 MHz up
                x["Input Freq"] = f"{f + 5:.4f}"
            inp_hz = (_num(x.get("Input Freq")) or f) * 1e6
            if rt.licence_problem(round(fhz), round(inp_hz), "+" if inp_hz > fhz + 1000 else ""):
                continue
            if len(pts) == 1:
                off, along = miles(pts[0]["lat"], pts[0]["lon"], lat, lon), None
            else:
                off, along = route_position([(p["lat"], p["lon"]) for p in pts], lat, lon)
            if off > radius:
                continue
            key = (x.get("Callsign"), round(f, 4))
            if key in seen:
                continue
            seen.add(key)
            inp = _num(x.get("Input Freq")) or f
            dup, offs = "", 0.0
            if abs(inp - f) > 0.0009:
                dup, offs = ("+" if inp > f else "-"), round(abs(inp - f), 4)
            pl = (x.get("PL") or "").strip()
            tone = _num(pl)
            updated = x.get("Last Update") or ""
            try:
                age = (today - datetime.date.fromisoformat(updated)).days / 365.25
            except ValueError:
                age = None
            tags = [k for k in ("ARES", "RACES", "SKYWARN") if x.get(k) == "Yes"]
            if (x.get("EchoLink Node") or "").strip():
                tags.append("EchoLink")
            if (x.get("AllStar Node") or "").strip():
                tags.append("AllStar")
            out.append({
                "id": f"{x.get('State ID')}-{x.get('Rptr ID')}",
                "callsign": x.get("Callsign") or "", "freq": round(f, 4),
                "duplex": dup, "offset": offs, "tone": tone,
                "tone_raw": pl, "dcs": bool(pl) and tone is None,
                "city": x.get("Nearest City") or "", "state": st,
                "landmark": x.get("Landmark") or "",
                "miles": round(off, 1), "along": None if along is None else round(along, 1),
                "updated": updated, "age_years": None if age is None else round(age, 1),
                "use": x.get("Use"), "tags": tags,
                "notes": (x.get("Notes") or "").strip()[:200],
            })
    out.sort(key=lambda r: (r["along"] if r["along"] is not None else r["miles"], r["freq"]))
    return {"places": [{"label": p["label"], "lat": round(p["lat"], 4),
                        "lon": round(p["lon"], 4)} for p in pts],
            "states": sorted(states), "results": out}


def repeater_specs(items, start=100, end=199, power="High"):
    """Turn chosen repeaters into plan channels, named by call sign."""
    if len(items) > end - start + 1:
        raise LookupError_(f"That's {len(items)} repeaters; the trip block holds "
                           f"{end - start + 1}. Untick some.")
    calls = {}
    for it in items:
        calls.setdefault(it["callsign"], []).append(it)
    names = {}
    for call, group in calls.items():
        vhf = [g for g in group if g["freq"] < 300]
        uhf = [g for g in group if g["freq"] >= 300]
        for i, g in enumerate(vhf):
            names[id(g)] = call[:8] if i == 0 else f"{call[:6]}{i + 1}"
        for i, g in enumerate(uhf):
            names[id(g)] = f"{call[:6]} U" if i == 0 else f"{call[:5]}U{i + 1}"
    specs, notes = [], []
    for i, it in enumerate(items):
        s = {"channel": start + i, "freq": it["freq"], "name": names[id(it)] or it["city"][:8],
             "duplex": it["duplex"], "offset": it["offset"], "power": power}
        if it.get("tone"):
            s["tone_mode"], s["tone"] = "Tone", it["tone"]
        elif it.get("dcs"):
            notes.append(f"ch {start + i} {it['callsign']}: uses DCS {it['tone_raw']}; "
                         "set the tone by hand.")
        specs.append(s)
    return specs, notes


# ------------------------------------------------------------ station / reach
# Rough, conservative talk-in ranges to a typical wide-area repeater from a
# 50 W radio. Repeater height and terrain change these a lot; the listening
# test replaces the guess with what you actually hear.
SETUPS = {
    "indoor": ("Indoor antenna on a desk or shelf", 10),
    "window": ("Indoor antenna at a window or in the attic", 15),
    "mobile": ("Car with a roof mag-mount antenna", 25),
    "outdoor": ("Outdoor antenna on the roof or a mast", 40),
}
TEST_BLOCK = (150, 199)


def setup_info(key):
    label, miles = SETUPS.get(key, SETUPS["indoor"])
    return {"key": key if key in SETUPS else "indoor", "label": label, "miles": miles}


def reach_class(miles, radius):
    if miles <= radius * 0.6:
        return "likely"
    if miles <= radius:
        return "maybe"
    return "far"


def reach_key(callsign, freq):
    return f"{(callsign or '').upper()}|{float(freq):.4f}"


# --------------------------------------------------------- NOAA weather radio
def nwr_data(max_age_days=30):
    import requests
    os.makedirs(CACHE, exist_ok=True)
    path = os.path.join(CACHE, "nwr.json")
    fresh = os.path.exists(path) and time.time() - os.path.getmtime(path) < max_age_days * 86400
    if not fresh:
        try:
            r = requests.get(NWR_URL, headers=UA, timeout=30)
            r.raise_for_status()
            txt = r.text.strip()
            txt = txt[txt.index("["): txt.rindex("]") + 1]
            data = json.loads(txt)
            with open(path, "w", encoding="utf-8") as f:
                json.dump(data, f)
            return data
        except Exception as e:  # noqa: BLE001
            if not os.path.exists(path):
                raise LookupError_(f"Couldn't get the NOAA station list from weather.gov: {e}")
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def find_weather(place_text, radius=60):
    places = split_places(place_text)
    dest = places[-1]
    if "lat" not in dest:
        dest = locate(dest, {dest["st"]: rb_state(dest["st"])})
    out = []
    for s in nwr_data():
        lat, lon, f = _num(s.get("lat")), _num(s.get("lon")), _num(s.get("freq"))
        if lat is None or lon is None or not f:
            continue
        d = miles(dest["lat"], dest["lon"], lat, lon)
        if d <= radius:
            out.append({"callsign": s.get("callsign", ""), "freq": f,
                        "site": f"{s.get('sitename', '')}, {s.get('sitestate', '')}",
                        "status": s.get("status", ""), "power": s.get("power", ""),
                        "miles": round(d, 1)})
    out.sort(key=lambda x: x["miles"])
    return {"place": dest["label"], "stations": out}


def weather_specs(stations, lo=20, hi=29):
    """Nearest stations first (one per frequency), then the rest of WX1-WX7."""
    specs, used = [], set()
    for s in stations:
        f = round(float(s["freq"]), 3)
        if f in used or len(specs) >= hi - lo + 1:
            continue
        used.add(f)
        specs.append({"freq": f, "name": (s.get("callsign") or "WX")[:8]})
    for i, f in enumerate(NOAA):
        if f not in used and len(specs) < hi - lo + 1:
            used.add(f)
            specs.append({"freq": f, "name": f"WX{i + 1}"})
    return [dict(s, channel=lo + i, duplex="off", power="Low", mode="FM", skip=True)
            for i, s in enumerate(specs)]
