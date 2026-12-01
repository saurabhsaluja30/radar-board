# AI Resume Writer: access gating, session lifecycle (real LLM), usage counting, approve/re-approve, security, admin settings
import os
import time
import uuid

import pytest
import requests

from envutil import env_value

BASE_URL = os.environ.get("REACT_APP_BACKEND_URL").rstrip("/")
API = f"{BASE_URL}/api"
CAND = {"email": "test@jobradar.com", "password": "Test@12345"}
STORY = ("i work in travel agency in delhi from 2021 at Skyline Travels. i do flight booking on amadeus, hotel booking, "
         "make holiday package for customers, handle complaints. i manage 2 junior staff.")
STATE = {}


def _login(payload, path="/auth/login"):
    r = requests.post(API + path, json=payload, timeout=30)
    assert r.status_code == 200, r.text
    return {"Authorization": "Bearer " + r.json()["token"]}


@pytest.fixture(scope="module")
def admin():
    return _login({"email": env_value("ADMIN_EMAIL"), "password": env_value("ADMIN_PASSWORD")}, "/auth/admin/login")


@pytest.fixture(scope="module")
def cand():
    return _login(CAND)


def _settings(admin):
    return requests.get(API + "/admin/career/settings", headers=admin, timeout=30).json()["settings"]


def _put(admin, s):
    r = requests.put(API + "/admin/career/settings", headers=admin, timeout=30,
                     json={k: s[k] for k in ("tools", "limits", "period_days", "addons")})
    assert r.status_code == 200, r.text
    return r


def _set_free(admin, v):
    s = _settings(admin)
    s["tools"]["ai_resume_writer"]["free_access"] = v
    _put(admin, s)


@pytest.fixture(scope="module", autouse=True)
def restore(admin):
    yield
    _set_free(admin, False)
    c = _login(CAND)
    for sid in STATE.get("sessions", []):
        requests.delete(f"{API}/career/ai-writer/sessions/{sid}", headers=c, timeout=30)
    for rid in STATE.get("resumes", []):
        requests.delete(f"{API}/career/resumes/{rid}", headers=c, timeout=30)


