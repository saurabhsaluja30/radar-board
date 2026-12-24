"""LLM-assisted resume understanding and top-N job reranking.

Uses `litellm` (already in requirements.txt) with automatic key fallback:
  1. EMERGENT_LLM_KEY (existing career.py Emergent setup)
  2. ANTHROPIC_API_KEY
  3. OPENAI_API_KEY
  4. GEMINI_API_KEY

All functions degrade gracefully (returning None / unchanged ordering) when no LLM key is set,
the provider times out, or the response is not valid JSON.
"""
import asyncio
import hashlib
import json
import logging
import os
import re
from typing import Dict, List, Optional, Tuple

import httpx

from locations import canon_city, city_names

logger = logging.getLogger("jobradar.resume_ai")

GEMINI_MODELS = ("gemini-3.1-flash-lite", "gemini-3.5-flash")

_CITY_WORDS = {c.lower() for c in city_names()} | {
    "new delhi", "bengaluru", "gurugram", "bombay", "calcutta", "madras", "secunderabad",
    "trivandrum", "cochin", "ernakulam", "baroda", "vizag", "mysuru", "panaji", "mangaluru",
    "mohali", "panchkula", "greater noida", "virtual", "remote", "hybrid", "onsite", "on-site",
    "work from home", "wfh", "india", "pan india", "anywhere", "n/a", "na",
}


def is_city_or_mode(val: str) -> bool:
    n = " ".join(str(val or "").lower().split()).strip(" ,.-|")
    return not n or n in _CITY_WORDS


def active_provider() -> Optional[Tuple[str, str, str]]:
    """Return (provider_label, model, api_key) for the first configured LLM key, or None."""
    if os.environ.get("EMERGENT_LLM_KEY"):
        return ("emergent", os.environ.get("RESUME_LLM_MODEL") or "anthropic/claude-sonnet-4-6",
                os.environ["EMERGENT_LLM_KEY"])
    if os.environ.get("ANTHROPIC_API_KEY"):
        return ("anthropic", os.environ.get("RESUME_LLM_MODEL") or "anthropic/claude-sonnet-4-6",
                os.environ["ANTHROPIC_API_KEY"])
    if os.environ.get("OPENAI_API_KEY"):
        return ("openai", os.environ.get("RESUME_LLM_MODEL") or "openai/gpt-4o-mini",
                os.environ["OPENAI_API_KEY"])
    if os.environ.get("GEMINI_API_KEY"):
        model = os.environ.get("RESUME_LLM_MODEL") or "gemini-3.1-flash-lite"
        return ("gemini", model.removeprefix("gemini/"), os.environ["GEMINI_API_KEY"])
    return None


def llm_configured() -> bool:
    return active_provider() is not None


def provider_name() -> Optional[str]:
    p = active_provider()
    return p[0] if p else None


def _strip_json(raw: str) -> Optional[dict]:
    if not raw:
        return None
    s = raw.strip()
    m = re.search(r"```(?:json)?\s*(.*?)```", s, re.S)
    if m:
        s = m.group(1).strip()
    try:
        obj = json.loads(s)
        return obj if isinstance(obj, dict) else None
    except json.JSONDecodeError:
        a, b = s.find("{"), s.rfind("}")
        if a != -1 and b > a:
            try:
                obj = json.loads(s[a:b + 1])
                return obj if isinstance(obj, dict) else None
            except json.JSONDecodeError:
                return None
    return None


async def _gemini_json(api_key: str, primary_model: str, system: str, prompt: str,
                       max_tokens: int, timeout: float) -> Optional[dict]:
    """Direct Gemini REST JSON call with model fallback (avoids litellm overhead/hangs)."""
    models = list(dict.fromkeys([primary_model] + list(GEMINI_MODELS)))
    payload = {
        "systemInstruction": {"parts": [{"text": system}]},
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseMimeType": "application/json",
            "temperature": 0.0,
            "maxOutputTokens": max_tokens,
        },
    }
    async with httpx.AsyncClient(timeout=timeout) as client:
        for model in models:
            url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
            try:
                resp = await client.post(url, params={"key": api_key}, json=payload)
            except httpx.HTTPError as e:
                logger.warning(f"resume_ai gemini {model} unreachable: {type(e).__name__}: {str(e)[:120]}")
                continue
            if resp.status_code == 200:
                try:
                    text = resp.json()["candidates"][0]["content"]["parts"][0]["text"]
                    parsed = _strip_json(text)
                    if parsed:
                        return parsed
                except (KeyError, IndexError, TypeError, ValueError) as e:
                    logger.warning(f"resume_ai gemini {model} bad payload: {e}")
                    continue
            logger.warning(f"resume_ai gemini {model} returned {resp.status_code}: {resp.text[:120]}")
            if resp.status_code in (401, 403):
                return None  # bad key: don't retry other models
    return None


