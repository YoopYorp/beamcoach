"""
Reads BeamNG vehicle tunes (saved .pc configs) and turns them into something a coach can reason about.

Where things live (Windows):
  User folder (saved configs):  %LOCALAPPDATA%\\BeamNG\\BeamNG.drive\\current\\vehicles\\<model>\\<config>.pc   (v0.37+)
                                %LOCALAPPDATA%\\BeamNG.drive\\<version>\\vehicles\\...                         (older)
  Game folder (variable info):  <Steam library>\\steamapps\\common\\BeamNG.drive\\content\\vehicles\\<model>.zip
                                                                                    ...\\content\\vehicles\\common.zip

A .pc file is JSON with "model", "parts" (slot -> part) and "vars" ($name -> value).
Variable titles, units, ranges and defaults come from the "variables" sections of the vehicle's jbeam files.
"""

import glob
import json
import os
import re
import zipfile
from datetime import datetime

SAFE_NAME = re.compile(r"^[^/\\:*?\"<>|]+$")

RELEVANT_SLOT_WORDS = (
    "tire", "tyre", "wheel", "brake", "pad", "abs", "esc", "tcs", "traction", "stability",
    "suspension", "spring", "coilover", "damper", "shock", "strut", "swaybar", "sway_bar", "arb",
    "diff", "lsd", "transmission", "gearbox", "trans", "finaldrive", "final_drive", "transfer",
    "engine", "intake", "turbo", "supercharger", "exhaust", "ecu", "nitrous", "radiator",
    "wing", "spoiler", "splitter", "diffuser", "aero", "lip", "ballast", "weight", "hub", "steering",
)


# ------------------------------------------------------------- locations --
def _localappdata():
    return os.environ.get("LOCALAPPDATA") or os.path.expanduser("~/AppData/Local")


def _version_key(name):
    try:
        return tuple(int(p) for p in name.split("."))
    except ValueError:
        return (-1,)


def _expand_user_root(path):
    """A user path may be the folder itself, or a parent holding 'current' / version folders."""
    if not path or not os.path.isdir(path):
        return None
    if os.path.isdir(os.path.join(path, "vehicles")):
        return path
    cur = os.path.join(path, "current")
    if os.path.isdir(os.path.join(cur, "vehicles")):
        return cur
    versions = [d for d in os.listdir(path) if re.match(r"^\d+\.\d+", d)
                and os.path.isdir(os.path.join(path, d, "vehicles"))]
    if versions:
        return os.path.join(path, max(versions, key=_version_key))
    return None


def find_user_folder(cfg):
    """Returns (path or None, how it was found)."""
    override = (cfg.get("beamng_user_folder") or "").strip()
    if override:
        p = _expand_user_root(override)
        return (p, "from Settings") if p else (None, f"Settings path has no vehicles folder: {override}")
    lad = _localappdata()
    # 1. the launcher's ini can hold a custom user folder
    ini = os.path.join(lad, "BeamNG", "BeamNG.drive.ini")
    if os.path.isfile(ini):
        try:
            with open(ini, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if "=" in line:
                        val = line.split("=", 1)[1].strip().strip('"')
                        p = _expand_user_root(val)
                        if p:
                            return p, "from BeamNG.drive.ini"
        except OSError:
            pass
    # 2. registry override set by the launcher
    try:
        import winreg  # noqa: PLC0415 (Windows only)
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"SOFTWARE\BeamNG\BeamNG.drive") as k:
            val, _ = winreg.QueryValueEx(k, "userpath_override")
            p = _expand_user_root(val)
            if p:
                return p, "from the registry"
    except (ImportError, OSError):
        pass
    # 3. defaults: new location first, then the older per-version one
    for base in (os.path.join(lad, "BeamNG", "BeamNG.drive"), os.path.join(lad, "BeamNG.drive")):
        p = _expand_user_root(base)
        if p:
            return p, "default location"
    return None, "not found - set it in Settings (Launcher > Manage User Folder shows where it is)"


