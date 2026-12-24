"""Rule-based resume field extraction (no AI, no network).

Every field is optional: a value is returned only when it is clearly present in the text. Nothing is guessed.
"""
import re
from datetime import date
from typing import Dict, List, Optional, Tuple

from smartmatch import NOTICE_DAYS, norm_skill
from locations import city_names

# Bare cities / work modes must never be mistaken for job titles in 2-line resume headers.
_NON_TITLE_LOCS = {c.lower() for c in city_names()} | {
    "new delhi", "bengaluru", "gurugram", "bombay", "calcutta", "madras", "secunderabad",
    "trivandrum", "cochin", "ernakulam", "baroda", "vizag", "mysuru", "panaji", "mangaluru",
    "mohali", "panchkula", "greater noida", "virtual", "remote", "hybrid", "onsite", "on-site",
    "work from home", "wfh", "india", "pan india", "anywhere",
}
_PROTECTED_SLASH = {"ci/cd": "ci__cd", "tcp/ip": "tcp__ip", "ui/ux": "ui__ux", "pl/sql": "pl__sql",
                    "stress/load": "stress__load", "r/d": "r__d", "a/b": "a__b"}
_GENERIC_INST = re.compile(r"^(?:the\s+)?(?:institute|college|school|university)\s+of\b", re.I)

# Industry buckets match the app's INDUSTRIES list (frontend/src/lib/constants.js, demand.py).
SKILLS: Dict[str, List[str]] = {
    "technical": ["python", "java", "javascript", "typescript", "react", "angular", "vue", "node.js", "django", "flask",
                  "fastapi", "spring", "c#", ".net", "c++", "php", "go", "kotlin", "swift", "sql", "mysql", "postgresql",
                  "mongodb", "oracle", "aws", "azure", "gcp", "docker", "kubernetes", "linux", "git", "html", "css",
                  "rest api", "microservices", "machine learning", "data analysis", "power bi", "tableau", "etl",
                  "selenium", "devops", "ci/cd", "terraform",
                  # QA / SDET / Test Automation
                  "pytest", "robot framework", "unittest", "playwright", "cypress", "appium", "jmeter", "testng",
                  "cucumber", "bdd", "api testing", "automation testing", "manual testing", "load testing",
                  "stress testing", "performance testing", "regression testing", "integration testing", "unit testing",
                  "blackbox testing", "whitebox testing", "sdet", "fix protocol",
                  # Infra / Data / Systems
                  "ansible", "jenkins", "github actions", "gitlab ci", "shell scripting", "bash", "numpy", "pandas",
                  "seaborn", "socket programming", "multithreading", "prometheus", "grafana", "tcp/ip"],
    "functional": ["recruiting", "talent acquisition", "onboarding", "payroll", "employee relations", "hr operations",
                   "hrbp", "statutory compliance", "posh",
                   "performance management", "compensation", "accounting", "accounts payable", "accounts receivable",
                   "financial analysis", "budgeting", "taxation", "gst", "tds", "audit", "reconciliation", "bookkeeping",
                   "balance sheet", "accounts finalization", "mis reporting",
                   "customer service", "customer experience", "customer support", "voice process", "non-voice process",
                   "chat support", "escalation management", "sales", "business development", "lead generation",
                   "inside sales", "key account management", "channel sales",
                   "account management", "negotiation", "project management", "stakeholder management",
                   "ticketing", "reservations", "fare calculation", "visa processing", "tour planning",
                   "travel operations", "hotel booking", "team management", "communication"],
    "tools": ["sabre", "amadeus", "galileo", "worldspan", "excel", "microsoft office", "tally", "sap", "quickbooks",
              "zoho", "salesforce", "hubspot", "jira", "confluence", "workday", "successfactors", "naukri recruiter",
              "linkedin recruiter", "zendesk", "freshdesk", "servicenow", "ms dynamics", "oracle financials",
              "google workspace", "slack", "postman", "rest assured"],
}
CERT_PAT = re.compile(r"\b(?:certified|certification|certificate)\b|\b(?:PMP|CPA|CFA|ACCA|SHRM|CIPD|ITIL|CCNA|CISSP|"
                      r"AWS Certified|Azure Fundamentals|Six Sigma|IATA|PRINCE2|Scrum Master|CSM)\b", re.I)
