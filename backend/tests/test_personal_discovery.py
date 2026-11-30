# Personalised job discovery: preferred locations, the 100% profile + CV gate, and CV-aware matching.
#
# Unit tests run anywhere. The flow test needs a running backend (DISCOVERY_TEST_BACKEND_URL) and its MongoDB
# (MONGO_URL / DB_NAME); it creates its own TEST_DISC users and jobs and removes them afterwards.
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest
import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from locations import canon_cities, canon_city, job_matches_locations, mongo_filter  # noqa: E402
from smartmatch import WEIGHTS, discovery_status, profile_status, score_match, with_resume  # noqa: E402

BACKEND = os.environ.get("DISCOVERY_TEST_BACKEND_URL")
ESSENTIALS = {"full_name": "Asha Rao", "mobile": "9876543210", "current_designation": "Data Analyst", "total_experience": 3,
              "primary_skills": ["python", "sql"], "preferred_titles": ["Data Analyst"]}


# --------------------------------------------------------------------------- locations
def test_city_aliases_and_neighbours():
    assert canon_city("Gurugram") == "Gurgaon" and canon_city(" bengaluru ") == "Bangalore" and canon_city("New Delhi") == "Delhi"
    assert canon_city("Any") is None and canon_city("Remote") is None and canon_city("Testabad") == "Testabad"
    assert canon_cities(["Gurgaon", "Gurugram", "Delhi", ""]) == ["Gurgaon", "Delhi"]
    job = lambda loc, **kw: {"location": loc, **kw}  # noqa: E731
    cities = ["Gurgaon", "Delhi"]
    assert job_matches_locations(job("Gurugram, Haryana"), cities)
    assert job_matches_locations(job("New Delhi, India"), cities)
    assert not job_matches_locations(job("Noida, Uttar Pradesh"), cities), "Delhi doesn't include Noida"
    assert not job_matches_locations(job("Mumbai"), cities)
    assert not job_matches_locations(job("Bangalore", work_mode="Remote"), cities), "remote only when chosen"
    assert job_matches_locations(job("Bangalore", work_mode="Remote"), cities, remote=True)
    assert job_matches_locations(job("Mumbai", region="India"), cities, all_india=True)
    assert not job_matches_locations(job("Dubai", region="International"), cities, all_india=True)
    assert not job_matches_locations(job("Punekar Nagar, Thane"), ["Pune"]), "whole words only"
    assert mongo_filter([], False, False) == {"_id": None}, "no locations chosen: no jobs, not all of India"


# --------------------------------------------------------------------------- readiness
def test_profile_completion_counts_essentials_only():
    ps = profile_status({**ESSENTIALS, "preferred_locations": ["Pune"]})
    assert ps["completion"] == 100 and ps["missing"] == [] and "Expected CTC" in ps["optional_missing"]
    ps = profile_status({**ESSENTIALS, "preferred_locations": []})
    assert ps["completion"] == 86 and ps["missing"] == ["Preferred job locations"]
    assert profile_status({**ESSENTIALS, "search_all_india": True})["completion"] == 100, "All India counts as a location choice"
    assert profile_status({})["completion"] == 0


def test_discovery_needs_profile_cv_and_locations():
    base = {**ESSENTIALS, "preferred_locations": ["Gurgaon"]}
    d = discovery_status(base)
    assert not d["ready"] and d["completion"] == 100 and not d["has_resume"]
    assert [s["done"] for s in d["steps"]] == [True, True, False, True, False]
    assert discovery_status({**base, "has_resume": True})["ready"]
    d = discovery_status({**base, "has_resume": True, "mobile": ""})
    assert not d["ready"] and d["message"].startswith("Complete your profile to 100%")
    assert discovery_status({**base, "has_resume": True})["message"].startswith("Your profile is complete!")