async def _emergent_json(api_key: str, system: str, prompt: str, max_tokens: int, timeout: float) -> Optional[dict]:
    """Call Emergent's managed LLM using the same `emergentintegrations.llm.chat.LlmChat` client as career.py."""
    import uuid

    try:
        from emergentintegrations.llm.chat import LlmChat, StreamDone, TextDelta, UserMessage
    except ImportError as e:
        logger.warning(f"resume_ai emergentintegrations unavailable: {e}")
        return None
    try:
        model_spec = ("anthropic", os.environ.get("RESUME_LLM_MODEL") or "claude-sonnet-4-6")
        if "/" in model_spec[1]:
            prov, name = model_spec[1].split("/", 1)
            model_spec = (prov, name)
        chat = (
            LlmChat(
                api_key=api_key,
                session_id=f"resume_ai_{uuid.uuid4().hex}",
                system_message=system + "\nRespond with ONLY a valid JSON object. No markdown fences.",
            )
            .with_model(*model_spec)
            .with_params(max_tokens=max_tokens)
        )

        async def _run() -> str:
            text = ""
            async for ev in chat.stream_message(UserMessage(text=prompt)):
                if isinstance(ev, TextDelta):
                    text += ev.content or ""
                elif isinstance(ev, StreamDone):
                    if ev.content:
                        text = ev.content
                    break
            return text

        raw = await asyncio.wait_for(_run(), timeout=timeout)
        return _strip_json(raw)
    except Exception as e:  # noqa: BLE001 - graceful fallback to regex / deterministic ranking
        logger.warning(f"resume_ai emergent call failed: {type(e).__name__}: {str(e)[:160]}")
        return None


async def llm_json(system: str, prompt: str, max_tokens: int = 1500, timeout: float = 25.0) -> Optional[dict]:
    """Call the first configured LLM and return parsed JSON dict, or None on any failure."""
    prov = active_provider()
    if not prov:
        return None
    label, model, key = prov
    if label == "emergent":
        return await _emergent_json(key, system, prompt, max_tokens, timeout)
    if label == "gemini":
        return await _gemini_json(key, model, system, prompt, max_tokens, timeout)
    try:
        import litellm  # imported lazily so startup stays fast when no LLM key is present

        kwargs: dict = {
            "model": model,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
            "max_tokens": max_tokens,
            "temperature": 0.0,
            "timeout": timeout,
            "api_key": key,
        }
        resp = await asyncio.wait_for(litellm.acompletion(**kwargs), timeout=timeout + 2)
        content = resp.choices[0].message.content if resp and resp.choices else ""
        return _strip_json(content)
    except Exception as e:  # noqa: BLE001 - graceful fallback to regex / deterministic ranking
        logger.warning(f"resume_ai llm_json failed ({label}/{model}): {type(e).__name__}: {str(e)[:160]}")
        return None


def _clean_str_list(vals, limit: int = 12, reject_cities: bool = False) -> List[str]:
    seen, out = set(), []
    for x in vals or []:
        if not isinstance(x, str):
            continue
        s = " ".join(x.split()).strip(" ,;|•")
        if not s or len(s) < 2:
            continue
        if reject_cities and is_city_or_mode(s):
            continue
        k = s.lower()
        if k not in seen:
            seen.add(k)
            out.append(s[:80])
    return out[:limit]


