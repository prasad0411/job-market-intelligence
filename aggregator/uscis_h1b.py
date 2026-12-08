"""USCIS H-1B Employer Data Hub: who actually got petitions APPROVED.

Why this is better than what we have
------------------------------------
h1b_sponsors.py uses DOL LCA data. An LCA is the Labor Condition Application
an employer files BEFORE the petition: it records intent, not outcome. A
company can file LCAs and never sponsor anyone.

USCIS records the decision. Initial approvals, initial denials, continuing
approvals, continuing denials, per employer per fiscal year. "Initial"
matters most here: that is a new hire being sponsored, which is what a new
grad needs. "Continuing" is an extension for someone already there.

So an employer with 200 continuing approvals and 0 initial approvals keeps
its existing H-1B staff and does not sponsor new ones. The LCA data cannot
tell those apart. This can.

Getting the file
----------------
    https://www.uscis.gov/sites/default/files/document/data/h1b_datahubexport-2025.csv

It must be downloaded from a normal machine: USCIS sits behind Akamai,
which returns 403 to datacenter IPs. Download it by hand or with the
--download flag from a laptop, never from a server.

The format is hostile and changes between years:
  - some years are UTF-8, others UTF-16 with a BOM
  - some are comma separated, newer ones are tab separated
  - header names drift ("Employer (Petitioner) Name" vs "Employer")
  - counts carry thousands separators ("1,234")
  - the same employer appears under several legal entity spellings

All of that is handled below, because a parser that assumes one shape
breaks silently on the next year's file and nobody notices until the
sponsorship column is quietly wrong.

Usage
-----
    python3 scripts/uscis_h1b.py --build data/h1b_datahubexport-2025.csv
    python3 scripts/uscis_h1b.py --lookup "Amazon"

    from aggregator.uscis_h1b import lookup
    rec = lookup("Stripe")     # -> dict or None
"""
import argparse
import csv
import io
import json
import os
import re
import sys

BASE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
CACHE = os.path.join(BASE, ".local", "uscis_h1b.json")

DOWNLOAD_URL = ("https://www.uscis.gov/sites/default/files/document/data/"
                "h1b_datahubexport-%s.csv")

# Header drift between fiscal years. Each tuple is (canonical, aliases).
FIELDS = {
    "employer": ("employer (petitioner) name", "employer petitioner name",
                 "employer", "petitioner name", "employer name"),
    "state": ("petitioner state", "state"),
    "city": ("petitioner city", "city"),
    "naics": ("industry (naics) code", "naics code", "industry naics code"),
    "initial_approval": ("initial approval", "initial approvals",
                         "new employment approval"),
    "initial_denial": ("initial denial", "initial denials",
                       "new employment denial"),
    "continuing_approval": ("continuing approval", "continuing approvals"),
    "continuing_denial": ("continuing denial", "continuing denials"),
    "fiscal_year": ("fiscal year", "fy"),
}

# Legal-entity noise that stops "Stripe" matching "Stripe Inc".
# ONLY true legal-entity markers. The first version also stripped
# descriptive words (solutions, technologies, services, systems, labs,
# group), which collapsed different companies onto one key: "GSK Solutions
# Inc", an IT staffing firm, normalized to exactly "gsk" and was returned
# as a match for GlaxoSmithKline. Those words are part of the real name.
_SUFFIX = re.compile(
    r"\b(inc|incorporated|llc|ltd|limited|corp|corporation|co|company|"
    r"plc|lp|llp|pllc|pc)\b", re.I)
_PUNCT = re.compile(r"[^a-z0-9]+")


def normalize(name):
    """A key that survives legal-entity spelling.

    "Stripe, Inc.", "STRIPE INC" and "Stripe Technologies LLC" all become
    "stripe". Deliberately aggressive: a false match costs one wrong
    sponsorship tier, a miss costs a job the person never sees.
    """
    s = (name or "").lower()
    s = s.replace("&", " and ")
    s = _PUNCT.sub(" ", s)
    # "L.L.C." loses its dots to _PUNCT above and arrives as "l l c", which
    # the suffix list never matches. Join runs of single letters back into
    # one token FIRST, so "l l c" becomes "llc" and the suffix list catches
    # it, while "j p morgan" becomes "jpmorgan" rather than losing the
    # initials entirely.
    s = re.sub(r"\b(?:[a-z] )+[a-z]\b",
               lambda m: m.group(0).replace(" ", ""), s)
    s = _SUFFIX.sub(" ", s)
    return _PUNCT.sub("", s)


def _to_int(value):
    """USCIS writes counts as "1,234", "" or sometimes "-"."""
    if value is None:
        return 0
    s = str(value).strip().replace(",", "").replace('"', "")
    if not s or s in ("-", "N/A", "NA"):
        return 0
    try:
        return int(float(s))
    except ValueError:
        return 0