# --------------------------------------------------------------------------- CV-aware matching
def test_resume_skills_and_titles_count_without_new_weights():
    job = {"title": "BI Developer", "required_skills": "tableau, power bi", "experience_min": 2, "experience_max": 5,
           "location": "Pune", "work_mode": "Hybrid"}
    cand = {**ESSENTIALS, "preferred_locations": ["Pune"]}
    without = score_match(cand, job, [])
    withcv = score_match({**cand, "resume_profile": {"skills": ["Tableau", "Power BI"], "designations": ["BI Developer"]}}, job, [])
    assert without["components"]["skills"]["score"] == 0 and withcv["components"]["skills"]["score"] == WEIGHTS["skills"]
    assert withcv["components"]["designation"]["score"] == WEIGHTS["designation"]
    assert {k: v["max"] for k, v in withcv["components"].items()} == {k: WEIGHTS[k] for k in withcv["components"]}
    merged = with_resume({**cand, "resume_profile": {"total_experience": 9}})
    assert merged["total_experience"] == 3, "the profile value wins over the CV"
    assert with_resume({"resume_profile": {"total_experience": 9}})["total_experience"] == 9, "the CV fills gaps"


def test_location_score_understands_aliases():
    job = {"title": "Data Analyst", "location": "Gurugram, Haryana"}
    res = score_match({**ESSENTIALS, "preferred_locations": ["Gurgaon"]}, job, [])
    assert res["components"]["location"]["score"] == WEIGHTS["location"]


def test_profile_resume_differences():
    from resumes import compare_profile_resume
    user = {"current_designation": "Data Analyst", "total_experience": 3, "primary_skills": ["python"],
            "current_company": "Acme"}
    ex = {"current_designation": "Senior Data Analyst", "total_experience": 3.4, "skills": ["Python", "Tableau"],
          "current_company": "acme"}
    diffs = {d["field"]: d for d in compare_profile_resume(user, ex)}
    assert set(diffs) == {"current_designation", "primary_skills"}, "3 vs 3.4 years and acme vs Acme aren't differences"
    assert diffs["primary_skills"]["resume_adds"] == ["Tableau"]
    assert compare_profile_resume({**user, "profile_sources": {"current_designation": "resume"}}, ex)[0]["field"] == "primary_skills"
    assert compare_profile_resume({**user, "resume_discrepancy_dismissed": {"current_designation": "senior data analyst"}},
                                  ex)[0]["field"] == "primary_skills", "a dismissed difference isn't raised again"


