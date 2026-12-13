#!/usr/bin/env python3
"""VCarve Bridge MCP server.

Lets Claude design a VCarve Pro job (stock, vectors, toolpaths, tabs, output)
without touching the screen. The design is written as a spec file that the
"Claude Bridge" gadget inside VCarve reads and builds in one go.

Pure standard library: speaks MCP (JSON-RPC 2.0, newline-delimited) on stdio.

Bridge folder (shared with the gadget):
    %USERPROFILE%\\Documents\\VCarve Claude Bridge
        draft.json     the design being worked on (survives restarts)
        job.lua        the spec queued for the gadget
        report.txt     what the gadget did the last time it ran
        output\\        .crv and gcode files written by the gadget
"""
from __future__ import annotations

import json
import math
import os
import re
import shutil
import sys
import time
import uuid
from pathlib import Path

SERVER_NAME = "vcarve"
SERVER_VERSION = "0.2.1"
PROTOCOL_VERSION = "2025-06-18"

BRIDGE_DIR = Path(os.environ.get("VCARVE_BRIDGE_DIR") or (Path.home() / "Documents" / "VCarve Claude Bridge"))
DRAFT_FILE = BRIDGE_DIR / "draft.json"
SPEC_FILE = BRIDGE_DIR / "job.lua"
REPORT_FILE = BRIDGE_DIR / "report.txt"
OUTPUT_DIR = BRIDGE_DIR / "output"

PLUGIN_ROOT = Path(__file__).resolve().parent.parent
GADGET_SRC = PLUGIN_ROOT / "gadget" / "Claude_Bridge"

VECTRIC_DATA_ROOTS = [Path(os.environ.get("PROGRAMDATA", r"C:\ProgramData")) / "Vectric"]

# Conservative starting points for a Shapeoko 4 in hardwood (inches, ipm, rpm).
TOOL_LIBRARY = {
    "1/8 flat": {"name": "1/8in Flat End Mill", "type": "end_mill", "diameter": 0.125, "stepdown": 0.04,
                 "stepover": 0.05, "feed": 45, "plunge": 15, "rpm": 18000, "tool_number": 1},
    "1/4 flat": {"name": "1/4in Flat End Mill", "type": "end_mill", "diameter": 0.25, "stepdown": 0.0625,
                 "stepover": 0.1, "feed": 60, "plunge": 15, "rpm": 18000, "tool_number": 2},
    "1/16 flat": {"name": "1/16in Flat End Mill", "type": "end_mill", "diameter": 0.0625, "stepdown": 0.015,
                  "stepover": 0.025, "feed": 25, "plunge": 8, "rpm": 20000, "tool_number": 3},
    "1/4 ball": {"name": "1/4in Ball Nose", "type": "ball_nose", "diameter": 0.25, "stepdown": 0.05,
                 "stepover": 0.025, "feed": 60, "plunge": 15, "rpm": 18000, "tool_number": 4},
}
MM_PER_IN = 25.4


# --------------------------------------------------------------------------- state

def empty_draft():
    return None


def load_draft():
    if DRAFT_FILE.exists():
        try:
            return json.loads(DRAFT_FILE.read_text(encoding="utf-8"))
        except Exception:
            return None
    return None


def save_draft(d):
    BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
    d["revision"] = int(d.get("revision", 0)) + 1
    DRAFT_FILE.write_text(json.dumps(d, indent=2), encoding="utf-8")


LIVE_FILE = BRIDGE_DIR / "live.json"


def live_enabled():
    try:
        return bool(json.loads(LIVE_FILE.read_text(encoding="utf-8")).get("enabled"))
    except Exception:
        return False


def write_spec(d):
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    spec = build_spec(d)
    tmp = SPEC_FILE.with_suffix(".tmp")
    tmp.write_text("-- written by the vcarve MCP server\nreturn " + lua_value(spec) + "\n", encoding="utf-8")
    os.replace(tmp, SPEC_FILE)   # atomic: VCarve never reads a half-written file


def live_publish():
    """In live mode, push the current draft to VCarve if it is valid."""
    d = load_draft()
    if not d:
        return ""
    errors, warnings = validate(d)
    if errors:
        return "\nLive: NOT pushed to VCarve (fix first):\n- " + "\n- ".join(errors)
    write_spec(d)
    msg = f"\nLive: pushed revision {d.get('revision', 1)} to VCarve."
    if warnings:
        msg += "\nWarnings:\n- " + "\n- ".join(warnings)
    return msg


def require_draft():
    d = load_draft()
    if not d:
        raise ToolError("No project yet. Call vcarve_new_project first.")
    return d


class ToolError(Exception):
    pass


# --------------------------------------------------------------------------- geometry

def bulge_arc(p, q, bulge):
    """Return (cx, cy, r, a0, sweep) for a bulge segment p->q."""
    dx, dy = q[0] - p[0], q[1] - p[1]
    chord = math.hypot(dx, dy)
    theta = 4 * math.atan(bulge)
    r = chord / (2 * math.sin(theta / 2))
    mx, my = (p[0] + q[0]) / 2, (p[1] + q[1]) / 2
    d = r * math.cos(theta / 2)
    nx, ny = -dy / chord, dx / chord
    cx, cy = mx + nx * d, my + ny * d
    a0 = math.atan2(p[1] - cy, p[0] - cx)
    return cx, cy, abs(r), a0, theta


