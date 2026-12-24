import hmac
import asyncio
import os
import re
import uuid
import logging
import ipaddress
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlparse
from pathlib import Path
from datetime import datetime, timezone, timedelta
from typing import List, Optional

import hashlib
import secrets

import bcrypt
import httpx
from fastapi import FastAPI, APIRouter, Depends, HTTPException, Header, Query, Request
from dotenv import load_dotenv
import locations as _loc
from starlette.middleware.cors import CORSMiddleware
from motor.motor_asyncio import AsyncIOMotorClient
from pydantic import BaseModel, EmailStr, Field
from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError

import ratelimit as _rl

ROOT_DIR = Path(__file__).parent
load_dotenv(ROOT_DIR / ".env")

mongo_url = os.environ["MONGO_URL"]
client = AsyncIOMotorClient(mongo_url)
db = client[os.environ["DB_NAME"]]
import ops as _ops  # noqa: E402
from payments import payment_mode  # noqa: E402
_ops.init(db)

logging.basicConfig(level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s")
logger = logging.getLogger("jobradar")

app = FastAPI(title="JobRadar by Evolveminds")
api = APIRouter(prefix="/api")

# ---------------------------------------------------------------------------
# Email (Emergent-managed Resend)
# ---------------------------------------------------------------------------
EMAIL_BASE_URL = "https://integrations.emergentagent.com"
EMAIL_KEY = os.environ.get("EMERGENT_EMAIL_KEY")
EMAIL_FROM_NAME = os.environ.get("EMAIL_FROM_NAME", "JobRadar by Evolveminds")

_SHORTENERS = ("bit.ly", "tinyurl.com", "t.co", "is.gd", "cutt.ly", "goo.gl", "rebrand.ly")
_CRED_ASK = ("reply with your password", "reply with the code", "send your password", "cvv",
             "send us your password", "enter your password below", "confirm your card number",
             "your full card number", "seed phrase", "recovery phrase", "verify your card",
             "social security number", "confirm your bank details")
_HOSTISH = re.compile(r"\b(?:https?://)?((?:[a-z0-9-]+\.)+[a-z]{2,})", re.I)


def _host_ok(host: str) -> bool:
    if not host or "xn--" in host:
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    return not any(host == s or host.endswith("." + s) for s in _SHORTENERS)


def _same_site(shown: str, real: str) -> bool:
    return shown == real or real.endswith("." + shown) or shown.endswith("." + real)


class _EmailScan(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tags, self.urls, self.anchors = set(), [], []
        self._href, self._text = None, []

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag.lower())
        self.urls += [v for k, v in attrs if k.lower() in ("href", "src") and v]
        if tag.lower() == "a":
            self._href = dict((k.lower(), v) for k, v in attrs).get("href")
            self._text = []

    def handle_data(self, data):
        if self._href is not None:
            self._text.append(data)

    def handle_endtag(self, tag):
        if tag.lower() == "a" and self._href is not None:
            self.anchors.append((self._href, "".join(self._text)))
            self._href, self._text = None, []


def _assert_safe_email(subject: str, html: str) -> None:
    scan = _EmailScan()
    scan.feed(html)
    if scan.tags & {"form", "input", "textarea", "select"}:
        raise ValueError("No forms or input fields in email (G2)")
    body = f"{subject}\n{html}".lower()
    for p in _CRED_ASK:
        if p in body:
            raise ValueError(f"Email asks the recipient for credentials: {p!r} (G2)")
    for url in scan.urls:
        low = url.strip().lower()
        if low.startswith(("mailto:", "tel:", "cid:", "#")):
            continue
        if not low.startswith("https://"):
            raise ValueError(f"Email links/assets must be absolute https: {url!r} (G3)")
        host = urlparse(low).hostname or ""
        if not _host_ok(host) or urlparse(low).username is not None:
            raise ValueError(f"Shortened, numeric-host or credential-bearing URL: {url!r} (G3)")
    for href, text in scan.anchors:
        real = urlparse(href.strip().lower()).hostname or ""
        if not real:
            continue
        for m in _HOSTISH.finditer(text):
            if not _same_site(m.group(1).lower(), real):
                raise ValueError(f"Anchor text {m.group(1)!r} != real link host {real!r} (G3)")


def _wrap_email(title: str, inner: str) -> str:
    return (
        '<table role="presentation" width="100%" style="background:#F5F3FF;padding:24px 0;'
        'font-family:Arial,Helvetica,sans-serif"><tr><td align="center">'
        '<table role="presentation" width="560" style="background:#FFFFFF;border-radius:16px;overflow:hidden">'
        '<tr><td style="background:#6D28D9;padding:20px 28px">'
        '<span style="color:#FFFFFF;font-size:20px;font-weight:700">JobRadar</span>'
        '<span style="color:#DDD6FE;font-size:13px"> by Evolveminds</span></td></tr>'
        f'<tr><td style="padding:28px"><h1 style="color:#4C1D95;font-size:20px;margin:0 0 16px">{escape(title)}</h1>'
        f'{inner}</td></tr>'
        '<tr><td style="padding:18px 28px;background:#F5F3FF">'
        '<p style="color:#6B7280;font-size:12px;margin:0">JobRadar by Evolveminds &mdash; Stop Searching. Start Discovering.</p>'
        '<p style="color:#9CA3AF;font-size:11px;margin:8px 0 0">We never ask for your password or card details by email. '
        'JobRadar provides curated job information for discovery only and does not guarantee employment.</p>'
        '</td></tr></table></td></tr></table>'
    )


async def send_and_log_email(*, candidate_id: Optional[str], to: str, email_type: str, subject: str, html: str,
                             retry_count: int = 0):
    """Log every email, attempt real send via Resend, never raise to the caller."""
    log = {
        "email_id": f"email_{uuid.uuid4().hex[:12]}",
        "candidate_id": candidate_id,
        "to": to,
        "email_type": email_type,
        "subject": subject,
        "date_sent": now_iso(),
        "delivery_status": "logged",
        "error_message": None,
        "created_at": now_iso(),
    }
    try:
        _assert_safe_email(subject, html)
        if EMAIL_KEY and _email_cooling():
            # Provider limit hit recently: don't call it again yet; the email-retry cron re-sends this later.
            log["delivery_status"] = "failed"
            log["error_message"] = RATE_LIMIT_MSG
            log["rate_limited"] = True
        elif EMAIL_KEY:
            resp = await _paced_send(to, subject, html)
            if resp.status_code == 429:
                _email_last["cool_until"] = asyncio.get_event_loop().time() + EMAIL_COOLDOWN
                log["rate_limited"] = True
            if resp.status_code in (200, 202):
                log["delivery_status"] = "sent"
                try:
                    log["provider_id"] = resp.json().get("id")
                except Exception:
                    pass
            else:
                log["delivery_status"] = "failed"
                log["error_message"] = (RATE_LIMIT_MSG if resp.status_code == 429
                                        else f"{resp.status_code}: {resp.text[:200]}")
    except Exception as e:
        log["delivery_status"] = "failed"
        log["error_message"] = str(e)[:200]
    if log["delivery_status"] == "failed":
        log["retry_html"] = html
        log["retry_count"] = retry_count
    await db.email_logs.insert_one(dict(log))
    log.pop("retry_html", None)
    return log


_bg_tasks: set = set()
_announce_inflight: dict = {}


def _bg(coro):
    t = asyncio.create_task(coro)
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)


_email_lock = asyncio.Lock()
_email_last = {"t": 0.0, "cool_until": 0.0}
EMAIL_MIN_GAP = 0.6
EMAIL_COOLDOWN = 120  # seconds to stop calling the provider after a 429
RATE_LIMIT_MSG = "Email service limit reached — will be re-sent automatically"


def _email_cooling() -> bool:
    return asyncio.get_event_loop().time() < _email_last["cool_until"]


async def _paced_send(to: str, subject: str, html: str):
    """Serialise sends with a minimum gap and back off on 429 so bulk sends stay under the provider limit."""
    resp = None
    for attempt in range(2):
        async with _email_lock:
            wait = EMAIL_MIN_GAP - (asyncio.get_event_loop().time() - _email_last["t"])
            if wait > 0:
                await asyncio.sleep(wait)
            async with httpx.AsyncClient(timeout=30) as c:
                resp = await c.post(f"{EMAIL_BASE_URL}/api/v1/email/send", headers={"X-Email-Key": EMAIL_KEY},
                                    json={"to": [to], "subject": subject, "html": html, "from_name": EMAIL_FROM_NAME})
            _email_last["t"] = asyncio.get_event_loop().time()
        if resp.status_code != 429:
            return resp
        try:
            delay = float(resp.headers.get("retry-after") or 0)
        except ValueError:
            delay = 0
        if attempt == 0:
            await asyncio.sleep(min(max(delay, 3), 10))
    return resp


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def now_iso() -> str:
    return now_utc().isoformat()


def live_job_q(**extra) -> dict:
    """Publicly visible jobs: published, verified and not past expiry. Filters expiry itself so it stays
    correct between the (throttled) expiry sweeps."""
    q = {"status": "Published", "verification_status": "Verified",
         "$and": [{"$or": [{"expiry_date": {"$exists": False}}, {"expiry_date": {"$in": [None, ""]}},
                           {"expiry_date": {"$gte": now_utc().date().isoformat()}}]}]}
    q.update(extra)
    return q


def hash_pw(pw: str) -> str:
    return bcrypt.hashpw(pw.encode(), bcrypt.gensalt()).decode()


def check_pw(pw: str, hashed: str) -> bool:
    try:
        return bcrypt.checkpw(pw.encode(), hashed.encode())
    except Exception:
        return False


# Old builds seeded the admin with this password. It is kept only to detect and rotate it at startup.
LEGACY_ADMIN_PASSWORD = "Admin@12345"


def _env_flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in ("1", "true", "yes", "on")


def parse_dt(v) -> Optional[datetime]:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v if v.tzinfo else v.replace(tzinfo=timezone.utc)
    try:
        d = datetime.fromisoformat(str(v))
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except Exception:
        return None


SIGNED_OUT_ELSEWHERE = ("You were signed out because your account was signed in on another device. "
                        "Each JobRadar account can be used on one device at a time.")


async def create_session(user_id: str) -> str:
    token = f"jr_{uuid.uuid4().hex}{uuid.uuid4().hex}"
    u = await db.users.find_one({"user_id": user_id}, {"_id": 0, "role": 1})
    if (u or {}).get("role") == "candidate":
        # One device at a time: a new login signs out every other device for this candidate.
        await db.user_sessions.update_many({"user_id": user_id, "revoked": {"$ne": True}},
                                           {"$set": {"revoked": True, "revoked_at": now_iso()}})
    await db.user_sessions.insert_one({
        "session_token": token,
        "user_id": user_id,
        "created_at": now_iso(),
        "expires_at": (now_utc() + timedelta(days=7)).isoformat(),
    })
    return token


DISCLAIMER = ("JobRadar by Evolveminds provides curated job information for discovery purposes only. "
              "We do not guarantee interviews, selection, employment, salary, or response from employers. "
              "Candidates are responsible for applying directly and verifying job information.")


# ---------------------------------------------------------------------------
# Auth dependencies
# ---------------------------------------------------------------------------
USER_SAFE = {"_id": 0, "password": 0, "reset_token_hash": 0, "login_code_hash": 0}


async def get_current_user(authorization: Optional[str] = Header(None)):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Not authenticated")
    token = authorization.split(" ", 1)[1].strip()
    session = await db.user_sessions.find_one({"session_token": token}, {"_id": 0})
    if not session:
        raise HTTPException(status_code=401, detail="Invalid session")
    if session.get("revoked"):
        raise HTTPException(status_code=401, detail=SIGNED_OUT_ELSEWHERE)
    exp = parse_dt(session.get("expires_at"))
    if exp and exp < now_utc():
        raise HTTPException(status_code=401, detail="Session expired")
    user = await db.users.find_one({"user_id": session["user_id"]}, USER_SAFE)
    if not user:
        raise HTTPException(status_code=401, detail="User not found")
    if user.get("suspended"):
        raise HTTPException(status_code=403, detail="Account suspended")
    return user


async def get_optional_user(authorization: Optional[str] = Header(None)):
    if not authorization:
        return None
    try:
        return await get_current_user(authorization)
    except HTTPException:
        return None


async def require_admin(user=Depends(get_current_user)):
    if user.get("role") != "admin":
        raise HTTPException(status_code=403, detail="Admin access required")
    return user


# ---------------------------------------------------------------------------
# Membership computation
# ---------------------------------------------------------------------------
async def compute_membership(candidate_id: str) -> dict:
    """Compute effective membership status dynamically from latest subscription."""
    sub = await db.subscriptions.find_one(
        {"candidate_id": candidate_id}, {"_id": 0}, sort=[("created_at", -1)]
    )
    return membership_from_sub(sub)


async def compute_memberships(candidate_ids: Optional[list] = None) -> dict:
    """Bulk compute_membership: {candidate_id: membership} from one aggregation over subscriptions.
    `None` means every candidate that has a subscription; ids with no subscription get the empty membership."""
    pipeline = []
    if candidate_ids is not None:
        pipeline.append({"$match": {"candidate_id": {"$in": list(candidate_ids)}}})
    pipeline += [{"$sort": {"candidate_id": 1, "created_at": -1}},
                 {"$group": {"_id": "$candidate_id", "sub": {"$first": "$$ROOT"}}}]
    latest = {d["_id"]: d["sub"] for d in await db.subscriptions.aggregate(pipeline, allowDiskUse=True).to_list(None)}
    ids = candidate_ids if candidate_ids is not None else latest.keys()
    return {cid: membership_from_sub(latest.get(cid)) for cid in ids}


def membership_from_sub(sub: Optional[dict]) -> dict:
    base = {
        "status": "no_membership", "is_active": False, "plan_id": None, "plan_name": None,
        "start_date": None, "expiry_date": None, "days_remaining": 0,
        "is_demo": False, "subscription_id": None,
    }
    if not sub:
        return base
    status = sub.get("status")
    expiry = parse_dt(sub.get("expiry_date"))
    days = 0
    if expiry:
        days = (expiry - now_utc()).days
    if status == "cancelled":
        eff = "cancelled"
        is_active = False
    elif status == "payment_failed":
        eff = "payment_failed"
        is_active = False
    elif status == "pending":
        eff = "pending"
        is_active = False
    elif status == "active":
        if expiry and expiry < now_utc():
            eff = "expired"
            is_active = False
            days = 0
        elif days <= 7:
            eff = "expiring_soon"
            is_active = True
        else:
            eff = "active"
            is_active = True
    else:
        eff = "expired"
        is_active = False
        days = 0
    return {
        "status": eff, "is_active": is_active,
        "plan_id": sub.get("plan_id"), "plan_name": sub.get("plan_name"),
        "start_date": sub.get("start_date"), "expiry_date": sub.get("expiry_date"),
        "days_remaining": max(0, days), "is_demo": sub.get("is_demo", True),
        "subscription_id": sub.get("subscription_id"),
    }


# ---------------------------------------------------------------------------
# Job serialization
# ---------------------------------------------------------------------------
PREVIEW_FIELDS = ["job_id", "title", "company", "function", "sub_function", "industry", "experience_min", "experience_max",
                  "date_published", "expiry_date", "job_source", "source_provider", "full_description", "link_status",
                  "industry_category", "designation", "region", "location", "city", "country",
                  "currency", "visa_info", "experience_required", "work_mode", "employment_type",
                  "date_added", "last_updated", "featured", "status", "application_deadline",
                  "company_logo", "views", "saves"]
PREMIUM_FIELDS = ["description", "key_responsibilities", "required_skills", "preferred_skills",
                  "recruiter_name", "recruiter_email", "application_link", "source_link",
                  "salary_range"]


