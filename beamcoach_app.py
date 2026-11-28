"""
BeamCoach desktop app: the entry point that BeamCoach.exe runs.

First run (from wherever you downloaded it):
  - copies itself to %LOCALAPPDATA%\\BeamCoach\\app\\BeamCoach.exe
  - adds BeamCoach shortcuts to the Desktop and Start menu
  - starts the installed copy
Every run:
  - installs a downloaded update if one is waiting
  - brings across sessions/reviews/settings from an older BeamCoach folder (once)
  - starts the telemetry receiver and dashboard, then opens it in its own window
    (falls back to your browser if the window can't be created)
  - checks GitHub for a newer version in the background

Data lives in %LOCALAPPDATA%\\BeamCoach\\data, so updates never touch it.
Flags: --selftest (used by the build), --no-install, --browser
"""

import os
import shutil
import socket
import sys
import threading
import time
import traceback
import webbrowser

APP_NAME = "BeamCoach"
FROZEN = getattr(sys, "frozen", False)
LAD = os.environ.get("LOCALAPPDATA") or os.path.expanduser(os.path.join("~", "AppData", "Local"))
HOME_DIR = os.path.join(LAD, APP_NAME)
INSTALL_DIR = os.path.join(HOME_DIR, "app")
DATA_DIR = os.path.join(HOME_DIR, "data")

if FROZEN:
    os.environ.setdefault("BEAMCOACH_DATA", DATA_DIR)

import updater  # noqa: E402  (no BeamCoach imports yet: they read BEAMCOACH_DATA at import)


def log(*a):
    try:
        print(time.strftime("%H:%M:%S"), *a, flush=True)
    except Exception:
        pass


def setup_logging():
    """A windowed exe has no console (sys.stdout is None), so print would crash: log to a file."""
    if not FROZEN and sys.stdout is not None:
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    path = os.path.join(DATA_DIR, "beamcoach.log")
    try:
        if os.path.getsize(path) > 2_000_000:
            os.replace(path, path + ".1")
    except OSError:
        pass
    fh = open(path, "a", buffering=1, encoding="utf-8", errors="replace")
    sys.stdout = sys.stderr = fh


def same_dir(a, b):
    return os.path.normcase(os.path.abspath(a)) == os.path.normcase(os.path.abspath(b))


