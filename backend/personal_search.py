"""Candidate "Find jobs for me": hybrid shared-pool + multi-source live search.

- Pool first: when the candidate already has enough good location-matching jobs among published jobs, no paid
  search runs (optional LLM rerank still orders the top results).
- Search spec builder: uses `resume_search_profile.target_role_titles` (LLM-extracted synonyms or fixed regex)
  + confirmed preferred titles + current designation (NEVER bare city names or work modes), up to 2 preferred
  cities (+ "Remote" when toggled on; or "India" when only All India is enabled), and ranked core skills.
- Provider priority:
    1. Fixed Fantastic.jobs (`fantastic-jobs/career-site-job-listing-api`, direct ATS full JDs)
    2. Apify LinkedIn (`bebity/linkedin-jobs-scraper`, India breadth & mid-size firms)
    3. Apify Naukri (optional, only when enabled + `naukri_actor_id` configured in admin settings)
    4. Jooble (strictly last-resort fallback when Apify is unavailable/capped/exhausted; NEVER blocks top-up)
- Strict accuracy gates in `deliver()`:
    - Posted within 30 days (`not too_old`)
    - `in_candidate_locations(user, j)` must be True
    - No `suspicious` or `role_family_mismatch` flags
    - SmartMatch score >= `personal_min_score` (default 50)
    - Automated HTTP link-liveness check (`job_verify.verify_urls`): drops confirmed `closed` / 404 / 410 links
      while keeping bot-walled (`403`/`429`/`999`) links as `unverified`
    - Optional LLM rerank (top 20 gated jobs -> top 5/10 with 1-line `match_reason`)
- Imported jobs land as Draft / Pending Verification in the Admin Review Queue; searching candidates see their
  own gated, link-checked matches immediately through `personal_results`.
"""
import hashlib
import json
import logging
import re
import uuid
from datetime import date, datetime, time as dtime, timedelta, timezone
from typing import Dict, List, Optional, Tuple

from fastapi import APIRouter, Depends, HTTPException
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

import job_verify
import jooble
import resume_ai
from apify_jobs import FANTASTIC_ACTOR, LINKEDIN_ACTOR, PERSONAL_TYPE, linkedin_levels, too_old
from locations import candidate_locations, in_candidate_locations
from smartmatch import PROFILE_INCOMPLETE_MSG, candidate_lists, discovery_status, score_match

logger = logging.getLogger("jobradar.personal_search")

IST = timezone(timedelta(hours=5, minutes=30))
STALE = timedelta(minutes=10)
ROWS = 10
MAX_TERMS = 4
MAX_CITIES = 2


# --------------------------------------------------------------------------- pure helpers
def ist_day(t: datetime) -> str:
    return t.astimezone(IST).date().isoformat()


def day_start_utc(day: str) -> datetime:
    return datetime.combine(date.fromisoformat(day), dtime.min, tzinfo=IST).astimezone(timezone.utc)


def next_reset_utc(t: datetime) -> datetime:
    return day_start_utc(ist_day(t)) + timedelta(days=1)


def years_of(v) -> Optional[float]:
    if isinstance(v, (int, float)):
        return float(v)
    m = re.search(r"\d+(?:\.\d+)?", str(v or ""))
    return float(m.group(0)) if m else None


def _dedupe_titles(xs: List[str]) -> List[str]:
    seen, out = set(), []
    for x in xs:
        s = " ".join(str(x or "").split())[:80]
        k = s.lower()
        if not s or k in seen or k in ("any", "anywhere", "open") or resume_ai.is_city_or_mode(s):
            continue
        seen.add(k)
        out.append(s)
    return out


def search_terms(user: dict, titles: List[str]) -> List[str]:
    """Up to MAX_TERMS real job titles (never bare city names): profile titles, LLM/regex target titles,
    current designation, and past CV designations."""
    rp = user.get("resume_profile") or {}
    rsp = user.get("resume_search_profile") or {}
    raw = (
        list(titles or [])
        + list(rsp.get("target_role_titles") or [])
        + [user.get("current_designation") or ""]
        + [rsp.get("current_designation") or ""]
        + list(rp.get("designations") or [])
    )
    return _dedupe_titles(raw)[:MAX_TERMS]