def find_install(cfg):
    override = (cfg.get("beamng_install_folder") or "").strip()
    cands = []
    if override:
        cands.append(override)
    steam_roots = []
    try:
        import winreg  # noqa: PLC0415
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Valve\Steam") as k:
            steam_roots.append(winreg.QueryValueEx(k, "SteamPath")[0])
    except (ImportError, OSError):
        pass
    steam_roots += [r"C:\Program Files (x86)\Steam", r"C:\Program Files\Steam"]
    for root in steam_roots:
        vdf = os.path.join(root, "steamapps", "libraryfolders.vdf")
        libs = [root]
        if os.path.isfile(vdf):
            try:
                with open(vdf, encoding="utf-8", errors="replace") as fh:
                    libs += [m.replace("\\\\", "\\") for m in re.findall(r'"path"\s+"([^"]+)"', fh.read())]
            except OSError:
                pass
        cands += [os.path.join(lib, "steamapps", "common", "BeamNG.drive") for lib in libs]
    for c in cands:
        if os.path.isdir(os.path.join(c, "content", "vehicles")):
            return c
    return None


# --------------------------------------------------------------- configs --
def list_configs(cfg):
    user, how = find_user_folder(cfg)
    out = {"user_folder": user, "found": how, "install": find_install(cfg), "vehicles": []}
    if not user:
        return out
    for vdir in sorted(glob.glob(os.path.join(user, "vehicles", "*"))):
        if not os.path.isdir(vdir):
            continue
        pcs = []
        for pc in glob.glob(os.path.join(vdir, "*.pc")):
            pcs.append({"name": os.path.basename(pc)[:-3], "mtime": os.path.getmtime(pc)})
        if pcs:
            pcs.sort(key=lambda p: -p["mtime"])
            out["vehicles"].append({"model": os.path.basename(vdir), "configs": pcs,
                                    "newest": pcs[0]["mtime"]})
    out["vehicles"].sort(key=lambda v: -v["newest"])
    return out


def pc_path(cfg, model, name):
    if not (SAFE_NAME.match(model or "") and SAFE_NAME.match(name or "")):
        raise ValueError("bad vehicle or config name")
    user, how = find_user_folder(cfg)
    if not user:
        raise ValueError("BeamNG user folder " + how)
    p = os.path.join(user, "vehicles", model, name + ".pc")
    if not os.path.isfile(p):
        raise KeyError(f"{model}/{name}.pc")
    return p


def read_pc(path):
    with open(path, encoding="utf-8-sig") as fh:
        try:
            return json.load(fh)
        except ValueError:
            fh.seek(0)
            return parse_jbeam(fh.read()) or {}


# ------------------------------------------------- tolerant jbeam parser --
# JBeam is JSON with comments, optional/trailing commas. Commas are ignored entirely.
_TOKEN = re.compile(r'''
    (?P<ws>\s+|//[^\n]*|/\*.*?\*/|,)
  | (?P<str>"(?:[^"\\]|\\.)*")
  | (?P<punct>[{}\[\]:])
  | (?P<num>[-+]?(?:\d+\.?\d*|\.\d+)(?:[eE][-+]?\d+)?)
  | (?P<word>[A-Za-z_][\w.$-]*)
''', re.S | re.X)


def _tokens(text):
    pos, n = 0, len(text)
    while pos < n:
        m = _TOKEN.match(text, pos)
        if not m:
            pos += 1            # skip stray characters
            continue
        pos = m.end()
        kind = m.lastgroup
        if kind == "ws":
            continue
        yield kind, m.group(kind)


def parse_jbeam(text):
    toks = list(_tokens(text))
    i = 0

    def value():
        nonlocal i
        kind, tok = toks[i]
        i += 1
        if kind == "str":
            try:
                return json.loads(tok)
            except ValueError:
                return tok[1:-1]
        if kind == "num":
            f = float(tok)
            return int(f) if f.is_integer() and "." not in tok and "e" not in tok.lower() else f
        if kind == "word":
            return {"true": True, "false": False, "null": None}.get(tok, tok)
        if tok == "{":
            obj = {}
            while i < len(toks) and toks[i][1] != "}":
                k = value()
                if i < len(toks) and toks[i][1] == ":":
                    i += 1
                    obj[str(k)] = value()
            i += 1
            return obj
        if tok == "[":
            arr = []
            while i < len(toks) and toks[i][1] != "]":
                arr.append(value())
            i += 1
            return arr
        return None

    try:
        return value() if toks else None
    except (IndexError, RecursionError):
        return None