# ------------------------------------------------------------------ install --
def make_shortcuts(target):
    if os.name != "nt":
        return
    import subprocess
    q = lambda s: s.replace("'", "''")
    ps = ("$w=New-Object -ComObject WScript.Shell;"
          "foreach($d in @([Environment]::GetFolderPath('Desktop'),[Environment]::GetFolderPath('Programs'))){"
          f"$s=$w.CreateShortcut((Join-Path $d 'BeamCoach.lnk'));$s.TargetPath='{q(target)}';"
          f"$s.WorkingDirectory='{q(os.path.dirname(target))}';$s.IconLocation='{q(target)},0';"
          "$s.Description='BeamCoach driving coach';$s.Save()}")
    subprocess.run(["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps],
                   creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=30)


def install(src):
    """Copy the exe into the install folder. Returns the installed path, or None to run in place."""
    dst = os.path.join(INSTALL_DIR, APP_NAME + ".exe")
    try:
        os.makedirs(INSTALL_DIR, exist_ok=True)
        for leftover in (dst + ".new", dst + ".new.ok"):
            if os.path.exists(leftover):
                os.remove(leftover)      # an older pending update must not overwrite this one
        shutil.copy2(src, dst)
    except OSError as e:
        log(f"[install] couldn't copy to {dst}: {e}")   # usually: the installed copy is running
        return None
    try:
        make_shortcuts(dst)
    except Exception as e:
        log(f"[install] shortcuts failed: {e}")
    log(f"[install] installed to {dst}")
    return dst


# ---------------------------------------------------------------- migration --
def migrate_old_data(data_dir):
    """Copy sessions, reviews and settings from where earlier BeamCoach versions kept them. Once."""
    marker = os.path.join(data_dir, ".migrated")
    if os.path.exists(marker):
        return 0
    home = os.path.expanduser("~")
    cands, seen = [], set()
    for c in (os.path.join(home, "Downloads", "BeamCoach"), os.path.join(home, "Downloads", "beamcoach"),
              os.path.join(home, "Downloads"), os.path.dirname(sys.executable) if FROZEN else None):
        if c and os.path.isdir(c) and os.path.normcase(c) not in seen and not same_dir(c, data_dir):
            seen.add(os.path.normcase(c))
            cands.append(c)
    copied = 0
    for c in cands:
        for sub in ("sessions", "reports"):
            src = os.path.join(c, sub)
            if not os.path.isdir(src):
                continue
            os.makedirs(os.path.join(data_dir, sub), exist_ok=True)
            for name in os.listdir(src):
                if not name.lower().endswith((".csv", ".json", ".md", ".txt")):
                    continue
                dst = os.path.join(data_dir, sub, name)
                if not os.path.exists(dst):
                    shutil.copy2(os.path.join(src, name), dst)
                    copied += 1
        cfg = os.path.join(c, "beamcoach_config.json")
        if os.path.isfile(cfg) and not os.path.exists(os.path.join(data_dir, "beamcoach_config.json")):
            shutil.copy2(cfg, os.path.join(data_dir, "beamcoach_config.json"))
            copied += 1
    os.makedirs(data_dir, exist_ok=True)
    with open(marker, "w", encoding="utf-8") as fh:
        fh.write(f"copied {copied} files from {cands}\n")
    if copied:
        log(f"[migrate] brought across {copied} files from {cands}")
    return copied


# ----------------------------------------------------------------------- ui --
def open_window(url, force_browser=False):
    """Native window if pywebview works (blocks until closed), else the default browser."""
    if not force_browser:
        try:
            import webview
            webview.create_window("BeamCoach", url, width=1440, height=920, min_size=(960, 640),
                                  background_color="#1F252B", text_select=True)
            try:
                webview.start(private_mode=False, storage_path=os.path.join(DATA_DIR, "webview"))
            except TypeError:            # older pywebview without these options
                webview.start()
            return "window"
        except Exception as e:
            log(f"[ui] native window unavailable ({e!r}); using the browser")
    webbrowser.open(url)
    return "browser"


# ----------------------------------------------------------------- selftest --
def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def selftest():
    """Run by the build on the packaged exe: proves the bundle starts, serves, and reads telemetry."""
    import json
    import struct
    import tempfile
    import urllib.request
    os.environ["BEAMCOACH_DATA"] = tempfile.mkdtemp(prefix="beamcoach-selftest-")
    try:
        import beamcoach as bc
        import webapp
        port = free_port()
        srv = webapp.bind_http(port)
        app = webapp.start_app()
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{port}"
        state = json.load(urllib.request.urlopen(base + "/api/state", timeout=10))
        assert state["version"] == bc.VERSION, state
        html = urllib.request.urlopen(base + "/", timeout=10).read()
        assert b"BeamCoach" in html, "dashboard html missing"
        for f in ("/app.js", "/app.css", "/icon.svg"):
            assert urllib.request.urlopen(base + f, timeout=10).status == 200, f
        og = struct.Struct("<I4sHBBfffffffIIfff16s16s")
        ms = struct.Struct("<4s21f")
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        for i in range(40):
            s.sendto(b'BCT1{"v":1,"si":0.1,"sd":45,"ti":0.5,"bi":0,"sr_fl":-0.02,"sa_fl":1.5,"sus_fl":0.3}',
                     ("127.0.0.1", app.cfg["ext_port"]))
            s.sendto(og.pack(0, b"beam", 0, 3, 0, 20.0, 3000, 0, 90, .5, 0, 90, 0, 0, .5, 0, 0, b"", b""),
                     ("127.0.0.1", app.cfg["ports"][0]))
            s.sendto(ms.pack(b"BNG1", i, 0, 0, 20, 0, 0, *([0.0] * 15)), ("127.0.0.1", app.cfg["ports"][1]))
            time.sleep(0.03)
        time.sleep(0.3)
        n = len(app.session.samples)
        assert n > 5, f"telemetry not received ({n} samples)"
        last = app.session.samples[-1]
        assert last.ext == 1 and abs(last.steer_deg - 45) < 1e-6, f"mod telemetry not merged: {last}"
        for _ in range(50):                 # the mod installs in the background
            if app.mod_status.get("state") != "pending":
                break
            time.sleep(0.1)
        log(f"[selftest] mod: {app.mod_status}")
        assert app.mod_status.get("state") != "error" or "user folder" in app.mod_status.get("message", ""), \
            app.mod_status
        info = json.load(urllib.request.urlopen(base + "/api/app", timeout=10))
        assert info["version"] == bc.VERSION
        try:
            import webview  # noqa: F401
            log("[selftest] native window library bundled")
        except Exception as e:
            log(f"[selftest] WARNING: native window library missing ({e}); app will use the browser")
        app.shutdown()
        srv.shutdown()
        log(f"SELFTEST OK v{bc.VERSION}, {n} telemetry samples")
        return 0
    except Exception:
        log("SELFTEST FAILED\n" + traceback.format_exc())
        return 1


# --------------------------------------------------------------------- main --
def main():
    args = sys.argv[1:]
    setup_logging()
    if "--selftest" in args:
        code = selftest()
        sys.stdout.flush()
        os._exit(code)

    exe = updater.exe_path()
    # 0. started by an older BeamCoach's restart (1.4.2 and earlier didn't reset PyInstaller's environment), or our
    #    bundled files are missing: we'd be running out of the old process's temp folder, which is deleted when it
    #    exits. Start again as a fresh instance that unpacks its own files.
    bundle_ok = os.path.isdir(os.path.join(getattr(sys, "_MEIPASS", ""), "web"))
    if exe and os.environ.get("BEAMCOACH_FRESH") != "1" and ("--just-updated" in args or not bundle_ok):
        log("[start] restarting as a fresh instance")
        updater.relaunch(exe, args)
        return
    # 1. first run from Downloads etc: install, then hand over to the installed copy
    if exe and "--no-install" not in args and not same_dir(os.path.dirname(exe), INSTALL_DIR):
        installed = install(exe)
        if installed:
            updater.relaunch(installed, [a for a in args if a != "--no-install"])
            return
    # 2. a downloaded update is waiting: swap it in and restart into it
    if exe and updater.pending_update(exe) and "--just-updated" not in args:
        try:
            if updater.swap_in(exe):
                log("[update] installed downloaded update, restarting")
                updater.relaunch(exe, ["--just-updated"])
                return
        except OSError as e:
            log(f"[update] couldn't install the update: {e}")
    if exe:
        threading.Thread(target=updater.cleanup_old, args=(exe,), daemon=True).start()

    if FROZEN:
        try:
            migrate_old_data(os.environ["BEAMCOACH_DATA"])
        except Exception as e:
            log(f"[migrate] skipped: {e}")

    import beamcoach as bc
    import webapp

    url = f"http://localhost:{webapp.HTTP_PORT}"
    try:
        srv = webapp.bind_http(retries=20 if "--just-updated" in args else 0)
    except OSError:
        log("[start] BeamCoach is already running; opening it")
        open_window(url, "--browser" in args)
        return

    app = webapp.start_app()
    upd = updater.Updater(bc.VERSION, log=log)
    app.updater = upd
    upd.start()
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    log(f"[start] BeamCoach {bc.VERSION} at {url}, data in {bc.DATA_DIR}")

    def stop_everything():
        try:
            srv.shutdown()
            srv.server_close()
        except Exception:
            pass
        try:
            app.shutdown()
        except Exception as e:
            log(f"[stop] {e}")

    def quit_app():
        log("[stop] quit")
        stop_everything()
        os._exit(0)

    def restart_app():
        log("[stop] restart")
        stop_everything()
        if exe:
            try:
                updater.swap_in(exe)
            except OSError as e:
                log(f"[update] couldn't install the update: {e}")
            updater.relaunch(exe, ["--just-updated"])
        os._exit(0)

    app.on_quit = quit_app
    app.on_restart = restart_app if exe else None

    mode = open_window(url, "--browser" in args)
    if mode == "window":
        quit_app()                       # closing the window quits BeamCoach
    threading.Event().wait()             # browser mode: run until Quit is pressed in Settings


if __name__ == "__main__":
    main()
