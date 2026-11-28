"""
Installs and updates the BeamCoach Telemetry mod in BeamNG's user folder.

The mod is a small vehicle Lua extension (beamng_mod/ in this repo, bundled into the exe) that streams
detailed data - exact steering/pedal inputs, true g-forces, per-wheel slip, slip angle and suspension -
to BeamCoach on UDP port 4125. It goes into <user folder>/mods/unpacked/beamcoach_telemetry, which BeamNG
loads like any other unpacked mod. Files are only written when they differ, so BeamNG isn't disturbed.
"""

import os
import sys

import tune as tn

MOD_NAME = "beamcoach_telemetry"
HERE = os.path.dirname(os.path.abspath(__file__))
SRC_DIR = os.path.join(getattr(sys, "_MEIPASS", HERE), "beamng_mod")


def _mod_files():
    out = []
    for root, _, files in os.walk(SRC_DIR):
        for f in files:
            full = os.path.join(root, f)
            out.append((os.path.relpath(full, SRC_DIR), full))
    return out


def target_dir(cfg):
    user, how = tn.find_user_folder(cfg)
    if not user:
        return None, how
    return os.path.join(user, "mods", "unpacked", MOD_NAME), how


def install(cfg):
    """Returns a status dict: {"state": installed|updated|current|error|missing, "path":..., "message":...}."""
    files = _mod_files()
    if not files:
        return {"state": "error", "path": None, "message": "Mod files are missing from this BeamCoach build."}
    dest, how = target_dir(cfg)
    if not dest:
        return {"state": "missing", "path": None,
                "message": f"Couldn't install the BeamCoach Telemetry mod: BeamNG user folder {how}"}
    existed = os.path.isdir(dest)
    changed = 0
    try:
        for rel, src in files:
            out = os.path.join(dest, rel)
            with open(src, "rb") as fh:
                data = fh.read()
            try:
                with open(out, "rb") as fh:
                    if fh.read() == data:
                        continue
            except OSError:
                pass
            os.makedirs(os.path.dirname(out), exist_ok=True)
            with open(out, "wb") as fh:
                fh.write(data)
            changed += 1
    except OSError as e:
        return {"state": "error", "path": dest, "message": f"Couldn't write the mod: {e}"}
    if not changed:
        return {"state": "current", "path": dest, "message": "BeamCoach Telemetry mod is installed and up to date."}
    note = " Restart BeamNG (or press Ctrl+R in a car) to load it."
    if existed:
        return {"state": "updated", "path": dest, "message": "BeamCoach Telemetry mod updated." + note}
    return {"state": "installed", "path": dest, "message": "BeamCoach Telemetry mod installed." + note}