INDUSTRY_HINTS = {
    "Travel & Hospitality": ["sabre", "amadeus", "galileo", "worldspan", "ticketing", "reservations", "fare calculation",
                             "visa processing", "tour planning", "travel operations", "hotel booking", "iata"],
    "IT & Technology": ["python", "java", "javascript", "react", "aws", "azure", "docker", "kubernetes", "sql", "devops"],
    "HR & Recruitment": ["recruiting", "talent acquisition", "onboarding", "payroll", "hr operations", "employee relations"],
    "Finance & Accounting": ["accounting", "accounts payable", "accounts receivable", "taxation", "gst", "audit", "tally",
                             "reconciliation", "financial analysis"],
    "BPO / Customer Experience": ["customer service", "customer experience", "customer support", "voice process",
                                  "non-voice process", "chat support", "escalation management"],
}
DEGREES = [("PhD", r"\bph\.?d\b|\bdoctorate\b"), ("MBA", r"\bmba\b|\bpgdm\b"),
           ("Master's", r"\bm\.?\s?tech\b|\bm\.?\s?sc\b|\bm\.?\s?com\b|\bmca\b|\bm\.?a\.?\b(?=\s)|\bmaster(?:'s)?\b"),
           ("Bachelor's", r"\bb\.?\s?tech\b|\bb\.?\s?e\.?\b(?=\s)|\bb\.?\s?sc\b|\bb\.?\s?com\b|\bbca\b|\bbba\b|"
                          r"\bb\.?a\.?\b(?=\s)|\bbachelor(?:'s)?\b"),
           ("Diploma", r"\bdiploma\b"), ("12th / HSC", r"\b(?:12th|hsc|higher secondary|intermediate)\b")]
INSTITUTION_PAT = re.compile(r"[^\n|,]*\b(?:university|college|institute|school|iit|iim|nit)\b[^\n|,]*", re.I)
SECTION_HEADS = re.compile(r"^\s*(?:work\s+experience|professional\s+experience|experience|employment(?:\s+history)?|"
                           r"education|academic|qualifications?|skills|technical\s+skills|key\s+skills|certifications?|"
                           r"projects|summary|profile|objective|achievements|languages|personal\s+details|"
                           r"declaration|hobbies)\s*:?\s*$", re.I)