# --------------------------------------------------------------------------- flow (live backend)
@pytest.mark.skipif(not BACKEND, reason="set DISCOVERY_TEST_BACKEND_URL to run the discovery flow test")
class TestDiscoveryFlow:
    @classmethod
    def setup_class(cls):
        from pymongo import MongoClient
        cls.api = BACKEND.rstrip("/") + "/api"
        cls.db = MongoClient(os.environ.get("MONGO_URL", "mongodb://localhost:27017"))[os.environ.get("DB_NAME", "radar_board")]
        cls.cleanup()
        now = datetime.now(timezone.utc)
        exp = (now + timedelta(days=30)).date().isoformat()
        for key, loc, mode in [("gurgaon", "Gurugram, Haryana", "Hybrid"), ("delhi", "New Delhi, Delhi", "Hybrid"),
                               ("mumbai", "Mumbai, Maharashtra", "Hybrid"), ("noida", "Noida, Uttar Pradesh", "Hybrid"),
                               ("remote", "Bangalore, Karnataka", "Remote")]:
            cls.db.jobs.insert_one({
                "job_id": f"job_testdisc_{key}", "title": "Data Analyst", "designation": "Data Analyst",
                "company": f"TEST_DISC {key}", "location": loc, "city": loc.split(",")[0], "country": "India",
                "region": "India", "work_mode": mode, "required_skills": "python, sql", "experience_min": 1,
                "experience_max": 5, "industry_category": "IT & Technology", "status": "Published",
                "verification_status": "Verified", "expiry_date": exp, "description": "Analyse data with Python and SQL.",
                "application_link": f"https://example.com/apply/{key}", "date_added": now.isoformat(),
                "date_published": now.isoformat()})
        cls.db.jobs.insert_one({
            "job_id": "job_testdisc_tableau", "title": "Data Analyst", "company": "TEST_DISC tableau", "location": "Gurgaon",
            "city": "Gurgaon", "country": "India", "region": "India", "work_mode": "Hybrid", "required_skills": "tableau",
            "experience_min": 1, "experience_max": 5, "status": "Published", "verification_status": "Verified",
            "expiry_date": exp, "date_added": now.isoformat(), "date_published": now.isoformat(),
            "description": "Dashboards in Tableau."})

    @classmethod
    def cleanup(cls):
        uids = [u["user_id"] for u in cls.db.users.find({"email": {"$regex": "^test_disc_"}}, {"user_id": 1})]
        cls.db.user_sessions.delete_many({"user_id": {"$in": uids}})
        cls.db.match_queue.delete_many({"ref_id": {"$in": uids}})
        cls.db.job_matches.delete_many({"candidate_id": {"$in": uids}})
        cls.db.match_reviews.delete_many({"candidate_id": {"$in": uids}})
        cls.db.job_notifications.delete_many({"candidate_id": {"$in": uids}})
        cls.db.users.delete_many({"user_id": {"$in": uids}})
        cls.db.jobs.delete_many({"company": {"$regex": "^TEST_DISC"}})

    @classmethod
    def teardown_class(cls):
        cls.cleanup()

    def candidate(self, name, **fields):
        uid = f"user_testdisc_{name}"
        self.db.users.insert_one({"user_id": uid, "email": f"test_disc_{name}@example.com", "role": "candidate",
                                  "suspended": False, "created_at": datetime.now(timezone.utc).isoformat(), **fields})
        tok = f"tok_testdisc_{name}_{uuid.uuid4().hex[:6]}"
        self.db.user_sessions.insert_one({"session_token": tok, "user_id": uid,
                                          "expires_at": (datetime.now(timezone.utc) + timedelta(days=1)).isoformat()})
        return uid, {"Authorization": f"Bearer {tok}"}

    def feed_ids(self, h):
        r = requests.get(f"{self.api}/smartmatch/feed", headers=h).json()
        return r, {j["job_id"] for j in r["jobs"] if j["job_id"].startswith("job_testdisc_")}

    def test_discovery_journey(self):
        api = self.api
        assert requests.get(f"{api}/meta/locations").json()["cities"][:3] == ["Delhi", "Gurgaon", "Noida"]

        # Incomplete profile: nothing personalised, no background matching.
        a_id, a = self.candidate("a", full_name="A", preferred_locations=["Gurgaon"])
        st = requests.get(f"{api}/smartmatch/profile-status", headers=a).json()
        assert st["discovery"]["ready"] is False and st["completion"] < 100
        feed, _ = self.feed_ids(a)
        assert feed["locked"] is True and feed["jobs"] == []
        me = requests.get(f"{api}/smartmatch/me", headers=a).json()
        assert me["recommended"] == [] and me["strong"] == [] and me["discovery"]["ready"] is False
        assert requests.put(f"{api}/auth/profile", headers=a, json={"primary_skills": ["python"]}).status_code == 200
        assert not self.db.match_queue.find_one({"ref_id": a_id}), "no background matching for an incomplete profile"
        assert requests.post(f"{api}/me/job-search", headers=a).status_code in (400, 503), "no personal search either"

        # 100% profile but no CV: still locked, and the CV step is the one missing.
        b_id, b = self.candidate("b", **ESSENTIALS, preferred_locations=["Gurgaon", "Delhi"])
        d = requests.get(f"{api}/smartmatch/profile-status", headers=b).json()["discovery"]
        assert d["completion"] == 100 and not d["ready"] and [s["key"] for s in d["steps"] if not s["done"]] == ["resume", "smartmatch"]
        assert self.feed_ids(b)[0]["locked"] is True

        # Profile + CV + Gurgaon and Delhi: only jobs in those two cities.
        self.db.users.update_one({"user_id": b_id}, {"$set": {"has_resume": True, "profile_completion": 100}})
        st = requests.get(f"{api}/smartmatch/profile-status", headers=b).json()["discovery"]
        assert st["ready"] and st["just_ready"] and st["message"].startswith("Your profile is complete!")
        assert not requests.get(f"{api}/smartmatch/profile-status", headers=b).json()["discovery"].get("just_ready")
        feed, ids = self.feed_ids(b)
        assert feed["locked"] is False and ids == {"job_testdisc_gurgaon", "job_testdisc_delhi"}, ids
        me = requests.get(f"{api}/smartmatch/me", headers=b).json()
        assert {j["job_id"] for j in me["recommended"] if j["job_id"].startswith("job_testdisc_")} == ids
        listed = {j["job_id"] for j in requests.get(f"{api}/jobs", headers=b, params={"limit": 200}).json()["jobs"]
                  if j["job_id"].startswith("job_testdisc_")}
        assert listed == {"job_testdisc_gurgaon", "job_testdisc_delhi", "job_testdisc_tableau"}, listed
        anon = {j["job_id"] for j in requests.get(f"{api}/jobs", params={"limit": 200}).json()["jobs"]}
        assert "job_testdisc_mumbai" in anon, "the public list (used by job pages) is unchanged"

        # Adding a city, Remote and All India, and taking them away again.
        assert requests.put(f"{api}/auth/profile", headers=b,
                            json={"preferred_locations": ["Gurugram", "Delhi", "Noida"]}).status_code == 200
        assert self.db.users.find_one({"user_id": b_id})["preferred_locations"] == ["Gurgaon", "Delhi", "Noida"]
        assert self.feed_ids(b)[1] == {"job_testdisc_gurgaon", "job_testdisc_delhi", "job_testdisc_noida"}
        requests.put(f"{api}/auth/profile", headers=b, json={"include_remote": True})
        assert "job_testdisc_remote" in self.feed_ids(b)[1]
        requests.put(f"{api}/auth/profile", headers=b, json={"include_remote": False, "search_all_india": True})
        assert {"job_testdisc_mumbai", "job_testdisc_remote"} <= self.feed_ids(b)[1]
        requests.put(f"{api}/auth/profile", headers=b, json={"search_all_india": False, "preferred_locations": ["Gurgaon", "Delhi"]})
        assert self.feed_ids(b)[1] == {"job_testdisc_gurgaon", "job_testdisc_delhi"}

        # Skills from the CV are used in matching: a Tableau job appears once the CV mentions Tableau.
        self.db.users.update_one({"user_id": b_id}, {"$set": {"resume_profile": {"skills": ["Tableau"]}}})
        assert "job_testdisc_tableau" in self.feed_ids(b)[1]

        # Alerts an admin sends by hand follow the same rules: not outside the chosen cities, not before discovery unlocks.
        tok = requests.post(f"{api}/auth/admin/login", json={"email": os.environ.get("ADMIN_EMAIL", "admin@eevolvex.com"),
                                                             "password": os.environ.get("ADMIN_PASSWORD", "")}).json().get("token")
        if tok:
            adm = {"Authorization": f"Bearer {tok}"}
            now = datetime.now(timezone.utc).isoformat()
            ids = {}
            for name, cid, jid in [("mt_testdisc_1", b_id, "job_testdisc_mumbai"), ("mt_testdisc_2", b_id, "job_testdisc_gurgaon"),
                                   ("mt_testdisc_3", a_id, "job_testdisc_gurgaon")]:
                # Background matching may already have created the match: approve it either way.
                self.db.job_matches.update_one({"candidate_id": cid, "job_id": jid},
                                               {"$set": {"status": "approved", "match_score": 75, "updated_at": now},
                                                "$setOnInsert": {"match_id": name, "created_at": now}}, upsert=True)
                ids[name] = self.db.job_matches.find_one({"candidate_id": cid, "job_id": jid})["match_id"]
            out = requests.post(f"{api}/admin/smartmatch/matches/share", headers=adm, json={
                "match_ids": list(ids.values()), "channels": ["in_app"]}).json()["results"]
            res = {name: next(x for x in out if x["match_id"] == mid) for name, mid in ids.items()}
            assert res["mt_testdisc_1"]["result"] == "skipped" and "outside" in res["mt_testdisc_1"]["reason"]
            assert res["mt_testdisc_2"]["result"] == "sent"
            assert res["mt_testdisc_3"]["result"] == "skipped" and "profile" in res["mt_testdisc_3"]["reason"]
            self.db.job_notifications.delete_many({"candidate_id": {"$in": [a_id, b_id]}})

        # Job pages and their employer apply links still work.
        j = requests.get(f"{api}/jobs/job_testdisc_gurgaon").json()["job"]
        assert j["title"] == "Data Analyst"