def serialize_job(job: dict, is_member: bool, is_saved: bool = False) -> dict:
    out = {k: job.get(k) for k in PREVIEW_FIELDS}
    desc = job.get("description") or ""
    out["preview"] = (desc[:180] + "...") if len(desc) > 180 else desc
    out["is_saved"] = is_saved
    out["locked"] = not is_member
    if is_member:
        for k in PREMIUM_FIELDS:
            out[k] = job.get(k)
    return out


async def audit_log(admin: dict, action: str, entity: str, entity_id: str, details: Optional[dict] = None):
    await db.admin_audit_log.insert_one({"audit_id": f"au_{uuid.uuid4().hex[:12]}", "admin_id": admin["user_id"],
                                         "admin_email": admin.get("email"), "action": action, "entity": entity,
                                         "entity_id": entity_id, "details": details or {}, "at": now_iso()})


def _validate_job(job: dict):
    if job.get("verification_status") not in ("Pending Verification", "Verified", "Rejected"):
        raise HTTPException(status_code=400, detail="Invalid verification status")
    if job.get("status") not in ("Draft", "Published", "Unpublished", "Expired", "Closed", "Archived"):
        raise HTTPException(status_code=400, detail="Invalid job status")
    lo, hi = job.get("experience_min"), job.get("experience_max")
    if lo is not None and hi is not None and lo > hi:
        raise HTTPException(status_code=400, detail="Minimum experience cannot exceed maximum")
    lo, hi = job.get("salary_min"), job.get("salary_max")
    if lo is not None and hi is not None and lo > hi:
        raise HTTPException(status_code=400, detail="Minimum salary cannot exceed maximum")
    for k in ("expiry_date", "date_received"):
        if job.get(k):
            try:
                datetime.fromisoformat(job[k][:10])
            except ValueError:
                raise HTTPException(status_code=400, detail=f"{k.replace('_', ' ')} must be YYYY-MM-DD")
            job[k] = job[k][:10]


# ---------------------------------------------------------------------------
# Pydantic request models
# ---------------------------------------------------------------------------
class RegisterReq(BaseModel):
    preferred_locations: Optional[List[str]] = None
    full_name: str
    email: EmailStr
    mobile: str
    password: str
    confirm_password: str
    preferred_function: Optional[str] = None
    preferred_location: Optional[str] = None
    preferred_experience: Optional[str] = None
    industry: Optional[str] = None
    current_designation: Optional[str] = None
    current_salary: Optional[str] = None
    preferred_industries: Optional[List[str]] = None
    preferred_designation: Optional[str] = None
    preferred_work_mode: Optional[str] = None
    consent: bool = False
    talent_db_consent: Optional[bool] = None


class LoginReq(BaseModel):
    email: EmailStr
    password: str


class QuickRegisterReq(BaseModel):
    full_name: str
    email: EmailStr
    mobile: str = ""
    accept_terms: bool = False
    recruitment_comms: bool = False


class CodeRequestReq(BaseModel):
    email: EmailStr


class CodeVerifyReq(BaseModel):
    email: EmailStr
    code: str


class GoogleCompleteReq(BaseModel):
    pending_token: str
    mobile: str = ""
    accept_terms: bool = False
    recruitment_comms: bool = False


class SetPwReq(BaseModel):
    new_password: str


class SessionReq(BaseModel):
    session_id: str
    accept_terms: bool = False
    recruitment_comms: Optional[bool] = None


class ForgotReq(BaseModel):
    email: EmailStr


class ResetReq(BaseModel):
    email: EmailStr
    token: str
    new_password: str


class ChangePwReq(BaseModel):
    current_password: str
    new_password: str


class ProfileReq(BaseModel):
    full_name: Optional[str] = None
    mobile: Optional[str] = None
    preferred_function: Optional[str] = None
    preferred_location: Optional[str] = None
    preferred_experience: Optional[str] = None
    industry: Optional[str] = None
    current_designation: Optional[str] = None
    current_salary: Optional[str] = None
    preferred_industries: Optional[List[str]] = None
    preferred_designation: Optional[str] = None
    preferred_work_mode: Optional[str] = None
    total_experience: Optional[float] = None
    current_company: Optional[str] = None
    expected_ctc: Optional[float] = None
    expected_ctc_currency: Optional[str] = None
    primary_skills: Optional[List[str]] = None
    secondary_skills: Optional[List[str]] = None
    preferred_titles: Optional[List[str]] = None
    preferred_locations: Optional[List[str]] = None
    search_all_india: Optional[bool] = None
    include_remote: Optional[bool] = None
    preferred_country: Optional[str] = None
    notice_period: Optional[str] = None
    willing_to_relocate: Optional[bool] = None
    employment_type_pref: Optional[str] = None
    profile_status: Optional[str] = None
    job_alert_consent: Optional[bool] = None
    talent_db_consent: Optional[bool] = None
    current_location: Optional[str] = None
    relevant_experience: Optional[float] = None
    tools: Optional[List[str]] = None
    certifications: Optional[List[str]] = None
    highest_qualification: Optional[str] = None
    institution: Optional[str] = None
    preferred_countries: Optional[List[str]] = None
    alert_muted_industries: Optional[List[str]] = None
    job_alert_frequency: Optional[str] = None


class CheckoutReq(BaseModel):
    plan_id: str


class JobReq(BaseModel):
    title: str
    company: str
    function: Optional[str] = ""
    sub_function: Optional[str] = ""
    industry: Optional[str] = ""
    industry_category: Optional[str] = ""
    designation: Optional[str] = ""
    region: Optional[str] = "India"
    location: Optional[str] = ""
    city: Optional[str] = ""
    country: Optional[str] = "India"
    currency: Optional[str] = "INR"
    visa_info: Optional[str] = ""
    work_mode: Optional[str] = "Work From Office"
    experience_required: Optional[str] = ""
    salary_range: Optional[str] = ""
    employment_type: Optional[str] = "Full-time"
    description: Optional[str] = ""
    key_responsibilities: Optional[str] = ""
    required_skills: Optional[str] = ""
    preferred_skills: Optional[str] = ""
    recruiter_name: Optional[str] = ""
    recruiter_email: Optional[str] = ""
    application_link: Optional[str] = ""
    source_link: Optional[str] = ""
    application_deadline: Optional[str] = ""
    status: Optional[str] = "Published"
    featured: Optional[bool] = False
    verification_score: Optional[int] = 80
    admin_notes: Optional[str] = ""
    company_logo: Optional[str] = ""
    verification_status: Optional[str] = "Pending Verification"
    experience_min: Optional[float] = None
    experience_max: Optional[float] = None
    salary_min: Optional[float] = None
    salary_max: Optional[float] = None
    qualifications: Optional[str] = ""
    mandatory_requirements: Optional[str] = ""
    notice_period_pref: Optional[str] = ""
    job_source: Optional[str] = ""
    date_received: Optional[str] = ""
    expiry_date: Optional[str] = ""


class PlanReq(BaseModel):
    name: str
    price: float
    duration_days: int
    currency: str = "INR"
    active: bool = True
    featured: bool = False
    tagline: Optional[str] = ""


class DevActionReq(BaseModel):
    candidate_id: str
    action: str


class AnnouncementReq(BaseModel):
    subject: str
    message: str


# ===========================================================================
# AUTH ROUTES
# ===========================================================================
MIN_PASSWORD = 8
RESET_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"  # no 0/O/1/I so codes are easy to type
RESET_MAX_ATTEMPTS = 5


def _check_password_strength(pw: str) -> None:
    if len(pw or "") < MIN_PASSWORD:
        raise HTTPException(status_code=400, detail=f"Password must be at least {MIN_PASSWORD} characters")
    if pw.isdigit() or pw.isalpha():
        raise HTTPException(status_code=400, detail="Password must contain both letters and numbers")


def _hash_reset_code(code: str) -> str:
    return hashlib.sha256(code.strip().upper().encode()).hexdigest()


TERMS_VERSION = "2026-12"
PRIVACY_VERSION = "2026-12"
LOGIN_CODE_MINUTES = 10
LOGIN_CODE_MAX_ATTEMPTS = 5
PENDING_SIGNUP_MINUTES = 15


async def _record_terms(user_id: str, method: str, recruitment_comms: Optional[bool]) -> None:
    """Terms/Privacy acceptance and the separate, optional recruitment-communications choice, kept as consent records."""
    at = now_iso()
    fields = {"consent": True, "terms_accepted_at": at, "terms_version": TERMS_VERSION, "privacy_version": PRIVACY_VERSION}
    if recruitment_comms is not None:
        fields["recruitment_comms_consent"] = bool(recruitment_comms)
    await db.users.update_one({"user_id": user_id}, {"$set": fields})
    recs = [{"type": "terms_privacy", "granted": True, "terms_version": TERMS_VERSION, "privacy_version": PRIVACY_VERSION}]
    if recruitment_comms is not None:
        recs.append({"type": "recruitment_communications", "granted": bool(recruitment_comms)})
    await db.consent_records.insert_many([{**r, "consent_id": f"cs_{uuid.uuid4().hex[:12]}", "user_id": user_id,
                                           "source": f"registration:{method}", "at": at} for r in recs])


def _welcome_html(first_name: str, offer: str) -> str:
    site = (os.environ.get("SITE_URL") or "").rstrip("/")
    p = lambda t: f'<p style="color:#374151;font-size:15px;line-height:1.55">{t}</p>'  # noqa: E731
    tools = [("Resume–JD Matching", "Upload your resume and paste any job description to understand how well your resume matches the role and get suggestions for improvement."),
             ("AI Resume Builder", "Create a professional, ATS-friendly resume with AI assistance."),
             ("AI Resume Analyser", "Get insights into your resume and identify areas for improvement."),
             ("AI Interview Coach", "Prepare for interviews with AI-powered practice and feedback."),
             ("Job Search &amp; Discovery", "Explore published job opportunities and discover relevant openings.")]
    items = "".join(f'<p style="color:#374151;font-size:15px;margin:0 0 10px"><strong>{i}. {t}</strong><br>{d}</p>'
                    for i, (t, d) in enumerate(tools, 1))
    offer_note = p(_welcome_line(offer)) if offer in ("granted", "waitlisted") else ""
    return _wrap_email("Welcome to JobRadar!", (
        p(f"Hi {escape(first_name)},") + p("Welcome to JobRadar by EvolveMinds! 🎉") + p("We're glad to have you onboard.")
        + p("JobRadar is designed to make your career journey smarter with AI-powered tools.")
        + p("<strong>Here's what you can explore:</strong>") + items + offer_note
        + '<h2 style="color:#4C1D95;font-size:17px;margin:20px 0 8px">One Important Step!</h2>'
        + p("To get the best experience from JobRadar, please complete your candidate profile and upload your latest resume.")
        + p("A complete profile helps JobRadar understand your skills, experience and preferences so it can provide more relevant job recommendations.")
        + f'<p style="margin:18px 0"><a href="{site}/profile" style="background:#6D28D9;color:#FFFFFF;padding:12px 22px;'
          'border-radius:10px;text-decoration:none;font-weight:700;font-size:15px">Complete My Profile</a></p>'
        + p(f'You can log in anytime at:<br><a href="{site}" style="color:#6D28D9">{escape(site)}</a>')
        + p("We're also looking forward to staying connected with you through EvolveMinds for suitable future career opportunities.")
        + p("Wishing you success in your career journey!") + p("Team JobRadar<br>By EvolveMinds 💜")))


async def _send_welcome(user_id: str, offer: str) -> None:
    """One welcome email per account: the first caller claims welcome_sent_at, so repeats are skipped."""
    u = await db.users.find_one_and_update({"user_id": user_id, "welcome_sent_at": {"$exists": False}},
                                           {"$set": {"welcome_sent_at": now_iso()}})
    if not u:
        return
    first = ((u.get("full_name") or "").strip().split(" ") or [""])[0] or "there"
    _bg(send_and_log_email(candidate_id=user_id, to=u["email"], email_type="welcome",
                           subject="Welcome to JobRadar – Let's Make Your Job Search Smarter!",
                           html=_welcome_html(first, offer)))


def _clean_mobile(mobile: str) -> str:
    """Digits with an optional leading +; 10-15 digits (e.g. 9876543210 or +91 98765 43210)."""
    raw = (mobile or "").strip()
    digits = re.sub(r"\D", "", raw)
    if not 10 <= len(digits) <= 15 or re.search(r"[^\d\s+()-]", raw):
        raise HTTPException(status_code=400, detail="Please enter a valid mobile number")
    return ("+" if raw.startswith("+") else "") + digits


def _clean_name(name: str) -> str:
    n = " ".join((name or "").replace("<", " ").replace(">", " ").split())[:80]
    if len(n) < 2:
        raise HTTPException(status_code=400, detail="Please enter your full name")
    return n


async def _create_candidate(email: str, full_name: str, provider: str, picture: Optional[str] = None,
                            mobile: Optional[str] = None) -> str:
    user_id = f"user_{uuid.uuid4().hex[:12]}"
    try:
        await db.users.insert_one({
            "user_id": user_id, "email": email, "full_name": full_name, "mobile": mobile, "password": None,
            "role": "candidate", "auth_provider": provider, "picture": picture, "preferred_function": None,
            "preferred_location": None, "preferred_experience": None, "consent": True, "talent_db_consent": False,
            "suspended": False, "created_at": now_iso(), "updated_at": now_iso(), "status": "active"})
    except DuplicateKeyError:
        raise HTTPException(status_code=400, detail="An account with this email already exists. Please log in.")
    return user_id


async def _after_signup(user_id: str, method: str, recruitment_comms: Optional[bool]) -> None:
    await _record_terms(user_id, method, recruitment_comms)
    await _resume_helpers["set_completion"](user_id)
    await _sm_helpers["candidate_changed"](user_id, "registered")
    await _send_welcome(user_id, await _apply_launch_offer(user_id))


@api.post("/auth/register-quick", dependencies=[Depends(_rl.limit("register", 30, 3600))])
async def register_quick(req: QuickRegisterReq):
    """Register with just name + email; no password, OTP or verification step. Later logins use an emailed code."""
    if not req.accept_terms:
        raise HTTPException(status_code=400, detail="You must accept the Terms of Use and Privacy Policy")
    email = req.email.lower().strip()
    name = _clean_name(req.full_name)
    mobile = _clean_mobile(req.mobile)
    if await db.users.find_one({"email": email}, {"_id": 1}):
        raise HTTPException(status_code=400, detail="An account with this email already exists. Please log in.")
    user_id = await _create_candidate(email, name, "email", mobile=mobile)
    await _after_signup(user_id, "email", req.recruitment_comms)
    token = await create_session(user_id)
    user = await db.users.find_one({"user_id": user_id}, USER_SAFE)
    return {"token": token, "user": user}


@api.post("/auth/login-code/request", dependencies=[Depends(_rl.limit("login_code", 10, 900))])
async def login_code_request(req: CodeRequestReq):
    email = req.email.lower().strip()
    _rl.check(f"login_code:email:{email}", 5, 3600)
    user = await db.users.find_one({"email": email})
    if user and user.get("role") == "candidate" and not user.get("suspended"):
        code = f"{secrets.randbelow(1_000_000):06d}"
        await db.users.update_one({"user_id": user["user_id"]}, {"$set": {
            "login_code_hash": _hash_reset_code(code), "login_code_attempts": 0,
            "login_code_expires": (now_utc() + timedelta(minutes=LOGIN_CODE_MINUTES)).isoformat()}})
        inner = (f'<p style="color:#374151;font-size:15px">Hi {escape(user.get("full_name") or "there")},</p>'
                 f'<p style="color:#374151;font-size:15px">Use this code to log in to JobRadar. It expires in {LOGIN_CODE_MINUTES} minutes.</p>'
                 f'<p style="font-size:28px;font-weight:700;color:#6D28D9;letter-spacing:6px">{code}</p>'
                 '<p style="color:#6B7280;font-size:13px">If you did not try to log in, you can ignore this email.</p>')
        await send_and_log_email(candidate_id=user["user_id"], to=email, email_type="login_code",
                                 subject="Your JobRadar login code", html=_wrap_email("Your login code", inner))
    return {"success": True, "message": "If an account exists for this email, a login code has been sent."}


