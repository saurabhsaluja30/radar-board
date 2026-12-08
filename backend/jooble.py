"""Jooble job search (free, about 100 requests a day). Used first for candidate searches; Apify takes over once the
day's Jooble requests are used up or Jooble returns nothing."""
import logging
import os
import re
from typing import List, Optional

import httpx
from pymongo.errors import DuplicateKeyError

logger = logging.getLogger("jobradar.jooble")

JOOBLE_URL = os.environ.get("JOOBLE_API_URL") or "https://in.jooble.org/api/"  # override only for tests
DAILY_LIMIT = 100
TAG = re.compile(r"<[^>]+>")


def api_key() -> str:
    return (os.environ.get("JOOBLE_API_KEY") or "").strip()


def queries(terms: List[str], skills: List[str]) -> List[str]:
    """One Jooble request per search title; the first also carries the CV's top skills, since Jooble searches the
    whole job text (not only titles)."""
    top = " ".join(s for s in skills[:2] if s and s.lower() not in terms[0].lower()) if terms else ""
    return [f"{terms[0]} {top}".strip()] + list(terms[1:]) if terms else []


def to_item(j: dict) -> dict:
    """Shape a Jooble result like an Actor dataset item, so the shared importer can take it."""
    return {"title": j.get("title") or "", "company": j.get("company") or "", "location": j.get("location") or "",
            "description": " ".join(TAG.sub(" ", j.get("snippet") or "").replace("&nbsp;", " ").split()),
            "url": j.get("link") or "", "salary": j.get("salary") or "", "postedAt": j.get("updated"),
            "jobId": str(j.get("id") or ""), "employmentType": j.get("type") or ""}


async def claim(db, day: str) -> bool:
    """Atomically take one of today's Jooble requests. False once the daily limit is reached."""
    try:
        await db.jooble_usage.find_one_and_update({"_id": day, "count": {"$lt": DAILY_LIMIT}},
                                                  {"$inc": {"count": 1}}, upsert=True)
        return True
    except DuplicateKeyError:
        return False


async def used_up(db, day: str):
    await db.jooble_usage.update_one({"_id": day}, {"$set": {"count": DAILY_LIMIT}}, upsert=True)


async def usage(db, day: str) -> int:
    return int((await db.jooble_usage.find_one({"_id": day}) or {}).get("count", 0))


async def search(db, day: str, keywords: str, location: str, rows: int) -> Optional[List[dict]]:
    """Jobs for one query, or None when today's requests are used up or Jooble is unreachable."""
    key = api_key()
    if not key or not await claim(db, day):
        return None
    try:
        async with httpx.AsyncClient(timeout=20) as c:
            res = await c.post(JOOBLE_URL + key, json={"keywords": keywords, "location": location,
                                                       "ResultOnPage": str(rows), "page": "1"})
    except httpx.HTTPError as e:
        logger.warning(f"jooble unreachable: {e}")
        return None
    if res.status_code in (403, 429):  # Jooble refuses once the key's daily allowance is spent
        await used_up(db, day)
        return None
    if res.status_code != 200:
        logger.warning(f"jooble returned {res.status_code}")
        return None
    return [to_item(j) for j in (res.json().get("jobs") or [])[:rows] if isinstance(j, dict)]