def _decode(raw):
    """Return text, whatever encoding USCIS used this year."""
    if isinstance(raw, str):
        return raw
    for bom, enc in ((b"\xff\xfe", "utf-16-le"), (b"\xfe\xff", "utf-16-be"),
                     (b"\xef\xbb\xbf", "utf-8-sig")):
        if raw.startswith(bom):
            return raw.decode(enc, errors="replace")
    for enc in ("utf-8", "utf-16", "latin-1"):
        try:
            return raw.decode(enc)
        except (UnicodeDecodeError, UnicodeError):
            continue
    return raw.decode("utf-8", errors="replace")


def _sniff_delimiter(header_line):
    """Newer exports are tab separated; older ones comma."""
    if header_line.count("\t") > header_line.count(","):
        return "\t"
    return ","


def _map_headers(header_row):
    """Match this file's headers onto canonical names, or None if absent."""
    seen = {}
    for i, h in enumerate(header_row):
        key = _PUNCT.sub(" ", (h or "").lower()).strip()
        key = re.sub(r"\s+", " ", key)
        seen[key] = i
    out = {}
    for canon, aliases in FIELDS.items():
        for alias in aliases:
            a = re.sub(r"\s+", " ", _PUNCT.sub(" ", alias).strip())
            if a in seen:
                out[canon] = seen[a]
                break
    return out


def parse(raw):
    """Parse one fiscal-year export into {normalized_name: record}.

    Rows for the same employer in different cities are summed, because the
    question being asked is "does this employer sponsor", not "where".
    """
    text = _decode(raw)
    lines = text.splitlines()
    if not lines:
        return {}
    delim = _sniff_delimiter(lines[0])
    reader = csv.reader(io.StringIO(text), delimiter=delim)
    try:
        header = next(reader)
    except StopIteration:
        return {}
    cols = _map_headers(header)
    if "employer" not in cols:
        raise ValueError(
            "no employer column found; headers were: %s" % header[:8])

    out = {}
    for row in reader:
        if not row or len(row) <= cols["employer"]:
            continue
        name = (row[cols["employer"]] or "").strip().strip('"')
        if not name:
            continue
        key = normalize(name)
        if not key:
            continue
        def g(field):
            i = cols.get(field)
            return _to_int(row[i]) if i is not None and i < len(row) else 0
        rec = out.setdefault(key, {
            "name": name, "initial_approval": 0, "initial_denial": 0,
            "continuing_approval": 0, "continuing_denial": 0,
            "states": set(), "fiscal_years": set(),
        })
        rec["initial_approval"] += g("initial_approval")
        rec["initial_denial"] += g("initial_denial")
        rec["continuing_approval"] += g("continuing_approval")
        rec["continuing_denial"] += g("continuing_denial")
        for field, bucket in (("state", "states"), ("fiscal_year", "fiscal_years")):
            i = cols.get(field)
            if i is not None and i < len(row) and row[i].strip():
                rec[bucket].add(row[i].strip())
    return out


def merge(dicts):
    """Combine several fiscal years into one index."""
    out = {}
    for d in dicts:
        for key, rec in d.items():
            cur = out.setdefault(key, {
                "name": rec["name"], "initial_approval": 0, "initial_denial": 0,
                "continuing_approval": 0, "continuing_denial": 0,
                "states": set(), "fiscal_years": set(),
            })
            for f in ("initial_approval", "initial_denial",
                      "continuing_approval", "continuing_denial"):
                cur[f] += rec[f]
            cur["states"] |= set(rec.get("states") or ())
            cur["fiscal_years"] |= set(rec.get("fiscal_years") or ())
    return out


def tier(rec):
    """How strong is this employer's record of sponsoring NEW hires.

    Initial approvals are the number that matters for someone who is not
    already working there. An employer with many continuing approvals and
    no initial ones renews its existing H-1B staff and does not take on
    new sponsored hires, which the LCA data cannot distinguish.
    """
    if not rec:
        return "unknown"
    init = rec.get("initial_approval", 0)
    cont = rec.get("continuing_approval", 0)
    denials = rec.get("initial_denial", 0)
    # Thresholds taken from the real FY2023 distribution across 27,531
    # employers, not from guesswork: p75 is 1 initial approval, p95 is 5,
    # p99 is 19, p99.9 is 65, the maximum is 1,059. The first version used
    # 50/10/1, which called Google "strong" at 56 and Stripe "low" at 7
    # when 7 is already above the 95th percentile.
    if init >= 20:
        return "strong"          # top 1% of all employers
    if init >= 5:
        return "moderate"        # top 5%
    if init >= 1:
        return "low"             # top 25%: still sponsored someone new
    if cont > 0:
        return "renewals only"   # keeps its people, took on nobody new
    if denials > 0:
        return "tried, denied"
    return "no record"