@api.post("/auth/login-code/verify", dependencies=[Depends(_rl.limit("login_code_verify", 20, 900))])
async def login_code_verify(req: CodeVerifyReq):
    email = req.email.lower().strip()
    user = await db.users.find_one({"email": email})
    stored = (user or {}).get("login_code_hash")
    bad = HTTPException(status_code=400, detail="Invalid or expired code")
    if not user or not stored or user.get("role") != "candidate":
        raise bad
    exp = parse_dt(user.get("login_code_expires"))
    if not exp or exp < now_utc():
        raise HTTPException(status_code=400, detail="This code has expired. Please request a new one.")
    if not hmac.compare_digest(stored, _hash_reset_code((req.code or "").replace(" ", ""))):
        res = await db.users.find_one_and_update({"user_id": user["user_id"]}, {"$inc": {"login_code_attempts": 1}},
                                                 return_document=ReturnDocument.AFTER)
        if (res or {}).get("login_code_attempts", 0) >= LOGIN_CODE_MAX_ATTEMPTS:
            await db.users.update_one({"user_id": user["user_id"]}, {"$unset": {
                "login_code_hash": "", "login_code_expires": "", "login_code_attempts": ""}})
            raise HTTPException(status_code=400, detail="Too many wrong codes. Please request a new code.")
        raise bad
    if user.get("suspended"):
        raise HTTPException(status_code=403, detail="Your account has been suspended")
    await db.users.update_one({"user_id": user["user_id"]}, {"$unset": {
        "login_code_hash": "", "login_code_expires": "", "login_code_attempts": ""}})
    token = await create_session(user["user_id"])
    safe = await db.users.find_one({"user_id": user["user_id"]}, USER_SAFE)
    return {"token": token, "user": safe}


@api.post("/auth/set-password")
async def set_password(req: SetPwReq, user=Depends(get_current_user)):
    """Optional: a candidate who signed up without a password can add one."""
    full = await db.users.find_one({"user_id": user["user_id"]})
    if full.get("password"):
        raise HTTPException(status_code=400, detail="You already have a password. Use Change Password instead.")
    _check_password_strength(req.new_password)
    await db.users.update_one({"user_id": user["user_id"]},
                              {"$set": {"password": hash_pw(req.new_password), "has_password": True, "updated_at": now_iso()}})
    return {"success": True}


@api.post("/auth/register", dependencies=[Depends(_rl.limit("register", 30, 3600))])
async def register(req: RegisterReq):
    if req.password != req.confirm_password:
        raise HTTPException(status_code=400, detail="Passwords do not match")
    _check_password_strength(req.password)
    if not req.consent:
        raise HTTPException(status_code=400, detail="You must accept the Terms and Privacy Policy")
    for _f, _label in (("industry", "Industry"), ("current_designation", "Current Designation"),
                       ("current_salary", "Current Salary"), ("preferred_location", "Preferred Job Location"),
                       ("preferred_work_mode", "Preferred Work Mode")):
        if not getattr(req, _f):
            raise HTTPException(status_code=400, detail=f"{_label} is required")
    existing = await db.users.find_one({"email": req.email.lower()})
    if existing:
        raise HTTPException(status_code=400, detail="An account with this email already exists")
    user_id = f"user_{uuid.uuid4().hex[:12]}"
    doc = {
        "user_id": user_id,
        "email": req.email.lower(),
        "full_name": req.full_name,
        "mobile": req.mobile,
        "password": hash_pw(req.password),
        "role": "candidate",
        "auth_provider": "password",
        "preferred_function": req.preferred_function,
        "preferred_location": req.preferred_location,
        "preferred_locations": _loc.canon_cities((req.preferred_locations or []) + ([req.preferred_location] if req.preferred_location else [])),
        "preferred_experience": req.preferred_experience,
        "industry": req.industry,
        "current_designation": req.current_designation,
        "current_salary": req.current_salary,
        "preferred_industries": req.preferred_industries or [],
        "preferred_designation": req.preferred_designation,
        "preferred_work_mode": req.preferred_work_mode,
        "consent": req.consent,
        "talent_db_consent": req.talent_db_consent is True,
        "suspended": False,
        "picture": None,
        "created_at": now_iso(),
        "updated_at": now_iso(),
        "status": "active",
    }
    await db.users.insert_one(dict(doc))
    if req.talent_db_consent is not None:
        await db.consent_records.insert_one({"consent_id": f"cs_{uuid.uuid4().hex[:12]}", "user_id": user_id,
                                             "type": "talent_database", "granted": req.talent_db_consent is True,
                                             "source": "registration", "at": now_iso()})
    await _resume_helpers["set_completion"](user_id)
    await _sm_helpers["candidate_changed"](user_id, "registered")
    await _record_terms(user_id, "password", None)
    await _send_welcome(user_id, await _apply_launch_offer(user_id))
    token = await create_session(user_id)
    user = await db.users.find_one({"user_id": user_id}, USER_SAFE)
    return {"token": token, "user": user}


