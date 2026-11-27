#!/usr/bin/env python3
"""
recorder.py - log pointer and keyboard events on the X11 test desktop (:1) to a JSON file.

Usage
  recorder.py [-o FILE] [--no-motion] [--duration S] [--checkpoint S] [--keep-interrupt] [-v | -q]

Uses the XRecord extension (python3-xlib) to capture every core device event the X server
processes -- physical input, xdotool and XTest alike -- from all clients, without grabbing
anything or changing focus. Runs in the terminal until SIGINT (Ctrl+C), SIGTERM, SIGHUP or
--duration, then disables the XRecord context, drains the events still in flight, frees the
context and writes FILE atomically (temp file + rename). With --checkpoint S a partial file
("complete": false) is rewritten every S seconds, so a hard kill loses at most S seconds.

If recording is stopped with Ctrl+C typed on the recorded display itself, the trailing
Ctrl+C key events are dropped from the file (unless --keep-interrupt).

Output -- replay it with `player.py FILE`:
  {"format": "xfce-auto-events", "version": 1, "complete": true, "display": ":1",
   "screen": {"width": 1920, "height": 1080}, "started_at": "...Z", "stopped_at": "...Z",
   "duration_s": 12.3, "pointer_start": {"x": 10, "y": 20}, "counts": {"motion": 812, ...},
   "events": [
     {"t": 0.512, "server_time": 81234567, "type": "motion", "x": 400, "y": 300},
     {"t": 0.734, ..., "type": "button_press", "button": 1, "x": 400, "y": 300, "modifiers": []},
     {"t": 0.901, ..., "type": "button_press", "button": 5, "scroll": "down", ...},
     {"t": 1.200, ..., "type": "key_press", "keycode": 38, "keysym": 97, "key": "a",
      "char": "A", "modifiers": ["shift"], "x": 400, "y": 300}]}
"t" is seconds since the first recorded event's clock anchor, derived from the X server's
event timestamps (millisecond resolution, unaffected by delivery jitter). "keysym"/"key" are
the unshifted (level 0) symbol of the physical key; "char" is the text it produces with the
active Shift state, when printable. Buttons 4-7 are wheel steps. x/y are root coordinates;
"modifiers" is the modifier state just before the event.
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import shlex
import signal
import sys
import threading
import time

HERE = os.path.dirname(os.path.abspath(__file__))


def _load_session_env(path=os.path.join(HERE, "session.env")):
    """Adopt DISPLAY etc. written by start-desktop.sh (same rules as benchmark.py)."""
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


_load_session_env()

from Xlib import X, XK, display as xdisplay  # noqa: E402
from Xlib.ext import record  # noqa: E402
from Xlib.protocol import rq  # noqa: E402

FORMAT, VERSION = "xfce-auto-events", 1
TYPES = {X.KeyPress: "key_press", X.KeyRelease: "key_release", X.ButtonPress: "button_press",
         X.ButtonRelease: "button_release", X.MotionNotify: "motion"}
MODS = ((X.ShiftMask, "shift"), (X.LockMask, "lock"), (X.ControlMask, "ctrl"), (X.Mod1Mask, "alt"),
        (X.Mod2Mask, "mod2"), (X.Mod3Mask, "mod3"), (X.Mod4Mask, "super"), (X.Mod5Mask, "mod5"))
SCROLL = {4: "up", 5: "down", 6: "left", 7: "right"}
KEYSYM_GROUPS = ("latin1", "latin2", "latin3", "latin4", "miscellany", "xkb", "special",
                 "technical", "publishing", "greek", "cyrillic", "xf86")
CTRL_KEYS = {"Control_L", "Control_R"}


def _now_iso():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _keysym_names():
    """keysym -> name, using the same names XK.string_to_keysym() (and player.py) accept."""
    for g in KEYSYM_GROUPS:
        try:
            XK.load_keysym_group(g)
        except Exception:
            pass
    names = {}
    for k, v in vars(XK).items():
        if k.startswith("XK_") and isinstance(v, int):
            names.setdefault(v, k[3:])
    return names


def _char(ks):
    try:
        if 0x20 <= ks <= 0x7E or 0xA0 <= ks <= 0xFF:
            return chr(ks)
        if ks & 0xFF000000 == 0x01000000:
            return chr(ks & 0x00FFFFFF)
    except (ValueError, OverflowError):
        pass
    return None


def trim_interrupt(events):
    """Drop a trailing Ctrl+C (and its Control press) typed on the recorded display to stop us."""
    for i in range(len(events) - 1, -1, -1):
        e = events[i]
        if e["type"] not in ("key_press", "key_release"):
            return events, 0
        if e["type"] == "key_press" and e.get("key") in ("c", "C") and "ctrl" in e.get("modifiers", ()):
            j = i
            while j > 0 and events[j - 1]["type"] == "key_press" and events[j - 1].get("key") in CTRL_KEYS:
                j -= 1
            return events[:j], len(events) - j
    return events, 0


def write_json(path, doc):
    """Atomic write; one event per line so large captures stay diff- and grep-friendly."""
    d = os.path.dirname(os.path.abspath(path))
    os.makedirs(d, exist_ok=True)
    head = {k: v for k, v in doc.items() if k != "events"}
    evs = doc.get("events", [])
    body = json.dumps(head, indent=2)[:-2]  # strip the closing "\n}"
    if evs:
        body += ',\n  "events": [\n' + ",\n".join("    " + json.dumps(e) for e in evs) + "\n  ]\n}\n"
    else:
        body += ',\n  "events": []\n}\n'
    tmp = f"{path}.tmp{os.getpid()}"
    with open(tmp, "w") as fh:
        fh.write(body)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


class Recorder:
    def __init__(self, motion=True, verbosity=1):
        try:
            self.ctl = xdisplay.Display()  # control connection (queries, disable)
            self.rec = xdisplay.Display()  # data connection, blocked inside EnableContext
        except Exception as e:
            raise SystemExit(f"cannot open X display {os.environ.get('DISPLAY')!r}: {e}")
        if not self.rec.has_extension("RECORD"):
            raise SystemExit(f"RECORD extension not available on {self.rec.get_display_name()}")
        v = self.rec.record_get_version(1, 13)
        self.record_version = f"{v.major_version}.{v.minor_version}"
        scr = self.ctl.screen()
        self.width, self.height = scr.width_in_pixels, scr.height_in_pixels
        self.display_name = self.ctl.get_display_name()
        self.names = _keysym_names()
        self.motion, self.verbosity = motion, verbosity
        self.events, self.lock = [], threading.Lock()
        self.started, self.ended = threading.Event(), threading.Event()
        self.anchor, self.error, self.bad_packets = None, None, 0
        self.t0 = self.started_at = self.stopped_at = None
        self.duration = 0.0
        p = scr.root.query_pointer()
        self.pointer_start = {"x": p.root_x, "y": p.root_y}
        self.ctx = self.rec.record_create_context(0, [record.AllClients], [{
            "core_requests": (0, 0), "core_replies": (0, 0),
            "ext_requests": (0, 0, 0, 0), "ext_replies": (0, 0, 0, 0),
            "delivered_events": (0, 0),
            "device_events": (X.KeyPress, X.MotionNotify if motion else X.ButtonRelease),
            "errors": (0, 0), "client_started": False, "client_died": False,
        }])
        self.rec.sync()
        self.thread = threading.Thread(target=self._run, name="xrecord", daemon=True)

    # -- capture thread
    def _run(self):
        try:
            self.rec.record_enable_context(self.ctx, self._on_data)  # returns after EndOfData
            self.rec.record_free_context(self.ctx)
            self.rec.sync()
        except Exception as e:
            self.error = f"{type(e).__name__}: {e}"
        finally:
            self.ended.set()
            try:
                self.rec.close()
            except Exception:
                pass

    def _on_data(self, reply):
        try:
            if reply.category == record.StartOfData:
                self.started.set()
                return
            if reply.category != record.FromServer or reply.client_swapped:
                return
            self.started.set()
            data = reply.data
            while len(data) >= 32:
                ev, data = rq.EventField(None).parse_binary_value(data, self.rec.display, None, None)
                self._add(ev)
        except Exception:
            self.bad_packets += 1  # never let a parse error break the XRecord read loop

    def _add(self, ev):
        kind = TYPES.get(ev.type & 0x7F)
        if kind is None:
            return
        st = int(ev.time) & 0xFFFFFFFF
        if self.anchor is None:
            self.anchor = (st, round(time.monotonic() - self.t0, 3))
        delta = (st - self.anchor[0]) & 0xFFFFFFFF  # server time wraps every ~49.7 days
        if delta >= 0x80000000:
            delta = 0
        e = {"t": round(self.anchor[1] + delta / 1000.0, 3), "server_time": st, "type": kind,
             "x": int(ev.root_x), "y": int(ev.root_y)}
        if kind != "motion":
            mods = [n for m, n in MODS if ev.state & m]
            if kind.startswith("button"):
                e["button"] = int(ev.detail)
                if e["button"] in SCROLL:
                    e["scroll"] = SCROLL[e["button"]]
            else:
                kc = int(ev.detail)
                ks0 = self.ctl.keycode_to_keysym(kc, 0)
                ksl = (self.ctl.keycode_to_keysym(kc, 1) if ev.state & X.ShiftMask else 0) or ks0
                e.update(keycode=kc, keysym=ks0, key=self.names.get(ks0))
                ch = _char(ksl) if ksl and not ev.state & X.ControlMask else None
                if ch is not None:
                    e["char"] = ch
            e["modifiers"] = mods
        with self.lock:
            self.events.append(e)
        if self.verbosity >= 2 or (self.verbosity == 1 and kind != "motion"):
            print(self._fmt(e), flush=True)

    @staticmethod
    def _fmt(e):
        if e["type"] == "motion":
            what = ""
        elif "button" in e:
            what = f"button {e['button']}" + (f" ({e['scroll']})" if "scroll" in e else "")
        else:
            what = f"{e.get('key') or hex(e['keysym'])} kc={e['keycode']}" + (f" {e['char']!r}" if "char" in e else "")
        mods = "+".join(e.get("modifiers", []))
        return f"{e['t']:10.3f}  {e['type']:<14} {what:<28} @({e['x']},{e['y']}) {mods}".rstrip()

    # -- control (main thread)
    def start(self, timeout=3.0):
        self.t0, self.started_at = time.monotonic(), _now_iso()
        self.thread.start()
        if not self.started.wait(timeout):
            if not self.thread.is_alive():
                raise SystemExit(f"XRecord failed to start: {self.error}")
            self.ctl.sync()  # enable request is in flight; carry on

    def stop(self, timeout=5.0):
        if self.thread.is_alive():
            try:
                self.ctl.record_disable_context(self.ctx)  # server flushes, then sends EndOfData
                self.ctl.sync()
            except Exception as e:
                self.error = self.error or f"disable context: {e}"
            if not self.ended.wait(timeout):
                self.error = self.error or "XRecord did not end within %.0fs; trailing events may be missing" % timeout
        self.stopped_at, self.duration = _now_iso(), time.monotonic() - self.t0
        try:
            self.ctl.close()
        except Exception:
            pass

    def document(self, complete, keep_interrupt=True):
        with self.lock:
            evs = list(self.events)
        dropped = 0
        if complete and not keep_interrupt:
            evs, dropped = trim_interrupt(evs)
        counts = {}
        for e in evs:
            counts[e["type"]] = counts.get(e["type"], 0) + 1
        doc = {
            "format": FORMAT, "version": VERSION, "complete": complete,
            "display": self.display_name, "record_version": self.record_version,
            "screen": {"width": self.width, "height": self.height},
            "started_at": self.started_at, "stopped_at": self.stopped_at if complete else None,
            "duration_s": round(self.duration if complete else time.monotonic() - self.t0, 3),
            "pointer_start": self.pointer_start, "motion": self.motion,
            "event_count": len(evs), "counts": counts,
        }
        if dropped:
            doc["dropped_interrupt_events"] = dropped
        if self.bad_packets:
            doc["bad_packets"] = self.bad_packets
        if self.error:
            doc["error"] = self.error
        doc["events"] = evs
        return doc


def main(argv=None):
    ap = argparse.ArgumentParser(description="Record X11 pointer/key events (XRecord) to JSON until Ctrl+C.",
                                 formatter_class=argparse.RawDescriptionHelpFormatter,
                                 epilog="See the module docstring for the output format.")
    ap.add_argument("-o", "--output", metavar="FILE",
                    default=os.path.join(HERE, "logs", f"recording-{time.strftime('%Y%m%d-%H%M%S')}.json"),
                    help="output JSON (default: logs/recording-<timestamp>.json)")
    ap.add_argument("--no-motion", action="store_true", help="skip pointer motion (keys and buttons only)")
    ap.add_argument("--duration", type=float, default=0, metavar="S", help="stop after S seconds (0 = until signal)")
    ap.add_argument("--checkpoint", type=float, default=10, metavar="S",
                    help="rewrite a partial file every S seconds (0 = off, default 10)")
    ap.add_argument("--keep-interrupt", action="store_true", help="keep a trailing Ctrl+C typed on the display")
    g = ap.add_mutually_exclusive_group()
    g.add_argument("-v", "--verbose", action="store_true", help="also print motion events")
    g.add_argument("-q", "--quiet", action="store_true", help="print only start/stop summary")
    args = ap.parse_args(argv)

    stop = threading.Event()

    def _on_signal(signum, frame):
        stop.set()

    for s in (signal.SIGINT, signal.SIGTERM, signal.SIGHUP):
        signal.signal(s, _on_signal)

    rec = Recorder(motion=not args.no_motion, verbosity=0 if args.quiet else 2 if args.verbose else 1)
    rec.start()
    print(f"recording {'keys+buttons' if args.no_motion else 'pointer+keys'} on {rec.display_name} "
          f"(XRecord {rec.record_version}, {rec.width}x{rec.height}) -> {args.output}\n"
          f"press Ctrl+C to stop", file=sys.stderr, flush=True)

    deadline = time.monotonic() + args.duration if args.duration > 0 else None
    last_ck, ck_count = time.monotonic(), 0
    while not stop.is_set():
        stop.wait(0.2)
        if not rec.thread.is_alive():
            print(f"capture thread ended: {rec.error or 'X connection closed'}", file=sys.stderr)
            break
        if deadline and time.monotonic() >= deadline:
            break
        if args.checkpoint > 0 and time.monotonic() - last_ck >= args.checkpoint:
            last_ck = time.monotonic()
            if len(rec.events) != ck_count:
                ck_count = len(rec.events)
                try:
                    write_json(args.output, rec.document(False))
                except OSError as e:
                    print(f"checkpoint failed: {e}", file=sys.stderr)

    # finish the shutdown even if Ctrl+C is pressed again
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    rec.stop()
    doc = rec.document(True, args.keep_interrupt)
    try:
        write_json(args.output, doc)
    except OSError as e:
        print(f"error: cannot write {args.output}: {e}", file=sys.stderr)
        return 2
    counts = ", ".join(f"{k}={v}" for k, v in sorted(doc["counts"].items())) or "none"
    print(f"\nstopped after {doc['duration_s']:.1f}s: {doc['event_count']} events ({counts})"
          f"{' [dropped trailing Ctrl+C]' if doc.get('dropped_interrupt_events') else ''} -> {args.output}",
          file=sys.stderr)
    if rec.error:
        print(f"warning: {rec.error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