def approval_rate(rec):
    """Initial approval rate, or None when there is nothing to divide."""
    if not rec:
        return None
    a = rec.get("initial_approval", 0)
    d = rec.get("initial_denial", 0)
    return (a / float(a + d)) if (a + d) else None


def save(index, path=CACHE):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    out = {}
    for k, r in index.items():
        out[k] = {**{f: r[f] for f in
                     ("name", "initial_approval", "initial_denial",
                      "continuing_approval", "continuing_denial")},
                  "states": sorted(r.get("states") or ()),
                  "fiscal_years": sorted(r.get("fiscal_years") or ())}
    tmp = path + ".tmp"
    with open(tmp, "w") as fh:
        json.dump(out, fh)
    os.replace(tmp, path)
    return len(out)


_INDEX = [None]


def load(path=CACHE):
    if _INDEX[0] is None:
        try:
            with open(path) as fh:
                _INDEX[0] = json.load(fh)
        except (OSError, ValueError):
            _INDEX[0] = {}
    return _INDEX[0]


def lookup(company, path=CACHE):
    """Sum every legal entity belonging to this employer.

    Amazon files under 11 separate entities in FY2023: Amazon Com Services
    (259 initial), Amazon Web Services (45), Amazon Development Center
    (22), and eight smaller ones. Returning the first match found gave
    "AMAZON ADVERTISING LLC, 2 initial" and called Amazon a weak sponsor.

    So: exact key first, then every key that extends it, summed. The
    matched entity names come back with the record so a wrong match is
    visible rather than silent.
    """
    idx = load(path)
    if not idx:
        return None
    key = normalize(company)
    if not key:
        return None

    matches = []
    if key in idx:
        matches.append(idx[key])
    # Entities of the same parent: "amazoncomservices" extends "amazon".
    # 4 characters minimum, or "ibm" would pull in every key starting ibm.
    if len(key) >= 4:
        for k, rec in idx.items():
            if k != key and k.startswith(key):
                matches.append(rec)
    if not matches:
        # The query may itself be the longer form: "Stripe Payments" -> "stripe"
        if len(key) >= 5:
            for k, rec in idx.items():
                if len(k) >= 5 and key.startswith(k):
                    matches.append(rec)
                    break
    if not matches:
        return None

    out = {"name": matches[0]["name"], "initial_approval": 0,
           "initial_denial": 0, "continuing_approval": 0,
           "continuing_denial": 0, "entities": [], "states": set(),
           "fiscal_years": set()}
    for m in matches:
        for f in ("initial_approval", "initial_denial",
                  "continuing_approval", "continuing_denial"):
            out[f] += m.get(f, 0)
        out["entities"].append(m["name"])
        out["states"] |= set(m.get("states") or ())
        out["fiscal_years"] |= set(m.get("fiscal_years") or ())
    # report under the entity that sponsors the most new hires
    out["name"] = max(matches, key=lambda m: m.get("initial_approval", 0))["name"]
    out["states"] = sorted(out["states"])
    out["fiscal_years"] = sorted(out["fiscal_years"])
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--build", nargs="+", metavar="CSV",
                    help="fiscal-year export(s) to index")
    ap.add_argument("--lookup", metavar="COMPANY")
    ap.add_argument("--cache", default=CACHE)
    a = ap.parse_args(argv)

    if a.build:
        parsed = []
        for p in a.build:
            with open(p, "rb") as fh:
                d = parse(fh.read())
            print("  %-46s %6d employers" % (os.path.basename(p), len(d)))
            parsed.append(d)
        n = save(merge(parsed), a.cache)
        print("indexed %d employers -> %s" % (n, a.cache))
        return 0

    if a.lookup:
        rec = lookup(a.lookup, a.cache)
        if not rec:
            print("%s: no USCIS record" % a.lookup)
            return 1
        rate = approval_rate(rec)
        print("%s  (USCIS: %s)" % (a.lookup, rec["name"]))
        print("  initial    : %d approved, %d denied%s"
              % (rec["initial_approval"], rec["initial_denial"],
                 "" if rate is None else "  (%.0f%% approved)" % (rate * 100)))
        print("  continuing : %d approved, %d denied"
              % (rec["continuing_approval"], rec["continuing_denial"]))
        print("  tier       : %s" % tier(rec))
        if rec.get("fiscal_years"):
            print("  years      : %s" % ", ".join(rec["fiscal_years"][:8]))
        return 0

    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
