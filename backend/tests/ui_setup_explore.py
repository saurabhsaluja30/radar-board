# Creates two TEST_ candidates for Explore UI checks (incomplete + ready) and prints their tokens. Cleanup: --cleanup.
import json
import os
import sys
import uuid

import requests
from pymongo import MongoClient

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from envutil import env_value  # noqa: E402
from test_explore_all_jobs import CV  # noqa: E402

API = (os.environ.get("REACT_APP_BACKEND_URL") or "").rstrip("/") + "/api"
OUT = "/tmp/explore_ui_users.json"


def reg(name):
    tag = uuid.uuid4().hex[:6]
    r = requests.post(f"{API}/auth/register", json={
        "full_name": f"TEST_UI {name} {tag}", "email": f"test_ui_{name}_{tag}@example.com", "mobile": "9000000012",
        "password": "secret123", "confirm_password": "secret123", "industry": "Finance & Accounting",
        "current_designation": "Accountant", "current_salary": "4 LPA", "preferred_location": "Pune",
        "preferred_work_mode": "Hybrid", "consent": True})
    r.raise_for_status()
    return {"token": r.json()["token"], "user_id": r.json()["user"]["user_id"], "email": f"test_ui_{name}_{tag}@example.com"}


if __name__ == "__main__":
    if "--cleanup" in sys.argv:
        db = MongoClient(env_value("MONGO_URL"))[env_value("DB_NAME")]
        ids = [u["user_id"] for u in json.load(open(OUT)).values()]
        db.users.delete_many({"user_id": {"$in": ids}})
        for c in ("candidate_resumes", "job_matches", "saved_jobs", "subscriptions", "job_notifications", "saved_searches"):
            db[c].delete_many({"candidate_id": {"$in": ids}})
        db.personal_quota.delete_many({"user_id": {"$in": ids}})
        db.match_queue.delete_many({"ref_id": {"$in": ids}})
        print("cleaned", ids)
        sys.exit()
    inc, ready = reg("inc"), reg("ready")
    h = {"Authorization": f"Bearer {ready['token']}"}
    requests.put(f"{API}/auth/profile", headers=h, json={
        "current_designation": "Accountant", "total_experience": 5, "primary_skills": ["Tally", "GST"],
        "preferred_titles": ["Accountant"], "preferred_locations": ["Pune"]}).raise_for_status()
    p = requests.post(f"{API}/resume/paste", headers=h, json={"text": CV})
    p.raise_for_status()
    print(requests.get(f"{API}/me/job-search", headers=h).json()["ready"])
    json.dump({"inc": inc, "ready": ready}, open(OUT, "w"))
    print(json.dumps({"inc": inc, "ready": ready}))
