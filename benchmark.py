#!/usr/bin/env python3
"""
benchmark.py - baseline snapshot + auto-remediation for the Xvfb/Xfce desktop on :1.

Subcommands
  capture  [-b FILE] [--all-controls]   write a baseline: X11 windows, AT-SPI2 controls,
                                        screen-region hashes (+ FILE.png screenshot)
  check    [-b FILE] [--json]           compare the live desktop to the baseline (exit 1 on drift)
  enforce  [-b FILE] [--dry-run]        check, restore drifted windows, re-verify (exit 0 = compliant)
  watch    [-b FILE] [-i SECS]          run enforce in a loop

If session.env (written by start-desktop.sh) sits next to this file and DISPLAY is unset or
matches it, it is loaded so X11 and the AT-SPI2 bus are reachable from a plain SSH shell.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_BENCH = os.path.join(HERE, "benchmark.json")
LOG_DIR = os.path.join(HERE, "logs")


def _load_session_env(path=os.path.join(HERE, "session.env")):
    if not os.path.exists(path):
        return
    env = {}
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if line.startswith("export "):
                for tok in shlex.split(line[7:]):
                    if "=" in tok:
                        k, v = tok.split("=", 1)
                        env[k] = v
    cur = os.environ.get("DISPLAY")
    if cur and env.get("DISPLAY") and cur != env["DISPLAY"]:
        return  # caller is targeting another display; leave its environment alone
    os.environ.update(env)


_load_session_env()  # must run before AT-SPI is imported (it reads the bus address at init)

import numpy as np  # noqa: E402
from PIL import Image  # noqa: E402
from Xlib import X, display as xdisplay  # noqa: E402
from Xlib.protocol import event as xevent  # noqa: E402

try:
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi  # noqa: E402
    _ATSPI_ERR = None
except Exception as e:  # pragma: no cover
    Atspi = None
    _ATSPI_ERR = str(e)

# --------------------------------------------------------------------------- constants
VOLATILE_STATES = {"focused", "demands_attention"}
MANAGED_STATES = {"hidden", "maximized_vert", "maximized_horz", "fullscreen",
                  "shaded", "sticky", "above", "below"}
GEOMETRY_LOCKING = {"maximized_vert", "maximized_horz", "fullscreen"}
UNMANAGED_TYPES = {"DESKTOP", "DOCK"}  # positioned by their owner, not by the WM
GEOM_FIELDS = ("x", "y", "width", "height")
INTERACTIVE_ROLES = {
    "push button", "button", "toggle button", "check box", "radio button", "switch",
    "menu item", "check menu item", "radio menu item", "menu", "combo box", "entry",
    "password text", "spin button", "slider", "link", "page tab", "split button",
}
FRAME_ROLES = {"frame", "dialog", "window", "alert", "file chooser"}
DOC_ROLES = {"document web", "document frame", "html container"}
GRID_COLS, GRID_ROWS = 16, 9


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _u32(v):
    return int(v) & 0xFFFFFFFF


# --------------------------------------------------------------------------- X11 layer
class X11:
    def __init__(self):
        self.d = xdisplay.Display()
        self.screen = self.d.screen()
        self.root = self.screen.root
        self._atoms, self._names_cache = {}, {}

    def atom(self, name):
        if name not in self._atoms:
            self._atoms[name] = self.d.intern_atom(name)
        return self._atoms[name]

    def aname(self, a):
        if a not in self._names_cache:
            self._names_cache[a] = _safe(lambda: self.d.get_atom_name(a), str(a))
        return self._names_cache[a]

    def win(self, wid):
        return self.d.create_resource_object("window", int(wid))

    def prop(self, w, name):
        p = _safe(lambda: w.get_full_property(self.atom(name), X.AnyPropertyType))
        return None if p is None else p.value

    def _names(self, atoms, prefix, lower=True):
        out = []
        for a in atoms:
            n = self.aname(a)
            n = n[len(prefix):] if n.startswith(prefix) else n
            out.append(n.lower() if lower else n)
        return out

    def title(self, w):
        for name in ("_NET_WM_NAME", "WM_NAME"):
            v = self.prop(w, name)
            if v:
                return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)
        return ""

    def client_ids(self):
        v = self.prop(self.root, "_NET_CLIENT_LIST_STACKING") or self.prop(self.root, "_NET_CLIENT_LIST")
        return [int(i) for i in (v or [])]

    def desktop_info(self):
        n = self.prop(self.root, "_NET_NUMBER_OF_DESKTOPS")
        c = self.prop(self.root, "_NET_CURRENT_DESKTOP")
        wm = ""
        chk = self.prop(self.root, "_NET_SUPPORTING_WM_CHECK")
        if chk:
            wm = self.title(self.win(chk[0]))
        return {"desktops": int(n[0]) if n else None, "current_desktop": int(c[0]) if c else None,
                "window_manager": wm}

    def info(self, wid):
        w = self.win(wid)
        try:
            g = w.get_geometry()
            t = self.root.translate_coords(w, 0, 0)
            cls = w.get_wm_class() or ("", "")
            attrs = w.get_attributes()
        except Exception:
            return None  # window vanished
        desk = self.prop(w, "_NET_WM_DESKTOP")
        desk = None if not desk else (-1 if _u32(desk[0]) == 0xFFFFFFFF else int(desk[0]))
        fe = self.prop(w, "_NET_FRAME_EXTENTS")
        pid = self.prop(w, "_NET_WM_PID")
        return {
            "id": "0x%08x" % wid, "id_int": int(wid),
            "wm_class": f"{cls[0]}.{cls[1]}", "title": self.title(w),
            "x": int(t.x), "y": int(t.y), "width": int(g.width), "height": int(g.height),
            "desktop": desk,
            "state": sorted(self._names(self.prop(w, "_NET_WM_STATE") or [], "_NET_WM_STATE_")),
            "type": self._names(self.prop(w, "_NET_WM_WINDOW_TYPE") or [], "_NET_WM_WINDOW_TYPE_", lower=False)
                    or ["NORMAL"],
            "pid": int(pid[0]) if pid else None,
            "frame_extents": [int(v) for v in fe] if fe else None,
            "mapped": attrs.map_state == X.IsViewable,
        }

    def windows(self):
        self.d.sync()
        return [i for i in (self.info(w) for w in self.client_ids()) if i]

    # ---- EWMH requests (source indication 2 = pager/automation, bypasses focus-steal prevention)
    def cm(self, wid, typ, data):
        data = [_u32(v) for v in (list(data) + [0] * 5)[:5]]
        ev = xevent.ClientMessage(window=self.win(wid), client_type=self.atom(typ), data=(32, data))
        self.root.send_event(ev, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)
        self.d.flush()

    def set_state(self, wid, add, *names):
        atoms = [self.atom("_NET_WM_STATE_" + n.upper()) for n in names[:2]]
        self.cm(wid, "_NET_WM_STATE", [1 if add else 0] + atoms + [0] * (2 - len(atoms)) + [2])

    def moveresize(self, wid, x, y, w, h):
        flags = 10 | (0xF << 8) | (2 << 12)  # StaticGravity: x/y are the client window itself
        self.cm(wid, "_NET_MOVERESIZE_WINDOW", [flags, x, y, w, h])

    def set_desktop(self, wid, n):
        self.cm(wid, "_NET_WM_DESKTOP", [n, 2])

    def activate(self, wid):
        self.cm(wid, "_NET_ACTIVE_WINDOW", [2, X.CurrentTime, 0])

    def iconify(self, wid):
        self.cm(wid, "WM_CHANGE_STATE", [3])  # IconicState

    def wait_stable(self, wid, timeout=2.0):
        """Poll until geometry/state/desktop stop changing (the WM applies requests async)."""
        time.sleep(0.15)
        prev, cur, end = None, None, time.time() + timeout
        while time.time() < end:
            self.d.sync()
            cur = self.info(wid)
            if cur is None:
                return None
            key = (tuple(cur[f] for f in GEOM_FIELDS), tuple(cur["state"]), cur["desktop"], cur["mapped"])
            if key == prev:
                return cur
            prev = key
            time.sleep(0.12)
        return cur


# --------------------------------------------------------------------------- AT-SPI2 layer
def collect_controls(include_hidden=False, budget_s=25.0, max_nodes=40000):
    meta = {"available": Atspi is not None, "error": _ATSPI_ERR, "apps": [], "nodes": 0, "truncated": False}
    if Atspi is None:
        return [], meta
    _safe(Atspi.init)
    _safe(lambda: Atspi.set_timeout(1500, 15000))
    out, t0 = [], time.time()
    desk = _safe(lambda: Atspi.get_desktop(0))
    if desk is None:
        meta.update(available=False, error="no AT-SPI desktop (bus not reachable?)")
        return [], meta
    for ai in range(_safe(desk.get_child_count, 0) or 0):
        app = _safe(lambda: desk.get_child_at_index(ai))
        if app is None:
            continue
        aname = _safe(app.get_name, "") or ""
        apid = _safe(app.get_process_id)
        meta["apps"].append({"name": aname, "pid": apid})
        stack = [(app, (), "", False)]
        while stack:
            if meta["nodes"] >= max_nodes or time.time() - t0 > budget_s:
                meta["truncated"] = True
                break
            node, path, frame, in_doc = stack.pop()
            meta["nodes"] += 1
            role = _safe(node.get_role_name, "") or ""
            ss = _safe(node.get_state_set)
            showing = bool(ss is not None and ss.contains(Atspi.StateType.SHOWING))
            # Prune hidden subtrees (closed menus, minimized windows) -- except inside web
            # documents, where Firefox reports wrapper sections as not SHOWING although
            # their children are on screen.
            if path and not showing and not include_hidden and not in_doc:
                continue
            in_doc = in_doc or role in DOC_ROLES
            name = _safe(node.get_name, "") or ""
            if role in FRAME_ROLES:
                frame = name
            if role in INTERACTIVE_ROLES and (showing or include_hidden):
                ext = _safe(lambda: node.get_extents(Atspi.CoordType.SCREEN))
                if ext is not None and ext.width > 0 and ext.height > 0 and ext.x >= 0 and ext.y >= 0:
                    out.append({
                        "app": aname, "app_pid": apid, "frame": frame, "role": role, "name": name,
                        "path": "/".join(map(str, path)),
                        "x": int(ext.x), "y": int(ext.y), "width": int(ext.width), "height": int(ext.height),
                        "showing": showing,
                        "enabled": bool(ss is not None and ss.contains(Atspi.StateType.SENSITIVE)),
                        "window": None,
                    })
            for ci in range((_safe(node.get_child_count, 0) or 0) - 1, -1, -1):
                ch = _safe(lambda: node.get_child_at_index(ci))
                if ch is not None:
                    stack.append((ch, path + (ci,), frame, in_doc))
        if meta["truncated"]:
            break
    meta["elapsed_s"] = round(time.time() - t0, 2)
    return out, meta


def _assign_windows(controls, windows):
    """Link each control to the X11 window that contains its centre (same PID preferred)."""
    for c in controls:
        cx, cy = c["x"] + c["width"] // 2, c["y"] + c["height"] // 2
        best = None
        for w in reversed(windows):  # stacking order: topmost first
            if not w["mapped"]:
                continue
            if w["x"] <= cx < w["x"] + w["width"] and w["y"] <= cy < w["y"] + w["height"]:
                if c["app_pid"] and w["pid"] == c["app_pid"]:
                    best = w
                    break
                best = best or w
        if best:
            c["window"], c["window_class"] = best["id"], best["wm_class"]


# --------------------------------------------------------------------------- screen regions
def grab_screen():
    try:
        from PIL import ImageGrab
        return ImageGrab.grab(xdisplay=os.environ.get("DISPLAY")).convert("RGB")
    except Exception:
        fd, tmp = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            subprocess.run(["scrot", "-o", tmp], check=True, capture_output=True, timeout=20)
            return Image.open(tmp).convert("RGB")
        finally:
            _safe(lambda: os.unlink(tmp))


def _ahash(arr):
    small = np.asarray(Image.fromarray(arr).convert("L").resize((8, 8), Image.BILINEAR), dtype=float)
    bits = (small > small.mean()).flatten()
    return "%016x" % int("".join("1" if b else "0" for b in bits), 2)


def _hamming(a, b):
    return bin(int(a, 16) ^ int(b, 16)).count("1")


def _hash_block(arr):
    return {"sha256": hashlib.sha256(np.ascontiguousarray(arr).tobytes()).hexdigest()[:16],
            "ahash": _ahash(arr),
            "mean": [round(float(v), 1) for v in arr.reshape(-1, arr.shape[-1]).mean(axis=0)]}


def region_hashes(img, cols=GRID_COLS, rows=GRID_ROWS):
    a = np.asarray(img)
    H, W = a.shape[:2]
    th, tw = H // rows, W // cols
    tiles = []
    for r in range(rows):
        for c in range(cols):
            blk = a[r * th:(r + 1) * th, c * tw:(c + 1) * tw]
            tiles.append({"row": r, "col": c, "x": c * tw, "y": r * th, "w": tw, "h": th, **_hash_block(blk)})
    return {"grid": [cols, rows], "screen": [W, H], "full_sha256": hashlib.sha256(a.tobytes()).hexdigest(),
            "tiles": tiles}


def _window_region(a, w):
    H, W = a.shape[:2]
    x0, y0 = max(0, w["x"]), max(0, w["y"])
    x1, y1 = min(W, w["x"] + w["width"]), min(H, w["y"] + w["height"])
    if not w["mapped"] or x1 - x0 < 2 or y1 - y0 < 2:
        return None
    return {"box": [x0, y0, x1 - x0, y1 - y0], **_hash_block(a[y0:y1, x0:x1])}


# --------------------------------------------------------------------------- snapshot
def take_snapshot(x=None, controls=True, regions=True, all_controls=False):
    x = x or X11()
    wins = x.windows()
    snap = {"meta": {"created": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "host": socket.gethostname(),
                      "display": os.environ.get("DISPLAY"),
                      "screen": [x.screen.width_in_pixels, x.screen.height_in_pixels], **x.desktop_info()},
            "windows": wins}
    if controls:
        ctrls, ameta = collect_controls(include_hidden=all_controls)
        _assign_windows(ctrls, wins)
        snap["controls"], snap["atspi"] = ctrls, ameta
    img = None
    if regions:
        img = grab_screen()
        snap["regions"] = region_hashes(img)
        a = np.asarray(img)
        for w in wins:
            w["region"] = _window_region(a, w)
    return snap, img


def capture(bench_path=DEFAULT_BENCH, all_controls=False):
    snap, img = take_snapshot(all_controls=all_controls)
    if os.path.exists(bench_path):
        shutil.copy2(bench_path, bench_path + ".bak")
    with open(bench_path, "w") as fh:
        json.dump(snap, fh, indent=2)
    if img is not None:
        img.save(os.path.splitext(bench_path)[0] + ".png")
    return snap


# --------------------------------------------------------------------------- comparison
def _match_windows(base, cur):
    used, pairs, missing = set(), [], []
    by_id = {w["id"]: w for w in cur}
    class_count = {}
    for b in base:
        class_count[b["wm_class"]] = class_count.get(b["wm_class"], 0) + 1
    for b in base:
        c = by_id.get(b["id"])
        if not (c and c["wm_class"] == b["wm_class"] and c["id"] not in used):
            c = next((w for w in cur if w["id"] not in used and w["wm_class"] == b["wm_class"]
                      and w["title"] == b["title"]), None)
        if c is None and class_count[b["wm_class"]] == 1:
            cands = [w for w in cur if w["id"] not in used and w["wm_class"] == b["wm_class"]]
            c = cands[0] if len(cands) == 1 else None
        if c is None:
            missing.append(b)
        else:
            used.add(c["id"])
            pairs.append((b, c))
    unexpected = [w for w in cur if w["id"] not in used]
    return pairs, missing, unexpected


def _window_diffs(b, c):
    d = {f: [b[f], c[f]] for f in GEOM_FIELDS if b[f] != c[f]}
    if b.get("desktop") != c.get("desktop"):
        d["desktop"] = [b.get("desktop"), c.get("desktop")]
    bs, cs = set(b["state"]) - VOLATILE_STATES, set(c["state"]) - VOLATILE_STATES
    if bs != cs:
        d["state"] = {"missing": sorted(bs - cs), "extra": sorted(cs - bs)}
    return d


def _wlabel(w):
    return f'{w["id"]} {w["wm_class"]} "{w["title"][:40]}"'


def _ctrl_index(ctrls):
    prim, sec, counts = {}, {}, {}
    for c in ctrls:
        prim[(c["app"], c["frame"], c["role"], c["name"], c["path"])] = c
        k = (c["app"], c["frame"], c["role"], c["name"])
        i = counts.get(k, 0)
        counts[k] = i + 1
        sec[k + (i,)] = c
    return prim, sec


def _compare_controls(base, cur):
    bprim, bsec = _ctrl_index(base)
    cprim, csec = _ctrl_index(cur)
    used, moved, missing = set(), [], []
    rev_sec = {id(v): k for k, v in bsec.items()}
    for pk, b in bprim.items():
        c = cprim.get(pk)
        if c is None or id(c) in used:
            c = csec.get(rev_sec.get(id(b)))
        if c is None or id(c) in used:
            missing.append(b)
            continue
        used.add(id(c))
        if any(b[f] != c[f] for f in GEOM_FIELDS):
            moved.append({"control": f'{b["app"]}:{b["role"]}:"{b["name"]}"', "window": b.get("window"),
                          "baseline": [b[f] for f in GEOM_FIELDS], "current": [c[f] for f in GEOM_FIELDS]})
    new = [c for c in cur if id(c) not in used]
    # a missing+new pair in the same slot is a relabel (e.g. a panel clock), not a layout drift
    renamed, new_by_slot = [], {(c["app"], c["frame"], c["role"], c["path"]): c for c in new}
    for b in list(missing):
        c = new_by_slot.pop((b["app"], b["frame"], b["role"], b["path"]), None)
        if c is not None:
            missing.remove(b)
            new.remove(c)
            renamed.append({"control": f'{b["app"]}:{b["role"]}', "from": b["name"], "to": c["name"],
                            "moved": any(b[f] != c[f] for f in GEOM_FIELDS)})
    return {"compared": len(base), "moved": moved, "renamed": renamed,
            "missing": [f'{b["app"]}:{b["role"]}:"{b["name"]}" @({b["x"]},{b["y"]})' for b in missing],
            "new": [f'{c["app"]}:{c["role"]}:"{c["name"]}" @({c["x"]},{c["y"]})' for c in new]}


def _compare_regions(base, cur, pairs):
    changed, significant = 0, []
    for bt, ct in zip(base["tiles"], cur["tiles"]):
        if bt["sha256"] != ct["sha256"]:
            changed += 1
            dist = _hamming(bt["ahash"], ct["ahash"])
            dmean = max(abs(a - b) for a, b in zip(bt["mean"], ct["mean"]))
            if dist > 6 or dmean > 10:
                significant.append({"tile": [bt["row"], bt["col"]], "ahash_dist": dist, "mean_delta": round(dmean, 1)})
    wchanged = []
    for b, c in pairs:
        br, cr = b.get("region"), c.get("region")
        if br and cr and br["sha256"] != cr["sha256"]:
            wchanged.append({"window": _wlabel(c), "ahash_dist": _hamming(br["ahash"], cr["ahash"])})
    return {"tiles_total": len(base["tiles"]), "tiles_changed": changed, "tiles_significant": significant,
            "identical": base["full_sha256"] == cur["full_sha256"], "windows_changed": wchanged}


def compare(base, cur, strict_regions=False):
    pairs, missing, unexpected = _match_windows(base["windows"], cur["windows"])
    drifted, info = [], []
    for b, c in pairs:
        d = _window_diffs(b, c)
        if b["title"] != c["title"]:
            info.append({"window": _wlabel(c), "title": [b["title"], c["title"]]})
        if d:
            unmanaged = bool(set(b["type"]) & UNMANAGED_TYPES)
            drifted.append({"window": _wlabel(c), "baseline_id": b["id"], "current_id": c["id"],
                            "current_id_int": c["id_int"], "diffs": d, "fixable": not unmanaged,
                            "reason": "panel/desktop window (owner-positioned)" if unmanaged else ""})
    rep = {"windows": {"baseline": len(base["windows"]), "current": len(cur["windows"]),
                       "matched": len(pairs), "drifted": drifted, "info": info,
                       "missing": [_wlabel(b) for b in missing], "unexpected": [_wlabel(c) for c in unexpected]}}
    if "controls" in base and "controls" in cur:
        rep["controls"] = _compare_controls(base["controls"], cur["controls"])
    if "regions" in base and "regions" in cur:
        rep["regions"] = _compare_regions(base["regions"], cur["regions"], pairs)
    ctrl = rep.get("controls", {})
    rep["drift"] = bool(drifted or missing or ctrl.get("moved") or ctrl.get("missing")
                        or (strict_regions and rep.get("regions", {}).get("tiles_significant")))
    return rep, pairs


# --------------------------------------------------------------------------- remediation
def _fix_geometry(x, wid, b, attempts=6):
    tx, ty, tw, th = (b[f] for f in GEOM_FIELDS)
    sx, sy, sw, sh = tx, ty, tw, th
    method = "ewmh"
    for i in range(attempts):
        if i == 3:  # EWMH request did not converge; fall back to xdotool and restart correction
            method, (sx, sy, sw, sh) = "xdotool", (tx, ty, tw, th)
        if method == "ewmh":
            x.moveresize(wid, sx, sy, sw, sh)
        else:
            subprocess.run(["xdotool", "windowsize", str(wid), str(sw), str(sh)], capture_output=True, timeout=10)
            subprocess.run(["xdotool", "windowmove", str(wid), str(sx), str(sy)], capture_output=True, timeout=10)
        c = x.wait_stable(wid)
        if c is None:
            return False, i + 1, method, None
        ex, ey, ew, eh = c["x"] - tx, c["y"] - ty, c["width"] - tw, c["height"] - th
        if not (ex or ey or ew or eh):
            return True, i + 1, method, c
        sx, sy, sw, sh = sx - ex, sy - ey, max(1, sw - ew), max(1, sh - eh)  # compensate WM offsets
    return False, attempts, method, c


def _state_pairs(states):
    s = set(states)
    out = []
    if {"maximized_vert", "maximized_horz"} <= s:
        out.append(("maximized_vert", "maximized_horz"))
        s -= {"maximized_vert", "maximized_horz"}
    out.extend((n,) for n in sorted(s))
    return out


def restore_window(x, b, wid):
    """Bring one live window back to its baseline desktop, state and exact geometry."""
    acts = []
    c = x.info(wid)
    if c is None:
        return ["window vanished"], None
    want = set(b["state"]) & MANAGED_STATES
    have = set(c["state"]) & MANAGED_STATES
    if b.get("desktop") is not None and c.get("desktop") != b["desktop"]:
        x.set_desktop(wid, b["desktop"])
        acts.append(f'desktop {c.get("desktop")} -> {b["desktop"]}')
    if "hidden" in have and "hidden" not in want:
        x.activate(wid)
        c = x.wait_stable(wid)
        if c and "hidden" in c["state"]:
            subprocess.run(["wmctrl", "-i", "-a", hex(wid)], capture_output=True, timeout=10)
        acts.append("unminimize")
    for pair in _state_pairs((have - want) - {"hidden"}):
        x.set_state(wid, False, *pair)
        acts.append("remove " + "+".join(pair))
    c = x.wait_stable(wid) or c
    if not (want & GEOMETRY_LOCKING) and any(b[f] != c[f] for f in GEOM_FIELDS):
        frm = [c[f] for f in GEOM_FIELDS]
        ok, n, method, c2 = _fix_geometry(x, wid, b)
        acts.append(f'moveresize {frm} -> {[b[f] for f in GEOM_FIELDS]} via {method} '
                    f'({"ok" if ok else "NOT converged"} after {n} attempt(s))')
        c = c2 or c
    have = set(c["state"]) & MANAGED_STATES
    for pair in _state_pairs((want - have) - {"hidden"}):
        x.set_state(wid, True, *pair)
        acts.append("add " + "+".join(pair))
    if "hidden" in want and "hidden" not in have:
        x.iconify(wid)
        acts.append("minimize")
    return acts, x.wait_stable(wid)


def _log(entry):
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(os.path.join(LOG_DIR, "enforce.log"), "a") as fh:
        fh.write(json.dumps(entry) + "\n")


def enforce_benchmark(bench_path=DEFAULT_BENCH, dry_run=False, strict_regions=False, settle_s=6.0):
    """Check every window and control against the baseline and restore drifted windows.

    Returns a dict: {"before": report, "actions": [...], "after": report, "compliant": bool}.
    Controls cannot be moved on their own: they are restored by restoring their window and
    are then re-verified. Missing windows are reported (they cannot be recreated).
    """
    with open(bench_path) as fh:
        base = json.load(fh)
    x = X11()
    cur, _ = take_snapshot(x, regions="regions" in base, controls="controls" in base)
    before, pairs = compare(base, cur, strict_regions)
    base_by_id = {b["id"]: b for b in base["windows"]}
    actions = []
    if before["drift"] and not dry_run:
        for item in before["windows"]["drifted"]:
            if not item["fixable"]:
                actions.append({"window": item["window"], "skipped": item["reason"]})
                continue
            acts, final = restore_window(x, base_by_id[item["baseline_id"]], item["current_id_int"])
            actions.append({"window": item["window"], "actions": acts,
                            "final": {f: final[f] for f in GEOM_FIELDS + ("desktop", "state")} if final else None})
        # Re-verify until the desktop settles: toolkits push AT-SPI extents asynchronously and
        # owner-positioned windows (auto-hide panels) react to the restore with a delay.
        # Windows that are still drifted get one more restore attempt per round.
        deadline, rounds = time.time() + settle_s, 0
        while True:
            time.sleep(0.5)
            cur, _ = take_snapshot(x, regions="regions" in base, controls="controls" in base)
            after, _ = compare(base, cur, strict_regions)
            if not after["drift"] or time.time() >= deadline:
                break
            rounds += 1
            if rounds <= 2:
                for item in after["windows"]["drifted"]:
                    if item["fixable"]:
                        acts, _f = restore_window(x, base_by_id[item["baseline_id"]], item["current_id_int"])
                        actions.append({"window": item["window"], "actions": acts, "retry": rounds})
    else:
        after = before
    result = {"time": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "dry_run": dry_run, "before": before,
              "actions": actions, "after": after, "compliant": not after["drift"]}
    _log({k: result[k] for k in ("time", "dry_run", "actions", "compliant")}
         | {"drift_before": before["drift"]})
    os.makedirs(LOG_DIR, exist_ok=True)
    with open(os.path.join(LOG_DIR, "last_report.json"), "w") as fh:
        json.dump(result, fh, indent=2)
    return result


# --------------------------------------------------------------------------- CLI output
def _print_report(rep, title):
    w = rep["windows"]
    print(f"== {title}: {'DRIFT' if rep['drift'] else 'compliant'}")
    print(f"  Windows : {w['matched']}/{w['baseline']} matched, {len(w['drifted'])} drifted, "
          f"{len(w['missing'])} missing, {len(w['unexpected'])} unexpected")
    for d in w["drifted"]:
        parts = []
        for k, v in d["diffs"].items():
            parts.append(f"{k} {v[0]}->{v[1]}" if isinstance(v, list) else f"state -{v['missing']} +{v['extra']}")
        print(f"    DRIFT   {d['window']}: {', '.join(parts)}{'' if d['fixable'] else '  [' + d['reason'] + ']'}")
    for m in w["missing"]:
        print(f"    MISSING {m}")
    for u in w["unexpected"]:
        print(f"    NEW     {u}")
    for i in w["info"]:
        print(f"    title   {i['window']}: {i['title'][0]!r} -> {i['title'][1]!r}")
    if "controls" in rep:
        c = rep["controls"]
        print(f"  Controls: {c['compared']} compared, {len(c['moved'])} moved, {len(c['missing'])} missing, "
              f"{len(c['new'])} new, {len(c['renamed'])} relabelled")
        for m in c["moved"][:15]:
            print(f"    MOVED   {m['control']} {m['baseline']} -> {m['current']}")
        for m in c["missing"][:10]:
            print(f"    MISSING {m}")
    if "regions" in rep:
        r = rep["regions"]
        print(f"  Regions : {r['tiles_changed']}/{r['tiles_total']} tiles changed "
              f"({len(r['tiles_significant'])} significant), {len(r['windows_changed'])} window regions changed")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["capture", "check", "enforce", "watch"])
    ap.add_argument("-b", "--benchmark", default=DEFAULT_BENCH)
    ap.add_argument("--all-controls", action="store_true", help="capture: include non-showing controls")
    ap.add_argument("--dry-run", action="store_true", help="enforce: report only")
    ap.add_argument("--strict-regions", action="store_true", help="treat significant pixel changes as drift")
    ap.add_argument("-i", "--interval", type=float, default=5.0)
    ap.add_argument("--json", action="store_true", help="print the full JSON report")
    a = ap.parse_args(argv)

    if a.command == "capture":
        s = capture(a.benchmark, a.all_controls)
        at = s.get("atspi", {})
        print(f"Baseline written to {a.benchmark}")
        print(f"  {len(s['windows'])} windows, {len(s.get('controls', []))} controls from "
              f"{len(at.get('apps', []))} AT-SPI apps ({at.get('nodes', 0)} nodes, {at.get('elapsed_s')}s"
              f"{', TRUNCATED' if at.get('truncated') else ''}), "
              f"{len(s.get('regions', {}).get('tiles', []))} region tiles")
        for w in s["windows"]:
            print(f"    {w['id']} d={w['desktop']} {w['x']},{w['y']} {w['width']}x{w['height']} "
                  f"{w['wm_class']} \"{w['title'][:40]}\" {w['state']}")
        return 0
    if a.command == "check":
        with open(a.benchmark) as fh:
            base = json.load(fh)
        cur, _ = take_snapshot(regions="regions" in base, controls="controls" in base)
        rep, _ = compare(base, cur, a.strict_regions)
        print(json.dumps(rep, indent=2)) if a.json else _print_report(rep, "check")
        return 1 if rep["drift"] else 0
    if a.command == "enforce":
        r = enforce_benchmark(a.benchmark, a.dry_run, a.strict_regions)
        if a.json:
            print(json.dumps(r, indent=2))
        else:
            _print_report(r["before"], "before")
            for act in r["actions"]:
                print(f"  FIX {act['window']}: {act.get('actions') or act.get('skipped')}")
            if r["actions"] or a.dry_run:
                _print_report(r["after"], "after")
        return 0 if r["compliant"] else 1
    if a.command == "watch":
        print(f"watching {a.benchmark} every {a.interval}s (Ctrl-C to stop)")
        try:
            while True:
                r = enforce_benchmark(a.benchmark, a.dry_run, a.strict_regions)
                if r["before"]["drift"]:
                    print(time.strftime("%H:%M:%S"), "drift ->",
                          "restored" if r["compliant"] else "STILL DRIFTED",
                          [x.get("actions") for x in r["actions"]], flush=True)
                time.sleep(a.interval)
        except KeyboardInterrupt:
            return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