# -------------------------------------------------- variable metadata ----
def _iter_jbeam_sources(install, model):
    """Yield (label, text) for jbeam files of this vehicle and the shared 'common' parts."""
    vroot = os.path.join(install, "content", "vehicles")
    for name in (model, "common"):
        z, d = os.path.join(vroot, name + ".zip"), os.path.join(vroot, name)
        if os.path.isfile(z):
            try:
                with zipfile.ZipFile(z) as zf:
                    for info in zf.infolist():
                        if info.filename.lower().endswith(".jbeam"):
                            yield info.filename, zf.read(info).decode("utf-8", "replace")
            except (zipfile.BadZipFile, OSError):
                continue
        elif os.path.isdir(d):
            for p in glob.glob(os.path.join(d, "**", "*.jbeam"), recursive=True):
                with open(p, encoding="utf-8", errors="replace") as fh:
                    yield p, fh.read()


def _var_rows(section):
    """Turn a jbeam 'variables' table into dicts."""
    if not isinstance(section, list) or not section:
        return []
    header = section[0] if isinstance(section[0], list) else None
    if not header or "name" not in header:
        header = ["name", "type", "unit", "category", "default", "min", "max", "title", "description"]
        rows = section
    else:
        rows = section[1:]
    out = []
    for row in rows:
        if not isinstance(row, list):
            continue
        d = {}
        for idx, col in enumerate(header):
            if idx < len(row) and not isinstance(row[idx], dict):
                d[col] = row[idx]
        for extra in row:
            if isinstance(extra, dict):
                d.update(extra)
        if isinstance(d.get("name"), str) and d["name"].startswith("$"):
            out.append(d)
    return out


def load_variable_meta(cfg, model, part_names, cache_dir):
    """name -> metadata dict, from the game's jbeam files. Cached per vehicle and zip mtime."""
    install = find_install(cfg)
    if not install:
        return {}, "BeamNG install folder not found (set it in Settings) - showing raw values"
    stamp = []
    for name in (model, "common"):
        p = os.path.join(install, "content", "vehicles", name + ".zip")
        stamp.append(os.path.getmtime(p) if os.path.exists(p) else 0)
    os.makedirs(cache_dir, exist_ok=True)
    cache = os.path.join(cache_dir, f"{model}.json")
    all_defs = None
    if os.path.exists(cache):
        try:
            with open(cache, encoding="utf-8") as fh:
                c = json.load(fh)
            if c.get("stamp") == stamp:
                all_defs = c["defs"]
        except (ValueError, KeyError, OSError):
            pass
    if all_defs is None:
        all_defs = {}               # part name -> [var rows]
        for _, text in _iter_jbeam_sources(install, model):
            if '"variables"' not in text:
                continue
            data = parse_jbeam(text)
            if not isinstance(data, dict):
                continue
            for part, body in data.items():
                if isinstance(body, dict) and "variables" in body:
                    rows = _var_rows(body["variables"])
                    if rows:
                        all_defs[part] = rows
        with open(cache, "w", encoding="utf-8") as fh:
            json.dump({"stamp": stamp, "defs": all_defs}, fh)
    meta = {}
    equipped = set(part_names)
    # equipped parts win; anything else fills gaps
    for part, rows in sorted(all_defs.items(), key=lambda kv: kv[0] not in equipped):
        for r in rows:
            meta.setdefault(r["name"], r)
    if not all_defs:
        return {}, "No variable definitions found in the game files - showing raw values"
    return meta, None


# -------------------------------------------------------------- snapshot --
def _num(v):
    return v if isinstance(v, (int, float)) and not isinstance(v, bool) else None


def display_value(meta, v):
    """Map a raw jbeam value to what the tuning menu shows."""
    lo, hi = _num(meta.get("min")), _num(meta.get("max"))
    if v is None or lo is None or hi is None or hi == lo:
        return v
    lod, hid = _num(meta.get("minDis")), _num(meta.get("maxDis"))
    if lod is not None and hid is not None:         # the menu shows a rescaled value
        return round(lod + (v - lo) / (hi - lo) * (hid - lod), 4)
    if not (meta.get("unit") or ""):                # blank unit = -100%..100% slider
        return round(-100 + (v - lo) / (hi - lo) * 200, 1)
    return v