def sample_polyline(points, closed, step=0.02):
    """Densify a bulged polyline into points (for length, tabs, bounds, preview)."""
    out = []
    n = len(points)
    last = n if closed else n - 1
    for i in range(last):
        p = points[i]
        q = points[(i + 1) % n]
        b = p[2] if len(p) > 2 else 0
        if abs(b) < 1e-9:
            seg_len = math.hypot(q[0] - p[0], q[1] - p[1])
            k = max(1, int(seg_len / step))
            for j in range(k):
                t = j / k
                out.append((p[0] + (q[0] - p[0]) * t, p[1] + (q[1] - p[1]) * t))
        else:
            cx, cy, r, a0, sw = bulge_arc(p, q, b)
            k = max(4, int(abs(sw) * r / step))
            for j in range(k):
                a = a0 + sw * j / k
                out.append((cx + r * math.cos(a), cy + r * math.sin(a)))
    if not closed:
        out.append((points[-1][0], points[-1][1]))
    return out


def vector_samples(v):
    if v["type"] == "circle":
        r = v["diameter"] / 2
        k = max(24, int(2 * math.pi * r / 0.02))
        return [(v["cx"] + r * math.cos(2 * math.pi * j / k), v["cy"] + r * math.sin(2 * math.pi * j / k)) for j in range(k)]
    return sample_polyline(v["points"], v.get("closed", True))


def vector_bounds(v):
    pts = vector_samples(v)
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    return min(xs), min(ys), max(xs), max(ys)


def path_length(pts, closed):
    total = 0.0
    for i in range(len(pts) - (0 if closed else 1)):
        a, b = pts[i], pts[(i + 1) % len(pts)]
        total += math.hypot(b[0] - a[0], b[1] - a[1])
    return total


def tab_points(v, count):
    """Tab positions on a closed vector.

    Polylines with straight edges get tabs spread over the straight edges only
    (tabs on arcs hold worse and are harder to sand). Otherwise tabs are evenly
    spaced along the whole path.
    """
    if v["type"] == "polyline":
        P = v["points"]
        n = len(P)
        segs = []
        for i in range(n if v.get("closed", True) else n - 1):
            p, q = P[i], P[(i + 1) % n]
            if abs(p[2] if len(p) > 2 else 0) < 1e-9:
                L = math.hypot(q[0] - p[0], q[1] - p[1])
                if L > 1e-6:
                    segs.append((p, q, L))
        total = sum(s[2] for s in segs)
        if segs and total > 0:
            res, acc = [], 0.0
            targets = [(i + 0.5) * total / count for i in range(count)]
            ti = 0
            for p, q, L in segs:
                while ti < count and acc + L >= targets[ti] - 1e-9:
                    t = (targets[ti] - acc) / L
                    res.append([round(p[0] + (q[0] - p[0]) * t, 5), round(p[1] + (q[1] - p[1]) * t, 5)])
                    ti += 1
                acc += L
            return res
    pts = vector_samples(v)
    closed = v["type"] == "circle" or v.get("closed", True)
    total = path_length(pts, closed)
    targets = [(i + 0.5) * total / count for i in range(count)]
    res, acc, ti = [], 0.0, 0
    n = len(pts)
    for i in range(n if closed else n - 1):
        a, b = pts[i], pts[(i + 1) % n]
        seg = math.hypot(b[0] - a[0], b[1] - a[1])
        while ti < len(targets) and acc + seg >= targets[ti]:
            t = (targets[ti] - acc) / seg if seg else 0
            res.append([round(a[0] + (b[0] - a[0]) * t, 5), round(a[1] + (b[1] - a[1]) * t, 5)])
            ti += 1
        acc += seg
    return res


def rounded_rect_points(x, y, w, h, r):
    r = max(0.0, min(r, w / 2, h / 2))
    if r <= 1e-9:
        return [[x, y, 0], [x + w, y, 0], [x + w, y + h, 0], [x, y + h, 0]]
    b = math.tan(math.radians(22.5))
    x1, y1 = x + w, y + h
    return [
        [x + r, y, 0], [x1 - r, y, b],
        [x1, y + r, 0], [x1, y1 - r, b],
        [x1 - r, y1, 0], [x + r, y1, b],
        [x, y1 - r, 0], [x, y + r, b],
    ]


# --------------------------------------------------------------------------- spec helpers

def resolve_tool(tool, units):
    if tool is None:
        tool = "1/8 flat"
    if isinstance(tool, str):
        key = tool.strip().lower()
        if key not in TOOL_LIBRARY:
            raise ToolError(f"Unknown tool '{tool}'. Library: {', '.join(TOOL_LIBRARY)} or pass a tool object.")
        t = dict(TOOL_LIBRARY[key])
        if units == "mm":
            for k in ("diameter", "stepdown", "stepover", "feed", "plunge"):
                t[k] = round(t[k] * MM_PER_IN, 3)
        return t
    required = ["diameter", "stepdown", "feed", "plunge", "rpm"]
    missing = [k for k in required if k not in tool]
    if missing:
        raise ToolError(f"Tool is missing: {', '.join(missing)}")
    t = {"name": tool.get("name", f"{tool['diameter']} End Mill"), "type": tool.get("type", "end_mill"),
         "stepover": tool.get("stepover", tool["diameter"] * 0.4), "tool_number": tool.get("tool_number", 1)}
    t.update({k: tool[k] for k in required})
    return t


def lua_value(v, indent=0):
    pad = "  " * indent
    if v is None:
        return "nil"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(float(v)) if isinstance(v, float) else str(v)
    if isinstance(v, str):
        return '"' + v.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n") + '"'
    if isinstance(v, (list, tuple)):
        if all(isinstance(x, (int, float)) for x in v):
            return "{" + ", ".join(lua_value(x) for x in v) + "}"
        inner = ",\n".join(pad + "  " + lua_value(x, indent + 1) for x in v)
        return "{\n" + inner + "\n" + pad + "}"
    if isinstance(v, dict):
        items = []
        for k, x in v.items():
            key = k if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", k) else "[" + lua_value(k) + "]"
            items.append(pad + "  " + key + " = " + lua_value(x, indent + 1))
        return "{\n" + ",\n".join(items) + "\n" + pad + "}"
    raise TypeError(type(v))


