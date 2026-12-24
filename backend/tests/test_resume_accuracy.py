"""Regression & accuracy tests for the fixed resume-to-job discovery pipeline.

Covers:
- Dhruv Nagrath real PDF resume text (2-line headers, Summary, SDET skills, core skill ranking, institution)
- Non-tech resume fixtures (HR Manager)
- Fixed Fantastic.jobs actor_input() (never passes fake "Personal: ..." as organizationSearch)
- Configurable Naukri Actor input & provider queue order (Fantastic.jobs -> LinkedIn -> Naukri)
- Alias-aware dedupe_key() (Bengaluru == Bangalore, Gurugram == Gurgaon, New Delhi == Delhi, Navi Mumbai intact)
- SmartMatch QA/SDET family + role_family_mismatch guard (Senior SDET strictly outscores Java Backend)
- job_verify.check_one() (404/410/closed text vs bot-walled 403/999)
- resume_ai.extract_search_profile() & rerank_jobs() (mocked LLM + graceful fallback when unset)
- personal_search.build_search_spec() (no city names, up to 2 cities + Remote)
"""
import asyncio
import os
import sys
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import apify_jobs  # noqa: E402
import job_verify  # noqa: E402
import personal_search  # noqa: E402
import resume_ai  # noqa: E402
import resume_parse  # noqa: E402
import smartmatch  # noqa: E402

DHRUV_RESUME = """Last Updated on 14th September 2026
Dhruv Nagrath
dhruvnagrath1998@gmail.com | 9711585715 | New Delhi, India
https://www.linkedin.com/in/dhruvnagrath20/
SUMMARY
Innovative Senior Software Development Engineer in Test (SDET) with 5+ years of experience specializing
in Python, Pytest, and test automation frameworks. Proven track record of designing scalable automation
systems that accelerated release cycles by 400% and reduced deployment time from 2 days to 0.5 hours.
Skilled in building Python-based testing frameworks, implementing CI/CD pipelines, and optimizing test
coverage (60x increase) for complex, high-performance trading systems.
EDUCATION
MAHARAJA AGRASEN
INSTITUTE OF TECHNOLOGY
B.Tech in Computer Science
2017 - 2021 | New Delhi, India
CGPA: 8.1
SKILLS
•Python , C++, Java
•Data Structures
•Design and Analysis of Algorithms
• Object Oriented Programming
•Scripting - Python, Shell
•Automation Testing
•Manual Testing
•Pytest, RobotFramework, Unittest
•Unit testing, Integration Testing
•API Testing - Postman, Rest Assured
•Stress/Load testing
•Blackbox Testing, Whitebox Testing
•Numpy, Pandas, Seaborn
• Linux, SQL
• Socket Programming- TCP/IP, UDP
•Multithreading
• CI/CD, Ansible, GIT
•Django, Flask
•AWS, GCP
EXPERIENCE
MACQUARIE GROUP | Executive - Software Engineer in Test
Jul 2025 - Present | Gurugram
• Built robust automated test data visualization and reporting tools for trading systems.
• Integrated automated validations into CI/CD pipelines (Git, Ansible, Pytest).
CREDIT SUISSE (ACQUIRED BY UBS) | Exempt Non
Officer/Authorized Officer
Sep 2021 - Jul 2025 | Pune
• Accelerated release cycles by 400% using Python, Pytest and Robot framework.
• Developed extensible indexers and converters for FIX and binary protocols.
• Created an Ansible playbook improving deployment efficiency by 80%.
HASHEDIN BY DELOITTE | Intern
Jul 2021 - Aug 2021 | Bengaluru
• Developed an e-learning platform at HashedIn University.
PEPCODING | Mentor
Jun 2021 - Jul 2021 | Virtual
• Taught an advanced C++ course on data structures and algorithms.
"""

BAD_CITIES = {"gurugram", "gurgaon", "pune", "bengaluru", "bangalore", "new delhi", "delhi", "virtual", "remote"}


def test_dhruv_resume_parse_no_cities_as_titles():
    ex = resume_parse.extract(DHRUV_RESUME)
    cur = (ex.get("current_designation") or "").lower()
    assert "software engineer in test" in cur, ex
    assert cur not in BAD_CITIES
    for j in ex.get("employment_history") or []:
        assert j["title"].lower() not in BAD_CITIES, j
    assert ex.get("current_company") == "MACQUARIE GROUP"
    assert "MAHARAJA AGRASEN" in (ex.get("institution") or "").upper()
    assert ex.get("total_experience") == pytest.approx(5.4, abs=0.5)
    # No mangled fragments from CI/CD or TCP/IP
    skills_l = {s.lower() for s in ex.get("skills") or []}
    for bad in ("ci", "cd", "ip"):
        assert bad not in skills_l, f"mangled token {bad} in {skills_l}"
    assert "ci/cd" in skills_l and "pytest" in skills_l and "robot framework" in skills_l
    # Core skills prioritize Python + Pytest ahead of incidental Java
    core = [s.lower() for s in ex.get("core_skills") or []]
    assert "python" in core[:3] and "pytest" in core[:5], core
    if "java" in core:
        assert core.index("pytest") < core.index("java"), core