class TestAiWriter:
    def test_default_settings_have_tool(self, admin):
        s = _settings(admin)
        assert s["tools"]["ai_resume_writer"] == {"enabled": True, "free_access": False}

    def test_gated_for_free_user(self, cand):
        u = requests.get(API + "/career/usage", headers=cand, timeout=30).json()
        t = u["tools"]["ai_resume_writer"]
        assert t["accessible"] is False and "membership" in t["reason"]
        r = requests.post(API + "/career/ai-writer/sessions", headers=cand, timeout=30, json={
            "resume_type": "experienced", "personal": {"full_name": "Test"}, "story": STORY})
        assert r.status_code == 403

    def test_validation(self, admin, cand):
        _set_free(admin, True)
        r = requests.post(API + "/career/ai-writer/sessions", headers=cand, timeout=30, json={
            "resume_type": "manager", "personal": {"full_name": "T"}, "story": STORY})
        assert r.status_code == 400
        r = requests.post(API + "/career/ai-writer/sessions", headers=cand, timeout=30, json={
            "resume_type": "experienced", "personal": {"full_name": "T"}, "story": "too short"})
        assert r.status_code == 400
        r = requests.post(API + "/career/ai-writer/sessions", headers=cand, timeout=30, json={
            "resume_type": "experienced", "personal": {"full_name": "  "}, "story": STORY})
        assert r.status_code == 400

    def test_start_session_real_ai(self, cand):
        before = requests.get(API + "/career/usage", headers=cand, timeout=30).json()["usage"]["resume_generation"]["used"]
        requests.post(API + "/career/consent", headers=cand, timeout=30)
        t = time.time()
        r = requests.post(API + "/career/ai-writer/sessions", headers=cand, timeout=180, json={
            "resume_type": "experienced", "target_role": "Travel Consultant",
            "personal": {"full_name": "TEST_Candidate", "email": "test@jobradar.com"}, "story": STORY})
        print("start took", round(time.time() - t), "s")
        assert r.status_code == 200, r.text
        s = r.json()["session"]
        assert "_id" not in s
        STATE.setdefault("sessions", []).append(s["session_id"])
        STATE["sid"] = s["session_id"]
        assert s["messages"][0]["role"] == "candidate" and s["messages"][1]["role"] == "ai"
        assert len(s["draft"]) >= 2
        assert len(s["questions"]) <= 3
        print("sections:", [x["title"] for x in s["draft"]], "questions:", s["questions"])
        after = requests.get(API + "/career/usage", headers=cand, timeout=30).json()["usage"]["resume_generation"]["used"]
        assert after == before + 1
        STATE["used"] = after

    def test_message_does_not_consume_usage(self, cand):
        sid = STATE["sid"]
        r = requests.post(f"{API}/career/ai-writer/sessions/{sid}/message", headers=cand, timeout=180,
                          json={"text": "I handle about 40 bookings a week. Sales target achieved 110% in 2024. Make the summary shorter."})
        assert r.status_code == 200, r.text
        s = r.json()["session"]
        assert len(s["messages"]) == 4
        body = " ".join(x["content"] for x in s["draft"])
        assert "40" in body or "110" in body
        used = requests.get(API + "/career/usage", headers=cand, timeout=30).json()["usage"]["resume_generation"]["used"]
        assert used == STATE["used"]
        g = requests.get(f"{API}/career/ai-writer/sessions/{sid}", headers=cand, timeout=30).json()["session"]
        assert len(g["messages"]) == 4

    def test_empty_message(self, cand):
        r = requests.post(f"{API}/career/ai-writer/sessions/{STATE['sid']}/message", headers=cand, timeout=30, json={"text": "  "})
        assert r.status_code == 400

    def test_approve_and_reapprove_same_resume(self, cand):
        sid = STATE["sid"]
        r = requests.post(f"{API}/career/ai-writer/sessions/{sid}/approve", headers=cand, timeout=30, json={"template": "modern"})
        assert r.status_code == 200, r.text
        rid = r.json()["resume_id"]
        STATE.setdefault("resumes", []).append(rid)
        res = requests.get(f"{API}/career/resumes/{rid}", headers=cand, timeout=30).json()["resume"]
        assert res["source"] == "ai_writer" and res["template"] == "modern"
        r2 = requests.post(f"{API}/career/ai-writer/sessions/{sid}/approve", headers=cand, timeout=30, json={"template": "classic"})
        assert r2.json()["resume_id"] == rid
        res = requests.get(f"{API}/career/resumes/{rid}", headers=cand, timeout=30).json()["resume"]
        assert res["template"] == "classic"
        lst = requests.get(f"{API}/career/resumes", headers=cand, timeout=30).json()
        items = lst.get("resumes", lst if isinstance(lst, list) else [])
        assert sum(1 for x in items if x.get("resume_id") == rid) == 1
        for fmt in ("pdf", "docx"):
            d = requests.post(f"{API}/career/resumes/{rid}/download-link", headers=cand, timeout=30, json={"format": fmt})
            print(fmt, d.status_code, d.text[:200])
            assert d.status_code == 200
        STATE["rid"] = rid

    def test_list_sessions(self, cand):
        items = requests.get(f"{API}/career/ai-writer/sessions", headers=cand, timeout=30).json()["sessions"]
        me = [x for x in items if x["session_id"] == STATE["sid"]]
        assert me and me[0]["status"] == "approved" and me[0]["resume_id"] == STATE["rid"]

    def test_other_user_cannot_access(self):
        email = f"test_aiw_{uuid.uuid4().hex[:8]}@example.com"
        reg = requests.post(API + "/auth/register", timeout=30, json={
            "full_name": "TEST_Other", "email": email, "mobile": "9000000001", "password": "Test@12345",
            "confirm_password": "Test@12345", "consent": True, "industry": "IT", "current_designation": "Dev",
            "current_salary": "5 LPA", "preferred_location": "Delhi", "preferred_work_mode": "Remote"})
        if reg.status_code != 200:
            pytest.skip("register failed: " + reg.text[:200])
        STATE["other_email"] = email
        h = {"Authorization": "Bearer " + reg.json()["token"]} if reg.json().get("token") else _login({"email": email, "password": "Test@12345"})
        sid = STATE["sid"]
        assert requests.get(f"{API}/career/ai-writer/sessions/{sid}", headers=h, timeout=30).status_code == 404
        assert requests.post(f"{API}/career/ai-writer/sessions/{sid}/message", headers=h, timeout=30, json={"text": "hi"}).status_code == 404
        assert requests.post(f"{API}/career/ai-writer/sessions/{sid}/approve", headers=h, timeout=30, json={}).status_code == 404
        assert requests.delete(f"{API}/career/ai-writer/sessions/{sid}", headers=h, timeout=30).status_code == 404

    def test_delete_session_keeps_resume(self, cand):
        sid = STATE["sid"]
        assert requests.delete(f"{API}/career/ai-writer/sessions/{sid}", headers=cand, timeout=30).status_code == 200
        assert requests.get(f"{API}/career/ai-writer/sessions/{sid}", headers=cand, timeout=30).status_code == 404
        assert requests.get(f"{API}/career/resumes/{STATE['rid']}", headers=cand, timeout=30).status_code == 200

    def test_admin_put_keeps_tool(self, admin):
        s = _settings(admin)
        s["tools"].pop("ai_resume_writer", None)
        _put(admin, s)
        s2 = _settings(admin)
        assert "ai_resume_writer" in s2["tools"]
        assert s2["tools"]["ai_resume_writer"]["free_access"] is False
