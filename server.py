"""
VLSI Job Hunter - local job/internship tracker.

Polls the public career APIs of semiconductor companies on a timer,
keeps only VLSI-relevant roles, stores them in SQLite and serves a
dashboard at http://localhost:<port>.  Pure Python standard library.
"""
import html
import json
import os
import smtplib
from email.message import EmailMessage
import re
import sqlite3
import threading
import time
import traceback
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from details import clean, parse_experience, parse_pay, parse_workplace
from datetime import datetime, timedelta, timezone
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler

ROOT = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(ROOT, "config.json")
DB_PATH = os.path.join(ROOT, "jobs.db")
PROFILE_PATH = os.path.join(ROOT, "profile.json")
STATIC = os.path.join(ROOT, "static")
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) VLSIJobHunter/1.0"

db_lock = threading.Lock()
refresh_lock = threading.Lock()
refresh_now = threading.Event()
state = {
    "running": False, "last_run": None, "next_run": None, "progress": "",
    "sources": {}, "last_new": 0,
}


# ---------------------------------------------------------------- config / db
def load_config():
    with open(CONFIG_PATH, encoding="utf-8") as f:
        return json.load(f)


def save_config(cfg):
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)


def db():
    con = sqlite3.connect(DB_PATH, check_same_thread=False)
    con.row_factory = sqlite3.Row
    return con


def init_db():
    with db_lock, db() as con:
        con.execute("""CREATE TABLE IF NOT EXISTS jobs(
            id TEXT PRIMARY KEY, source TEXT, company TEXT, title TEXT,
            location TEXT, url TEXT, posted TEXT, first_seen TEXT,
            last_seen TEXT, status TEXT DEFAULT 'new', score INTEGER,
            category TEXT, level TEXT, notes TEXT DEFAULT '')""")
        con.execute("CREATE TABLE IF NOT EXISTS meta(k TEXT PRIMARY KEY, v TEXT)")
        cols = {r["name"] for r in con.execute("PRAGMA table_info(jobs)")}
        for col, typ in (("applied_at", "TEXT"), ("exp_min", "INTEGER"), ("exp_max", "INTEGER"),
                         ("pay", "TEXT"), ("details_at", "TEXT"), ("workplace", "TEXT"), ("closed_at", "TEXT")):
            if col not in cols:
                con.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")


def meta_get(k):
    with db_lock, db() as con:
        r = con.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
    return r["v"] if r else None


def meta_set(k, v):
    with db_lock, db() as con:
        con.execute("INSERT OR REPLACE INTO meta(k,v) VALUES(?,?)", (k, v))


