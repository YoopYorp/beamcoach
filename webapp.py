#!/usr/bin/env python3
"""
BeamCoach web app: the telemetry recorder plus a browser dashboard.

    python webapp.py                 # then open http://localhost:8790
    BEAMCOACH_DATA=/data python webapp.py

Runs the same UDP receiver and analysis as beamcoach.py, and serves:
  - Live:     lap clock, live delta to best, inputs, track map, laps, coach output
  - Sessions: every recorded session, lap analysis (map, corner table, delta chart), AI reviews
  - Tune:     reads your saved BeamNG configs (.pc), tracks tune changes per lap, setup advice from Claude
  - Settings: API key, model, driver context, BeamNG folders
Standard library only. Listens on this PC only (127.0.0.1).
"""

import bisect
import glob
import json
import math
import os
import queue
import re
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

import beamcoach as bc
import modinstall
import tune as tn

# packaged exe: files are unpacked to sys._MEIPASS
WEB_DIR = os.path.join(getattr(sys, "_MEIPASS", bc.HERE), "web")
HTTP_PORT = int(os.environ.get("BEAMCOACH_HTTP_PORT", "8790"))
HTTP_HOST = os.environ.get("BEAMCOACH_HOST", "127.0.0.1")
TUNE_CACHE = os.path.join(bc.DATA_DIR, "tune_cache")
CONTENT_TYPES = {".html": "text/html; charset=utf-8", ".css": "text/css; charset=utf-8",
                 ".js": "application/javascript; charset=utf-8", ".svg": "image/svg+xml",
                 ".png": "image/png", ".ico": "image/x-icon", ".webmanifest": "application/manifest+json"}
SESSION_ID = re.compile(r"^[0-9]{4}-[0-9]{2}-[0-9]{2}_[0-9]{2}-[0-9]{2}-[0-9]{2}(-[0-9]+)?$")
EDITABLE = {"model", "max_tokens", "models", "auto_review_every_lap", "start_line_width_m", "min_lap_time_s",
            "corner_lat_g", "anthropic_api_key", "driver", "beamng_user_folder", "beamng_install_folder"}


def session_path(sid):
    if not SESSION_ID.match(sid or ""):
        raise KeyError("bad session id")
    return os.path.join(bc.SESSIONS_DIR, sid + ".csv")


def sid_of(path):
    return os.path.basename(path)[:-4]


def profile(samples):
    """Cumulative distance/time arrays for live delta."""
    d, t = [0.0], [0.0]
    for i in range(1, len(samples)):
        a, b = samples[i - 1], samples[i]
        step = math.hypot(b.x - a.x, b.y - a.y)
        d.append(d[-1] + (step if step < 50 else 0.0))
        t.append(b.t - samples[0].t)
    return d, t


def downsample_path(samples, step_m=4.0):
    out, last = [], None
    for s in samples:
        if last is None or math.hypot(s.x - last.x, s.y - last.y) >= step_m:
            out.append([round(s.x, 1), round(s.y, 1), round(s.speed * 3.6), round(s.throttle, 2),
                        round(s.brake, 2)])
            last = s
    return out