MONTHS = {m: i + 1 for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"])}
_D = r"(?:(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?\s*,?\s*\d{4}|\d{1,2}[/.-]\d{4}|\d{4})"
RANGE_PAT = re.compile(rf"({_D})\s*(?:-|–|—|to|till|until)\s*({_D}|present|current|now|till date|date)", re.I)
EMAIL_PAT = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
PHONE_PAT = re.compile(r"(?<!\d)(?:\+?\d{1,3}[\s-]?)?(?:\(?\d{2,5}\)?[\s-]?)?\d{3,5}[\s-]?\d{4,5}(?!\d)")
LABEL = r"\s*[:\-–]\s*"
DETAIL_LINE = re.compile(r"^\s*(?:notice\s+period|current\s+ctc|expected\s+ctc|current\s+salary|expected\s+salary|ctc|salary|"
                         r"location|address|phone|mobile|email|date\s+of\s+birth|dob|nationality|gender|marital\s+status|"
                         r"languages?(?:\s+known)?|preferred\s+[a-z ]{0,20}|willing\s+to\s+relocate[a-z ]{0,6}|"
                         r"open\s+to\s+relocat[a-z ]{0,8}|objective|career\s+objective|desired\s+[a-z ]{0,20}|"
                         r"looking\s+for|target\s+roles?|linkedin|github|portfolio|website)\s*[:\-–]", re.I)
YEAR_PAT = re.compile(r"(?<!\d)(19[5-9]\d|20[0-4]\d)(?!\d)")
URL_PAT = re.compile(r"(?<![@\w.])(?:https?://)?(?:www\.)?(?:linkedin\.com/(?:in|pub)/[\w\-%.]+|github\.com/[\w\-.]+"
                     r"|[\w\-]+\.(?:github\.io|vercel\.app|netlify\.app|wixsite\.com|wordpress\.com|behance\.net|"
                     r"dribbble\.com)(?:/[\w\-./%]*)?)/?|https?://[^\s<>()\"',;|]+", re.I)
PORTFOLIO_LINE = re.compile(r"^\s*(?:portfolio|website|personal\s+website|blog|linkedin|github)\s*[:\-–]\s*"
                            r"((?:https?://)?[\w\-]+(?:\.[\w\-]+)+(?:/[^\s,;|]*)?)", re.I | re.M)
TITLE_LABELS = (r"(?:career\s+)?objective|desired\s+(?:role|roles|position|positions|job\s+titles?|designation)|"
                r"looking\s+for|preferred\s+(?:roles?|positions?|designations?|job\s+titles?|job\s+roles?)|target\s+roles?")
LOCATION_LABELS = (r"preferred\s+(?:job\s+|work\s+)?(?:locations?|cit(?:y|ies))|willing\s+to\s+relocate(?:\s+to)?|"
                   r"open\s+to\s+relocat(?:e|ion)(?:\s+to)?")
PROFICIENCY = re.compile(r"\((?:[^)]*)\)|\b(?:fluent|native|basic|intermediate|advanced|beginner|proficient|"
                         r"professional|working|elementary|conversational|mother\s+tongue|read|write|speak|"
                         r"reading|writing|speaking|proficiency|full|limited)\b", re.I)


def _parse_date(s: str, end: bool) -> Optional[Tuple[int, int]]:
    s = s.strip().lower()
    if s in ("present", "current", "now", "till date", "date"):
        t = date.today()
        return t.year, t.month
    m = re.match(r"([a-z]+)\.?\s*,?\s*(\d{4})", s)
    if m and m.group(1)[:3] in MONTHS:
        return int(m.group(2)), MONTHS[m.group(1)[:3]]
    m = re.match(r"(\d{1,2})[/.-](\d{4})", s)
    if m and 1 <= int(m.group(1)) <= 12:
        return int(m.group(2)), int(m.group(1))
    m = re.match(r"(\d{4})$", s)
    if m:
        return int(m.group(1)), 12 if end else 1
    return None


def _months(a: Tuple[int, int]) -> int:
    return a[0] * 12 + a[1]


def _clean_line(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip(" \t|,-–—•*·")


def _labelled(text: str, labels: str) -> Optional[str]:
    m = re.search(rf"^\s*(?:{labels}){LABEL}(.+)$", text, re.I | re.M)
    return _clean_line(m.group(1))[:120] if m else None


def _sections(lines: List[str]) -> Dict[str, List[str]]:
    out: Dict[str, List[str]] = {}
    cur = "header"
    for ln in lines:
        if SECTION_HEADS.match(ln) and len(ln) < 40:
            key = ln.strip().lower().rstrip(":")
            cur = ("experience" if re.search(r"experience|employment", key) else "education"
                   if re.search(r"education|academic|qualification", key) else "skills" if "skill" in key
                   else "certifications" if "certif" in key else key)
            continue
        out.setdefault(cur, []).append(ln)
    return out


def _find_terms(text: str, terms: List[str]) -> List[str]:
    low = text.lower()
    found = []
    for t in terms:
        if re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", low):
            found.append(norm_skill(t))
    return list(dict.fromkeys(found))


def _is_non_title(s: Optional[str]) -> bool:
    if not s:
        return True
    n = " ".join(str(s).lower().split()).strip(" ,.-|•")
    if not n or n in _NON_TITLE_LOCS:
        return True
    parts = [p.strip() for p in re.split(r"[,/|]", n) if p.strip()]
    return bool(parts) and all(p in _NON_TITLE_LOCS for p in parts)


def _looks_like_company(s: str) -> bool:
    up = s.strip()
    if re.search(r"\b(?:group|corp|inc|ltd|llp|pvt|limited|bank|technologies|solutions|systems|services|"
                 r"consulting|deloitte|accenture|infosys|tcs|wipro|ubs|suisse|macquarie|microsoft|google|"
                 r"amazon|meta|apple|goldman|jpmorgan|barclays|hsbc|citi)\b|\(acquired\b", up, re.I):
        return True
    letters = [c for c in up if c.isalpha()]
    return len(letters) >= 4 and sum(c.isupper() for c in letters) / len(letters) >= 0.85


def _parse_header_line(ln: str) -> Tuple[Optional[str], Optional[str]]:
    """Split a 'COMPANY | Title' or 'Title | COMPANY' header line."""
    parts = [p.strip() for p in re.split(r"\s+\|\s+|\s+at\s+", ln) if p.strip()]
    if len(parts) < 2:
        return (None, None)
    a, b = parts[0], parts[1]
    if _looks_like_company(a) and not _looks_like_company(b):
        return b[:80], a[:80]
    if _looks_like_company(b) and not _looks_like_company(a):
        return a[:80], b[:80]
    return b[:80], a[:80]


def _employment(lines: List[str]) -> List[dict]:
    jobs = []
    for i, ln in enumerate(lines):
        m = RANGE_PAT.search(ln)
        if not m:
            continue
        start, end = _parse_date(m.group(1), False), _parse_date(m.group(2), True)
        if not start or not end or _months(end) < _months(start):
            continue
        rest = _clean_line(RANGE_PAT.sub("", ln))
        title, company = None, None
        # 2-line layout: "MACQUARIE GROUP | Executive - Software Engineer in Test" above "Jul 2025 - Present | Gurugram"
        if (not rest or _is_non_title(rest)) and i > 0:
            header_lines = []
            j = i - 1
            while j >= 0 and len(header_lines) < 2:
                prev = _clean_line(lines[j])
                if not prev or SECTION_HEADS.match(prev) or prev.startswith("•") or RANGE_PAT.search(prev):
                    break
                header_lines.insert(0, prev)
                if "|" in prev or " at " in prev.lower():
                    break
                j -= 1
            header = " ".join(header_lines).strip()
            if header:
                if "|" in header or re.search(r"\s+at\s+", header, re.I):
                    title, company = _parse_header_line(header)
                elif not _is_non_title(header):
                    title = header[:80]
        else:
            if "|" in rest or re.search(r"\s+at\s+", rest, re.I):
                title, company = _parse_header_line(rest)
            else:
                parts = [p.strip() for p in re.split(r"\s*,\s*|\s+-\s+|\s+–\s+", rest) if p.strip()]
                title = parts[0][:80] if parts else None
                company = parts[1][:80] if len(parts) > 1 else None
        if title and (SECTION_HEADS.match(title) or _is_non_title(title)):
            continue
        if not title:
            continue
        jobs.append({"title": title, "company": company, "start": f"{start[0]}-{start[1]:02d}",
                     "end": "Present" if re.match(r"present|current|now|till", m.group(2), re.I) else f"{end[0]}-{end[1]:02d}",
                     "_s": _months(start), "_e": _months(end)})
    return jobs


def _total_years(jobs: List[dict], text: str) -> Optional[float]:
    if jobs:
        spans = sorted((j["_s"], j["_e"]) for j in jobs)
        merged = [list(spans[0])]
        for s, e in spans[1:]:
            if s <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], e)
            else:
                merged.append([s, e])
        months = sum(e - s for s, e in merged)
        if 0 < months < 600:
            return round(months / 12, 1)
    m = re.search(r"(\d{1,2}(?:\.\d)?)\s*\+?\s*(?:years?|yrs?)\s+(?:of\s+)?(?:total\s+|professional\s+|work\s+)?experience", text, re.I)
    return float(m.group(1)) if m else None


