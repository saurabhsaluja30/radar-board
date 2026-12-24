# Email provider rate-limit cooldown + email-retry cron selection + every-15 fan-out + crons.yml validity
# Unit tests (in-process, mocked provider/db) + live tests against REACT_APP_BACKEND_URL (only @example.com logs are retried;
# any other failed log is parked during the live tests and restored afterwards so no real person gets an email).
import asyncio
import os
import sys
import time
import uuid
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
import requests
import yaml
from pymongo import MongoClient

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from envutil import env_value  # noqa: E402

import server  # noqa: E402

BASE_URL = (os.environ.get("REACT_APP_BACKEND_URL") or "").rstrip("/")
API = f"{BASE_URL}/api"
SECRET = env_value("WEBHOOK_CRON_SECRET")
MONGO = MongoClient(env_value("MONGO_URL"))[env_value("DB_NAME")]
UID = uuid.uuid4().hex[:6]
PARK = f"parked_T1_{UID}"


# ---------------------------------------------------------------- crons.yml
class TestCronsYaml:
    def test_crons_yaml_valid_for_platform(self):
        crons_path = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), ".emergent", "crons.yml")
        with open(crons_path) as f:
            data = yaml.safe_load(f)
        crons = data["crons"]
        assert len(crons) == 3
        allowed = {"name", "description", "cron", "timezone", "endpoint", "method", "enabled"}
        by = {c["name"]: c for c in crons}
        for c in crons:
            assert set(c) <= allowed, c
            assert len(c["name"]) <= 21
            if c.get("timezone") and c["timezone"] != "UTC":
                m, h = c["cron"].split()[:2]
                assert m.isdigit() and h.isdigit(), c
        assert by["tracker-reminders"]["cron"] == "30 9 * * *" and by["tracker-reminders"]["timezone"] == "Asia/Kolkata"
        assert by["apify-daily"]["cron"] == "0 6 * * *" and by["apify-daily"]["timezone"] == "Asia/Kolkata"
        assert by["every-15"]["cron"] == "*/15 * * * *" and "timezone" not in by["every-15"]
        assert by["every-15"]["endpoint"].endswith("/api/cron/every-15")


# ---------------------------------------------------------------- unit: cooldown
class FakeColl:
    def __init__(self):
        self.inserted, self.updates = [], []

    async def insert_one(self, d):
        self.inserted.append(d)

    async def update_one(self, q, u):
        self.updates.append((q, u))

    async def find_one(self, q, p=None):
        return {"user_id": q.get("user_id")}


@pytest.fixture
def fake(monkeypatch):
    fdb = SimpleNamespace(email_logs=FakeColl(), users=FakeColl())
    monkeypatch.setattr(server, "db", fdb)
    monkeypatch.setattr(server, "EMAIL_KEY", "fake-key")
    monkeypatch.setitem(server._email_last, "cool_until", 0.0)
    yield fdb
    server._email_last["cool_until"] = 0.0


