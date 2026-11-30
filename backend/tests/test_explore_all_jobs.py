# Explore: every logged-in candidate sees all live published jobs; my_locations / designation / max_experience filters;
# Find My Jobs gate stays for incomplete profiles. Never starts an Apify run (search flags are not touched).
import os
import uuid

import pytest
import requests
from pymongo import MongoClient

from envutil import env_value

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL", env_value("REACT_APP_BACKEND_URL") or "").rstrip("/")
API = f"{BASE_URL}/api"
TAG = uuid.uuid4().hex[:6]
CV = ("Rahul Sharma\nSenior Accountant\nrahul@example.com\n\nSummary\nChartered accountant with 6 years of experience "
      "in accounting, GST, Tally, SAP FICO and financial reporting.\n\nExperience\nSenior Accountant, ABC Ltd, 2019 - Present\n"
      "Accountant, XYZ Pvt Ltd, 2017 - 2019\n\nSkills\nTally, GST, SAP FICO, Excel, Reconciliation\n\nEducation\nB.Com, Pune University")


def _db():
    return MongoClient(env_value("MONGO_URL"))[env_value("DB_NAME")]


@pytest.fixture(scope="module")
def ctx():
    db = _db()
    users = []

    def reg(name, city="Pune"):
        r = requests.post(f"{API}/auth/register", json={
            "full_name": f"TEST_EXP {name} {TAG}", "email": f"test_exp_{name}_{TAG}@example.com", "mobile": "9000000011",
            "password": "secret123", "confirm_password": "secret123", "industry": "Finance & Accounting",
            "current_designation": "Accountant", "current_salary": "4 LPA", "preferred_location": city,
            "preferred_work_mode": "Hybrid", "consent": True})
        assert r.status_code == 200, r.text
        users.append(r.json()["user"]["user_id"])
        return {"Authorization": f"Bearer {r.json()['token']}"}, r.json()["user"]["user_id"]

    yield {"db": db, "reg": reg, "users": users}
    db.users.delete_many({"user_id": {"$in": users}})
    for coll in ("candidate_resumes", "job_matches", "saved_jobs", "subscriptions", "job_notifications"):
        db[coll].delete_many({"candidate_id": {"$in": users}})
    db.match_queue.delete_many({"ref_id": {"$in": users}})
    db.personal_quota.delete_many({"user_id": {"$in": users}})


def live_count(db):
    from datetime import date
    today = date.today().isoformat()
    return db.jobs.count_documents({"status": "Published", "verification_status": "Verified",
                                    "$or": [{"expiry_date": {"$exists": False}}, {"expiry_date": {"$in": [None, ""]}},
                                            {"expiry_date": {"$gte": today}}]})


def jobs(h=None, **p):
    r = requests.get(f"{API}/jobs", headers=h or {}, params={"limit": 100, **p})
    assert r.status_code == 200, r.text
    return r.json()


def test_visitor_gets_all_live_jobs(ctx):
    d = jobs()
    assert d["count"] == min(live_count(ctx["db"]), 100) and d["count"] > 0


def test_incomplete_candidate_gets_all_live_jobs(ctx):
    h, _ = ctx["reg"]("inc", city="Pune")
    d = jobs(h)
    assert d["count"] == min(live_count(ctx["db"]), 100) and d["count"] > 0
    me = requests.get(f"{API}/auth/me", headers=h).json()
    print("me discovery:", (me.get("discovery") or me.get("user", {}).get("discovery") or {}).get("ready"))


def test_my_locations_filter(ctx):
    h, uid = ctx["reg"]("loc", city="Pune")
    allj = jobs(h)["jobs"]
    mine = jobs(h, my_locations="true")["jobs"]
    assert all("pune" in (j.get("location") or "").lower() or "pune" in (j.get("city") or "").lower()
               or j.get("work_mode") == "Remote" for j in mine), [j.get("location") for j in mine]
    assert len(mine) <= len(allj)
    # Candidate with no cities at all
    ctx["db"].users.update_one({"user_id": uid}, {"$set": {"preferred_locations": [], "preferred_location": None}})
    assert jobs(h, my_locations="true")["count"] == 0
    assert jobs(h)["count"] == len(allj)


def test_designation_filter(ctx):
    allj = jobs()["jobs"]
    word = (allj[0]["title"] or "").split()[0]
    d = jobs(designation=word)["jobs"]
    assert d and all(word.lower() in ((j.get("title") or "") + " " + (j.get("designation") or "")).lower() for j in d)
    assert jobs(designation=f"zzz_nope_{TAG}")["count"] == 0


def test_max_experience_filter(ctx):
    allj = jobs()["jobs"]
    zero = jobs(max_experience=0)["jobs"]
    for j in zero:
        assert j.get("experience_min") in (None, 0, 0.0), j
    big = jobs(max_experience=50)["jobs"]
    assert len(big) == len(allj)


def test_find_my_jobs_refused_for_incomplete(ctx):
    h, _ = ctx["reg"]("gate")
    r = requests.post(f"{API}/me/job-search", headers=h)
    print("POST /me/job-search incomplete ->", r.status_code, r.text[:200])
    assert r.status_code in (400, 403, 503), r.text
    g = requests.get(f"{API}/me/job-search", headers=h)
    assert g.status_code == 200 and g.json()["ready"] is False


def test_make_candidate_ready_via_paste(ctx):
    h, uid = ctx["reg"]("ready", city="Pune")
    r = requests.put(f"{API}/auth/profile", headers=h, json={
        "current_designation": "Accountant", "total_experience": 5, "primary_skills": ["Tally", "GST"],
        "preferred_titles": ["Accountant"], "preferred_locations": ["Pune"]})
    assert r.status_code == 200, r.text
    p = requests.post(f"{API}/resume/paste", headers=h, json={"text": CV})
    assert p.status_code == 200, p.text
    rid = p.json()["resume"]["resume_id"]
    c = requests.post(f"{API}/resume/{rid}/confirm", headers=h, json={"fields": {"skills": ["Tally", "GST", "Excel"]}, "overwrite": []})
    print("confirm ->", c.status_code, c.text[:150])
    g = requests.get(f"{API}/me/job-search", headers=h).json()
    assert g["ready"] is True, g
    with open("/tmp/ready_candidate.txt", "w") as f:
        f.write(f"test_exp_ready_{TAG}@example.com")
    assert jobs(h)["count"] == min(live_count(ctx["db"]), 100)