def cv_skills(user: dict) -> List[str]:
    """Ranked core skills from `resume_search_profile` first, then `resume_profile` / confirmed profile."""
    rsp = user.get("resume_search_profile") or {}
    sk = rsp.get("core_skills") or (user.get("resume_profile") or {}).get("skills") or user.get("primary_skills") or user.get("skills") or []
    return [x.strip() for x in (sk.split(",") if isinstance(sk, str) else sk) if isinstance(x, str) and x.strip()]


def pick_city(cities: List[str], day: str) -> str:
    return cities[date.fromisoformat(day).toordinal() % len(cities)]


def pick_locations(user: dict, day: str) -> List[str]:
    """Pick up to MAX_CITIES preferred cities (rotating fairly if >2) plus 'Remote' if toggled on."""
    loc = candidate_locations(user)
    cities = list(loc["cities"])
    out: List[str] = []
    if cities:
        if len(cities) <= MAX_CITIES:
            out = cities
        else:
            start = date.fromisoformat(day).toordinal() % len(cities)
            out = [cities[(start + i) % len(cities)] for i in range(MAX_CITIES)]
    elif loc["all_india"]:
        out = ["India"]
    if loc["remote"] and "Remote" not in out:
        out.append("Remote")
    return out or ["India"]


def pick_pair(titles: List[str], cities: List[str], day: str) -> Tuple[str, str]:
    pairs = [(t, c) for t in titles for c in cities]
    return pairs[date.fromisoformat(day).toordinal() % len(pairs)]


def pair_key(title, locs, levels: List[str]) -> str:
    terms = [title] if isinstance(title, str) else list(title)
    loc_list = [locs] if isinstance(locs, str) else list(locs)
    key = terms[0].lower() if len(terms) == 1 else sorted(t.lower() for t in terms)
    lkey = loc_list[0].lower() if len(loc_list) == 1 else sorted(c.lower() for c in loc_list)
    return hashlib.sha1(json.dumps([key, lkey, sorted(levels)]).encode()).hexdigest()[:20]


def build_search_spec(user: dict, day: str) -> dict:
    titles, _ = candidate_lists(user)
    terms = search_terms(user, titles)
    locs = pick_locations(user, day)
    years = years_of(user.get("total_experience"))
    levels = linkedin_levels(int(years)) if years is not None else []
    skills = cv_skills(user)[:10]
    return {
        "terms": terms,
        "locations": locs,
        "city": ", ".join(locs),
        "title": ", ".join(terms),
        "years": years,
        "levels": levels,
        "skills": skills,
        "pair_key": pair_key(terms, locs, levels),
    }


def _company_title_key(job: dict) -> str:
    n = lambda s: re.sub(r"[^a-z0-9]+", " ", (s or "").lower()).strip()  # noqa: E731
    return f"{n(job.get('company'))}|{n(job.get('title'))}"


def dedupe_by_company_title(scored: List[Tuple[int, dict]]) -> List[Tuple[int, dict]]:
    """Keep only the highest-scoring listing per (company, title) so multi-city reposts don't take multiple slots."""
    seen_ct, seen_url, out = set(), set(), []
    for sc, j in sorted(scored, key=lambda x: -x[0]):
        url = (j.get("original_url") or j.get("application_link") or "").strip().lower()
        ct = _company_title_key(j)
        if url and url in seen_url:
            continue
        if ct != "|" and ct in seen_ct:
            continue
        if url:
            seen_url.add(url)
        if ct != "|":
            seen_ct.add(ct)
        out.append((sc, j))
    return out


def provider_queue(s: dict, apify_ok: bool) -> List[Tuple[str, str]]:
    """Ordered list of (provider_name, actor_id) for Apify runs.
    Fantastic.jobs (fast direct ATS) -> Naukri (fast India breadth when enabled) -> LinkedIn (slower fallback)."""
    q: List[Tuple[str, str]] = []
    if not apify_ok:
        return q
    if s.get("fantastic_enabled", True):
        q.append(("fantastic_jobs", FANTASTIC_ACTOR))
    naukri_id = (s.get("naukri_actor_id") or "").strip()
    if s.get("naukri_enabled") and naukri_id:
        q.append(("apify_naukri", naukri_id))
    q.append(("apify_linkedin", LINKEDIN_ACTOR))
    return q


