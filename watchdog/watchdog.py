#!/usr/bin/env python3
"""
MT5 Stack Self-Healing Watchdog for Linux + Wine + systemd.

Every CHECK seconds (default 25s):
  - App healthy? (GET /api/symbols < 3s)
  - Bridge feed fresh? (GET /api/mt5/status; all feeds stale?)
  - Algo Trading enabled in MT5? If disabled, toggles Ctrl+E via xdotool.
  - Unit stuck in a transition state? (deactivating / failed / activating
    beyond its normal startup grace window) -> FORCE RECOVERY:
      systemctl kill -s KILL -> reset-failed -> start
    For mt5-bridge this also restarts the receiver app once to flush stale
    queued order commands (prevents orphan orders executing on recovery).
  - Optional external heartbeat ping (e.g. Healthchecks.io): pings base URL
    when healthy or /fail when unhealthy.

Actions:
  - app down 3x        -> restart MT5_APP_SERVICE
  - feeds stale 2x     -> restart mt5-bridge
  - feeds stale 4x     -> full restart mt5-terminal + mt5-bridge (kills wineserver first)
"""
import json
import os
import subprocess
import time
import urllib.request

API = os.getenv("MT5_API_URL", "http://127.0.0.1:7860").rstrip("/")
APP_SERVICE = os.getenv("MT5_APP_SERVICE", "mt5-receiver")
LOG = os.getenv("MT5_LOG_PATH", "/opt/mt5/watchdog.log")
CHECK = int(os.getenv("MT5_WATCHDOG_INTERVAL", "25"))
DISPLAY = os.getenv("DISPLAY", ":99")
WINEPREFIX = os.getenv("WINEPREFIX", "/opt/mt5/prefix")
HEALTHCHECK_URL = os.getenv("HEALTHCHECK_URL", "").strip().rstrip("/")
DISPLAY_NUM = DISPLAY.lstrip(":")

# unit -> grace seconds for a legitimate "activating" startup before counting as stuck
STUCK_GRACE = {"mt5-bridge": 90, "mt5-terminal": 150}
stuck_since = {}


def log(msg):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {msg}"
    try:
        print(line, flush=True)
    except Exception:
        pass
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:
        pass


def get_json(path, timeout=3):
    try:
        with urllib.request.urlopen(API + path, timeout=timeout) as r:
            return r.status == 200, r.read()
    except Exception:
        return False, None


def ping_heartbeat(healthy):
    if not HEALTHCHECK_URL:
        return
    url = HEALTHCHECK_URL if healthy else f"{HEALTHCHECK_URL}/fail"
    try:
        urllib.request.urlopen(url, timeout=5).read()
    except Exception:
        pass


def sysctl(args):
    try:
        subprocess.run(["systemctl"] + args, timeout=30, capture_output=True)
    except Exception:
        pass


def all_stale(status_bytes):
    try:
        d = json.loads(status_bytes)
        fresh = d.get("fresh") or {}
        if not fresh:
            return True
        return not any(fresh.values())
    except Exception:
        return True


def unit_state(unit):
    try:
        r = subprocess.run(
            ["systemctl", "show", unit, "-p", "ActiveState", "-p", "SubState", "--value"],
            capture_output=True,
            timeout=10,
            text=True,
        )
        vals = (r.stdout or "").strip().splitlines()
        if len(vals) >= 2:
            return vals[0].strip(), vals[1].strip()
    except Exception:
        pass
    return None, None


def kill_wineserver_and_xlock():
    cmd = (
        f"WINEPREFIX={WINEPREFIX} /usr/bin/wineserver -k 2>/dev/null; "
        f"rm -f /tmp/.X{DISPLAY_NUM}-lock /tmp/.X11-unix/X{DISPLAY_NUM}"
    )
    subprocess.run(["bash", "-c", cmd], timeout=20, capture_output=True)


def force_recover(unit):
    log(f"{unit}: STUCK state -> FORCE RECOVERY (kill -> reset-failed -> start)")
    sysctl(["kill", "-s", "KILL", unit])
    time.sleep(3)
    sysctl(["reset-failed", unit])
    sysctl(["start", unit])
    if unit == "mt5-bridge" and APP_SERVICE:
        # Flush any stale queued order commands so recovered bridge cannot execute orphan orders
        log(f"mt5-bridge recovery -> restart {APP_SERVICE} (flush cmd queue)")
        sysctl(["restart", APP_SERVICE])
    elif unit == "mt5-terminal":
        kill_wineserver_and_xlock()
        sysctl(["restart", "mt5-bridge"])


def check_stuck_units():
    for unit, grace in STUCK_GRACE.items():
        active, sub = unit_state(unit)
        if sub in ("deactivating", "activating", "failed"):
            first = stuck_since.get(unit)
            if first is None:
                stuck_since[unit] = time.time()
                if sub == "activating":
                    log(f"{unit}: state {active}/{sub} detected (grace {grace}s)")
                else:
                    log(f"{unit}: state {active}/{sub} detected")
                continue
            elapsed = time.time() - first
            if sub == "activating" and elapsed < grace:
                continue
            if elapsed >= (30 if sub != "activating" else grace):
                force_recover(unit)
                stuck_since.pop(unit, None)
        else:
            stuck_since.pop(unit, None)


def main():
    log("=== MT5 Stack Watchdog starting (stuck-state force recovery) ===")
    app_fail = 0
    stale = 0
    while True:
        healthy = True
        try:
            check_stuck_units()

            ok, _ = get_json("/api/symbols")
            if ok:
                app_fail = 0
            else:
                healthy = False
                app_fail += 1
                log(f"app check {app_fail}/3 failed")
                if app_fail >= 3 and APP_SERVICE:
                    log(f"APP DOWN -> restart {APP_SERVICE}")
                    sysctl(["restart", APP_SERVICE])
                    app_fail = 0

            ok2, body2 = get_json("/api/mt5/status")
            if ok2 and body2 and not all_stale(body2):
                stale = 0
                try:
                    d2 = json.loads(body2)
                    src = d2.get("source") or {}
                    acc = d2.get("account") or {}
                    if src.get("trade_allowed") is False or acc.get("trade_allowed") is False:
                        log("ALGO TRADING DISABLED IN MT5 -> self-healing toggle Ctrl+E via xdotool")
                        subprocess.run(
                            [
                                "bash",
                                "-c",
                                (
                                    f"DISPLAY={DISPLAY} xdotool search --onlyvisible '' 2>/dev/null "
                                    f"| while read w; do DISPLAY={DISPLAY} xdotool key --window $w ctrl+e 2>/dev/null; done"
                                ),
                            ],
                            timeout=10,
                            capture_output=True,
                        )
                except Exception as ex:
                    log(f"trade_allowed check error: {ex}")
            else:
                healthy = False
                stale += 1
                if stale == 2:
                    log("FEEDS STALE (2x) -> restart mt5-bridge")
                    sysctl(["restart", "mt5-bridge"])
                elif stale >= 4:
                    log("FEEDS STALE (4x) -> full restart mt5-terminal + bridge")
                    subprocess.run(["pkill", "-9", "-f", "[t]erminal64"], capture_output=True)
                    kill_wineserver_and_xlock()
                    sysctl(["restart", "mt5-terminal"])
                    sysctl(["restart", "mt5-bridge"])
                    stale = 0

            ping_heartbeat(healthy)
        except Exception as e:
            log(f"watchdog loop error: {e}")
            ping_heartbeat(False)
        time.sleep(CHECK)


if __name__ == "__main__":
    main()
