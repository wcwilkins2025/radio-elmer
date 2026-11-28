#!/usr/bin/env python3
"""radio_tool.py - program a BTECH UV-50X2 through CHIRP's driver library.

Subcommands
  ports                               list serial ports (find the PC04 cable)
  download --port COM5 [--out f.img]  read the radio into an image file
  list --img f.img [--from N --to M]  show programmed channels
  apply --img f.img --plan plan.json --out new.img [--allow-home]
                                      build a new image from a plan (no radio I/O)
  diff --old a.img --new b.img        show channel changes between two images
  upload --port COM5 --img f.img --yes
                                      write an image to the radio

The radio is only touched by `download` and `upload`. Everything else works on
files, so changes can be reviewed before anything is written to the radio.
"""
import argparse, json, os, sys, time, warnings
warnings.filterwarnings("ignore")

import rd_paths

from chirp import chirp_common, directory
directory.import_drivers()
warnings.simplefilter("ignore")

MODEL_IDS = {"g1": "BTECH_UV-50X2", "g2": "BTECH_UV-50X2_G2"}
HOME_RANGE = range(0, 20)          # protected unless --allow-home
BACKUP_DIR = rd_paths.data("backups")      # in the user's Radio Elmer folder


# NOAA Weather Radio: the one thing outside the ham bands we program, and only
# ever receive-only (listening needs no licence; weather alerts matter on the road).
NOAA_WX = {162_400_000, 162_425_000, 162_450_000, 162_475_000,
           162_500_000, 162_525_000, 162_550_000}
# GMRS/FRS channel frequencies (FRS 1-22 = GMRS 1-22; 15-22 are also repeater outputs)
# Which licence the radio being programmed works under: "ham" (Part 97) or "gmrs" (Part 95E,
# certified GMRS radios only). Radio Elmer sets it for the radio it's working on.
SERVICE = "ham"
GMRS_MAIN = {462_550_000 + 25_000 * i for i in range(8)}            # channels 15-22 (repeater outputs)
GMRS_REPEATER_IN = {f + 5_000_000 for f in GMRS_MAIN}                # repeater inputs, +5 MHz
GMRS_FREQS = ({462_562_500 + 25_000 * i for i in range(7)} |
              {467_562_500 + 25_000 * i for i in range(7)} |
              {462_550_000 + 25_000 * i for i in range(8)})
# ---------------------------------------------------------------- licence rules
# US amateur privileges by licence class: 47 CFR 97.301 (who may transmit where)
# and 97.305 (which emissions where). Frequencies in kHz.
# Kinds: c = CW, d = RTTY/data, p = phone (FM, AM, SSB, digital voice),
#        s = phone, SSB only (Technician/Novice on 10 m).
# CW is allowed anywhere a class may transmit. 60 m (channelised, special
# power rules) is deliberately left out. Check against the current FCC rules
# before relying on it for HF.
_VHF_UP = [(50_000, 50_100, "c"), (50_100, 54_000, "cdp"), (144_000, 144_100, "c"),
           (144_100, 148_000, "cdp"), (222_000, 225_000, "cdp"), (420_000, 450_000, "cdp"),
           (902_000, 928_000, "cdp"), (1_240_000, 1_300_000, "cdp"),
           (2_300_000, 2_310_000, "cdp"), (2_390_000, 2_450_000, "cdp")]
_TECH_HF = [(3_525, 3_600, "c"), (7_025, 7_125, "c"), (21_025, 21_200, "c"),
            (28_000, 28_300, "cd"), (28_300, 28_500, "cs")]
_GEN_COMMON = [(1_800, 2_000, "cdp"), (10_100, 10_150, "cd"), (18_068, 18_110, "cd"),
               (18_110, 18_168, "cp"), (24_890, 24_930, "cd"), (24_930, 24_990, "cp"),
               (28_000, 28_300, "cd"), (28_300, 29_700, "cp")]
PRIVILEGES = {
    "novice": _TECH_HF + [(222_000, 225_000, "cdp"), (1_270_000, 1_295_000, "cdp")],
    "technician": _TECH_HF + _VHF_UP,
    "general": _GEN_COMMON + _VHF_UP + [
        (3_525, 3_600, "cd"), (3_800, 4_000, "cp"), (7_025, 7_125, "cd"), (7_175, 7_300, "cp"),
        (14_025, 14_150, "cd"), (14_225, 14_350, "cp"), (21_025, 21_200, "cd"), (21_275, 21_450, "cp")],
    "advanced": _GEN_COMMON + _VHF_UP + [
        (3_525, 3_600, "cd"), (3_700, 4_000, "cp"), (7_025, 7_125, "cd"), (7_125, 7_300, "cp"),
        (14_025, 14_150, "cd"), (14_175, 14_350, "cp"), (21_025, 21_200, "cd"), (21_225, 21_450, "cp")],
    "extra": _GEN_COMMON + _VHF_UP + [
        (3_500, 3_600, "cd"), (3_600, 4_000, "cp"), (7_000, 7_125, "cd"), (7_125, 7_300, "cp"),
        (14_000, 14_150, "cd"), (14_150, 14_350, "cp"), (21_000, 21_200, "cd"), (21_200, 21_450, "cp")],
}
CLASS_NAMES = {"novice": "Novice", "technician": "Technician", "general": "General",
               "advanced": "Advanced", "extra": "Amateur Extra"}
