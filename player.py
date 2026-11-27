#!/usr/bin/env python3
"""
player.py - deterministic replay of UI actions on the Xvfb/Xfce desktop (:1).

Usage
  player.py ACTIONS.json [--dry-run] [--speed F] [--report FILE] [--continue-on-error]
                         [--require-target] [--no-occlusion-check] [--no-timing] [--max-gap S]
  player.py --probe '{"app": "firefox", "name": "Alpha"}'      list matching AT-SPI widgets

Input is either a hand-written action script
  {"defaults": {...}, "actions": [{"type": ...}, ...]}            (or a bare list of actions)
or a recorder.py capture
  {"format": "xfce-auto-events", "events": [...]}                 (raw low-level replay)

Pointer and key events are injected with XTest (python3-xlib); text typing and window
activation go through xdotool. Before any pointer action that names a "target", the widget
is looked up in the live AT-SPI2 tree and verified: it must exist, be SHOWING and SENSITIVE,
have non-zero on-screen extents that are stable across two polls, match "expect" geometry
(+-tolerance) if given, contain the click point, and not be covered by another X window.
After every move the real pointer position is read back and compared.

Action types (screen/root pixel coordinates)
  move     {x,y | target} [duration]
  click    {x,y | target} [button=1] [count=1] [offset=[dx,dy]] [duration]
  drag     from:{x,y | target}  to:{x,y | target | dx,dy}  [button=1] [duration] [steps]
  scroll   {x,y | target} [dy=3 (+down/-up)] [dx=0 (+right/-left)]
  key      keys: "ctrl+a" | ["ctrl+a", "BackSpace"]      XTest chord, xdotool fallback
  type     text: "hello" [delay_ms]                      xdotool type
  focus    window: "<WM_CLASS regex>"                     xdotool windowactivate --sync
  wait     seconds
  wait_for target [timeout]           poll until the target exists and verifies
  assert   target [timeout]           same, reported as an assertion (use name_re/states)
  button_down / button_up {button} [x,y]     key_down / key_up {keysym | key | keycode}
Every action also accepts: id, comment, wait_before (s), pause (s, after), timeout.
If a pointer action gives both x/y and a target, the point is clicked as given but must
lie inside the verified widget box.

Target spec
  {"app": "regex", "frame": "regex", "role": "push button" | [..], "name": "exact" |
   "name_re": "regex", "states": ["focused", ..], "index": 0, "offset": [dx, dy],
   "expect": {"x":..,"y":..,"width":..,"height":..}, "tolerance": 6, "enabled": true}

Example (testpage/index.html in Firefox)
  {"defaults": {"pause": 0.15}, "actions": [
    {"type": "focus", "window": "firefox"},
    {"type": "click", "target": {"app": "firefox", "name": "Reset"}},
    {"type": "click", "target": {"app": "firefox", "name": "Alpha"}, "count": 2},
    {"type": "click", "target": {"app": "firefox", "name": "Name", "role": "entry"}},
    {"type": "type", "text": "hello"},
    {"type": "scroll", "target": {"app": "firefox", "name": "Scroller"}, "dy": 3},
    {"type": "drag", "from": {"target": {"app": "firefox", "name": "Knob"}},
     "to": {"dx": 300, "dy": 0}},
    {"type": "assert", "target": {"app": "firefox", "name_re": "^Status: alpha=2 .*knob=1"}}]}

Exit status: 0 all actions passed, 1 an action failed, 2 bad input, 130 interrupted.
Held buttons/keys are always released on failure, Ctrl+C or SIGTERM.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_session_env(path=os.path.join(HERE, "session.env")):
    """Adopt DISPLAY / D-Bus / AT-SPI settings written by start-desktop.sh (same rules as benchmark.py)."""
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
        return  # caller targets another display; leave its environment alone
    os.environ.update(env)


_load_session_env()  # before AT-SPI is imported: it reads the bus address at init

from Xlib import X, XK, display as xdisplay  # noqa: E402
from Xlib.error import XError  # noqa: E402
from Xlib.ext import xtest  # noqa: E402

try:
    import gi
    gi.require_version("Atspi", "2.0")
    from gi.repository import Atspi  # noqa: E402
    _ATSPI_ERR = None
except Exception as e:  # pragma: no cover
    Atspi, _ATSPI_ERR = None, str(e)

XDOTOOL = shutil.which("xdotool")
DOC_ROLES = {"document web", "document frame", "document"}
FRAME_ROLES = {"frame", "dialog", "window", "alert", "file chooser"}
STATE_NAMES = ("showing", "visible", "sensitive", "enabled", "focusable", "focused", "checked",
               "pressed", "selected", "expanded", "editable", "defunct")
DEFAULTS = {
    "pause": 0.10,          # after each scripted action
    "settle": 0.03,         # between arriving at a point and pressing
    "hold": 0.03,           # button held down during a click
    "click_gap": 0.08,      # between clicks of a multi-click (well under the double-click time)
    "key_hold": 0.02,
    "key_gap": 0.03,
    "move_duration": 0.0,   # 0 = jump
    "drag_duration": 0.40,
    "scroll_gap": 0.05,
    "type_delay_ms": 12,
    "verify_timeout": 5.0,
    "assert_timeout": 3.0,
    "tolerance": 6,
    "poll": 0.15,
    "fps": 60,             # interpolation rate for glides and drags
}
KEY_ALIASES = {
    "ctrl": "Control_L", "control": "Control_L", "shift": "Shift_L", "alt": "Alt_L",
    "meta": "Meta_L", "super": "Super_L", "win": "Super_L", "enter": "Return", "return": "Return",
    "esc": "Escape", "escape": "Escape", "tab": "Tab", "space": "space", "backspace": "BackSpace",
    "del": "Delete", "delete": "Delete", "ins": "Insert", "insert": "Insert", "home": "Home",
    "end": "End", "pgup": "Prior", "pageup": "Prior", "pgdn": "Next", "pagedown": "Next",
    "up": "Up", "down": "Down", "left": "Left", "right": "Right", "menu": "Menu",
}


class ActionError(Exception):
    pass


def _safe(fn, default=None):
    try:
        return fn()
    except Exception:
        return default


def _describe(spec):
    bits = [f"{k}={spec[k]!r}" for k in ("app", "frame", "role", "name", "name_re", "index") if k in spec]
    return "{" + " ".join(bits) + "}"


def xdo(*args, timeout=30):
    if not XDOTOOL:
        raise ActionError("xdotool not found in PATH")
    try:
        r = subprocess.run([XDOTOOL, *map(str, args)], capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        raise ActionError(f"xdotool {args[0]} timed out after {timeout}s")
    if r.returncode:
        raise ActionError(f"xdotool {' '.join(map(str, args))}: {r.stderr.strip() or 'exit ' + str(r.returncode)}")
    return r.stdout


# --------------------------------------------------------------------------- X11 input (XTest)
class Injector:
    """XTest input with bookkeeping, so nothing stays pressed if a replay aborts."""

    def __init__(self, dpy, dry_run=False):
        if not dpy.has_extension("XTEST"):
            raise SystemExit(f"XTEST extension not available on {dpy.get_display_name()}")
        self.d, self.dry = dpy, dry_run
        scr = dpy.screen()
        self.root, self.w, self.h = scr.root, scr.width_in_pixels, scr.height_in_pixels
        self.buttons, self.keys = set(), []
        self.pos = self.pointer()

    def pointer(self):
        p = self.root.query_pointer()
        return p.root_x, p.root_y

    def _fake(self, etype, detail=0, **kw):
        if not self.dry:
            xtest.fake_input(self.d, etype, detail, **kw)
            self.d.sync()

    def move(self, x, y):
        x = max(0, min(self.w - 1, int(round(x))))
        y = max(0, min(self.h - 1, int(round(y))))
        self._fake(X.MotionNotify, x=x, y=y)
        self.pos = (x, y)

    def glide(self, x, y, duration=0.0, fps=60, steps=None):
        """Straight-line motion with a fixed number of evenly timed steps (deterministic path)."""
        x0, y0 = self.pos if self.dry else self.pointer()
        if self.dry:
            duration = 0.0
        n = int(steps) if steps else (max(1, int(round(duration * fps))) if duration > 0 else 1)
        for i in range(1, n + 1):
            self.move(x0 + (x - x0) * i / n, y0 + (y - y0) * i / n)
            if n > 1 and duration > 0:
                time.sleep(duration / n)

    def verify_pointer(self):
        if self.dry:
            return
        actual = self.pointer()
        if actual != self.pos:
            raise ActionError(f"pointer is at {actual}, expected {self.pos} (pointer grab/confinement?)")

    def button_down(self, b):
        self._fake(X.ButtonPress, b)
        self.buttons.add(b)

    def button_up(self, b):
        self._fake(X.ButtonRelease, b)
        self.buttons.discard(b)

    def key_down(self, kc):
        self._fake(X.KeyPress, kc)
        if kc not in self.keys:
            self.keys.append(kc)

    def key_up(self, kc):
        self._fake(X.KeyRelease, kc)
        if kc in self.keys:
            self.keys.remove(kc)

    def release_all(self):
        for kc in reversed(list(self.keys)):
            _safe(lambda: self.key_up(kc))
        for b in sorted(self.buttons):
            _safe(lambda: self.button_up(b))
        _safe(self.d.sync)

    @staticmethod
    def keysym(name):
        n = KEY_ALIASES.get(name.lower(), name)
        ks = XK.string_to_keysym(n)
        if not ks and len(n) == 1:
            o = ord(n)
            ks = o if 0x20 <= o < 0x100 else 0x01000000 | o
        return ks

    def chord(self, combo, hold):
        """Press e.g. 'ctrl+shift+t' via XTest. Returns False if the keymap can't express it."""
        parts = re.split(r"(?<!^)\+(?=.)", combo.strip())
        seq = []
        for p in parts:
            ks = self.keysym(p)
            kc = self.d.keysym_to_keycode(ks) if ks else 0
            if not kc:
                return False
            seq.append(kc)
        ks, kc = self.keysym(parts[-1]), seq[-1]
        if self.d.keycode_to_keysym(kc, 0) != ks:
            if self.d.keycode_to_keysym(kc, 1) != ks:
                return False  # needs AltGr or another level: let xdotool handle it
            shift = self.d.keysym_to_keycode(XK.XK_Shift_L)
            if not shift:
                return False
            if shift not in seq:
                seq.insert(len(seq) - 1, shift)
        for c in seq:
            self.key_down(c)
        if not self.dry:
            time.sleep(hold)
        for c in reversed(seq):
            self.key_up(c)
        return True


