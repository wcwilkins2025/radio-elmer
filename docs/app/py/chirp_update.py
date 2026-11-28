"""chirp_update.py - keep CHIRP's drivers current without freezing a copy.

Radio Elmer uses CHIRP as a Python package. The first start installs a known-good
version into Radio Elmer's own environment. Newer CHIRP versions are installed
*side by side* in their own folders:

    %LOCALAPPDATA%\\RadioElmer\\chirp\\<id>\\      one installed CHIRP version each
    %LOCALAPPDATA%\\RadioElmer\\chirp\\active.json  {"active": id or null, "history": [...]}

At startup rd_paths puts the active version first on sys.path (none active = the
version the launcher installed). An update is only made active after a check
passes in a separate process: CHIRP imports, its drivers load, and each of the
user's radios' working copies opens and reads with the new drivers. Older
versions are kept, so going back is one click. Changes take effect on restart.

Where new versions come from (CHIRP's author asked for this): users download CHIRP
themselves from chirpmyradio.com in their browser - site visits are how CHIRP's
supporters measure its use - and Radio Elmer installs the file they downloaded.
Radio Elmer only *checks* whether a newer CHIRP exists, with CHIRP's own
check_for_updates() (on each start, like CHIRP), and mentions it at most weekly.
"""
import datetime, json, os, re, shutil, subprocess, sys, threading, time

import rd_paths

ROOT = rd_paths.CHIRP_ROOT
ACTIVE = os.path.join(ROOT, "active.json")
SITE = "https://chirpmyradio.com"
LATEST = {"version": None, "checked": 0, "error": ""}
STATE = {"busy": False, "step": "", "log": [], "result": None}
_lock = threading.Lock()


def _read_active():
    try:
        with open(ACTIVE, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"active": None, "history": []}


def _write_active(d):
    os.makedirs(ROOT, exist_ok=True)
    tmp = ACTIVE + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(d, f, indent=1)
    os.replace(tmp, ACTIVE)


def _version_info(folder):
    """What a CHIRP install is: source, commit/file, when installed, driver count if checked."""
    info = {}
    try:
        with open(os.path.join(folder, "radiodesk_version.json"), encoding="utf-8") as f:
            info = json.load(f)
    except (OSError, ValueError):
        pass
    for dist in (os.listdir(folder) if os.path.isdir(folder) else []):
        if dist.startswith("chirp-") and dist.endswith(".dist-info"):
            try:
                with open(os.path.join(folder, dist, "direct_url.json"), encoding="utf-8") as f:
                    du = json.load(f)
                info.setdefault("commit", (du.get("vcs_info") or {}).get("commit_id", ""))
            except (OSError, ValueError):
                pass
    return info


def base_info():
    """The CHIRP the launcher installed into the environment (always available)."""
    site = None
    for p in sys.path:                      # chirp-0.dist-info, chirp-0.0.0.dist-info, ...
        if (os.path.isdir(p) and not os.path.abspath(p).startswith(ROOT) and
                any(n.startswith("chirp-") and n.endswith(".dist-info") for n in os.listdir(p))):
            site = p
            break
    info = {"id": "", "label": "Installed with Radio Elmer", "source": "launcher"}
    if site:
        info.update(_version_info(site))
    return info


def versions():
    """All CHIRP versions Radio Elmer can use, newest first, and which is in use."""
    act = _read_active()
    out = [base_info()]
    if os.path.isdir(ROOT):
        for name in sorted(os.listdir(ROOT), reverse=True):        # newest first
            d = os.path.join(ROOT, name)
            if os.path.isdir(d) and os.path.isdir(os.path.join(d, "chirp")):
                out.append(dict(_version_info(d), id=name))
    for v in out:
        c = v.get("commit") or ""
        v["short"] = c[:9] if c else v.get("file", "")
    import chirp
    running = os.path.dirname(os.path.dirname(os.path.abspath(chirp.__file__)))
    for v in out:
        v["version"] = v.get("version") or ((v.get("check") or {}).get("version") or "")
    return {"versions": out, "active": act.get("active") or "", "running_version": running_version(),
            "latest": LATEST["version"], "latest_error": LATEST["error"], "site": SITE,
            "running": os.path.basename(running) if running.startswith(ROOT) else "",
            "busy": STATE["busy"], "step": STATE["step"], "log": STATE["log"][-30:], "result": STATE["result"]}


def check_latest():
    """Ask CHIRP's site which CHIRP version is the latest, the way CHIRP does
    (chirp.wxui.report.check_for_updates). Runs in the background; result in LATEST."""
    def got(version):
        LATEST.update(version=str(version), checked=time.time(), error="")
    try:
        # Importing CHIRP's UI package starts CHIRP's logger, which (when there's no
        # terminal) sends all output to CHIRP's debug.log. Keep Radio Elmer's own output.
        out, err = sys.stdout, sys.stderr
        try:
            from chirp.wxui import report
        finally:
            sys.stdout, sys.stderr = out, err
        report.check_for_updates(got)
    except Exception as e:                  # noqa: BLE001 - offline, or an older CHIRP
        LATEST.update(error=str(e), checked=time.time())


