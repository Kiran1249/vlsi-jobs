"""
One scan, for the cloud (GitHub Actions) version.

Runs every company once, sends the email alert / daily summary if the email
secrets are set, then writes the website into ./site:
  site/index.html, cloud.js, manifest.json, icon.svg   (the app)
  site/jobs.json                                        (all jobs)
  site/status.json                                      (scan health)
  site/config.json                                      (settings, no secrets)

Email login comes only from environment variables (GitHub Secrets):
  GMAIL_USER, GMAIL_APP_PASSWORD, ALERT_TO (optional, defaults to GMAIL_USER)
"""
import json
import os
import shutil
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime, timedelta, timezone

ROOT = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, ROOT)
import server  # noqa: E402

SITE = os.path.join(ROOT, "site")
JOB_FIELDS = ("id", "source", "company", "title", "location", "url", "posted", "first_seen", "last_seen",
              "score", "category", "level", "exp_min", "exp_max", "pay", "details_at", "workplace", "closed_at")


def merge_discovered(cfg):
    """Once a day, look for chip companies not yet scanned (candidates.json) and remember hits in jobs.db."""
    import discover
    with server.db() as con:
        row = con.execute("SELECT v FROM meta WHERE k='discovered'").fetchone()
        extra = json.loads(row[0]) if row else []
        last = (con.execute("SELECT v FROM meta WHERE k='last_discover'").fetchone() or [""])[0]
    known = {x["company"].lower() for x in cfg["sources"]}
    extra = [x for x in extra if x["company"].lower() not in known]
    today = datetime.now().strftime("%Y-%m-%d")
    if last != today:
        try:
            found = discover.discover(cfg["sources"] + extra)
            for name, (src, (n, vl)) in found.items():
                extra.append(src)
                print(f"new company found: {name} ({src['type']}, {len(vl)} VLSI-type roles)")
        except Exception:
            traceback.print_exc()
        with server.db_lock, server.db() as con:
            con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES('discovered', ?)", (json.dumps(extra),))
            con.execute("INSERT OR REPLACE INTO meta(k, v) VALUES('last_discover', ?)", (today,))
    cfg["sources"] = cfg["sources"] + extra
    return [x["company"] for x in extra]


def main():
    server.init_db()
    cfg = server.load_config()
    auto = merge_discovered(cfg)
    if auto:
        print("auto-added companies:", ", ".join(auto))
    # GitHub's shared servers get fewer Workday requests, so read less per company and reach more companies
    cfg["light_scan"] = True
    cfg["details_per_scan"] = 8
    em = cfg.setdefault("email", {})
    user, pw = os.environ.get("GMAIL_USER", "").strip(), os.environ.get("GMAIL_APP_PASSWORD", "").replace(" ", "")
    if user and pw:
        em.update(enabled=True, username=user, password=pw, to=os.environ.get("ALERT_TO", "").strip() or user)
    else:
        em["enabled"] = False
    # run with a private copy of the config so the secrets never touch the repo
    tmp_cfg = os.path.join(tempfile.mkdtemp(), "config.json")
    with open(tmp_cfg, "w", encoding="utf-8") as f:
        json.dump(cfg, f)
    server.CONFIG_PATH = tmp_cfg

    server.init_db()
    started = datetime.now(timezone.utc)
    # Stop after the time budget: slow companies carry on in the next scan
    budget = float(os.environ.get("SCAN_BUDGET_MINUTES", "0")) * 60
    if budget:  # stop asking the slow sites a little earlier, so the scan ends cleanly and emails still go out
        server.wd_pace["deadline"] = time.time() + budget * 0.8
    t = threading.Thread(target=server.run_refresh, daemon=True)
    t.start()
    t.join(budget or None)
    if t.is_alive():
        print(f"time budget reached: {server.state.get('progress', '')}")
        server.state["last_run"] = datetime.now(timezone.utc).isoformat(timespec="seconds")

    try:
        if server.daily_due(em):
            server.send_daily_summary(server.load_config())
    except Exception as e:
        server.state["daily"] = {"ok": False, "at": started.isoformat(timespec="seconds"), "msg": f"Daily summary failed: {e}"[:300]}
        traceback.print_exc()

    build_site(cfg)
    print("site built:", sum(1 for _ in open(os.path.join(SITE, "jobs.json"), encoding="utf-8")), "line(s) of jobs.json")


def build_site(cfg):
    if os.path.isdir(SITE):
        shutil.rmtree(SITE)
    shutil.copytree(os.path.join(ROOT, "static"), SITE)
    # tell the page it is the online version
    page = os.path.join(SITE, "index.html")
    html = open(page, encoding="utf-8").read()
    html = html.replace("<script>\nconst $ = ", '<script src="cloud.js"></script>\n<script>\nconst $ = ', 1)
    open(page, "w", encoding="utf-8").write(html)

    with server.db() as con:
        rows = [{k: r[k] for k in JOB_FIELDS} for r in con.execute("SELECT * FROM jobs ORDER BY first_seen DESC, score DESC")]
    with open(os.path.join(SITE, "jobs.json"), "w", encoding="utf-8") as f:
        json.dump(rows, f, separators=(",", ":"))

    mins = int(os.environ.get("SCAN_EVERY_MINUTES", "30"))
    st = dict(server.state)
    st["running"] = False
    st["progress"] = ""
    st["next_run"] = (datetime.now(timezone.utc) + timedelta(minutes=mins)).isoformat(timespec="seconds")
    st["cloud"] = True
    with open(os.path.join(SITE, "status.json"), "w", encoding="utf-8") as f:
        json.dump(st, f)

    public = {k: v for k, v in cfg.items() if k != "email"}
    em = cfg.get("email") or {}
    public["email"] = {k: em.get(k) for k in ("instant", "daily", "daily_time", "min_score", "locations", "max_jobs")}
    public["email"]["enabled"] = bool(em.get("enabled"))
    with open(os.path.join(SITE, "config.json"), "w", encoding="utf-8") as f:
        json.dump(public, f, indent=1)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--site-only":  # rebuild the website from the saved data, no scan
        server.init_db()
        build_site(server.load_config())
    else:
        main()
        sys.stdout.flush()
        os._exit(0)  # don't wait for companies still loading after the time budget