class TestCooldownUnit:
    def test_429_starts_cooldown_and_second_send_skips_provider(self, fake, monkeypatch):
        calls = []

        async def fake_send(to, subject, html):
            calls.append(to)
            return SimpleNamespace(status_code=429, text="rate limited", headers={}, json=lambda: {})

        monkeypatch.setattr(server, "_paced_send", fake_send)
        html = server._wrap_email("Hi", "<p>x</p>")

        async def go():
            a = await server.send_and_log_email(candidate_id=None, to="a@example.com", email_type="t", subject="s", html=html)
            assert server._email_cooling()
            left = server._email_last["cool_until"] - asyncio.get_event_loop().time()
            assert 110 < left <= 120
            b = await server.send_and_log_email(candidate_id=None, to="b@example.com", email_type="t", subject="s", html=html)
            return a, b

        a, b = asyncio.run(go())
        assert calls == ["a@example.com"]  # second send made no provider call
        for log in (a, b):
            assert log["delivery_status"] == "failed"
            assert log["rate_limited"] is True
            assert log["error_message"] == server.RATE_LIMIT_MSG
        assert all(d.get("retry_html") == html for d in fake.email_logs.inserted)
        assert len(fake.email_logs.inserted) == 2

    def test_non_429_failure_no_cooldown(self, fake, monkeypatch):
        async def fake_send(to, subject, html):
            return SimpleNamespace(status_code=422, text="invalid", headers={}, json=lambda: {})

        monkeypatch.setattr(server, "_paced_send", fake_send)
        html = server._wrap_email("Hi", "<p>x</p>")

        async def go():
            r = await server.send_and_log_email(candidate_id=None, to="a@example.com", email_type="t", subject="s", html=html)
            return r, server._email_cooling()

        r, cooling = asyncio.run(go())
        assert not cooling
        assert r["delivery_status"] == "failed" and not r.get("rate_limited")
        assert r["error_message"].startswith("422")

    def test_resend_restores_rest_when_cooldown_mid_batch(self, fake, monkeypatch):
        sent = []

        async def fake_sal(**kw):
            sent.append(kw["to"])
            server._email_last["cool_until"] = asyncio.get_event_loop().time() + 120  # provider 429 on first

        monkeypatch.setattr(server, "send_and_log_email", fake_sal)
        failed = [{"email_id": f"e{i}", "candidate_id": None, "to": f"x{i}@example.com", "email_type": "t",
                   "subject": "s", "retry_html": f"<p>{i}</p>", "retry_count": 1} for i in range(3)]
        asyncio.run(server._resend(failed))
        assert sent == ["x0@example.com"]
        ups = fake.email_logs.updates
        assert [q["email_id"] for q, _ in ups] == ["e1", "e2"]
        for (q, u), f in zip(ups, failed[1:]):
            assert u["$set"] == {"delivery_status": "failed", "retry_html": f["retry_html"]}


# ---------------------------------------------------------------- live
live = pytest.mark.skipif(not BASE_URL, reason="REACT_APP_BACKEND_URL not set")


def _hdr(tok=SECRET, wid=None):
    h = {"Authorization": f"Bearer {tok}"}
    if wid:
        h["X-Webhook-Id"] = wid
    return h


@pytest.fixture(scope="module")
def parked():
    """Park every pre-existing failed+retryable log that isn't an @example.com address so the crons can't email real people."""
    ids = [d["email_id"] for d in MONGO.email_logs.find(
        {"delivery_status": "failed", "retry_html": {"$exists": True}, "to": {"$not": {"$regex": "@example\\.com$"}}},
        {"_id": 0, "email_id": 1})]
    if ids:
        MONGO.email_logs.update_many({"email_id": {"$in": ids}}, {"$set": {"delivery_status": PARK}})
    mine = []
    yield mine
    if ids:
        MONGO.email_logs.update_many({"email_id": {"$in": ids}, "delivery_status": PARK}, {"$set": {"delivery_status": "failed"}})
    tos = [m["to"] for m in mine]
    MONGO.email_logs.delete_many({"email_id": {"$in": [m["email_id"] for m in mine]}})
    MONGO.email_logs.delete_many({"to": {"$in": tos}})
    assert MONGO.email_logs.count_documents({"delivery_status": PARK}) == 0


def _mk(mine, tag, *, rc, rl=None, err="500: boom", age_min=60, html=True):
    old = (datetime(2001, 1, 1, tzinfo=timezone.utc) + timedelta(minutes=len(mine))) if age_min else datetime.now(timezone.utc)
    d = {"email_id": f"email_T1{UID}{tag}", "candidate_id": None, "to": f"test_t1_{tag}_{UID}@example.com",
         "email_type": "announcement", "subject": f"TEST_retry {tag}", "date_sent": old.isoformat(),
         "created_at": old.isoformat(), "delivery_status": "failed", "error_message": err, "retry_count": rc}
    if rl is not None:
        d["rate_limited"] = rl
    if html:
        d["retry_html"] = server._wrap_email("TEST", f"<p>{tag}</p>")
    MONGO.email_logs.insert_one(dict(d))
    mine.append(d)
    return d