def running_version():
    import chirp
    return getattr(chirp, "CHIRP_VERSION", "")


CHECK = r'''
import json, sys, traceback
sys.path.insert(0, sys.argv[2])   # the new version first (the bundled Python ignores PYTHONPATH)
out = {"ok": False, "radios": []}
try:
    import chirp
    out["chirp_file"] = chirp.__file__
    from chirp import directory
    directory.import_drivers()
    out["drivers"] = len(directory.DRV_TO_RADIO)
    out["version"] = getattr(chirp, "CHIRP_VERSION", "")
    for label, path in json.loads(sys.argv[1]):
        try:
            r = directory.get_radio_by_image(path)
            f = r.get_features()
            lo, hi = f.memory_bounds
            used = sum(1 for i in range(lo, hi + 1) if not r.get_memory(i).empty)
            out["radios"].append({"label": label, "ok": True, "model": f"{r.VENDOR} {r.MODEL}", "channels": used})
        except Exception as e:
            out["radios"].append({"label": label, "ok": False, "error": f"{type(e).__name__}: {e}"})
    out["ok"] = out["drivers"] > 50 and all(x["ok"] for x in out["radios"])
except Exception:
    out["error"] = traceback.format_exc()[-800:]
print("RDCHECK" + json.dumps(out))
'''


def check(folder, images):
    """Run the check in a separate Python, with `folder` first on the path."""
    env = dict(os.environ, PYTHONPATH=folder)
    p = subprocess.run([sys.executable, "-c", CHECK, json.dumps(images), folder], capture_output=True, text=True,
                       timeout=300, env=env)
    m = re.search(r"RDCHECK(\{.*\})", p.stdout or "")
    if not m:
        return {"ok": False, "error": (p.stderr or p.stdout or "no output")[-800:]}
    res = json.loads(m.group(1))
    if not os.path.abspath(res.get("chirp_file", "")).startswith(os.path.abspath(folder)):
        res["ok"], res["error"] = False, "The check didn't use the new CHIRP version."
    return res


def _log(msg):
    STATE["log"].append(time.strftime("%H:%M:%S ") + msg)
    STATE["step"] = msg


def _install(source, images, file_path=None):
    try:
        spec = file_path
        label = os.path.basename(file_path)
        vid = datetime.datetime.now().strftime("%Y%m%d-%H%M%S") + "-file"
        meta = {"source": "file", "file": label}
        folder = os.path.join(ROOT, vid)
        _log(f"Installing CHIRP ({label})… this can take a minute or two.")
        cmd = [sys.executable, "-m", "pip", "install", "--disable-pip-version-check", "--no-input",
               "--quiet", "--target", folder, spec]
        try:                                # the Windows package includes setuptools: build CHIRP's
            import setuptools               # source package with it rather than an isolated build
            import wheel                    # noqa: F401 - (which the bundled Python can't do)
            cmd.insert(4, "--no-build-isolation")
        except ImportError:
            pass
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if p.returncode != 0 or not os.path.isdir(os.path.join(folder, "chirp")):
            STATE["result"] = {"ok": False, "msg": "Installing that CHIRP version didn't work.",
                               "detail": (p.stderr or p.stdout)[-1200:]}
            shutil.rmtree(folder, ignore_errors=True)      # a failed, never-used install
            return
        meta["installed"] = time.strftime("%Y-%m-%d %H:%M")
        # a new version from CHIRP's site often comes with new dependencies; they go in the same folder
        _log("Checking: CHIRP loads, its drivers load, and your radios' working copies open…")
        res = check(folder, images)
        meta["check"] = res
        meta["drivers"] = res.get("drivers")
        meta["version"] = res.get("version", "")
        with open(os.path.join(folder, "radiodesk_version.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, indent=1)
        STATE["result"] = {"ok": res.get("ok", False), "id": vid, "check": res, "label": label,
                           "msg": ("Check passed. Restart Radio Elmer to start using it." if res.get("ok") else
                                   "The new version didn't pass the check, so Radio Elmer is still using the one you had.")}
        if res.get("ok"):
            use(vid)
    except Exception as e:                                  # noqa: BLE001
        STATE["result"] = {"ok": False, "msg": str(e)}
    finally:
        STATE["busy"] = False
        _log("Done.")


def start(images, file_path):
    with _lock:
        if STATE["busy"]:
            raise RuntimeError("An update is already running.")
        STATE.update(busy=True, log=[], result=None, step="Starting…")
    threading.Thread(target=_install, args=("file", images, file_path), daemon=True).start()


def use(vid):
    """Make a version active ("" = the one installed with Radio Elmer). Takes effect on restart."""
    if vid and not os.path.isdir(os.path.join(ROOT, vid, "chirp")):
        raise ValueError("Unknown CHIRP version.")
    d = _read_active()
    if d.get("active") != vid:
        d["history"] = ([d.get("active") or ""] + d.get("history", []))[:20]
    d["active"] = vid or None
    _write_active(d)
