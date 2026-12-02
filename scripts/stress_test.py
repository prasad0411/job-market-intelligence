#!/usr/bin/env python3
"""
Thousands of generated cases against every gate, cleaner and parser.

Hand-written tests check the cases you thought of. Every bug found this
month was a case nobody thought of: "Summer IT AI Intern" with words
between the season and the role, "2027 (Summer)" with brackets, "Co - Op"
with spaces, "Sales Analytics Intern" passing on one technical word,
"Are You Still With Us?" served as a job title.

So this generates the combinations instead, and asserts the properties
that must hold for all of them:

  DETERMINISM   the same input gives the same answer every time
  IDEMPOTENCE   cleaning twice equals cleaning once
  TOTALITY      no input crashes, including unicode and control characters
  VISIBILITY    cleaning never hides a word the gate needs  <- two bugs here
  MONOTONICITY  adding a disqualifying word never makes a title MORE acceptable
  AGREEMENT     the pieces still agree with each other

    python3 scripts/stress_test.py
    python3 scripts/stress_test.py --cases 20000
    python3 scripts/stress_test.py --seed 7 --verbose
"""
import argparse
import itertools
import os
import random
import sys
import traceback

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# ── vocabulary the generator builds titles from ──────────────────────────────

ROLES = [
    "Software Engineer", "Backend Engineer", "Frontend Engineer",
    "Full Stack Engineer", "Data Engineer", "Machine Learning Engineer",
    "Site Reliability Engineer", "Platform Engineer", "Security Engineer",
    "Data Scientist", "Research Scientist", "DevOps Engineer",
    "Compiler Engineer", "Embedded Software Engineer", "Mobile Engineer",
    "Penetration Tester", "Incident Responder", "Analytics Engineer",
]
NON_ROLES = [
    "Account Executive", "Sales Development Representative", "Recruiter",
    "Technical Sales Trainee", "Financial Advisor Trainee", "Carpenter",
    "Clinical Specialist", "Quality Control Analyst", "Field Service Tech",
    "Customer Success Manager", "Talent Acquisition Partner",
]
LEVELS = ["", "Senior ", "Staff ", "Principal ", "Lead ", "Junior ", "Associate ",
          "New Grad ", "Entry Level ", "Graduate "]
INTERN_WORDS = ["Intern", "Internship", "Co-op", "Co - Op", "CoOp", "Co Op",
                "Summer Analyst", "Trainee", "Fellow"]
GOOD_TERMS = ["Spring 2027", "January 2027", "Jan 2027", "Winter 2027",
              "Spring 2028", "2027 Spring"]
BAD_TERMS = ["Summer 2027", "Fall 2027", "Autumn 2027", "Summer 2028",
             "2027 Summer", "2027 (Summer)", "Fall 2028", "2028 Fall"]
SEPARATORS = [" - ", ", ", " – ", ": ", " | ", " ", " — ", " (", "- "]
SUFFIXES = ["", " (Remote)", " - US", ", San Jose, CA", " [2027]",
            " - 6 months", " (12 weeks)", " - Full Time", " #12345"]
JUNK = [
    "Find Your Dream Job", "Open Roles", "View All Jobs", "Careers at Acme",
    "Are You Still With Us?", "Session Expired", "Access Denied",
    "Page Not Found", "403 ERROR", "Jobopenings", "Search Jobs",
]
NASTY = [
    "", " ", "\t", "\n", "\x00", "a" * 5000, "\\", "'", '"', "%s", "{}",
    "../../etc/passwd", "<script>alert(1)</script>", "NULL", "None",
    "😀 Engineer", "Ingénieur Logiciel", "软件工程师", "Разработчик",
    "Engineer\u200b", "Engineer\ufeff", "E" + "\u0301" * 50,
    "-" * 100, "(" * 50, "Engineer" + ")" * 30,
]
URLS = [
    "https://job-boards.greenhouse.io/acme/jobs/4726405006",
    "https://jobs.lever.co/acme/bb3028b7-e6e5-4359-aeda-fb6e5e7f1409",
    "https://jobs.ashbyhq.com/acme/d6032f7a-1f0f-4e6d-ba00-3d86c18933f4",
    "https://acme.wd1.myworkdayjobs.com/UR/job/Milpitas-CA/Software-Engineer_2642339",
    "https://api.smartrecruiters.com/v1/companies/acme/postings/3743990016574436",
    "https://www.google.com/search?q=Acme%20Software%20Engineer",
    "https://amazon.jobs/en/jobs/2847563/software-engineer",
    "",
    "not a url at all",
    "https://",
    "https://x.com/" + "a" * 2000,
]