def validate(d):
    """Return (errors, warnings)."""
    errors, warnings = [], []
    job = d["job"]
    W, H, T = job["width"], job["height"], job["thickness"]
    layers = {}
    for i, v in enumerate(d["vectors"]):
        layers.setdefault(v["layer"], []).append(v)
        x0, y0, x1, y1 = vector_bounds(v)
        if x0 < -1e-6 or y0 < -1e-6 or x1 > W + 1e-6 or y1 > H + 1e-6:
            errors.append(f"Vector #{i} on '{v['layer']}' goes outside the {W}x{H} stock.")
    dxf_layers = {x.get("layer", "DXF") for x in d.get("dxf_imports", [])}
    for tp in d["toolpaths"]:
        name = tp["name"]
        dia = tp["tool"]["diameter"]
        if tp["layer"] not in layers and tp["layer"] not in dxf_layers:
            errors.append(f"Toolpath '{name}': layer '{tp['layer']}' has no vectors.")
        over = tp["cut_depth"] - T
        unit = 1.0 if job["units"] == "inches" else MM_PER_IN
        if over > 0.0625 * unit + 1e-9:
            errors.append(f"Toolpath '{name}': cut depth {tp['cut_depth']} goes {over:g} past the {T} stock into the spoilboard.")
        elif over > 0.03 * unit + 1e-9:
            warnings.append(f"Toolpath '{name}': cuts {over:g} into the spoilboard.")
        if over >= -1e-9 and tp["type"] == "profile" and tp.get("side") == "outside" and not tp.get("tabs"):
            warnings.append(f"Toolpath '{name}': cuts through with no tabs; the part may come loose.")
        for v in layers.get(tp["layer"], []):
            if tp["type"] in ("pocket",) or (tp["type"] == "profile" and tp.get("side") == "inside"):
                if v["type"] == "circle" and v["diameter"] <= dia + 1e-9:
                    errors.append(f"Toolpath '{name}': {v['diameter']} hole is not larger than the {dia} tool.")
                elif v["type"] == "circle" and v["diameter"] < dia * 1.25:
                    warnings.append(f"Toolpath '{name}': {v['diameter']} hole is barely larger than the {dia} tool; expect plunge-like cutting.")
        if tp.get("tabs"):
            if tp["tabs"]["thickness"] >= tp["cut_depth"]:
                errors.append(f"Toolpath '{name}': tab thickness is not less than the cut depth.")
        loc = tp["tool"]["stepdown"]
        if loc > dia * 1.0:
            warnings.append(f"Toolpath '{name}': stepdown {loc} is more than the tool diameter; that is aggressive.")
    return errors, warnings


def build_spec(d):
    spec = {
        "id": d["id"],
        "revision": d.get("revision", 1),
        "job": d["job"],
        "machine": d.get("machine", {}),
        "vectors": d["vectors"],
        "dxf_imports": d.get("dxf_imports", []),
        "toolpaths": d["toolpaths"],
        "output": d["output"],
    }
    # resolve tab points now so the gadget only places them
    tabbed_layers = {}
    for tp in d["toolpaths"]:
        if tp["type"] == "profile" and tp.get("tabs"):
            tabbed_layers[tp["layer"]] = tp["tabs"]
    vecs = []
    for v in d["vectors"]:
        v = dict(v)
        tabs = tabbed_layers.get(v["layer"])
        closed = v["type"] == "circle" or v.get("closed", True)
        if tabs and closed and "tabs" not in v:
            v["tabs"] = tab_points(v, tabs.get("count", 4))
        vecs.append(v)
    spec["vectors"] = vecs
    return spec


# --------------------------------------------------------------------------- preview

LAYER_COLORS = ["#1f6feb", "#d1242f", "#1a7f37", "#9a6700", "#8250df", "#bf3989", "#0a7ea4"]