_CW, _DATA, _SSB = {"CW", "CWR"}, {"RTTY", "RTTYR", "DIG", "PKT", "DATA"}, {"USB", "LSB"}


def _licence():
    import json
    try:
        with open(rd_paths.data("license.json"), encoding="utf-8") as f:
            return json.load(f) or {}
    except (OSError, ValueError):
        return {}


def _current(rec):
    """An entered licence counts unless it says it's not active or has expired."""
    import datetime
    if not rec or not rec.get("call"):
        return False
    if rec.get("status") and str(rec["status"]).lower() != "active":
        return False
    try:
        return datetime.date.fromisoformat(str(rec["expires"])) >= datetime.date.today()
    except (KeyError, TypeError, ValueError):
        return True                         # no expiry entered


def ham_class():
    """'technician', 'general', ... or None (no current amateur licence)."""
    a = _licence().get("amateur") or {}
    if not _current(a):
        return None
    c = str(a.get("class", "")).strip().lower().replace("amateur ", "")
    return c if c in PRIVILEGES else None


def segments(cls=None):
    """[(lo_hz, hi_hz, kinds)] the current licence may transmit on."""
    cls = cls or ham_class()
    return [(lo * 1000, hi * 1000, k) for lo, hi, k in PRIVILEGES.get(cls, [])]


def _kind(mode):
    m = str(mode or "FM").upper()
    return "c" if m in _CW else "d" if m in _DATA else "s" if m in _SSB else "p"


def can_transmit(freq, mode="FM"):
    k = _kind(mode)
    for lo, hi, kinds in segments():
        if lo <= freq <= hi and (k in kinds or (k == "s" and "p" in kinds)):
            return True
    return False


def in_privileges(freq):
    """Inside a band the licence covers at all (used for receive)."""
    return any(lo <= freq <= hi for lo, hi, _ in segments())


def tx_ranges():
    """Merged transmit ranges for any mode (for shading in the page)."""
    out = []
    for lo, hi, _ in sorted(segments()):
        if out and lo <= out[-1][1]:
            out[-1][1] = max(out[-1][1], hi)
        else:
            out.append([lo, hi])
    return [tuple(x) for x in out]


def licensed_msg():
    cls = ham_class()
    if not cls:
        return "no current amateur licence is saved; add yours on the Licenses tab"
    return f"your {CLASS_NAMES[cls]} licence's privileges"


def is_ham(freq, mode="FM"):
    """May transmit here in this mode under the saved licence."""
    return can_transmit(freq, mode)


def gmrs_licensed():
    """True if license.json holds an active, unexpired GMRS licence."""
    return _current(_licence().get("gmrs") or {})


def gmrs_listen_on():
    """The "GMRS/FRS listen-only" option (Licenses → GMRS). Off by default; only
    takes effect while the GMRS licence is active."""
    import json
    try:
        with open(rd_paths.data("radio_elmer.json"), encoding="utf-8") as f:
            on = bool((json.load(f) or {}).get("gmrs_listen"))
    except (OSError, ValueError):
        on = False
    return on and gmrs_licensed()


# What Radio Elmer lets you program (Licenses tab; radio_elmer.json "licence_rule"):
#   licensed     - only frequencies your licence covers (default; US rules)
#   rx_anywhere  - also receive-only channels on any frequency (airband, marine...);
#                  transmitting still follows your licence
#   off          - no licence checks (e.g. outside the US): like the CHIRP app.
#                  You are responsible for what you transmit.
LICENCE_RULES = ("licensed", "rx_anywhere", "off")


def licence_rule():
    import json
    try:
        with open(rd_paths.data("radio_elmer.json"), encoding="utf-8") as f:
            v = (json.load(f) or {}).get("licence_rule")
    except (OSError, ValueError):
        v = None
    return v if v in LICENCE_RULES else "licensed"


def listen_only(rx):
    if SERVICE == "gmrs":                   # on a GMRS radio, GMRS is for talking; only weather is listen-only
        return 162_400_000 <= rx <= 162_550_000
    return _listen_only_ham(rx)