class App:
    def __init__(self):
        self.updater = None             # set by the packaged app (beamcoach_app.py)
        self.on_quit = None
        self.on_restart = None
        self.cfg = bc.load_config()
        self.lock = threading.RLock()
        self.clients = []
        self.focus = {}                 # session id -> last FOCUS line
        self.reviewing = set()
        self.cache = {}                 # loaded past sessions: sid -> (mtime, Session)
        self.session = bc.Session(self.cfg)
        self.rx = bc.Receiver(self.cfg, self.session, self.on_lap)
        self._best_key = None
        self._best_prof = None
        self._live_lap_key = None
        self._live_dist = 0.0
        self._live_idx = 0
        self.mod_status = {"state": "pending", "message": "Checking the BeamCoach Telemetry mod..."}
        threading.Thread(target=self.install_mod, daemon=True).start()

    def install_mod(self):
        try:
            self.mod_status = modinstall.install(self.cfg)
        except Exception as e:          # never stop the app over the optional mod
            self.mod_status = {"state": "error", "message": f"Mod install failed: {e}"}
        bc.log(f"[mod] {self.mod_status.get('message')}")
        try:
            self.mod_status["server_zip"] = modinstall.build_server_zip(
                os.path.join(bc.DATA_DIR, "beamcoach_telemetry.zip"))
        except Exception as e:
            bc.log(f"[mod] couldn't build the server zip: {e}")

    def mod_info(self):
        info = dict(self.mod_status)
        if self.rx.ext_status():
            info["live"] = True
            info["message"] = "BeamCoach Telemetry mod is sending detailed data."
            return info
        try:
            if modinstall.beammp_blocking(self.cfg):
                info["blocked"] = True
                info["message"] = ("BeamMP switched the BeamCoach Telemetry mod off because it isn't on this server's "
                                   "mod list. Drive in single player for detailed data, or add "
                                   "beamcoach_telemetry.zip (in the data folder) to your own server's "
                                   "Resources/Client folder.")
        except Exception:
            pass
        return info

    # ----------------------------------------------------------- events --
    def subscribe(self):
        q = queue.Queue(maxsize=200)
        with self.lock:
            self.clients.append(q)
        return q

    def unsubscribe(self, q):
        with self.lock:
            if q in self.clients:
                self.clients.remove(q)

    def broadcast(self, kind, data):
        msg = f"event: {kind}\ndata: {json.dumps(data, separators=(',', ':'))}\n\n"
        with self.lock:
            for q in list(self.clients):
                try:
                    q.put_nowait(msg)
                except queue.Full:
                    pass

    # ------------------------------------------------------------ live ---
    @property
    def sid(self):
        return sid_of(self.session.path)

    def lap_view(self, sess):
        best = sess.best_lap()
        out = []
        for l in sess.laps:
            out.append({"n": l["n"], "time": round(l["time"], 3), "valid": l["valid"],
                        "best": bool(best and l["n"] == best["n"]),
                        "delta": round(l["time"] - best["time"], 3) if best else None})
        return out

    def on_lap(self, lap):
        best = self.session.best_lap()
        self.broadcast("lap", {"session": self.sid, "lap": {"n": lap["n"], "time": round(lap["time"], 3),
                                                             "valid": lap["valid"]},
                               "best_n": best["n"] if best else None,
                               "delta": round(lap["time"] - best["time"], 3) if best else None,
                               "laps": self.lap_view(self.session)})
        try:
            self.refresh_tune(self.sid, auto=True)
        except Exception as e:
            bc.log(f"[tune] {e}")
        if self.cfg.get("auto_review_every_lap") and lap["valid"]:
            self.start_review(self.sid, lap["n"], role="auto")

    def live_loop(self):
        while True:
            time.sleep(0.1)
            try:
                snap = self.snapshot()
                if snap:
                    self.broadcast("live", snap)
            except Exception as e:      # never let the live loop die
                bc.log(f"[live] {e}")

    def snapshot(self):
        sess = self.session
        og, ms = self.rx.status()
        ext = self.rx.ext_status()
        now = time.monotonic()
        if not ext and now - getattr(self, "_blk_t", -1e9) > 10:      # check BeamNG's log at most every 10 s
            self._blk_t = now
            try:
                self._blk = modinstall.beammp_blocking(self.cfg)
            except Exception:
                self._blk = False
        blocked = bool(not ext and getattr(self, "_blk", False))
        with sess.lock:
            if not sess.samples:
                return {"og": og, "ms": ms, "ext": ext, "ext_blocked": blocked}
            s = sess.samples[-1]
            n = len(sess.samples)
            lap_start = sess.lap_start
            best = sess.best_lap()
            lap_n = len(sess.laps) + 1
        snap = {"og": og, "ms": ms, "ext": ext, "ext_blocked": blocked, "spd": round(s.speed * 3.6, 1), "gear": s.gear, "rpm": round(s.rpm),
                "thr": round(s.throttle, 2), "brk": round(s.brake, 2), "abs": s.abs, "tc": s.tc,
                "x": round(s.x, 1), "y": round(s.y, 1), "marked": sess.mark is not None}
        if lap_start is None:
            return snap
        # distance into the current lap
        key = (id(sess), lap_start[0])
        if key != self._live_lap_key:
            self._live_lap_key, self._live_dist, self._live_idx = key, 0.0, lap_start[0]
        with sess.lock:
            for i in range(self._live_idx + 1, n):
                a, b = sess.samples[i - 1], sess.samples[i]
                step = math.hypot(b.x - a.x, b.y - a.y)
                self._live_dist += step if step < 50 else 0.0
            self._live_idx = n - 1
        lap_t = s.t - lap_start[1]
        snap.update({"lap": lap_n, "lap_t": round(lap_t, 2), "lap_dist": round(self._live_dist)})
        if best:
            bkey = (id(sess), best["n"])
            if bkey != self._best_key:
                self._best_key = bkey
                self._best_prof = profile(sess.lap_samples(best))
            bd, bt = self._best_prof
            if 0 < self._live_dist < bd[-1]:
                i = bisect.bisect_left(bd, self._live_dist)
                i = min(max(i, 1), len(bd) - 1)
                f = (self._live_dist - bd[i - 1]) / ((bd[i] - bd[i - 1]) or 1)
                snap["delta"] = round(lap_t - (bt[i - 1] + f * (bt[i] - bt[i - 1])), 2)
            snap["best_t"] = round(best["time"], 3)
        if sess.laps:
            snap["last_t"] = round(sess.laps[-1]["time"], 3)
        return snap

    # -------------------------------------------------------- sessions ---
    def get_session(self, sid):
        if sid == self.sid:
            return self.session
        path = session_path(sid)
        if not os.path.exists(path):
            raise KeyError(sid)
        mtime = os.path.getmtime(path)
        with self.lock:
            hit = self.cache.get(sid)
            if hit and hit[0] == mtime:
                return hit[1]
            sess = bc.Session.load(self.cfg, path)
            self.cache = {sid: (mtime, sess)}      # keep one past session in memory
            return sess

    def list_sessions(self):
        out = []
        for path in sorted(glob.glob(os.path.join(bc.SESSIONS_DIR, "*.csv")), reverse=True):
            sid = sid_of(path)
            meta = {}
            mp = path[:-4] + ".json"
            if os.path.exists(mp):
                try:
                    with open(mp, encoding="utf-8") as fh:
                        meta = json.load(fh)
                except ValueError:
                    pass
            laps = meta.get("laps", [])
            valid = [l["time"] for l in laps if l.get("valid")]
            out.append({"id": sid, "label": meta.get("label", ""), "laps": len(laps),
                        "best": round(min(valid), 3) if valid else None,
                        "size_kb": round(os.path.getsize(path) / 1024), "live": sid == self.sid})
        return out

    def new_session(self):
        with self.lock:
            old = self.session
            self.session = bc.Session(self.cfg)
            self.rx.session = self.session
            old.close()
            if old.tunes:                       # same car is most likely still on track
                last = old.tunes[-1]
                try:
                    snap = tn.snapshot(self.cfg, last["model"], last["name"], TUNE_CACHE)
                except Exception:
                    snap = dict(last)
                snap["from_lap"] = 1
                self.session.tunes = [snap]
                self.session.save_meta()
            # drop tiny sessions recorded with no driving
            if old.path and len(old.samples) < 50:
                for ext in (".csv", ".json"):
                    try:
                        os.remove(old.path[:-4] + ext)
                    except OSError:
                        pass
        self.broadcast("session", {"session": self.sid})
        return self.sid

    def set_label(self, sid, label):
        sess = self.get_session(sid)
        sess.label = str(label)[:80]
        if sess is not self.session:
            sess.path = session_path(sid)
        sess.save_meta()

    def delete_session(self, sid):
        if sid == self.sid:
            raise ValueError("Can't delete the session that's recording. Start a new session first.")
        session_path(sid)
        for p in glob.glob(os.path.join(bc.SESSIONS_DIR, sid + ".*")) + \
                glob.glob(os.path.join(bc.REPORTS_DIR, sid + "__*")):
            os.remove(p)
        self.cache.pop(sid, None)

    # -------------------------------------------------------- analysis ---
    def analyse(self, sid, lap_n):
        sess = self.get_session(sid)
        lap = next((l for l in sess.laps if l["n"] == lap_n), None)
        if not lap:
            raise KeyError(f"lap {lap_n}")
        samples = sess.lap_samples(lap)
        summ = bc.summarize(samples, self.cfg)
        if not summ:
            raise ValueError("Not enough data in that lap.")
        best = sess.best_lap()
        comp = best_s = None
        if best and best["n"] != lap_n:
            best_s = bc.summarize(sess.lap_samples(best), self.cfg, summ["_k_yaw"])
            if best_s:
                comp = bc.compare(summ, best_s)
        d = summ["_d"]
        corners = []
        for c in summ["corners"]:
            zs, i0, apex, ex, bs = c["_idx"]
            cc = bc.strip_private(c)
            cc["xy_turnin"] = [round(samples[i0].x, 1), round(samples[i0].y, 1)]
            cc["xy_apex"] = [round(samples[apex].x, 1), round(samples[apex].y, 1)]
            cc["span_m"] = [round(d["dist"][zs]), round(d["dist"][ex])]
            corners.append(cc)
        delta_curve = None
        if comp:
            db = best_s["_d"]
            total = d["dist"][-1] or 1
            delta_curve = []
            for k in range(301):
                f = k / 300
                delta_curve.append([round(f * total), round(bc._time_at_frac(d, f) - bc._time_at_frac(db, f), 3)])
        return {
            "session": sid, "lap": {"n": lap["n"], "time": round(lap["time"], 3), "valid": lap["valid"]},
            "best": {"n": best["n"], "time": round(best["time"], 3)} if best else None,
            "stats": summ["stats"], "corners": corners, "comparison": comp,
            "path": downsample_path(samples),
            "best_path": downsample_path(sess.lap_samples(best)) if best and best["n"] != lap_n else None,
            "delta_curve": delta_curve, "reviews": self.reviews_for(sid, f"lap{lap_n}"),
            "reviewing": (sid, lap_n, "lap") in self.reviewing,
            "tune": self.tune_label(sess, lap_n),
        }

    def live_paths(self):
        sess = self.session
        with sess.lock:
            lap_start = sess.lap_start
            cur = sess.samples[lap_start[0]:] if lap_start else sess.samples[-3000:]
        best = sess.best_lap()
        return {"session": self.sid, "current": downsample_path(cur, 3.0),
                "best": downsample_path(sess.lap_samples(best)) if best else None,
                "mark": sess.mark, "laps": self.lap_view(sess), "label": sess.label,
                "focus": self.focus.get(self.sid),
                "tune": ({"name": sess.tunes[-1]["name"], "model": sess.tunes[-1]["model"],
                          "version": len(sess.tunes)} if sess.tunes else None)}

    # --------------------------------------------------------- reviews ---
    def reviews_for(self, sid, tag):
        out = []
        for p in sorted(glob.glob(os.path.join(bc.REPORTS_DIR, f"{sid}__{tag}__*.json")), reverse=True):
            try:
                with open(p, encoding="utf-8") as fh:
                    out.append(json.load(fh))
            except ValueError:
                pass
        return out

    def build(self, sid, lap_n):
        sess = self.get_session(sid)
        best = sess.best_lap()
        if lap_n:
            lap = next((l for l in sess.laps if l["n"] == lap_n), None)
            if not lap:
                raise KeyError(f"lap {lap_n}")
            samples, kind, label = sess.lap_samples(lap), "lap", f"Lap {lap_n}"
        else:
            if sess is not self.session:
                samples = sess.samples
            else:
                samples = sess.recent_samples(180)
            lap, kind, label = None, "run", "Recent driving"
        summ = bc.summarize(samples, self.cfg)
        if not summ:
            raise ValueError("Not enough driving to analyse yet.")
        comp = None
        if lap and best and best["n"] != lap["n"]:
            bs = bc.summarize(sess.lap_samples(best), self.cfg, summ["_k_yaw"])
            comp = bc.compare(summ, bs) if bs else None
        tune_ctx = None
        _, snap = sess.tune_for_lap(lap["n"] if lap else 10 ** 6)
        if snap:
            tune_ctx = tn.compact(snap, only_changed=True)
        return bc.build_prompt(self.cfg, kind, label, summ, comp, self.focus.get(sid),
                               lap["time"] if lap else None, best["time"] if best else None, tune_ctx)

    def model_for(self, role):
        """Which model and reply length a job uses. role: lap | tune | auto."""
        models = self.cfg.get("models") or {}
        tokens = self.cfg.get("max_tokens_by_task") or {}
        efforts = self.cfg.get("effort_by_task") or {}
        model = models.get(role) or models.get("lap") or self.cfg["model"]
        return model, int(tokens.get(role) or self.cfg.get("max_tokens") or 8000), efforts.get(role)

    def start_review(self, sid, lap_n, kind=None, role=None):
        kind = kind or ("lap" if lap_n else "run")
        role = role or ("tune" if kind == "tune" else "lap")
        key = (sid, lap_n, kind)
        with self.lock:
            if key in self.reviewing:
                return False
            self.reviewing.add(key)
        model, _, _ = self.model_for(role)
        self.broadcast("review", {"session": sid, "lap": lap_n, "kind": kind, "state": "running", "model": model})
        threading.Thread(target=self._review, args=(sid, lap_n, kind, role), daemon=True).start()
        return True

    def prompt_for(self, sid, lap_n, kind):
        if kind == "tune":
            return tn.SETUP_PROMPT, self.build_tune(sid)
        return bc.SYSTEM_PROMPT, self.build(sid, lap_n)

    def _review(self, sid, lap_n, kind, role):
        try:
            system, prompt = self.prompt_for(sid, lap_n, kind)
            model, max_tokens, effort = self.model_for(role)
            text, usage = bc.ask_claude(self.cfg, prompt, system, model, max_tokens, effort)
            focus = next((ln.split(":", 1)[1].strip() for ln in text.splitlines()
                          if ln.strip().upper().startswith("FOCUS:")), None)
            if focus:
                self.focus[sid] = focus
            rec = {"session": sid, "lap": lap_n, "kind": kind, "auto": role == "auto",
                   "created": datetime.now().isoformat(timespec="seconds"),
                   "model": model, "text": text, "focus": focus, "usage": usage}
            os.makedirs(bc.REPORTS_DIR, exist_ok=True)
            tag = "tune" if kind == "tune" else (f"lap{lap_n}" if lap_n else "run")
            with open(os.path.join(bc.REPORTS_DIR, f"{sid}__{tag}__{datetime.now():%H-%M-%S}.json"),
                      "w", encoding="utf-8") as fh:
                json.dump(rec, fh, indent=1)
            self.broadcast("review", {**rec, "state": "done"})
        except Exception as e:
            self.broadcast("review", {"session": sid, "lap": lap_n, "kind": kind, "state": "error", "error": str(e)})
        finally:
            with self.lock:
                self.reviewing.discard((sid, lap_n, kind))

    # ------------------------------------------------------------ tunes ---
    def _tune_laps(self, sess, i, valid_only=True):
        start = sess.tunes[i].get("from_lap", 1)
        end = sess.tunes[i + 1]["from_lap"] - 1 if i + 1 < len(sess.tunes) else 10 ** 9
        return [l for l in sess.laps if start <= l["n"] <= end and (l["valid"] or not valid_only)]

    def tune_label(self, sess, lap_n):
        i, snap = sess.tune_for_lap(lap_n)
        if snap is None:
            return None
        return {"version": i + 1, "versions": len(sess.tunes), "name": snap["name"], "model": snap["model"]}

    def attach_tune(self, sid, model, name):
        sess = self.get_session(sid)
        snap = tn.snapshot(self.cfg, model, name, TUNE_CACHE)
        if sess is self.session:
            snap["from_lap"] = len(sess.laps) + 1
            if sess.tunes and sess.tunes[-1]["from_lap"] == snap["from_lap"]:
                sess.tunes[-1] = snap          # no laps driven on the previous one: replace it
            else:
                sess.tunes.append(snap)
        else:
            snap["from_lap"] = 1
            snap["attached_after"] = True
            sess.tunes = [snap]
            sess.path = session_path(sid)
        sess.save_meta()
        self.broadcast("tune", {"session": sid, "message": f"Tune {name} attached from lap {snap['from_lap']}."})
        return snap

    def refresh_tune(self, sid, auto=False):
        """Re-read the attached .pc. A changed setup becomes a new version from the next lap."""
        sess = self.get_session(sid)
        if not sess.tunes or sess is not self.session:
            return None
        cur = sess.tunes[-1]
        try:
            path = tn.pc_path(self.cfg, cur["model"], cur["name"])
        except (KeyError, ValueError):
            return None
        if auto and abs(os.path.getmtime(path) - cur.get("mtime", 0)) < 0.001:
            return None
        snap = tn.snapshot(self.cfg, cur["model"], cur["name"], TUNE_CACHE)
        if tn.same_setup(cur, snap):
            cur["mtime"] = snap["mtime"]
            cur["saved"] = snap["saved"]
            sess.save_meta()
            return None
        snap["from_lap"] = len(sess.laps) + 1
        if cur["from_lap"] == snap["from_lap"]:
            sess.tunes[-1] = snap
        else:
            sess.tunes.append(snap)
        sess.save_meta()
        changes = tn.diff(cur, snap)
        self.broadcast("tune", {"session": sid, "changed": True, "from_lap": snap["from_lap"],
                                "changes": changes,
                                "message": f"Tune change detected ({len(changes)} settings). "
                                           f"Laps from {snap['from_lap']} use the new setup."})
        return snap

    def tune_view(self, sid):
        sess = self.get_session(sid)
        versions = []
        for i, t in enumerate(sess.tunes):
            laps = self._tune_laps(sess, i, valid_only=False)
            valid = [l for l in laps if l["valid"]]
            best = min(valid, key=lambda l: l["time"]) if valid else None
            versions.append({**t, "version": i + 1, "laps": [l["n"] for l in laps],
                             "best": {"n": best["n"], "time": round(best["time"], 3)} if best else None,
                             "changes": tn.diff(sess.tunes[i - 1], t) if i else []})
        file_changed = False
        if sess is self.session and sess.tunes:
            try:
                p = tn.pc_path(self.cfg, sess.tunes[-1]["model"], sess.tunes[-1]["name"])
                file_changed = abs(os.path.getmtime(p) - sess.tunes[-1].get("mtime", 0)) > 0.001
            except (KeyError, ValueError):
                pass
        return {"session": sid, "live": sess is self.session, "label": sess.label, "versions": versions,
                "advice": self.reviews_for(sid, "tune"), "file_changed": file_changed,
                "reviewing": (sid, None, "tune") in self.reviewing}

    def _lap_brief(self, summ, lap):
        cs = summ["corners"]
        tot = lambda k: round(sum((c.get(k) or 0) for c in cs), 2)
        st = summ["stats"]
        return {"lap": lap["n"], "time_s": round(lap["time"], 3), "oversteer_entry": tot("oversteer_entry"),
                "oversteer_exit": tot("oversteer_exit"), "abs_s": st["abs_active_s"], "tc_s": st["tc_active_s"],
                "exit_lifts": tot("lifts_on_exit"), "coast_s": tot("coast_s"), "peak_lat_g": st["peak_lat_g"],
                "top_speed_kmh": st["top_speed_kmh"], "near_rev_limit_s": st["near_rev_limit_s"]}

    def _tune_results(self, sess, i):
        laps = self._tune_laps(sess, i)[-10:]
        briefs, best, best_summ = [], None, None
        k = None
        for l in laps:
            summ = bc.summarize(sess.lap_samples(l), self.cfg, k)
            if not summ:
                continue
            k = k or summ["_k_yaw"]
            briefs.append(self._lap_brief(summ, l))
            if best is None or l["time"] < best["time"]:
                best, best_summ = l, summ
        return briefs, best, best_summ

    def build_tune(self, sid):
        sess = self.get_session(sid)
        if not sess.tunes:
            raise ValueError("Attach a tune first: pick your saved config on the Tune page.")
        i = len(sess.tunes) - 1
        cur = sess.tunes[i]
        briefs, best, best_summ = self._tune_results(sess, i)
        payload = {"driver_context": self.cfg["driver"], "current_tune": tn.compact(cur)}
        if best_summ:
            payload["laps_on_this_tune"] = briefs
            payload["best_lap_on_this_tune"] = {"lap": best["n"], "time_s": round(best["time"], 3),
                                                "stats": best_summ["stats"],
                                                "corners": bc.strip_private(best_summ["corners"])}
        else:
            samples = sess.recent_samples(180) if sess is self.session else sess.samples
            summ = bc.summarize(samples, self.cfg)
            if not summ:
                raise ValueError("Drive some laps on this tune first, then ask for setup advice.")
            payload["recent_driving_no_timed_laps"] = {"stats": summ["stats"],
                                                       "corners": bc.strip_private(summ["corners"])}
        if i > 0:
            pb, pbest, _ = self._tune_results(sess, i - 1)
            payload["previous_tune"] = {"changes_made_since": tn.diff(sess.tunes[i - 1], cur),
                                        "laps": pb, "best_time_s": round(pbest["time"], 3) if pbest else None}
        if self.focus.get(sid):
            payload["previous_focus"] = self.focus[sid]
        if cur.get("meta_warning"):
            payload["note"] = cur["meta_warning"]
        return "Set up my car for how I'm driving it.\n\n" + json.dumps(payload, separators=(",", ":"))

    # ---------------------------------------------------------- config ---
    def app_info(self):
        up = self.updater.status() if self.updater else {"current": bc.VERSION, "state": "disabled",
                                                          "packaged": False}
        return {"version": bc.VERSION, "data_dir": bc.DATA_DIR, "update": up, "mod": self.mod_info(),
                "can_quit": bool(self.on_quit), "can_restart": bool(self.on_restart)}

    def shutdown(self):
        try:
            self.rx.close()
        finally:
            self.session.close()

    def public_config(self):
        c = {k: v for k, v in self.cfg.items() if k != "anthropic_api_key"}
        c["has_api_key"] = bool(os.environ.get("ANTHROPIC_API_KEY") or self.cfg.get("anthropic_api_key"))
        c["api_key_from_env"] = bool(os.environ.get("ANTHROPIC_API_KEY"))
        user, how = tn.find_user_folder(self.cfg)
        c["detected_user_folder"] = user
        c["detected_user_how"] = how
        c["detected_install"] = tn.find_install(self.cfg)
        return c

    def update_config(self, new):
        with self.lock:
            cur = self.cfg
            self.cfg = json.loads(json.dumps(cur))      # edit a copy: all-or-nothing
            try:
                self._apply_config(new)
            except Exception:
                self.cfg = cur
                raise
            cur.clear()
            cur.update(self.cfg)                         # keep the shared dict object
            self.cfg = cur
            with open(bc.CONFIG_PATH, "w", encoding="utf-8") as fh:
                json.dump(self.cfg, fh, indent=2)
        return self.public_config()

    def _apply_config(self, new):
        for k, v in new.items():
            if k not in EDITABLE:
                continue
            if k == "driver" and isinstance(v, dict):
                self.cfg["driver"].update({dk: str(dv)[:200] for dk, dv in v.items()})
            elif k == "anthropic_api_key":
                if v:                       # empty = keep existing
                    self.cfg[k] = str(v).strip()
            elif k in ("max_tokens",):
                self.cfg[k] = int(v)
            elif k == "models" and isinstance(v, dict):
                self.cfg.setdefault("models", {}).update(
                    {role: str(m).strip() for role, m in v.items() if role in ("lap", "tune", "auto") and str(m).strip()})
            elif k in ("start_line_width_m", "min_lap_time_s", "corner_lat_g"):
                lo, hi = {"start_line_width_m": (5, 200), "min_lap_time_s": (1, 3600),
                          "corner_lat_g": (0.1, 2.0)}[k]
                try:
                    self.cfg[k] = min(hi, max(lo, float(v)))
                except (TypeError, ValueError):
                    raise ValueError(f"{k.replace('_', ' ')} must be a number")
            elif k == "auto_review_every_lap":
                self.cfg[k] = bool(v)
            else:
                self.cfg[k] = str(v)