def render_svg(d, path):
    spec = build_spec(d)
    job = d["job"]
    W, H = job["width"], job["height"]
    scale = 900 / max(W, H)
    m = 30
    pw, ph = W * scale + 2 * m, H * scale + 2 * m + 24 + 18 * len(d["toolpaths"])

    def X(x):
        return m + x * scale

    def Y(y):
        return m + (H - y) * scale

    layer_color = {}
    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{pw:.0f}" height="{ph:.0f}" viewBox="0 0 {pw:.0f} {ph:.0f}" font-family="Segoe UI, Arial" font-size="13">',
           f'<rect width="100%" height="100%" fill="#ffffff"/>',
           f'<rect x="{X(0):.1f}" y="{Y(H):.1f}" width="{W*scale:.1f}" height="{H*scale:.1f}" fill="#e9d7b9" stroke="#8a6d3b"/>']
    # toolpath offsets (tool-centre paths, approximate) drawn first
    for tp in d["toolpaths"]:
        r = tp["tool"]["diameter"] / 2
        for v in spec["vectors"]:
            if v["layer"] != tp["layer"]:
                continue
            if v["type"] == "circle" and tp["type"] == "profile":
                off = {"inside": -r, "outside": r, "on": 0}[tp.get("side", "outside")]
                rr = v["diameter"] / 2 + off
                if rr > 0:
                    out.append(f'<circle cx="{X(v["cx"]):.1f}" cy="{Y(v["cy"]):.1f}" r="{rr*scale:.1f}" fill="none" stroke="#999" stroke-width="{max(1, 2*r*scale):.1f}" stroke-opacity="0.25"/>')
    for v in spec["vectors"]:
        c = layer_color.setdefault(v["layer"], LAYER_COLORS[len(layer_color) % len(LAYER_COLORS)])
        if v["type"] == "circle":
            out.append(f'<circle cx="{X(v["cx"]):.1f}" cy="{Y(v["cy"]):.1f}" r="{v["diameter"]/2*scale:.1f}" fill="none" stroke="{c}" stroke-width="1.5"/>')
            out.append(f'<text x="{X(v["cx"]):.1f}" y="{Y(v["cy"]) - v["diameter"]/2*scale - 4:.1f}" text-anchor="middle" font-size="10" fill="#555">{v["diameter"]:g}</text>')
        else:
            pts = sample_polyline(v["points"], v.get("closed", True))
            dpath = "M " + " L ".join(f"{X(x):.1f} {Y(y):.1f}" for x, y in pts) + (" Z" if v.get("closed", True) else "")
            out.append(f'<path d="{dpath}" fill="none" stroke="{c}" stroke-width="1.5"/>')
        for t in v.get("tabs", []):
            out.append(f'<rect x="{X(t[0])-4:.1f}" y="{Y(t[1])-4:.1f}" width="8" height="8" fill="#f2cc60" stroke="#9a6700"/>')
    y = H * scale + 2 * m + 6
    out.append(f'<text x="{m}" y="{y:.0f}" font-weight="600">{job["name"]}: {W:g} x {H:g} x {job["thickness"]:g} {job["units"]}  (yellow = tabs)</text>')
    for i, tp in enumerate(d["toolpaths"]):
        y += 18
        extra = f', {tp.get("side")}' if tp["type"] == "profile" else ""
        tabs = f', {tp["tabs"]["count"]} tabs' if tp.get("tabs") else ""
        out.append(f'<text x="{m}" y="{y:.0f}">{i+1}. {tp["name"]}: {tp["type"]}{extra} on "{tp["layer"]}", {tp["tool"]["name"]}, depth {tp["cut_depth"]:g}{tabs}</text>')
    out.append("</svg>")
    Path(path).write_text("\n".join(out), encoding="utf-8")


# --------------------------------------------------------------------------- tools

def t_new_project(a):
    units = a.get("units", "inches")
    if units not in ("inches", "mm"):
        raise ToolError("units must be 'inches' or 'mm'")
    name = a.get("name", "Claude Job")
    safe = re.sub(r"[^\w\- ]+", "", name).strip().replace(" ", "_") or "job"
    d = {
        "id": uuid.uuid4().hex[:12],
        "job": {"name": name, "width": float(a["width"]), "height": float(a["height"]),
                "thickness": float(a["thickness"]), "units": units,
                "xy_origin": a.get("xy_origin", "BLC"), "z_origin": a.get("z_origin", "surface")},
        "machine": {"safe_z": a.get("safe_z", 0.2 if units == "inches" else 5.0),
                    "home_z": a.get("home_z", 0.8 if units == "inches" else 20.0)},
        "vectors": [],
        "dxf_imports": [],
        "toolpaths": [],
        "output": {"post": a.get("post", "Shapeoko (inch) (*.gcode)" if units == "inches" else "Shapeoko (mm) (*.gcode)"),
                   "gcode_file": str(OUTPUT_DIR / f"{safe}.gcode"),
                   "crv_file": str(OUTPUT_DIR / f"{safe}.crv"),
                   "separate_files": False},
    }
    save_draft(d)
    return f"New project '{name}' ({d['job']['width']:g} x {d['job']['height']:g} x {d['job']['thickness']:g} {units}). Coordinates are measured from the bottom-left corner of the stock."


def _layer(a):
    return a.get("layer") or "Layer 1"


def t_add_rectangle(a):
    d = require_draft()
    if "center" in a:
        cx, cy = a["center"]
        x, y = cx - a["width"] / 2, cy - a["height"] / 2
    else:
        x, y = a["x"], a["y"]
    pts = rounded_rect_points(float(x), float(y), float(a["width"]), float(a["height"]), float(a.get("corner_radius", 0)))
    d["vectors"].append({"type": "polyline", "layer": _layer(a), "closed": True, "points": pts})
    save_draft(d)
    return f"Added {a['width']:g} x {a['height']:g} rectangle at ({x:g}, {y:g}) on '{_layer(a)}'."


def t_add_circle(a):
    d = require_draft()
    circles = a.get("circles") or [{"cx": a["cx"], "cy": a["cy"], "diameter": a["diameter"]}]
    for c in circles:
        d["vectors"].append({"type": "circle", "layer": _layer(a), "cx": float(c["cx"]), "cy": float(c["cy"]), "diameter": float(c["diameter"])})
    save_draft(d)
    return f"Added {len(circles)} circle(s) on '{_layer(a)}'."


def t_add_polyline(a):
    d = require_draft()
    pts = [[float(p[0]), float(p[1]), float(p[2]) if len(p) > 2 else 0.0] for p in a["points"]]
    if len(pts) < 2:
        raise ToolError("Need at least 2 points")
    d["vectors"].append({"type": "polyline", "layer": _layer(a), "closed": bool(a.get("closed", True)), "points": pts})
    save_draft(d)
    return f"Added polyline with {len(pts)} points on '{_layer(a)}'."


def t_import_dxf(a):
    d = require_draft()
    p = Path(a["path"])
    if not p.exists():
        raise ToolError(f"No such file: {p}")
    d["dxf_imports"].append({"path": str(p.resolve()), "layer": a.get("group", "DXF"),
                             **({"offset": a["offset"]} if a.get("offset") else {})})
    save_draft(d)
    return f"DXF {p.name} will be imported into group '{a.get('group', 'DXF')}' (toolpaths can target that name). Tabs are not auto-placed on imported vectors."


