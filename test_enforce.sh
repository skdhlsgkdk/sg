#!/usr/bin/env bash
# End-to-end test: baseline -> induce drift -> check detects -> enforce fixes -> check clean.
set -u
cd "$(dirname "$0")"
. ./session.env
BENCH="$PWD/test-benchmark.json"
PASS=0; FAIL=0
ok()   { echo "PASS: $*"; PASS=$((PASS+1)); }
bad()  { echo "FAIL: $*"; FAIL=$((FAIL+1)); }
expect() { local want=$1; shift; "$@"; local rc=$?; [ "$rc" = "$want" ] && ok "$* (rc=$rc)" || bad "$* (rc=$rc, want $want)"; }
geom() { python3 - "$1" <<'PY'
import sys; sys.path.insert(0, ".")
import benchmark as b
i = b.X11().info(int(sys.argv[1], 0))
print(i["x"], i["y"], i["width"], i["height"], i["desktop"], ",".join(s for s in i["state"] if s != "focused"))
PY
}

# --- test windows: a plain X11 xterm and a GTK app (AT-SPI buttons) ---
pkill -u "$USER" -f 'xterm -T bench-test' 2>/dev/null
pkill -u "$USER" -x xfce4-appfinder 2>/dev/null
sleep 0.5
setsid xterm -T bench-test -xrm 'XTerm*allowTitleOps: false' -geometry 100x30+300+200 -e sleep 100000 \
  >/dev/null 2>&1 </dev/null &
setsid xfce4-appfinder --disable-server >/dev/null 2>&1 </dev/null &
XT=$(xdotool search --sync --limit 1 --name '^bench-test$')
# pick the WM-managed toplevel (xdotool --class also matches GTK's 10x10 leader window)
AF=""
for i in $(seq 1 30); do
  h=$(wmctrl -lx | awk '$3 ~ /xfce4-appfinder/ {print $1; exit}')
  [ -n "$h" ] && { AF=$(printf '%d' "$h"); break; }; sleep 0.5
done
sleep 3   # let windows settle and register with AT-SPI
[ -n "$AF" ] && xdotool windowmove "$AF" 1000 150 && sleep 1
echo "xterm=$XT appfinder=${AF:-none}"

echo "### capture baseline"
python3 benchmark.py capture -b "$BENCH" | head -3
BASE_XT=$(geom "$XT"); echo "xterm baseline: $BASE_XT"
[ -n "$AF" ] && { BASE_AF=$(geom "$AF"); echo "appfinder baseline: $BASE_AF"; }

echo; echo "### 0. no drift right after capture"
expect 0 python3 benchmark.py check -b "$BENCH"

echo; echo "### 1. move xterm (the core requirement)"
xdotool windowmove "$XT" 1100 600; sleep 0.7
echo "xterm moved to: $(geom "$XT")"
expect 1 python3 benchmark.py check -b "$BENCH"
expect 0 python3 benchmark.py enforce -b "$BENCH"
[ "$(geom "$XT")" = "$BASE_XT" ] && ok "xterm geometry restored exactly: $(geom "$XT")" || bad "xterm now $(geom "$XT"), want $BASE_XT"
expect 0 python3 benchmark.py check -b "$BENCH"

if [ -n "$AF" ]; then
  echo; echo "### 2. move+resize GTK window (its AT-SPI buttons drift with it)"
  xdotool windowmove "$AF" 200 500; xdotool windowsize "$AF" 900 400; sleep 1.5
  echo "appfinder now: $(geom "$AF")"
  expect 1 python3 benchmark.py check -b "$BENCH"
  expect 0 python3 benchmark.py enforce -b "$BENCH"
  [ "$(geom "$AF")" = "$BASE_AF" ] && ok "appfinder restored exactly" || bad "appfinder now $(geom "$AF"), want $BASE_AF"
fi

echo; echo "### 3. state drift: maximize + move to workspace 2 + minimize"
wmctrl -i -r "$XT" -b add,maximized_vert,maximized_horz; sleep 0.5
wmctrl -i -r "$XT" -t 1; sleep 0.5
xdotool windowminimize "$XT"; sleep 1
echo "xterm now: $(geom "$XT")"
expect 1 python3 benchmark.py check -b "$BENCH"
expect 0 python3 benchmark.py enforce -b "$BENCH"
[ "$(geom "$XT")" = "$BASE_XT" ] && ok "xterm state+geometry restored: $(geom "$XT")" || bad "xterm now $(geom "$XT"), want $BASE_XT"

echo; echo "### 4. function API: enforce_benchmark() returns compliant"
xdotool windowmove "$XT" 50 900; sleep 0.7
python3 -c "
import sys; sys.path.insert(0,'.')
from benchmark import enforce_benchmark
r = enforce_benchmark('$BENCH')
print('drift_before=%s compliant=%s actions=%s' % (r['before']['drift'], r['compliant'], [a.get('actions') for a in r['actions']]))
sys.exit(0 if r['before']['drift'] and r['compliant'] else 1)" && ok "enforce_benchmark() detected and fixed" || bad "enforce_benchmark()"

echo; echo "RESULT: $PASS passed, $FAIL failed"
[ "$FAIL" = 0 ]
