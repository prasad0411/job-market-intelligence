# Job Hunt Tracker — working notes

Read this before changing anything. It is the handoff from the Nov–Dec 2026
debugging sessions and it exists so the same bugs are not reintroduced.

## What this is

A pipeline that scrapes job postings from ~1,660 ATS boards into a Google
Sheet, filters them, ranks them by H1B sponsorship record, and runs email
outreach. Entry points:

- `python3 -m aggregator` — collect jobs (runs 3x daily, ~25 min)
- `python3 -m outreach` — find contacts and send (every 2h, ~3 min)
- `scripts/scheduler.py` — the daemon that runs everything
- `scripts/watchdog.sh` — kills hung runs, reruns failures
- `scripts/cron_runner.sh` — wraps each job with logging and a timeout

## Standing rules — these are not negotiable

1. **Never delete sheet rows.** Applied and Rejected rows stay forever.
   Only rows with Status "Not Applied" may be moved, and they move to
   "Reviewed - Not Applied", never away.
2. **Snapshot before any write** to `.local/snapshots/`.
3. **Verify the append landed before removing the original.** Count rows
   before and after; abort on a mismatch.
4. **Test twice before shipping a patch.** Show a dry run before any write.
5. **Anchor patches on exact text.** Guessing which line is responsible has
   produced wrong fixes repeatedly in this codebase.

## The bug pattern that keeps recurring

Almost every production failure here has been **a mechanism that existed,
looked correct, and silently did nothing**. Not crashes — silence.

Confirmed instances:

- `kw.setdefault("timeout", 60)` never fired, because gspread passes
  `timeout=self.timeout` and that defaults to `None`. The key was always
  present, so the default never applied and **every Sheets call ran with
  no timeout**. One outreach run sat in a single SSL read for 45,873s.
  Fix: treat `None` and `0` as unset, not as a deliberate choice.
- Four separate places measured elapsed time with `time.time()`, which
  counts laptop suspend. A run with 475s of real work was killed at
  12,869s of wall clock. Fix: `time.monotonic()` everywhere, and the
  run ceiling is enforced in-process via `JOB_ACTIVE_DEADLINE`.
- `should_run_timed` only fired within a 3-minute window of the scheduled
  minute, so a sleeping laptop skipped the job for the day. Five jobs were
  silently dead for up to 7 days. Fix: catch up on the most recent missed
  slot, bounded by `max_gap`.
- `cron_runner.sh` assumed every `scripts/*` job was Python, so
  `selfcheck.sh` had **never run** since it was written.
- The watchdog reran every failure blindly, turning one expired Microsoft
  token into 68 reruns. Fix: `classify_failure` — unfixable failures
  (expired credential, missing file, bad import) alert once and stop;
  transient ones back off and give up after 5.
- Title cleaning stripped information the gates needed, three times in
  three different places: a role prefix, a trailing season, and a season
  inside brackets. `Software Engineer Intern (Summer 2027)` was cleaned to
  `Software Engineer Intern` and kept.

**The lesson:** when a safety mechanism exists, assert that it actually
fires. Do not assume it does because the code reads correctly.

## Known open issue (unresolved as of 6 Dec 2026)

The stall detector in `watchdog.sh` is still killing healthy runs. Three
aggregator runs on 6 Dec did 170s, 99s and ~0s of active work while
sleeping 5,371s and 8,264s, and were killed as "hung".

**Unverified hypothesis:** two fixes are interacting badly. The stall
detector infers "the machine slept" from a large gap since the watchdog's
own last run. But catch-up scheduling now fires missed jobs immediately on
wake, so the watchdog gap always looks normal and the sleep is invisible.
It then counts two strikes 30 minutes apart and kills.

To confirm, check whether `"machine slept"` has stopped appearing in
`.local/watchdog.log` since catch-up went in on 19 Nov:

    grep -c "machine slept" .local/watchdog.log
    grep "machine slept" .local/watchdog.log | tail -3

If it has stopped, the likely fix is to exclude the watchdog from catch-up
scheduling, since a missed watchdog tick is meaningless, which restores
honest gaps. **Verify before fixing.**

## Health checks — run these, do not skip them

    python3 -m pytest -q                      # 302 tests
    python3 -m aggregator.preflight           # wiring; must be 0 blocking
    python3 scripts/verify_fixes.py           # 13 regression checks
    python3 scripts/consistency_check.py      # 8 invariants on the sheet
    python3 scripts/stress_test.py            # ~58k generated assertions
    bash scripts/selfcheck.sh                 # runs daily at 05:00

`preflight` fails any script that is unreachable from an entry point. A new
script must be registered in `aggregator/preflight.py` or the test suite
fails — this is deliberate, it catches features that are built but never
wired in, which has happened three times.

`stress_test.py` reports ~1,200 failures on 8,000 cases. Most are malformed
input the generator invents (unclosed brackets, null bytes, 5,000-char
titles). The realistic failures have been fixed. Do not chase the number to
zero; that means over-fitting the cleaner to inputs that do not exist.

## Maintenance that runs itself

- `scripts/auto_repair.py` — runs after every aggregator write. Fixes the
  four findings each collection leaves: Job Type disagreeing with the gate,
  a Job ID sitting unread in the URL, junk titles, duplicates. Refuses to
  run if more than 120 rows would be archived.
- `scripts/rank_by_sponsorship.py` — reorders unapplied rows and renumbers
  `Sr. No.` to 1..N on every apply, not only when the order changes.
- `scripts/prune_local.py` — daily retention for logs and snapshots.
  `.local` was 130 MB before this.

## Things that are not bugs

- `selfcheck` exiting 1 means the consistency check found something. That
  is its signal, not a failure.
- `exit 143` is SIGTERM, `exit 137` is SIGKILL. Both mean something stopped
  the run on purpose. Check `CLOCK: wall / active / slept` before treating
  one as a failure — a long wall time with low active time is just sleep.
- `watchdog` writes no `cron_logs/watchdog_*.log`; it logs to
  `.local/watchdog.log`.
- Outreach finding few emails is **by design, not a break**. It writes
  LinkedIn *search* URLs, not profile URLs, because the code deliberately
  does not scrape profiles. Without a hiring manager name there is nothing
  for Hunter to look up, which is why 1,297 rows have a URL and no name.
  117 emails were sent historically, by hand, from those search links.

## Credentials

- Microsoft (outreach sending): `scripts/test_ms_auth.py` re-authenticates.
  Use the **Northeastern** account; the client ID is Microsoft Office's own
  first-party ID, which personal accounts cannot consent to. Registering a
  proper app at portal.azure.com would be more durable.
- Hunter: valid, free plan, 50 credits, currently unused.
- Apollo: returns 401, key is dead. The provider chain already defaults to
  Hunter only and documents the others as dead.