# --------------------------------------------------------------------------- router
def build_router(db, get_current_user, compute_membership, serialize_job, now_iso, sm_helpers, apify_helpers):
    r = APIRouter()
    settings = apify_helpers["settings"]

    def now() -> datetime:
        return datetime.now(timezone.utc)

    def require_candidate(user):
        if user.get("role") != "candidate":
            raise HTTPException(403, "Only candidates can search for jobs")

    async def limit_for(uid: str, s: dict) -> int:
        m = await compute_membership(uid)
        return s["personal_paid_jobs"] if m.get("is_active") else s["personal_free_jobs"]

    async def spent_today(day: str) -> float:
        agg = await db.apify_runs.aggregate([
            {"$match": {"trigger": "personal", "started_at": {"$gte": day_start_utc(day).isoformat()}}},
            {"$group": {"_id": None, "usd": {"$sum": {"$ifNull": ["$cost_usd", "$cost_cap_usd"]}}}}]).to_list(1)
        return round(agg[0]["usd"], 4) if agg else 0.0

    async def eval_job(user: dict, job: dict) -> dict:
        if "score_detail" in sm_helpers:
            return await sm_helpers["score_detail"](user, job)
        return score_match(user, job, [], None)

    async def release(uids: List[str], day: str, search_id: Optional[str] = None, reason: str = ""):
        q: dict = {"user_id": {"$in": uids}, "day": day, "status": "running"}
        if search_id:
            q["search_id"] = search_id
        # Candidates who already received verified jobs from an earlier step keep them; their day counts as used.
        await db.personal_quota.update_many({**q, "delivered": {"$gt": 0}}, {"$set": {"status": "done", "done_at": now_iso()}})
        await db.personal_quota.update_many(q, {"$set": {"status": "free", "released_reason": reason[:200],
                                                         "updated_at": now_iso()}})

    async def gate_and_rank(user: dict, jobs: List[dict], s: dict, need: int) -> List[Dict]:
        """Apply strict accuracy gates (age, location, suspicious, role family, score floor, live link),
        then optionally LLM-rerank top 20 down to `need` with 1-line `match_reason`."""
        min_score = int(s.get("personal_min_score", 50))
        scored: List[Tuple[int, dict]] = []
        for j in jobs:
            if too_old(j.get("original_posted_at")):
                continue
            if not in_candidate_locations(user, j):
                continue
            jflags = set(j.get("flags") or [])
            if "suspicious" in jflags or "closed_at_source" in jflags:
                continue
            try:
                res = await eval_job(user, j)
            except Exception:  # noqa: BLE001
                continue
            sc = int(res.get("normalized_score") if res.get("assessed_max") else (res.get("match_score") or 0))
            rflags = set(res.get("flags") or [])
            if "role_family_mismatch" in rflags:
                continue
            if sc < min_score:
                continue
            scored.append((sc, j))
        scored = dedupe_by_company_title(scored)
        if not scored:
            return []

        # Verify links for the top pool (capped at 20 to bound latency), skipping confirmed dead/closed links.
        candidates = [j for _, j in scored[:20]]
        link_map = await job_verify.verify_urls(db, candidates)
        live: List[Tuple[int, dict]] = []
        for sc, j in scored[:20]:
            st = link_map.get(j["job_id"], "unverified")
            if st == "closed":
                continue
            live.append((sc, {**j, "link_status": st}))
        if not live:
            return []

        if s.get("llm_rerank_enabled", True) and resume_ai.llm_configured():
            return await resume_ai.rerank_jobs(user, live, need)
        return [{"job": j, "score": sc, "match_reason": None} for sc, j in live[:need]]

    async def deliver(search: dict, uids: List[str], final: bool = True) -> bool:
        """Deliver gated, verified jobs to waiting candidates. Returns True if any waiter still needs more jobs."""
        s = await settings()
        job_ids = search.get("job_ids") or []
        any_short = False
        for uid in uids:
            quota = await db.personal_quota.find_one({"user_id": uid, "day": search["day"]}, {"_id": 0})
            if not quota or quota.get("status") != "running" or quota.get("search_id") != search["search_id"]:
                continue
            user = await db.users.find_one({"user_id": uid}, {"_id": 0, "password": 0})
            if not user:
                continue
            limit, had = await limit_for(uid, s), int(quota.get("delivered") or 0)
            need = max(0, limit - had)
            if need == 0:
                await db.personal_quota.update_one({"user_id": uid, "day": search["day"], "search_id": search["search_id"]},
                                                   {"$set": {"status": "done", "done_at": now_iso()}})
                continue
            seen = set(await db.personal_results.distinct("job_id", {"user_id": uid}))
            jobs = await db.jobs.find({"job_id": {"$in": [j for j in job_ids if j not in seen]}},
                                      {"_id": 0, "admin_notes": 0}).to_list(None)
            picked = await gate_and_rank(user, jobs, s, need)
            if not picked:
                if final:
                    await release([uid], search["day"], search["search_id"], "no matching live jobs")
                else:
                    any_short = True
                continue
            at = now_iso()
            try:
                await db.personal_results.insert_many([
                    {"user_id": uid, "job_id": item["job"]["job_id"], "search_id": search["search_id"],
                     "score": item["score"], "match_reason": item.get("match_reason"), "delivered_at": at}
                    for item in picked
                ], ordered=False)
            except Exception:  # noqa: BLE001 - duplicates from concurrent delivery are harmless
                pass
            n = len(picked)
            await db.job_notifications.insert_one({
                "notification_id": f"nt_{uuid.uuid4().hex[:12]}", "candidate_id": uid, "job_id": picked[0]["job"]["job_id"],
                "channel": "in_app", "status": "sent", "source": "personal_search", "match_id": None,
                "subject": f"We found {n} new job{'s' if n != 1 else ''} for you",
                "body": f"{search['title']} in {search['city']}: {n} new job{'s' if n != 1 else ''} picked for your profile.",
                "sent_at": at, "read_at": None, "created_at": at, "updated_at": at, "attempts": 1})
            upd: dict = {"$inc": {"delivered": n}}
            still_short = (had + n) < limit
            if final or not still_short:
                upd["$set"] = {"status": "done", "done_at": at}
            else:
                any_short = True
            await db.personal_quota.update_one({"user_id": uid, "day": search["day"], "search_id": search["search_id"]}, upd)
        return any_short

    async def start_next_apify(search: dict, s: dict) -> bool:
        """Start the next Apify provider in `search['pending_providers']`. Returns True if a run started."""
        pending = list(search.get("pending_providers") or [])
        if not pending:
            return False
        if await spent_today(search["day"]) >= s["personal_daily_cap_usd"]:
            return False
        prov, actor_id = pending.pop(0)
        terms = search.get("terms") or [search.get("title") or ""]
        locs = search.get("locations") or [search.get("city") or "India"]
        years = search.get("years")
        src_id = f"src_ps_{prov[:2]}_{search['pair_key'][:10]}"
        src = {
            "source_id": src_id, "name": f"Personal ({prov}): {search['title']} · {search['city']}"[:120],
            "url": "", "source_type": PERSONAL_TYPE, "hidden": True, "permission_status": "Approved",
            "enabled": False, "frequency": "manual", "keywords": terms, "locations": locs, "filters": {},
            "actor_id": actor_id, "actor_input": None,
            "experience_years": int(years) if years is not None else None,
            "max_items": max(ROWS * len(terms), 20), "category": None,
        }
        await db.job_sources.update_one({"source_id": src_id}, {"$set": src, "$setOnInsert": {
            "date_added": now_iso(), "added_by": "system", "last_checked_at": None, "last_success_at": None,
            "jobs_imported": 0, "failed_attempts": 0, "last_error": None}}, upsert=True)
        remaining = round(s["personal_daily_cap_usd"] - await spent_today(search["day"]), 2)
        try:
            started = await apify_helpers["start_runs"](
                [src], "personal", None, parallel=True,
                cap_usd=max(0.01, min(0.04 * max(1, len(terms)), remaining)),
            )
        except HTTPException as e:
            logger.warning(f"personal_search provider {prov} could not start: {e.detail}")
            await db.personal_searches.update_one(
                {"search_id": search["search_id"]},
                {"$set": {"pending_providers": pending, "last_error": str(e.detail)[:200]}},
            )
            return False
        await db.personal_searches.update_one(
            {"search_id": search["search_id"]},
            {"$set": {"status": "running", "run_id": started[0]["run_id"], "source": prov,
                      "pending_providers": pending, "created_at": now_iso()}},
        )
        return True

    async def jooble_fallback(search: dict, user: dict) -> int:
        """Last-resort Jooble search (only when Apify is unavailable, capped, or exhausted).
        Returns count of imported candidate job IDs added to `search['job_ids']`."""
        if not jooble.api_key():
            return 0
        day = search["day"]
        terms = search.get("terms") or []
        locs = search.get("locations") or ["India"]
        items: List[dict] = []
        for city in locs[:2]:
            loc_q = "" if city.lower() in ("india", "remote") else city
            for q in jooble.queries(terms, cv_skills(user))[:2]:
                kw = f"{q} remote" if city.lower() == "remote" and "remote" not in q.lower() else q
                got = await jooble.search(db, day, kw, loc_q, 2 * ROWS)
                if got is None:
                    break
                items += got
        if not items:
            return 0
        run_id = f"jooble_{search['search_id']}"
        jsrc = {
            "source_id": f"src_pj_{search['pair_key'][:12]}",
            "name": f"Jooble: {search['title']} · {search['city']}"[:120],
            "url": "", "source_type": PERSONAL_TYPE, "hidden": True, "permission_status": "Approved",
            "enabled": False, "frequency": "manual", "keywords": terms, "locations": locs, "filters": {},
            "actor_id": None, "actor_input": None, "category": None,
        }
        await db.job_sources.update_one({"source_id": jsrc["source_id"]}, {"$set": jsrc, "$setOnInsert": {
            "date_added": now_iso(), "added_by": "system", "jobs_imported": 0, "failed_attempts": 0, "last_error": None}},
            upsert=True)
        summary = await apify_helpers["import_items"](items, [jsrc], run_id, via="jooble", source_provider="jooble")
        if summary["created"]:
            sm_helpers["invalidate_jobs"]()
        logs = await db.job_import_logs.find(
            {"run_id": run_id, "job_id": {"$ne": None},
             "action": {"$in": ["created", "updated", "unchanged", "changed_at_source"]}},
            {"_id": 0, "job_id": 1},
        ).to_list(None)
        new_ids = list(dict.fromkeys((search.get("job_ids") or []) + [x["job_id"] for x in logs]))
        await db.personal_searches.update_one(
            {"search_id": search["search_id"]},
            {"$set": {"source": "jooble", "jooble_run_id": run_id, "job_ids": new_ids, "jooble_summary": summary}},
        )
        return len(new_ids)

    async def on_run_finished(run: dict, summary: dict):
        if run.get("trigger") != "personal":
            return
        search = await db.personal_searches.find_one({"run_id": run["run_id"]}, {"_id": 0})
        if not search or search.get("status") == "done":
            return
        s = await settings()
        waiters = search.get("waiters") or []
        if run.get("status") == "SUCCEEDED":
            logs = await db.job_import_logs.find(
                {"run_id": run["run_id"], "job_id": {"$ne": None},
                 "action": {"$in": ["created", "updated", "unchanged", "changed_at_source"]}},
                {"_id": 0, "job_id": 1},
            ).to_list(None)
            job_ids = list(dict.fromkeys((search.get("job_ids") or []) + [x["job_id"] for x in logs if x.get("job_id")]))
            search = await db.personal_searches.find_one_and_update(
                {"search_id": search["search_id"]},
                {"$set": {"job_ids": job_ids}},
                projection={"_id": 0}, return_document=ReturnDocument.AFTER,
            )
            has_next = bool(search.get("pending_providers")) and await spent_today(search["day"]) < s["personal_daily_cap_usd"]
            any_short = await deliver(search, waiters, final=not has_next)
            if any_short and has_next:
                started = await start_next_apify(search, s)
                if started:
                    return
                # Couldn't start next Apify provider: try Jooble last resort before closing.
                search = await db.personal_searches.find_one({"search_id": search["search_id"]}, {"_id": 0}) or search
                user = await db.users.find_one({"user_id": waiters[0]}, {"_id": 0, "password": 0}) if waiters else None
                if user and await jooble_fallback(search, user):
                    search = await db.personal_searches.find_one({"search_id": search["search_id"]}, {"_id": 0}) or search
                await db.personal_searches.update_one({"search_id": search["search_id"]}, {"$set": {"status": "done", "done_at": now_iso()}})
                await deliver(search, waiters, final=True)
                return
            await db.personal_searches.update_one({"search_id": search["search_id"]}, {"$set": {"status": "done", "done_at": now_iso()}})
            return

        # Run failed/aborted/timed-out: try remaining Apify providers or Jooble before giving up.
        if search.get("pending_providers") and await spent_today(search["day"]) < s["personal_daily_cap_usd"]:
            if await start_next_apify(search, s):
                return
        user = await db.users.find_one({"user_id": waiters[0]}, {"_id": 0, "password": 0}) if waiters else None
        if user and await jooble_fallback(search, user):
            search = await db.personal_searches.find_one({"search_id": search["search_id"]}, {"_id": 0}) or search
            await db.personal_searches.update_one({"search_id": search["search_id"]}, {"$set": {"status": "done", "done_at": now_iso()}})
            await deliver(search, waiters, final=True)
            return
        await db.personal_searches.update_one({"search_id": search["search_id"]}, {"$set": {"status": "failed"}})
        await release(waiters, search["day"], search["search_id"], f"run {run.get('status')}")

    apify_helpers["after_finalize"].append(on_run_finished)

    async def status_payload(user: dict, s: Optional[dict] = None) -> dict:
        s = s or await settings()
        uid, t = user["user_id"], now()
        day = ist_day(t)
        quota = await db.personal_quota.find_one({"user_id": uid, "day": day}, {"_id": 0}) or {}
        status = quota.get("status") or "free"
        if status == "running" and quota.get("started_at", "") < (t - STALE).isoformat():
            status = "free"
        m = await compute_membership(uid)
        rows = await db.personal_results.find({"user_id": uid}, {"_id": 0}).sort([("delivered_at", -1), ("score", -1)]).to_list(30)
        jobs = {j["job_id"]: j for j in await db.jobs.find({"job_id": {"$in": [x["job_id"] for x in rows]}},
                                                          {"_id": 0, "admin_notes": 0, "verification_score": 0}).to_list(None)}
        search = await db.personal_searches.find_one(
            {"search_id": quota.get("search_id")}, {"_id": 0, "title": 1, "city": 1, "source": 1}
        ) if quota.get("search_id") else None
        enabled = bool(s["personal_search_enabled"] and ((s["paid_runs_approved"] and apify_helpers["token"]()) or jooble.api_key()))
        ready = discovery_status(user)["ready"]
        if not ready:
            rows = []
        return {
            "enabled": enabled, "ready": ready, "status": status, "delivered_today": quota.get("delivered", 0),
            "limit": s["personal_paid_jobs"] if m.get("is_active") else s["personal_free_jobs"],
            "is_member": bool(m.get("is_active")), "next_reset_at": next_reset_utc(t).isoformat(),
            "searching_for": search, "started_at": quota.get("started_at") if status == "running" else None,
            "jobs": [
                {**serialize_job(jobs[x["job_id"]], bool(m.get("is_active"))),
                 "found_at": x["delivered_at"], "match_score": x.get("score"),
                 "match_reason": x.get("match_reason"),
                 "source_provider": jobs[x["job_id"]].get("source_provider") or jobs[x["job_id"]].get("imported_via")}
                for x in rows if x["job_id"] in jobs
            ],
        }

    @r.get("/me/job-search")
    async def my_search(user=Depends(get_current_user)):
        require_candidate(user)
        return await status_payload(user)

    @r.post("/me/job-search")
    async def find_jobs(user=Depends(get_current_user)):
        require_candidate(user)
        s = await settings()
        apify_ok = bool(s["paid_runs_approved"] and apify_helpers["token"]())
        if not s["personal_search_enabled"] or not (apify_ok or jooble.api_key()):
            raise HTTPException(503, "Job search isn't available right now. Your matches below are still updated daily.")
        uid, t = user["user_id"], now()
        day = ist_day(t)
        disc = discovery_status(user)
        if not disc["ready"]:
            raise HTTPException(400, PROFILE_INCOMPLETE_MSG if disc["completion"] < 100 else
                                "Upload your CV first, so we can find jobs that match it." if not disc["has_resume"] else
                                "Choose your preferred job locations first.")
        spec = build_search_spec(user, day)
        if not spec["terms"]:
            raise HTTPException(400, "Add your preferred job titles first.")

        # Pool first: skip paid searches when the DB pool already has enough good matches.
        n = await sm_helpers["relevant_count"](user)
        if n >= s["personal_db_threshold"]:
            return {"mode": "database", "matches": n, **await status_payload(user, s)}

        # Atomic daily claim per candidate.
        try:
            await db.personal_quota.find_one_and_update(
                {"user_id": uid, "day": day, "$or": [{"status": "free"},
                                                     {"status": "running", "started_at": {"$lt": (t - STALE).isoformat()}}]},
                {"$set": {"status": "running", "started_at": t.isoformat(), "search_id": None},
                 "$inc": {"attempts": 1}}, upsert=True)
        except DuplicateKeyError:
            return {"mode": "already", **await status_payload(user, s)}

        try:
            key = spec["pair_key"]
            search = await db.personal_searches.find_one({"day": day, "pair_key": key}, {"_id": 0})
            fresh = search and (
                search["status"] == "done" or
                (search["status"] in ("starting", "running") and search.get("created_at", "") >= (t - STALE).isoformat())
            )
            if fresh:
                await db.personal_searches.update_one({"search_id": search["search_id"]}, {"$addToSet": {"waiters": uid}})
                await db.personal_quota.update_one({"user_id": uid, "day": day}, {"$set": {"search_id": search["search_id"]}})
                if search["status"] == "done":
                    await deliver(search, [uid], final=True)
                return {"mode": "shared", **await status_payload(user, s)}

            pending = provider_queue(s, apify_ok)
            search_id = f"ps_{uuid.uuid4().hex[:12]}"
            doc = {
                "search_id": search_id, "day": day, "pair_key": key,
                "title": spec["title"], "terms": spec["terms"],
                "city": spec["city"], "locations": spec["locations"],
                "years": spec["years"], "levels": spec["levels"],
                "skills": spec["skills"],
                "pending_providers": pending,
                "status": "starting", "waiters": [uid], "job_ids": [], "run_id": None,
                "created_at": t.isoformat(),
            }
            if search:
                await db.personal_searches.update_one({"search_id": search["search_id"]}, {"$set": doc})
                search_id = doc["search_id"]
            else:
                try:
                    await db.personal_searches.insert_one(dict(doc))
                except DuplicateKeyError:
                    other = await db.personal_searches.find_one({"day": day, "pair_key": key}, {"_id": 0})
                    await db.personal_searches.update_one({"search_id": other["search_id"]}, {"$addToSet": {"waiters": uid}})
                    await db.personal_quota.update_one({"user_id": uid, "day": day}, {"$set": {"search_id": other["search_id"]}})
                    return {"mode": "shared", **await status_payload(user, s)}
            await db.personal_quota.update_one({"user_id": uid, "day": day}, {"$set": {"search_id": search_id}})

            # Try Apify providers first (Fantastic.jobs -> LinkedIn -> optional Naukri).
            while doc["pending_providers"] and await spent_today(day) < s["personal_daily_cap_usd"]:
                if await start_next_apify(doc, s):
                    return {"mode": "started", **await status_payload(user, s)}
                doc = await db.personal_searches.find_one({"search_id": search_id}, {"_id": 0}) or doc

            # Last resort: Jooble (strictly gated inside deliver()).
            if jooble.api_key():
                if await jooble_fallback(doc, user):
                    doc = await db.personal_searches.find_one({"search_id": search_id}, {"_id": 0}) or doc
                    await db.personal_searches.update_one({"search_id": search_id}, {"$set": {"status": "done", "done_at": now_iso()}})
                    await deliver(doc, doc.get("waiters") or [uid], final=True)
                    return {"mode": "started", **await status_payload(user, s)}

            await db.personal_searches.update_one({"search_id": search_id}, {"$set": {"status": "failed", "error": "no source"}})
            await release([uid], day, search_id, "no source left today")
            raise HTTPException(429, "Live job search is paused for today. Try again tomorrow.")
        except HTTPException:
            await release([uid], day, reason="not started")
            raise

    return r