APP = None


class Handler(BaseHTTPRequestHandler):
    server_version = "BeamCoach/" + bc.VERSION

    def log_message(self, fmt, *args):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj, separators=(",", ":")).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        return json.loads(self.rfile.read(n).decode("utf-8"))

    def route(self, method):
        u = urlparse(self.path)
        parts = [p for p in u.path.split("/") if p]
        qs = parse_qs(u.query)
        try:
            if not parts or parts[0] != "api":
                return self.static(u.path) if method == "GET" else self.send_json({"error": "not found"}, 404)
            p = parts[1:]
            if method == "GET":
                if p == ["events"]:
                    return self.events()
                if p == ["state"]:
                    return self.send_json({**APP.live_paths(), "config": APP.public_config(),
                                           "version": bc.VERSION})
                if p == ["sessions"]:
                    return self.send_json(APP.list_sessions())
                if len(p) == 2 and p[0] == "sessions":
                    s = APP.get_session(p[1])
                    return self.send_json({"id": p[1], "label": s.label, "laps": APP.lap_view(s),
                                           "live": p[1] == APP.sid,
                                           "run_reviews": APP.reviews_for(p[1], "run")})
                if len(p) == 4 and p[0] == "sessions" and p[2] == "laps":
                    return self.send_json(APP.analyse(p[1], int(p[3])))
                if p == ["prompt"]:
                    sid = qs.get("session", [APP.sid])[0]
                    lap = qs.get("lap", [None])[0]
                    kind = qs.get("kind", [None])[0]
                    system, text = APP.prompt_for(sid, int(lap) if lap else None, kind)
                    return self.send_json({"prompt": system + "\n\n---\n\n" + text})
                if p == ["tune", "configs"]:
                    return self.send_json(tn.list_configs(APP.cfg))
                if len(p) == 2 and p[0] == "tune":
                    return self.send_json(APP.tune_view(p[1]))
                if p == ["config"]:
                    return self.send_json(APP.public_config())
                if p == ["app"]:
                    return self.send_json(APP.app_info())
            if method == "POST":
                b = self.body()
                if p == ["app", "check"]:
                    if not APP.updater:
                        return self.send_json(APP.app_info())
                    APP.updater.check()
                    return self.send_json(APP.app_info())
                if p == ["app", "restart"]:
                    if not APP.on_restart:
                        raise ValueError("Restarting only works in the packaged app.")
                    self.send_json({"ok": True})
                    threading.Timer(0.3, APP.on_restart).start()
                    return None
                if p == ["quit"]:
                    if not APP.on_quit:
                        raise ValueError("Close the console window to quit when running from source.")
                    self.send_json({"ok": True})
                    threading.Timer(0.3, APP.on_quit).start()
                    return None
                if p == ["mark"]:
                    msg = APP.session.set_mark()
                    APP.broadcast("mark", {"mark": APP.session.mark, "message": msg})
                    return self.send_json({"message": msg, "ok": APP.session.mark is not None})
                if p == ["new-session"]:
                    return self.send_json({"session": APP.new_session()})
                if p == ["review"]:
                    lap = b.get("lap")
                    started = APP.start_review(b.get("session") or APP.sid, int(lap) if lap else None,
                                               b.get("kind"))
                    return self.send_json({"started": started})
                if p == ["tune", "attach"]:
                    snap = APP.attach_tune(b.get("session") or APP.sid, b.get("model"), b.get("name"))
                    return self.send_json({"ok": True, "from_lap": snap["from_lap"]})
                if p == ["tune", "refresh"]:
                    snap = APP.refresh_tune(b.get("session") or APP.sid)
                    return self.send_json({"changed": bool(snap)})
                if p == ["config"]:
                    return self.send_json(APP.update_config(b))
                if len(p) == 2 and p[0] == "sessions":
                    APP.set_label(p[1], b.get("label", ""))
                    return self.send_json({"ok": True})
            if method == "DELETE" and len(p) == 2 and p[0] == "sessions":
                APP.delete_session(p[1])
                return self.send_json({"ok": True})
            return self.send_json({"error": "not found"}, 404)
        except KeyError as e:
            return self.send_json({"error": f"Not found: {e}"}, 404)
        except (ValueError, RuntimeError) as e:
            return self.send_json({"error": str(e)}, 400)
        except (BrokenPipeError, ConnectionResetError):
            return None
        except Exception as e:
            bc.log(f"[http] {method} {self.path}: {e!r}")
            return self.send_json({"error": "Server error: " + str(e)}, 500)

    def do_GET(self):
        self.route("GET")

    def do_POST(self):
        self.route("POST")

    def do_DELETE(self):
        self.route("DELETE")

    def static(self, path):
        rel = "index.html" if path in ("", "/") else path.lstrip("/")
        full = os.path.realpath(os.path.join(WEB_DIR, rel))
        if not full.startswith(os.path.realpath(WEB_DIR)) or not os.path.isfile(full):
            full = os.path.join(WEB_DIR, "index.html")      # single-page app fallback
        with open(full, "rb") as fh:
            data = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", CONTENT_TYPES.get(os.path.splitext(full)[1], "application/octet-stream"))
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        self.wfile.write(data)

    def events(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        q = APP.subscribe()
        try:
            self.wfile.write(b"retry: 2000\n\n")
            self.wfile.flush()
            while True:
                try:
                    msg = q.get(timeout=15)
                except queue.Empty:
                    msg = ": ping\n\n"
                self.wfile.write(msg.encode("utf-8"))
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, OSError):
            pass
        finally:
            APP.unsubscribe(q)