def _common_tp(a, d, ttype):
    units = d["job"]["units"]
    tp = {"name": a.get("name") or f"{ttype.title()} {len(d['toolpaths'])+1}", "type": ttype,
          "layer": _layer(a), "tool": resolve_tool(a.get("tool"), units),
          "start_depth": float(a.get("start_depth", 0)), "cut_depth": float(a["cut_depth"]),
          "direction": a.get("direction", "climb")}
    return tp


def t_add_profile(a):
    d = require_draft()
    tp = _common_tp(a, d, "profile")
    tp["side"] = a.get("side", "outside")
    if tp["side"] not in ("outside", "inside", "on"):
        raise ToolError("side must be outside, inside or on")
    tp["allowance"] = float(a.get("allowance", 0))
    if a.get("tabs"):
        t = a["tabs"]
        units = d["job"]["units"]
        tp["tabs"] = {"count": int(t.get("count", 4)),
                      "length": float(t.get("length", 0.25 if units == "inches" else 6)),
                      "thickness": float(t.get("thickness", 0.1 if units == "inches" else 2.5)),
                      "triangular": bool(t.get("triangular", False))}
    if a.get("ramp"):
        tp["ramp"] = float(a["ramp"])
    d["toolpaths"].append(tp)
    save_draft(d)
    return f"Added profile toolpath '{tp['name']}' ({tp['side']}, depth {tp['cut_depth']:g}, {tp['tool']['name']})."


def t_add_pocket(a):
    d = require_draft()
    tp = _common_tp(a, d, "pocket")
    tp["strategy"] = a.get("strategy", "offset")
    tp["raster_angle"] = float(a.get("raster_angle", 0))
    tp["allowance"] = float(a.get("allowance", 0))
    d["toolpaths"].append(tp)
    save_draft(d)
    return f"Added pocket toolpath '{tp['name']}' (depth {tp['cut_depth']:g}, {tp['tool']['name']})."


def t_add_drill(a):
    d = require_draft()
    tp = _common_tp(a, d, "drill")
    if a.get("peck"):
        tp["peck"] = float(a["peck"])
        tp["peck_retract"] = float(a.get("peck_retract", 0.05))
    d["toolpaths"].append(tp)
    save_draft(d)
    return f"Added drill toolpath '{tp['name']}' (depth {tp['cut_depth']:g})."


def t_remove(a):
    d = require_draft()
    kind = a["kind"]
    idx = int(a["index"])
    lst = {"vector": d["vectors"], "toolpath": d["toolpaths"], "dxf": d["dxf_imports"]}[kind]
    if not 0 <= idx < len(lst):
        raise ToolError(f"No {kind} #{idx}")
    removed = lst.pop(idx)
    save_draft(d)
    return f"Removed {kind} #{idx}: {json.dumps(removed)[:200]}"


def t_move_item(a):
    d = require_draft()
    dx, dy = float(a.get("dx", 0)), float(a.get("dy", 0))
    idxs = a.get("indices")
    if idxs is None and "layer" in a:
        idxs = [i for i, v in enumerate(d["vectors"]) if v["layer"] == a["layer"]]
    if not idxs:
        raise ToolError("Give indices or layer")
    for i in idxs:
        v = d["vectors"][int(i)]
        if v["type"] == "circle":
            v["cx"] += dx
            v["cy"] += dy
        else:
            v["points"] = [[p[0] + dx, p[1] + dy] + list(p[2:]) for p in v["points"]]
    save_draft(d)
    return f"Moved {len(idxs)} vector(s) by ({dx:g}, {dy:g})."


def t_update_toolpath(a):
    d = require_draft()
    i = int(a["index"])
    if not 0 <= i < len(d["toolpaths"]):
        raise ToolError(f"No toolpath #{i}")
    tp = d["toolpaths"][i]
    units = d["job"]["units"]
    for k in ("name", "layer", "side", "direction", "strategy"):
        if k in a:
            tp[k] = a[k]
    for k in ("cut_depth", "start_depth", "allowance", "raster_angle", "ramp", "peck"):
        if k in a:
            tp[k] = float(a[k])
    if "tool" in a:
        tp["tool"] = resolve_tool(a["tool"], units)
    if "tabs" in a:
        if a["tabs"]:
            t = dict(tp.get("tabs") or {"count": 4, "length": 0.25 if units == "inches" else 6, "thickness": 0.1 if units == "inches" else 2.5, "triangular": False})
            t.update(a["tabs"])
            tp["tabs"] = t
        else:
            tp.pop("tabs", None)
    if "order" in a:
        d["toolpaths"].insert(int(a["order"]), d["toolpaths"].pop(i))
    save_draft(d)
    return f"Updated toolpath '{tp['name']}': {json.dumps({k: v for k, v in tp.items() if k != 'tool'})}"


def t_set_output(a):
    d = require_draft()
    o = d["output"]
    for k in ("post", "gcode_file", "crv_file", "separate_files"):
        if k in a:
            o[k] = a[k]
    save_draft(d)
    return json.dumps(o, indent=2)