def _from_regex(text: str, rx: dict) -> dict:
    """Build a search profile purely from regex-extracted fields (fallback when LLM is unavailable)."""
    titles = _clean_str_list(
        list(rx.get("preferred_titles") or [])
        + [rx.get("current_designation") or ""]
        + [j.get("title") for j in (rx.get("employment_history") or []) if isinstance(j, dict)],
        limit=6,
        reject_cities=True,
    )
    core = _clean_str_list(rx.get("core_skills") or rx.get("skills") or [], limit=10)
    tools = _clean_str_list(rx.get("tools") or [], limit=12)
    core_low = {c.lower() for c in core}
    secondary = _clean_str_list([s for s in (rx.get("skills") or []) if str(s).lower() not in core_low], limit=20)
    domains = _clean_str_list(rx.get("industry_experience") or [], limit=6)
    locs: List[str] = []
    for loc in list(rx.get("preferred_locations") or []) + ([rx.get("current_location")] if rx.get("current_location") else []):
        c = canon_city(str(loc).split(",")[0]) if loc else None
        if c and c not in locs:
            locs.append(c)
    return {
        "source": "regex",
        "text_hash": hashlib.sha1((text or "")[:60000].encode()).hexdigest()[:16],
        "current_designation": None if is_city_or_mode(rx.get("current_designation") or "") else rx.get("current_designation"),
        "current_company": rx.get("current_company"),
        "employment_history": [
            j for j in (rx.get("employment_history") or [])
            if isinstance(j, dict) and j.get("title") and not is_city_or_mode(j["title"])
        ][:12],
        "target_role_titles": titles,
        "core_skills": core,
        "secondary_skills": secondary,
        "tools": tools,
        "domains": domains,
        "total_experience": rx.get("total_experience"),
        "locations": locs[:5],
    }


EXTRACT_SYSTEM = (
    "You are an expert technical and non-technical recruiter reading a candidate's resume. "
    "Return ONLY valid JSON matching the requested schema. Never invent experience, companies, or skills not supported by the resume. "
    "Never put city names (like Gurugram, Pune, Bengaluru, New Delhi) or work modes (Virtual, Remote) into job titles or designations."
)


async def extract_search_profile(text: str, regex_extracted: Optional[dict] = None) -> dict:
    """Extract a high-accuracy search profile from resume text using LLM when configured, with regex fallback."""
    from resume_parse import extract as regex_extract

    rx = regex_extracted if regex_extracted is not None else regex_extract(text)
    fallback = _from_regex(text, rx)
    if not text or not text.strip() or not llm_configured():
        return fallback

    prompt = (
        "Read this resume carefully (including SUMMARY, EXPERIENCE, SKILLS, EDUCATION) and extract a JSON object with keys:\n"
        '- "current_designation": string or null (actual job title, NEVER a city)\n'
        '- "current_company": string or null\n'
        '- "employment_history": array of {"title": str, "company": str|null, "start": "YYYY-MM"|null, "end": "YYYY-MM"|"Present"|null}\n'
        '- "target_role_titles": array of 3-6 exact job titles recruiters search for (primary title first + close industry synonyms; e.g. for SDET include "Senior SDET", "SDET", "Software Development Engineer in Test", "QA Automation Engineer")\n'
        '- "core_skills": array of top 8-10 defining skills/frameworks ranked by prominence in summary and recent roles (NOT alphabetical)\n'
        '- "secondary_skills": array of up to 15 supporting skills\n'
        '- "tools": array of specific tools/platforms\n'
        '- "domains": array of 1-5 domain/industry tags (e.g. "Trading Systems", "FinTech", "HR Operations")\n'
        '- "total_experience": number (years, float) or null\n'
        '- "locations": array of Indian/global city names explicitly listed as current/preferred\n\n'
        f"RESUME TEXT:\n{text[:14000]}"
    )
    data = await llm_json(EXTRACT_SYSTEM, prompt, max_tokens=1500)
    if not data:
        return fallback

    cur_des = str(data.get("current_designation") or "").strip()[:80] or None
    if cur_des and is_city_or_mode(cur_des):
        cur_des = fallback["current_designation"]

    hist = []
    for j in data.get("employment_history") or []:
        if not isinstance(j, dict):
            continue
        t = str(j.get("title") or "").strip()[:80]
        if not t or is_city_or_mode(t):
            continue
        hist.append({
            "title": t,
            "company": str(j.get("company") or "").strip()[:80] or None,
            "start": j.get("start"),
            "end": j.get("end"),
        })

    titles = _clean_str_list(data.get("target_role_titles") or [], limit=6, reject_cities=True) or fallback["target_role_titles"]
    core = _clean_str_list(data.get("core_skills") or [], limit=10) or fallback["core_skills"]
    tools = _clean_str_list(data.get("tools") or [], limit=15) or fallback["tools"]
    secondary = _clean_str_list(data.get("secondary_skills") or [], limit=20) or fallback["secondary_skills"]
    domains = _clean_str_list(data.get("domains") or [], limit=6) or fallback["domains"]
    locs: List[str] = []
    for raw in data.get("locations") or []:
        c = canon_city(str(raw).split(",")[0]) if raw else None
        if c and c not in locs:
            locs.append(c)
    exp = data.get("total_experience")
    try:
        exp = round(float(exp), 1) if exp is not None and 0 <= float(exp) <= 50 else fallback["total_experience"]
    except (TypeError, ValueError):
        exp = fallback["total_experience"]

    return {
        "source": "llm",
        "text_hash": fallback["text_hash"],
        "current_designation": cur_des,
        "current_company": str(data.get("current_company") or "").strip()[:80] or fallback["current_company"],
        "employment_history": hist[:12] or fallback["employment_history"],
        "target_role_titles": titles,
        "core_skills": core,
        "secondary_skills": secondary,
        "tools": tools,
        "domains": domains,
        "total_experience": exp,
        "locations": locs[:5] or fallback["locations"],
    }


