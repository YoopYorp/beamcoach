#!/usr/bin/env python3
"""
BeamCoach - a telemetry-driven driving coach for BeamNG.drive, powered by Claude.

How it works
------------
1. BeamNG streams two UDP protocols to this script:
     - OutGauge  : speed, rpm, gear, throttle/brake/clutch, dash lights (ABS, TC...)
     - MotionSim : world position, velocity, acceleration, orientation, yaw rate
2. BeamCoach merges them into samples (default 50 Hz), records them to
   sessions/<timestamp>.csv, and times laps against a start/finish line you mark.
3. Each lap is broken into corners (found from lateral g), and each corner is
   measured: brake point, entry/min/exit speed, trail braking, coasting,
   throttle pickup, mid-exit lifts, ABS/TC activity, oversteer moments.
4. The lap is compared against your best lap (time delta per corner).
5. On request, the summary goes to Claude, which returns a coaching debrief.

Only the Python standard library is used. Python 3.9+.

Commands while running (type then Enter):
    m        mark start/finish line here (do it while driving across the line)
    r [n]    AI review of last lap (or lap n). With no laps: review recent driving
    p [n]    same analysis, but save the prompt to paste into Claude chat (no API)
    t [n]    print corner table only (no AI)
    l        list laps
    h        help
    q        quit (session is already saved continuously)

Offline:
    python beamcoach.py analyze sessions/2026-11-27_18-30-00.csv --lap 3 [--no-ai]
"""

import argparse
import bisect
import csv
import json
import math
import os
import queue
import select
import socket
import struct
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from collections import namedtuple
from datetime import datetime

VERSION = "1.4.3"
HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get("BEAMCOACH_DATA", HERE)
CONFIG_PATH = os.path.join(DATA_DIR, "beamcoach_config.json")
SESSIONS_DIR = os.path.join(DATA_DIR, "sessions")
REPORTS_DIR = os.path.join(DATA_DIR, "reports")
G = 9.81
API_URL = os.environ.get("BEAMCOACH_API_URL", "https://api.anthropic.com/v1/messages")

DEFAULT_CONFIG = {
    "listen_ip": "127.0.0.1",
    "ports": [4444, 4123],
    "ext_port": 4125,                      # BeamCoach Telemetry mod (detailed data)
    "sample_hz": 50,
    "anthropic_api_key": "",
    "model": "claude-sonnet-5-5",          # console app / fallback
    "max_tokens": 8000,
    # web app picks a model per job
    "models": {
        "lap": "claude-sonnet-5-5",        # lap reviews you ask for
        "tune": "claude-opus-5-5",         # setup advice: harder reasoning, asked for rarely
        "auto": "claude-haiku-5-5",        # automatic review after every lap: cheap
    },
    # Reply limits include Claude's thinking (5.5 models think before answering), so they need headroom.
    # You're only billed for tokens actually used.
    "max_tokens_by_task": {"lap": 8000, "tune": 16000, "auto": 3000},
    # How hard Claude thinks: low | medium | high | xhigh | max
    "effort_by_task": {"lap": "medium", "tune": "high", "auto": "low"},
    "voice": True,
    "auto_review_every_lap": False,
    "start_line_width_m": 25,
    "min_lap_time_s": 20,
    "corner_lat_g": 0.35,
    "beamng_user_folder": "",
    "beamng_install_folder": "",
    "driver": {
        "inputs": "MOZA R12 wheelbase, Logitech G920 pedals",
        "car": "",
        "track_or_map": "",
        "discipline": "track / circuit",
        "experience": "",
        "goal": "",
    },
}

# ---------------------------------------------------------------- protocols --
# OutGauge (Live For Speed format), 92 bytes (+4 if an OutGauge ID is set)
OUTGAUGE = struct.Struct("<I4sHBBfffffffIIfff16s16s")
# MotionSim: "BNG1" header + 21 floats, 88 bytes
MOTIONSIM = struct.Struct("<4s21f")

DL_SHIFT, DL_HANDBRAKE, DL_TC, DL_ABS = 1, 4, 16, 1024

BASE_FIELDS = ("t", "x", "y", "z", "vx", "vy", "vz", "speed", "rpm", "gear",
               "throttle", "brake", "clutch", "abs", "tc", "hbrake", "shift", "yawrate")
WHEELS = ("fl", "fr", "rl", "rr")
# Detailed channels from the BeamCoach Telemetry mod (NaN when the mod isn't sending).
# sr = slip ratio, sa = slip angle (deg), sus = hub height in the body frame (m),
# ang = road-wheel angle (deg), ld = tyre load (game units), tt = tyre temperature (C)
EXT_FIELDS = ("ext", "steer_in", "steer_deg", "thr_in", "brk_in", "clu_in", "boost", "eng_load", "eng_trq",
              "gx", "gy", "gz", "rollrate", "pitchrate") + tuple(
    f"{k}_{w}" for k in ("sr", "sa", "sus", "ang", "ld", "tt") for w in WHEELS)
FIELDS = BASE_FIELDS + EXT_FIELDS
NAN = float("nan")
Sample = namedtuple("Sample", FIELDS, defaults=(0,) + (NAN,) * (len(EXT_FIELDS) - 1))

# mod packet key -> sample field
EXT_KEYS = {"si": "steer_in", "sd": "steer_deg", "ti": "thr_in", "bi": "brk_in", "ci": "clu_in",
            "boost": "boost", "eload": "eng_load", "etq": "eng_trq", "gx": "gx", "gy": "gy", "gz": "gz",
            "rr": "rollrate", "pr": "pitchrate"}
for _k in ("sr", "sa", "sus", "ang", "ld", "tt"):
    for _w in WHEELS:
        EXT_KEYS[f"{_k}_{_w}"] = f"{_k}_{_w}"


def parse_outgauge(data):
    if len(data) < OUTGAUGE.size or data[4:8] != b"beam":
        return None
    f = OUTGAUGE.unpack_from(data)
    # 0 time, 1 car, 2 flags, 3 gear, 4 plid, 5 speed, 6 rpm, 7 turbo, 8 engTemp, 9 fuel,
    # 10 oilPressure, 11 oilTemp, 12 dashLights, 13 showLights, 14 throttle, 15 brake, 16 clutch
    show = f[13]
    return {
        "gear": f[3] - 1,          # BeamNG: R=0, N=1, 1st=2  ->  R=-1, N=0, 1st=1
        "speed": f[5], "rpm": f[6],
        "throttle": f[14], "brake": f[15], "clutch": f[16],
        "abs": 1 if show & DL_ABS else 0,
        "tc": 1 if show & DL_TC else 0,
        "hbrake": 1 if show & DL_HANDBRAKE else 0,
        "shift": 1 if show & DL_SHIFT else 0,
    }


def parse_ext(data):
    """BeamCoach Telemetry mod packet: b"BCT1" + flat JSON."""
    try:
        raw = json.loads(data[4:].decode("utf-8", "replace"))
    except ValueError:
        return None
    out = {"_gear_index": raw.get("gi"), "_brake_out": raw.get("b"), "_thr_out": raw.get("t")}
    for k, f in EXT_KEYS.items():
        v = raw.get(k)
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            out[f] = float(v)
    return out


def isnum(v):
    return v is not None and v == v


def parse_motionsim(data):
    if len(data) < MOTIONSIM.size or data[:4] != b"BNG1":
        return None
    f = MOTIONSIM.unpack_from(data)[1:]
    return {"x": f[0], "y": f[1], "z": f[2], "vx": f[3], "vy": f[4], "vz": f[5],
            "yawrate": f[17]}


# ------------------------------------------------------------------ helpers --
def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CONFIG))
    os.makedirs(DATA_DIR, exist_ok=True)
    if os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            user = json.load(fh)
        for k, v in user.items():
            if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                cfg[k].update(v)
            else:
                cfg[k] = v
    else:
        with open(CONFIG_PATH, "w", encoding="utf-8") as fh:
            json.dump(DEFAULT_CONFIG, fh, indent=2)
        print(f"Created {CONFIG_PATH} - fill in your car/track there for better coaching.")
    if os.environ.get("BEAMCOACH_LISTEN_IP"):
        cfg["listen_ip"] = os.environ["BEAMCOACH_LISTEN_IP"]
    # v1.0 limits were too small once thinking is counted: move old defaults up
    if cfg.get("max_tokens_by_task") == {"lap": 1800, "tune": 2500, "auto": 700}:
        cfg["max_tokens_by_task"] = dict(DEFAULT_CONFIG["max_tokens_by_task"])
    if cfg.get("max_tokens") == 1800:
        cfg["max_tokens"] = DEFAULT_CONFIG["max_tokens"]
    return cfg


