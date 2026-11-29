#!/usr/bin/env python3
"""
Keep .local from growing forever.

On 29 Nov this was 130 MB of snapshots and 757 log files, none of which
anything reads after a few days. Snapshots exist so a bad write can be
undone; a month-old one cannot undo anything useful, because the sheet has
moved on. Logs exist to diagnose a failure; once the failure is fixed and
committed, the log is dead weight.

Both grow with every run, so without this they only ever get bigger.

Rules:
  - cron logs: keep the last N days, and always keep the most recent run
    of every module even if it is older, so a module that runs weekly
    still has one log to look at
  - logs from a run that FAILED are kept longer, since those are the ones
    worth reading
  - snapshots: keep the last N days, and always keep the most recent few
    regardless of age, since those are the ones an undo would use
  - never touch anything else in .local, especially tokens and locks

Dry run by default. Nothing is deleted without --apply.

    python3 scripts/prune_local.py
    python3 scripts/prune_local.py --apply
    python3 scripts/prune_local.py --apply --log-days 10 --snap-days 5
"""
import argparse
import os
import re
import sys
import time

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
LOCAL = os.path.join(BASE, ".local")
LOGS = os.path.join(LOCAL, "cron_logs")
SNAPS = os.path.join(LOCAL, "snapshots")

# module_2026-11-29_08-00.log  ->  module
MODULE = re.compile(r"^(.+?)_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}\.log$")
FAILED = re.compile(r"exit: (?!0\b)-?\d+")


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.0f%s" % (n, unit)
        n /= 1024.0
    return "%.1fTB" % n


def scan_logs(keep_days, keep_failed_days):
    """Return (delete, keep_reason) for every cron log."""
    if not os.path.isdir(LOGS):
        return [], {}
    now = time.time()
    files = []
    for n in os.listdir(LOGS):
        p = os.path.join(LOGS, n)
        if not n.endswith(".log") or not os.path.isfile(p):
            continue
        files.append((p, n, os.path.getmtime(p), os.path.getsize(p)))

    # newest run per module is always kept
    newest = {}
    for p, n, mt, _sz in files:
        m = MODULE.match(n)
        mod = m.group(1) if m else n
        if mod not in newest or mt > newest[mod][1]:
            newest[mod] = (p, mt)
    protected = {p for p, _ in newest.values()}

    delete, kept = [], {}
    for p, n, mt, sz in files:
        age_days = (now - mt) / 86400.0
        if p in protected:
            kept[p] = "newest for its module"
            continue
        if age_days <= keep_days:
            kept[p] = "recent"
            continue
        # a failed run is worth keeping longer
        if age_days <= keep_failed_days:
            try:
                with open(p, errors="ignore") as fh:
                    fh.seek(max(0, sz - 4000))
                    if FAILED.search(fh.read()):
                        kept[p] = "failed run"
                        continue
            except OSError as e:
                # Unreadable log: keep it rather than guess, and say why.
                print("    could not read %s: %s" % (os.path.basename(p), e))
                kept[p] = "unreadable, kept to be safe"
                continue
        delete.append((p, sz, age_days))
    return delete, kept


def scan_snapshots(keep_days, keep_newest):
    if not os.path.isdir(SNAPS):
        return [], {}
    now = time.time()
    files = []
    for n in os.listdir(SNAPS):
        p = os.path.join(SNAPS, n)
        if os.path.isfile(p):
            files.append((p, os.path.getmtime(p), os.path.getsize(p)))
    files.sort(key=lambda x: -x[1])
    protected = {p for p, _, _ in files[:keep_newest]}

    delete, kept = [], {}
    for p, mt, sz in files:
        age_days = (now - mt) / 86400.0
        if p in protected:
            kept[p] = "most recent"
        elif age_days <= keep_days:
            kept[p] = "recent"
        else:
            delete.append((p, sz, age_days))
    return delete, kept


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="actually delete")
    ap.add_argument("--log-days", type=int, default=14)
    ap.add_argument("--failed-log-days", type=int, default=30)
    ap.add_argument("--snap-days", type=int, default=7)
    ap.add_argument("--keep-newest-snaps", type=int, default=10)
    a = ap.parse_args()

    log_del, log_keep = scan_logs(a.log_days, a.failed_log_days)
    snap_del, snap_keep = scan_snapshots(a.snap_days, a.keep_newest_snaps)

    log_bytes = sum(sz for _p, sz, _d in log_del)
    snap_bytes = sum(sz for _p, sz, _d in snap_del)

    print("=" * 70)
    print("PRUNE .local  %s" % ("(APPLY)" if a.apply else "(dry run)"))
    print("=" * 70)
    print("  cron logs : %4d delete, %4d keep   frees %s"
          % (len(log_del), len(log_keep), human(log_bytes)))
    print("              keeping: last %dd, failed runs %dd, newest per module"
          % (a.log_days, a.failed_log_days))
    print("  snapshots : %4d delete, %4d keep   frees %s"
          % (len(snap_del), len(snap_keep), human(snap_bytes)))
    print("              keeping: last %dd, plus the newest %d"
          % (a.snap_days, a.keep_newest_snaps))
    print("  total freed: %s" % human(log_bytes + snap_bytes))

    if log_del:
        print("\n  oldest logs to go:")
        for p, sz, d in sorted(log_del, key=lambda x: -x[2])[:4]:
            print("    %-52s %5s  %.0fd" % (os.path.basename(p)[:52], human(sz), d))
    if snap_del:
        print("\n  oldest snapshots to go:")
        for p, sz, d in sorted(snap_del, key=lambda x: -x[2])[:4]:
            print("    %-52s %5s  %.0fd" % (os.path.basename(p)[:52], human(sz), d))

    if not a.apply:
        print("\n  DRY RUN - rerun with --apply to delete")
        return 0

    gone = freed = 0
    for p, sz, _d in log_del + snap_del:
        try:
            os.remove(p)
            gone += 1
            freed += sz
        except Exception as e:
            print("    could not remove %s: %s" % (os.path.basename(p), e))
    print("\n  deleted %d files, freed %s" % (gone, human(freed)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