RERANK_SYSTEM = (
    "You are a senior recruiter evaluating whether candidate job postings truly match a candidate's background. "
    "Be strict about role family (e.g. do NOT rank a pure Java Backend Developer above a Python SDET for an SDET candidate, "
    "and mark unrelated role families as 'skip'). Return ONLY valid JSON."
)


async def rerank_jobs(user: dict, scored_jobs: List[Tuple[int, dict]], limit: int) -> List[Dict]:
    """Rerank up to 20 already-gated (score, job) pairs via LLM.

    Returns list of {"job": dict, "score": int, "match_reason": Optional[str]}.
    Falls back cleanly to deterministic SmartMatch order if LLM is unconfigured or fails.
    """
    if not scored_jobs:
        return []
    top_slice = scored_jobs[:20]
    default_out = [{"job": j, "score": sc, "match_reason": None} for sc, j in top_slice[:limit]]
    if not llm_configured() or len(top_slice) <= 1:
        return default_out

    rsp = user.get("resume_search_profile") or {}
    cand_summary = {
        "current_designation": user.get("current_designation") or rsp.get("current_designation"),
        "preferred_titles": user.get("preferred_titles") or rsp.get("target_role_titles") or [],
        "target_role_titles": rsp.get("target_role_titles") or [],
        "core_skills": rsp.get("core_skills") or user.get("primary_skills") or [],
        "tools": rsp.get("tools") or user.get("tools") or [],
        "domains": rsp.get("domains") or [],
        "total_experience": user.get("total_experience") or rsp.get("total_experience"),
        "preferred_locations": user.get("preferred_locations") or [],
        "include_remote": bool(user.get("include_remote")),
    }
    compact_jobs = [
        {
            "job_id": j["job_id"],
            "title": j.get("title"),
            "company": j.get("company"),
            "location": j.get("location"),
            "work_mode": j.get("work_mode"),
            "exp_min": j.get("experience_min"),
            "exp_max": j.get("experience_max"),
            "skills": j.get("required_skills"),
            "desc": (j.get("description") or "")[:900],
            "rule_score": sc,
        }
        for sc, j in top_slice
    ]
    prompt = (
        "Rank these jobs for the candidate and explain each kept match in ONE short plain-English sentence "
        "(<= 18 words, citing real matching skills/role/experience). Mark wrong role families or poor fits as 'skip'.\n"
        'Return JSON: {"ranked": [{"job_id": "...", "fit": "strong"|"good"|"skip", "match_reason": "..."}]}\n\n'
        f"CANDIDATE:\n{json.dumps(cand_summary)}\n\n"
        f"JOBS:\n{json.dumps(compact_jobs)}"
    )
    data = await llm_json(RERANK_SYSTEM, prompt, max_tokens=1500, timeout=25.0)
    if not data or not isinstance(data.get("ranked"), list):
        return default_out

    by_id = {j["job_id"]: (sc, j) for sc, j in top_slice}
    out: List[Dict] = []
    seen = set()
    for row in data["ranked"]:
        if not isinstance(row, dict):
            continue
        jid = row.get("job_id")
        if jid not in by_id or jid in seen:
            continue
        seen.add(jid)
        if str(row.get("fit") or "").lower() == "skip":
            continue
        sc, j = by_id[jid]
        reason = " ".join(str(row.get("match_reason") or "").split())[:160] or None
        out.append({"job": j, "score": sc, "match_reason": reason})
        if len(out) >= limit:
            break
    return out