def t_get_project(a):
    d = require_draft()
    errors, warnings = validate(d)
    lines = [f"Project '{d['job']['name']}' id {d['id']}", json.dumps(d["job"])]
    lines.append(f"Vectors ({len(d['vectors'])}):")
    for i, v in enumerate(d["vectors"]):
        if v["type"] == "circle":
            lines.append(f"  #{i} circle d={v['diameter']:g} at ({v['cx']:g},{v['cy']:g}) layer '{v['layer']}'")
        else:
            x0, y0, x1, y1 = vector_bounds(v)
            lines.append(f"  #{i} polyline {len(v['points'])} pts, bounds ({x0:.3f},{y0:.3f})-({x1:.3f},{y1:.3f}) layer '{v['layer']}'")
    for i, x in enumerate(d.get("dxf_imports", [])):
        lines.append(f"  dxf #{i} {x['path']} -> '{x['layer']}'")
    lines.append(f"Toolpaths ({len(d['toolpaths'])}), cut in this order:")
    for i, tp in enumerate(d["toolpaths"]):
        lines.append(f"  #{i} {tp['name']}: {tp['type']} {tp.get('side', '')} layer '{tp['layer']}' depth {tp['cut_depth']:g} tool {tp['tool']['name']} "
                     f"(dia {tp['tool']['diameter']:g}, stepdown {tp['tool']['stepdown']:g}, feed {tp['tool']['feed']:g}, plunge {tp['tool']['plunge']:g}, {tp['tool']['rpm']} rpm)"
                     + (f" tabs {tp['tabs']}" if tp.get('tabs') else ""))
    lines.append("Output: " + json.dumps(d["output"]))
    lines.append("Errors: " + ("none" if not errors else "\n  - " + "\n  - ".join(errors)))
    lines.append("Warnings: " + ("none" if not warnings else "\n  - " + "\n  - ".join(warnings)))
    return "\n".join(lines)


def t_preview(a):
    d = require_draft()
    BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
    path = Path(a.get("path") or (BRIDGE_DIR / "preview.svg"))
    render_svg(d, path)
    errors, warnings = validate(d)
    return f"Preview written to {path}\nErrors: {errors or 'none'}\nWarnings: {warnings or 'none'}"


def t_queue_job(a):
    d = require_draft()
    errors, warnings = validate(d)
    if errors and not a.get("force"):
        raise ToolError("Fix these first (or pass force=true):\n- " + "\n- ".join(errors))
    if not d["toolpaths"]:
        warnings.append("No toolpaths: the gadget will only draw vectors.")
    write_spec(d)
    if REPORT_FILE.exists() and not live_enabled():
        REPORT_FILE.replace(BRIDGE_DIR / "report_previous.txt")
    msg = [f"Queued job '{d['job']['name']}' -> {SPEC_FILE}",
           "In VCarve: Gadgets > Claude Bridge (one click). It builds the job, toolpaths and saves:",
           f"  {d['output'].get('crv_file')}", f"  {d['output'].get('gcode_file')}",
           "Then call vcarve_get_report to check the result."]
    if warnings:
        msg.append("Warnings:\n- " + "\n- ".join(warnings))
    if not gadget_installed():
        msg.append("NOTE: the Claude Bridge gadget is not installed yet; call vcarve_install_gadget.")
    return "\n".join(msg)


def t_get_report(a):
    if not REPORT_FILE.exists():
        pending = SPEC_FILE.exists()
        return "No report yet." + (" A job is queued and waiting: run Gadgets > Claude Bridge in VCarve." if pending else "")
    txt = REPORT_FILE.read_text(encoding="utf-8", errors="replace")
    age = time.time() - REPORT_FILE.stat().st_mtime
    outs = []
    if OUTPUT_DIR.exists():
        for f in sorted(OUTPUT_DIR.iterdir()):
            outs.append(f"  {f.name}  {f.stat().st_size} bytes")
    return f"Report ({age/60:.0f} min old):\n{txt}\nFiles in output:\n" + ("\n".join(outs) or "  (none)")


def vectric_versions():
    found = []
    for root in VECTRIC_DATA_ROOTS:
        if not root.exists():
            continue
        for prod in root.iterdir():
            if not prod.is_dir():
                continue
            for ver in prod.iterdir():
                if (ver / "Gadgets").is_dir():
                    found.append(ver)
    return found


PUBLIC_GADGETS = Path(os.environ.get("PUBLIC", r"C:\Users\Public")) / "Documents" / "Vectric Files" / "Gadgets"


def gadget_dirs():
    """Folders VCarve scans for user gadgets: Public Documents\\Vectric Files\\Gadgets\\<Product> <Version>.

    The ProgramData ...\\Gadgets folder only holds the gadgets Vectric ships;
    gadgets copied there do not appear in the menu.
    """
    dirs = []
    for ver in vectric_versions():
        dirs.append(PUBLIC_GADGETS / f"{ver.parent.name} {ver.name}")
    if PUBLIC_GADGETS.is_dir():
        for d in PUBLIC_GADGETS.iterdir():
            if d.is_dir() and d not in dirs:
                dirs.append(d)
    return dirs


def gadget_installed():
    return any((d / "Claude_Bridge" / "ClaudeCore.lua.shared").exists() for d in gadget_dirs())


def t_list_posts(a):
    res = []
    q = (a.get("filter") or "").lower()
    for ver in vectric_versions():
        for folder in ("PostP", "My_PostP"):
            p = ver / folder
            if not p.is_dir():
                continue
            for f in sorted(p.glob("*.pp")):
                try:
                    m = re.search(r'POST_NAME\s*=\s*"([^"]+)"', f.read_text(encoding="latin-1", errors="replace"))
                except Exception:
                    continue
                if m and (not q or q in m.group(1).lower() or q in f.name.lower()):
                    res.append(f"{m.group(1)}    [{ver.parent.name} {ver.name}/{folder}/{f.name}]")
    return "\n".join(res) or "No post-processors found."


def t_install_gadget(a):
    dirs = gadget_dirs()
    if not dirs:
        raise ToolError(f"No Vectric install found under {VECTRIC_DATA_ROOTS} or {PUBLIC_GADGETS}")
    done = []
    for gdir in dirs:
        dest = gdir / "Claude_Bridge"
        dest.mkdir(parents=True, exist_ok=True)
        wanted = {f.name for f in GADGET_SRC.iterdir()}
        for old in dest.iterdir():
            if old.is_file() and old.name not in wanted:
                old.unlink()
        for f in GADGET_SRC.iterdir():
            shutil.copy2(f, dest / f.name)
        done.append(str(dest))
    BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
    return ("Installed Claude Bridge gadget to:\n  " + "\n  ".join(done) +
            "\nIn VCarve use Gadgets > Update Gadgets Menu (or restart VCarve). The menu has Claude Bridge > "
            "Claude Bridge (build the queued job once) and Claude Live (live editing).")