def _listen_only_ham(rx):
    """Frequencies programmed receive-only: NOAA weather always; GMRS/FRS when the
    listen-only option is on; anything outside your licence in "rx_anywhere"."""
    if rx in NOAA_WX:
        return True
    rule = licence_rule()
    if rule == "off":
        return False
    if rx in GMRS_FREQS and gmrs_listen_on():
        return True
    return rule == "rx_anywhere" and not in_privileges(rx)


def gmrs_problem(rx, tx, duplex):
    """For a certified GMRS radio: GMRS channels and GMRS repeaters only (NOAA receive-only)."""
    if 162_400_000 <= rx <= 162_550_000:
        return None if duplex == "off" else "NOAA weather is receive-only"
    if rx not in GMRS_FREQS:
        return f"{rx / 1e6:.4f} MHz isn't a GMRS channel, and this is a GMRS radio"
    if duplex == "off":
        return None
    if not gmrs_licensed():
        return "transmitting on GMRS needs your GMRS licence (add it on the Licenses tab)"
    if (duplex == "" and tx in GMRS_FREQS) or (duplex == "+" and rx in GMRS_MAIN and tx == rx + 5_000_000):
        return None
    return f"it would transmit on {tx / 1e6:.4f} MHz, which isn't a GMRS channel or GMRS repeater input"


def licence_problem(rx, tx, duplex, mode="FM"):
    """None if this channel may be programmed; otherwise the reason it can't.

    Rule: only program frequencies the user is licensed for (by licence class
    and mode). NOAA weather, and GMRS/FRS while a GMRS licence is active and
    the option is on, are allowed receive-only (the caller forces them
    receive-only). Business/marine/etc. are never programmed.
    """
    if SERVICE == "gmrs":
        return None if licence_rule() == "off" else gmrs_problem(rx, tx, duplex)
    if licence_rule() == "off" or listen_only(rx):
        return None
    if not in_privileges(rx):
        return f"{rx / 1e6:.4f} MHz isn't a frequency you're licensed for ({licensed_msg()})"
    if duplex != "off" and not can_transmit(tx, mode):
        return (f"it would transmit {str(mode or 'FM').upper()} on {tx / 1e6:.4f} MHz, outside "
                f"{licensed_msg()}")
    return None


def open_serial(port, rclass):
    import serial
    return serial.Serial(port=port, baudrate=rclass.BAUD_RATE,
                         timeout=0.5, write_timeout=2)


def load_img(path):
    return directory.get_radio_by_image(path)


def fmt(m):
    if m.empty:
        return f"{m.number:3d}  (empty)"
    tone = f"{m.tmode} {m.rtone if m.tmode=='Tone' else m.ctone if m.tmode=='TSQL' else ''}".strip()
    off = f"{m.offset/1e6:.3f}" if m.duplex in ("+", "-") else ("TX OFF" if m.duplex == "off" else "")
    pwr = str(m.power).split(" ")[0] if m.power else ""
    skip = "skip" if m.skip == "S" else ""
    return (f"{m.number:3d}  {m.freq/1e6:10.4f}  {m.name:<8}  {m.duplex or 'simplex':<7} "
            f"{off:<7} {tone:<10} {pwr:<5} {m.mode:<4} {skip}").rstrip()


def cmd_ports(a):
    from serial.tools import list_ports
    for p in list_ports.comports():
        print(f"{p.device:10} {p.description}  [{p.manufacturer or ''}]")


def backup_name(tag):
    os.makedirs(BACKUP_DIR, exist_ok=True)
    stem = os.path.join(BACKUP_DIR, time.strftime(f"%Y%m%d-%H%M%S-{tag}"))
    path, n = stem + ".img", 1
    while os.path.exists(path):            # never overwrite an earlier backup
        path, n = f"{stem}-{n}.img", n + 1
    return path


def cmd_download(a):
    rclass = directory.get_radio(MODEL_IDS[a.gen])
    radio = rclass(open_serial(a.port, rclass))
    radio.sync_in()
    backup = backup_name("download")       # always keep a dated copy
    radio.save_mmap(backup)
    print(f"Backup saved to {backup}")
    if a.out:
        radio.save_mmap(a.out)
        print(f"Downloaded to {a.out}")


def cmd_list(a):
    r = load_img(a.img)
    lo, hi = r.get_features().memory_bounds
    lo, hi = max(lo, a.frm), min(hi, a.to)
    for i in range(lo, hi + 1):
        m = r.get_memory(i)
        if not m.empty or a.all:
            print(fmt(m))


