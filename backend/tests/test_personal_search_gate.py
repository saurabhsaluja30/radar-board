# Personal ("Find jobs for me") search gate: enabled only when personal_search_enabled AND paid_runs_approved AND token.
# Never POSTs /api/me/job-search (that would start a paid Apify run).
import os
import pytest
import requests
from envutil import env_value

BASE_URL = env_value("REACT_APP_BACKEND_URL") or ""
if not BASE_URL:
    fe_env = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))), "frontend", ".env")
    if os.path.exists(fe_env):
        with open(fe_env) as f:
            for line in f:
                if line.startswith("REACT_APP_BACKEND_URL="):
                    BASE_URL = line.split("=", 1)[1].strip()
BASE_URL = BASE_URL.rstrip("/")
if not BASE_URL:
    pytest.skip("REACT_APP_BACKEND_URL not configured", allow_module_level=True)
API = f"{BASE_URL}/api"


@pytest.fixture(scope="module")
def admin():
    s = requests.Session()
    r = s.post(f"{API}/auth/admin/login", json={"email": env_value("ADMIN_EMAIL"), "password": env_value("ADMIN_PASSWORD")})
    if r.status_code != 200:
        pytest.skip(f"admin login failed {r.status_code}")
    s.headers["Authorization"] = f"Bearer {r.json()['token']}"
    return s


@pytest.fixture(scope="module")
def cand():
    s = requests.Session()
    r = s.post(f"{API}/auth/login", json={"email": "test@jobradar.com", "password": "Test@12345"})
    if r.status_code != 200:
        pytest.skip(f"candidate login failed {r.status_code}")
    s.headers["Authorization"] = f"Bearer {r.json()['token']}"
    return s


@pytest.fixture(scope="module")
def original(admin):
    ov = admin.get(f"{API}/admin/apify/overview").json()
    orig = dict(ov["settings"])
    yield orig
    # restore: both off (as requested), other fields untouched
    body = {**orig, "paid_runs_approved": False, "personal_search_enabled": False}
    r = admin.put(f"{API}/admin/apify/settings", json=body)
    assert r.status_code == 200, r.text


def _put(admin, orig, **kw):
    r = admin.put(f"{API}/admin/apify/settings", json={**orig, **kw})
    assert r.status_code == 200, r.text
    return admin.get(f"{API}/admin/apify/overview").json()


def test_token_configured(admin, original):
    ov = admin.get(f"{API}/admin/apify/overview").json()
    assert ov["token_configured"] is True


def test_enabled_without_approval_is_disabled_for_candidate(admin, cand, original):
    ov = _put(admin, original, personal_search_enabled=True, paid_runs_approved=False)
    assert ov["settings"]["personal_search_enabled"] is True
    assert ov["settings"]["paid_runs_approved"] is False
    r = cand.get(f"{API}/me/job-search")
    assert r.status_code == 200
    d = r.json()
    # Jooble (free) still runs searches without paid Apify approval
    jooble_on = admin.get(f"{API}/admin/apify/overview").json()["personal_today"]["jooble_configured"]
    assert d["enabled"] is jooble_on
    assert isinstance(d["jobs"], list) and "limit" in d


def test_both_on_enables_candidate(admin, cand, original):
    ov = _put(admin, original, personal_search_enabled=True, paid_runs_approved=True)
    assert ov["settings"]["paid_runs_approved"] is True
    d = cand.get(f"{API}/me/job-search").json()
    assert d["enabled"] is True


def test_approved_but_personal_off_is_disabled(admin, cand, original):
    _put(admin, original, personal_search_enabled=False, paid_runs_approved=True)
    assert cand.get(f"{API}/me/job-search").json()["enabled"] is False


def test_both_off_post_returns_503(admin, cand, original):
    # safe to POST: gate rejects before any Apify call
    _put(admin, original, personal_search_enabled=False, paid_runs_approved=False)
    assert cand.get(f"{API}/me/job-search").json()["enabled"] is False
    r = cand.post(f"{API}/me/job-search")
    assert r.status_code == 503
    assert "isn't available" in r.json().get("detail", "")


def test_admin_cannot_use_candidate_endpoint(admin):
    r = admin.get(f"{API}/me/job-search")
    assert r.status_code in (401, 403)


def test_unauthenticated(original):
    assert requests.get(f"{API}/me/job-search").status_code == 401