def t_live_mode(a):
    on = bool(a.get("enabled", True))
    BRIDGE_DIR.mkdir(parents=True, exist_ok=True)
    LIVE_FILE.write_text(json.dumps({"enabled": on}), encoding="utf-8")
    if not on:
        return "Live mode off. Use vcarve_queue_job to hand a design to the one-shot Claude Bridge gadget."
    msg = ["Live mode on. Every edit now pushes a new revision to VCarve.",
           "User: in VCarve run Gadgets > Claude Bridge > Claude Live and leave the window open.",
           "Read build results with vcarve_get_report after each change."]
    if load_draft():
        msg.append(live_publish().strip())
    if not gadget_installed():
        msg.append("NOTE: gadget not installed; call vcarve_install_gadget.")
    return "\n".join(msg)


def t_list_tools(a):
    return json.dumps(TOOL_LIBRARY, indent=2) + "\n\nThese are conservative hardwood starting points for a Shapeoko 4 (inches/ipm). Pass a tool object to override."


TOOLS = [
    ("vcarve_new_project", t_new_project, "Start a new VCarve job design (replaces the current draft). Coordinates in later calls are from the bottom-left of the stock.", {
        "name": {"type": "string"}, "width": {"type": "number", "description": "Stock X size"},
        "height": {"type": "number", "description": "Stock Y size"}, "thickness": {"type": "number"},
        "units": {"type": "string", "enum": ["inches", "mm"], "default": "inches"},
        "xy_origin": {"type": "string", "enum": ["BLC", "BRC", "TLC", "TRC", "CENTER"], "default": "BLC", "description": "Machine XY zero on the stock"},
        "z_origin": {"type": "string", "enum": ["surface", "bed"], "default": "surface"},
        "safe_z": {"type": "number"}, "home_z": {"type": "number"},
        "post": {"type": "string", "description": "Post-processor name, see vcarve_list_posts. Default Shapeoko (inch) (*.gcode)"},
    }, ["width", "height", "thickness"]),
    ("vcarve_add_rectangle", t_add_rectangle, "Add a rectangle (optionally rounded) vector.", {
        "x": {"type": "number"}, "y": {"type": "number"}, "center": {"type": "array", "items": {"type": "number"}, "description": "[cx, cy] instead of x/y"},
        "width": {"type": "number"}, "height": {"type": "number"}, "corner_radius": {"type": "number", "default": 0},
        "layer": {"type": "string"},
    }, ["width", "height"]),
    ("vcarve_add_circle", t_add_circle, "Add one circle (cx, cy, diameter) or many (circles=[{cx,cy,diameter}]).", {
        "cx": {"type": "number"}, "cy": {"type": "number"}, "diameter": {"type": "number"},
        "circles": {"type": "array", "items": {"type": "object"}}, "layer": {"type": "string"},
    }, []),
    ("vcarve_add_polyline", t_add_polyline, "Add a polyline from [x, y, bulge?] points. Bulge (DXF style) on a point makes the segment leaving it an arc: tan(angle/4), positive = counter-clockwise.", {
        "points": {"type": "array", "items": {"type": "array", "items": {"type": "number"}}},
        "closed": {"type": "boolean", "default": True}, "layer": {"type": "string"},
    }, ["points"]),
    ("vcarve_import_dxf", t_import_dxf, "Import a DXF/DWG file into the job; toolpaths can target its group name.", {
        "path": {"type": "string"}, "group": {"type": "string", "default": "DXF"},
        "offset": {"type": "array", "items": {"type": "number"}},
    }, ["path"]),
    ("vcarve_add_profile_toolpath", t_add_profile, "Profile (cut along) every vector on a layer: outside for parts, inside for holes.", {
        "name": {"type": "string"}, "layer": {"type": "string"}, "side": {"type": "string", "enum": ["outside", "inside", "on"]},
        "cut_depth": {"type": "number"}, "start_depth": {"type": "number", "default": 0},
        "tool": {"description": "Library key ('1/8 flat', '1/4 flat', '1/16 flat', '1/4 ball') or object {name, type, diameter, stepdown, stepover, feed, plunge, rpm, tool_number}"},
        "direction": {"type": "string", "enum": ["climb", "conventional"], "default": "climb"},
        "allowance": {"type": "number"},
        "tabs": {"type": "object", "description": "{count, length, thickness, triangular}"},
        "ramp": {"type": "number", "description": "Ramp distance"},
    }, ["layer", "cut_depth"]),
    ("vcarve_add_pocket_toolpath", t_add_pocket, "Pocket (clear the inside of) every closed vector on a layer.", {
        "name": {"type": "string"}, "layer": {"type": "string"}, "cut_depth": {"type": "number"},
        "start_depth": {"type": "number"}, "tool": {}, "direction": {"type": "string", "enum": ["climb", "conventional"]},
        "strategy": {"type": "string", "enum": ["offset", "raster"]}, "raster_angle": {"type": "number"}, "allowance": {"type": "number"},
    }, ["layer", "cut_depth"]),
    ("vcarve_add_drill_toolpath", t_add_drill, "Drill at the centre of every vector on a layer.", {
        "name": {"type": "string"}, "layer": {"type": "string"}, "cut_depth": {"type": "number"},
        "tool": {}, "peck": {"type": "number"}, "peck_retract": {"type": "number"},
    }, ["layer", "cut_depth"]),
    ("vcarve_remove_item", t_remove, "Remove a vector, toolpath or DXF import by index (see vcarve_get_project).", {
        "kind": {"type": "string", "enum": ["vector", "toolpath", "dxf"]}, "index": {"type": "integer"},
    }, ["kind", "index"]),
    ("vcarve_move_item", t_move_item, "Move vectors by (dx, dy): pick them by indices or by layer.", {
        "indices": {"type": "array", "items": {"type": "integer"}}, "layer": {"type": "string"},
        "dx": {"type": "number"}, "dy": {"type": "number"},
    }, []),
    ("vcarve_update_toolpath", t_update_toolpath, "Change settings of an existing toolpath by index (depth, side, tool, tabs, order...). tabs=null removes tabs.", {
        "index": {"type": "integer"}, "name": {"type": "string"}, "layer": {"type": "string"},
        "side": {"type": "string", "enum": ["outside", "inside", "on"]}, "cut_depth": {"type": "number"},
        "start_depth": {"type": "number"}, "allowance": {"type": "number"}, "tool": {}, "tabs": {},
        "direction": {"type": "string"}, "strategy": {"type": "string"}, "raster_angle": {"type": "number"},
        "ramp": {"type": "number"}, "peck": {"type": "number"}, "order": {"type": "integer", "description": "New position in cut order"},
    }, ["index"]),
    ("vcarve_set_output", t_set_output, "Change the post-processor or output file paths.", {
        "post": {"type": "string"}, "gcode_file": {"type": "string"}, "crv_file": {"type": "string"},
        "separate_files": {"type": "boolean", "description": "One gcode file per toolpath (for tool changes)"},
    }, []),
    ("vcarve_get_project", t_get_project, "Show the current design with validation errors and warnings.", {}, []),
    ("vcarve_preview", t_preview, "Render the design to an SVG file (stock, vectors, tabs, toolpath list).", {"path": {"type": "string"}}, []),
    ("vcarve_queue_job", t_queue_job, "Write the design for the Claude Bridge gadget. The user then runs Gadgets > Claude Bridge in VCarve once.", {"force": {"type": "boolean"}}, []),
    ("vcarve_get_report", t_get_report, "Read what the gadget did the last time it ran, and list output files.", {}, []),
    ("vcarve_list_posts", t_list_posts, "List installed VCarve post-processors.", {"filter": {"type": "string"}}, []),
    ("vcarve_list_tools", t_list_tools, "Show the built-in tool library with feeds and speeds.", {}, []),
    ("vcarve_live_mode", t_live_mode, "Turn live mode on/off. When on, every design edit is pushed to VCarve immediately; the user keeps Gadgets > Claude Bridge > Claude Live open and watches the job rebuild.", {
        "enabled": {"type": "boolean", "default": True},
    }, []),
    ("vcarve_install_gadget", t_install_gadget, "Copy the Claude Bridge gadget into every Vectric install on this computer.", {}, []),
]
TOOL_MAP = {t[0]: t for t in TOOLS}
MUTATING = {"vcarve_new_project", "vcarve_add_rectangle", "vcarve_add_circle", "vcarve_add_polyline",
            "vcarve_import_dxf", "vcarve_add_profile_toolpath", "vcarve_add_pocket_toolpath",
            "vcarve_add_drill_toolpath", "vcarve_remove_item", "vcarve_set_output", "vcarve_move_item",
            "vcarve_update_toolpath"}


