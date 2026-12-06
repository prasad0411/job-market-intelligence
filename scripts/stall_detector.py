#!/usr/bin/env python3
"""Decide whether a module's log silence means it is hung.

Why this exists
---------------
The detector used to live in watchdog.sh and judged silence by WALL CLOCK.
It tried to excuse sleep with a heuristic: if the gap since the watchdog's
OWN last run was much larger than its 30 minute interval, assume the machine
slept and skip the kill for that round.

That heuristic cannot see the sleep that actually happens on this laptop.
macOS dark-wakes every 15-20 minutes, and the scheduler fires the watchdog
during those wakes, so the watchdog's wall gap looks perfectly normal while
the machine is asleep for 99% of it. Measured on 5-6 Dec 2026, around each
of the four kills:

    tick             wall gap   awake gap
    Dec 05 23:07:29      1812s         3s   -> "strike 1 of 2"
    Dec 05 23:24:37      1028s        17s   -> KILLED a healthy run
    Dec 06 01:07:45      1980s        33s   -> "strike 1 of 2"
    Dec 06 01:35:01      1636s        32s   -> KILLED a healthy run
    Dec 06 03:47:55      2361s        27s   -> "strike 1 of 2"
    Dec 06 04:30:05      2530s        16s   -> KILLED a healthy run
    Dec 06 11:18:57       751s        22s   -> "strike 1 of 2"
    Dec 06 11:50:19      1882s        41s   -> KILLED a healthy run

Every kill happened across two ticks totalling under a minute of awake time.
The wall gap never crossed the 2700s threshold, so the sleep was invisible
and two strikes accumulated. The old rule only detected sleeps long enough
to make the watchdog miss a tick entirely, which is the rare case.

So: stop inferring sleep, and measure the thing we actually care about.
time.monotonic() on macOS is CLOCK_UPTIME_RAW, which does not advance while
the machine is asleep (verified on this machine: 23,372s monotonic against
90,031s of wall clock since boot). Accumulate, per module, how many AWAKE
seconds have passed while its log stayed untouched. A process is hung only
if it was given real running time and still wrote nothing.

This is the same correction CLAUDE.md records for the four elapsed-time
sites, applied to the one place that still used wall clock.

No strike counter and no sleep flag: silence that spans a sleep simply does
not accumulate, so the grace is exact rather than a round of amnesty.

Run by scripts/watchdog.sh once per tick; see decide() for the logic and
tests/test_stall_detector.py for the generated sleep/wake suite.
"""
import argparse
import json
import os
import sys
import time

# Awake seconds a module may stay silent before it is considered hung.
# These modules log constantly, so 45 minutes of genuine running time with
# nothing written means stuck.
STALL_AWAKE_SECONDS = 2700

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DEFAULT_STATE = os.path.join(BASE, ".local", "stall_state.json")


def load_state(path):
    """Missing or corrupt state is a fresh start, never a kill."""
    try:
        with open(path) as f:
            state = json.load(f)
        if not isinstance(state, dict):
            return {}
        if not isinstance(state.get("modules"), dict):
            state["modules"] = {}
        return state
    except Exception:
        return {}


def save_state(path, state):
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(state, f)
        os.replace(tmp, path)
    except OSError as e:
        # A failed save must not crash the watchdog, but it must not be
        # silent either: without state the next tick starts the awake
        # budget from zero, so a real hang takes 45 more awake minutes to
        # be caught. Silence is how every bug this month stayed hidden.
        print("stall_detector: state not saved (%s): %s" % (path, e),
              file=sys.stderr)


def awake_delta(prev_uptime, uptime):
    """Awake seconds between two ticks.

    None means no previous tick, so nothing can be attributed. A reading
    that went backwards means the machine rebooted and the clock restarted;
    attribute nothing rather than guessing.
    """
    if prev_uptime is None or uptime is None:
        return 0.0
    if uptime < prev_uptime:
        return 0.0
    return float(uptime - prev_uptime)


def decide(state, uptime, observations, threshold=STALL_AWAKE_SECONDS):
    """Return (new_state, decisions).

    state         previous state dict (possibly empty)
    uptime        awake seconds since boot, from time.monotonic()
    observations  {module: {"mtime": float|None, "running": bool}}
    decisions     {module: {"verdict": ..., "silent_awake": float,
                            "awake_delta": float}}

    verdicts:
      kill     silent for `threshold` awake seconds while running
      watch    silent, but not yet for enough awake time
      ok       the log moved since the last tick
      idle     not running, or no log yet - nothing to judge
    """
    prev_modules = (state or {}).get("modules", {})
    # load_state() sanitises this, but decide() is also called
    # directly from tests, where a corrupt value crashed it.
    if not isinstance(prev_modules, dict):
        prev_modules = {}
    delta = awake_delta((state or {}).get("uptime"), uptime)

    new_modules, decisions = {}, {}
    for name, obs in observations.items():
        prev = prev_modules.get(name) or {}
        prev_mtime = prev.get("mtime")
        silent = float(prev.get("silent_awake", 0.0) or 0.0)
        mtime = obs.get("mtime")
        running = bool(obs.get("running"))

        if mtime is None or not running:
            # Nothing running to kill, or nothing written to judge it by.
            # Keep the module's mtime so the next tick can compare, but let
            # the silence go: a fresh run must start its budget at zero.
            verdict, silent = "idle", 0.0
        elif prev_mtime is None or mtime != prev_mtime:
            # The log moved (or this is the first sight of it): progress.
            verdict, silent = "ok", 0.0
        else:
            silent += delta
            if silent >= threshold:
                verdict, silent = "kill", 0.0
            else:
                verdict = "watch"

        new_modules[name] = {"mtime": mtime, "silent_awake": silent}
        decisions[name] = {"verdict": verdict, "silent_awake": silent,
                           "awake_delta": delta}

    new_state = {"uptime": uptime, "wall": time.time(),
                 "modules": new_modules}
    return new_state, decisions


def _parse_check(spec):
    """name=/path/to/log=1  ->  (name, path, running)"""
    parts = spec.split("=")
    if len(parts) != 3:
        raise argparse.ArgumentTypeError(
            "expected name=logpath=running, got %r" % spec)
    return parts[0], parts[1], parts[2].strip() in ("1", "true", "yes")


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--state", default=DEFAULT_STATE)
    ap.add_argument("--threshold", type=float, default=STALL_AWAKE_SECONDS)
    ap.add_argument("--check", action="append", type=_parse_check, default=[],
                    metavar="NAME=LOGPATH=RUNNING")
    args = ap.parse_args(argv)

    observations = {}
    for name, path, running in args.check:
        try:
            mtime = os.path.getmtime(path) if path and os.path.exists(path) else None
        except OSError:
            mtime = None
        observations[name] = {"mtime": mtime, "running": running}

    state = load_state(args.state)
    new_state, decisions = decide(state, time.monotonic(), observations,
                                  threshold=args.threshold)
    save_state(args.state, new_state)

    # One line per module for watchdog.sh to read: VERDICT name silent awake
    for name, d in decisions.items():
        print("%s %s %d %d" % (d["verdict"].upper(), name,
                               round(d["silent_awake"]), round(d["awake_delta"])))
    return 0


if __name__ == "__main__":
    sys.exit(main())