def _name(lines: List[str], email: Optional[str]) -> Optional[str]:
    for ln in lines[:5]:
        s = _clean_line(ln)
        if re.fullmatch(r"(?:name\s*[:\-]\s*)?([A-Za-z][A-Za-z.'-]*(?:\s+[A-Za-z][A-Za-z.'-]*){1,3})", s, re.I) \
                and not SECTION_HEADS.match(s) and not re.search(r"resume|curriculum|vitae", s, re.I):
            return re.sub(r"^name\s*[:\-]\s*", "", s, flags=re.I).title() if s.isupper() else re.sub(r"^name\s*[:\-]\s*", "", s, flags=re.I)
    return None


def _notice(text: str) -> Optional[str]:
    raw = _labelled(text, r"notice\s+period")
    if not raw:
        return None
    if re.search(r"immediate|serving", raw, re.I):
        return "Immediate"
    m = re.search(r"(\d+)\s*(day|month)", raw, re.I)
    if not m:
        return None
    days = int(m.group(1)) * (30 if m.group(2).lower() == "month" else 1)
    for label, d in sorted(NOTICE_DAYS.items(), key=lambda kv: kv[1]):
        if days <= d:
            return label
    return "More than 90 days"


def _ctc(text: str, labels: str) -> Optional[str]:
    raw = _labelled(text, labels)
    return raw if raw and re.search(r"\d", raw) else None