def build_mem(r, spec):
    f = r.get_features()
    m = chirp_common.Memory()
    m.number = int(spec["channel"])
    m.freq = int(round(float(spec["freq"]) * 1e6))
    if not any(lo <= m.freq < hi for lo, hi in f.valid_bands):
        raise ValueError(f"ch {m.number}: {spec['freq']} MHz is outside the radio's range")
    m.name = str(spec.get("name", ""))[: f.valid_name_length]
    m.duplex = spec.get("duplex", "")
    m.offset = int(round(float(spec.get("offset", 0)) * 1e6))
    if m.duplex in ("+", "-") and m.offset == 0:
        raise ValueError(f"ch {m.number}: duplex {m.duplex} needs an offset")
    tone = spec.get("tone")
    if tone is not None:
        tone = float(tone)
        if tone not in f.valid_tones:
            raise ValueError(f"ch {m.number}: {tone} is not a valid CTCSS tone")
        m.tmode = spec.get("tone_mode", "Tone")
        m.rtone = m.ctone = tone
    m.mode = spec.get("mode", "FM")
    pw = spec.get("power", "High").lower()
    m.power = next(p for p in f.valid_power_levels if str(p).lower().startswith(pw))
    m.skip = "S" if spec.get("skip") else ""
    # Only program frequencies the user is licensed for; weather is receive-only.
    tx = (m.offset if m.duplex == "split" else
          m.freq + (m.offset if m.duplex == "+" else -m.offset if m.duplex == "-" else 0))
    if listen_only(m.freq):
        if m.duplex != "off":
            m.duplex, m.offset = "off", 0
            kind = "NOAA weather" if m.freq in NOAA_WX else "GMRS/FRS (this radio isn't GMRS-certified)"
            print(f"note: ch {m.number} ({spec['freq']}) is {kind} - set receive-only")
    else:
        why = licence_problem(m.freq, tx, m.duplex, m.mode)
        if why:
            raise ValueError(f"ch {m.number}: not programmed - {why}.")
    return m


def in_ranges(n, ranges):
    return any(lo <= n <= hi for lo, hi in ranges)


def cmd_apply(a):
    r = load_img(a.img)
    plan = json.load(open(a.plan))
    clear = [tuple(x) for x in plan.get("clear", [])]
    chans = plan.get("channels", [])
    touched = set(int(c["channel"]) for c in chans)
    for lo, hi in clear:
        touched.update(range(lo, hi + 1))
    home_hit = sorted(n for n in touched if n in HOME_RANGE)
    if home_hit and not a.allow_home:
        sys.exit(f"Plan touches home channels {home_hit}. Re-run with --allow-home if intended.")
    for lo, hi in clear:
        for n in range(lo, hi + 1):
            r.erase_memory(n)
    for spec in chans:
        r.set_memory(build_mem(r, spec))
    for n in plan.get("skip", []):           # mark existing channels skip-in-scan
        m = r.get_memory(n)
        if not m.empty:
            m.skip = "S"; r.set_memory(m)
    for n in plan.get("unskip", []):
        m = r.get_memory(n)
        if not m.empty:
            m.skip = ""; r.set_memory(m)
    r.save_mmap(a.out)
    print(f"Wrote {a.out}")


def cmd_diff(a):
    o, n = load_img(a.old), load_img(a.new)
    lo, hi = o.get_features().memory_bounds
    changes = 0
    for i in range(lo, hi + 1):
        x, y = fmt(o.get_memory(i)), fmt(n.get_memory(i))
        if x != y:
            changes += 1
            print(f"- {x}\n+ {y}")
    print(f"{changes} channel(s) changed")


def cmd_upload(a):
    if not a.yes:
        sys.exit("Refusing to upload without --yes (confirm with the user first).")
    r_img = load_img(a.img)
    rclass = r_img.__class__
    radio = rclass(open_serial(a.port, rclass))
    radio.load_mmap(a.img)
    radio.sync_out()
    print("Upload complete. Power-cycle the radio.")


def main():
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    s = p.add_subparsers(dest="cmd", required=True)
    s.add_parser("ports").set_defaults(fn=cmd_ports)
    d = s.add_parser("download"); d.add_argument("--port", required=True)
    d.add_argument("--out"); d.add_argument("--gen", choices=MODEL_IDS, default="g1")
    d.set_defaults(fn=cmd_download)
    l = s.add_parser("list"); l.add_argument("--img", required=True)
    l.add_argument("--from", dest="frm", type=int, default=0)
    l.add_argument("--to", type=int, default=199); l.add_argument("--all", action="store_true")
    l.set_defaults(fn=cmd_list)
    ap = s.add_parser("apply"); ap.add_argument("--img", required=True)
    ap.add_argument("--plan", required=True); ap.add_argument("--out", required=True)
    ap.add_argument("--allow-home", action="store_true"); ap.set_defaults(fn=cmd_apply)
    df = s.add_parser("diff"); df.add_argument("--old", required=True)
    df.add_argument("--new", required=True); df.set_defaults(fn=cmd_diff)
    u = s.add_parser("upload"); u.add_argument("--port", required=True)
    u.add_argument("--img", required=True); u.add_argument("--yes", action="store_true")
    u.set_defaults(fn=cmd_upload)
    a = p.parse_args(); a.fn(a)


if __name__ == "__main__":
    main()
