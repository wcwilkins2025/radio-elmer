"""rd_paths.py - where Radio Elmer keeps things.

APP  = this folder: the code, the page and the sound-processor files. It never
       holds anyone's data, so it can be copied or shared as it is.
DATA = the user's own folder: licence, settings, radios, working copies,
       backups, trips, equipment, logs. Default: Documents\\Radio Elmer.
       Set RADIOELMER_DATA to use another folder (tests use this).

Radio Elmer was called Radio Desk before 0.9.0: its folder was Documents\\Radio
Desk and its settings file radio_desk.json. Older versions still kept the data
next to the code. On first start, setup() copies either into DATA (never
overwriting, never deleting the originals).
"""
import json
import os
import shutil
import sys
import time

APP = os.path.dirname(os.path.abspath(__file__))
APP_NAME = "Radio Elmer"
VERSION = "0.9.1-beta"                  # Radio Elmer's version (see CHANGELOG.md)
# How Radio Elmer identifies itself on the web. CHIRP's author (Dan Smith, KK7DS) added exactly
# "RadioElmer/0.9.0" to the list his RepeaterBook mirror (data.chirpmyradio.com) recognises, on
# 2026-11-11. It's pinned, not taken from VERSION, so a new version can't lose access by surprise:
# ask him before changing it.
USER_AGENT = "RadioElmer/0.9.0"
PREFS = "radio_elmer.json"              # the settings file in DATA (was radio_desk.json)


def _documents():
    """The real Documents folder (may be redirected, e.g. by cloud sync)."""
    if sys.platform == "win32":
        try:
            import ctypes
            import uuid
            guid = uuid.UUID("{FDD39AD0-238F-46AF-ADB4-6C85480369C7}").bytes_le   # FOLDERID_Documents
            buf, out = ctypes.create_string_buffer(guid, 16), ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(buf, 0, None, ctypes.byref(out)) == 0:
                path = out.value
                ctypes.windll.ole32.CoTaskMemFree(out)
                if path:
                    return path
        except (OSError, AttributeError, ValueError):
            pass
    return os.path.join(os.path.expanduser("~"), "Documents")


_ENV_DATA = os.environ.get("RADIOELMER_DATA") or os.environ.get("RADIODESK_DATA")
DATA = os.path.abspath(_ENV_DATA or os.path.join(_documents(), APP_NAME))
OLD_DATA = os.path.join(_documents(), "Radio Desk")     # the folder's name before the rename
CACHE = os.path.join(DATA, "cache")
MARKER = os.path.join(DATA, ".copied-from-app-folder.json")
RENAMED_MARKER = os.path.join(DATA, ".copied-from-radio-desk.json")

# CHIRP versions installed by "Update CHIRP drivers" (see chirp_update.py). The active
# one goes first on the path, so `import chirp` anywhere in Radio Elmer uses it.
CHIRP_ROOT = os.path.abspath(os.environ.get("RADIOELMER_CHIRP") or os.environ.get("RADIODESK_CHIRP") or os.path.join(
    os.environ.get("LOCALAPPDATA") or os.path.join(os.path.expanduser("~"), ".local", "share"), "RadioElmer", "chirp"))
CHIRP_ACTIVE = ""
CHIRP_PROBLEM = ""


def _use_chirp_version():
    global CHIRP_ACTIVE, CHIRP_PROBLEM
    try:
        with open(os.path.join(CHIRP_ROOT, "active.json"), encoding="utf-8") as f:
            vid = (json.load(f) or {}).get("active")
    except (OSError, ValueError):
        return
    folder = os.path.join(CHIRP_ROOT, str(vid or ""))
    if not vid or not os.path.isdir(os.path.join(folder, "chirp")):
        return
    sys.path.insert(0, folder)
    try:
        import chirp.directory              # noqa: F401 - make sure it really loads
        CHIRP_ACTIVE = vid
    except Exception as e:                  # noqa: BLE001 - fall back to the installed version
        sys.path.remove(folder)
        for m in [m for m in sys.modules if m == "chirp" or m.startswith("chirp.")]:
            del sys.modules[m]
        CHIRP_PROBLEM = f"CHIRP version {vid} wouldn't load ({e}); using the one installed with Radio Elmer."
        print(CHIRP_PROBLEM)


_use_chirp_version()