def bind_http(port=None, retries=0):
    """Bind the dashboard port first: if another BeamCoach already has it, we must not start
    a second telemetry receiver (Windows would let two programs share the UDP ports)."""
    for attempt in range(retries + 1):
        try:
            srv = ThreadingHTTPServer((HTTP_HOST, port or HTTP_PORT), Handler)
            srv.daemon_threads = True
            return srv
        except OSError:
            if attempt == retries:
                raise
            time.sleep(0.5)


def start_app():
    global APP
    APP = App()
    APP.rx.start()
    threading.Thread(target=APP.live_loop, daemon=True).start()
    return APP


def main():
    srv = bind_http()
    start_app()
    print(f"BeamCoach {bc.VERSION} web app")
    print(f"  Telemetry: UDP {APP.cfg['listen_ip']} ports {APP.cfg['ports']} + {APP.cfg.get('ext_port')} (BeamCoach mod)")
    print(f"  Dashboard: http://localhost:{HTTP_PORT}")
    print(f"  Data:      {bc.DATA_DIR}")
    user, how = tn.find_user_folder(APP.cfg)
    print(f"  BeamNG:    configs {user or '-'} ({how}); game files {tn.find_install(APP.cfg) or 'not found'}")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        APP.shutdown()


if __name__ == "__main__":
    main()