def test_search_spec_multi_city_and_remote():
    ex = resume_parse.extract(DHRUV_RESUME)
    user = {
        "role": "candidate",
        "current_designation": "Gurugram",  # simulate legacy bad value stored on profile
        "preferred_titles": ["Gurugram"],
        "preferred_locations": ["Gurugram", "New Delhi", "Noida"],
        "include_remote": True,
        "total_experience": ex["total_experience"],
        "resume_profile": {"skills": ex["skills"], "designations": [j["title"] for j in ex["employment_history"]]},
        "resume_search_profile": {
            "target_role_titles": ["Senior SDET", "SDET", "Software Development Engineer in Test", "QA Automation Engineer"],
            "core_skills": ex["core_skills"],
        },
    }
    spec = personal_search.build_search_spec(user, "2026-12-24")
    assert all(t.lower() not in BAD_CITIES for t in spec["terms"]), spec["terms"]
    assert "Senior SDET" in spec["terms"] and "SDET" in spec["terms"]
    assert len([l for l in spec["locations"] if l != "Remote"]) == 2
    assert "Remote" in spec["locations"]


def test_dedupe_key_city_aliases():
    assert apify_jobs.dedupe_key("Acme", "Senior SDET", "Bengaluru, Karnataka") == \
        apify_jobs.dedupe_key("Acme", "Senior SDET", "Bangalore, India")
    assert apify_jobs.dedupe_key("Acme", "Senior SDET", "Gurugram, Haryana") == \
        apify_jobs.dedupe_key("Acme", "Senior SDET", "Gurgaon, India")
    assert apify_jobs.dedupe_key("Acme", "Senior SDET", "New Delhi") == \
        apify_jobs.dedupe_key("Acme", "Senior SDET", "Delhi, India")
    assert apify_jobs.dedupe_key("Acme", "Senior SDET", "Navi Mumbai") != \
        apify_jobs.dedupe_key("Acme", "Senior SDET", "Navi Delhi")


def test_fantastic_actor_input_and_naukri_queue():
    # Build router with minimal stubs just to test actor_input indirectly via start_runs payload capture
    captured = {}

    class _FakeDB:
        class _Col:
            async def find_one(self, *a, **k):
                return None

            async def count_documents(self, *a, **k):
                return 0

            async def insert_one(self, *a, **k):
                return None

            async def update_one(self, *a, **k):
                return None

            async def update_many(self, *a, **k):
                return None

            def aggregate(self, *a, **k):
                return MagicMock(to_list=AsyncMock(return_value=[]))

        app_settings = _Col()
        apify_runs = _Col()
        job_sources = _Col()

        class _Agg:
            def to_list(self, n):
                return asyncio.sleep(0, result=[])

        def __getattr__(self, name):
            return self._Col()

    fake_db = _FakeDB()

    async def _noop(*a, **k):
        return None

    async def _fake_post(self, method, url, **kw):
        captured["url"] = url
        captured["json"] = kw.get("json")
        return httpx.Response(201, json={"data": {"id": "run1", "defaultDatasetId": "ds1", "status": "RUNNING"}})

    with patch.dict(os.environ, {"APIFY_TOKEN": "tok"}), \
         patch.object(fake_db.app_settings, "find_one", AsyncMock(return_value={
             "paid_runs_approved": True, "posted_within_days": 30, "monthly_budget_usd": 10.0, "per_run_cap_usd": 2.0,
             "fantastic_enabled": True, "naukri_enabled": True, "naukri_actor_id": "acme/naukri-jobs",
         })), \
         patch.object(fake_db.apify_runs, "aggregate", MagicMock(return_value=MagicMock(to_list=AsyncMock(return_value=[])))), \
         patch.object(httpx.AsyncClient, "request", _fake_post):
        _, helpers = apify_jobs.build_router(fake_db, _noop, _noop, lambda: "2026-12-24T00:00:00+00:00", lambda c: None, {})
        src = {
            "source_id": "src_ps_fa_1", "name": "Personal (fantastic_jobs): Senior SDET · Gurugram",
            "url": "", "source_type": apify_jobs.PERSONAL_TYPE, "hidden": True, "permission_status": "Approved",
            "keywords": ["Senior SDET", "QA Automation Engineer"], "locations": ["Gurugram", "Remote"],
            "actor_id": apify_jobs.FANTASTIC_ACTOR, "max_items": 20, "filters": {},
        }
        asyncio.run(helpers["start_runs"]([src], "personal", parallel=True, cap_usd=0.05))

    payload = captured["json"]
    assert "organizationSearch" not in payload, payload
    assert payload["titleSearch"] == ["Senior SDET", "QA Automation Engineer"]
    assert payload["locationSearch"] == ["Gurugram", "Remote"]
    assert payload["timeRange"] == "6m"  # posted_within_days=30 (> 7d)

    # Queue order: Fantastic.jobs -> Naukri (only when enabled + actor id set) -> LinkedIn
    q_full = personal_search.provider_queue(
        {"fantastic_enabled": True, "naukri_enabled": True, "naukri_actor_id": "acme/naukri-jobs"}, apify_ok=True
    )
    assert [p for p, _ in q_full] == ["fantastic_jobs", "apify_naukri", "apify_linkedin"]
    q_no_naukri = personal_search.provider_queue(
        {"fantastic_enabled": True, "naukri_enabled": False, "naukri_actor_id": ""}, apify_ok=True
    )
    assert [p for p, _ in q_no_naukri] == ["fantastic_jobs", "apify_linkedin"]


