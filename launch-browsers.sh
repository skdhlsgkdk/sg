#!/usr/bin/env bash
# Launch Chromium and Firefox on :1 with AT-SPI2 accessibility, fixed geometry and isolated profiles.
# Usage: launch-browsers.sh [chromium|firefox|all] [URL]   (default: all, local test page)
set -u
DIR="$(cd "$(dirname "$0")" && pwd)"
. "$DIR/session.env"
WHICH="${1:-all}"
URL="${2:-file://$DIR/testpage/index.html}"
PROF="$DIR/profiles"; LOG="$DIR/logs"; mkdir -p "$PROF" "$LOG"

wait_win() {  # wait_win <wm_class regex> <timeout s>
  local end=$((SECONDS + $2))
  while [ $SECONDS -lt $end ]; do
    wmctrl -lx | awk -v re="$1" '$3 ~ re {print $1; exit}' | grep . && return 0
    sleep 0.5
  done
  return 1
}

if [ "$WHICH" = all ] || [ "$WHICH" = chrome ] || [ "$WHICH" = chromium ]; then
  pkill -u "$USER" -f "[u]ser-data-dir=$PROF/chrome" 2>/dev/null; sleep 1
  rm -f "$PROF/chrome/Singleton"*
  # Google Chrome (/opt/google/chrome) is covered by an AppArmor profile that permits user
  # namespaces, so it runs WITH its sandbox. (The /usr/local Chromium build is not, and would
  # need --no-sandbox, so it is deliberately not used.)
  setsid google-chrome --user-data-dir="$PROF/chrome" --no-first-run --no-default-browser-check \
    --disable-gpu --disable-dev-shm-usage --password-store=basic \
    --disable-features=Translate,MediaRouter --disable-session-crashed-bubble --disable-infobars \
    --force-renderer-accessibility --window-position=40,60 --window-size=900,700 \
    "$URL" >"$LOG/chrome.log" 2>&1 </dev/null &
  W=$(wait_win '[Gg]oogle-chrome' 40) && echo "chrome window $W" || echo "chrome window NOT found"
  if [ -n "${W:-}" ]; then sleep 2; wmctrl -i -r "$W" -e 0,40,60,900,700; fi
fi

if [ "$WHICH" = all ] || [ "$WHICH" = firefox ]; then
  pkill -u "$USER" -f "[p]rofile $PROF/firefox" 2>/dev/null; sleep 1
  mkdir -p "$PROF/firefox"
  cat > "$PROF/firefox/user.js" <<'JS'
user_pref("browser.shell.checkDefaultBrowser", false);
user_pref("browser.startup.homepage_override.mstone", "ignore");
user_pref("browser.aboutwelcome.enabled", false);
user_pref("datareporting.policy.dataSubmissionEnabled", false);
user_pref("toolkit.telemetry.reportingpolicy.firstRun", false);
user_pref("trailhead.firstrun.didSeeAboutWelcome", true);
user_pref("browser.sessionstore.resume_from_crash", false);
user_pref("browser.tabs.warnOnClose", false);
user_pref("accessibility.force_disabled", 0);
user_pref("general.smoothScroll", false);
user_pref("browser.translations.enable", false);
user_pref("extensions.pocket.enabled", false);
user_pref("sidebar.revamp", false);
user_pref("browser.newtabpage.enabled", false);
user_pref("app.update.enabled", false);
JS
  setsid firefox --no-remote --profile "$PROF/firefox" --new-instance \
    --width 900 --height 700 "$URL" >"$LOG/firefox.log" 2>&1 </dev/null &
  W=$(wait_win '[Ff]irefox' 60) && echo "firefox window $W" || echo "firefox window NOT found"
  if [ -n "${W:-}" ]; then sleep 2; wmctrl -i -r "$W" -e 0,980,60,900,700; fi
fi