class XInfo:
    """Which managed top-level window is visible at a screen point (for occlusion checks)."""

    def __init__(self, dpy):
        self.d, self.root = dpy, dpy.screen().root
        self.STACK = dpy.intern_atom("_NET_CLIENT_LIST_STACKING")
        self.PID = dpy.intern_atom("_NET_WM_PID")

    def owner_at(self, x, y):
        prop = _safe(lambda: self.root.get_full_property(self.STACK, X.AnyPropertyType))
        if not prop:
            return None
        for wid in reversed(list(prop.value)):  # topmost first
            try:
                w = self.d.create_resource_object("window", wid)
                if w.get_attributes().map_state != X.IsViewable:
                    continue
                g = w.get_geometry()
                o = self.root.translate_coords(w, 0, 0)
                if not (o.x <= x < o.x + g.width and o.y <= y < o.y + g.height):
                    continue
                pp = w.get_full_property(self.PID, X.AnyPropertyType)
                cls = w.get_wm_class() or ("", "")
                return {"wid": wid, "pid": int(pp.value[0]) if pp and len(pp.value) else None,
                        "wm_class": cls[-1]}
            except (XError, AttributeError):
                continue
        return None


# --------------------------------------------------------------------------- AT-SPI2 targets
class Targets:
    """Find AT-SPI2 widgets and verify their on-screen geometry before input is sent."""

    def __init__(self, xinfo, screen_wh, poll=0.15, tolerance=6, occlusion=True):
        self.xinfo, (self.sw, self.sh) = xinfo, screen_wh
        self.poll, self.tolerance, self.occlusion = poll, tolerance, occlusion
        self.cache = {}
        self._states = {}
        if Atspi is not None:
            _safe(Atspi.init)
            _safe(lambda: Atspi.set_timeout(1500, 15000))
            self._states = {n: getattr(Atspi.StateType, n.upper()) for n in STATE_NAMES
                            if hasattr(Atspi.StateType, n.upper())}

    @staticmethod
    def _compile(spec):
        def rx(k):
            return re.compile(spec[k], re.I) if spec.get(k) else None
        roles = spec.get("role")
        if isinstance(roles, str):
            roles = [roles]
        return {"name": spec.get("name"), "name_re": rx("name_re"), "app": rx("app"), "frame": rx("frame"),
                "roles": {r.lower() for r in roles} if roles else None,
                "states": [s.lower() for s in spec.get("states", [])]}

    @staticmethod
    def _matches(c, role, name, frame):
        if c["roles"] is not None and role not in c["roles"]:
            return False
        if c["name"] is not None and name != c["name"]:
            return False
        if c["name_re"] and not c["name_re"].search(name):
            return False
        if c["frame"] and not c["frame"].search(frame or ""):
            return False
        return True

    def _search(self, spec, c, want, budget_s=10.0, max_nodes=60000):
        """Pre-order (document order) walk; stops once `want` matches are found."""
        if Atspi is None:
            raise ActionError(f"AT-SPI unavailable: {_ATSPI_ERR}")
        desk = _safe(lambda: Atspi.get_desktop(0))
        if desk is None:
            raise ActionError("no AT-SPI desktop (session.env not loaded / bus unreachable?)")
        found, nodes, t0 = [], 0, time.time()
        include_hidden = bool(spec.get("include_hidden"))
        for ai in range(_safe(desk.get_child_count, 0) or 0):
            app = _safe(lambda: desk.get_child_at_index(ai))
            if app is None:
                continue
            aname = _safe(app.get_name, "") or ""
            if c["app"] and not c["app"].search(aname):
                continue
            apid = _safe(app.get_process_id)
            stack = [(app, 0, "", False)]
            while stack:
                nodes += 1
                if nodes > max_nodes or time.time() - t0 > budget_s:
                    return found, True
                node, depth, frame, in_doc = stack.pop()
                role = (_safe(node.get_role_name, "") or "").lower()
                ss = _safe(node.get_state_set)
                showing = bool(ss is not None and ss.contains(Atspi.StateType.SHOWING))
                # prune hidden subtrees, except inside web documents (Firefox reports wrapper
                # sections as not SHOWING although their children are on screen)
                if depth and not showing and not in_doc and not include_hidden:
                    continue
                in_doc = in_doc or role in DOC_ROLES
                name = _safe(node.get_name, "") or ""
                if role in FRAME_ROLES:
                    frame = name
                if depth and self._matches(c, role, name, frame):
                    found.append({"node": node, "app": aname, "app_pid": apid, "frame": frame})
                    if len(found) >= want:
                        return found, False
                for ci in range((_safe(node.get_child_count, 0) or 0) - 1, -1, -1):
                    ch = _safe(lambda: node.get_child_at_index(ci))
                    if ch is not None:
                        stack.append((ch, depth + 1, frame, in_doc))
        return found, False

    def _snapshot(self, m):
        node = m["node"]
        ss = node.get_state_set()
        states = {n for n, v in self._states.items() if ss.contains(v)}
        if "defunct" in states:
            return None
        e = node.get_extents(Atspi.CoordType.SCREEN)
        return {"app": m["app"], "app_pid": m["app_pid"], "frame": m["frame"],
                "role": (node.get_role_name() or "").lower(), "name": node.get_name() or "",
                "x": int(e.x), "y": int(e.y), "width": int(e.width), "height": int(e.height),
                "states": sorted(states)}

    def _problems(self, snap, spec, c, pt, interact):
        p, st = [], set(snap["states"])
        x, y, w, h = snap["x"], snap["y"], snap["width"], snap["height"]
        tol = int(spec.get("tolerance", self.tolerance))
        if "showing" not in st and not spec.get("include_hidden"):
            p.append("not SHOWING")
        if spec.get("enabled", interact) and not ({"sensitive", "enabled"} & st):
            p.append("disabled (not SENSITIVE)")
        p += [f"missing state {s!r}" for s in c["states"] if s not in st]
        if w <= 0 or h <= 0:
            p.append(f"zero-size extents {w}x{h}")
        for k, v in (spec.get("expect") or {}).items():
            if k in ("x", "y", "width", "height") and abs(snap[k] - int(v)) > tol:
                p.append(f"{k}={snap[k]} expected {v}+-{tol}")
        if pt is not None and w > 0 and h > 0:
            px, py = pt
            if not (x <= px < x + w and y <= py < y + h):
                p.append(f"point ({px},{py}) outside widget box {x},{y} {w}x{h}")
            elif not (0 <= px < self.sw and 0 <= py < self.sh):
                p.append(f"point ({px},{py}) is off-screen")
            elif interact and self.occlusion and snap["app_pid"]:
                o = self.xinfo.owner_at(px, py)
                if o is None:
                    p.append(f"no managed window at ({px},{py})")
                elif o["pid"] and o["pid"] != snap["app_pid"]:
                    p.append(f"({px},{py}) is covered by window 0x{o['wid']:x} "
                             f"[{o['wm_class']}] pid {o['pid']} (widget app pid {snap['app_pid']})")
        return p

    def resolve(self, spec, point=None, offset=None, timeout=5.0, interact=True):
        """Poll until the target verifies with identical extents twice in a row; returns a snapshot
        with 'point' = the exact pixel to act on."""
        c = self._compile(spec)
        index = int(spec.get("index", 0))
        key = json.dumps({k: v for k, v in spec.items() if k != "offset"}, sort_keys=True)
        offset = offset if offset is not None else spec.get("offset")
        deadline, prev, reason = time.time() + timeout, None, "not found"
        while True:
            snap = None
            m = self.cache.get(key)
            if m is not None:  # cheap re-check of the node found last time
                snap = _safe(lambda: self._snapshot(m))
                if snap is None or not self._matches(c, snap["role"], snap["name"], snap["frame"]):
                    self.cache.pop(key, None)
                    snap = None
            if snap is None:
                found, truncated = self._search(spec, c, index + 1)
                if len(found) > index:
                    self.cache[key] = found[index]
                    snap = _safe(lambda: self._snapshot(found[index]))
                else:
                    reason = f"no match ({len(found)} found{', search truncated' if truncated else ''})"
            if snap is not None:
                if point is not None:
                    pt = (int(point[0]), int(point[1]))
                else:
                    dx, dy = offset or (0, 0)
                    pt = (snap["x"] + snap["width"] // 2 + int(dx), snap["y"] + snap["height"] // 2 + int(dy))
                problems = self._problems(snap, spec, c, pt if interact else None, interact)
                box = (snap["x"], snap["y"], snap["width"], snap["height"])
                if problems:
                    reason, prev = "; ".join(problems), None
                elif box == prev or not spec.get("stable", True):
                    snap["point"] = pt
                    return snap
                else:
                    prev, reason = box, "extents not yet stable"
            if time.time() >= deadline:
                raise ActionError(f"target {_describe(spec)}: {reason}")
            time.sleep(self.poll)

    def search_all(self, spec, limit=50):
        c = self._compile(spec)
        found, truncated = self._search(spec, c, limit)
        return [s for s in (_safe(lambda: self._snapshot(m)) for m in found) if s], truncated


# --------------------------------------------------------------------------- player
POINTER_TYPES = {"move", "click", "scroll"}
REQUIRED = {"move": (), "click": (), "scroll": (), "drag": ("from", "to"), "key": ("keys",),
            "type": ("text",), "focus": ("window",), "wait": ("seconds",), "wait_for": ("target",),
            "assert": ("target",), "button_down": (), "button_up": (), "key_down": (), "key_up": ()}


def _has_xy(d):
    return isinstance(d, dict) and "x" in d and "y" in d


def validate(actions, defaults):
    errs = [f"defaults: unknown key {k!r}" for k in defaults if k not in DEFAULTS]
    for i, a in enumerate(actions):
        if not isinstance(a, dict) or "type" not in a:
            errs.append(f"#{i}: not an object with a 'type'")
            continue
        t = a["type"]
        if t not in REQUIRED:
            errs.append(f"#{i}: unknown action type {t!r}")
            continue
        errs += [f"#{i} {t}: missing {k!r}" for k in REQUIRED[t] if k not in a]
        if "target" in a and not isinstance(a["target"], dict):
            errs.append(f"#{i} {t}: 'target' must be an object")
        if t in POINTER_TYPES and "target" not in a and not _has_xy(a):
            errs.append(f"#{i} {t}: needs x/y or a target")
        if t == "drag":
            f, to = a.get("from"), a.get("to")
            if not (isinstance(f, dict) and ("target" in f or _has_xy(f))):
                errs.append(f"#{i} drag: 'from' needs x/y or a target")
            if not (isinstance(to, dict) and ("target" in to or _has_xy(to) or "dx" in to or "dy" in to)):
                errs.append(f"#{i} drag: 'to' needs x/y, a target or dx/dy")
        if t in ("key_down", "key_up") and not any(k in a for k in ("keysym", "key", "keycode")):
            errs.append(f"#{i} {t}: needs keysym, key or keycode")
    return errs


def events_to_actions(doc, timing=True, max_gap=2.0):
    """Turn a recorder.py capture into low-level actions, preserving inter-event gaps."""
    acts, prev = [], 0.0
    ps = doc.get("pointer_start")
    if _has_xy(ps):
        acts.append({"type": "move", "x": ps["x"], "y": ps["y"], "id": "pointer_start", "raw": True})
    for e in doc.get("events", []):
        t = float(e.get("t", prev))
        gap, prev = max(0.0, t - prev), t
        k = e.get("type")
        if k == "motion":
            a = {"type": "move", "x": e["x"], "y": e["y"]}
        elif k in ("button_press", "button_release"):
            a = {"type": "button_down" if k == "button_press" else "button_up", "button": e["button"]}
            if _has_xy(e):
                a.update(x=e["x"], y=e["y"])
            if k == "button_press" and isinstance(e.get("target"), dict):
                a["target"] = e["target"]  # added by `xfce-auto record`: verify widget before pressing
        elif k in ("key_press", "key_release"):
            a = {"type": "key_down" if k == "key_press" else "key_up",
                 **{f: e[f] for f in ("keysym", "keycode", "key") if e.get(f) is not None}}
        else:
            continue
        a["wait_before"] = min(gap, max_gap) if timing else 0.005
        a["raw"] = True
        acts.append(a)
    return acts


class Player:
    def __init__(self, opts, dry_run=False, speed=1.0, occlusion=True, require_target=False, verbose=False):
        try:
            self.d = xdisplay.Display()
        except Exception as e:
            raise SystemExit(f"cannot open X display {os.environ.get('DISPLAY')!r}: {e}")
        self.inj = Injector(self.d, dry_run)
        self.o, self.dry, self.speed = opts, dry_run, speed
        self.tg = Targets(XInfo(self.d), (self.inj.w, self.inj.h), opts["poll"], opts["tolerance"], occlusion)
        self.require_target, self.verbose = require_target, verbose
        self.handlers = {
            "move": self.a_move, "click": self.a_click, "drag": self.a_drag, "scroll": self.a_scroll,
            "key": self.a_key, "type": self.a_type, "focus": self.a_focus, "wait": self.a_wait,
            "wait_for": self.a_wait_for, "assert": self.a_assert,
            "button_down": lambda a: self.a_button(a, True), "button_up": lambda a: self.a_button(a, False),
            "key_down": lambda a: self.a_rawkey(a, True), "key_up": lambda a: self.a_rawkey(a, False),
        }

    def nap(self, s):
        if s and s > 0 and not self.dry:
            time.sleep(s / self.speed)

    def where(self, spec, kind, raw_ok=False):
        explicit = (int(spec["x"]), int(spec["y"])) if _has_xy(spec) else None
        tgt = spec.get("target")
        if tgt is not None:
            snap = self.tg.resolve(tgt, explicit, spec.get("offset"),
                                   timeout=float(spec.get("timeout", self.o["verify_timeout"])))
            return snap["point"], (f"{snap['role']} {snap['name']!r} "
                                   f"box={snap['x']},{snap['y']} {snap['width']}x{snap['height']}")
        if explicit is None:
            raise ActionError(f"{kind}: needs x/y or a target")
        if self.require_target and not raw_ok:
            raise ActionError(f"{kind} at raw coordinates refused (--require-target)")
        return explicit, "raw coordinates"

    def goto(self, pt, duration, steps=None, verify=True):
        self.inj.glide(pt[0], pt[1], duration / self.speed, self.o["fps"], steps)
        if verify:
            self.inj.verify_pointer()

    # -- actions
    def a_move(self, a):
        pt, info = self.where(a, "move", raw_ok=True)
        self.goto(pt, float(a.get("duration", self.o["move_duration"])), verify=not a.get("raw"))
        return f"-> {pt} {info}" if not a.get("raw") else f"-> {pt}"

    def a_click(self, a):
        pt, info = self.where(a, "click")
        b, n = int(a.get("button", 1)), int(a.get("count", 1))
        self.goto(pt, float(a.get("duration", self.o["move_duration"])))
        self.nap(self.o["settle"])
        for i in range(n):
            self.inj.button_down(b)
            self.nap(self.o["hold"])
            self.inj.button_up(b)
            if i < n - 1:
                self.nap(self.o["click_gap"])
        return f"button {b} x{n} @ {pt} {info}"

    def a_drag(self, a):
        src, s_info = self.where(a["from"], "drag")
        to = a["to"]
        if "target" not in to and not _has_xy(to):
            dst, d_info = (src[0] + int(to.get("dx", 0)), src[1] + int(to.get("dy", 0))), "relative"
        else:
            dst, d_info = self.where(to, "drag", raw_ok=True)
        b = int(a.get("button", 1))
        self.goto(src, float(a.get("move_duration", self.o["move_duration"])))
        self.nap(self.o["settle"])
        self.inj.button_down(b)
        self.nap(self.o["settle"])
        self.goto(dst, float(a.get("duration", self.o["drag_duration"])), a.get("steps"))
        self.nap(self.o["settle"])
        self.inj.button_up(b)
        return f"{src} -> {dst}  from {s_info}  to {d_info}"

    def a_scroll(self, a):
        pt, info = self.where(a, "scroll")
        dy = int(a.get("dy", 0 if "dx" in a else 3))
        dx = int(a.get("dx", 0))
        self.goto(pt, float(a.get("duration", self.o["move_duration"])))
        self.nap(self.o["settle"])
        for count, neg, pos in ((dy, 4, 5), (dx, 6, 7)):
            for _ in range(abs(count)):
                b = pos if count > 0 else neg
                self.inj.button_down(b)
                self.inj.button_up(b)
                self.nap(self.o["scroll_gap"])
        return f"dy={dy} dx={dx} @ {pt} {info}"

    def a_key(self, a):
        keys = a["keys"] if isinstance(a["keys"], list) else [a["keys"]]
        via = []
        for _ in range(int(a.get("repeat", 1))):
            for k in keys:
                if self.inj.chord(k, self.o["key_hold"]):
                    via.append("xtest")
                else:
                    if not self.dry:
                        xdo("key", "--", k)
                    via.append("xdotool")
                self.nap(self.o["key_gap"])
        return f"{keys} via {'/'.join(sorted(set(via)))}"

    def a_type(self, a):
        text = str(a["text"])
        if not self.dry:
            xdo("type", "--delay", int(a.get("delay_ms", self.o["type_delay_ms"])), "--", text,
                timeout=30 + len(text))
        return f"{len(text)} chars"

    def a_focus(self, a):
        by = a.get("by", "class")
        ids = xdo("search", "--onlyvisible", f"--{by}", a["window"]).split()
        if not ids:
            raise ActionError(f"no visible window with {by} ~ {a['window']!r}")
        wid = ids[int(a.get("index", 0))]
        if not self.dry:
            xdo("windowactivate", "--sync", wid, timeout=10)
            active = xdo("getactivewindow").strip()
            if active != wid:
                raise ActionError(f"window {wid} activated but active window is {active}")
        return f"window {wid}"

    def a_wait(self, a):
        self.nap(float(a["seconds"]))
        return f"{a['seconds']}s"

    def a_wait_for(self, a, default_timeout=None):
        snap = self.tg.resolve(a["target"], timeout=float(a.get("timeout", default_timeout or self.o["verify_timeout"])),
                               interact=False)
        return f"{snap['role']} {snap['name']!r} box={snap['x']},{snap['y']} {snap['width']}x{snap['height']}"

    def a_assert(self, a):
        try:
            return self.a_wait_for(a, self.o["assert_timeout"])
        except ActionError as e:
            raise ActionError(f"assertion failed: {e}")

    def a_button(self, a, down):
        b = int(a.get("button", 1))
        info = ""
        if _has_xy(a):
            if down and a.get("target"):
                # recorded press annotated with the widget under it: verify it live first
                snap = self.tg.resolve(a["target"], (int(a["x"]), int(a["y"])),
                                       timeout=float(a.get("timeout", self.o["verify_timeout"])))
                info = (f" @ ({a['x']},{a['y']}) on {snap['role']} {snap['name']!r} "
                        f"box={snap['x']},{snap['y']} {snap['width']}x{snap['height']} [AT-SPI verified]")
            self.inj.move(a["x"], a["y"])
            if info:
                self.inj.verify_pointer()
        if down:
            self.inj.button_down(b)
        elif b in self.inj.buttons:
            self.inj.button_up(b)
        else:
            return f"button {b} release skipped (not pressed by this replay)"
        return f"button {b}{info}"

    def a_rawkey(self, a, down):
        ks = a.get("keysym")
        if ks is None and a.get("key"):
            ks = self.inj.keysym(a["key"])
        kc = int(a.get("keycode") or 0)
        # prefer the recorded keycode when it still produces this keysym (exact physical key)
        if ks and not (kc and self.d.keycode_to_keysym(kc, 0) == int(ks)):
            kc = self.d.keysym_to_keycode(int(ks)) or kc
        if not kc:
            raise ActionError(f"no keycode for {a.get('key') or ks}")
        if down:
            self.inj.key_down(kc)
        elif kc in self.inj.keys:
            self.inj.key_up(kc)
        else:
            return f"keycode {kc} release skipped (not pressed by this replay)"
        return f"keycode {kc}"

    # -- driver
    def run(self, actions, continue_on_error=False):
        results, ok_all = [], True
        for i, a in enumerate(actions):
            raw = bool(a.get("raw"))
            self.nap(float(a.get("wait_before", 0)))
            t0 = time.monotonic()
            res = {"i": i, "type": a["type"], "id": a.get("id") or a.get("comment")}
            try:
                res.update(ok=True, detail=self.handlers[a["type"]](a) or "")
            except (ActionError, XError, ValueError, KeyError, IndexError) as e:
                res.update(ok=False, error=str(e) or type(e).__name__)
                ok_all = False
                self.inj.release_all()  # never leave a button/key held after a failure
            res["elapsed_s"] = round(time.monotonic() - t0, 3)
            results.append(res)
            if not raw or not res["ok"] or self.verbose or a.get("target"):
                label = f"[{res['id']}] " if res["id"] else ""
                print(f"[{i:3d}] {a['type']:<11} {'ok  ' if res['ok'] else 'FAIL'} {res['elapsed_s']:6.2f}s  "
                      f"{label}{res.get('detail') or res.get('error', '')}", flush=True)
            if not res["ok"] and not continue_on_error:
                break
            self.nap(float(a.get("pause", 0 if raw else self.o["pause"])))
        return ok_all, results


def load(path, timing=True, max_gap=2.0):
    with (sys.stdin if path == "-" else open(path)) as fh:
        doc = json.load(fh)
    if isinstance(doc, list):
        return doc, {}, "actions"
    if isinstance(doc, dict) and "actions" in doc:
        return doc["actions"], doc.get("defaults", {}), "actions"
    if isinstance(doc, dict) and "events" in doc:
        if doc.get("complete") is False:
            print("warning: recording was not finalized (checkpoint file)", file=sys.stderr)
        return events_to_actions(doc, timing, max_gap), {}, "events"
    raise ValueError("expected a list of actions, {'actions': [...]} or a recorder.py capture")


def _raise_interrupt(signum, frame):
    raise KeyboardInterrupt


def main(argv=None):
    ap = argparse.ArgumentParser(description="Replay UI actions on the X11 test desktop with AT-SPI2 verification.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="See the module docstring for the action format.")
    ap.add_argument("file", nargs="?", help="action script or recorder.py capture ('-' = stdin)")
    ap.add_argument("--probe", metavar="TARGET_JSON", help="list AT-SPI widgets matching a target spec and exit")
    ap.add_argument("-n", "--dry-run", action="store_true", help="resolve and verify targets, send no input")
    ap.add_argument("--speed", type=float, default=1.0, help="divide pauses/durations by this factor")
    ap.add_argument("--continue-on-error", action="store_true")
    ap.add_argument("--require-target", action="store_true", help="refuse clicks/drags/scrolls at raw coordinates")
    ap.add_argument("--no-occlusion-check", action="store_true", help="skip the 'covered by another window' check")
    ap.add_argument("--no-timing", action="store_true", help="captures: ignore recorded gaps")
    ap.add_argument("--max-gap", type=float, default=2.0, metavar="S", help="captures: cap idle gaps (default 2s)")
    ap.add_argument("--report", metavar="FILE", help="write per-action results as JSON")
    ap.add_argument("-v", "--verbose", action="store_true", help="also log raw (captured) events")
    args = ap.parse_args(argv)
    if args.speed <= 0:
        ap.error("--speed must be > 0")

    if args.probe:
        try:
            spec = json.loads(args.probe)
        except json.JSONDecodeError as e:
            ap.error(f"--probe: {e}")
        p = Player(dict(DEFAULTS), dry_run=True, occlusion=not args.no_occlusion_check)
        try:
            snaps, truncated = p.tg.search_all(spec)
        except ActionError as e:
            print(f"error: {e}", file=sys.stderr)
            return 1
        c = p.tg._compile(spec)
        for i, s in enumerate(snaps):
            pt = (s["x"] + s["width"] // 2, s["y"] + s["height"] // 2)
            probs = p.tg._problems(s, spec, c, pt, True)
            print(f"#{i} [{s['app']}] {s['role']} {s['name']!r} box={s['x']},{s['y']} {s['width']}x{s['height']} "
                  f"states={','.join(s['states'])}  {'clickable' if not probs else 'NOT clickable: ' + '; '.join(probs)}")
        print(f"{len(snaps)} match(es){' (search truncated)' if truncated else ''}")
        return 0 if snaps else 1

    if not args.file:
        ap.error("an action file (or --probe) is required")
    try:
        actions, defaults, kind = load(args.file, not args.no_timing, args.max_gap)
    except (OSError, ValueError) as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    errs = validate(actions, defaults)
    if errs:
        print("invalid action file:\n  " + "\n  ".join(errs), file=sys.stderr)
        return 2

    player = Player({**DEFAULTS, **defaults}, args.dry_run, args.speed, not args.no_occlusion_check,
                    args.require_target, args.verbose)
    print(f"{'DRY RUN (no input sent): ' if args.dry_run else ''}{len(actions)} {kind} from {args.file} "
          f"on {os.environ.get('DISPLAY')}", flush=True)
    signal.signal(signal.SIGTERM, _raise_interrupt)
    t0, status, results, ok = time.monotonic(), 1, [], False
    try:
        ok, results = player.run(actions, args.continue_on_error)
        status = 0 if ok else 1
    except KeyboardInterrupt:
        print("interrupted", file=sys.stderr)
        status = 130
    finally:
        player.inj.release_all()
    passed = sum(1 for r in results if r["ok"])
    print(f"{'PASS' if status == 0 else 'FAIL'}: {passed}/{len(actions)} actions ok "
          f"in {time.monotonic() - t0:.2f}s", flush=True)
    if args.report:
        with open(args.report, "w") as fh:
            json.dump({"file": args.file, "kind": kind, "dry_run": args.dry_run, "ok": status == 0,
                       "status": status, "results": results}, fh, indent=2)
    return status


if __name__ == "__main__":
    sys.exit(main())
