"""Lightweight async HTTP link-liveness checker for job application URLs.

Treats clear dead/closed postings (404, 410, closed-job text, redirect to generic /jobs home) as "closed".
Treats bot-walls (403, 429, 999 common on LinkedIn/Naukri) as "unverified" so valid live links are not dropped.
Results are cached on the job document for 24 hours.
"""
import asyncio
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, List
from urllib.parse import urlsplit

import httpx

logger = logging.getLogger("jobradar.job_verify")

CACHE_TTL = timedelta(hours=24)
CLOSED_PATTERNS = re.compile(
    r"no longer accepting applications|"
    r"this job (?:is no longer available|has expired|has been closed|has been filled)|"
    r"job (?:expired|not found|closed)|"
    r"position (?:has been filled|is closed)|"
    r"posting (?:has expired|is no longer active)|"
    r"sorry,\s*this job is no longer|"
    r"couldn['’]t find this job",
    re.I,
)
BOT_WALL_CODES = {401, 403, 405, 429, 999}
GENERIC_PATHS = {"/", "/jobs", "/jobs/", "/careers", "/careers/", "/search", "/jobs/search"}
UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)


def _is_fresh_cache(job: dict, now: datetime) -> bool:
    checked = job.get("link_checked_at")
    status = job.get("link_status")
    if not checked or status not in ("ok", "closed", "unverified"):
        return False
    try:
        dt = datetime.fromisoformat(str(checked).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return now - dt < CACHE_TTL
    except ValueError:
        return False


def _redirected_to_generic(orig_url: str, final_url: str) -> bool:
    if not final_url or final_url == orig_url:
        return False
    op, fp = urlsplit(orig_url), urlsplit(final_url)
    if len(op.path.strip("/")) >= 8 and fp.path in GENERIC_PATHS:
        return True
    return False


async def check_one(client: httpx.AsyncClient, url: str) -> str:
    """Return 'ok', 'closed', or 'unverified' for a single job URL."""
    if not url or not re.match(r"^https?://", url, re.I):
        return "closed"
    try:
        resp = await client.get(url, follow_redirects=True, headers={"User-Agent": UA})
    except httpx.HTTPError:
        return "unverified"
    code = resp.status_code
    if code in (404, 410):
        return "closed"
    if code in BOT_WALL_CODES or code >= 500:
        return "unverified"
    if _redirected_to_generic(url, str(resp.url)):
        return "closed"
    if 200 <= code < 300:
        body = (resp.text or "")[:12000]
        if CLOSED_PATTERNS.search(body):
            return "closed"
        return "ok"
    return "unverified"


async def verify_urls(db, jobs: List[dict], max_concurrency: int = 8, timeout: float = 8.0) -> Dict[str, str]:
    """Check URLs for a list of job dicts and return {job_id: 'ok'|'closed'|'unverified'}.

    Reuses cached `link_status` checked within the last 24h and persists new results back to `db.jobs`.
    """
    if not jobs:
        return {}
    now = datetime.now(timezone.utc)
    now_s = now.isoformat()
    out: Dict[str, str] = {}
    to_check: List[dict] = []
    for j in jobs:
        jid = j.get("job_id")
        if not jid:
            continue
        if _is_fresh_cache(j, now):
            out[jid] = j["link_status"]
        else:
            to_check.append(j)
    if not to_check:
        return out

    sem = asyncio.Semaphore(max_concurrency)
    async with httpx.AsyncClient(timeout=timeout) as client:
        async def run(j: dict):
            url = j.get("application_link") or j.get("original_url") or ""
            async with sem:
                st = await check_one(client, url)
            out[j["job_id"]] = st
            try:
                upd: dict = {"$set": {"link_status": st, "link_checked_at": now_s}}
                if st == "closed":
                    today_s = now.date().isoformat()
                    upd["$set"].update({"expiry_date": today_s, "closed_at_source": True})
                    upd["$addToSet"] = {"flags": "closed_at_source"}
                    if j.get("status") == "Published":
                        upd["$set"].update({"status": "Expired", "last_updated": now_s})
                await db.jobs.update_one({"job_id": j["job_id"]}, upd)
            except Exception as e:  # noqa: BLE001 - cache write failure shouldn't fail delivery
                logger.debug(f"link_status cache update skipped for {j['job_id']}: {e}")

        await asyncio.gather(*(run(j) for j in to_check))
    return out