def snapshot(cfg, model, name, cache_dir):
    path = pc_path(cfg, model, name)
    pc = read_pc(path)
    parts = {k: v for k, v in (pc.get("parts") or {}).items() if v}
    meta, warning = load_variable_meta(cfg, pc.get("model") or model, list(parts.values()) + [model], cache_dir)
    vars_out = []
    for vname, raw in sorted((pc.get("vars") or {}).items()):
        m = meta.get(vname, {})
        if m.get("hideInUI"):
            continue
        v = _num(raw)
        default = _num(m.get("default"))
        unit = m.get("unit") or ("%" if m and not m.get("unit") else "")
        vars_out.append({
            "name": vname,
            "title": m.get("title") or vname.lstrip("$").replace("_", " "),
            "category": m.get("category") or "Other",
            "sub": m.get("subCategory") or "",
            "unit": unit,
            "value": raw,
            "display": display_value(m, v) if m else raw,
            "min": display_value(m, _num(m.get("min"))) if m else None,
            "max": display_value(m, _num(m.get("max"))) if m else None,
            "default": display_value(m, default) if m and default is not None else None,
            "changed": bool(m) and default is not None and v is not None and abs(v - default) > 1e-9,
            "description": m.get("description") or "",
        })
    vars_out.sort(key=lambda x: (x["category"], x["sub"], x["title"]))
    relevant = {slot: part for slot, part in parts.items()
                if any(w in slot.lower() or w in str(part).lower() for w in RELEVANT_SLOT_WORDS)}
    return {
        "model": pc.get("model") or model, "name": name, "mtime": os.path.getmtime(path),
        "saved": datetime.fromtimestamp(os.path.getmtime(path)).isoformat(timespec="seconds"),
        "attached": datetime.now().isoformat(timespec="seconds"),
        "vars": vars_out, "parts": relevant, "part_count": len(parts),
        "meta_warning": warning,
    }


def same_setup(a, b):
    va = {v["name"]: v["value"] for v in a.get("vars", [])}
    vb = {v["name"]: v["value"] for v in b.get("vars", [])}
    return va == vb and a.get("parts") == b.get("parts")


def diff(old, new):
    """Human-readable changes between two snapshots."""
    out = []
    ov = {v["name"]: v for v in old.get("vars", [])}
    for v in new.get("vars", []):
        o = ov.get(v["name"])
        what = (v["sub"] + " " if v.get("sub") else "") + v["title"]
        if o is None:
            out.append({"what": what, "from": None, "to": v["display"], "unit": v["unit"]})
        elif o["value"] != v["value"]:
            out.append({"what": what, "from": o["display"], "to": v["display"], "unit": v["unit"]})
    op, np_ = old.get("parts", {}), new.get("parts", {})
    for slot in sorted(set(op) | set(np_)):
        if op.get(slot) != np_.get(slot):
            out.append({"what": f"Part: {slot}", "from": op.get(slot), "to": np_.get(slot), "unit": ""})
    return out


def compact(snap, only_changed=False):
    """Small form of a snapshot for prompts."""
    rows = []
    for v in snap.get("vars", []):
        if only_changed and not v["changed"]:
            continue
        row = {"setting": (v["sub"] + " " if v["sub"] else "") + v["title"], "group": v["category"],
               "value": v["display"], "unit": v["unit"], "var": v["name"]}
        if v["min"] is not None:
            row["range"] = [v["min"], v["max"]]
        if v["default"] is not None:
            row["default"] = v["default"]
        rows.append(row)
    return {"vehicle": snap.get("model"), "config": snap.get("name"), "settings": rows,
            "parts": snap.get("parts", {})}


SETUP_PROMPT = """You are a race engineer setting up a BeamNG.drive car for one driver. You get the car's current tune
(every tuning-menu setting with its range and default, plus the relevant parts) and telemetry from laps driven on it.

How to work:
- Diagnose first: tie each handling problem to evidence in the telemetry (corner numbers, the figures). Separate setup
  problems from driving problems - if it's the driver, say so and don't tune around it.
- Oversteer moments are split into entry (before the apex) and exit (after). Entry oversteer points at braking balance,
  rear rebound/ARB, toe; exit oversteer at diff, rear spring/ARB, throttle. ABS working a lot points at brake
  pressure/bias. Long time on the limiter or shift light points at gearing. There is no steering or tyre data, so
  understeer can only be inferred (low peak lateral g, long coasting, early lifts) - say when evidence is weak.
- If a previous tune and its results are included, judge whether the last change helped before suggesting more.
- Recommend at most 4 changes, ordered by expected benefit. Change one or two things per test run, never everything.
- Stay inside each setting's range. Use the values and units exactly as the tuning menu shows them (the "value" field).
- Australian English, metric, direct.

Format:
1. Diagnosis (2-4 lines).
2. Changes - for each: **Setting: current -> suggested**, why (the vehicle dynamics), what you should feel.
3. Test plan: what to change first, how many laps, what to look for in BeamCoach.
4. Final line exactly: FOCUS: <one instruction for the next run, under 15 words>"""