# ---------------------------------------------------------------- http helper
def http_json(url, body=None, tries=6):
    data = json.dumps(body).encode() if body is not None else None
    headers = {"User-Agent": UA, "Accept": "application/json"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    delay = 3
    for attempt in range(tries):
        req = urllib.request.Request(url, data=data, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode("utf-8", "replace"))
        except urllib.error.HTTPError as e:
            if e.code == 429:
                state["throttled"] = state.get("throttled", 0) + 1
            if e.code in (429, 500, 502, 503) and attempt < tries - 1:
                time.sleep(delay)
                delay = min(delay * 2, 20)
                continue
            raise
        except (urllib.error.URLError, TimeoutError):
            if attempt < tries - 1:
                time.sleep(delay)
                delay *= 2
                continue
            raise


# ---------------------------------------------------------------- relevance
CATEGORIES = [
    ("Physical Design", r"physical design|\bpd\b|place and route|\bpnr\b|floorplan|signoff|sign-off|backend design|back end"),
    ("Timing / STA", r"\bsta\b|static timing|timing"),
    ("Verification", r"verification|\bdv\b|\buvm\b|emulation|formal"),
    ("DFT", r"\bdft\b|design for test|\batpg\b|\bmbist\b|scan"),
    ("Analog / Mixed-Signal", r"analog|mixed[- ]signal|\bams\b|\brf\b|serdes|\bphy\b|circuit|pll|adc|dac"),
    ("Layout", r"layout|mask design"),
    ("RTL / Logic Design", r"\brtl\b|logic design|digital design|front[- ]?end|micro-?architect|soc design|ip design|asic design|cpu design|gpu design"),
    ("Post-Silicon / Validation", r"post[- ]silicon|validation|bring[- ]?up|characterization|product engineer|test engineer"),
    ("FPGA", r"fpga"),
    ("CAD / EDA", r"\bcad\b|\beda\b|methodology|flow"),
    ("Memory", r"sram|memory design|dram|nand"),
    ("Process / Device", r"process engineer|device engineer|tcad|yield|packaging|fab"),
]
INTERN_RE = re.compile(r"\bintern(s|ship|ships)?\b|\bco-?op\b|\btrainee|\bapprentice|\bstudent\b", re.I)
GRAD_RE = re.compile(r"new (college )?grad|graduate|university|entry|fresher|early career|associate|engineer i\b|level 1|\bl1\b|junior|\bjr\b", re.I)
SENIOR_RE = re.compile(r"senior|\bsr\.?\b|staff|principal|director|manager|lead\b|architect|head of|fellow|distinguished|vp\b|\biii\b|\biv\b", re.I)


def kw_regex(words):
    parts = [r"\b" + re.escape(w.strip().lower()) + (r"\b" if w.strip()[-1:].isalnum() else "") for w in words if w.strip()]
    return re.compile("|".join(parts) or r"$^", re.I)


def classify(title, cfg_res):
    inc, exc = cfg_res
    t = title.lower()
    if exc.search(t):
        return None
    hits = inc.findall(t)
    if not hits and not INTERN_RE.search(t):
        return None
    # internships at chip companies are kept even without VLSI words in the title
    # ("Design Evaluation Intern", "Intern-CST"): they're the main way in for a fresher
    category = "Other Hardware" if hits else "General Internship"
    for name, pat in CATEGORIES:
        if re.search(pat, t):
            category = name
            break
    if INTERN_RE.search(t):
        level = "Internship"
    elif GRAD_RE.search(t):
        level = "Entry / New Grad"
    elif SENIOR_RE.search(t):
        level = "Senior"
    else:
        level = "Mid / Unspecified"
    score = 40 + 12 * min(len(set(hits)), 3)
    score += {"Internship": 25, "Entry / New Grad": 25, "Mid / Unspecified": 8, "Senior": -25}[level]
    if category not in ("Other Hardware", "General Internship"):
        score += 10
    return {"category": category, "level": level, "score": max(5, min(99, score))}


def adjust_for_experience(score, exp_min, level):
    """A fresh M.Tech fits poorly where the posting itself asks for years of experience."""
    if exp_min is None or level == "Internship":
        return score
    if exp_min >= 5:
        score -= 35
    elif exp_min >= 3:
        score -= 20
    elif exp_min == 2:
        score -= 6
    else:
        score += 6
    return max(5, min(99, score))


def rel_posted(text):
    """Workday gives 'Posted 3 Days Ago' etc. Convert to ISO date."""
    now = datetime.now(timezone.utc)
    if not text:
        return None
    t = text.lower()
    if "today" in t:
        d = now
    elif "yesterday" in t:
        d = now - timedelta(days=1)
    else:
        m = re.search(r"(\d+)\+?\s*day", t)
        d = now - timedelta(days=int(m.group(1))) if m else None
    return d.date().isoformat() if d else None


# ---------------------------------------------------------------- fetchers
class OutOfTime(Exception):
    """The scan's time limit was reached; the rest is done in the next scan."""


def wd_json(url, body=None, tries=5):
    """All Workday requests share one steady queue: its limit (about 50 a minute) is per computer, not per company."""
    cooldown = 8
    for attempt in range(tries):
        with wd_lock:
            slot = max(time.time(), wd_pace["next"])
            wd_pace["next"] = slot + wd_pace["gap"]
        if wd_pace["deadline"] and slot > wd_pace["deadline"]:
            raise OutOfTime("time limit reached")
        time.sleep(max(0, slot - time.time()))
        try:
            out = http_json(url, body, tries=1)
            with wd_lock:
                wd_pace["gap"] = max(WD_GAP, wd_pace["gap"] * 0.97)
            return out
        except urllib.error.HTTPError as e:
            if e.code not in (429, 500, 502, 503) or attempt == tries - 1:
                raise
            with wd_lock:  # everyone backs off together
                wd_pace["next"] = max(wd_pace["next"], time.time() + cooldown)
                wd_pace["gap"] = min(6.0, wd_pace["gap"] * 1.3)  # refused: slow down, then speed up gradually
            cooldown = min(cooldown * 2, 40)


def fetch_workday(src, cfg):
    base = f"https://{src['tenant']}.{src['wd']}.myworkdayjobs.com"
    api = f"{base}/wday/cxs/{src['tenant']}/{src['site']}/jobs"
    seen = {}
    # global searches (2 pages) + searches biased to your preferred locations (1 page)
    deep = set() if cfg.get("light_scan") else {"vlsi", "asic", "intern", "internship"}  # broad terms get a 2nd page of results
    queries = [(t, 2 if t.lower() in deep else 1) for t in cfg["search_terms"]]
    queries += [(f"{t} {loc}", 1) for loc in cfg.get("preferred_locations", []) for t in cfg["search_terms"]]
    errors, late = [], []

    def search(q):
        term, pages = q
        found = []
        for page in range(pages):
            try:
                res = wd_json(api, {"appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": term})
            except OutOfTime:
                late.append(term)
                break
            except Exception:  # one busy/failed search shouldn't lose the whole company
                errors.append(term)
                break
            posts = res.get("jobPostings", []) or []
            found += posts
            if len(posts) < 20:
                break
        return found

    # a few searches at once per company (Workday slows down past that)
    with ThreadPoolExecutor(max_workers=WD_PARALLEL) as pool:
        for posts in pool.map(search, queries):
            for p in posts:
                path = p.get("externalPath")
                if not path or path in seen:
                    continue
                seen[path] = {
                    "id": f"wd:{src['tenant']}:{path.rsplit('_', 1)[-1]}",
                    "title": p.get("title", ""),
                    "location": p.get("locationsText", ""),
                    "url": f"{base}/en-US/{src['site']}{path}",
                    "posted": rel_posted(p.get("postedOn", "")),
                    "_path": path,
                }
    # Open each relevant job once to read its description: real cities (Workday shows
    # "3 Locations"), years of experience asked for, and posted pay. Cached in the db.
    if late and not seen:
        raise OutOfTime()
    if errors and len(errors) == len(queries):
        raise RuntimeError("all searches failed (site busy, will retry next scan)")
    rx = (kw_regex(cfg["title_keywords"]), kw_regex(cfg.get("exclude_keywords", [])))
    todo = []
    for j in seen.values():
        info = classify(j["title"], rx)
        if not info:
            continue
        cached = known_details(j["id"])
        if cached:
            j.update(cached)
        else:
            # read first: jobs in your preferred locations, then non-senior roles, then by fit
            prefer = [l.lower() for l in cfg.get("preferred_locations", [])] + (
                ["bengaluru", "bangalore", "hyderabad", "noida", "pune", "chennai"]
                if "india" in [l.lower() for l in cfg.get("preferred_locations", [])] else [])
            here = any(p in (j["location"] or "").lower() for p in prefer) or MULTI_LOC.match(j["location"] or "")
            todo.append(((1 if here else 0), (0 if info["level"] == "Senior" else 1), info["score"], j))
    budget = int(cfg.get("details_per_scan", 60))  # the rest are filled in on later scans
    def read(j):
        try:
            info = wd_json(f"{base}/wday/cxs/{src['tenant']}/{src['site']}{j['_path']}").get("jobPostingInfo", {})
            if MULTI_LOC.match(j["location"]):
                locs = [info.get("location")] + (info.get("additionalLocations") or [])
                j["location"] = "; ".join(l for l in locs if l) or j["location"]
            j.update(describe(info.get("jobDescription", ""), location=j["location"],
                              workplace_hint=info.get("remoteType") or ""))
        except Exception:
            pass

    picked = [t[-1] for t in sorted(todo, key=lambda t: (-t[0], -t[1], -t[2]))[:budget]]
    with ThreadPoolExecutor(max_workers=WD_PARALLEL) as pool:
        list(pool.map(read, picked))
    for j in seen.values():
        j.pop("_path", None)
    return list(seen.values())


def describe(text, pay_hint="", location="", workplace_hint=""):
    """Experience, pay and remote/hybrid found in a job description."""
    t = clean(text)
    lo, hi = parse_experience(t)
    return {"exp_min": lo, "exp_max": hi, "pay": parse_pay(clean(pay_hint)) or parse_pay(t),
            "workplace": parse_workplace(t, location, workplace_hint),
            "details_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}


MULTI_LOC = re.compile(r"^\d+ Locations$")
WD_PARALLEL = 3  # requests at once to one company's Workday site
WD_COMPANIES = 2  # Workday companies scanned at the same time
WD_GAP = 1.3  # seconds between Workday requests, all companies together
wd_lock = threading.Lock()
wd_pace = {"next": 0.0, "gap": WD_GAP, "deadline": None}  # deadline: stop asking Workday after this time (cloud scans)
CLOSED_CHECKS = 10  # older Workday jobs re-checked per company per scan


def close_missing(src, jobs, now, light=False):
    """Mark jobs that were taken down. Returns how many were closed."""
    name, fetched = src["company"], {j["id"] for j in jobs}
    if not fetched:  # an empty answer is more likely a glitch than every job closing at once
        return 0
    with db_lock, db() as con:
        old = con.execute("SELECT id, url FROM jobs WHERE company=? AND source=? AND closed_at IS NULL ORDER BY last_seen",
                          (name, src["type"])).fetchall()
    missing = [r for r in old if r["id"] not in fetched]
    closed, alive = [], []
    if src["type"] != "workday":  # these feeds list every open job, so missing means taken down
        closed = [r["id"] for r in missing]
    else:  # Workday searches show only the top results, so ask about each older job directly
        root = f"https://{src['tenant']}.{src['wd']}.myworkdayjobs.com"
        for r in missing[:3 if light else CLOSED_CHECKS]:
            path = r["url"].split(f"/en-US/{src['site']}", 1)[-1]
            try:
                info = wd_json(f"{root}/wday/cxs/{src['tenant']}/{src['site']}{path}").get("jobPostingInfo")
                if info:
                    alive.append(r["id"])
            except urllib.error.HTTPError as e:
                if e.code in (404, 410):
                    closed.append(r["id"])
            except OutOfTime:
                break
            except Exception:
                pass
    with db_lock, db() as con:
        con.executemany("UPDATE jobs SET closed_at=? WHERE id=?", [(now, i) for i in closed])
        con.executemany("UPDATE jobs SET last_seen=? WHERE id=?", [(now, i) for i in alive])
    return len(closed)


def known_details(job_id):
    with db_lock, db() as con:
        r = con.execute("SELECT location, exp_min, exp_max, pay, details_at, workplace FROM jobs WHERE id=?", (job_id,)).fetchone()
    if not r or not r["details_at"]:
        return None
    return {k: r[k] for k in ("location", "exp_min", "exp_max", "pay", "details_at", "workplace")}


def fetch_greenhouse(src, cfg):
    res = http_json(f"https://boards-api.greenhouse.io/v1/boards/{src['token']}/jobs?content=true")
    out = []
    for j in res.get("jobs", []):
        out.append({
            "id": f"gh:{src['token']}:{j['id']}",
            "title": j.get("title", ""),
            "location": (j.get("location") or {}).get("name", ""),
            "url": j.get("absolute_url", ""),
            "posted": (j.get("first_published") or j.get("updated_at") or "")[:10] or None,
            **describe(j.get("content", ""), location=(j.get("location") or {}).get("name", "")),
        })
    return out


def fetch_ashby(src, cfg):
    res = http_json(f"https://api.ashbyhq.com/posting-api/job-board/{src['token']}?includeCompensation=true")
    out = []
    for j in res.get("jobs", []):
        loc = j.get("location", "")
        if j.get("isRemote"):
            loc = (loc + " (Remote)").strip()
        out.append({
            "id": f"ab:{src['token']}:{j.get('id')}",
            "title": j.get("title", ""),
            "location": loc,
            "url": j.get("jobUrl", ""),
            "posted": (j.get("publishedAt") or "")[:10] or None,
            **describe(j.get("descriptionHtml") or j.get("descriptionPlain") or "",
                       (j.get("compensation") or {}).get("compensationTierSummary") or "",
                       location=loc, workplace_hint="Remote" if j.get("isRemote") else (j.get("workplaceType") or "")),
        })
    return out


def fetch_lever(src, cfg):
    res = http_json(f"https://api.lever.co/v0/postings/{src['token']}?mode=json")
    out = []
    for j in res:
        ts = j.get("createdAt")
        sr = j.get("salaryRange") or {}
        pay_hint = (f"{sr.get('currency', 'USD')} {sr['min']} - {sr['max']} {sr.get('currency', 'USD')}"
                    + (" per hour" if "hour" in str(sr.get("interval", "")) else "")) if sr.get("min") else ""
        text = " ".join([j.get("descriptionPlain") or ""] +
                        [f"{l.get('text', '')}: {clean(l.get('content', ''))}" for l in j.get("lists") or []] +
                        [j.get("additionalPlain") or ""])
        out.append({
            "id": f"lv:{src['token']}:{j.get('id')}",
            "title": j.get("text", ""),
            "location": (j.get("categories") or {}).get("location", ""),
            "url": j.get("hostedUrl", ""),
            "posted": datetime.fromtimestamp(ts / 1000, timezone.utc).date().isoformat() if ts else None,
            **describe(text, pay_hint, location=(j.get("categories") or {}).get("location", ""),
                       workplace_hint=j.get("workplaceType") or ""),
        })
    return out


FETCHERS = {"workday": fetch_workday, "greenhouse": fetch_greenhouse,
            "ashby": fetch_ashby, "lever": fetch_lever}


# ---------------------------------------------------------------- email alerts
def _esc(s):
    return html.escape(str(s or ""))


def send_email(em, subject, html_body, text_body):
    if not (em.get("username") and em.get("password") and em.get("to")):
        raise ValueError("fill in your email, app password and the 'send to' address first")
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"VLSI Job Hunter <{em['username']}>"
    msg["To"] = em["to"]
    msg.set_content(text_body)
    msg.add_alternative(html_body, subtype="html")
    port = int(em.get("smtp_port") or 587)
    host = em.get("smtp_host") or "smtp.gmail.com"
    if port == 465:
        with smtplib.SMTP_SSL(host, port, timeout=30) as s:
            s.login(em["username"], em["password"])
            s.send_message(msg)
    else:
        with smtplib.SMTP(host, port, timeout=30) as s:
            s.starttls()
            s.login(em["username"], em["password"])
            s.send_message(msg)


def job_email(jobs, total, title):
    rows, text = [], [title, ""]
    for j in jobs:
        rows.append(f"""<tr><td style="padding:12px 0;border-bottom:1px solid #e5e7eb">
          <a href="{_esc(j['url'])}" style="font-size:15px;font-weight:600;color:#1d4ed8;text-decoration:none">{_esc(j['title'])}</a>
          <div style="color:#4b5563;font-size:13px;margin-top:4px"><b>{_esc(j['company'])}</b> · {_esc(j['location'])}</div>
          <div style="font-size:12px;margin-top:6px">
            <span style="background:#ecfdf5;color:#047857;padding:2px 8px;border-radius:10px">{j['score']}% fit</span>
            <span style="background:#eef2ff;color:#4338ca;padding:2px 8px;border-radius:10px">{_esc(j['level'])}</span>
            <span style="background:#f3f4f6;color:#374151;padding:2px 8px;border-radius:10px">{_esc(j['category'])}</span>
            {f'<span style="background:#fef2f2;color:#b91c1c;padding:2px 8px;border-radius:10px">{j["exp_min"]}{"–" + str(j["exp_max"]) if j.get("exp_max") is not None else "+"} yrs exp</span>' if j.get("exp_min") is not None else ''}
            {f'<span style="background:#f5f3ff;color:#6d28d9;padding:2px 8px;border-radius:10px">{_esc(j["pay"])}</span>' if j.get("pay") else ''}
          </div></td></tr>""")
        text.append(f"- {j['title']} | {j['company']} | {j['location']} | {j['score']}% fit\n  {j['url']}")
    more = total - len(jobs)
    if more > 0:
        text.append(f"\n+{more} more in the app: http://localhost:{load_config().get('port', 8765)}")
    body = f"""<div style="font-family:Segoe UI,Arial,sans-serif;max-width:640px;margin:auto">
      <h2 style="margin:0 0 4px;color:#111827">{_esc(title)}</h2>
      <p style="color:#6b7280;margin:0 0 8px">Best matches first. Open the app to save or track them.</p>
      <table style="width:100%;border-collapse:collapse">{''.join(rows)}</table>
      {f'<p style="color:#6b7280">+{more} more in the app.</p>' if more > 0 else ''}
      <p style="color:#9ca3af;font-size:12px">Sent by your VLSI Job Hunter.</p></div>"""
    return body, "\n".join(text)


def email_filter(jobs, em):
    """Jobs passing the 'minimum fit' and 'only these locations' email settings, best first."""
    min_score = int(em.get("min_score") or 0)
    locs = [l.strip().lower() for l in (em.get("locations") or "").split(",") if l.strip()]
    pick = [j for j in jobs if j["score"] >= min_score
            and (not locs or any(l in (j["location"] or "").lower() for l in locs))]
    return sorted(pick, key=lambda j: -j["score"])


def email_new_jobs(new_jobs, cfg):
    em = cfg.get("email") or {}
    if not em.get("enabled") or not em.get("instant", True) or not new_jobs:
        return 0
    pick = email_filter(new_jobs, em)
    if not pick:
        return 0
    top = pick[: int(em.get("max_jobs") or 30)]
    n_entry = sum(1 for j in pick if j["level"] in ("Internship", "Entry / New Grad"))
    subject = f"{len(pick)} new VLSI job{'s' if len(pick) > 1 else ''}" + (f" ({n_entry} intern/new-grad)" if n_entry else "") + f" · top: {top[0]['company']}"
    body, text = job_email(top, len(pick), subject)
    send_email(em, subject, body, text)
    return len(pick)


# ---------------------------------------------------------------- daily summary
ENTRY = ("Internship", "Entry / New Grad")
INDIA_RE = re.compile(r"india|bengaluru|bangalore|hyderabad|noida|pune|chennai|delhi|gurgaon|gurugram|ahmedabad|kochi|\bind\b", re.I)


def build_daily_summary(cfg):
    em = cfg.get("email") or {}
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat(timespec="seconds")
    with db_lock, db() as con:
        all_jobs = [dict(r) for r in con.execute("SELECT * FROM jobs")]
    live = [j for j in all_jobs if j["status"] != "hidden"]
    new24 = [j for j in live if (j["first_seen"] or "") >= since]
    saved = sorted([j for j in live if j["status"] == "saved"], key=lambda j: -j["score"])
    n_applied = sum(1 for j in all_jobs if j["status"] == "applied")
    top = email_filter(new24, em)[: int(em.get("max_jobs") or 30)]
    entry_new = [j for j in new24 if j["level"] in ENTRY]
    india_new = [j for j in new24 if INDIA_RE.search(j["location"] or "")]
    by_co = {}
    for j in new24:
        by_co[j["company"]] = by_co.get(j["company"], 0) + 1
    by_area = {}
    for j in new24:
        by_area[j["category"]] = by_area.get(j["category"], 0) + 1
    app_url = f"http://localhost:{cfg.get('port', 8765)}"
    today = datetime.now().strftime("%a, %d %b %Y")

    subject = (f"Daily VLSI summary · {len(new24)} new" +
               (f", {len(entry_new)} intern/new-grad" if entry_new else "") +
               (f", {len(india_new)} in India" if india_new else "") + f" · {today}")

    def stat(label, value, color):
        return (f'<td style="padding:10px;background:#f9fafb;border-radius:10px;text-align:center">'
                f'<div style="font-size:22px;font-weight:700;color:{color}">{value}</div>'
                f'<div style="font-size:11px;color:#6b7280">{label}</div></td>')

    def job_rows(jobs):
        return "".join(
            f"""<tr><td style="padding:10px 0;border-bottom:1px solid #e5e7eb">
              <a href="{_esc(j['url'])}" style="font-size:14px;font-weight:600;color:#1d4ed8;text-decoration:none">{_esc(j['title'])}</a>
              <div style="color:#4b5563;font-size:12.5px;margin-top:3px"><b>{_esc(j['company'])}</b> · {_esc(j['location'])}
              · <span style="color:#047857">{j['score']}% fit</span> · {_esc(j['level'])} · {_esc(j['category'])}
              {f" · <span style='color:#b91c1c'>{j['exp_min']}{'–' + str(j['exp_max']) if j.get('exp_max') is not None else '+'} yrs exp</span>" if j.get('exp_min') is not None else ''}
              {f" · <span style='color:#6d28d9'>{_esc(j['pay'])}</span>" if j.get('pay') else ''}</div></td></tr>"""
            for j in jobs)

    def counts(d):
        return " · ".join(f"{_esc(k)} <b>{v}</b>" for k, v in sorted(d.items(), key=lambda x: -x[1]))

    h2 = 'style="font-size:15px;margin:22px 0 6px;color:#111827"'
    parts = [f"""<div style="font-family:Segoe UI,Arial,sans-serif;max-width:660px;margin:auto;color:#111827">
      <h2 style="margin:0">Your daily VLSI job summary</h2>
      <p style="color:#6b7280;margin:4px 0 14px">{today} · last 24 hours</p>
      <table style="width:100%;border-spacing:8px 0"><tr>
        {stat('new jobs', len(new24), '#0f766e')}{stat('intern / new grad', len(entry_new), '#4338ca')}
        {stat('in India', len(india_new), '#b45309')}{stat('saved · applied', f'{len(saved)} · {n_applied}', '#374151')}
      </tr></table>"""]
    text = [subject, ""]
    if top:
        parts.append(f"<h3 {h2}>Best new matches</h3><table style='width:100%;border-collapse:collapse'>{job_rows(top)}</table>")
        text.append("BEST NEW MATCHES")
        text += [f"- {j['title']} | {j['company']} | {j['location']} | {j['score']}% fit\n  {j['url']}" for j in top]
    elif new24:
        parts.append(f"<p style='color:#6b7280'>{len(new24)} new jobs today, but none passed your email filters (minimum fit / locations).</p>")
    else:
        parts.append("<p style='color:#6b7280'>No new matching jobs in the last 24 hours. The app is still watching.</p>")
        text.append("No new matching jobs in the last 24 hours.")
    if entry_new and any(j not in top for j in entry_new):
        extra = [j for j in sorted(entry_new, key=lambda j: -j["score"]) if j not in top][:10]
        parts.append(f"<h3 {h2}>More internships &amp; new-grad roles</h3><table style='width:100%;border-collapse:collapse'>{job_rows(extra)}</table>")
    if saved:
        parts.append(f"<h3 {h2}>⭐ Saved but not applied yet ({len(saved)})</h3>"
                     f"<table style='width:100%;border-collapse:collapse'>{job_rows(saved[:10])}</table>")
        text.append(f"\nSAVED, NOT APPLIED YET: {len(saved)}")
        text += [f"- {j['title']} | {j['company']}\n  {j['url']}" for j in saved[:10]]
    if new24:
        parts.append(f"<h3 {h2}>New by company</h3><p style='font-size:13px;color:#374151;line-height:1.7'>{counts(by_co)}</p>")
        parts.append(f"<h3 {h2}>New by area</h3><p style='font-size:13px;color:#374151;line-height:1.7'>{counts(by_area)}</p>")
    parts.append(f"<p style='margin-top:22px'><a href='{app_url}' style='background:#1d4ed8;color:#fff;padding:9px 16px;border-radius:8px;text-decoration:none'>Open Job Hunter</a></p>"
                 "<p style='color:#9ca3af;font-size:12px'>Sent once a day by your VLSI Job Hunter.</p></div>")
    text.append(f"\nOpen the app: {app_url}")
    return subject, "".join(parts), "\n".join(text)


def send_daily_summary(cfg):
    subject, body, text = build_daily_summary(cfg)
    send_email(cfg.get("email") or {}, subject, body, text)
    meta_set("last_daily", datetime.now().date().isoformat())
    state["daily"] = {"ok": True, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"), "msg": "Daily summary sent"}


def daily_due(em, now=None):
    """True when the daily summary is switched on, today's send time has passed, and it hasn't gone out today."""
    now = now or datetime.now()
    if not (em.get("enabled") and em.get("daily")):
        return False
    try:
        hh, mm = (int(x) for x in (em.get("daily_time") or "09:00").split(":"))
    except ValueError:
        hh, mm = 9, 0
    if (now.hour, now.minute) < (hh, mm):
        return False
    return meta_get("last_daily") != now.date().isoformat()


def daily_loop():
    while True:
        try:
            cfg = load_config()
            if daily_due(cfg.get("email") or {}):
                send_daily_summary(cfg)
        except Exception as e:
            state["daily"] = {"ok": False, "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
                              "msg": f"Daily summary failed: {e}"[:300]}
            traceback.print_exc()
            time.sleep(15 * 60)  # don't hammer the mail server when it fails
        time.sleep(60)


# ---------------------------------------------------------------- refresh loop
def run_refresh():
    if not refresh_lock.acquire(blocking=False):
        return
    try:
        cfg = load_config()
        res = (kw_regex(cfg["title_keywords"]), kw_regex(cfg.get("exclude_keywords", [])))
        state["running"] = True
        state["throttled"] = 0
        state["started"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        sources = cfg["sources"]
        counter = {"done": 0, "new": 0}
        new_jobs = []
        state["progress"] = f"0/{len(sources)} · companies"
        pending = {s["company"] for s in sources}
        done_at = json.loads(meta_get("source_done") or "{}")  # when each company was last scanned

        def one(src):
            name = src["company"]
            t0 = time.time()
            new_count = 0
            try:
                jobs = FETCHERS[src["type"]](src, cfg)
                kept = 0
                with db_lock, db() as con:
                    for j in jobs:
                        info = classify(j["title"], res)
                        if not info:
                            continue
                        kept += 1
                        d = {k: j.get(k) for k in ("exp_min", "exp_max", "pay", "details_at")}
                        wp = j.get("workplace") or parse_workplace("", j["location"])
                        if d["details_at"] is None:  # not read yet this scan: keep what the db has
                            old = con.execute("SELECT exp_min, details_at FROM jobs WHERE id=?", (j["id"],)).fetchone()
                            exp_for_score = old["exp_min"] if old else None
                        else:
                            exp_for_score = d["exp_min"]
                        info["score"] = adjust_for_experience(info["score"], exp_for_score, info["level"])
                        row = con.execute("SELECT id FROM jobs WHERE id=?", (j["id"],)).fetchone()
                        if row:
                            con.execute("""UPDATE jobs SET closed_at=NULL, last_seen=?, title=?, location=?, score=?, category=?, level=?,
                                           exp_min=CASE WHEN ? IS NULL THEN exp_min ELSE ? END,
                                           exp_max=CASE WHEN ? IS NULL THEN exp_max ELSE ? END,
                                           pay=CASE WHEN ? IS NULL THEN pay ELSE ? END,
                                           details_at=COALESCE(?, details_at),
                                           workplace=COALESCE(?, workplace) WHERE id=?""",
                                        (now, j["title"], j["location"], info["score"], info["category"], info["level"],
                                         d["details_at"], d["exp_min"], d["details_at"], d["exp_max"],
                                         d["details_at"], d["pay"], d["details_at"], wp, j["id"]))
                        else:
                            new_count += 1
                            new_jobs.append({**j, **info, "company": name})
                            con.execute("""INSERT INTO jobs(id,source,company,title,location,url,posted,first_seen,last_seen,status,score,category,level,
                                                            exp_min,exp_max,pay,details_at,workplace)
                                           VALUES(?,?,?,?,?,?,?,?,?,'new',?,?,?,?,?,?,?,?)""",
                                        (j["id"], src["type"], name, j["title"], j["location"], j["url"],
                                         j["posted"] or now[:10], now, now, info["score"], info["category"], info["level"],
                                         d["exp_min"], d["exp_max"], d["pay"], d["details_at"], wp))
                closed = close_missing(src, jobs, now, cfg.get("light_scan"))
                done_at[name] = now
                state["sources"][name] = {"ok": True, "fetched": len(jobs), "matched": kept, "closed": closed,
                                          "secs": round(time.time() - t0, 1), "at": now, "error": ""}
            except OutOfTime:
                state["sources"][name] = {"ok": False, "fetched": 0, "matched": 0, "secs": 0, "at": now,
                                          "error": "Not reached this time, goes first in the next scan"}
            except Exception as e:  # keep going if one company fails
                state["sources"][name] = {"ok": False, "fetched": 0, "matched": 0,
                                          "secs": round(time.time() - t0, 1), "at": now, "error": str(e)[:200]}
                traceback.print_exc()
            with db_lock:
                counter["done"] += 1
                counter["new"] += new_count
                pending.discard(src["company"])
                left = sorted(pending)
                state["progress"] = (f"{counter['done']}/{len(sources)} · waiting on " + ", ".join(left[:3])
                                     + (f" +{len(left) - 3} more" if len(left) > 3 else "")) if left else f"{counter['done']}/{len(sources)}"

        # quick boards all at once; Workday two at a time, longest-waiting company first
        quick = [s for s in sources if s["type"] != "workday"]
        slow = sorted((s for s in sources if s["type"] == "workday"), key=lambda s: done_at.get(s["company"], ""))
        with ThreadPoolExecutor(max_workers=10) as a, ThreadPoolExecutor(max_workers=WD_COMPANIES) as b:
            for s in quick:
                a.submit(one, s)
            for s in slow:
                b.submit(one, s)
        meta_set("source_done", json.dumps(done_at))
        state["last_run"] = now
        state["last_new"] = counter["new"]
        print(f"[{now}] refresh done, {counter['new']} new jobs")
        try:
            sent = email_new_jobs(new_jobs, load_config())
            state["email"] = {"ok": True, "at": now, "msg": f"Emailed {sent} new jobs" if sent else "Nothing new worth emailing"}
        except Exception as e:
            state["email"] = {"ok": False, "at": now, "msg": f"Email failed: {e}"[:300]}
            traceback.print_exc()
    finally:
        state["running"] = False
        state["progress"] = ""
        refresh_lock.release()


def scheduler():
    while True:
        run_refresh()
        mins = max(5, int(load_config().get("refresh_minutes", 30)))
        state["next_run"] = (datetime.now(timezone.utc) + timedelta(minutes=mins)).isoformat(timespec="seconds")
        refresh_now.wait(mins * 60)
        refresh_now.clear()


# ---------------------------------------------------------------- web server
class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def send_json(self, obj, code=200):
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def read_body(self):
        n = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(n) or b"{}")

    def do_GET(self):
        path = self.path.split("?")[0]
        if path in ("/", "/index.html"):
            with open(os.path.join(STATIC, "index.html"), "rb") as f:
                body = f.read()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif path == "/api/jobs":
            with db_lock, db() as con:
                rows = [dict(r) for r in con.execute(
                    "SELECT * FROM jobs ORDER BY first_seen DESC, score DESC")]
            self.send_json(rows)
        elif path == "/api/status":
            self.send_json(state)
        elif path == "/daily_preview":
            subject, body, _ = build_daily_summary(load_config())
            page = (f"<!DOCTYPE html><html><head><meta charset='utf-8'><title>{_esc(subject)}</title></head>"
                    f"<body style='background:#f3f4f6;padding:24px'><div style='background:#fff;padding:24px;border-radius:12px;max-width:720px;margin:auto'>"
                    f"<div style='color:#6b7280;font:13px Segoe UI,Arial;margin-bottom:14px'>Preview · Subject: <b>{_esc(subject)}</b></div>{body}</div></body></html>").encode()
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.end_headers()
            self.wfile.write(page)
        elif path == "/api/profile":
            prof = {}
            if os.path.exists(PROFILE_PATH):
                with open(PROFILE_PATH, encoding="utf-8") as f:
                    prof = json.load(f)
            self.send_json(prof)
        elif path == "/api/config":
            cfg = load_config()
            em = cfg.setdefault("email", {})
            em["has_password"] = bool(em.get("password"))
            em["password"] = ""  # never send the stored password back to the page
            self.send_json(cfg)
        else:
            self.send_json({"error": "not found"}, 404)

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/api/refresh":
            refresh_now.set()
            self.send_json({"ok": True})
        elif path == "/api/job":
            b = self.read_body()
            fields = {k: b[k] for k in ("status", "notes") if k in b}
            if fields.get("status") == "applied":
                fields["applied_at"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
            ids = b.get("ids") or [b["id"]]
            with db_lock, db() as con:
                for jid in ids:
                    for k, v in fields.items():
                        con.execute(f"UPDATE jobs SET {k}=? WHERE id=?", (v, jid))
            self.send_json({"ok": True})
        elif path == "/api/profile":
            prof = self.read_body()
            with open(PROFILE_PATH, "w", encoding="utf-8") as f:
                json.dump(prof, f, indent=2)
            self.send_json({"ok": True})
        elif path == "/api/mark_seen":
            with db_lock, db() as con:
                con.execute("UPDATE jobs SET status='seen' WHERE status='new'")
            self.send_json({"ok": True})
        elif path == "/api/config":
            cfg = self.read_body()
            for key in ("sources", "search_terms", "title_keywords"):
                if not isinstance(cfg.get(key), list):
                    return self.send_json({"error": f"{key} must be a list"}, 400)
            em = cfg.setdefault("email", {})
            em.pop("has_password", None)
            if not em.get("password"):  # blank field = keep the saved password
                em["password"] = (load_config().get("email") or {}).get("password", "")
            save_config(cfg)
            self.send_json({"ok": True})
        elif path == "/api/daily_now":
            try:
                send_daily_summary(load_config())
                self.send_json({"ok": True, "msg": "Daily summary sent to " + (load_config().get("email") or {}).get("to", "")})
            except Exception as e:
                self.send_json({"ok": False, "msg": str(e)[:300]})
        elif path == "/api/test_email":
            em = (load_config().get("email") or {})
            try:
                sample = [{"title": "Physical Design Engineer (test alert)", "company": "VLSI Job Hunter",
                           "location": "Bengaluru, India", "url": "http://localhost:8765", "score": 90,
                           "level": "Entry / New Grad", "category": "Physical Design"}]
                body, text = job_email(sample, 1, "Test alert: your email is set up")
                send_email(em, "Test alert: VLSI Job Hunter email works", body, text)
                self.send_json({"ok": True, "msg": f"Test email sent to {em.get('to')}"})
            except Exception as e:
                self.send_json({"ok": False, "msg": str(e)[:300]})
        else:
            self.send_json({"error": "not found"}, 404)


def main():
    init_db()
    cfg = load_config()
    threading.Thread(target=scheduler, daemon=True).start()
    threading.Thread(target=daily_loop, daemon=True).start()
    port = int(cfg.get("port", 8765))
    print(f"VLSI Job Hunter running at http://localhost:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), Handler).serve_forever()


if __name__ == "__main__":
    main()