def _split_items(raw: str) -> List[str]:
    return [_clean_line(x) for x in re.split(r"[,;/|•]|\s+(?:and|or|&)\s+", raw or "") if _clean_line(x)]


def _languages(text: str, sec: Dict[str, List[str]]) -> List[str]:
    raws = [m.group(1) for m in re.finditer(rf"^\s*languages?(?:\s+known)?{LABEL}(.+)$", text, re.I | re.M)]
    raws += sec.get("languages", [])[:8]
    tech = {t.lower() for t in SKILLS["technical"]}
    out = []
    for raw in raws:
        for item in _split_items(PROFICIENCY.sub(" ", re.sub(r"^[^:]{1,20}:", "", raw))):
            item = _clean_line(re.sub(r"[-–:]+", " ", item))
            if re.fullmatch(r"[A-Za-z]{3,20}(?: [A-Za-z]{3,20})?", item) and item.lower() not in tech:
                out.append(item.title())
    return list(dict.fromkeys(out))[:10]


def _links(text: str) -> List[str]:
    found = [m.group(0) for m in URL_PAT.finditer(text)] + [m.group(1) for m in PORTFOLIO_LINE.finditer(text)]
    out = []
    for u in found:
        u = u.rstrip(".,;:)/")
        if "@" in u or len(u) > 200:
            continue
        if not re.match(r"https?://", u, re.I):
            u = "https://" + u
        out.append(u)
    # Keep one spelling per address (with/without scheme or www).
    seen, uniq = set(), []
    for u in out:
        k = re.sub(r"^https?://(?:www\.)?", "", u.lower())
        if k not in seen:
            seen.add(k)
            uniq.append(u)
    return uniq[:10]


def _degree_segment(ln: str) -> Optional[str]:
    for seg in re.split(r"\s*[,|–—]\s*|\s+-\s+|\s+from\s+|\s+at\s+", ln):
        seg = YEAR_PAT.sub("", re.sub(r"\(.*?\)", "", seg))
        if any(re.search(p, seg + " ", re.I) for _, p in DEGREES):
            inst = INSTITUTION_PAT.search(seg)
            if inst and inst.start() > 0:
                seg = seg[:inst.start()]
            seg = _clean_line(re.sub(r"\b(?:from|at|in)\s*$", "", seg.strip(), flags=re.I))
            if seg and len(seg) <= 80:
                return seg
    return None