@api.post("/auth/login", dependencies=[Depends(_rl.limit("login", 20, 300))])
async def login(req: LoginReq):
    _rl.check(f"login:email:{req.email.lower()}", 10, 900)
    user = await db.users.find_one({"email": req.email.lower()})
    if not user or not user.get("password") or not check_pw(req.password, user["password"]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if user.get("suspended"):
        raise HTTPException(status_code=403, detail="Your account has been suspended")
    token = await create_session(user["user_id"])
    safe = {k: v for k, v in user.items() if k not in USER_SAFE}
    return {"token": token, "user": safe}


@api.post("/auth/admin/login", dependencies=[Depends(_rl.limit("admin_login", 10, 300))])
async def admin_login(req: LoginReq):
    _rl.check(f"admin_login:email:{req.email.lower()}", 5, 900)
    user = await db.users.find_one({"email": req.email.lower(), "role": "admin"})
    if not user or not check_pw(req.password, user.get("password", "")):
        raise HTTPException(status_code=401, detail="Invalid admin credentials")
    token = await create_session(user["user_id"])
    safe = {k: v for k, v in user.items() if k not in USER_SAFE}
    return {"token": token, "user": safe}


@api.post("/auth/session", dependencies=[Depends(_rl.limit("google_session", 20, 300))])
async def google_session(req: SessionReq):
    async with httpx.AsyncClient(timeout=30) as c:
        resp = await c.get(
            "https://demobackend.emergentagent.com/auth/v1/env/oauth/session-data",
            headers={"X-Session-ID": req.session_id},
        )
    if resp.status_code != 200:
        raise HTTPException(status_code=401, detail="Invalid session")
    data = resp.json()
    email = (data.get("email") or "").lower()
    if not email:
        raise HTTPException(status_code=401, detail="Invalid session")
    existing = await db.users.find_one({"email": email})
    if existing:
        # Google verifies the address, so linking a candidate account by email is safe. Admin accounts must
        # use the admin password login, and suspended accounts stay locked out.
        if existing.get("role") == "admin":
            raise HTTPException(status_code=403, detail="Admins must sign in with the admin login")
        if existing.get("suspended"):
            raise HTTPException(status_code=403, detail="Your account has been suspended")
        user_id = existing["user_id"]
        await db.users.update_one({"user_id": user_id}, {"$set": {
            "picture": data.get("picture"), "updated_at": now_iso()}})
    else:
        # New Google user: hold the verified identity briefly until they accept the Terms and give a mobile number.
        pending = secrets.token_urlsafe(24)
        await db.pending_signups.insert_one({
            "token_hash": hashlib.sha256(pending.encode()).hexdigest(), "email": email, "name": data.get("name"),
            "picture": data.get("picture"), "created_at": now_iso(),
            "expires_at": now_utc() + timedelta(minutes=PENDING_SIGNUP_MINUTES)})
        return {"needs_terms": True, "pending_token": pending, "email": email, "name": data.get("name")}
    token = await create_session(user_id)
    user = await db.users.find_one({"user_id": user_id}, USER_SAFE)
    return {"session_token": token, "token": token, "user": user}


@api.post("/auth/session/complete", dependencies=[Depends(_rl.limit("google_session", 20, 300))])
async def google_session_complete(req: GoogleCompleteReq):
    if not req.accept_terms:
        raise HTTPException(status_code=400, detail="You must accept the Terms of Use and Privacy Policy")
    mobile = _clean_mobile(req.mobile)
    p = await db.pending_signups.find_one_and_delete({"token_hash": hashlib.sha256(req.pending_token.encode()).hexdigest()})
    exp = (p or {}).get("expires_at")
    if exp is not None and exp.tzinfo is None:
        exp = exp.replace(tzinfo=timezone.utc)
    if not p or not exp or exp < now_utc():
        raise HTTPException(status_code=400, detail="Your Google sign-in expired. Please continue with Google again.")
    existing = await db.users.find_one({"email": p["email"]})
    if existing:
        if existing.get("role") == "admin" or existing.get("suspended"):
            raise HTTPException(status_code=403, detail="This account can't sign in here")
        user_id = existing["user_id"]
    else:
        user_id = await _create_candidate(p["email"], _clean_name(p.get("name") or p["email"].split("@")[0]), "google",
                                          p.get("picture"), mobile=mobile)
        await _after_signup(user_id, "google", req.recruitment_comms)
    token = await create_session(user_id)
    user = await db.users.find_one({"user_id": user_id}, USER_SAFE)
    return {"session_token": token, "token": token, "user": user}


@api.get("/auth/me")
async def me(user=Depends(get_current_user)):
    membership = await compute_membership(user["user_id"]) if user.get("role") != "admin" else None
    return {"user": user, "membership": membership}


@api.post("/auth/logout")
async def logout(authorization: Optional[str] = Header(None)):
    if authorization and authorization.startswith("Bearer "):
        token = authorization.split(" ", 1)[1].strip()
        await db.user_sessions.delete_one({"session_token": token})
    return {"success": True}


@api.post("/auth/forgot-password", dependencies=[Depends(_rl.limit("forgot", 5, 900))])
async def forgot_password(req: ForgotReq):
    _rl.check(f"forgot:email:{req.email.lower()}", 3, 3600)
    user = await db.users.find_one({"email": req.email.lower()})
    if user and user.get("password"):
        token = "".join(secrets.choice(RESET_CODE_ALPHABET) for _ in range(8))
        # Only a hash is stored, so a database leak does not expose live reset codes.
        await db.users.update_one({"user_id": user["user_id"]}, {
            "$set": {"reset_token_hash": _hash_reset_code(token), "reset_attempts": 0,
                     "reset_expires": (now_utc() + timedelta(hours=1)).isoformat()},
            "$unset": {"reset_token": ""}})
        inner = (f'<p style="color:#374151;font-size:15px">Hi {escape(user.get("full_name") or "there")},</p>'
                 '<p style="color:#374151;font-size:15px">Use the code below to reset your password. '
                 'It expires in 1 hour.</p>'
                 f'<p style="font-size:26px;font-weight:700;color:#6D28D9;letter-spacing:4px">{token}</p>')
        await send_and_log_email(candidate_id=user["user_id"], to=user["email"], email_type="password_reset",
                                 subject="Reset your JobRadar password",
                                 html=_wrap_email("Password reset code", inner))
    return {"success": True, "message": "If an account exists, a reset code has been sent."}


@api.post("/auth/reset-password", dependencies=[Depends(_rl.limit("reset", 10, 900))])
async def reset_password(req: ResetReq):
    user = await db.users.find_one({"email": req.email.lower()})
    stored = (user or {}).get("reset_token_hash")
    if not user or not stored:
        raise HTTPException(status_code=400, detail="Invalid or expired reset code")
    exp = parse_dt(user.get("reset_expires"))
    if not exp or exp < now_utc():
        raise HTTPException(status_code=400, detail="Reset code has expired")
    if not hmac.compare_digest(stored, _hash_reset_code(req.token or "")):
        # Count wrong guesses; after RESET_MAX_ATTEMPTS the code is burned and a new one must be requested.
        res = await db.users.find_one_and_update({"user_id": user["user_id"]}, {"$inc": {"reset_attempts": 1}},
                                                 return_document=ReturnDocument.AFTER)
        if (res or {}).get("reset_attempts", 0) >= RESET_MAX_ATTEMPTS:
            await db.users.update_one({"user_id": user["user_id"]},
                                      {"$unset": {"reset_token_hash": "", "reset_expires": "", "reset_attempts": ""}})
            raise HTTPException(status_code=400, detail="Too many wrong codes. Please request a new reset code.")
        raise HTTPException(status_code=400, detail="Invalid or expired reset code")
    _check_password_strength(req.new_password)
    await db.users.update_one({"user_id": user["user_id"]}, {
        "$set": {"password": hash_pw(req.new_password), "updated_at": now_iso()},
        "$unset": {"reset_token_hash": "", "reset_expires": "", "reset_attempts": "", "reset_token": ""}})
    # A password reset signs the account out everywhere.
    await db.user_sessions.delete_many({"user_id": user["user_id"]})
    return {"success": True}


@api.post("/auth/change-password")
async def change_password(req: ChangePwReq, user=Depends(get_current_user)):
    full = await db.users.find_one({"user_id": user["user_id"]})
    if not full.get("password") or not check_pw(req.current_password, full["password"]):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    _check_password_strength(req.new_password)
    await db.users.update_one({"user_id": user["user_id"]},
                              {"$set": {"password": hash_pw(req.new_password), "updated_at": now_iso()}})
    return {"success": True}


@api.put("/auth/profile")
async def update_profile(req: ProfileReq, user=Depends(get_current_user)):
    updates = {k: v for k, v in req.dict().items() if v is not None}
    if updates.get("total_experience") is not None and not 0 <= updates["total_experience"] <= 60:
        raise HTTPException(status_code=400, detail="Total experience must be between 0 and 60 years")
    if updates.get("expected_ctc") is not None and updates["expected_ctc"] < 0:
        raise HTTPException(status_code=400, detail="Expected CTC cannot be negative")
    for k, allowed in (("profile_status", ("Active", "Inactive")), ("job_alert_frequency", ("Instant", "Daily", "Weekly")),
                       ("employment_type_pref", ("Full-time", "Part-time", "Contract", "Internship", "Any"))):
        if k in updates and updates[k] not in allowed:
            raise HTTPException(status_code=400, detail=f"Invalid {k.replace('_', ' ')}")
    if updates.get("relevant_experience") is not None and not 0 <= updates["relevant_experience"] <= 60:
        raise HTTPException(status_code=400, detail="Relevant experience must be between 0 and 60 years")
    for k in ("primary_skills", "secondary_skills", "preferred_titles", "preferred_locations", "tools", "certifications",
              "preferred_countries", "alert_muted_industries"):
        if k in updates:
            updates[k] = list(dict.fromkeys(x.strip()[:80] for x in updates[k] if x and x.strip()))[:30]
    if "preferred_locations" in updates:
        updates["preferred_locations"] = _loc.canon_cities(updates["preferred_locations"])[:30]
        # The old single-text field is merged into the city list, so keep it in step or a removed city comes back.
        updates["preferred_location"] = ", ".join(updates["preferred_locations"])
    if "talent_db_consent" in updates and (user.get("talent_db_consent") is True) is not updates["talent_db_consent"]:
        await db.consent_records.insert_one({"consent_id": f"cs_{uuid.uuid4().hex[:12]}", "user_id": user["user_id"],
                                             "type": "talent_database", "granted": updates["talent_db_consent"],
                                             "source": "profile", "at": now_iso()})
    if "job_alert_consent" in updates and user.get("job_alert_consent") is not updates["job_alert_consent"]:
        await db.consent_records.insert_one({"consent_id": f"cs_{uuid.uuid4().hex[:12]}", "user_id": user["user_id"],
                                             "type": "job_alerts", "granted": updates["job_alert_consent"],
                                             "source": "profile", "at": now_iso()})
    # Values typed here are the candidate's own: a CV that says otherwise is flagged, never applied over them.
    typed = {f"profile_sources.{k}": "manual" for k, v in updates.items()
             if k in _PROFILE_SOURCE_FIELDS and v not in (None, "", []) and v != user.get(k)}
    updates["updated_at"] = now_iso()
    await db.users.update_one({"user_id": user["user_id"]}, {"$set": {**updates, **typed}})
    if user.get("role") == "candidate":
        await _resume_helpers["refresh_discrepancies"](user["user_id"])
    await _resume_helpers["set_completion"](user["user_id"])
    if user.get("role") == "candidate":
        await _sm_helpers["candidate_changed"](user["user_id"], "profile updated")
    updated = await db.users.find_one({"user_id": user["user_id"]}, USER_SAFE)
    return {"user": updated}


# ===========================================================================
# PUBLIC / CANDIDATE — CONFIG, PLANS, JOBS, MEMBERSHIP
# ===========================================================================
@api.get("/config")
async def get_config():
    return {
        "brand": "JobRadar by Evolveminds",
        "tagline": "Stop Searching. Start Discovering.",
        "disclaimer": DISCLAIMER,
        "categories": [
            "HR & Recruitment", "Finance & Accounting", "Operations & Customer Experience",
            "Travel & Hospitality", "Sales & Business Development", "IT & Technology",
            "Other Professional Roles",
        ],
        "industries": [
            "HR & Recruitment", "Finance & Accounting", "IT & Technology",
            "Travel & Hospitality", "BPO / Customer Experience",
        ],
        "regions": ["India", "International"],
    }


# Final paid membership catalogue (Nov 2026). The free tier is not a plan record and is untouched by this.
PLAN_CATALOGUE = [
    {"tier": "monthly", "name": "Monthly Plan", "price": 599, "duration_days": 30, "featured": False,
     "tagline": "Try JobRadar for a month"},
    {"tier": "quarterly", "name": "Quarterly Plan", "price": 1499, "duration_days": 90, "featured": False,
     "tagline": "Made for an active job search"},
    {"tier": "half_yearly", "name": "Half-Yearly Plan", "price": 1999, "duration_days": 180, "featured": False,
     "tagline": "More time, lower monthly cost"},
    {"tier": "annual", "name": "Annual Plan", "price": 2499, "duration_days": 365, "featured": True,
     "best_value": True, "tagline": "Best value: about ₹208 a month"},
]
PLAN_FEATURES = ["Full job details and direct employer application links",
                 "SmartMatch recommendations and in-app job alerts",
                 "Application Tracker with reminders",
                 "Save unlimited jobs"]


def plan_tier(duration_days) -> str:
    d = int(duration_days or 0)
    return "annual" if d >= 365 else "half_yearly" if d >= 180 else "quarterly" if d >= 90 else "monthly"


async def _migrate_plan_catalogue():
    """Adds the four catalogue plans once. Older plans with the same duration are switched off (never deleted),
    so existing subscriptions keep their plan, price paid and expiry. Safe to run on both replicas."""
    from pymongo.errors import DuplicateKeyError
    await db.plans.create_index("tier", unique=True, name="plan_tier_unique",
                                partialFilterExpression={"tier": {"$type": "string"}})
    for p in PLAN_CATALOGUE:
        doc = {"plan_id": f"plan_{p['tier']}_{uuid.uuid4().hex[:6]}", "currency": "INR", "active": True,
               "best_value": False, "created_at": now_iso(), "updated_at": now_iso(), **p}
        try:
            res = await db.plans.update_one({"tier": p["tier"]}, {"$setOnInsert": doc}, upsert=True)
        except DuplicateKeyError:
            continue
        if res.upserted_id is None:
            continue
        retired = await db.plans.update_many(
            {"tier": {"$exists": False}, "duration_days": p["duration_days"], "active": True},
            {"$set": {"active": False, "retired_at": now_iso(), "replaced_by": doc["plan_id"],
                      "updated_at": now_iso()}})
        logger.info(f"Added {p['name']} (₹{p['price']}); retired {retired.modified_count} older plan(s)")


async def _plan_extras(plans: list) -> list:
    s = await db.career_settings.find_one({"settings_id": "career"}, {"_id": 0, "limits": 1}) or {}
    limits = s.get("limits") or {}
    for p in plans:
        tier = p.get("tier") or plan_tier(p.get("duration_days"))
        p["features"] = p.get("features") or PLAN_FEATURES
        p["ai_limits"] = limits.get(tier)
    return plans


@api.get("/plans")
async def get_plans():
    if (await get_launch()).get("plans_hidden"):
        return {"plans": [], "plans_hidden": True}
    plans = await db.plans.find({"active": True}, {"_id": 0}).sort("duration_days", 1).to_list(50)
    return {"plans": await _plan_extras(plans), "plans_hidden": False,
            "payments": payment_mode()}


_PROFILE_SOURCE_FIELDS = {"current_designation", "current_company", "total_experience", "current_location",
                          "highest_qualification", "primary_skills", "mobile", "current_salary", "expected_ctc",
                          "notice_period", "institution", "tools", "certifications"}


@api.get("/meta/locations")
async def meta_locations():
    return {"cities": _loc.city_names()}


@api.get("/jobs")
async def list_jobs(
    user=Depends(get_optional_user),
    q: Optional[str] = None,
    function: Optional[str] = None,
    location: Optional[str] = None,
    experience: Optional[str] = None,
    work_mode: Optional[str] = None,
    industry: Optional[str] = None,
    industry_category: Optional[str] = None,
    region: Optional[str] = None,
    country: Optional[str] = None,
    featured: Optional[bool] = None,
    designation: Optional[str] = None,
    max_experience: Optional[float] = None,
    my_locations: bool = False,
    sort: str = "newest",
    limit: int = 50,
):
    await _sm_helpers["sweep_expired"]()
    query: dict = live_job_q()
    # Explore lists every published job; the candidate's own cities apply only when asked for.
    if my_locations and user and user.get("role") == "candidate":
        # Personal discovery: only jobs in the candidate's chosen cities (plus All India / Remote if they chose them).
        loc = _loc.candidate_locations(user)
        query.setdefault("$and", []).append(_loc.mongo_filter(loc["cities"], loc["all_india"], loc["remote"]))
    if function and function != "All":
        query["function"] = function
    if location:
        query["location"] = {"$regex": re.escape(location), "$options": "i"}
    if work_mode and work_mode != "All":
        query["work_mode"] = work_mode
    if industry and industry != "All":
        query["industry"] = industry
    if industry_category and industry_category != "All":
        query["industry_category"] = industry_category
    if region and region != "All":
        query["region"] = region
    if country and country != "All":
        query["country"] = {"$regex": re.escape(country), "$options": "i"}
    if experience:
        query["experience_required"] = {"$regex": re.escape(experience), "$options": "i"}
    if featured is not None:
        query["featured"] = featured
    if designation:
        rx = {"$regex": re.escape(designation), "$options": "i"}
        query.setdefault("$and", []).append({"$or": [{"title": rx}, {"designation": rx}]})
    if q:
        rx = {"$regex": re.escape(q), "$options": "i"}
        query["$or"] = [{"title": rx}, {"company": rx}, {"required_skills": rx}, {"description": rx}]
    sort_field = "featured" if sort == "relevance" else "date_added"
    cursor = db.jobs.find(query, {"_id": 0, "admin_notes": 0, "verification_score": 0}).sort(
        [(sort_field, -1), ("date_added", -1)]).limit(min(limit, 100))
    jobs = await cursor.to_list(100)
    if max_experience is not None:
        # Older jobs only have the text range ("3–7 years"): its first number is the minimum.
        def _min_exp(j):
            if isinstance(j.get("experience_min"), (int, float)):
                return j["experience_min"]
            m = re.search(r"\d+(?:\.\d+)?", str(j.get("experience_required") or ""))
            return float(m.group()) if m else None
        jobs = [j for j in jobs if (_min_exp(j) or 0) <= max_experience]
    is_member = False
    saved_ids: set = set()
    if user and user.get("role") == "candidate":
        m = await compute_membership(user["user_id"])
        is_member = m["is_active"]
        saved = await db.saved_jobs.find({"candidate_id": user["user_id"]}, {"_id": 0, "job_id": 1}).to_list(500)
        saved_ids = {s["job_id"] for s in saved}
    return {"jobs": [serialize_job(j, is_member, j["job_id"] in saved_ids) for j in jobs],
            "is_member": is_member, "count": len(jobs)}


@api.get("/jobs/{job_id}")
async def get_job(job_id: str, user=Depends(get_optional_user)):
    await _sm_helpers["sweep_expired"]()
    job = await db.jobs.find_one(live_job_q(job_id=job_id),
                                 {"_id": 0, "admin_notes": 0, "verification_score": 0})
    if not job and user and await db.personal_results.find_one({"user_id": user["user_id"], "job_id": job_id}):
        # Found for this candidate by their own job search: visible to them before an admin publishes it.
        job = await db.jobs.find_one({"job_id": job_id}, {"_id": 0, "admin_notes": 0, "verification_score": 0})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    await db.jobs.update_one({"job_id": job_id}, {"$inc": {"views": 1}})
    is_member = False
    is_saved = False
    if user and user.get("role") == "candidate":
        m = await compute_membership(user["user_id"])
        is_member = m["is_active"]
        is_saved = bool(await db.saved_jobs.find_one({"candidate_id": user["user_id"], "job_id": job_id}))
    data = serialize_job(job, is_member, is_saved)
    data["disclaimer"] = DISCLAIMER
    return {"job": data, "is_member": is_member, "authenticated": bool(user)}


@api.post("/jobs/{job_id}/save")
async def save_job(job_id: str, user=Depends(get_current_user)):
    job = await db.jobs.find_one({"job_id": job_id})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    existing = await db.saved_jobs.find_one({"candidate_id": user["user_id"], "job_id": job_id})
    if not existing:
        await db.saved_jobs.insert_one({
            "saved_id": f"sav_{uuid.uuid4().hex[:12]}", "candidate_id": user["user_id"],
            "job_id": job_id, "created_at": now_iso()})
        await db.jobs.update_one({"job_id": job_id}, {"$inc": {"saves": 1}})
    return {"success": True, "saved": True}


@api.delete("/jobs/{job_id}/save")
async def unsave_job(job_id: str, user=Depends(get_current_user)):
    res = await db.saved_jobs.delete_one({"candidate_id": user["user_id"], "job_id": job_id})
    if res.deleted_count:
        await db.jobs.update_one({"job_id": job_id}, {"$inc": {"saves": -1}})
    return {"success": True, "saved": False}


@api.get("/saved-jobs")
async def saved_jobs(user=Depends(get_current_user)):
    m = await compute_membership(user["user_id"])
    saved = await db.saved_jobs.find({"candidate_id": user["user_id"]}, {"_id": 0}).sort("created_at", -1).to_list(500)
    ids = [s["job_id"] for s in saved]
    jobs = await db.jobs.find({"job_id": {"$in": ids}}, {"_id": 0, "admin_notes": 0, "verification_score": 0}).to_list(500)
    jmap = {j["job_id"]: j for j in jobs}
    out = [serialize_job(jmap[i], m["is_active"], True) for i in ids if i in jmap]
    return {"jobs": out, "is_member": m["is_active"]}


@api.post("/jobs/{job_id}/apply-click")
async def apply_click(job_id: str, user=Depends(get_current_user)):
    m = await compute_membership(user["user_id"])
    if not m["is_active"]:
        raise HTTPException(status_code=403, detail="Active membership required")
    await db.jobs.update_one({"job_id": job_id}, {"$inc": {"apply_clicks": 1}})
    await db.application_clicks.insert_one({
        "click_id": f"clk_{uuid.uuid4().hex[:12]}", "candidate_id": user["user_id"],
        "job_id": job_id, "created_at": now_iso(), "status": "clicked"})
    job = await db.jobs.find_one({"job_id": job_id}, {"_id": 0, "application_link": 1, "source_link": 1})
    return {"success": True, "application_link": (job or {}).get("application_link")}


@api.get("/membership")
async def membership(user=Depends(get_current_user)):
    m = await compute_membership(user["user_id"])
    if m.get("plan_id"):
        cur = await db.plans.find_one({"plan_id": m["plan_id"]}, {"_id": 0, "duration_days": 1})
        m["plan_duration_days"] = (cur or {}).get("duration_days")
    payments = await db.payments.find({"candidate_id": user["user_id"]}, {"_id": 0}).sort("created_at", -1).to_list(100)
    plans = await db.plans.find({"active": True}, {"_id": 0}).sort("duration_days", 1).to_list(50)
    if (await get_launch()).get("plans_hidden"):
        plans = []
    for p in payments:
        p.pop("mismatch", None)
        p.pop("activation", None)
    return {"membership": m, "payments": payments, "plans": await _plan_extras(plans), "payments_mode": payment_mode()}


@api.get("/payments")
async def my_payments(user=Depends(get_current_user)):
    payments = await db.payments.find({"candidate_id": user["user_id"]}, {"_id": 0}).sort("created_at", -1).to_list(100)
    return {"payments": payments}


async def _activate_subscription(candidate_id: str, plan: dict, is_demo: bool, payment_id: str) -> dict:
    """Activation / renewal / plan change.
    - Same plan while active  -> renewal: new duration is added after the current expiry.
    - Different plan while active -> upgrade/change: new plan starts today and replaces the old one
      (expiry = today + new plan duration; durations are NOT stacked).
    - No active plan -> starts today.
    Idempotent per payment: if this payment already created a subscription (for example a retry after a crash
    mid-activation), that subscription is returned instead of adding the plan a second time."""
    if payment_id:
        done = await db.subscriptions.find_one({"payment_id": payment_id}, {"_id": 0, "subscription_id": 1})
        if done:
            return {**await compute_membership(candidate_id), "subscription_id": done["subscription_id"]}
    current = await compute_membership(candidate_id)
    duration = int(plan["duration_days"])
    # Buying a plan of the same length counts as a renewal even when the plan record changed (for example a
    # retired Quarterly plan renewed with the current one), so remaining days are never lost.
    cur_days = None
    if current["is_active"] and current.get("plan_id") and current["plan_id"] != plan["plan_id"]:
        cur = await db.plans.find_one({"plan_id": current["plan_id"]}, {"_id": 0, "duration_days": 1})
        cur_days = int((cur or {}).get("duration_days") or 0)
    is_upgrade = bool(cur_days is not None and cur_days != duration)
    if current["is_active"] and current.get("expiry_date") and not is_upgrade:
        start = parse_dt(current["expiry_date"]) or now_utc()
        base_start = parse_dt(current.get("start_date")) or now_utc()
    else:
        start = now_utc()
        base_start = now_utc()
    if is_upgrade and current.get("subscription_id"):
        await db.subscriptions.update_one({"subscription_id": current["subscription_id"]}, {"$set": {
            "status": "upgraded", "upgraded_to": plan["plan_id"], "updated_at": now_iso()}})
    expiry = start + timedelta(days=duration)
    sub_id = f"sub_{uuid.uuid4().hex[:12]}"
    renewal = current["is_active"] and not is_upgrade
    await db.subscriptions.insert_one({
        "subscription_id": sub_id, "candidate_id": candidate_id,
        "plan_id": plan["plan_id"], "plan_name": plan["name"],
        "start_date": base_start.isoformat(), "expiry_date": expiry.isoformat(),
        "status": "active", "is_demo": is_demo, "payment_id": payment_id,
        "is_renewal": renewal, "is_upgrade": is_upgrade,
        "upgraded_from": current.get("plan_id") if is_upgrade else None, "reminders_sent": [],
        "duration_days": duration, "created_at": now_iso(), "updated_at": now_iso(),
    })
    return {**await compute_membership(candidate_id), "subscription_id": sub_id}


# ---------------------------------------------------------------------------
# Launch offer: first N new registrations get free access; later sign-ups join a waitlist.
# ---------------------------------------------------------------------------
LAUNCH_DEFAULT = {"key": "launch_offer", "enabled": True, "plans_hidden": True, "free_spots": 100,
                  "free_days": 90, "granted": 0}


async def get_launch() -> dict:
    s = await db.app_settings.find_one({"key": "launch_offer"}, {"_id": 0})
    if not s:
        s = dict(LAUNCH_DEFAULT, started_at=now_iso())
        await db.app_settings.insert_one(dict(s))
        s.pop("_id", None)
    return s


async def _grant_free_access(user_id: str, days: int, source: str) -> dict:
    base = await db.plans.find_one({"duration_days": 90}, {"_id": 0}) or {}
    plan = {"plan_id": base.get("plan_id", "launch_offer"), "name": f"Launch Offer (Free {days} days)",
            "duration_days": days}
    m = await _activate_subscription(user_id, plan, False, None)
    await db.subscriptions.update_one({"subscription_id": m["subscription_id"]}, {"$set": {"source": source}})
    return m


async def _apply_launch_offer(user_id: str) -> str:
    s = await get_launch()
    if not s.get("enabled"):
        return "none"
    # Atomic claim of a free spot (safe under simultaneous sign-ups).
    claimed = await db.app_settings.find_one_and_update(
        {"key": "launch_offer", "granted": {"$lt": int(s.get("free_spots", 100))}}, {"$inc": {"granted": 1}})
    if claimed:
        rank = int(claimed.get("granted", 0)) + 1
        await _grant_free_access(user_id, int(s.get("free_days", 90)), "launch_offer")
        await db.users.update_one({"user_id": user_id}, {"$set": {"launch_offer": "granted",
                                                                  "launch_offer_rank": rank}})
        return "granted"
    await db.users.update_one({"user_id": user_id}, {"$set": {"launch_offer": "waitlisted",
                                                              "waitlisted_at": now_iso()}})
    return "waitlisted"


def _welcome_line(offer: str) -> str:
    if offer == "granted":
        return ("You are one of our first members, so you get <strong>free full access</strong> "
                "to curated jobs and Career Tools. Explore now!")
    if offer == "waitlisted":
        return ("Our free launch spots are full, so you have been added to the waitlist. "
                "We will email you as soon as your access is approved.")
    return "Choose a membership plan to unlock curated job opportunities and apply directly to employers."


class LaunchReq(BaseModel):
    enabled: bool
    plans_hidden: bool
    free_spots: int
    free_days: int


@api.get("/launch-offer")
async def launch_offer_public():
    s = await get_launch()
    return {"enabled": s["enabled"], "plans_hidden": s["plans_hidden"], "free_days": s["free_days"],
            "spots_available": s["free_spots"] - s.get("granted", 0) > 0}


@api.get("/admin/launch-offer")
async def admin_launch_get(admin=Depends(require_admin)):
    s = await get_launch()
    wait = await db.users.find({"role": "candidate", "launch_offer": "waitlisted"},
                               {"_id": 0, "user_id": 1, "full_name": 1, "email": 1, "mobile": 1,
                                "waitlisted_at": 1, "industry": 1}).sort("waitlisted_at", 1).to_list(1000)
    return {"settings": s, "waitlist": wait}


@api.put("/admin/launch-offer")
async def admin_launch_put(req: LaunchReq, admin=Depends(require_admin)):
    await get_launch()
    await db.app_settings.update_one({"key": "launch_offer"}, {"$set": {
        "enabled": req.enabled, "plans_hidden": req.plans_hidden,
        "free_spots": max(0, min(100000, req.free_spots)), "free_days": max(1, min(3650, req.free_days)),
        "updated_at": now_iso()}})
    return await admin_launch_get(admin)


@api.post("/admin/launch-offer/approve/{user_id}")
async def admin_launch_approve(user_id: str, admin=Depends(require_admin)):
    u = await db.users.find_one({"user_id": user_id, "launch_offer": "waitlisted"}, {"_id": 0})
    if not u:
        raise HTTPException(status_code=404, detail="Candidate is not on the waitlist")
    s = await get_launch()
    m = await _grant_free_access(user_id, int(s.get("free_days", 90)), "waitlist_approved")
    await db.users.update_one({"user_id": user_id}, {"$set": {"launch_offer": "approved", "approved_at": now_iso()}})
    inner = (f'<p style="color:#374151;font-size:15px">Hi {escape(u.get("full_name") or "there")},</p>'
             f'<p style="color:#374151;font-size:15px">Good news! Your JobRadar access is approved. You have '
             f'free full access until <strong>{escape(m["expiry_date"][:10])}</strong>.</p>')
    await send_and_log_email(candidate_id=user_id, to=u["email"], email_type="waitlist_approved",
                             subject="Your JobRadar access is approved", html=_wrap_email("You're in!", inner))
    return {"success": True, "membership": m}


async def _checkout_plan(user: dict, plan_id: str) -> dict:
    """Checks shared by every checkout: plans on sale, plan exists, candidate account, no switch to a shorter plan."""
    if user.get("role") != "candidate":
        raise HTTPException(status_code=403, detail="Only candidate accounts can buy a membership.")
    if (await get_launch()).get("plans_hidden"):
        raise HTTPException(status_code=400, detail="Membership plans are not available right now.")
    plan = await db.plans.find_one({"plan_id": plan_id, "active": True}, {"_id": 0})
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")
    current = await compute_membership(user["user_id"])
    if current["is_active"] and current.get("plan_id") and current["plan_id"] != plan["plan_id"]:
        cur_plan = await db.plans.find_one({"plan_id": current["plan_id"]}, {"_id": 0, "duration_days": 1})
        if cur_plan and int(plan["duration_days"]) < int(cur_plan.get("duration_days") or 0):
            raise HTTPException(status_code=400, detail=(
                "You can switch to a shorter plan after your current plan expires. "
                "Renew your current plan or upgrade to a longer plan."))
    return plan


@api.post("/checkout/demo")
async def checkout_demo(req: CheckoutReq, user=Depends(get_current_user)):
    # Simulated payments exist only while Razorpay is not configured (local and staging without keys).
    if payment_mode()["gateway"] == "razorpay":
        raise HTTPException(status_code=403, detail="Please complete payment through Razorpay checkout.")
    plan = await _checkout_plan(user, req.plan_id)
    order_id = f"order_demo_{uuid.uuid4().hex[:12]}"
    payment_id = f"pay_demo_{uuid.uuid4().hex[:12]}"
    payment = {
        "payment_id": payment_id, "order_id": order_id,
        "transaction_id": f"txn_demo_{uuid.uuid4().hex[:10]}", "gateway": "demo",
        "candidate_id": user["user_id"], "plan_id": plan["plan_id"], "plan_name": plan["name"],
        "amount": plan["price"], "currency": plan.get("currency", "INR"),
        "status": "successful", "payment_date": now_iso(),
        "gateway_response": {"demo": True, "message": "Simulated successful payment"},
        "webhook_status": "not_applicable", "is_demo": True, "subscription_id": None,
        "created_at": now_iso(),
    }
    await db.payments.insert_one(dict(payment))
    m = await _activate_subscription(user["user_id"], plan, True, payment_id)
    await db.payments.update_one({"payment_id": payment_id}, {"$set": {"subscription_id": m["subscription_id"]}})
    inner = (f'<p style="color:#374151;font-size:15px">Hi {escape(user.get("full_name") or "there")},</p>'
             f'<p style="color:#374151;font-size:15px">Your <strong>{escape(plan["name"])}</strong> membership is now active. '
             f'It is valid until <strong>{escape(m["expiry_date"][:10])}</strong>. '
             'You now have full access to curated job details and direct application links.</p>')
    await send_and_log_email(candidate_id=user["user_id"], to=user["email"], email_type="membership_activated",
                             subject="Your JobRadar membership is active",
                             html=_wrap_email("Membership activated", inner))
    return {"success": True, "membership": m, "payment": payment}


@api.get("/dashboard")
async def dashboard(user=Depends(get_current_user)):
    await _sm_helpers["sweep_expired"]()
    m = await compute_membership(user["user_id"])
    saved = await db.saved_jobs.find({"candidate_id": user["user_id"]}, {"_id": 0}).sort("created_at", -1).to_list(20)
    saved_ids = [s["job_id"] for s in saved]
    saved_jobs_docs = await db.jobs.find({"job_id": {"$in": saved_ids}},
                                         {"_id": 0, "admin_notes": 0, "verification_score": 0}).to_list(20)
    smap = {j["job_id"]: j for j in saved_jobs_docs}
    recent = await db.jobs.find(live_job_q(), {"_id": 0, "admin_notes": 0, "verification_score": 0}).sort(
        "date_added", -1).limit(6).to_list(6)
    pref_inds = user.get("preferred_industries") or []
    if not pref_inds and user.get("industry"):
        pref_inds = [user.get("industry")]
    rec_query = live_job_q()
    if pref_inds:
        rec_query["industry_category"] = {"$in": pref_inds}
    wm = user.get("preferred_work_mode")
    if wm and wm not in ("Any", "All"):
        rec_query["work_mode"] = wm
    recommended = await db.jobs.find(rec_query, {"_id": 0, "admin_notes": 0, "verification_score": 0}).sort(
        [("featured", -1), ("date_added", -1)]).limit(8).to_list(8)
    if not recommended and pref_inds:
        recommended = await db.jobs.find(
            live_job_q(industry_category={"$in": pref_inds}),
            {"_id": 0, "admin_notes": 0, "verification_score": 0}).limit(8).to_list(8)
    if not recommended:
        recommended = await db.jobs.find(live_job_q(),
            {"_id": 0, "admin_notes": 0, "verification_score": 0}).sort("featured", -1).limit(6).to_list(6)
    payments = await db.payments.find({"candidate_id": user["user_id"]}, {"_id": 0}).sort("created_at", -1).to_list(20)
    return {
        "user": {"full_name": user.get("full_name"), "email": user.get("email"), "picture": user.get("picture")},
        "membership": m,
        "saved_jobs": [serialize_job(smap[i], m["is_active"], True) for i in saved_ids if i in smap],
        "recent_jobs": [serialize_job(j, m["is_active"]) for j in recent],
        "recommended_jobs": [serialize_job(j, m["is_active"]) for j in recommended],
        "payments": payments,
    }


@api.post("/contact")
async def contact(payload: dict):
    await db.contact_messages.insert_one({
        "message_id": f"msg_{uuid.uuid4().hex[:12]}",
        "name": payload.get("name"), "email": payload.get("email"),
        "message": payload.get("message"), "created_at": now_iso(), "status": "new"})
    return {"success": True, "message": "Thank you. Our team will get back to you soon."}


# ===========================================================================
# ADMIN ROUTES
# ===========================================================================
@api.get("/admin/dashboard")
async def admin_dashboard(admin=Depends(require_admin)):
    total_candidates = await db.users.count_documents({"role": "candidate"})
    # Only candidates with a subscription can be active/expired, so one aggregation covers everyone.
    cand_ids = set(await db.users.distinct("user_id", {"role": "candidate"}))
    active = expired = 0
    for cid, m in (await compute_memberships()).items():
        if cid not in cand_ids:
            continue
        if m["is_active"]:
            active += 1
        elif m["status"] == "expired":
            expired += 1
    # Payments: totals are summed on the database; only this month's real payments are loaded.
    by_kind = {d["_id"]: d for d in await db.payments.aggregate([
        {"$match": {"status": "successful"}},
        {"$group": {"_id": {"$cond": [{"$ifNull": ["$is_demo", False]}, "demo", "real"]},
                    "n": {"$sum": 1}, "amount": {"$sum": "$amount"}}}]).to_list(None)}
    real, demo = by_kind.get("real", {}), by_kind.get("demo", {})
    real_revenue, demo_revenue = real.get("amount", 0), demo.get("amount", 0)
    now = now_utc()
    month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
    month_rows = await db.payments.find(
        {"status": "successful", "is_demo": {"$in": [False, None]},
         # payment_date is an ISO string; ISO strings sort by date. Missing dates count as "now" (as before).
         "$or": [{"payment_date": {"$gte": month_start.isoformat()[:7]}}, {"payment_date": {"$in": [None, ""]}}]},
        {"_id": 0, "amount": 1, "payment_date": 1}).to_list(None)
    month_revenue = sum(p["amount"] for p in month_rows
                        if (parse_dt(p.get("payment_date")) or now).month == now.month and
                        (parse_dt(p.get("payment_date")) or now).year == now.year)
    week_ago = now - timedelta(days=7)
    new_regs = await db.users.count_documents({"role": "candidate", "created_at": {"$gte": week_ago.isoformat()}})
    top_plan = await db.subscriptions.aggregate([{"$group": {"_id": {"$ifNull": ["$plan_name", "?"]}, "n": {"$sum": 1}}},
                                                 {"$sort": {"n": -1}}, {"$limit": 1}]).to_list(1)
    popular = top_plan[0]["_id"] if top_plan else None
    jobs_published = await db.jobs.count_documents({"status": "Published"})
    jobs_week = await db.jobs.count_documents({"date_added": {"$gte": week_ago.isoformat()}})
    views = await db.jobs.aggregate([{"$group": {"_id": None, "v": {"$sum": "$views"}}}]).to_list(1)
    total_views = views[0]["v"] if views else 0
    most_saved = await db.jobs.find({}, {"_id": 0, "title": 1, "company": 1, "saves": 1}).sort("saves", -1).limit(5).to_list(5)
    return {
        "total_candidates": total_candidates, "active_members": active, "expired_members": expired,
        "new_registrations_week": new_regs, "total_successful_payments": real.get("n", 0) + demo.get("n", 0),
        "real_revenue": real_revenue, "demo_revenue": demo_revenue, "monthly_revenue": month_revenue,
        "popular_plan": popular, "jobs_published": jobs_published, "jobs_added_week": jobs_week,
        "total_job_views": total_views, "most_saved_jobs": most_saved,
    }


@api.get("/admin/jobs")
async def admin_list_jobs(admin=Depends(require_admin), q: Optional[str] = None, status: Optional[str] = None,
                          industry_category: Optional[str] = None, region: Optional[str] = None,
                          country: Optional[str] = None, verification_status: Optional[str] = None,
                          job_source: Optional[str] = None, location: Optional[str] = None, company: Optional[str] = None):
    await _sm_helpers["sweep_expired"](force=True)
    query: dict = {}
    if status and status != "All":
        query["status"] = status
    if verification_status and verification_status != "All":
        query["verification_status"] = verification_status
    if job_source and job_source != "All":
        query["job_source"] = job_source
    if location:
        query["location"] = {"$regex": re.escape(location), "$options": "i"}
    if company:
        query["company"] = {"$regex": re.escape(company), "$options": "i"}
    if industry_category and industry_category != "All":
        query["industry_category"] = industry_category
    if region and region != "All":
        query["region"] = region
    if country:
        query["country"] = {"$regex": re.escape(country), "$options": "i"}
    if q:
        rx = {"$regex": re.escape(q), "$options": "i"}
        query["$or"] = [{"title": rx}, {"company": rx}]
    jobs = await db.jobs.find(query, {"_id": 0}).sort("date_added", -1).to_list(500)
    return {"jobs": jobs}


@api.post("/admin/jobs")
async def admin_create_job(req: JobReq, admin=Depends(require_admin)):
    job = req.dict()
    _validate_job(job)
    job.update({
        "job_id": f"job_{uuid.uuid4().hex[:10]}", "date_added": now_iso(), "last_updated": now_iso(),
        "dedupe_key": _dedupe_key(job.get("company"), job.get("title"), job.get("location")),
        "views": 0, "saves": 0, "apply_clicks": 0, "date_received": job.get("date_received") or now_iso()[:10],
        "date_published": now_iso() if job.get("status") == "Published" else None,
    })
    await db.jobs.insert_one(dict(job))
    _sm_helpers["invalidate_jobs"]()
    job.pop("_id", None)
    await _sm_helpers["sweep_expired"](force=True)
    await _sm_helpers["job_changed"](job["job_id"], "job created")
    await audit_log(admin, "create_job", "job", job["job_id"], {"title": job["title"], "status": job["status"]})
    return {"job": job}


@api.get("/admin/jobs/{job_id}")
async def admin_get_job(job_id: str, admin=Depends(require_admin)):
    job = await db.jobs.find_one({"job_id": job_id}, {"_id": 0})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    return {"job": job}


@api.put("/admin/jobs/{job_id}")
async def admin_update_job(job_id: str, req: JobReq, admin=Depends(require_admin)):
    updates = req.dict()
    _validate_job(updates)
    updates["last_updated"] = now_iso()
    updates["dedupe_key"] = _dedupe_key(updates.get("company"), updates.get("title"), updates.get("location"))
    prev = await db.jobs.find_one({"job_id": job_id}, {"_id": 0, "date_published": 1, "verification_status": 1})
    if not prev:
        raise HTTPException(status_code=404, detail="Job not found")
    if updates.get("status") == "Published" and not prev.get("date_published"):
        updates["date_published"] = now_iso()
    await db.jobs.update_one({"job_id": job_id}, {"$set": updates})
    _sm_helpers["invalidate_jobs"]()
    await _sm_helpers["sweep_expired"](force=True)
    await _sm_helpers["job_changed"](job_id, "job edited")
    await audit_log(admin, "update_job", "job", job_id, {"status": updates.get("status"),
                    "verification_status": updates.get("verification_status")})
    job = await db.jobs.find_one({"job_id": job_id}, {"_id": 0})
    return {"job": job}


@api.delete("/admin/jobs/{job_id}")
async def admin_delete_job(job_id: str, admin=Depends(require_admin)):
    await db.jobs.delete_one({"job_id": job_id})
    # Matches and alerts for a deleted job point at nothing; remove them so counts and lists stay accurate.
    await db.job_matches.delete_many({"job_id": job_id})
    await db.job_notifications.delete_many({"job_id": job_id})
    _sm_helpers["invalidate_jobs"]()
    await audit_log(admin, "delete_job", "job", job_id, {})
    return {"success": True}


@api.post("/admin/jobs/{job_id}/status")
async def admin_job_status(job_id: str, payload: dict, admin=Depends(require_admin)):
    status = payload.get("status")
    if status not in ("Draft", "Published", "Unpublished", "Expired", "Closed"):
        raise HTTPException(status_code=400, detail="Invalid status")
    upd = {"status": status, "last_updated": now_iso()}
    if status == "Published":
        prev = await db.jobs.find_one({"job_id": job_id}, {"_id": 0, "date_published": 1})
        if prev and not prev.get("date_published"):
            upd["date_published"] = now_iso()
    await db.jobs.update_one({"job_id": job_id}, {"$set": upd})
    _sm_helpers["invalidate_jobs"]()
    await _sm_helpers["job_changed"](job_id, f"status set to {status}")
    await audit_log(admin, "job_status", "job", job_id, {"status": status})
    return {"success": True}


@api.post("/admin/jobs/{job_id}/feature")
async def admin_feature_job(job_id: str, payload: dict, admin=Depends(require_admin)):
    await db.jobs.update_one({"job_id": job_id}, {"$set": {"featured": bool(payload.get("featured")), "last_updated": now_iso()}})
    _sm_helpers["invalidate_jobs"]()
    await audit_log(admin, "feature_job", "job", job_id, {"featured": bool(payload.get("featured"))})
    return {"success": True}


@api.post("/admin/jobs/{job_id}/duplicate")
async def admin_duplicate_job(job_id: str, admin=Depends(require_admin)):
    job = await db.jobs.find_one({"job_id": job_id}, {"_id": 0})
    if not job:
        raise HTTPException(status_code=404, detail="Job not found")
    job.update({"job_id": f"job_{uuid.uuid4().hex[:10]}", "title": job["title"] + " (Copy)",
                "status": "Draft", "date_added": now_iso(), "last_updated": now_iso(),
                "views": 0, "saves": 0, "apply_clicks": 0, "verification_status": "Pending Verification",
                "date_published": None})
    # A copy is a new listing: it must not claim the original's source URL (unique) or import state.
    for k in ("original_url", "source_snapshot", "last_import_run", "review_status", "imported_via", "duplicate_of"):
        job.pop(k, None)
    job["dedupe_key"] = _dedupe_key(job.get("company"), job.get("title"), job.get("location"))
    await db.jobs.insert_one(dict(job))
    _sm_helpers["invalidate_jobs"]()
    job.pop("_id", None)
    await audit_log(admin, "duplicate_job", "job", job["job_id"], {"from": job_id})
    return {"job": job}


from smartmatch import profile_status as _sm_profile_status  # noqa: E402


@api.get("/admin/candidates")
async def admin_candidates(admin=Depends(require_admin), q: Optional[str] = None, industry: Optional[str] = None):
    query: dict = {"role": "candidate"}
    conds = []
    if industry and industry != "All":
        conds.append({"$or": [{"industry": industry}, {"preferred_industries": industry}]})
    if q:
        rx = {"$regex": re.escape(q), "$options": "i"}
        conds.append({"$or": [{"full_name": rx}, {"email": rx}, {"mobile": rx},
                              {"current_designation": rx}, {"preferred_designation": rx}, {"industry": rx}]})
    if conds:
        query["$and"] = conds
    users = await db.users.find(query, USER_SAFE).sort("created_at", -1).to_list(1000)
    ms = await compute_memberships([u["user_id"] for u in users])
    out = []
    for u in users:
        m = ms[u["user_id"]]
        out.append({**u, "membership_status": m["status"], "is_active": m["is_active"],
                    "plan_name": m["plan_name"], "expiry_date": m["expiry_date"],
                    "profile_completion": _sm_profile_status(u)["completion"]})
    return {"candidates": out}


@api.get("/admin/candidates/{candidate_id}")
async def admin_candidate_detail(candidate_id: str, admin=Depends(require_admin)):
    u = await db.users.find_one({"user_id": candidate_id}, USER_SAFE)
    if not u:
        raise HTTPException(status_code=404, detail="Candidate not found")
    m = await compute_membership(candidate_id)
    subs = await db.subscriptions.find({"candidate_id": candidate_id}, {"_id": 0}).sort("created_at", -1).to_list(100)
    payments = await db.payments.find({"candidate_id": candidate_id}, {"_id": 0}).sort("created_at", -1).to_list(100)
    return {"candidate": u, "membership": m, "subscriptions": subs, "payments": payments}


@api.post("/admin/candidates/{candidate_id}/suspend")
async def admin_suspend(candidate_id: str, payload: dict, admin=Depends(require_admin)):
    await db.users.update_one({"user_id": candidate_id}, {"$set": {"suspended": bool(payload.get("suspended")), "updated_at": now_iso()}})
    return {"success": True}


@api.post("/admin/candidates/{candidate_id}/extend")
async def admin_extend(candidate_id: str, payload: dict, admin=Depends(require_admin)):
    days = int(payload.get("days", 30))
    sub = await db.subscriptions.find_one({"candidate_id": candidate_id}, {"_id": 0}, sort=[("created_at", -1)])
    if not sub:
        raise HTTPException(status_code=404, detail="No subscription to extend")
    expiry = parse_dt(sub.get("expiry_date")) or now_utc()
    if expiry < now_utc():
        expiry = now_utc()
    new_expiry = expiry + timedelta(days=days)
    await db.subscriptions.update_one({"subscription_id": sub["subscription_id"]},
                                      {"$set": {"expiry_date": new_expiry.isoformat(), "status": "active", "updated_at": now_iso()}})
    return {"success": True, "membership": await compute_membership(candidate_id)}


@api.get("/admin/subscriptions")
async def admin_subscriptions(admin=Depends(require_admin), status: Optional[str] = None):
    subs = await db.subscriptions.find({}, {"_id": 0}).sort("created_at", -1).to_list(2000)
    cids = list({s["candidate_id"] for s in subs})
    ms = await compute_memberships(cids)
    people = {u["user_id"]: u for u in await db.users.find({"user_id": {"$in": cids}},
                                                          {"_id": 0, "user_id": 1, "full_name": 1, "email": 1}).to_list(None)}
    out = []
    for s in subs:
        m = ms[s["candidate_id"]]
        u = people.get(s["candidate_id"])
        eff = m["status"] if m["subscription_id"] == s["subscription_id"] else s["status"]
        if status and status != "All" and eff != status:
            continue
        out.append({**s, "effective_status": eff, "candidate_name": (u or {}).get("full_name"),
                    "candidate_email": (u or {}).get("email")})
    return {"subscriptions": out}


@api.post("/admin/subscriptions/{subscription_id}/cancel")
async def admin_cancel_sub(subscription_id: str, admin=Depends(require_admin)):
    await db.subscriptions.update_one({"subscription_id": subscription_id},
                                      {"$set": {"status": "cancelled", "updated_at": now_iso()}})
    return {"success": True}


@api.get("/admin/payments")
async def admin_payments(admin=Depends(require_admin), status: Optional[str] = None, demo: Optional[str] = None):
    query: dict = {}
    if status and status != "All":
        query["status"] = status
    if demo == "real":
        query["is_demo"] = False
    elif demo == "demo":
        query["is_demo"] = True
    payments = await db.payments.find(query, {"_id": 0}).sort("created_at", -1).to_list(2000)
    for p in payments:
        u = await db.users.find_one({"user_id": p["candidate_id"]}, {"_id": 0, "full_name": 1, "email": 1})
        p["candidate_name"] = (u or {}).get("full_name")
        p["candidate_email"] = (u or {}).get("email")
    return {"payments": payments}


@api.get("/admin/emails")
async def admin_emails(admin=Depends(require_admin)):
    logs = await db.email_logs.find({}, {"_id": 0, "retry_html": 0}).sort("created_at", -1).to_list(500)
    retryable = await db.email_logs.count_documents({"delivery_status": "failed", "retry_html": {"$exists": True}})
    return {"emails": logs, "retryable": retryable}


@api.post("/admin/announcement")
async def admin_announcement(req: AnnouncementReq, admin=Depends(require_admin)):
    candidates = await db.users.find({"role": "candidate", "suspended": {"$ne": True}},
                                     {"_id": 0, "user_id": 1, "email": 1, "full_name": 1}).to_list(2000)
    inner = f'<p style="color:#374151;font-size:15px">{escape(req.message)}</p>'
    html = _wrap_email(req.subject, inner)
    already = set(await db.email_logs.distinct("candidate_id", {"email_type": "announcement", "subject": req.subject,
                                                                "$or": [{"delivery_status": "sent"},
                                                                        {"delivery_status": "failed", "retry_html": {"$exists": True}}]}))
    already |= set(_announce_inflight.get(req.subject, set()))
    targets = [c for c in candidates if c.get("email") and c["user_id"] not in already]

    inflight = _announce_inflight.setdefault(req.subject, set())
    inflight.update(c["user_id"] for c in targets)

    async def run():
        try:
            for c in targets:
                await send_and_log_email(candidate_id=c["user_id"], to=c["email"], email_type="announcement",
                                         subject=req.subject, html=html)
                inflight.discard(c["user_id"])
        finally:
            inflight.difference_update(c["user_id"] for c in targets)

    _bg(run())
    await audit_log(admin, "send_announcement", "email", req.subject[:80], {"queued": len(targets), "skipped": len(already)})
    return {"success": True, "queued": len(targets), "skipped_already_received": sum(1 for c in candidates if c.get("email")) - len(targets)}


@api.post("/admin/emails/retry-failed")
async def admin_retry_failed(admin=Depends(require_admin)):
    failed = await db.email_logs.find({"delivery_status": "failed", "retry_html": {"$exists": True}},
                                      {"_id": 0}).sort("date_sent", 1).to_list(1000)
    ids = [f["email_id"] for f in failed]
    await db.email_logs.update_many({"email_id": {"$in": ids}}, {"$set": {"delivery_status": "retried"}, "$unset": {"retry_html": ""}})

    _bg(_resend(failed))
    await audit_log(admin, "retry_failed_emails", "email", "-", {"count": len(failed)})
    return {"queued": len(failed)}


async def _resend(failed: list):
    for i, f in enumerate(failed):
        if _email_cooling():
            # Provider still limiting: put the rest back untouched for the next run.
            for x in failed[i:]:
                await db.email_logs.update_one({"email_id": x["email_id"]},
                                               {"$set": {"delivery_status": "failed", "retry_html": x["retry_html"]}})
            return
        if f.get("candidate_id"):
            u = await db.users.find_one({"user_id": f["candidate_id"]}, {"_id": 0, "suspended": 1})
            if not u or u.get("suspended"):
                continue
        await send_and_log_email(candidate_id=f.get("candidate_id"), to=f["to"], email_type=f["email_type"],
                                 subject=f["subject"], html=f["retry_html"], retry_count=(f.get("retry_count") or 0) + 1)


EMAIL_RETRY_BATCH = 10
EMAIL_MAX_RETRIES = 2          # other failures
EMAIL_MAX_RATE_RETRIES = 12    # provider-limit failures keep trying for a few hours


@api.post("/cron/email-retry")
async def cron_email_retry(request: Request, authorization: Optional[str] = Header(None)):
    # Cron endpoints must ack 2xx immediately; enqueue/background the actual work.
    secret = os.environ.get("WEBHOOK_CRON_SECRET") or ""
    token = authorization[7:] if authorization and authorization.startswith("Bearer ") else ""
    if not secret or not hmac.compare_digest(token, secret):
        raise HTTPException(status_code=401, detail="Unauthorized")
    cutoff = (now_utc() - timedelta(minutes=10)).isoformat()
    failed = await db.email_logs.find({"delivery_status": "failed", "retry_html": {"$exists": True}, "date_sent": {"$lte": cutoff},
                                       "$or": [{"retry_count": {"$not": {"$gte": EMAIL_MAX_RETRIES}}},
                                               {"rate_limited": True, "retry_count": {"$lt": EMAIL_MAX_RATE_RETRIES}},
                                               {"error_message": {"$regex": "rate.?limit", "$options": "i"},
                                                "retry_count": {"$lt": EMAIL_MAX_RATE_RETRIES}}]},
                                      {"_id": 0}).sort("date_sent", 1).to_list(EMAIL_RETRY_BATCH)
    ids = [f["email_id"] for f in failed]
    await db.email_logs.update_many({"email_id": {"$in": ids}}, {"$set": {"delivery_status": "retried"}, "$unset": {"retry_html": ""}})
    _bg(_ops.tracked("email-retry", _resend(failed)))
    return {"accepted": True, "queued": len(failed)}


FREQUENT_CRONS = ("/api/cron/email-retry", "/api/cron/resume-retry", "/api/cron/apify-poll", "/api/cron/smartmatch-queue")


@api.post("/cron/every-15")
async def cron_every_15(authorization: Optional[str] = Header(None), x_webhook_id: Optional[str] = Header(None)):
    # Cron endpoints must ack 2xx immediately; enqueue/background the actual work.
    # One platform schedule fans out to the frequent jobs (the platform allows 5 schedules, 15-minute minimum).
    secret = os.environ.get("WEBHOOK_CRON_SECRET") or ""
    token = authorization[7:] if authorization and authorization.startswith("Bearer ") else ""
    if not secret or not hmac.compare_digest(token, secret):
        raise HTTPException(status_code=401, detail="Unauthorized")
    run_id = x_webhook_id or uuid.uuid4().hex

    async def fan_out():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://internal", timeout=60) as c:
            for path in FREQUENT_CRONS:
                try:
                    r = await c.post(path, json={"run_id": f"{run_id}:{path}"},
                                     headers={"Authorization": f"Bearer {secret}", "X-Webhook-Id": f"{run_id}:{path}"})
                    if r.status_code >= 300:
                        logger.warning("cron %s returned %s", path, r.status_code)
                except Exception as e:  # noqa: BLE001 - one job failing must not stop the others
                    logger.warning("cron %s failed: %s", path, e)

    _bg(fan_out())
    return {"accepted": True}


@api.get("/admin/plans")
async def admin_plans(admin=Depends(require_admin)):
    plans = await db.plans.find({}, {"_id": 0}).sort("duration_days", 1).to_list(50)
    return {"plans": plans}


@api.post("/admin/plans")
async def admin_create_plan(req: PlanReq, admin=Depends(require_admin)):
    plan = req.dict()
    plan["plan_id"] = f"plan_{uuid.uuid4().hex[:8]}"
    plan["created_at"] = now_iso()
    plan["updated_at"] = now_iso()
    await db.plans.insert_one(dict(plan))
    plan.pop("_id", None)
    return {"plan": plan}


@api.put("/admin/plans/{plan_id}")
async def admin_update_plan(plan_id: str, req: PlanReq, admin=Depends(require_admin)):
    updates = req.dict()
    updates["updated_at"] = now_iso()
    await db.plans.update_one({"plan_id": plan_id}, {"$set": updates})
    plan = await db.plans.find_one({"plan_id": plan_id}, {"_id": 0})
    return {"plan": plan}


# ===========================================================================
# DEVELOPER / DEMO TEST PANEL
# ===========================================================================
async def _send_reminder(candidate_id: str, days: int):
    u = await db.users.find_one({"user_id": candidate_id}, {"_id": 0})
    sub = await db.subscriptions.find_one({"candidate_id": candidate_id}, {"_id": 0}, sort=[("created_at", -1)])
    if not u or not sub:
        return False
    key = f"reminder_{days}"
    reminders = sub.get("reminders_sent", [])
    if key in reminders:
        return False  # idempotent — avoid duplicate reminder for same period
    label = "tomorrow" if days == 1 else f"in {days} days"
    inner = (f'<p style="color:#374151;font-size:15px">Hi {escape(u.get("full_name") or "there")},</p>'
             f'<p style="color:#374151;font-size:15px">Your JobRadar membership expires <strong>{label}</strong>. '
             'Renew now to keep uninterrupted access to curated job opportunities.</p>')
    await send_and_log_email(candidate_id=candidate_id, to=u["email"], email_type=f"expiry_reminder_{days}d",
                             subject=f"Your JobRadar membership expires {label}",
                             html=_wrap_email("Membership expiring soon", inner))
    await db.subscriptions.update_one({"subscription_id": sub["subscription_id"]},
                                      {"$addToSet": {"reminders_sent": key}})
    return True


async def require_dev_tools(admin=Depends(require_admin)):
    """The developer panel fakes payments and expiries, so it only exists when ENABLE_DEV_TOOLS is on."""
    if not _env_flag("ENABLE_DEV_TOOLS"):
        raise HTTPException(status_code=404, detail="Developer tools are turned off on this server")
    return admin


@api.post("/admin/dev/action")
async def dev_action(req: DevActionReq, admin=Depends(require_dev_tools)):
    cid = req.candidate_id
    action = req.action
    user = await db.users.find_one({"user_id": cid}, {"_id": 0})
    if not user:
        raise HTTPException(status_code=404, detail="Candidate not found")

    async def _demo_payment(plan, status="successful"):
        pid = f"pay_demo_{uuid.uuid4().hex[:12]}"
        await db.payments.insert_one({
            "payment_id": pid, "order_id": f"order_demo_{uuid.uuid4().hex[:10]}",
            "transaction_id": f"txn_demo_{uuid.uuid4().hex[:10]}", "gateway": "demo",
            "candidate_id": cid, "plan_id": plan["plan_id"], "plan_name": plan["name"],
            "amount": plan["price"], "currency": plan.get("currency", "INR"), "status": status,
            "payment_date": now_iso(), "gateway_response": {"demo": True}, "webhook_status": "not_applicable",
            "is_demo": True, "subscription_id": None, "created_at": now_iso()})
        return pid

    async def _get_plan_by_days(days):
        return await db.plans.find_one({"duration_days": days}, {"_id": 0}) or \
               await db.plans.find_one({"active": True}, {"_id": 0})

    if action in ("activate_90", "activate_180", "activate_365"):
        days = {"activate_90": 90, "activate_180": 180, "activate_365": 365}[action]
        plan = await _get_plan_by_days(days)
        pid = await _demo_payment(plan)
        m = await _activate_subscription(cid, plan, True, pid)
        await db.payments.update_one({"payment_id": pid}, {"$set": {"subscription_id": m["subscription_id"]}})
        return {"success": True, "message": f"Activated {days}-day plan", "membership": m}

    if action == "simulate_renewal":
        m = await compute_membership(cid)
        plan = await db.plans.find_one({"plan_id": m.get("plan_id")}, {"_id": 0}) if m.get("plan_id") else None
        if not plan:
            plan = await _get_plan_by_days(90)
        pid = await _demo_payment(plan)
        m2 = await _activate_subscription(cid, plan, True, pid)
        await db.payments.update_one({"payment_id": pid}, {"$set": {"subscription_id": m2["subscription_id"]}})
        u = await db.users.find_one({"user_id": cid}, {"_id": 0})
        inner = ('<p style="color:#374151;font-size:15px">Your JobRadar membership has been renewed successfully. '
                 f'New expiry: <strong>{escape(m2["expiry_date"][:10])}</strong>.</p>')
        await send_and_log_email(candidate_id=cid, to=u["email"], email_type="renewal_success",
                                 subject="Membership renewed", html=_wrap_email("Membership renewed", inner))
        return {"success": True, "message": "Renewal simulated", "membership": m2}

    if action == "simulate_failed_payment":
        plan = await _get_plan_by_days(90)
        await _demo_payment(plan, status="failed")
        await db.subscriptions.insert_one({
            "subscription_id": f"sub_{uuid.uuid4().hex[:12]}", "candidate_id": cid,
            "plan_id": plan["plan_id"], "plan_name": plan["name"], "start_date": None,
            "expiry_date": None, "status": "payment_failed", "is_demo": True, "reminders_sent": [],
            "created_at": now_iso(), "updated_at": now_iso()})
        u = await db.users.find_one({"user_id": cid}, {"_id": 0})
        inner = '<p style="color:#374151;font-size:15px">Your recent payment attempt for JobRadar could not be completed. Please try again.</p>'
        await send_and_log_email(candidate_id=cid, to=u["email"], email_type="payment_failed",
                                 subject="Payment failed", html=_wrap_email("Payment failed", inner))
        return {"success": True, "message": "Failed payment simulated"}

    sub = await db.subscriptions.find_one({"candidate_id": cid}, {"_id": 0}, sort=[("created_at", -1)])

    if action in ("expire_now", "expiry_7", "expiry_3", "expiry_1"):
        if not sub:
            raise HTTPException(status_code=400, detail="No subscription — activate a plan first")
        if action == "expire_now":
            new_exp = now_utc() - timedelta(days=1)
        else:
            d = {"expiry_7": 7, "expiry_3": 3, "expiry_1": 1}[action]
            new_exp = now_utc() + timedelta(days=d)
        await db.subscriptions.update_one({"subscription_id": sub["subscription_id"]},
                                          {"$set": {"expiry_date": new_exp.isoformat(), "status": "active",
                                                    "updated_at": now_iso(), "reminders_sent": []}})
        m = await compute_membership(cid)
        if action == "expire_now":
            u = await db.users.find_one({"user_id": cid}, {"_id": 0})
            inner = '<p style="color:#374151;font-size:15px">Your JobRadar membership has expired. Renew now to restore full access.</p>'
            await send_and_log_email(candidate_id=cid, to=u["email"], email_type="membership_expired",
                                     subject="Your membership has expired", html=_wrap_email("Membership expired", inner))
        return {"success": True, "message": f"Applied {action}", "membership": m}

    if action in ("reminder_7", "reminder_3", "reminder_1"):
        days = {"reminder_7": 7, "reminder_3": 3, "reminder_1": 1}[action]
        ok = await _send_reminder(cid, days)
        return {"success": True, "message": ("Reminder sent" if ok else "Reminder already sent or no subscription")}

    if action == "reset_account":
        await db.subscriptions.delete_many({"candidate_id": cid})
        await db.payments.delete_many({"candidate_id": cid})
        return {"success": True, "message": "Test account reset (subscriptions & payments cleared)"}

    if action == "delete_subscription":
        if sub:
            await db.subscriptions.delete_one({"subscription_id": sub["subscription_id"]})
        return {"success": True, "message": "Latest subscription deleted"}

    raise HTTPException(status_code=400, detail=f"Unknown action: {action}")


@api.get("/admin/dev/candidates")
async def dev_candidates(admin=Depends(require_dev_tools)):
    users = await db.users.find({"role": "candidate"}, {"_id": 0, "user_id": 1, "full_name": 1, "email": 1}).sort("created_at", -1).to_list(1000)
    ms = await compute_memberships([u["user_id"] for u in users])
    out = []
    for u in users:
        m = ms[u["user_id"]]
        out.append({**u, "status": m["status"], "expiry_date": m["expiry_date"], "days_remaining": m["days_remaining"]})
    return {"candidates": out}


# ===========================================================================
# SEED DATA
# ===========================================================================
SAMPLE_JOBS = [
    ("HR Recruiter", "TechNova Solutions", "HR & Recruitment", "Talent Acquisition", "IT Services",
     "Bengaluru", "2-4 years", "Rs 4-6 LPA", "Hybrid"),
    ("Talent Acquisition Specialist", "PeopleFirst Consulting", "HR & Recruitment", "Recruitment", "Consulting",
     "Mumbai", "3-6 years", "Rs 6-9 LPA", "Work From Office"),
    ("Finance Manager", "Meridian Capital", "Finance & Accounting", "Corporate Finance", "Financial Services",
     "Gurugram", "6-10 years", "Rs 15-22 LPA", "Work From Office"),
    ("Senior Accountant", "Larsen Industries", "Finance & Accounting", "Accounting", "Manufacturing",
     "Pune", "4-7 years", "Rs 8-12 LPA", "Hybrid"),
    ("Operations Manager", "SwiftLogix", "Operations & Customer Experience", "Operations", "Logistics",
     "Chennai", "5-9 years", "Rs 10-16 LPA", "Work From Office"),
    ("Customer Experience Manager", "Delight Retail", "Operations & Customer Experience", "CX", "Retail",
     "Hyderabad", "4-8 years", "Rs 9-14 LPA", "Hybrid"),
    ("Travel Consultant", "WanderWell Holidays", "Travel & Hospitality", "Travel", "Hospitality",
     "New Delhi", "1-3 years", "Rs 3-5 LPA", "Work From Office"),
    ("Business Development Manager", "GrowthArc", "Sales & Business Development", "B2B Sales", "SaaS",
     "Remote", "3-7 years", "Rs 8-15 LPA", "Remote"),
    ("Data Analyst", "InsightIQ", "IT & Technology", "Analytics", "Technology",
     "Bengaluru", "2-5 years", "Rs 7-12 LPA", "Hybrid"),
    ("Payroll Specialist", "PayEdge Services", "Other Professional Roles", "Payroll", "BPO",
     "Noida", "2-4 years", "Rs 4-7 LPA", "Work From Office"),
]


INTL_JOBS = [
    ("Senior Travel Consultant", "Emirates Holidays", "Travel & Hospitality", "Travel", "Hospitality",
     "Dubai", "UAE", "AED", "AED 8,000-12,000/mo", "Hybrid", "Visa sponsorship available for eligible candidates."),
    ("IT Support Engineer", "NorthBridge Tech", "IT & Technology", "IT Support", "Technology",
     "London", "United Kingdom", "GBP", "GBP 32,000-40,000", "Work From Office", "Requires valid UK work authorization; Skilled Worker visa considered."),
    ("Finance Analyst", "Summit Capital", "Finance & Accounting", "FP&A", "Financial Services",
     "Singapore", "Singapore", "SGD", "SGD 60,000-80,000", "Hybrid", "Employment Pass (EP) sponsorship for strong candidates."),
]


async def _seed_international_jobs():
    if await db.jobs.count_documents({"region": "International"}) > 0:
        return
    for i, (title, company, cat, sub, ind, city, country, cur, sal, mode, visa) in enumerate(INTL_JOBS):
        await db.jobs.insert_one({
            "job_id": f"job_{uuid.uuid4().hex[:10]}", "title": title, "company": company,
            "function": cat, "industry_category": cat, "sub_function": sub, "industry": ind,
            "designation": title, "region": "International", "location": city, "city": city,
            "country": country, "currency": cur, "work_mode": mode, "experience_required": "3-7 years",
            "salary_range": sal, "visa_info": visa, "employment_type": "Full-time",
            "description": (f"{company} is hiring a {title} in {city}, {country}. A curated international "
                            "opportunity for professionals open to global roles. Apply directly via the employer link."),
            "key_responsibilities": ("Deliver on core responsibilities for the role.\n"
                                     "Collaborate across global teams.\nMeet quality and compliance standards."),
            "required_skills": "Communication, Domain expertise, Cross-cultural collaboration",
            "preferred_skills": "International experience, Relevant certifications",
            "recruiter_name": "Global Talent Team", "recruiter_email": "careers@example.com",
            "application_link": "https://www.linkedin.com/jobs/", "source_link": "https://www.linkedin.com/jobs/",
            "application_deadline": (now_utc() + timedelta(days=45)).isoformat(),
            "status": "Published", "featured": i == 0, "verification_score": 80,
            "admin_notes": "Sample international demo job.", "company_logo": "",
            "date_added": now_iso(), "last_updated": now_iso(), "views": 0, "saves": 0, "apply_clicks": 0})
    logger.info("Seeded international demo jobs")


async def seed():
    # --- idempotent, non-destructive migrations for existing data ---
    # Plan prices are no longer forced here on every start: they live in the plans collection and admins edit them.
    await _migrate_plan_catalogue()
    await db.jobs.update_many({"region": {"$exists": False}}, {"$set": {"region": "India"}})
    await db.jobs.update_many({"currency": {"$exists": False}}, {"$set": {"currency": "INR"}})
    try:
        await db.jobs.update_many({"$or": [{"city": {"$exists": False}}, {"city": ""}]},
                                  [{"$set": {"city": "$location"}}])
    except Exception as e:
        logger.warning(f"city backfill: {e}")
    _cat_map = {
        "HR & Recruitment": "HR & Recruitment",
        "Finance & Accounting": "Finance & Accounting",
        "IT & Technology": "IT & Technology",
        "Travel & Hospitality": "Travel & Hospitality",
        "Operations & Customer Experience": "BPO / Customer Experience",
    }
    for _src, _dst in _cat_map.items():
        await db.jobs.update_many({"function": _src, "industry_category": {"$exists": False}},
                                  {"$set": {"industry_category": _dst}})
    await db.jobs.update_many({"industry_category": {"$exists": False}}, {"$set": {"industry_category": "Other"}})
    if _env_flag("SEED_DEMO_DATA"):
        await _seed_international_jobs()
    # Career Tools plan limits (per plan purchase). Only filled in when missing, so admin changes are kept.
    for _tier, _n in (("monthly", 8), ("quarterly", 15), ("half_yearly", 25), ("annual", 40)):
        await db.career_settings.update_one(
            {"settings_id": "career", f"limits.{_tier}": {"$exists": False}},
            {"$set": {f"limits.{_tier}": {"resume_generation": _n, "resume_analysis": _n, "interview_sessions": _n}}})

    # Demo jobs and the demo candidate only appear when SEED_DEMO_DATA is on (development and test servers).
    if _env_flag("SEED_DEMO_DATA") and await db.jobs.count_documents({}) == 0:
        for i, (title, company, func, sub, ind, loc, exp, sal, mode) in enumerate(SAMPLE_JOBS):
            await db.jobs.insert_one({
                "job_id": f"job_{uuid.uuid4().hex[:10]}", "title": title, "company": company,
                "function": func, "sub_function": sub, "industry": ind, "location": loc, "country": "India",
                "industry_category": _cat_map.get(func, "Other"), "designation": title,
                "region": "India", "city": loc, "currency": "INR", "visa_info": "",
                "work_mode": mode, "experience_required": exp, "salary_range": sal,
                "employment_type": "Full-time",
                "description": (f"{company} is seeking a {title} to join a high-performing team. "
                                f"This is a curated opportunity in the {func} function. You will drive impactful "
                                "outcomes, collaborate cross-functionally, and grow your career with a market leader. "
                                "This role offers strong ownership and visibility across the organisation."),
                "key_responsibilities": ("Own end-to-end delivery for your function.\n"
                                         "Collaborate with stakeholders across teams.\n"
                                         "Track and report key performance metrics.\n"
                                         "Continuously improve processes and outcomes."),
                "required_skills": "Communication, Ownership, Analytical thinking, Stakeholder management",
                "preferred_skills": "MS Excel, Domain certifications, Team leadership",
                "recruiter_name": "Priya Sharma", "recruiter_email": "careers@example.com",
                "application_link": "https://www.linkedin.com/jobs/", "source_link": "https://www.linkedin.com/jobs/",
                "application_deadline": (now_utc() + timedelta(days=30)).isoformat(),
                "status": "Published", "featured": i < 3, "verification_score": 85,
                "admin_notes": "Sample/demo job for testing.", "company_logo": "",
                "date_added": (now_utc() - timedelta(days=i)).isoformat(), "last_updated": now_iso(),
                "views": 0, "saves": 0, "apply_clicks": 0})
        logger.info("Seeded sample jobs")

    # The first admin comes from the environment, never from a password in the source code.
    admin_email = (os.environ.get("ADMIN_EMAIL") or "admin@eevolvex.com").strip().lower()
    admin_pw = (os.environ.get("ADMIN_PASSWORD") or "").strip()
    existing_admin = await db.users.find_one({"email": admin_email})
    if not existing_admin:
        if admin_pw:
            await db.users.insert_one({
                "user_id": f"user_{uuid.uuid4().hex[:12]}", "email": admin_email,
                "full_name": "Evolveminds Admin", "mobile": None, "password": hash_pw(admin_pw),
                "role": "admin", "is_owner": True, "auth_provider": "password", "picture": None, "consent": True,
                "suspended": False, "created_at": now_iso(), "updated_at": now_iso(), "status": "active"})
            logger.info("Seeded admin user from ADMIN_EMAIL / ADMIN_PASSWORD")
        else:
            logger.warning("No admin account exists and ADMIN_PASSWORD is not set; set it to create the first admin")
    elif existing_admin.get("password") and check_pw(LEGACY_ADMIN_PASSWORD, existing_admin["password"]):
        # Older builds seeded a well-known password. Rotate it when a new one is configured; otherwise shout.
        if admin_pw and admin_pw != LEGACY_ADMIN_PASSWORD:
            await db.users.update_one({"user_id": existing_admin["user_id"]},
                                      {"$set": {"password": hash_pw(admin_pw), "updated_at": now_iso()}})
            await db.user_sessions.delete_many({"user_id": existing_admin["user_id"]})
            logger.info("Rotated the default admin password to ADMIN_PASSWORD")
        else:
            logger.error("SECURITY: the admin account still uses the old default password. Set ADMIN_PASSWORD.")
    # Exactly one admin is the owner (full access, including candidate data exports).
    if not await db.users.find_one({"role": "admin", "is_owner": True}, {"_id": 1}):
        first = await db.users.find_one({"role": "admin"}, {"_id": 0, "user_id": 1}, sort=[("created_at", 1)])
        if first:
            await db.users.update_one({"user_id": first["user_id"]}, {"$set": {"is_owner": True}})

    test_email = "test@jobradar.com"
    if _env_flag("SEED_DEMO_DATA") and not await db.users.find_one({"email": test_email}):
        await db.users.insert_one({
            "user_id": f"user_{uuid.uuid4().hex[:12]}", "email": test_email,
            "full_name": "Test Candidate", "mobile": "9999999999", "password": hash_pw("Test@12345"),
            "role": "candidate", "auth_provider": "password", "picture": None,
            "preferred_function": "IT & Technology", "preferred_location": "Bengaluru",
            "preferred_experience": "2-5 years", "industry": "IT & Technology",
            "current_designation": "Software Engineer", "current_salary": "12 LPA",
            "preferred_industries": ["IT & Technology"], "preferred_designation": "Senior Software Engineer",
            "preferred_work_mode": "Hybrid", "consent": True, "suspended": False,
            "created_at": now_iso(), "updated_at": now_iso(), "status": "active"})
        logger.info("Seeded test candidate")


@app.on_event("startup")
async def startup():
    # Each index is created on its own: one failure (for example duplicate data blocking a unique index) is
    # logged and the remaining indexes are still built.
    failed = 0
    for spec in _index_specs():
        coll, keys, kw = spec
        try:
            await db[coll].create_index(keys, **kw)
        except Exception as e:  # noqa: BLE001
            failed += 1
            logger.error(f"Index {coll} {keys} not created: {e}")
    for name, fn in (("ops", _ops.ensure_indexes), ("payments", _payment_indexes)):
        try:
            await fn(db)
        except Exception as e:  # noqa: BLE001
            failed += 1
            logger.error(f"{name} indexes not created: {e}")
    if failed:
        logger.error(f"{failed} index(es) failed; see the errors above")
    await _startup_rest()


def _index_specs() -> list:
    """(collection, keys, options) for every index the app relies on."""
    return [
        ("users", "email", {"unique": True}),
        ("users", "user_id", {"unique": True}),
        ("pending_signups", "token_hash", {"unique": True}),
        ("pending_signups", "expires_at", {"expireAfterSeconds": 0}),
        ("user_sessions", "session_token", {"unique": True}),
        ("jobs", "job_id", {"unique": True}),
        ("job_tracker", [("candidate_id", 1), ("job_id", 1)], {"unique": True}),
        ("job_tracker", "tracker_id", {"unique": True}),
        ("tracker_evidence", "tracker_id", {}),
        ("cron_runs", "run_id", {"unique": True}),
        ("job_matches", [("candidate_id", 1), ("job_id", 1)], {"unique": True}),
        ("job_matches", "match_id", {"unique": True}),
        ("job_matches", [("job_id", 1), ("match_score", -1)], {}),
        ("job_notifications", [("candidate_id", 1), ("job_id", 1), ("channel", 1)], {"unique": True}),
        ("match_reviews", "match_id", {}),
        ("candidate_job_activity", [("candidate_id", 1), ("at", -1)], {}),
        ("admin_audit_log", [("at", -1)], {}),
        # Hot-path lookups that previously scanned whole collections.
        ("jobs", [("status", 1), ("verification_status", 1), ("date_added", -1)], {}),
        ("jobs", [("status", 1), ("expiry_date", 1)], {}),
        ("subscriptions", [("candidate_id", 1), ("created_at", -1)], {}),
        ("subscriptions", "payment_id", {}),
        ("saved_jobs", [("candidate_id", 1), ("created_at", -1)], {}),
        ("payments", [("candidate_id", 1), ("created_at", -1)], {}),
        ("users", [("role", 1), ("created_at", -1)], {}),
        ("user_sessions", "user_id", {}),
        ("email_logs", [("delivery_status", 1), ("date_sent", 1)], {}),
        ("email_logs", [("created_at", -1)], {}),
        ("job_notifications", [("job_id", 1), ("status", 1)], {}),
        ("job_notifications", [("candidate_id", 1), ("channel", 1), ("sent_at", -1)], {}),
        ("job_matches", [("candidate_id", 1), ("status", 1)], {}),
        ("candidate_job_activity", [("candidate_id", 1), ("type", 1)], {}),
        ("tracker_evidence", [("tracker_id", 1), ("is_deleted", 1)], {}),
        # Resumes + talent database
        ("candidate_resumes", "resume_id", {"unique": True}),
        ("candidate_resumes", [("candidate_id", 1), ("is_current", 1)], {}),
        ("candidate_resumes", [("status", 1), ("lock_until", 1)], {}),
        ("candidate_resumes", [("candidate_id", 1), ("sha256", 1)], {}),
        ("users", [("talent_db_consent", 1), ("role", 1), ("created_at", -1)], {}),
        ("users", "resume_keywords", {}),
        ("users", "tools", {}),
        ("users", "certifications", {}),
        ("users", "current_location", {}),
        ("users", "has_resume", {}),
        ("users", [("role", 1), ("current_designation", 1)], {}),
        # Apify job discovery
        ("jobs", "original_url", {"unique": True, "partialFilterExpression": {"original_url": {"$type": "string"}}}),
        ("jobs", "dedupe_key", {}),
        ("jobs", [("imported_via", 1), ("review_status", 1), ("imported_at", -1)], {}),
        ("jobs", "source_id", {}),
        ("job_sources", "source_id", {"unique": True}),
        ("apify_runs", "run_id", {"unique": True}),
        ("apify_runs", "apify_run_id", {}),
        ("apify_runs", [("processed", 1), ("started_at", -1)], {}),
        ("job_import_logs", [("job_id", 1), ("at", -1)], {}),
        ("job_import_logs", "original_url", {}),
        ("job_import_logs", "run_id", {}),
        # Candidate personal job search: one search a day per candidate, shared per title/city/seniority per day.
        ("personal_quota", [("user_id", 1), ("day", 1)], {"unique": True}),
        ("personal_searches", [("day", 1), ("pair_key", 1)], {"unique": True}),
        ("personal_searches", "search_id", {"unique": True}),
        ("personal_searches", "run_id", {}),
        ("personal_results", [("user_id", 1), ("job_id", 1)], {"unique": True}),
        ("personal_results", [("user_id", 1), ("delivered_at", -1)], {}),
        ("job_import_logs", "at_dt", {"expireAfterSeconds": 180 * 24 * 3600}),
        # SmartMatch queue: one queued item per job/candidate at a time; finished items kept 7 days.
        ("match_queue", [("kind", 1), ("ref_id", 1)], {"unique": True, "partialFilterExpression": {"status": "queued"},
                                                       "name": "one_queued_per_ref"}),
        ("match_queue", [("status", 1), ("created_at", 1)], {}),
        ("match_queue", "queue_id", {"unique": True}),
        ("match_queue", "done_at", {"expireAfterSeconds": 7 * 24 * 3600}),
        # Resume tailoring proposals: reviewed within days; unapproved ones are removed after 7 days.
        ("tailor_drafts", "draft_id", {"unique": True}),
        ("tailor_drafts", "created_dt", {"expireAfterSeconds": 7 * 24 * 3600}),
    ]


async def _startup_rest():
    await seed()
    try:
        await _resume_helpers["wrap_legacy_keys"]()
    except Exception as e:  # noqa: BLE001
        logger.error(f"Resume key wrapping failed: {e}")
    # One-time backfill: duplicate detection compares imports against every job's company/title/location key.
    async for j in db.jobs.find({"dedupe_key": {"$exists": False}}, {"_id": 0, "job_id": 1, "company": 1, "title": 1, "location": 1}):
        await db.jobs.update_one({"job_id": j["job_id"]}, {"$set": {"dedupe_key": _dedupe_key(j.get("company"), j.get("title"), j.get("location"))}})
    # One-time backfill so the talent database can filter on profile completion with an index.
    from smartmatch import profile_status as _profile_status
    # Completion is measured on the essentials since v2 (REQUIRED_FIELDS); recompute once for everyone.
    async for u in db.users.find({"role": "candidate", "profile_completion_v": {"$ne": 2}}, USER_SAFE):
        await db.users.update_one({"user_id": u["user_id"]}, {"$set": {"profile_completion": _profile_status(u)["completion"],
                                                                      "profile_completion_v": 2}})
    await db.jobs.update_many({"verification_status": {"$exists": False}}, {"$set": {"verification_status": "Verified"}})
    await db.jobs.update_many({"job_source": {"$exists": False}}, {"$set": {"job_source": "Other authorised source"}})
    # Undo implicit opt-outs saved by the old form (no explicit consent record) so a blank stays "not selected".
    explicit = await db.consent_records.distinct("user_id", {"type": "job_alerts"})
    await db.users.update_many({"role": "candidate", "job_alert_consent": False, "user_id": {"$nin": explicit}},
                               {"$unset": {"job_alert_consent": ""}})
    await asyncio.to_thread(_warm_storage, logger)
    logger.info("JobRadar backend ready")


@app.on_event("shutdown")
async def shutdown():
    client.close()


@api.get("/")
async def root():
    return {"message": "JobRadar by Evolveminds API", "status": "ok"}


from career import build_router as _build_career_router  # noqa: E402

api.include_router(_build_career_router(db, get_current_user, require_admin, compute_membership,
                                        now_utc, now_iso, parse_dt))
from tracker import build_router as _build_tracker_router, warm_storage as _warm_storage  # noqa: E402
from demand import build_router as _build_demand_router  # noqa: E402

from smartmatch import build_router as _build_sm_router  # noqa: E402

_sm_router, _sm_helpers = _build_sm_router(db, get_current_user, require_admin, compute_membership, send_and_log_email,
                                           _wrap_email, serialize_job, now_iso, audit_log, bg=_bg)
api.include_router(_build_tracker_router(db, get_current_user, require_admin, compute_membership, send_and_log_email,
                                         _wrap_email, now_utc, now_iso, parse_dt, hooks=[_sm_helpers["on_tracker_status"]]))
api.include_router(_sm_router)
api.include_router(_build_demand_router(db, require_admin, compute_memberships, now_utc))
from resumes import build_router as _build_resume_router  # noqa: E402

_resume_router, _resume_helpers = _build_resume_router(db, get_current_user, require_admin, audit_log, now_iso, _bg,
                                                       on_profile_change=_sm_helpers["candidate_changed"],
                                                       compute_memberships=compute_memberships)
api.include_router(_resume_router)
from apify_jobs import build_router as _build_apify_router, dedupe_key as _dedupe_key  # noqa: E402

_apify_router, _apify_helpers = _build_apify_router(db, require_admin, audit_log, now_iso, _bg, _sm_helpers)
api.include_router(_apify_router)
from personal_search import build_router as _build_personal_router  # noqa: E402

api.include_router(_build_personal_router(db, get_current_user, compute_membership, serialize_job, now_iso, _sm_helpers,
                                          _apify_helpers))
from payments import build_router as _build_payments_router, ensure_indexes as _payment_indexes  # noqa: E402
api.include_router(_build_payments_router(db, get_current_user, require_admin, _checkout_plan, _activate_subscription,
                                          send_and_log_email, _wrap_email, now_iso, audit_log))
_ops_router, _ = _ops.build_router(db, require_admin, live_job_q)
api.include_router(_ops_router)
app.include_router(api)
app.add_middleware(_ops.MetricsMiddleware)
# Auth uses a Bearer token header, not cookies, so credentialed CORS is not needed. CORS_ORIGINS (comma separated)
# limits which sites may call the API from a browser; unset means any origin, but without credentials.
_cors = [o.strip().rstrip("/") for o in (os.environ.get("CORS_ORIGINS") or "").split(",") if o.strip()]
app.add_middleware(
    CORSMiddleware,
    allow_credentials=bool(_cors),
    allow_origins=_cors or ["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)
