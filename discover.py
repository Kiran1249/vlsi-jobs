"""
Finds chip companies with a public job feed (Greenhouse, Lever, Ashby, Workday)
from the candidate list in candidates.json, and keeps the ones that have VLSI jobs.

  py discover.py            probe every candidate not already in config.json, print hits
  py discover.py --add      ...and add the hits to config.json

The cloud scan runs discover() once a day and remembers the hits in jobs.db,
so new companies start being scanned without anyone editing config.json.
"""
import json
import os
import re
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor

ROOT = os.path.dirname(os.path.abspath(__file__))
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VLSIJobHunter/1.0"
VLSI_RE = re.compile(r"\b(vlsi|asic|soc|rtl|fpga|silicon|chip|verification|physical design|dft|analog|mixed[- ]signal|"
                     r"layout|sta\b|timing|post[- ]silicon|validation|hardware|cad|semiconductor|design engineer)", re.I)


def _get(url, body=None, timeout=12):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers={"User-Agent": UA, "Content-Type": "application/json",
                                                          "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def probe_board(kind, token):
    """Return (job_count, vlsi_titles) or None."""
    try:
        if kind == "greenhouse":
            jobs = [j["title"] for j in _get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs")["jobs"]]
        elif kind == "lever":
            d = _get(f"https://api.lever.co/v0/postings/{token}?mode=json")
            if not isinstance(d, list):
                return None
            jobs = [j["text"] for j in d]
        elif kind == "ashby":
            jobs = [j["title"] for j in _get(f"https://api.ashbyhq.com/posting-api/job-board/{token}")["jobs"]]
        else:
            return None
    except Exception:
        return None
    if not jobs:
        return None
    return len(jobs), [t for t in jobs if VLSI_RE.search(t)]


def probe_workday(tenant, wd, site):
    try:
        d = _get(f"https://{tenant}.{wd}.myworkdayjobs.com/wday/cxs/{tenant}/{site}/jobs",
                 {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": "engineer"})
    except Exception:
        return None
    jobs = [j["title"] for j in d.get("jobPostings", [])]
    if not d.get("total") and not jobs:
        return None
    return d.get("total", len(jobs)), [t for t in jobs if VLSI_RE.search(t)]


def candidates():
    with open(os.path.join(ROOT, "candidates.json"), encoding="utf-8") as f:
        return json.load(f)


def known_keys(sources):
    keys = set()
    for s in sources:
        keys.add(s["company"].lower())
        keys.add((s["type"], (s.get("token") or s.get("tenant") or "").lower()))
    return keys


WORKDAY_PER_DAY = 40  # Workday limits requests, so only some guesses are tried each day


def discover(sources, min_vlsi=1, workers=12):
    """Probe candidates that aren't scanned yet. Returns a list of new source dicts."""
    known = known_keys(sources)
    tasks = []
    for c in candidates():
        name = c["company"]
        if name.lower() in known:
            continue
        for kind in ("greenhouse", "lever", "ashby"):
            for tok in c.get(kind, []):
                if (kind, tok.lower()) not in known:
                    tasks.append((name, {"type": kind, "company": name, "token": tok}))
        for wd in c.get("workday", []):  # "tenant/wdN/site"
            tenant, w, site = wd.split("/")
            if ("workday", tenant.lower()) not in known:
                tasks.append((name, {"type": "workday", "company": name, "tenant": tenant, "wd": w, "site": site}))

    wd = [t for t in tasks if t[1]["type"] == "workday"]
    if len(wd) > WORKDAY_PER_DAY:
        start = (int(time.time() // 86400) * WORKDAY_PER_DAY) % len(wd)
        wd = (wd + wd)[start:start + WORKDAY_PER_DAY]
    boards = [t for t in tasks if t[1]["type"] != "workday"]

    def run(t):
        name, src = t
        if src["type"] == "workday":
            time.sleep(1.3)
            r = probe_workday(src["tenant"], src["wd"], src["site"])
        else:
            r = probe_board(src["type"], src["token"])
        return name, src, r

    found = {}
    with ThreadPoolExecutor(max_workers=workers) as ex, ThreadPoolExecutor(max_workers=1) as slow:
        for name, src, r in [*ex.map(run, boards), *slow.map(run, wd)]:
            if r and len(r[1]) >= min_vlsi and name not in found:
                found[name] = (src, r)
    return found


if __name__ == "__main__":
    sys.stdout.reconfigure(encoding="utf-8")
    cfg_path = os.path.join(ROOT, "config.json")
    cfg = json.load(open(cfg_path, encoding="utf-8"))
    found = discover(cfg["sources"])
    for name, (src, (n, vl)) in sorted(found.items()):
        print(f"{name:28} {src['type']:10} jobs={n:<5} vlsi-ish={len(vl):<3} e.g. {vl[:2]}")
    print(len(found), "companies found")
    if "--add" in sys.argv and found:
        cfg["sources"] += [src for src, _ in found.values()]
        json.dump(cfg, open(cfg_path, "w", encoding="utf-8"), indent=2)
        print("added to config.json")