def _education(sec: Dict[str, List[str]]) -> List[dict]:
    lines = sec.get("education")
    strict = not lines  # no Education heading: only lines naming a degree AND an institution or year count
    lines = lines or [ln for sl in sec.values() for ln in sl]
    out: List[dict] = []
    for ln in lines[:200]:
        if DETAIL_LINE.match(ln):
            continue
        deg = _degree_segment(ln)
        inst_m = INSTITUTION_PAT.search(ln)
        inst = _clean_line(YEAR_PAT.sub("", re.sub(r"\(.*?\)", "", inst_m.group(0))))[:120] if inst_m else None
        years = YEAR_PAT.findall(ln)
        year = years[-1] if years else None
        if deg:
            if strict and not (inst or year):
                continue
            out.append({"degree": deg, "institution": inst or None, "year": year})
        elif not strict and out and (inst or year) and not (out[-1]["institution"] and out[-1]["year"]):
            # Two-line layout: degree on one line, institution / year on the next.
            if inst and not out[-1]["institution"]:
                out[-1]["institution"] = inst
            if year and not out[-1]["year"]:
                out[-1]["year"] = year
        elif not strict and inst:
            out.append({"degree": None, "institution": inst, "year": year})
    return out[:8]


def _preferred(text: str, labels: str, max_words: int) -> List[str]:
    out = []
    for m in re.finditer(rf"^\s*(?:{labels}){LABEL}(.+)$", text, re.I | re.M):
        if re.match(r"^\s*(?:no|not)\b", m.group(1), re.I):
            continue
        raw = re.sub(r"^\s*yes\b\s*[,:\-–(]?\s*", "", m.group(1), flags=re.I)
        for item in _split_items(raw.rstrip(").")):
            item = re.sub(r"^(?:an?|the)\s+|\s+(?:roles?|positions?|opportunities|jobs?)$", "", item, flags=re.I).strip()
            words = item.split()
            # Prose ("To obtain a challenging position…") isn't a title, so only short phrases count.
            if not words or len(words) > max_words or re.match(r"(?:to|seeking|i|my|in|with|where)\b", item, re.I) \
                    or re.search(r"\d|\b(?:anywhere|any|open|willing|yes)\b", item, re.I):
                continue
            out.append(item[:60])
    return list(dict.fromkeys(out))[:10]


def _split_skill_line(ln: str) -> List[str]:
    """Split a resume Skills bullet without breaking tokens like CI/CD, TCP/IP, UI/UX or C++."""
    s = re.sub(r"^(?:scripting|api testing|tools?|languages?|frameworks?)\s*[-–:]\s*", "", ln, flags=re.I)
    s = re.sub(r"^[^:]{1,25}:\s*", "", s)
    low_map = {}
    for k, ph in _PROTECTED_SLASH.items():
        if re.search(re.escape(k), s, re.I):
            s = re.sub(re.escape(k), ph, s, flags=re.I)
            low_map[ph] = k
    parts = []
    for raw in re.split(r"[,;•|]", s):
        if "/" in raw and len(raw.split("/")) == 2 and all(len(p.strip().split()) <= 2 for p in raw.split("/")):
            parts.extend(raw.split("/"))
        else:
            parts.append(raw)
    out = []
    for item in parts:
        for ph, orig in low_map.items():
            item = item.replace(ph, orig)
        item = _clean_line(item)
        if item.lower() in ("ci", "cd", "ip", "tcp", "udp", "stress") and any(x in ln.lower() for x in ("ci/cd", "tcp/ip", "stress/load")):
            continue
        if 1 < len(item) <= 40 and not re.search(r"\d{4}|\d\s*(?:days?|months?|years?|yrs?|lpa|lakhs?|k)\b", item, re.I):
            out.append(norm_skill(item))
    return out