def test_dedupe_by_company_title_collapses_multicity_reposts():
    scored = [
        (52, {"job_id": "r1", "company": "RBL Bank", "title": "Service Delivery Manager", "original_url": "https://naukri.com/1"}),
        (55, {"job_id": "r2", "company": "RBL Bank", "title": "Service Delivery Manager", "original_url": "https://naukri.com/2"}),
        (52, {"job_id": "r3", "company": "RBL Bank", "title": "Service Delivery Manager", "original_url": "https://naukri.com/3"}),
        (60, {"job_id": "f1", "company": "Foundever", "title": "Operations Manager", "original_url": "https://naukri.com/4"}),
    ]
    out = personal_search.dedupe_by_company_title(scored)
    assert [j["job_id"] for _, j in out] == ["f1", "r2"]


def test_smartmatch_sdet_beats_java_backend():
    ex = resume_parse.extract(DHRUV_RESUME)
    user = {
        "role": "candidate",
        "current_designation": ex["current_designation"],
        "preferred_titles": ["Senior SDET", "Software Engineer in Test"],
        "preferred_locations": ["Gurugram", "New Delhi"],
        "total_experience": ex["total_experience"],
        "primary_skills": ex["core_skills"],
        "resume_profile": {"skills": ex["skills"], "tools": ex.get("tools") or [], "designations": [ex["current_designation"]],
                           "industry_experience": ex.get("industry_experience") or []},
    }
    sdet_jd = ("Senior SDET with 5+ years in Python, Pytest, Robot Framework, Unittest, Postman, "
               "Rest Assured, API Testing, Ansible, CI/CD, Linux, FIX protocol, Docker.")
    java_jd = "Software Engineer Java Backend, 4-7 years, Java, SQL, AWS, GCP, Linux, Git, CI/CD."
    sdet_skills = apify_jobs._skills_in(sdet_jd)
    assert "pytest" in sdet_skills and "robot framework" in sdet_skills and "postman" in sdet_skills, sdet_skills
    assert "rest assured" in sdet_skills and "ansible" in sdet_skills and "api testing" in sdet_skills, sdet_skills

    sdet_job = {
        "title": "Senior SDET (Python / Pytest)", "company": "FinTech", "location": "Gurugram, Haryana",
        "city": "Gurugram", "country": "India", "work_mode": "Hybrid",
        "description": sdet_jd, "required_skills": ", ".join(sdet_skills),
        "experience_min": 4, "experience_max": 7, "industry_category": "IT & Technology",
    }
    java_job = {
        "title": "Software Engineer - Java Backend", "company": "SomeCorp", "location": "Gurugram, Haryana",
        "city": "Gurugram", "country": "India", "work_mode": "Hybrid",
        "description": java_jd, "required_skills": ", ".join(apify_jobs._skills_in(java_jd)),
        "experience_min": 4, "experience_max": 7, "industry_category": "IT & Technology",
    }
    s_sdet = smartmatch.score_match(user, sdet_job, [])
    s_java = smartmatch.score_match(user, java_job, [])
    assert s_sdet["match_score"] > s_java["match_score"], (s_sdet, s_java)
    assert "role_family_mismatch" not in s_sdet["flags"]
    assert "role_family_mismatch" in s_java["flags"], s_java


