"""
Self-update for the packaged BeamCoach.exe.

New versions are published as GitHub releases (built by .github/workflows/release.yml):
    tag v1.3.0  ->  assets BeamCoach.exe and BeamCoach.exe.sha256

The running app checks the latest release, downloads a newer exe next to itself as
BeamCoach.exe.new, verifies its SHA-256, and swaps it in on the next start (or when you press
Restart). Windows lets a running exe be renamed, so the swap is: current -> .old, .new -> current.
Only runs when frozen (packaged); running from source never updates itself.
"""

import hashlib
import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

REPO = os.environ.get("BEAMCOACH_UPDATE_REPO", "YoopYorp/beamcoach")
API = os.environ.get("BEAMCOACH_UPDATE_API", "https://api.github.com")
ASSET = "BeamCoach.exe"
CHECK_EVERY_S = 6 * 3600


def parse_version(v):
    v = str(v or "").strip().lstrip("vV")
    parts = []
    for p in v.split("."):
        num = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(num) if num else 0)
    return tuple((parts + [0, 0, 0])[:3])


def exe_path():
    return os.path.abspath(sys.executable) if getattr(sys, "frozen", False) else None


class Updater:
    def __init__(self, current_version, repo=None, log=print):
        self.current = current_version
        self.repo = repo or REPO
        self.log = log
        self.state = "idle"          # idle | checking | up_to_date | downloading | ready | error | disabled
        self.latest = None
        self.notes = ""
        self.error = None
        self.checked_at = None
        self._lock = threading.Lock()
        self.exe = exe_path()
        if not self.exe:
            self.state = "disabled"

    # ------------------------------------------------------------ status --
    def status(self):
        return {"current": self.current, "state": self.state, "latest": self.latest, "notes": self.notes,
                "error": self.error, "checked_at": self.checked_at, "repo": self.repo,
                "packaged": bool(self.exe)}

    # ------------------------------------------------------------- check --
    def _get(self, url, timeout=20):
        req = urllib.request.Request(url, headers={"User-Agent": f"BeamCoach/{self.current}",
                                                   "Accept": "application/vnd.github+json"})
        return urllib.request.urlopen(req, timeout=timeout)

    def check(self, download=True):
        if not self.exe:
            return self.status()
        if not self._lock.acquire(blocking=False):
            return self.status()
        try:
            self.state, self.error = "checking", None
            with self._get(f"{API}/repos/{self.repo}/releases/latest") as r:
                rel = json.load(r)
            self.checked_at = time.strftime("%Y-%m-%dT%H:%M:%S")
            tag = rel.get("tag_name", "")
            self.latest = tag.lstrip("vV")
            self.notes = (rel.get("body") or "")[:4000]
            if parse_version(tag) <= parse_version(self.current):
                self.state = "up_to_date"
                return self.status()
            assets = {a["name"]: a["browser_download_url"] for a in rel.get("assets", [])}
            if ASSET not in assets or ASSET + ".sha256" not in assets:
                raise RuntimeError(f"release {tag} is missing {ASSET} or its .sha256")
            if download:
                self._download(assets[ASSET], assets[ASSET + ".sha256"])
            return self.status()
        except urllib.error.HTTPError as e:
            self.state = "error"
            self.error = "No releases published yet." if e.code == 404 else f"GitHub said {e.code}."
            return self.status()
        except Exception as e:
            self.state, self.error = "error", str(e)
            return self.status()
        finally:
            self._lock.release()

    def _download(self, url, sha_url):
        new = self.exe + ".new"
        if os.path.exists(new) and os.path.exists(new + ".ok"):
            with open(new + ".ok", encoding="utf-8") as fh:
                if fh.read().strip() == self.latest:
                    self.state = "ready"
                    return
        self.state = "downloading"
        with self._get(sha_url) as r:
            expected = r.read().decode("utf-8", "replace").split()[0].strip().lower()
        h = hashlib.sha256()
        tmp = new + ".part"
        with self._get(url, timeout=120) as r, open(tmp, "wb") as fh:
            while True:
                chunk = r.read(1 << 16)
                if not chunk:
                    break
                h.update(chunk)
                fh.write(chunk)
        if h.hexdigest().lower() != expected:
            os.remove(tmp)
            raise RuntimeError("downloaded update failed its checksum, so it was thrown away")
        os.replace(tmp, new)
        with open(new + ".ok", "w", encoding="utf-8") as fh:
            fh.write(self.latest)
        self.state = "ready"
        self.log(f"[update] v{self.latest} downloaded and verified; it installs on the next start")

    def loop(self):
        time.sleep(5)
        while True:
            self.check()
            time.sleep(CHECK_EVERY_S)

    def start(self):
        if self.exe:
            threading.Thread(target=self.loop, daemon=True).start()


# ----------------------------------------------------------------- apply --
def pending_update(exe):
    new = exe + ".new"
    return os.path.exists(new) and os.path.exists(new + ".ok")


def swap_in(exe):
    """Replace exe with exe.new. Returns True on success. Safe to call while exe is running."""
    new, old = exe + ".new", exe + ".old"
    if not pending_update(exe):
        return False
    try:
        if os.path.exists(old):
            os.remove(old)
    except OSError:
        old = exe + f".old{int(time.time())}"
    os.replace(exe, old)                 # Windows allows renaming a running exe
    try:
        os.replace(new, exe)
    except OSError:
        os.replace(old, exe)             # put the original back
        raise
    try:
        os.remove(new + ".ok")
    except OSError:
        pass
    return True


def cleanup_old(exe):
    folder = os.path.dirname(exe)
    base = os.path.basename(exe)
    for name in os.listdir(folder):
        if name.startswith(base + ".old"):
            for _ in range(10):          # the previous process may still be exiting
                try:
                    os.remove(os.path.join(folder, name))
                    break
                except OSError:
                    time.sleep(0.5)


def fresh_env():
    """Environment for starting BeamCoach as a brand-new instance.

    A one-file PyInstaller exe unpacks itself to a temp folder (_MEI...) that's deleted when it exits. A child
    started with the parent's environment reuses the parent's folder instead of unpacking its own, so once the
    parent exits the child's web pages and bundled files vanish. PYINSTALLER_RESET_ENVIRONMENT=1 makes the
    child unpack itself again. BEAMCOACH_FRESH marks that this was done.
    """
    env = {k: v for k, v in os.environ.items() if not k.startswith(("_PYI", "_MEIPASS"))}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    env["BEAMCOACH_FRESH"] = "1"
    return env


def relaunch(exe, args=()):
    flags = 0
    if os.name == "nt":
        flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen([exe, *args], creationflags=flags, close_fds=True,
                     cwd=os.path.dirname(exe), env=fresh_env())