# --------------------------------------------------------------------------- MCP stdio

def send(msg):
    sys.stdout.write(json.dumps(msg) + "\n")
    sys.stdout.flush()


def handle(req):
    method = req.get("method")
    rid = req.get("id")
    if method == "initialize":
        return {"protocolVersion": req.get("params", {}).get("protocolVersion", PROTOCOL_VERSION),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                "instructions": ("Design VCarve Pro jobs without touching the screen. Build a draft with vcarve_new_project and the add_* tools, "
                                 "check it with vcarve_get_project / vcarve_preview, then vcarve_queue_job. The user runs Gadgets > Claude Bridge in VCarve "
                                 "(one click) to build it; read the result with vcarve_get_report. For live editing call vcarve_live_mode: the user keeps "
                                 "Gadgets > Claude Bridge > Claude Live open and every edit rebuilds the job in VCarve. Feeds and speeds are conservative defaults: tell the user to check them.")}
    if method == "ping":
        return {}
    if method == "tools/list":
        tools = []
        for name, _, desc, props, required in TOOLS:
            tools.append({"name": name, "description": desc,
                          "inputSchema": {"type": "object", "properties": props, "required": required}})
        return {"tools": tools}
    if method == "tools/call":
        p = req.get("params", {})
        name = p.get("name")
        args = p.get("arguments") or {}
        if name not in TOOL_MAP:
            return {"content": [{"type": "text", "text": f"Unknown tool {name}"}], "isError": True}
        try:
            text = TOOL_MAP[name][1](args)
            if name in MUTATING and live_enabled():
                text += live_publish()
            return {"content": [{"type": "text", "text": text}]}
        except ToolError as e:
            return {"content": [{"type": "text", "text": str(e)}], "isError": True}
        except KeyError as e:
            return {"content": [{"type": "text", "text": f"Missing argument: {e}"}], "isError": True}
        except Exception as e:  # pragma: no cover
            return {"content": [{"type": "text", "text": f"{type(e).__name__}: {e}"}], "isError": True}
    if rid is None:
        return None  # notification
    raise LookupError(method)


def main():
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        rid = req.get("id")
        try:
            result = handle(req)
            if rid is not None:
                send({"jsonrpc": "2.0", "id": rid, "result": result})
        except LookupError:
            if rid is not None:
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": f"Method not found: {req.get('method')}"}})
        except Exception as e:
            if rid is not None:
                send({"jsonrpc": "2.0", "id": rid, "error": {"code": -32603, "message": str(e)}})


if __name__ == "__main__":
    main()