def test_job_verify_statuses():
    async def run():
        def handler(req: httpx.Request) -> httpx.Response:
            if "dead" in str(req.url):
                return httpx.Response(404)
            if "closed-text" in str(req.url):
                return httpx.Response(200, text="Sorry, this job is no longer accepting applications.")
            if "linkedin" in str(req.url):
                return httpx.Response(999, text="blocked")
            return httpx.Response(200, text="Apply now for Senior SDET role in Gurugram.")

        transport = httpx.MockTransport(handler)
        async with httpx.AsyncClient(transport=transport) as c:
            assert await job_verify.check_one(c, "https://example.com/jobs/dead") == "closed"
            assert await job_verify.check_one(c, "https://example.com/jobs/closed-text") == "closed"
            assert await job_verify.check_one(c, "https://www.linkedin.com/jobs/view/123456") == "unverified"
            assert await job_verify.check_one(c, "https://example.com/jobs/live-123") == "ok"

    asyncio.run(run())


def test_resume_ai_fallback_and_mocked_rerank():
    # Without any LLM key: cleanly returns regex fallback & deterministic order
    env_clear = {k: "" for k in ("EMERGENT_LLM_KEY", "ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY")}
    with patch.dict(os.environ, env_clear, clear=False):
        assert resume_ai.llm_configured() is False
        sp = asyncio.run(resume_ai.extract_search_profile(DHRUV_RESUME))
        assert sp["source"] == "regex"
        assert "software engineer in test" in (sp["current_designation"] or "").lower()

    # With mocked LLM key + response: rerank drops "skip" and attaches match_reason
    j1 = {"job_id": "j1", "title": "Senior SDET", "company": "A", "location": "Gurugram", "description": "Python Pytest"}
    j2 = {"job_id": "j2", "title": "Java Backend", "company": "B", "location": "Gurugram", "description": "Java Spring"}
    mock_resp = {"ranked": [
        {"job_id": "j2", "fit": "skip", "match_reason": "Backend role, not SDET"},
        {"job_id": "j1", "fit": "strong", "match_reason": "Strong match on Python, Pytest, and 5+ yrs SDET."},
    ]}
    with patch.dict(os.environ, {"OPENAI_API_KEY": "sk-test"}, clear=False), \
         patch.object(resume_ai, "llm_json", AsyncMock(return_value=mock_resp)):
        out = asyncio.run(resume_ai.rerank_jobs({}, [(65, j2), (60, j1)], 5))
    assert len(out) == 1 and out[0]["job"]["job_id"] == "j1"
    assert "Pytest" in out[0]["match_reason"]


def test_naukri_blackfalcon_normalise_and_input():
    item = {
        "jobId": "031226505303",
        "title": "Senior SDET",
        "company": {"name": "Macquarie India"},
        "location": ["Gurugram", "Noida"],
        "salary": {"min": 2000000, "max": 3000000, "currency": "INR", "label": "20-30 LPA"},
        "experience": "4-7 Yrs",
        "skills": ["Python", "Pytest", "Robot Framework"],
        "description": "Senior SDET role automating trading systems in Python and Pytest. " * 6,
        "applyUrl": "https://www.naukri.com/job-listings-senior-sdet-031226505303",
        "postedAt": "2026-12-20T10:00:00Z",
        "changeType": "EXPIRED",
    }
    n = apify_jobs.normalise(item)
    assert n["company"] == "Macquarie India"
    assert n["location"] == "Gurugram, Noida" and n["city"] == "Gurugram"
    assert n["salary_min"] == 2000000 and n["salary_max"] == 3000000 and n["salary_range"] == "20-30 LPA"
    assert n["experience_min"] == 4.0 and n["experience_max"] == 7.0
    assert "pytest" in n["required_skills"] and "robot framework" in n["required_skills"]
    assert n["closed_at_source"] is True
    assert n["original_url"].startswith("https://www.naukri.com/job-listings-senior-sdet-")
    assert apify_jobs.NAUKRI_ACTOR == "blackfalcondata/naukri-jobs-feed"

    # Real blackfalcondata/naukri-jobs-feed shape (portalUrl, companyName, minimumExperience, createdDate)
    real_item = {
        "jobId": "081226008865",
        "title": "SDET Python Automation Engineer",
        "companyName": "Epam Systems",
        "location": "Hybrid - Gurugram",
        "minimumExperience": "6",
        "maximumExperience": "11",
        "portalUrl": "https://www.naukri.com/job-listings-sdet-python-epam-081226008865",
        "createdDate": "2026-12-08T06:43:57.473Z",
        "description": "Python Pytest API Testing automation engineer in Gurugram. " * 6,
    }
    rn = apify_jobs.normalise(real_item)
    assert rn["company"] == "Epam Systems"
    assert rn["work_mode"] == "Hybrid"
    assert rn["experience_min"] == 6.0 and rn["experience_max"] == 11.0
    assert rn["original_posted_at"] == "2026-12-08"
    assert rn["application_link"].startswith("https://www.naukri.com/job-listings-sdet-python-epam-")