@live
class TestCronLive:
    def test_every15_auth(self):
        assert requests.post(f"{API}/cron/every-15", timeout=30).status_code == 401
        assert requests.post(f"{API}/cron/every-15", headers=_hdr("wrong"), timeout=30).status_code == 401
        assert requests.post(f"{API}/cron/email-retry", headers=_hdr("wrong"), timeout=30).status_code == 401

    def test_email_retry_selection(self, parked):
        el = {
            "A_norl_rc1": _mk(parked, "A", rc=1),
            "B_norl_rc2": _mk(parked, "B", rc=2),
            "C_rl_rc11": _mk(parked, "C", rc=11, rl=True, err=server.RATE_LIMIT_MSG),
            "D_rl_rc12": _mk(parked, "D", rc=12, rl=True, err=server.RATE_LIMIT_MSG),
            "E_rlmsg_rc5": _mk(parked, "E", rc=5, err="Email service rate limit reached — use Retry failed"),
            "F_recent": _mk(parked, "F", rc=0, age_min=0),
            "G_nohtml": _mk(parked, "G", rc=0, html=False),
        }
        r = requests.post(f"{API}/cron/email-retry", headers=_hdr(), timeout=30)
        assert r.status_code == 200 and r.json()["accepted"] is True
        print("queued", r.json())
        time.sleep(15)
        st = {k: MONGO.email_logs.find_one({"email_id": v["email_id"]}, {"_id": 0}) for k, v in el.items()}
        new = {k: list(MONGO.email_logs.find({"to": v["to"], "email_id": {"$ne": v["email_id"]}}, {"_id": 0, "retry_html": 0}))
               for k, v in el.items()}
        for k in st:
            print(k, st[k]["delivery_status"], "retry_html" in st[k], [(n["delivery_status"], n.get("retry_count"), n.get("error_message")) for n in new[k]])
        # never selected: untouched, no new log
        for k in ("B_norl_rc2", "D_rl_rc12", "F_recent", "G_nohtml"):
            assert st[k]["delivery_status"] == "failed" and not new[k], k
        # selected: either re-sent (old -> retried, new log with retry_count+1) or put back intact because cooling
        for k, rc in (("A_norl_rc1", 2), ("C_rl_rc11", 12), ("E_rlmsg_rc5", 6)):
            if new[k]:
                assert st[k]["delivery_status"] == "retried" and "retry_html" not in st[k], k
                assert new[k][0]["retry_count"] == rc, k
            else:
                assert st[k]["delivery_status"] == "failed" and "retry_html" in st[k], (k, st[k])

    def test_every15_fanout(self, parked):
        wid = f"test-{uuid.uuid4().hex[:10]}"
        r = requests.post(f"{API}/cron/every-15", headers=_hdr(wid=wid), timeout=30)
        assert r.status_code == 200 and r.json() == {"accepted": True}
        doc = None
        for _ in range(20):
            doc = MONGO.cron_runs.find_one({"run_id": f"{wid}:/api/cron/resume-retry"}, {"_id": 0})
            if doc:
                break
            time.sleep(1)
        assert doc and doc["name"] == "resume-retry"
        print("cron_runs for run:", list(MONGO.cron_runs.find({"run_id": {"$regex": f"^{wid}"}}, {"_id": 0, "run_id": 1, "name": 1})))
        MONGO.cron_runs.delete_many({"run_id": {"$regex": f"^{wid}:"}})

    def test_admin_retry_failed_regression(self, parked):
        pw = os.environ.get("ADMIN_PASSWORD")
        if not pw:
            pytest.skip("ADMIN_PASSWORD not set")
        r = requests.post(f"{API}/auth/admin/login", json={"email": os.environ.get("ADMIN_EMAIL", "admin@eevolvex.com"), "password": pw}, timeout=30)
        if r.status_code != 200:
            pytest.skip(f"admin login {r.status_code}")
        s = requests.Session()
        s.headers["Authorization"] = f"Bearer {r.json()['token']}"
        lg = s.get(f"{API}/admin/emails", timeout=30)
        assert lg.status_code == 200 and "emails" in lg.json() and "retryable" in lg.json()
        rr = s.post(f"{API}/admin/emails/retry-failed", timeout=30)
        assert rr.status_code == 200 and isinstance(rr.json()["queued"], int)
        print("retry-failed", rr.json())
        time.sleep(5)