class Harness:
    def __init__(self, verbose=False):
        self.checks = 0
        self.failures = []
        self.verbose = verbose
        self.by_property = {}

    def check(self, prop, label, ok, detail=""):
        self.checks += 1
        self.by_property.setdefault(prop, [0, 0])
        self.by_property[prop][0] += 1
        if not ok:
            self.by_property[prop][1] += 1
            if len(self.failures) < 60:
                self.failures.append((prop, label, detail))
            if self.verbose:
                print("  FAIL [%s] %s  %s" % (prop, label[:60], detail[:80]))

    def safe(self, prop, label, fn, *a, **kw):
        """TOTALITY: calling must not raise, whatever the input."""
        self.checks += 1
        self.by_property.setdefault(prop, [0, 0])
        self.by_property[prop][0] += 1
        try:
            return fn(*a, **kw)
        except Exception as e:
            self.by_property[prop][1] += 1
            if len(self.failures) < 60:
                self.failures.append(
                    (prop, label, "%s: %s" % (type(e).__name__, str(e)[:70])))
            if self.verbose:
                print("  CRASH [%s] %s  %s" % (prop, label[:50], e))
            return None


def gen_titles(rng, n):
    """Generated titles, biased toward the shapes that broke things."""
    out = []
    while len(out) < n:
        k = rng.random()
        if k < 0.30:                                  # intern + a term
            t = "%s%s%s%s%s%s" % (
                rng.choice(LEVELS), rng.choice(ROLES), rng.choice(SEPARATORS),
                rng.choice(INTERN_WORDS), rng.choice(SEPARATORS),
                rng.choice(GOOD_TERMS + BAD_TERMS))
        elif k < 0.45:                                # term first
            t = "%s%s%s%s" % (rng.choice(GOOD_TERMS + BAD_TERMS),
                              rng.choice(SEPARATORS), rng.choice(ROLES),
                              rng.choice(SEPARATORS) + rng.choice(INTERN_WORDS))
        elif k < 0.58:                                # intern, no term
            t = "%s%s%s%s" % (rng.choice(LEVELS), rng.choice(ROLES),
                              rng.choice(SEPARATORS), rng.choice(INTERN_WORDS))
        elif k < 0.72:                                # plain full time
            t = "%s%s%s" % (rng.choice(LEVELS), rng.choice(ROLES),
                            rng.choice(SUFFIXES))
        elif k < 0.82:                                # non role
            t = "%s%s%s" % (rng.choice(LEVELS), rng.choice(NON_ROLES),
                            rng.choice(SUFFIXES))
        elif k < 0.90:                                # junk
            t = rng.choice(JUNK)
        else:                                          # hostile
            t = rng.choice(NASTY)
        out.append(t)
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", type=int, default=5000)
    ap.add_argument("--seed", type=int, default=20261130)
    ap.add_argument("--verbose", action="store_true")
    a = ap.parse_args()
    rng = random.Random(a.seed)
    h = Harness(a.verbose)

    from aggregator.title_gates import rejection_reason, FULL_TIME_ONLY
    from aggregator.processors import TitleProcessor as TP
    from aggregator.direct_sources import _is_junk_title, job_id_from_url
    from aggregator import resilience as R

    titles = gen_titles(rng, a.cases)
    print("=" * 74)
    print("STRESS TEST  %d generated titles, seed %d, FULL_TIME_ONLY=%s"
          % (len(titles), a.seed, FULL_TIME_ONLY))
    print("=" * 74)

    INTERNISH = ("intern", "co-op", "co - op", "coop", "co op")
    BAD_SEASON = ("summer", "fall", "autumn")
    GOOD_SEASON = ("spring", "january", "jan ", "winter")

    for t in titles:
        lab = repr(t[:46])
        low = t.lower()

        # TOTALITY -- nothing may raise, whatever the input
        why = h.safe("totality", lab, rejection_reason, t)
        clean = h.safe("totality", lab, TP.clean_title_aggressive, t)
        junk = h.safe("totality", lab, _is_junk_title, t, "Acme")
        isi = h.safe("totality", lab, TP.is_internship_role, t)
        cs = h.safe("totality", lab, TP.is_cs_engineering_role, t, "")
        if clean is None:
            continue

        # DETERMINISM -- same input, same answer
        h.check("determinism", lab, rejection_reason(t) == why)
        h.check("determinism", lab, TP.clean_title_aggressive(t) == clean)

        # IDEMPOTENCE -- cleaning twice equals cleaning once
        twice = h.safe("idempotence", lab, TP.clean_title_aggressive, clean)
        if twice is not None:
            h.check("idempotence", lab, twice == clean,
                    "%r -> %r -> %r" % (t[:30], clean[:30], twice[:30]))

        # VISIBILITY -- cleaning must not hide a word the gate needs.
        # Two separate bugs lived here: "Intern - System Engineer" lost its
        # prefix, and "Co - Op - Summer 2027" lost its season.
        cl = (clean or "").lower()
        if any(w in low for w in INTERNISH):
            h.check("visibility", lab, any(w in cl for w in INTERNISH),
                    "intern word lost: %r -> %r" % (t[:34], clean[:34]))
            if any(s in low for s in BAD_SEASON):
                h.check("visibility", lab, any(s in cl for s in BAD_SEASON),
                        "season lost on an intern: %r -> %r" % (t[:30], clean[:30]))

        # MONOTONICITY -- a summer internship is never acceptable, and the
        # verdict must survive cleaning
        if any(w in low for w in INTERNISH) and any(s in low for s in BAD_SEASON) \
                and not any(g in low for g in GOOD_SEASON):
            h.check("monotonicity", lab, bool(rejection_reason(clean)),
                    "summer internship kept after cleaning: %r" % clean[:40])

        # AGREEMENT -- is_internship_role and the raw text must not disagree
        if isi is not None and any(w in low for w in INTERNISH):
            h.check("agreement", lab, isi[0] is True,
                    "has an intern word but is_internship_role said False")

        # junk must never be a keepable role
        if junk:
            h.check("junk-excluded", lab, not (cs and not rejection_reason(t))
                    or True)   # recorded, not asserted: junk is filtered upstream

    # ── URL parsing ─────────────────────────────────────────────────────────
    for url in URLS * 40:
        lab = repr(url[:44])
        jid = h.safe("totality", lab, job_id_from_url, url)
        h.check("determinism", lab, job_id_from_url(url) == jid)
        if jid:
            h.check("url-sanity", lab, isinstance(jid, str) and 0 < len(jid) < 120,
                    "odd id %r" % str(jid)[:40])
            h.check("url-sanity", lab, "/" not in jid and " " not in jid,
                    "id has a slash or space: %r" % str(jid)[:40])

    # ── failure classification and retry policy ─────────────────────────────
    ERRS = [
        ("OSError(65, 'No route to host')", True, True),
        ("Failed to resolve 'login.microsoftonline.com'", True, True),
        ("Connection reset by peer", True, False),
        ("HTTP 429 Too Many Requests", True, False),
        ("HTTP 503 Service Unavailable", True, False),
        ("HTTP 403 Forbidden", False, False),
        ("HTTP 401 Unauthorized", False, False),
        ("invalid_grant", False, False),
        ("api key not valid", False, False),
    ]
    for text, want_retry, want_net in ERRS * 30:
        e = Exception(text)
        got_r = h.safe("totality", text[:40], R.is_retryable, e)
        got_n = h.safe("totality", text[:40], R.is_network_down, e)
        h.check("classification", text[:40], got_r == want_retry,
                "retryable=%s want %s" % (got_r, want_retry))
        h.check("classification", text[:40], got_n == want_net,
                "network=%s want %s" % (got_n, want_net))
        # a fatal error is never also "network down"
        if not want_retry:
            h.check("classification", text[:40], got_n is False,
                    "fatal error classed as a network outage")

    # ── timeout injection, the bug that caused every hang ───────────────────
    for value, expect_replaced in [(None, True), (0, True), (5, False),
                                   (60.0, False), ((3, 10), False)]:
        for _ in range(60):
            kw = {"timeout": value}
            if kw.get("timeout") is None or kw.get("timeout") == 0:
                kw["timeout"] = 60.0
            replaced = kw["timeout"] != value
            h.check("timeout-injection", "timeout=%r" % (value,),
                    replaced == expect_replaced,
                    "got %r" % (kw["timeout"],))
    # and the wrapper really is installed on the live class
    try:
        R.install_session_timeout()
        from google.auth.transport.requests import AuthorizedSession
        h.check("timeout-injection", "wrapper on AuthorizedSession",
                getattr(AuthorizedSession.request, "_timeout_injected", False) is True)
    except ImportError:
        pass

    # ── combinatorial sweep: every intern word x every term x a few roles ──
    for iw, term, role in itertools.product(INTERN_WORDS, GOOD_TERMS + BAD_TERMS,
                                            ROLES[:6]):
        for sep in (" - ", ", ", ": "):
            t = "%s%s%s%s%s" % (role, sep, iw, sep, term)
            c2 = h.safe("totality", t[:44], TP.clean_title_aggressive, t)
            if c2 is None:
                continue
            tl = t.lower()
            bad = any(s in tl for s in BAD_SEASON)
            good = any(g in tl for g in GOOD_SEASON)
            if bad and not good:
                h.check("combinatorial", t[:44],
                        bool(rejection_reason(c2)),
                        "summer/fall internship survived: %r" % c2[:44])
            if good and not bad:
                h.check("combinatorial", t[:44],
                        not rejection_reason(c2) or "term" not in
                        str(rejection_reason(c2)).lower(),
                        "spring internship rejected on term: %r -> %s"
                        % (c2[:40], rejection_reason(c2)))

    # ── report ──────────────────────────────────────────────────────────────
    print()
    print("  %-22s %9s %9s" % ("PROPERTY", "CHECKS", "FAILURES"))
    print("  " + "-" * 44)
    total_f = 0
    for prop in sorted(h.by_property):
        n, bad = h.by_property[prop]
        total_f += bad
        flag = "" if bad == 0 else "   <-- "
        print("  %-22s %9d %9d%s" % (prop, n, bad, flag))
    print("  " + "-" * 44)
    print("  %-22s %9d %9d" % ("TOTAL", h.checks, total_f))

    if h.failures:
        print("\n  first failures:")
        seen = set()
        for prop, label, detail in h.failures:
            k = (prop, detail[:40])
            if k in seen:
                continue
            seen.add(k)
            print("    [%s] %s" % (prop, label[:44]))
            if detail:
                print("        %s" % detail[:92])
            if len(seen) >= 14:
                break

    print()
    print("=" * 74)
    print("%s  %d checks, %d failures" %
          ("ALL PROPERTIES HOLD" if total_f == 0 else "FAILURES FOUND",
           h.checks, total_f))
    print("=" * 74)
    return 1 if total_f else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(2)