def test_emergent_llm_chat_path():
    import types

    class _StreamDone:
        def __init__(self, content):
            self.content = content

    class _TextDelta:
        def __init__(self, content):
            self.content = content

    class _UserMessage:
        def __init__(self, text):
            self.text = text

    class _FakeChat:
        def __init__(self, api_key, session_id, system_message):
            self.api_key = api_key
            self.model = None

        def with_model(self, prov, name):
            self.model = (prov, name)
            return self

        def with_params(self, **kw):
            return self

        async def stream_message(self, msg):
            assert self.api_key == "em-test-key"
            assert self.model == ("anthropic", "claude-sonnet-4-6")
            yield _TextDelta('{"ranked": [{"job_id": "j1", "fit": "strong", ')
            yield _StreamDone('{"ranked": [{"job_id": "j1", "fit": "strong", "match_reason": "Great fit"}]}')

    fake_mod = types.SimpleNamespace(LlmChat=_FakeChat, StreamDone=_StreamDone, TextDelta=_TextDelta, UserMessage=_UserMessage)
    with patch.dict(os.environ, {"EMERGENT_LLM_KEY": "em-test-key", "GEMINI_API_KEY": ""}, clear=False), \
         patch.dict(sys.modules, {"emergentintegrations": types.SimpleNamespace(), "emergentintegrations.llm": types.SimpleNamespace(),
                                  "emergentintegrations.llm.chat": fake_mod}):
        assert resume_ai.provider_name() == "emergent"
        res = asyncio.run(resume_ai.llm_json("sys", "prompt"))
    assert res == {"ranked": [{"job_id": "j1", "fit": "strong", "match_reason": "Great fit"}]}



def test_default_expiry_date_and_verify_marks_closed():
    from datetime import date as _date

    today = _date(2026, 12, 25)
    # Missing deadline defaults to posted_at + 30 days
    assert apify_jobs.default_expiry_date("2026-12-10", "", today) == "2027-01-09"
    # Missing posted_at and deadline defaults to import date (today) + 30 days
    assert apify_jobs.default_expiry_date(None, "", today) == "2027-01-24"
    # Earlier explicit deadline wins
    assert apify_jobs.default_expiry_date("2026-12-10", "2026-12-31", today) == "2026-12-31"
    # Far-future deadline is capped at posted_at + 30 days
    assert apify_jobs.default_expiry_date("2026-12-10", "2027-06-01", today) == "2027-01-09"

    # verify_urls() must retire confirmed closed Published jobs and flag closed Draft jobs
    updates = {}

    class _FakeJobsCol:
        async def update_one(self, query, upd):
            updates[query["job_id"]] = upd

    class _FakeDB:
        jobs = _FakeJobsCol()

    async def run():
        def handler(req: httpx.Request) -> httpx.Response:
            if "dead-pub" in str(req.url) or "dead-draft" in str(req.url):
                return httpx.Response(404)
            return httpx.Response(200, text="Apply now")

        mock_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        orig_cls = job_verify.httpx.AsyncClient
        job_verify.httpx.AsyncClient = lambda *a, **k: mock_client
        try:
            jobs = [
                {"job_id": "pub1", "status": "Published", "application_link": "https://example.com/dead-pub"},
                {"job_id": "drf1", "status": "Draft", "application_link": "https://example.com/dead-draft"},
                {"job_id": "ok1", "status": "Published", "application_link": "https://example.com/live"},
            ]
            out = await job_verify.verify_urls(_FakeDB(), jobs)
        finally:
            job_verify.httpx.AsyncClient = orig_cls
        assert out == {"pub1": "closed", "drf1": "closed", "ok1": "ok"}
        assert updates["pub1"]["$set"]["status"] == "Expired"
        assert updates["pub1"]["$set"]["closed_at_source"] is True
        assert updates["pub1"]["$set"]["expiry_date"]
        assert updates["pub1"]["$addToSet"] == {"flags": "closed_at_source"}
        assert "status" not in updates["drf1"]["$set"]
        assert updates["drf1"]["$set"]["closed_at_source"] is True
        assert updates["ok1"]["$set"]["link_status"] == "ok"

    asyncio.run(run())

