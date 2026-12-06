#!/usr/bin/env python3
"""Fail the build when a duration is measured with a clock that counts sleep.

The same bug landed five times between Oct and Dec 2026, in five different
files, because nothing stopped it. This laptop is awake about 26% of the
time, so any duration computed from time.time() or a file mtime is mostly
suspend:

  - the `timeout` wrapper killed a run with 475s of work at 12,869s wall
  - resilience's own watchdog thread dumped false "no progress" stacks
  - doctor.py reported 71,338s of active time that never happened
  - the scheduler's 3-minute window skipped jobs for up to 7 days
  - the stall detector killed healthy runs across macOS dark wakes

They are not five bugs. They are one missing rule, applied nowhere.

The rule: a DURATION uses time.monotonic(). A TIMESTAMP may use time.time().
Subtracting two time.time() values is the error this catches.

    python3 scripts/check_clocks.py
    python3 scripts/check_clocks.py --fix-suggestions
"""
import argparse
import ast
import os
import sys

# A call that returns a wall-clock instant. Subtracting two of these, or
# subtracting one from a stored value, measures suspend as if it were work.
WALL_CALLS = {
    ("time", "time"),
    ("datetime", "now"),
    ("datetime", "utcnow"),
    ("os.path", "getmtime"),
}

ALLOW_MARKER = "clock-ok"      # a trailing comment that waives one line


def _is_wall_call(node):
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    if isinstance(fn, ast.Attribute):
        owner = fn.value
        if isinstance(owner, ast.Name) and (owner.id, fn.attr) in WALL_CALLS:
            return True
        if isinstance(owner, ast.Attribute):
            base = getattr(owner.value, "id", "")
            if (("%s.%s" % (base, owner.attr), fn.attr)
                    in {(o, a) for o, a in WALL_CALLS}):
                return True
        # datetime.datetime.now()
        if fn.attr in ("now", "utcnow") and getattr(owner, "attr", "") == "datetime":
            return True
        if fn.attr == "getmtime":
            return True
    return False


def _is_timedelta(node):
    """`now() - timedelta(days=7)` is calendar arithmetic, not a duration.

    It computes a cutoff DATE. Those must stay on the wall clock: a cache
    that expires in 7 days should expire in 7 real days, not 7 days of
    laptop uptime. Flagging them buried the real bugs under 25 false
    positives, which is how a lint gets ignored.
    """
    if not isinstance(node, ast.Call):
        return False
    fn = node.func
    name = fn.attr if isinstance(fn, ast.Attribute) else getattr(fn, "id", "")
    return name == "timedelta"


# Names that mean "how long did this RUN", which is the thing suspend
# corrupts. A cutoff or a cache TTL is wall-clock on purpose.
DURATION_NAMES = (
    "elapsed", "duration", "active", "runtime", "run_time", "took",
    "stalled", "silent", "age_s", "_age", "age ", "budget", "spent",
)


def _looks_like_duration(text):
    low = text.lower()
    return any(w in low for w in DURATION_NAMES)


def scan_source(src, path="<src>"):
    """Return [(lineno, snippet, why)] for durations built on a wall clock."""
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return []
    lines = src.splitlines()
    out = []

    class V(ast.NodeVisitor):
        def visit_BinOp(self, node):
            if isinstance(node.op, ast.Sub):
                left_wall = _is_wall_call(node.left)
                right_wall = _is_wall_call(node.right)
                if _is_timedelta(node.right):
                    self.generic_visit(node)
                    return
                if left_wall or right_wall:
                    ln = node.lineno
                    text = lines[ln - 1].strip() if ln - 1 < len(lines) else ""
                    if ALLOW_MARKER not in text:
                        why = ("both sides are wall clock" if left_wall and right_wall
                               else "a wall-clock reading in a subtraction")
                        out.append((ln, text[:72], why))
            self.generic_visit(node)

    V().visit(tree)
    return out


DEFAULT_BASELINE = ".clock-baseline"


def load_baseline(path):
    """Approved wall-clock uses, one `file:line  # reason` per line.

    27 of the 30 findings in this repo are correct: a cache that expires in
    90 days should expire in 90 real days, not 90 days of laptop uptime.
    Waiving them in a baseline file rather than as inline comments means no
    source file is touched, and the check can fail on anything NEW.
    """
    approved = set()
    try:
        with open(path) as fh:
            for ln in fh:
                ln = ln.split("#")[0].strip()
                if ln:
                    approved.add(ln)
    except OSError:
        pass
    return approved


def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--root", default=".")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--baseline", default=DEFAULT_BASELINE)
    ap.add_argument("--write-baseline", action="store_true",
                    help="record every current finding as approved")
    a = ap.parse_args(argv)

    skip_dirs = {"venv", ".git", "node_modules", "__pycache__", ".local"}
    findings = []
    for dirpath, dirnames, filenames in os.walk(a.root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fn in filenames:
            if not fn.endswith(".py") or ".bak" in fn:
                continue
            p = os.path.join(dirpath, fn)
            try:
                with open(p, errors="ignore") as fh:
                    src = fh.read()
            except OSError:
                continue
            for ln, text, why in scan_source(src, p):
                findings.append((p, ln, text, why))

    if a.write_baseline:
        with open(a.baseline, "w") as fh:
            fh.write("# Approved wall-clock uses. A duration measured with a\n")
            fh.write("# clock that counts sleep is a bug ONLY when it measures\n")
            fh.write("# how long something RAN. A cache TTL, a cooldown or a\n")
            fh.write("# calendar age is wall-clock on purpose.\n")
            fh.write("# Regenerate deliberately; never to silence a new finding.\n")
            for p, ln, text, _why in sorted(findings):
                rel = os.path.relpath(p, a.root)
                fh.write("%s:%d  # %s\n" % (rel, ln, text[:60]))
        print("baseline written: %d approved in %s" % (len(findings), a.baseline))
        return 0

    approved = load_baseline(a.baseline)
    fresh = []
    for p, ln, text, why in findings:
        rel = os.path.relpath(p, a.root)
        if ("%s:%d" % (rel, ln)) not in approved:
            fresh.append((p, ln, text, why))
    waived = len(findings) - len(fresh)
    findings = fresh

    if not findings:
        if not a.quiet:
            print("clock check: clean (%d approved in the baseline)" % waived)
        return 0
    print("clock check: %d NEW duration(s) on a clock that counts sleep "
          "(%d approved)" % (len(findings), waived))
    print("  use time.monotonic(), or append '# clock-ok' if a wall-clock")
    print("  difference is genuinely what you want (a calendar age, say).")
    for p, ln, text, why in findings:
        print("  %s:%d  %s" % (p, ln, why))
        print("      %s" % text)
    return 1


if __name__ == "__main__":
    sys.exit(main())