def rank_core_skills(skills: List[str], summary_text: str, current_role_text: str, full_text: str) -> List[str]:
    """Rank extracted skills by prominence (Summary & Current Role weighted 3x, total mentions 1x)."""
    sum_l, cur_l, full_l = (summary_text or "").lower(), (current_role_text or "").lower(), (full_text or "").lower()
    scored = []
    for idx, sk in enumerate(skills):
        pat = re.escape(sk.lower())
        hits_all = len(re.findall(rf"(?<![a-z0-9]){pat}(?![a-z0-9])", full_l))
        hits_sum = len(re.findall(rf"(?<![a-z0-9]){pat}(?![a-z0-9])", sum_l))
        hits_cur = len(re.findall(rf"(?<![a-z0-9]){pat}(?![a-z0-9])", cur_l))
        # Also catch compact spellings like "robotframework" for "robot framework".
        if " " in sk:
            compact = re.escape(sk.lower().replace(" ", ""))
            hits_all += len(re.findall(rf"(?<![a-z0-9]){compact}(?![a-z0-9])", full_l))
            hits_sum += len(re.findall(rf"(?<![a-z0-9]){compact}(?![a-z0-9])", sum_l))
        score = 3 * hits_sum + 3 * hits_cur + hits_all
        scored.append((-score, idx, sk))
    scored.sort()
    return [sk for _, _, sk in scored]


_SUMMARY_ROLE_PAT = re.compile(
    r"\b((?:senior|sr\.?|lead|principal|staff|junior|jr\.?|associate)?\s*"
    r"(?:software development engineer in test|software engineer in test|sdet|"
    r"qa automation engineer|test automation engineer|automation test engineer|qa engineer|quality engineer|"
    r"data analyst|business analyst|data engineer|data scientist|software engineer|"
    r"backend developer|frontend developer|full[- ]?stack developer|"
    r"human resources manager|hr manager|hr business partner|hrbp|talent acquisition specialist|recruiter|"
    r"senior accountant|chartered accountant|financial analyst|accountant|"
    r"business development manager|sales manager|account executive|"
    r"travel consultant|ticketing executive|operations manager)(?:\s*\((?:sdet|hrbp|qa)\))?)",
    re.I,
)


def _summary_titles(summary_text: str) -> List[str]:
    found = []
    for m in _SUMMARY_ROLE_PAT.finditer(summary_text or ""):
        t = re.sub(r"\s*\([^)]*\)\s*", "", m.group(1)).strip()
        t = " ".join(t.split())[:60]
        if t and t.lower() not in {x.lower() for x in found}:
            found.append(t)
    return found[:4]


def _full_institution(edu_lines: List[str]) -> Optional[str]:
    for i, ln in enumerate(edu_lines):
        m = INSTITUTION_PAT.search(ln)
        if m:
            val = _clean_line(m.group(0))
            if _GENERIC_INST.match(val) and i > 0:
                prev = _clean_line(edu_lines[i - 1])
                if prev and not SECTION_HEADS.match(prev) and not re.search(r"\d|cgpa|b\.?tech|m\.?tech|bachelor|master", prev, re.I):
                    val = f"{prev} {val}"
            return val[:120]
    return None