def fmt_time(s):
    if s is None:
        return "-"
    m = int(s // 60)
    return f"{m}:{s - 60 * m:06.3f}"


def fmt_delta(d):
    return f"{'+' if d >= 0 else '-'}{abs(d):.3f}"


def smooth(a, w):
    if w <= 1 or not a:
        return list(a)
    c = [0.0]
    for v in a:
        c.append(c[-1] + v)
    h, n = w // 2, len(a)
    return [(c[min(n, i + h + 1)] - c[max(0, i - h)]) / (min(n, i + h + 1) - max(0, i - h))
            for i in range(n)]


def wrap(a):
    return (a + math.pi) % (2 * math.pi) - math.pi


class Printer:
    lock = threading.Lock()

    @classmethod
    def say(cls, *a):
        with cls.lock:
            print(*a, flush=True)


log = Printer.say


# ------------------------------------------------------------------ session --
class Session:
    """Holds samples, records to CSV, and times laps across a marked line."""

    def __init__(self, cfg, path=None, record=True):
        self.cfg = cfg
        self.samples = []
        self.mark = None            # (x, y, hx, hy)
        self.laps = []              # dicts
        self.lap_start = None       # (idx, t)
        self.lap_dirty = False
        self.last_cross_t = -1e9
        self.lock = threading.Lock()
        self.path = path
        self.label = ""
        self.tunes = []             # tune snapshots: [{"from_lap": n, ...}]
        self._fh = self._writer = None
        self._last_flush = 0.0
        if record:
            os.makedirs(SESSIONS_DIR, exist_ok=True)
            stem = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            self.path = os.path.join(SESSIONS_DIR, stem + ".csv")
            n = 2
            while os.path.exists(self.path):        # never overwrite an existing session
                self.path = os.path.join(SESSIONS_DIR, f"{stem}-{n}.csv")
                n += 1
            self._fh = open(self.path, "w", newline="", encoding="utf-8")
            self._writer = csv.writer(self._fh)
            self._writer.writerow(FIELDS)

    # -- recording
    def add(self, s):
        with self.lock:
            idx = len(self.samples)
            prev = self.samples[-1] if idx else None
            self.samples.append(s)
            if self._writer:
                self._writer.writerow([("" if v != v else round(v, 5)) if isinstance(v, float) else v for v in s])
                if s.t - self._last_flush > 2:
                    self._fh.flush()
                    self._last_flush = s.t
            if prev is None:
                return None
            if self.lap_start is not None:
                dt = s.t - prev.t
                jump = math.hypot(s.x - prev.x, s.y - prev.y)
                if dt > 0.5 or jump > max(30.0, s.speed * dt * 3):
                    self.lap_dirty = True       # pause, reset or teleport mid-lap
            if self.mark is None:
                return None
            mx, my, hx, hy = self.mark
            sp = (prev.x - mx) * hx + (prev.y - my) * hy
            sc = (s.x - mx) * hx + (s.y - my) * hy
            lat = abs(-(s.x - mx) * hy + (s.y - my) * hx)
            if sp < 0 <= sc and lat < self.cfg["start_line_width_m"] \
                    and s.t - self.last_cross_t >= self.cfg["min_lap_time_s"]:
                tc = prev.t + (-sp / (sc - sp)) * (s.t - prev.t)
                lap = None
                if self.lap_start is not None:
                    i0, t0 = self.lap_start
                    lap = {"n": len(self.laps) + 1, "start_idx": i0, "end_idx": idx,
                           "time": tc - t0, "valid": not self.lap_dirty}
                    self.laps.append(lap)
                self.lap_start = (idx, tc)
                self.last_cross_t = tc
                self.lap_dirty = False
                self.save_meta()
                return lap
            return None

    def set_mark(self):
        with self.lock:
            if not self.samples:
                return "No telemetry yet."
            s = self.samples[-1]
            v = math.hypot(s.vx, s.vy)
            if v < 2:
                return "Drive across the line (over ~7 km/h) when you press m - the direction of travel defines the line."
            self.mark = (s.x, s.y, s.vx / v, s.vy / v)
            self.lap_start = (len(self.samples) - 1, s.t)
            self.last_cross_t = s.t
            self.lap_dirty = False
            self.laps = []
        self.save_meta()
        return "Start/finish line marked. Lap 1 timing started."

    def tune_for_lap(self, n):
        """Index and snapshot of the tune that was on the car for lap n."""
        found = (None, None)
        for i, t in enumerate(self.tunes):
            if t.get("from_lap", 1) <= n:
                found = (i, t)
        return found

    def best_lap(self):
        valid = [l for l in self.laps if l["valid"]]
        return min(valid, key=lambda l: l["time"]) if valid else None

    def lap_samples(self, lap):
        with self.lock:
            return self.samples[lap["start_idx"]:lap["end_idx"] + 1]

    def recent_samples(self, seconds):
        with self.lock:
            if not self.samples:
                return []
            t_from = self.samples[-1].t - seconds
            i = len(self.samples) - 1
            while i > 0 and self.samples[i - 1].t >= t_from:
                i -= 1
            return self.samples[i:]

    def save_meta(self):
        if not self.path:
            return
        meta = {"version": VERSION, "label": self.label, "mark": self.mark, "laps": self.laps,
                "tunes": self.tunes}
        with open(self.path[:-4] + ".json", "w", encoding="utf-8") as fh:
            json.dump(meta, fh, indent=1)

    def close(self):
        if self._fh:
            self._fh.close()
            self._fh = None
        self.save_meta()

    @classmethod
    def load(cls, cfg, path):
        sess = cls(cfg, path=path, record=False)
        with open(path, newline="", encoding="utf-8") as fh:
            rd = csv.reader(fh)
            header = next(rd)
            cols = [(i, name) for i, name in enumerate(header) if name in FIELDS]
            for row in rd:
                vals = {}
                for i, name in cols:
                    v = row[i] if i < len(row) else ""
                    vals[name] = float(v) if v not in ("", "nan") else NAN
                if "gear" in vals:
                    vals["gear"] = int(vals["gear"]) if vals["gear"] == vals["gear"] else 0
                if not isnum(vals.get("ext", NAN)):
                    vals["ext"] = 0
                sess.samples.append(Sample(**vals))
        meta_path = path[:-4] + ".json"
        if os.path.exists(meta_path):
            with open(meta_path, encoding="utf-8") as fh:
                meta = json.load(fh)
            sess.mark = meta.get("mark")
            sess.laps = meta.get("laps", [])
            sess.label = meta.get("label", "")
            sess.tunes = meta.get("tunes", [])
        return sess


# ----------------------------------------------------------------- receiver --
DISCOVERY_PATH = os.path.join(DATA_DIR, "beamng_fields.json")


def save_discovery(raw):
    """The mod reports which values this game version and car expose. Kept for diagnosing and extending."""
    try:
        info = json.loads(raw.decode("utf-8", "replace"))
        info["received"] = datetime.now().isoformat(timespec="seconds")
        with open(DISCOVERY_PATH, "w", encoding="utf-8") as fh:
            json.dump(info, fh, indent=1)
    except (ValueError, OSError) as e:
        log(f"[telemetry] couldn't save field list: {e}")
class Receiver(threading.Thread):
    def __init__(self, cfg, session, on_lap):
        super().__init__(daemon=True)
        self.cfg, self.session, self.on_lap = cfg, session, on_lap
        self.stop = threading.Event()
        self.og = None
        self.ms = None
        self.og_seen = self.ms_seen = 0.0
        self.t0 = time.monotonic()
        self.last_emit = 0.0
        self.period = 1.0 / cfg["sample_hz"]
        self.ext = None
        self.ext_seen = 0.0
        self.socks = []
        for port in cfg["ports"]:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            s.bind((cfg["listen_ip"], int(port)))
            s.setblocking(False)
            self.socks.append(s)
        ext_port = cfg.get("ext_port")
        if ext_port and int(ext_port) not in [int(p) for p in cfg["ports"]]:
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                s.bind((cfg["listen_ip"], int(ext_port)))
                s.setblocking(False)
                self.socks.append(s)
            except OSError as e:     # detailed data is optional; the basic feeds still work
                log(f"[telemetry] couldn't open port {ext_port} for the BeamCoach mod: {e}")

    def run(self):
        while not self.stop.is_set():
            r, _, _ = select.select(self.socks, [], [], 0.5)
            for s in r:
                while True:
                    try:
                        data, _ = s.recvfrom(2048)
                    except (BlockingIOError, InterruptedError):
                        break
                    except OSError:      # e.g. WSAECONNRESET on Windows
                        break
                    try:
                        self.handle(data)
                    except Exception as e:
                        log(f"[telemetry] bad packet ignored: {e}")

    def handle(self, data):
        now = time.monotonic()
        if data[:4] == b"BCT1":
            ext = parse_ext(data)
            if ext:
                self.ext, self.ext_seen = ext, now
            return
        if data[:4] == b"BCD1":
            save_discovery(data[4:])
            return
        if data[:4] == b"BNG1":
            ms = parse_motionsim(data)
            if ms:
                self.ms, self.ms_seen = ms, now
                if now - self.last_emit >= self.period:
                    self.last_emit = now
                    self.emit(now)
        else:
            og = parse_outgauge(data)
            if og:
                self.og, self.og_seen = og, now

    def emit(self, now):
        ms = self.ms
        og = self.og if self.og and now - self.og_seen < 1.0 else None
        speed = math.sqrt(ms["vx"] ** 2 + ms["vy"] ** 2 + ms["vz"] ** 2)
        ext = self.ext if self.ext and now - self.ext_seen < 0.5 else None
        extra = {k: v for k, v in ext.items() if not k.startswith("_")} if ext else {}
        if ext:
            extra["ext"] = 1
        s = Sample(**extra,
            t=now - self.t0, x=ms["x"], y=ms["y"], z=ms["z"],
            vx=ms["vx"], vy=ms["vy"], vz=ms["vz"], speed=speed,
            rpm=og["rpm"] if og else 0.0, gear=og["gear"] if og else 0,
            throttle=og["throttle"] if og else 0.0, brake=og["brake"] if og else 0.0,
            clutch=og["clutch"] if og else 0.0, abs=og["abs"] if og else 0,
            tc=og["tc"] if og else 0, hbrake=og["hbrake"] if og else 0,
            shift=og["shift"] if og else 0, yawrate=ms["yawrate"])
        lap = self.session.add(s)
        if lap:
            self.on_lap(lap)

    def status(self):
        now = time.monotonic()
        return (now - self.og_seen < 2.0, now - self.ms_seen < 2.0)

    def ext_status(self):
        return time.monotonic() - self.ext_seen < 2.0

    def close(self):
        self.stop.set()
        if self.is_alive():
            self.join(timeout=2)
        for s in self.socks:
            try:
                s.close()
            except OSError:
                pass


# ----------------------------------------------------------------- analysis --
def derive(samples):
    n = len(samples)
    t = [s.t for s in samples]
    dts = sorted(t[i + 1] - t[i] for i in range(n - 1)) or [0.02]
    dt = max(dts[len(dts) // 2], 1e-3)
    k = max(1, round(0.1 / dt))
    sp = [s.speed for s in samples]
    sph = [math.hypot(s.vx, s.vy) for s in samples]
    dist = [0.0]
    for i in range(1, n):
        step = math.hypot(samples[i].x - samples[i - 1].x, samples[i].y - samples[i - 1].y)
        dist.append(dist[-1] + (step if step < 50 else 0.0))
    hd = [math.atan2(samples[0].vy, samples[0].vx)]
    for i in range(1, n):
        if sph[i] < 1.0:
            hd.append(hd[-1])
        else:
            hd.append(hd[-1] + wrap(math.atan2(samples[i].vy, samples[i].vx) - hd[-1]))
    cr, lon = [], []
    for i in range(n):
        j0, j1 = max(0, i - k), min(n - 1, i + k)
        span = t[j1] - t[j0]
        if span <= 0:
            cr.append(0.0)
            lon.append(0.0)
            continue
        cr.append((hd[j1] - hd[j0]) / span if sph[i] > 2 else 0.0)
        lon.append((sp[j1] - sp[j0]) / span / G)
    w = max(1, round(0.25 / dt))
    lat = smooth([sph[i] * cr[i] / G for i in range(n)], w)
    lon = smooth(lon, w)
    out = {
        "n": n, "dt": dt, "t": t, "sp": sp, "dist": dist, "cr": cr, "lat": lat, "lon": lon,
        "thr": [s.throttle for s in samples], "brk": [s.brake for s in samples],
        "abs": [s.abs for s in samples], "tc": [s.tc for s in samples],
        "gear": [s.gear for s in samples], "rpm": [s.rpm for s in samples],
        "shift": [s.shift for s in samples], "yr": [s.yawrate for s in samples],
        "clu": [s.clutch for s in samples],
    }
    derive_ext(samples, out)
    return out


def calibrate_yaw(d):
    """Fit yawrate = k * course_rate. Returns k, or None if yaw data is unusable."""
    sxy = sxx = syy = 0.0
    cnt = 0
    for i in range(d["n"]):
        x, y = d["cr"][i], d["yr"][i]
        if d["sp"][i] > 8 and abs(x) > 0.1:
            sxy += x * y
            sxx += x * x
            syy += y * y
            cnt += 1
    if cnt < 50 or sxx == 0 or syy == 0:
        return None
    corr = sxy / math.sqrt(sxx * syy)
    k = sxy / sxx
    # Real BeamNG data: k ~ -1.07 (rad/s, opposite sign convention), |corr| ~ 0.77.
    # Correlation is never perfect because slides are exactly where yaw and path disagree.
    if abs(corr) < 0.6 or not 0.5 <= abs(k) <= 2.0:
        return None
    return k


# ------------------------------------------------------- detailed channels --
# Everything below uses the BeamCoach Telemetry mod's data. Each piece is only reported when the
# channel actually arrived, so laps recorded without the mod analyse exactly as before.

def _nanfill(a):
    """Fill NaN gaps by holding the last good value (leading NaNs take the first good one)."""
    out, last = list(a), None
    for i, v in enumerate(out):
        if v == v:
            last = v
        elif last is not None:
            out[i] = last
    first = next((v for v in out if v == v), None)
    if first is None:
        return None
    return [first if v != v else v for v in out]


def _smooth_nan(a, w):
    f = _nanfill(a)
    return smooth(f, w) if f else None


def _corr_slope(xs, ys):
    """Correlation and slope of y on x over paired finite values."""
    sx = sy = sxx = syy = sxy = 0.0
    n = 0
    for x, y in zip(xs, ys):
        if x == x and y == y:
            sx += x; sy += y; sxx += x * x; syy += y * y; sxy += x * y
            n += 1
    if n < 50:
        return 0.0, 0.0
    vx, vy = sxx - sx * sx / n, syy - sy * sy / n
    if vx <= 1e-9 or vy <= 1e-9:
        return 0.0, 0.0
    cov = sxy - sx * sy / n
    return cov / math.sqrt(vx * vy), cov / vx


def _median(vals):
    v = sorted(x for x in vals if x == x)
    return v[len(v) // 2] if v else NAN


def derive_ext(samples, d):
    n = d["n"]
    d["has_ext"] = n > 0 and sum(1 for s in samples if s.ext) > 0.5 * n
    if not d["has_ext"]:
        return
    w = max(1, round(0.1 / d["dt"]))
    col = lambda name: [getattr(s, name) for s in samples]
    present = lambda arr: arr is not None and sum(1 for v in arr if v == v) > 0.3 * n

    # true accelerations: pick the sensor axis that matches the path-derived g and fix sign/units
    def accel(target):
        best = None
        for name in ("gx", "gy"):
            arr = _smooth_nan(col(name), max(1, round(0.25 / d["dt"])))
            if not arr:
                continue
            r, k = _corr_slope(target, arr)
            if abs(r) > 0.6 and (best is None or abs(r) > abs(best[0])):
                best = (r, k, arr)
        if not best:
            return None
        r, k, arr = best
        scale = 1.0 if 0.4 < abs(k) < 2.5 else (G if 4 < abs(k) < 25 else None)
        if scale is None:
            return None
        sign = 1 if k > 0 else -1
        return [sign * v / scale for v in arr]
    d["glat"] = accel(d["lat"])
    d["glon"] = accel(d["lon"])

    # inputs
    for key, name in (("steer", "steer_deg"), ("steer_in", "steer_in"), ("thr_in", "thr_in"),
                      ("brk_in", "brk_in"), ("clu_in", "clu_in"), ("boost", "boost"), ("eload", "eng_load")):
        arr = col(name)
        d[key] = _smooth_nan(arr, 1) if present(arr) else None
    if d["steer"]:
        d["steer"] = smooth(d["steer"], w)
        r, _ = _corr_slope(d["lat"], d["steer"])
        d["steer_sign"] = 1 if r >= 0 else -1          # +steer * sign = towards a left (positive-g) corner

    # per-wheel channels
    for k in ("sr", "sa", "sus", "ang", "ld", "tt"):
        for wh in WHEELS:
            arr = col(f"{k}_{wh}")
            d[f"{k}_{wh}"] = _smooth_nan(arr, w) if present(arr) else None
    # suspension travel in mm relative to ride height on the straights (+ = compressed)
    calm = [i for i in range(n) if abs(d["lat"][i]) < 0.1 and abs(d["lon"][i]) < 0.1 and d["sp"][i] > 5]
    for wh in WHEELS:
        a = d[f"sus_{wh}"]
        if a:
            base = _median([a[i] for i in calm]) if len(calm) > 25 else _median(a)
            d[f"trav_{wh}"] = [(v - base) * 1000 for v in a]
        else:
            d[f"trav_{wh}"] = None
    # axle balance: mean |front slip angle| - mean |rear slip angle| (deg). + = understeer, - = oversteer
    sa = [d[f"sa_{wh}"] for wh in WHEELS]
    if all(sa):
        d["bal"] = [(abs(sa[0][i]) + abs(sa[1][i])) / 2 - (abs(sa[2][i]) + abs(sa[3][i])) / 2 for i in range(n)]
        d["sa_front"] = [(abs(sa[0][i]) + abs(sa[1][i])) / 2 for i in range(n)]
        d["sa_rear"] = [(abs(sa[2][i]) + abs(sa[3][i])) / 2 for i in range(n)]
    else:
        d["bal"] = d["sa_front"] = d["sa_rear"] = None
    # driven wheels: the ones that ever show real wheelspin under throttle
    driven = []
    for wh in WHEELS:
        sr = d[f"sr_{wh}"]
        if sr and any(sr[i] > 0.08 and d["thr"][i] > 0.5 for i in range(n)):
            driven.append(wh)
    d["driven"] = driven
    # left/right naming check: in corners the outside wheels compress. If they don't, sides are mirrored.
    tl, tr = d["trav_fl"], d["trav_fr"]
    if tl and tr:
        votes = [(tr[i] - tl[i]) * (1 if d["lat"][i] > 0 else -1) for i in range(n) if abs(d["lat"][i]) > 0.5]
        d["sides_flipped"] = bool(votes) and _median(votes) < 0
    else:
        d["sides_flipped"] = False


def _rng(a, i, j):
    return [a[k] for k in range(max(i, 0), min(j, len(a) - 1) + 1) if a[k] == a[k]] if a else []


def _peak(a, i, j, absval=True):
    v = _rng(a, i, j)
    if not v:
        return None
    return max(abs(x) for x in v) if absval else max(v)


def _mean(a, i, j, mask=None):
    v = [a[k] for k in range(max(i, 0), min(j, len(a) - 1) + 1)
         if a[k] == a[k] and (mask is None or mask(k))] if a else []
    return sum(v) / len(v) if v else None


def _r(x, nd=1):
    return None if x is None else round(x, nd)


def ext_corner_metrics(d, idx, sgn):
    """Detailed per-corner metrics. idx = (zone_start, turn_in, apex, exit, brake_start)."""
    if not d.get("has_ext"):
        return {}
    zs, i0, apex, ex, bs = idx
    t, sp, thr, brk = d["t"], d["sp"], d["thr"], d["brk"]
    out = {}
    # steering
    st = d.get("steer")
    if st:
        sign = d.get("steer_sign", 1) * sgn       # + = steering into the corner
        into = [st[i] * sign for i in range(len(st))]
        out["steer_peak_deg"] = _r(_peak(into, i0, ex, absval=False), 0)
        out["steer_at_apex_deg"] = _r(into[apex], 0)
        out["countersteer_s"] = round(time_where(d, i0, ex, lambda i: into[i] < -5), 2)
        # corrections: reversals of steering direction bigger than 5 deg. A clean corner has one
        # (wind on, then unwind), so anything beyond that is a correction.
        rev, direction, ext_v = 0, 0, into[i0]
        for i in range(i0 + 1, ex + 1):
            v = into[i]
            if direction == 0:
                if abs(v - ext_v) > 5:
                    direction, ext_v = (1 if v > ext_v else -1), v
            elif (v - ext_v) * direction > 0:
                ext_v = v
            elif abs(v - ext_v) > 5:
                rev += 1
                direction, ext_v = -direction, v
        corr = max(0, rev - 1)
        out["steer_corrections"] = corr
        rates = [abs(st[i + 1] - st[i]) / max(t[i + 1] - t[i], 1e-3) for i in range(max(zs, 0), min(ex, len(st) - 1))]
        out["steer_rate_peak_dps"] = _r(max(rates), 0) if rates else None
    # balance from slip angles
    if d.get("bal"):
        loaded = lambda i: abs(d["lat"][i]) > 0.3
        out["balance_entry_deg"] = _r(_mean(d["bal"], i0, apex, loaded))
        out["balance_exit_deg"] = _r(_mean(d["bal"], apex, ex, lambda i: loaded(i) and thr[i] > 0.2))
        out["front_slip_peak_deg"] = _r(_peak(d["sa_front"], i0, ex))
        out["rear_slip_peak_deg"] = _r(_peak(d["sa_rear"], i0, ex))
    if d.get("glat"):
        out["true_peak_lat_g"] = _r(_peak(d["glat"], i0, ex), 2)
    # lockups and wheelspin
    lock_w, spin_w = [], []
    for wh in WHEELS:
        sr = d.get(f"sr_{wh}")
        if not sr:
            continue
        if time_where(d, zs, ex, lambda i: brk[i] > 0.1 and sp[i] > 5 and sr[i] < -0.2) > 0.1:
            lock_w.append(wh.upper())
        if time_where(d, apex, ex, lambda i: thr[i] > 0.2 and sr[i] > 0.15) > 0.1:
            spin_w.append(wh.upper())
    srs = [d.get(f"sr_{wh}") for wh in WHEELS if d.get(f"sr_{wh}")]
    if srs:
        out["lockup_s"] = round(time_where(d, zs, ex, lambda i: brk[i] > 0.1 and sp[i] > 5
                                           and any(a[i] < -0.2 for a in srs)), 2)
        out["lockup_wheels"] = lock_w
        out["wheelspin_s"] = round(time_where(d, apex, ex, lambda i: thr[i] > 0.2
                                              and any(a[i] > 0.15 for a in srs)), 2)
        out["wheelspin_wheels"] = spin_w
    # pedals and clutch, exactly as pressed
    if d.get("brk_in"):
        out["brake_pedal_peak_pct"] = round(100 * (_peak(d["brk_in"], zs, apex) or 0))
    if d.get("thr_in"):
        pick = next((i for i in range(apex, ex + 1) if d["thr_in"][i] > 0.2), None)
        full = next((i for i in range(pick, ex + 1) if d["thr_in"][i] > 0.9), None) if pick is not None else None
        out["throttle_0_to_full_s"] = round(t[full] - t[pick], 2) if full is not None else None
    if d.get("clu_in"):
        out["clutch_pressed_s"] = round(time_where(d, zs, ex, lambda i: d["clu_in"][i] > 0.3), 2)
    out["neutral_s"] = round(time_where(d, zs, ex, lambda i: d["gear"][i] == 0 and sp[i] > 5), 2)
    # engine
    out["rpm_at_apex"] = round(d["rpm"][apex])
    if d.get("boost"):
        out["boost_at_apex"] = _r(d["boost"][apex])
        out["boost_at_exit"] = _r(d["boost"][ex])
    # suspension: body roll split front/rear at the apex, dive under braking, biggest compression
    ipk = max(range(i0, ex + 1), key=lambda i: abs(d["lat"][i]))     # peak cornering load
    tr = {wh: d.get(f"trav_{wh}") for wh in WHEELS}
    if all(tr.values()):
        flip = -1 if d.get("sides_flipped") else 1
        out_side = 1 if sgn > 0 else -1          # left corner: right side is outside
        roll = lambda l, r, i: flip * out_side * (r[i] - l[i])
        out["roll_front_mm"] = round(roll(tr["fl"], tr["fr"], ipk))
        out["roll_rear_mm"] = round(roll(tr["rl"], tr["rr"], ipk))
        if bs is not None:
            imax = max(range(bs, apex + 1), key=lambda i: brk[i])
            out["dive_mm"] = round((tr["fl"][imax] + tr["fr"][imax]) / 2 - (tr["rl"][imax] + tr["rr"][imax]) / 2)
        out["max_compression_mm"] = round(max(_peak(tr[wh], zs, ex, absval=False) or 0 for wh in WHEELS))
    # tyre load share on the outside front at the apex, if the game exposes loads
    lds = {wh: d.get(f"ld_{wh}") for wh in WHEELS}
    if all(lds.values()):
        tot = sum(abs(lds[wh][ipk]) for wh in WHEELS)
        if tot > 0:
            flip = d.get("sides_flipped")
            of = ("fr" if sgn > 0 else "fl") if not flip else ("fl" if sgn > 0 else "fr")
            out["outside_front_load_pct"] = round(100 * abs(lds[of][ipk]) / tot)
    return out


def ext_stats(d, corners):
    if not d.get("has_ext"):
        return {"data_channels": "basic (install the BeamCoach Telemetry mod for full data)"}
    n = d["n"]
    sp, thr, brk = d["sp"], d["thr"], d["brk"]
    out = {"data_channels": "full (BeamCoach Telemetry mod)"}
    srs = [d.get(f"sr_{wh}") for wh in WHEELS if d.get(f"sr_{wh}")]
    if srs:
        out["lockup_total_s"] = round(time_where(d, 0, n, lambda i: brk[i] > 0.1 and sp[i] > 5
                                                 and any(a[i] < -0.2 for a in srs)), 2)
        out["wheelspin_total_s"] = round(time_where(d, 0, n, lambda i: thr[i] > 0.2
                                                    and any(a[i] > 0.15 for a in srs)), 2)
        out["driven_wheels_seen"] = [w.upper() for w in d.get("driven", [])]
    if d.get("steer"):
        out["steer_corrections_total"] = sum(c.get("steer_corrections") or 0 for c in corners)
        out["steering_wheel_range_deg"] = round(max(abs(v) for v in d["steer"]))
    bals = [c.get("balance_entry_deg") for c in corners if c.get("balance_entry_deg") is not None]
    if bals:
        out["avg_mid_corner_balance_deg"] = round(sum(bals) / len(bals), 1)
    if d.get("glat"):
        out["true_peak_lat_g"] = round(max(abs(v) for v in d["glat"]), 2)
    if d.get("glon"):
        out["true_peak_decel_g"] = round(max(-v for v in d["glon"]), 2)
    out["neutral_while_moving_s"] = round(time_where(d, 0, n, lambda i: d["gear"][i] == 0 and sp[i] > 5), 2)
    if d.get("clu_in"):
        out["clutch_pressed_s"] = round(time_where(d, 0, n, lambda i: d["clu_in"][i] > 0.3), 2)
    if d.get("boost"):
        out["max_boost"] = round(max(d["boost"]), 1)
    travel = {}
    for wh in WHEELS:
        a = d.get(f"trav_{wh}")
        if a:
            travel[wh.upper()] = [round(min(a)), round(max(a))]
    if travel:
        out["suspension_travel_mm_min_max"] = travel
    temps = {}
    for wh in WHEELS:
        a = d.get(f"tt_{wh}")
        if a:
            temps[wh.upper()] = [round(min(a)), round(sum(a) / len(a)), round(max(a))]
    if temps:
        out["tyre_temp_c_min_avg_max"] = temps
    if d.get("sides_flipped"):
        out["note"] = "left/right wheel labels looked mirrored for this car and were corrected"
    return out


def corner_trace(d, zs, ex, step_s=0.25):
    """Compact input trace through a corner for the coach: one point every step_s."""
    if not d.get("has_ext"):
        return None
    t = d["t"]
    idxs, nxt = [], t[zs]
    for i in range(zs, ex + 1):
        if t[i] >= nxt:
            idxs.append(i)
            nxt = t[i] + step_s
    d0 = d["dist"][0]
    tr = {"m": [round(d["dist"][i] - d0) for i in idxs],
          "kmh": [round(d["sp"][i] * 3.6) for i in idxs],
          "thr": [round(100 * (d["thr_in"] or d["thr"])[i]) for i in idxs],
          "brk": [round(100 * (d["brk_in"] or d["brk"])[i]) for i in idxs],
          "gear": [d["gear"][i] for i in idxs]}
    if d.get("steer"):
        tr["steer"] = [round(d["steer"][i] * d.get("steer_sign", 1)) for i in idxs]
    if d.get("bal"):
        tr["bal"] = [round(d["bal"][i], 1) for i in idxs]
    if d.get("glat"):
        tr["latg"] = [round(d["glat"][i], 2) for i in idxs]
    return tr


def time_where(d, a, b, cond):
    t = d["t"]
    return sum(t[i + 1] - t[i] for i in range(max(a, 0), min(b, d["n"] - 1)) if cond(i))


def find_corners(d, thr_g):
    t, lat, sp = d["t"], d["lat"], d["sp"]
    runs, cur = [], None
    for i in range(d["n"]):
        g = lat[i]
        if sp[i] > 5 and abs(g) > thr_g:
            sgn = 1 if g > 0 else -1
            if cur and cur[2] == sgn and t[i] - t[cur[1]] <= 0.4:
                cur[1] = i
            else:
                if cur:
                    runs.append(cur)
                cur = [i, i, sgn]
    if cur:
        runs.append(cur)
    # Split a run where the driver got back on the power and then braked again:
    # that's two corners (a complex), not one long one.
    brk, thr = d["brk"], d["thr"]
    split = []
    for i0, i1, sgn in runs:
        start, powered = i0, False
        for i in range(i0, i1 + 1):
            if thr[i] > 0.5 and brk[i] < 0.05:
                powered = True
            elif powered and brk[i] > 0.1:
                split.append([start, i - 1, sgn])
                start, powered = i, False
        split.append([start, i1, sgn])
    return [r for r in split if t[r[1]] - t[r[0]] >= 0.6]


def index_at_time(d, t_target, lo=0):
    return min(bisect.bisect_left(d["t"], t_target, lo), d["n"] - 1)


def approach_zone(d, i0, i1, prev_end):
    """Find the braking (or lift) zone leading into a corner."""
    t, sp, brk, thr = d["t"], d["sp"], d["brk"], d["thr"]
    lim_back = max(prev_end, index_at_time(d, t[i0] - 6.0))
    apex = min(range(i0, i1 + 1), key=lambda i: sp[i])

    # braking zone: the brake application leading into (or overlapping) the corner
    brake_start = release = None
    for j in range(apex, lim_back - 1, -1):
        if brk[j] > 0.05:
            bz_end = j
            while bz_end > lim_back and brk[bz_end - 1] > 0.05:
                bz_end -= 1
            brake_start = bz_end
            release = j + 1
            while release < d["n"] - 1 and brk[release] > 0.05:
                release += 1
            break
    lift_start = None
    if brake_start is None:
        j = i0
        while j > lim_back and thr[j] < 0.5:
            j -= 1
        if j < i0 and thr[i0] < 0.5:
            lift_start = j
    zone_start = min(x for x in (brake_start, lift_start, i0) if x is not None)
    return apex, brake_start, release, lift_start, zone_start


def corner_metrics(d, i0, i1, sgn, zone, next_zone_start, osteer):
    t, sp, dist, brk, thr = d["t"], d["sp"], d["dist"], d["brk"], d["thr"]
    apex, brake_start, release, lift_start, zone_start = zone

    # exit window: 1.5 s past the corner, but never into the next corner's braking/lift zone
    exit_idx = index_at_time(d, t[i1] + 1.5, i1)
    if next_zone_start is not None:
        exit_idx = min(exit_idx, max(i1, next_zone_start - 1))

    pick_from = release if release is not None else (lift_start if lift_start is not None else i0)
    pick_from = min(max(pick_from, zone_start), exit_idx)
    pickup = next((i for i in range(pick_from, exit_idx + 1) if thr[i] > 0.2), None)
    # the exit ends early if the driver brakes again after getting back on the power
    if pickup is not None:
        rebrake = next((i for i in range(max(pickup, i1), exit_idx + 1) if brk[i] > 0.1), None)
        if rebrake is not None:
            exit_idx = max(i1, rebrake - 1)
    coast = time_where(d, pick_from, pickup if pickup is not None else exit_idx,
                       lambda i: thr[i] < 0.05 and brk[i] < 0.05)
    gear = d["gear"]

    def shifting(i):
        # a lift for a gear change isn't a lift: look for a gear change from 0.2 s before to 0.6 s after
        j0, j1 = index_at_time(d, t[i] - 0.2), index_at_time(d, t[i] + 0.6, i)
        return any(gear[j] != gear[j - 1] for j in range(max(j0, 1), j1 + 1))

    lifts, shifts_on_exit, runmax = 0, 0, 0.0
    if pickup is not None:
        for i in range(pickup, exit_idx + 1):
            runmax = max(runmax, thr[i])
            if runmax > 0.5 and thr[i] < runmax - 0.3:
                if shifting(i):
                    shifts_on_exit += 1
                else:
                    lifts += 1
                runmax = thr[i]

    o_events, o_peak, o_run, o_entry = 0, 0.0, 0.0, 0
    if osteer is not None:
        for i in range(i0, exit_idx):
            e = osteer[i]
            # rotating >0.15 rad/s (~9 deg/s) AND >30% faster than the path is turning
            if e > 0.15 and e > 0.3 * abs(d["cr"][i]):
                o_run += t[i + 1] - t[i]
                o_peak = max(o_peak, e)
                if o_run >= 0.15 and o_run - (t[i + 1] - t[i]) < 0.15:
                    o_events += 1
                    if i < apex:
                        o_entry += 1
            else:
                o_run = 0.0

    d0 = dist[0]
    return {
        "dir": "L" if sgn > 0 else "R",
        "turn_in_at_m": round(dist[i0] - d0),
        "brake_point_m": round(dist[brake_start] - d0) if brake_start is not None else None,
        "speed_at_brake_kmh": round(sp[brake_start] * 3.6, 1) if brake_start is not None else None,
        "max_brake_pct": round(max(brk[zone_start:apex + 1] or [0]) * 100),
        "peak_decel_g": round(max([-x for x in d["lon"][zone_start:apex + 1]] or [0]), 2),
        "lifted_instead_of_braking": brake_start is None and lift_start is not None,
        "entry_kmh": round(sp[i0] * 3.6, 1),
        "min_kmh": round(sp[apex] * 3.6, 1),
        "apex_at_m": round(dist[apex] - d0),
        "exit_kmh": round(sp[exit_idx] * 3.6, 1),
        "gear_at_apex": d["gear"][apex],
        "peak_lat_g": round(max(abs(x) for x in d["lat"][i0:i1 + 1]), 2),
        "trail_brake_s": round(time_where(d, i0, apex, lambda i: brk[i] > 0.05), 2),
        "coast_s": round(coast, 2),
        "throttle_pickup_vs_apex_m": round(dist[pickup] - dist[apex]) if pickup is not None else None,
        "throttle_at_exit_pct": round(thr[exit_idx] * 100),
        "lifts_on_exit": lifts,
        "shift_lifts_on_exit": shifts_on_exit,
        "brake_throttle_overlap_s": round(time_where(d, zone_start, exit_idx,
                                                     lambda i: brk[i] > 0.1 and thr[i] > 0.1), 2),
        "abs_active_s": round(time_where(d, zone_start, exit_idx, lambda i: d["abs"][i]), 2),
        "tc_active_s": round(time_where(d, zone_start, exit_idx, lambda i: d["tc"][i]), 2),
        "oversteer_events": o_events if osteer is not None else None,
        "oversteer_entry": o_entry if osteer is not None else None,
        "oversteer_exit": o_events - o_entry if osteer is not None else None,
        "oversteer_peak_degps": round(math.degrees(o_peak), 1) if osteer is not None else None,
        "corner_time_s": round(t[exit_idx] - t[zone_start], 2),
        "_idx": (zone_start, i0, apex, exit_idx, brake_start),
    }


def summarize(samples, cfg, k_yaw=None):
    if len(samples) < 20:
        return None
    d = derive(samples)
    if k_yaw is None:
        k_yaw = calibrate_yaw(d)
    osteer = None
    if k_yaw:
        osteer = []
        for i in range(d["n"]):
            c = d["cr"][i]
            osteer.append((d["yr"][i] / k_yaw - c) * (1 if c > 0 else -1)
                          if d["sp"][i] > 8 and abs(c) > 0.05 else 0.0)
        osteer = smooth(osteer, max(1, round(0.1 / d["dt"])))
    runs = find_corners(d, cfg["corner_lat_g"])
    zones = [approach_zone(d, i0, i1, runs[ci - 1][1] if ci else 0)
             for ci, (i0, i1, _) in enumerate(runs)]
    corners = []
    for ci, (i0, i1, sgn) in enumerate(runs):
        next_zs = zones[ci + 1][4] if ci + 1 < len(runs) else None
        c = corner_metrics(d, i0, i1, sgn, zones[ci], next_zs, osteer)
        c["T"] = ci + 1
        c.update(ext_corner_metrics(d, c["_idx"], sgn))
        tr = corner_trace(d, c["_idx"][0], c["_idx"][3])
        if tr:
            c["_trace"] = tr
        corners.append(c)
    t, n = d["t"], d["n"]
    total_t = t[-1] - t[0]
    moving = lambda i: d["sp"][i] > 5
    gear_changes = sum(1 for i in range(1, n) if d["gear"][i] != d["gear"][i - 1] and d["gear"][i] > 0)
    max_rpm = max(d["rpm"]) or 1
    i_top = max(range(n), key=lambda i: d["sp"][i])
    stats = {
        "duration_s": round(total_t, 3),
        "distance_m": round(d["dist"][-1]),
        "top_speed_kmh": round(max(d["sp"]) * 3.6, 1),
        "avg_speed_kmh": round(d["dist"][-1] / total_t * 3.6, 1) if total_t else 0,
        "full_throttle_pct": round(100 * time_where(d, 0, n, lambda i: d["thr"][i] > 0.95) / total_t, 1),
        "braking_pct": round(100 * time_where(d, 0, n, lambda i: d["brk"][i] > 0.05) / total_t, 1),
        "coasting_pct": round(100 * time_where(d, 0, n, lambda i: moving(i) and d["thr"][i] < 0.05
                                               and d["brk"][i] < 0.05) / total_t, 1),
        "abs_active_s": round(time_where(d, 0, n, lambda i: d["abs"][i]), 2),
        "tc_active_s": round(time_where(d, 0, n, lambda i: d["tc"][i]), 2),
        "shift_light_s": round(time_where(d, 0, n, lambda i: d["shift"][i]), 2),
        "max_rpm": round(max_rpm),
        "gear_at_top_speed": d["gear"][i_top],
        "rpm_at_top_speed": round(d["rpm"][i_top]),
        "near_rev_limit_s": round(time_where(d, 0, n, lambda i: d["rpm"][i] >= 0.985 * max_rpm
                                             and d["thr"][i] > 0.9), 2),
        "upshifts_and_downshifts": gear_changes,
        "peak_lat_g": round(max(abs(x) for x in d["lat"]), 2),
        "peak_decel_g": round(max(-x for x in d["lon"]), 2),
        "oversteer_detection": "on" if k_yaw else "off (yaw data didn't calibrate)",
        "corner_count": len(corners),
    }
    stats["detailed"] = ext_stats(d, corners)
    return {"stats": stats, "corners": corners, "_d": d, "_k_yaw": k_yaw}


def _time_at_frac(d, f):
    total = d["dist"][-1] or 1.0
    target = f * total
    i = bisect.bisect_left(d["dist"], target)
    if i <= 0:
        return 0.0
    if i >= d["n"]:
        return d["t"][-1] - d["t"][0]
    d0, d1 = d["dist"][i - 1], d["dist"][i]
    a = (target - d0) / (d1 - d0) if d1 > d0 else 0.0
    return d["t"][i - 1] + a * (d["t"][i] - d["t"][i - 1]) - d["t"][0]


def compare(cur, best):
    """Time delta of cur vs best, mapped by fraction of lap distance."""
    dc, db = cur["_d"], best["_d"]
    delta = lambda f: _time_at_frac(dc, f) - _time_at_frac(db, f)
    tot_c, tot_b = dc["dist"][-1] or 1.0, db["dist"][-1] or 1.0
    frac_c = lambda i: (dc["dist"][i] - dc["dist"][0]) / tot_c
    frac_b = lambda i: (db["dist"][i] - db["dist"][0]) / tot_b
    out_corners = []
    for c in cur["corners"]:
        zs, i0, apex, ex, bs = c["_idx"]
        f0, f1 = frac_c(zs), frac_c(ex)
        entry = {"T": c["T"], "time_vs_best_s": round(delta(f1) - delta(f0), 3)}
        match = None
        for b in best["corners"]:
            if b["dir"] == c["dir"] and abs(frac_b(b["_idx"][1]) - frac_c(i0)) < 0.03:
                match = b
                break
        if match:
            entry["best_lap_T"] = match["T"]
            mbs = match["_idx"][4]
            if bs is not None and mbs is not None:
                entry["brake_point_vs_best_m"] = round((frac_c(bs) - frac_b(mbs)) * tot_c)
            for key in ("entry_kmh", "min_kmh", "exit_kmh"):
                entry[key.replace("_kmh", "_vs_best_kmh")] = round(c[key] - match[key], 1)
            for key in ("trail_brake_s", "coast_s", "max_brake_pct"):
                entry[key + "_best"] = match[key]
        else:
            entry["note"] = "no matching corner on best lap"
        out_corners.append(entry)
    # straights / gaps between corners
    segs, last_f = [], 0.0
    for c in cur["corners"]:
        zs = c["_idx"][0]
        segs.append({"before_T": c["T"], "time_vs_best_s": round(delta(frac_c(zs)) - delta(last_f), 3)})
        last_f = frac_c(c["_idx"][3])
    segs.append({"after_last_corner": True, "time_vs_best_s": round(delta(1.0) - delta(last_f), 3)})
    worst = sorted(out_corners, key=lambda e: -e["time_vs_best_s"])[:3]
    return {"total_delta_s": round(delta(1.0), 3), "corners": out_corners,
            "straights": segs, "biggest_losses": [w["T"] for w in worst if w["time_vs_best_s"] > 0.02]}


def strip_private(obj):
    if isinstance(obj, dict):
        return {k: strip_private(v) for k, v in obj.items() if not k.startswith("_")}
    if isinstance(obj, list):
        return [strip_private(v) for v in obj]
    return obj


def corner_table(summary, comp=None):
    by_t = {c["T"]: c for c in comp["corners"]} if comp else {}
    hdr = f"{'T':>3} {'dir':>3} {'at m':>6} {'brk m':>6} {'entry':>6} {'min':>6} {'exit':>6} " \
          f"{'trail':>5} {'coast':>5} {'lifts':>5} {'ABS':>4} {'OS':>3} {'vs best':>8}"
    lines = [hdr, "-" * len(hdr)]
    for c in summary["corners"]:
        vb = by_t.get(c["T"], {}).get("time_vs_best_s")
        lines.append(
            f"{c['T']:>3} {c['dir']:>3} {c['turn_in_at_m']:>6} "
            f"{(c['brake_point_m'] if c['brake_point_m'] is not None else ('lift' if c['lifted_instead_of_braking'] else '-')):>6} "
            f"{c['entry_kmh']:>6} {c['min_kmh']:>6} {c['exit_kmh']:>6} "
            f"{c['trail_brake_s']:>5} {c['coast_s']:>5} {c['lifts_on_exit']:>5} {c['abs_active_s']:>4} "
            f"{(c['oversteer_events'] if c['oversteer_events'] is not None else '-'):>3} "
            f"{(fmt_delta(vb) if vb is not None else ''):>8}")
    lines.append("speeds km/h | trail/coast/ABS in s | OS = oversteer moments | vs best = time lost(+)/gained(-)")
    return "\n".join(lines)


# --------------------------------------------------------------------- AI ----
SYSTEM_PROMPT = """You are a sim-racing driving coach analysing BeamNG.drive telemetry for one driver.

Data you receive (JSON):
- stats: whole-lap/run statistics.
- corners: one entry per corner, found where lateral g exceeds a threshold. Distances are metres from lap start.
  brake_point_m = where braking began; trail_brake_s = time braking after turn-in; coast_s = time with neither pedal
  between releasing the brake and picking up throttle; throttle_pickup_vs_apex_m = metres after (+) or before (-) the
  slowest point; lifts_on_exit = throttle lifts after pickup that weren't for a gear change (shift_lifts_on_exit
  counts the ones for upshifts, which are normal with a manual gearbox); oversteer_events = moments the car rotated faster than
  its path (heuristic from yaw rate vs path curvature), split into oversteer_entry (before the slowest point) and
  oversteer_exit (after).
- comparison (if present): this lap vs the driver's best lap, per corner. Positive time = slower than best.
  brake_point_vs_best_m positive = braked later than on the best lap.
- previous_focus: the instruction you gave last time, if any - check whether the data shows it was applied.
- car_setup_changed_from_default (if present): tuning settings that differ from the car's defaults. Coach the driving;
  only mention setup if a problem clearly can't be fixed by driving.

Detailed data (only when stats.detailed.data_channels says "full" - from the BeamCoach Telemetry mod):
- Per corner: steer_peak_deg / steer_at_apex_deg = steering-wheel angle into the corner (negative = countersteer);
  steer_corrections = steering reversals beyond the normal wind-on/unwind; countersteer_s; steer_rate_peak_dps.
  balance_entry_deg / balance_exit_deg = mean front slip angle minus mean rear slip angle while cornering:
  positive = understeer (fronts sliding more), negative = oversteer. Roughly: under 1 deg neutral, 1-3 mild,
  over 3 strong. front_slip_peak_deg / rear_slip_peak_deg = peak axle slip angles.
  lockup_s / lockup_wheels = braking with a wheel over 20% slower than the road; wheelspin_s / wheelspin_wheels =
  a wheel over 15% faster under throttle after the apex. brake_pedal_peak_pct and throttle_0_to_full_s are raw pedal
  inputs. clutch_pressed_s and neutral_s show clutch use and coasting in neutral. rpm_at_apex, boost_at_apex/exit
  (game units, psi on most cars). roll_front_mm / roll_rear_mm = outside minus inside suspension compression at
  peak cornering load (how the car's roll is shared front/rear); dive_mm = front minus rear compression at peak braking;
  max_compression_mm = biggest compression vs the lap's typical ride height (kerbs, bumps, bottoming).
  outside_front_load_pct = share of the car's tyre load on the outside front at peak cornering load (if present).
  true_peak_lat_g = measured by the car's accelerometer.
- trace (per corner): one sample every 0.25 s from the start of braking to the exit: m (metres from lap start),
  kmh, thr and brk (raw pedal %), gear, steer (wheel degrees, + = left), bal (balance as above), latg.
  Use it to see the exact shape of the inputs - how the brake is released, when steering peaks, whether throttle
  is squeezed or stabbed.
- stats.detailed: lap totals for lockups, wheelspin, corrections, average balance, neutral while moving, clutch use,
  suspension travel range and tyre temperatures (if the game exposes them).
With detailed data you can diagnose understeer and oversteer directly - say which axle and where, and whether
it's caused by the driver (entry speed, trail braking, throttle) or the setup (if the same balance shows up
whatever the inputs). Without it: no steering angle, tyre slip or wheel speeds, lateral g is derived from the path,
and understeer can only be inferred carefully (e.g. low peak lat g plus long coasting).
Don't claim more than the numbers support; say when evidence is weak.

How to coach:
- Australian English, metric units. Direct, no hype, no filler.
- Prioritise by time available. Name corners as T1, T2... with their distance.
- For each fix: what the data shows (quote the numbers), why it costs time (the vehicle dynamics - weight transfer,
  tyre load, friction circle, exit speed carrying down the straight), and exactly what to try next lap.
- Consider the driver's inputs and car from the context.

Format:
1. One-line verdict.
2. Top 3 fixes, ranked.
3. What's working (only if genuinely supported by data, max 2 lines).
4. Final line exactly: FOCUS: <one instruction for the next lap, under 15 words>"""


def build_prompt(cfg, kind, label, summary, comp=None, prev_focus=None, lap_time=None, best_time=None,
                 tune=None):
    corners = strip_private(summary["corners"])
    for c, raw in zip(corners, summary["corners"]):
        if raw.get("_trace"):
            c["trace"] = raw["_trace"]
    payload = {
        "driver_context": cfg["driver"],
        "segment": {"type": kind, "label": label, "lap_time_s": lap_time and round(lap_time, 3),
                    "best_lap_time_s": best_time and round(best_time, 3)},
        "stats": summary["stats"],
        "corners": corners,
    }
    if comp:
        payload["comparison"] = comp
    if prev_focus:
        payload["previous_focus"] = prev_focus
    if tune:
        payload["car_setup_changed_from_default"] = tune
    return ("Coach me on this " + ("lap" if kind == "lap" else "stretch of driving") + ".\n\n"
            + json.dumps(payload, separators=(",", ":")))


def ask_claude(cfg, user_text, system=None, model=None, max_tokens=None, effort=None):
    key = os.environ.get("ANTHROPIC_API_KEY") or cfg.get("anthropic_api_key")
    if not key:
        raise RuntimeError("No API key. Set ANTHROPIC_API_KEY or anthropic_api_key in beamcoach_config.json.")
    body = {"model": model or cfg["model"], "max_tokens": max_tokens or cfg["max_tokens"],
            "system": system or SYSTEM_PROMPT,
            "messages": [{"role": "user", "content": user_text}]}
    if effort:
        body["output_config"] = {"effort": effort}
    req = urllib.request.Request(
        API_URL, data=json.dumps(body).encode("utf-8"),
        headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
        method="POST")
    try:
        with urllib.request.urlopen(req, timeout=180) as r:
            resp = json.load(r)
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"API error {e.code}: {e.read().decode('utf-8', 'replace')[:500]}")
    text = "".join(b.get("text", "") for b in resp.get("content", []) if b.get("type") == "text")
    usage = resp.get("usage", {})
    stop = resp.get("stop_reason")
    limit = body["max_tokens"]
    if not text.strip():
        if stop == "max_tokens":
            raise RuntimeError(f"Claude used the whole reply limit ({limit} tokens) thinking and never got to the answer. "
                               "Raise this job's limit in max_tokens_by_task in beamcoach_config.json, "
                               "or lower its effort in effort_by_task.")
        raise RuntimeError(f"Claude sent back no text (stop reason: {stop}).")
    if stop == "max_tokens":
        text += f"\n\n(Cut off at the {limit}-token limit. Raise max_tokens_by_task for the full answer.)"
    return text, usage


# -------------------------------------------------------------------- voice --
class Voice(threading.Thread):
    def __init__(self, enabled):
        super().__init__(daemon=True)
        self.q = queue.Queue()
        self.enabled = enabled and os.name == "nt"

    def say(self, text):
        if self.enabled:
            self.q.put(text)

    def run(self):
        while True:
            text = self.q.get()
            safe = text.replace("'", "''")
            try:
                subprocess.run(
                    ["powershell", "-NoProfile", "-Command",
                     "Add-Type -AssemblyName System.Speech; "
                     f"(New-Object System.Speech.Synthesis.SpeechSynthesizer).Speak('{safe}')"],
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0), timeout=60)
            except Exception:
                pass


def spoken_time(s):
    m = int(s // 60)
    rest = f"{s - 60 * m:.1f}"
    return f"{m} {rest}" if m else rest


# ---------------------------------------------------------------------- app --
class Coach:
    def __init__(self, cfg, session, voice=None):
        self.cfg, self.session = cfg, session
        self.voice = voice or Voice(False)
        self.prev_focus = None
        self.busy = threading.Lock()
        self.k_yaw = None

    def on_lap(self, lap):
        best = self.session.best_lap()
        tag = "" if lap["valid"] else "  (invalid: pause/reset during lap)"
        if best and best["n"] == lap["n"] and lap["valid"]:
            log(f"\n>> Lap {lap['n']}: {fmt_time(lap['time'])}  NEW BEST{tag}")
            self.voice.say(f"Lap {lap['n']}, {spoken_time(lap['time'])}, new best")
        elif best:
            dlt = lap["time"] - best["time"]
            log(f"\n>> Lap {lap['n']}: {fmt_time(lap['time'])}  {fmt_delta(dlt)} vs best (lap {best['n']}){tag}")
            self.voice.say(f"Lap {lap['n']}, {spoken_time(lap['time'])}, "
                           f"{'plus' if dlt >= 0 else 'minus'} {abs(dlt):.1f}")
        else:
            log(f"\n>> Lap {lap['n']}: {fmt_time(lap['time'])}{tag}")
        if self.cfg["auto_review_every_lap"] and lap["valid"]:
            self.review_async(lap["n"], use_ai=True)

    def review_async(self, lap_n=None, use_ai=True, table_only=False):
        threading.Thread(target=self.review, args=(lap_n, use_ai, table_only), daemon=True).start()

    def _target(self, lap_n):
        laps = self.session.laps
        if lap_n is not None:
            lap = next((l for l in laps if l["n"] == lap_n), None)
            if not lap:
                return None, "No lap %d." % lap_n
            return lap, None
        if laps:
            return laps[-1], None
        return None, None

    def review(self, lap_n=None, use_ai=True, table_only=False):
        if not self.busy.acquire(blocking=False):
            log("A review is already running.")
            return
        try:
            lap, err = self._target(lap_n)
            if err:
                log(err)
                return
            best = self.session.best_lap()
            if lap:
                samples = self.session.lap_samples(lap)
                kind, label = "lap", f"Lap {lap['n']}"
            else:
                samples = self.session.recent_samples(180)
                kind, label = "run", "Last 3 minutes"
            summ = summarize(samples, self.cfg, self.k_yaw)
            if not summ:
                log("Not enough data to analyse yet.")
                return
            if summ["_k_yaw"] and not self.k_yaw:
                self.k_yaw = summ["_k_yaw"]
            comp = None
            if lap and best and best["n"] != lap["n"]:
                best_s = summarize(self.session.lap_samples(best), self.cfg, self.k_yaw)
                if best_s:
                    comp = compare(summ, best_s)
            head = f"\n=== {label}" + (f"  {fmt_time(lap['time'])}" if lap else "") + \
                   (f"  (best: lap {best['n']} {fmt_time(best['time'])}, delta {fmt_delta(comp['total_delta_s'])})"
                    if comp else "") + " ==="
            log(head + "\n" + corner_table(summ, comp))
            if table_only:
                return
            prompt = build_prompt(self.cfg, kind, label, summ, comp, self.prev_focus,
                                  lap["time"] if lap else None, best["time"] if best else None)
            os.makedirs(REPORTS_DIR, exist_ok=True)
            stamp = datetime.now().strftime("%Y-%m-%d_%H-%M-%S")
            if not use_ai:
                path = os.path.join(REPORTS_DIR, f"{stamp}_{label.replace(' ', '_')}_prompt.txt")
                with open(path, "w", encoding="utf-8") as fh:
                    fh.write(SYSTEM_PROMPT + "\n\n---\n\n" + prompt)
                log(f"Prompt saved: {path}\n(paste it into a Claude chat)")
                return
            log("Asking Claude...")
            text, usage = ask_claude(self.cfg, prompt)
            log("\n" + text + f"\n\n[tokens in {usage.get('input_tokens')}, out {usage.get('output_tokens')}]")
            focus = next((ln.split(":", 1)[1].strip() for ln in text.splitlines()
                          if ln.strip().upper().startswith("FOCUS:")), None)
            if focus:
                self.prev_focus = focus
                self.voice.say(focus)
            path = os.path.join(REPORTS_DIR, f"{stamp}_{label.replace(' ', '_')}.md")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(f"# {label}\n\n```\n{corner_table(summ, comp)}\n```\n\n{text}\n")
            log(f"Saved: {path}")
        except Exception as e:
            log(f"Review failed: {e}")
        finally:
            self.busy.release()


HELP = """Commands:  m      mark start/finish line (press while driving across it)
           r      AI review of the last lap        r 3   review lap 3
           p      save prompt to paste into Claude chat (no API key needed)    p 3   same for lap 3
           t      corner table only                 l     list laps     h  help     q  quit"""


def run_live(cfg):
    session = Session(cfg)
    voice = Voice(cfg["voice"])
    voice.start()
    coach = Coach(cfg, session, voice)
    try:
        rx = Receiver(cfg, session, coach.on_lap)
    except OSError as e:
        print(f"Couldn't open UDP ports {cfg['ports']}: {e}\n"
              f"Another app (SimHub, Pit House...) may be using them - change ports in the config and in BeamNG.")
        return
    rx.start()
    print(f"BeamCoach {VERSION} - listening on {cfg['listen_ip']} ports {cfg['ports']}")
    print(f"Recording to {session.path}")
    print(HELP)

    def watchdog():
        shown = None
        while not rx.stop.is_set():
            st = rx.status()
            if st != shown:
                og, ms = st
                log(f"[telemetry] OutGauge: {'OK' if og else 'no data'} | MotionSim: {'OK' if ms else 'no data'}"
                    + ("" if ms else "  (MotionSim is required)"))
                shown = st
            time.sleep(1)

    threading.Thread(target=watchdog, daemon=True).start()
    try:
        while True:
            try:
                line = input().strip().lower()
            except EOFError:
                break
            if not line:
                continue
            cmd, *rest = line.split()
            n = int(rest[0]) if rest and rest[0].isdigit() else None
            if cmd == "q":
                break
            elif cmd == "m":
                log(session.set_mark())
            elif cmd == "r":
                coach.review_async(n, use_ai=True)
            elif cmd == "p":
                coach.review_async(n, use_ai=False)
            elif cmd == "t":
                coach.review_async(n, table_only=True)
            elif cmd == "l":
                best = session.best_lap()
                if not session.laps:
                    log("No laps yet." + ("" if session.mark else " Press m while crossing your start line."))
                for l in session.laps:
                    log(f"  Lap {l['n']:>2}: {fmt_time(l['time'])}" + ("" if l["valid"] else "  invalid")
                        + ("  <- best" if best and l["n"] == best["n"] else ""))
            elif cmd == "h":
                log(HELP)
            else:
                log("Unknown command. " + HELP)
    except KeyboardInterrupt:
        pass
    rx.stop.set()
    session.close()
    print(f"Session saved: {session.path}")


def run_analyze(cfg, path, lap_n, use_ai):
    session = Session.load(cfg, path)
    coach = Coach(cfg, session)
    print(f"Loaded {len(session.samples)} samples, {len(session.laps)} laps from {path}")
    best = session.best_lap()
    for l in session.laps:
        print(f"  Lap {l['n']:>2}: {fmt_time(l['time'])}" + ("" if l["valid"] else "  invalid")
              + ("  <- best" if best and l["n"] == best["n"] else ""))
    if not session.laps:
        # whole file as one run
        summ = summarize(session.samples, cfg)
        if not summ:
            print("Not enough data.")
            return
        print(corner_table(summ))
        prompt = build_prompt(cfg, "run", "Whole session", summ)
        if use_ai:
            text, _ = ask_claude(cfg, prompt)
            print("\n" + text)
        else:
            print("\n(--no-ai) Prompt:\n" + prompt[:2000] + ("..." if len(prompt) > 2000 else ""))
        return
    coach.review(lap_n, use_ai=use_ai)


def main():
    ap = argparse.ArgumentParser(description="BeamCoach - Claude-powered driving coach for BeamNG.drive")
    sub = ap.add_subparsers(dest="cmd")
    a = sub.add_parser("analyze", help="analyse a saved session CSV")
    a.add_argument("csv")
    a.add_argument("--lap", type=int, default=None)
    a.add_argument("--no-ai", action="store_true", help="don't call Claude; save the prompt instead")
    args = ap.parse_args()
    cfg = load_config()
    if args.cmd == "analyze":
        run_analyze(cfg, args.csv, args.lap, not args.no_ai)
    else:
        run_live(cfg)


if __name__ == "__main__":
    main()
