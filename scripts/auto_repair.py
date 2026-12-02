#!/usr/bin/env python3
"""
Fix the four things the consistency check finds after every collection.

The check reports; this repairs. Every aggregator run leaves a handful of
rows needing the same four operations, and clearing them by hand after
each run is the last manual step in the loop:

  1. Job Type disagrees with the gate     -> relabel to what the gate says
  2. Job ID is N/A but sits in the URL    -> backfill it
  3. Junk title from a board error page   -> archive
  4. A row the live gates now reject      -> archive
  5. Duplicate company+title              -> archive the later one

Rules this obeys, which is why it is safe to run unattended:
  - only ever touches rows whose Status is "Not Applied"
  - never deletes: archived rows move to "Reviewed - Not Applied"
  - snapshots the whole tab before any write
  - verifies the archive landed before removing anything from Valid
  - aborts on any count mismatch rather than guessing

Dry run by default.

    python3 scripts/auto_repair.py
    python3 scripts/auto_repair.py --apply
"""
import argparse
import csv
import datetime
import os
import re
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

SLUG = re.compile(r"/job/[^/]+/([A-Za-z0-9\-]+)_")
PROTECTED = {"applied", "rejected", "interviewing", "offer", "accepted",
             "screening", "on hold"}


def col_letter(i):
    return chr(65 + i) if i < 26 else "A" + chr(65 + i - 26)


def norm(x):
    return re.sub(r"[^a-z0-9]", "", (x or "").lower())


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--max-archive", type=int, default=120,
                    help="refuse to archive more than this in one run")
    a = ap.parse_args()

    from outreach.outreach_data import Sheets
    from aggregator.sheet_row import copy_row
    from aggregator.processors import TitleProcessor as TP
    from aggregator.title_gates import rejection_reason
    from aggregator.direct_sources import _is_junk_title, job_id_from_url

    ss = Sheets().ws.spreadsheet
    vws = ss.worksheet("Valid Entries")
    rws = ss.worksheet("Reviewed - Not Applied")
    data = vws.get_all_values()
    rev = rws.get_all_values()
    if not data or not rev:
        sys.exit("a tab came back empty - refusing to touch anything")
    vh, rh = data[0], rev[0]
    idx = {n: i for i, n in enumerate(vh) if n}

    def c(row, name):
        i = idx.get(name)
        return row[i].strip() if i is not None and len(row) > i else ""

    archive, cells, seen = [], [], {}
    for n, r in enumerate(data[1:], start=2):
        status = c(r, "Status").lower()
        if status in PROTECTED:
            # Applied and Rejected rows stay forever, untouched.
            continue
        if status != "not applied":
            continue

        title, company = c(r, "Title"), c(r, "Company")
        m = SLUG.search(c(r, "Job URL"))
        url_words = m.group(1).replace("-", " ") if m else ""
        key = (norm(company), norm(title))

        if _is_junk_title(title, company):
            archive.append((n, r, "Junk title from a board page"))
            continue
        why = rejection_reason(title) or (
            rejection_reason(url_words) if url_words else None)
        if why:
            archive.append((n, r, why))
            continue
        if key in seen:
            archive.append((n, r, "Duplicate of row %d" % seen[key]))
            continue
        seen[key] = n

        # Job Type must agree with what the gate actually says
        is_intern = TP.is_internship_role(title)[0]
        jt = c(r, "Job Type").lower()
        if jt in ("internship", "co-op", "coop", "intership") and not is_intern:
            cells.append(("Job Type", n, "Full Time"))
        elif jt == "full time" and is_intern:
            cells.append(("Job Type", n, "Internship"))

        # a Job ID sitting in the URL should not be stored as N/A
        jid = job_id_from_url(c(r, "Job URL"))
        if c(r, "Job ID").upper() in ("", "N/A") and jid:
            cells.append(("Job ID", n, jid))

    print("=" * 70)
    print("AUTO REPAIR  %s" % ("(APPLY)" if a.apply else "(dry run)"))
    print("=" * 70)
    print("  rows in Valid Entries : %d" % (len(data) - 1))
    print("  cell corrections      : %d" % len(cells))
    print("  rows to archive       : %d" % len(archive))
    for colname, n, val in cells[:8]:
        print("    %-9s row %-5d -> %s" % (colname, n, str(val)[:40]))
    if len(cells) > 8:
        print("    ... and %d more" % (len(cells) - 8))
    for n, r, why in archive[:8]:
        print("    archive row %-5d %-22s %-32s %s"
              % (n, c(r, "Company")[:22], c(r, "Title")[:32], why[:26]))
    if len(archive) > 8:
        print("    ... and %d more" % (len(archive) - 8))

    if not cells and not archive:
        print("\n  nothing to do")
        return 0
    if len(archive) > a.max_archive:
        sys.exit("\n  REFUSING: %d rows to archive exceeds the %d cap. "
                 "Something is wrong upstream; check by hand."
                 % (len(archive), a.max_archive))
    if not a.apply:
        print("\n  DRY RUN - rerun with --apply")
        return 0

    os.makedirs(".local/snapshots", exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d_%H%M%S")
    snap = ".local/snapshots/valid_autorepair_%s.csv" % stamp
    with open(snap, "w", newline="", encoding="utf-8") as fh:
        csv.writer(fh).writerows(data)
    print("\n  snapshot: %s" % snap)

    if cells:
        body = [{"range": "%s%d" % (col_letter(idx[cn]), n), "values": [[v]]}
                for cn, n, v in cells]
        for i in range(0, len(body), 150):
            vws.batch_update(body[i:i + 150], value_input_option="USER_ENTERED")
            time.sleep(1.2)
        print("  wrote %d cell corrections" % len(body))

    if archive:
        today = datetime.datetime.now().strftime("%d-%b-%Y")
        seq = len(rev)
        payload = [copy_row(vh, r, rh,
                            overrides={"Sr. No.": str(seq + i), "Reason": why,
                                       "Moved Date": today})
                   for i, (_n, r, why) in enumerate(archive)]
        rws.append_rows(payload, value_input_option="USER_ENTERED")
        time.sleep(2)
        grew = len(rws.get_all_values()) - len(rev)
        if grew != len(payload):
            sys.exit("  ABORT: archive grew by %d, expected %d. "
                     "Nothing removed from Valid Entries." % (grew, len(payload)))
        print("  verified: archive grew by %d" % grew)
        for n, _r, _w in sorted(archive, key=lambda x: -x[0]):
            vws.delete_rows(n)
            time.sleep(1.1)
        print("  archived %d rows" % len(payload))

    print("\n  done")
    return 0


if __name__ == "__main__":
    sys.exit(main())