def extract(text: str) -> dict:
    """Structured fields found in resume text. Keys with nothing found are omitted."""
    text = (text or "")[:60000]
    lines = [ln for ln in (l.strip() for l in text.splitlines()) if ln]
    sec = _sections(lines)
    out: dict = {}

    email = EMAIL_PAT.search(text)
    if email:
        out["email"] = email.group(0).lower()
    for m in PHONE_PAT.finditer(text):
        digits = re.sub(r"\D", "", m.group(0))
        if 10 <= len(digits) <= 13 and not RANGE_PAT.search(m.group(0)):
            out["phone"] = m.group(0).strip()
            break
    name = _name(lines, out.get("email"))
    if name:
        out["full_name"] = name
    loc = _labelled(text, r"(?:current\s+)?location|address|city|based\s+in")
    if loc:
        out["current_location"] = loc

    exp_lines = sec.get("experience") or lines
    jobs = _employment(exp_lines)
    if jobs:
        jobs.sort(key=lambda j: -j["_e"])
        out["employment_history"] = [{k: v for k, v in j.items() if not k.startswith("_")} for j in jobs[:15]]
        cur = jobs[0]
        if cur.get("title"):
            out["current_designation"] = cur["title"]
        if cur.get("company"):
            out["current_company"] = cur["company"]
        prev = [j["company"] for j in jobs[1:] if j.get("company")]
        if prev:
            out["previous_companies"] = list(dict.fromkeys(prev))[:10]
    years = _total_years(jobs, text)
    if years is not None:
        out["total_experience"] = years

    # Normalize compact spellings like "RobotFramework" so term matching finds "robot framework".
    norm_text = re.sub(r"(?i)robotframework", "robot framework", text)
    skills = _find_terms(norm_text, SKILLS["technical"] + SKILLS["functional"])
    tools = _find_terms(norm_text, SKILLS["tools"])
    listed = []
    for ln in sec.get("skills", [])[:30]:
        if DETAIL_LINE.match(ln):  # e.g. "Notice Period: 60 days" placed under the Skills heading
            continue
        listed.extend(_split_skill_line(ln))
    skills = list(dict.fromkeys(skills + [s for s in listed if s not in tools]))[:45]
    summary_text = "\n".join(sec.get("summary") or sec.get("profile") or sec.get("objective") or [])
    cur_role_text = "\n".join(exp_lines[:10])
    if skills:
        out["skills"] = skills
        out["core_skills"] = rank_core_skills(skills, summary_text, cur_role_text, norm_text)[:10]
    if tools:
        out["tools"] = tools
    certs = [_clean_line(ln)[:100] for ln in sec.get("certifications", [])[:10]]
    certs += [_clean_line(ln)[:100] for ln in lines if CERT_PAT.search(ln) and len(ln) < 120]
    certs = [c for c in dict.fromkeys(certs) if c and not SECTION_HEADS.match(c)][:10]
    if certs:
        out["certifications"] = certs
    terms = set(skills) | set(tools) | {c.lower() for c in certs}
    # Two distinct signals per industry (synonyms collapse to one term, so they count once).
    inds = [ind for ind, hints in INDUSTRY_HINTS.items() if len({norm_skill(h) for h in hints} & terms) >= 2]
    if inds:
        out["industry_experience"] = inds

    edu_lines = sec.get("education") or lines
    edu_text = "\n".join(edu_lines)
    for label, pat in DEGREES:
        if re.search(pat, edu_text, re.I):
            out["highest_qualification"] = label
            break
    inst = _full_institution(edu_lines)
    if inst:
        out["institution"] = inst

    cur_ctc = _ctc(text, r"current\s+ctc|current\s+salary|present\s+ctc")
    if cur_ctc:
        out["current_ctc"] = cur_ctc
    exp_ctc = _ctc(text, r"expected\s+ctc|expected\s+salary")
    if exp_ctc:
        out["expected_ctc"] = exp_ctc
    notice = _notice(text)
    if notice:
        out["notice_period"] = notice

    langs = _languages(text, sec)
    if langs:
        out["languages"] = langs
    links = _links(text)
    if links:
        out["links"] = links
    edu = _education(sec)
    if edu:
        out["education"] = edu
    sum_titles = _summary_titles(summary_text)
    titles = _preferred(text, TITLE_LABELS, 6)
    if not titles:
        titles = list(dict.fromkeys(
            ([out["current_designation"]] if out.get("current_designation") and not _is_non_title(out["current_designation"]) else [])
            + sum_titles
        ))[:6]
    if titles:
        out["preferred_titles"] = titles
    locs = _preferred(text, LOCATION_LABELS, 4) or ([out["current_location"]] if out.get("current_location") else [])
    if locs:
        out["preferred_locations"] = locs
    return out


def keywords(fields: dict) -> List[str]:
    """Lower-case search tokens for the talent database index."""
    vals = list(fields.get("skills") or []) + list(fields.get("tools") or []) + list(fields.get("certifications") or [])
    vals += [fields.get(k) for k in ("current_designation", "current_company", "highest_qualification")]
    vals += list(fields.get("previous_companies") or []) + list(fields.get("industry_experience") or [])
    vals += [j.get("title") for j in fields.get("employment_history") or []]
    return sorted({v.strip().lower()[:80] for v in vals if isinstance(v, str) and v.strip()})[:200]