# What used to live next to the code (the oldest layout)
_FILES = ["radio_desk.json", "license.json", "working.img", "station_equipment.json",
          "reach_log.json", "web_receivers.json", "plan.json", "listen_debug.log"]
_DIRS = ["backups", "radios", "trips"]
_CACHES = [(".rx_directory.json", "rx_directory.json"), (".stations.json", "stations.json")]


def data(*parts):
    return os.path.join(DATA, *parts)


def cache(name):
    return os.path.join(CACHE, name)


def _copy_tree(src, dst, done):
    for root, _dirs, files in os.walk(src):
        rel = os.path.relpath(root, src)
        if rel.split(os.sep)[0] == "app_code":       # code backups stay with the code
            continue
        to = os.path.normpath(os.path.join(dst, rel))
        os.makedirs(to, exist_ok=True)
        for fn in files:
            _copy_file(os.path.join(root, fn), os.path.join(to, fn), done)


def _copy_file(src, dst, done):
    if os.path.exists(dst):                      # never overwrite
        return
    shutil.copy2(src, dst)
    if os.path.getsize(dst) != os.path.getsize(src):
        raise OSError(f"copy of {src} is incomplete")
    done.append(os.path.relpath(dst, DATA))


def _legacy_items():
    items = [(os.path.join(APP, f), data(f)) for f in _FILES]
    items += [(os.path.join(APP, d), data(d)) for d in _DIRS]
    items += [(os.path.join(APP, a), cache(b)) for a, b in _CACHES]
    for fn in os.listdir(APP):                   # saved images such as a baseline copy
        if fn.lower().endswith(".img") and fn.lower() != "working.img":
            items.append((os.path.join(APP, fn), data(fn)))
    return [(s, d) for s, d in items if os.path.exists(s)]


def _from_radio_desk():
    """Radio Desk -> Radio Elmer: copy Documents\\Radio Desk into the new folder once.
    The old folder is left exactly as it was."""
    if (_ENV_DATA or os.path.exists(RENAMED_MARKER) or not os.path.isdir(OLD_DATA)
            or os.path.normcase(os.path.abspath(OLD_DATA)) == os.path.normcase(DATA)):
        return []
    os.makedirs(DATA, exist_ok=True)
    done = []
    _copy_tree(OLD_DATA, DATA, done)
    with open(RENAMED_MARKER, "w", encoding="utf-8") as f:
        json.dump({"from": OLD_DATA, "when": time.strftime("%Y-%m-%d %H:%M:%S"), "files": len(done),
                   "note": "Radio Desk was renamed Radio Elmer. Your files were copied here; "
                           "the old Radio Desk folder was left untouched."}, f, indent=1)
    print(f"Radio Desk is now Radio Elmer: copied your files to {DATA} ({len(done)} files; "
          f"the old folder {OLD_DATA} was left as it was).")
    return done


def _rename_prefs():
    """radio_desk.json -> radio_elmer.json (copied; the old file stays)."""
    old, new = data("radio_desk.json"), data(PREFS)
    if os.path.exists(old) and not os.path.exists(new):
        shutil.copy2(old, new)


def setup():
    """Make the data folder, and copy older data into it once."""
    moved = _from_radio_desk()
    os.makedirs(CACHE, exist_ok=True)
    if os.path.exists(MARKER) or os.path.normcase(DATA) == os.path.normcase(APP):
        _rename_prefs()
        return moved
    items = _legacy_items()
    if not items:
        _rename_prefs()
        return moved
    done = []
    for src, dst in items:
        if os.path.isdir(src):
            _copy_tree(src, dst, done)
        else:
            _copy_file(src, dst, done)
    with open(MARKER, "w", encoding="utf-8") as f:
        json.dump({"from": APP, "when": time.strftime("%Y-%m-%d %H:%M:%S"), "files": len(done),
                   "note": "Copied from the app folder. The originals there were left untouched."}, f, indent=1)
    print(f"Moved your Radio Elmer data to {DATA} ({len(done)} files copied; originals left in place).")
    _rename_prefs()
    return moved + done


def load_json(name, default=None):
    try:
        with open(data(name), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return default


def callsign():
    """The user's amateur call sign: from their licence, else what they typed in Settings."""
    lic = load_json("license.json", {}) or {}
    call = ((lic.get("amateur") or {}).get("call") or (load_json(PREFS, {}) or {}).get("callsign") or "")
    return str(call).strip().upper()[:10]
