# Live preview check: candidate "Find jobs for me" uses Jooble first, falls back (429 when Apify not approved) once
# today's 100 Jooble requests are used. Uses the REAL Jooble key (1-2 requests). Never starts a paid Apify run.
# Run: python3 /app/backend/tests/manual_jooble_live_check.py
import os, sys, time, uuid, json
from datetime import datetime, timezone, timedelta
import requests
from pymongo import MongoClient
from dotenv import load_dotenv

load_dotenv('/app/backend/.env')
load_dotenv('/app/frontend/.env')
API = os.environ['REACT_APP_BACKEND_URL'].rstrip('/') + '/api'
db = MongoClient(os.environ['MONGO_URL'])[os.environ['DB_NAME']]
IST = timezone(timedelta(hours=5, minutes=30))
DAY = datetime.now(IST).date().isoformat()
results = []


def check(name, cond, info=""):
    results.append((name, bool(cond)))
    print(("PASS " if cond else "FAIL ") + name + (f" -- {info}" if info else ""))


orig_settings = db.app_settings.find_one({"key": "apify"})
orig_usage = db.jooble_usage.find_one({"_id": DAY})
created_users, created_tokens = [], []


def candidate(name, title, city, skills):
    uid = f"user_testjb_{name}_{uuid.uuid4().hex[:6]}"
    db.users.insert_one({"user_id": uid, "email": f"test_jb_{name}_{uid[-6:]}@example.com", "role": "candidate",
                         "full_name": f"TEST_JB {name}", "preferred_titles": [title], "preferred_locations": [city],
                         "total_experience": 3, "suspended": False, "created_at": datetime.now(timezone.utc).isoformat(),
                         "mobile": "9000000000", "current_designation": title, "primary_skills": ["sql"],
                         "resume_profile": {"skills": skills}, "has_resume": True, "profile_completion": 100})
    tok = f"tok_testjb_{uuid.uuid4().hex}"
    db.user_sessions.insert_one({"session_token": tok, "user_id": uid,
                                 "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()})
    created_users.append(uid); created_tokens.append(tok)
    return uid, {"Authorization": f"Bearer {tok}"}


search_ids, consumed = [], 0
try:
    db.app_settings.update_one({"key": "apify"}, {"$set": {"personal_search_enabled": True}})
    before = (orig_usage or {}).get("count", 0)

    # 1) Jooble-first happy path
    a_id, a = candidate("a", "Data Analyst", "Bengaluru", ["SQL", "Power BI"])
    g = requests.get(f"{API}/me/job-search", headers=a).json()
    check("GET before: enabled + ready", g.get("enabled") and g.get("ready"), json.dumps({k: g.get(k) for k in ("enabled", "ready", "status", "limit")}))
    r = requests.post(f"{API}/me/job-search", headers=a, timeout=60)
    body = r.json()
    print("POST A:", r.status_code, {k: body.get(k) for k in ("mode", "status", "delivered_today", "limit", "detail")}, "jobs", len(body.get("jobs") or []))
    check("POST A 200", r.status_code == 200)
    check("POST A mode started (not database)", body.get("mode") == "started", body.get("mode"))
    after = db.jooble_usage.find_one({"_id": DAY}) or {}
    consumed = after.get("count", 0) - before
    check("jooble_usage incremented by 1 (one title)", consumed == 1, f"before={before} after={after.get('count')}")
    q = db.personal_quota.find_one({"user_id": a_id, "day": DAY}) or {}
    sid = q.get("search_id"); search_ids.append(sid)
    ps = db.personal_searches.find_one({"search_id": sid}) or {}
    check("search done via jooble", ps.get("status") == "done" and ps.get("source") == "jooble", f"{ps.get('status')} {ps.get('source')} run={ps.get('run_id')}")
    check("no Apify run started for search", db.apify_runs.count_documents({"trigger": "personal", "started_at": {"$gte": ps.get("created_at", "z")}}) == 0)
    g = requests.get(f"{API}/me/job-search", headers=a).json()
    jobs = g.get("jobs") or []
    check("GET A status done", g.get("status") == "done", g.get("status"))
    check("GET A jobs 1..5", 1 <= len(jobs) <= 5, f"{len(jobs)} jobs delivered_today={g.get('delivered_today')} limit={g.get('limit')}")
    for j in jobs[:5]:
        print("   job:", j.get("title"), "|", j.get("company_name") or j.get("company"), "|", j.get("location"), "| score", j.get("match_score"))
    run_id = f"jooble_{sid}"
    jids = list({x["job_id"] for x in db.job_import_logs.find({"run_id": run_id, "job_id": {"$ne": None}})})
    created_jids = list({x["job_id"] for x in db.job_import_logs.find({"run_id": run_id, "action": "created", "job_id": {"$ne": None}})})
    print("import log jobs:", len(jids), "created:", len(created_jids))
    docs = list(db.jobs.find({"job_id": {"$in": created_jids}}))
    bad = [(d.get("status"), d.get("verification_status"), d.get("review_status"), d.get("imported_via"), (d.get("application_link") or "")[:40])
           for d in docs if not (d.get("status") == "Draft" and d.get("verification_status") == "Pending Verification"
                                 and d.get("review_status") == "new_import" and d.get("imported_via") == "jooble"
                                 and "jooble" in (d.get("application_link") or ""))]
    check("imported jobs Draft/Pending/new_import/jooble/link", docs and not bad, f"{len(docs)} docs; bad={bad[:3]}")
    if docs:
        d = docs[0]
        print("   sample:", {k: d.get(k) for k in ("title", "company_name", "location", "status", "verification_status", "review_status", "imported_via", "application_link", "source_id")})
    # second click same day -> already
    r2 = requests.post(f"{API}/me/job-search", headers=a)
    check("second click same day -> already", r2.status_code == 200 and r2.json().get("mode") == "already", f"{r2.status_code} {r2.json().get('mode')}")

    # 2) Jooble used up -> fallback; Apify not approved -> 429 and quota released
    real = (db.jooble_usage.find_one({"_id": DAY}) or {}).get("count", 0)
    db.jooble_usage.update_one({"_id": DAY}, {"$set": {"count": 100}}, upsert=True)
    b_id, b = candidate("b", "Business Analyst", "Pune", ["Excel"])
    g = requests.get(f"{API}/me/job-search", headers=b).json()
    check("B GET enabled true (jooble configured)", g.get("enabled") is True)
    r = requests.post(f"{API}/me/job-search", headers=b, timeout=60)
    print("POST B:", r.status_code, r.text[:200])
    check("B 429 paused", r.status_code == 429 and "paused for today" in r.text)
    check("jooble count still 100 (no call)", (db.jooble_usage.find_one({"_id": DAY}) or {}).get("count") == 100)
    qb = db.personal_quota.find_one({"user_id": b_id, "day": DAY}) or {}
    search_ids.append(qb.get("search_id"))
    g = requests.get(f"{API}/me/job-search", headers=b).json()
    check("B quota released -> free", g.get("status") == "free", f"quota={qb.get('status')} get={g.get('status')}")
    check("no apify run for B", db.apify_runs.count_documents({"trigger": "personal", "started_at": {"$gte": datetime.now(timezone.utc).date().isoformat()}}) == 0)

    # 3) admin overview
    pw = os.environ.get('ADMIN_PASSWORD')
    lr = requests.post(f"{API}/auth/admin/login", json={"email": "admin@eevolvex.com", "password": pw})
    if lr.status_code == 200:
        tok = lr.json().get("token") or lr.json().get("session_token")
        hd = {"Authorization": f"Bearer {tok}"} if tok else {}
        o = requests.get(f"{API}/admin/apify/overview", headers=hd, cookies=lr.cookies).json()
        pt = o.get("personal_today") or {}
        print("personal_today:", pt)
        check("overview jooble fields", pt.get("jooble_configured") is True and pt.get("jooble_used") == 100 and pt.get("jooble_limit") == 100)
    else:
        check("admin login", False, f"{lr.status_code} {lr.text[:100]}")
    # restore the real consumed count
    db.jooble_usage.update_one({"_id": DAY}, {"$set": {"count": real}})
    print("jooble_usage restored to real consumed count:", real)
finally:
    keep_jobs = os.environ.get("KEEP_JOBS") == "1"
    for sid in [s for s in search_ids if s]:
        rid = f"jooble_{sid}"
        cj = [x["job_id"] for x in db.job_import_logs.find({"run_id": rid, "action": "created", "job_id": {"$ne": None}})]
        if not keep_jobs:
            db.jobs.delete_many({"job_id": {"$in": cj}, "imported_via": "jooble"})
            db.job_import_logs.delete_many({"run_id": rid})
        psd = db.personal_searches.find_one({"search_id": sid}) or {}
        if psd.get("pair_key"):
            k = psd["pair_key"][:12]
            db.job_sources.delete_many({"source_id": {"$in": [f"src_ps_{k}", f"src_pj_{k}"]}, "added_by": "system"})
        db.personal_searches.delete_many({"search_id": sid})
    for uid in created_users:
        db.personal_results.delete_many({"user_id": uid}); db.personal_quota.delete_many({"user_id": uid})
        db.users.delete_one({"user_id": uid})
    db.user_sessions.delete_many({"session_token": {"$in": created_tokens}})
    o = {k: v for k, v in (orig_settings or {}).items() if k != "_id"}
    db.app_settings.update_one({"key": "apify"}, {"$set": {"personal_search_enabled": o.get("personal_search_enabled", False),
                                                           "paid_runs_approved": o.get("paid_runs_approved", False)}})
    print("cleanup done; settings restored:", {k: db.app_settings.find_one({"key": "apify"}).get(k) for k in ("personal_search_enabled", "paid_runs_approved")})
    print(f"\n{sum(p for _, p in results)}/{len(results)} passed")
