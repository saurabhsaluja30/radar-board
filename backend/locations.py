"""Preferred job locations: the city list candidates pick from, city aliases, and the location rule every
candidate-facing job list uses.

A candidate's jobs are limited to the cities they chose. Jobs elsewhere are shown only when the candidate
explicitly turns on "All India" (any job in India) or "Remote" (remote jobs from anywhere). Neighbouring cities are
separate choices: Delhi does not include Gurgaon or Noida.
"""
import re
from typing import Dict, Iterable, List, Optional

# (canonical name, aliases). Aliases are other spellings of the same city, never neighbouring cities.
CITIES: List[tuple] = [
    ("Delhi", ["New Delhi"]), ("Gurgaon", ["Gurugram"]), ("Noida", ["Greater Noida"]), ("Ghaziabad", []),
    ("Faridabad", []), ("Mumbai", ["Bombay"]), ("Navi Mumbai", []), ("Thane", []),
    ("Bangalore", ["Bengaluru"]), ("Pune", []), ("Hyderabad", ["Secunderabad"]), ("Chennai", ["Madras"]),
    ("Kolkata", ["Calcutta"]), ("Ahmedabad", []), ("Jaipur", []), ("Chandigarh", ["Mohali", "Panchkula"]),
    ("Kochi", ["Cochin", "Ernakulam"]), ("Coimbatore", []), ("Indore", []), ("Lucknow", []),
    ("Thiruvananthapuram", ["Trivandrum"]), ("Vadodara", ["Baroda"]), ("Bhubaneswar", []), ("Nagpur", []),
    ("Surat", []), ("Visakhapatnam", ["Vizag"]), ("Mysore", ["Mysuru"]), ("Goa", ["Panaji"]),
    ("Bhopal", []), ("Patna", []), ("Mangalore", ["Mangaluru"]), ("Dehradun", []),
]
_ALIAS: Dict[str, str] = {}
for _name, _aliases in CITIES:
    for _a in [_name] + _aliases:
        _ALIAS[_a.lower()] = _name
NOT_A_CITY = {"any", "anywhere", "all", "india", "all india", "pan india", "remote", "open", "flexible", "-"}


def city_names() -> List[str]:
    return [c for c, _ in CITIES]


def canon_city(name: str) -> Optional[str]:
    """The canonical name for a known city or alias, the trimmed name for any other place, None for blanks and
    non-places like "Any" or "Remote"."""
    n = " ".join(str(name or "").split()).strip(" ,.")
    if not n or n.lower() in NOT_A_CITY:
        return None
    return _ALIAS.get(n.lower(), n[:60])


def canon_cities(names: Iterable[str]) -> List[str]:
    out: List[str] = []
    for n in names or []:
        c = canon_city(n)
        if c and c not in out:
            out.append(c)
    return out


def spellings(city: str) -> List[str]:
    """Every spelling that counts as this city."""
    for name, aliases in CITIES:
        if name == city:
            return [name] + aliases
    return [city]


def _pattern(city: str) -> str:
    return r"(?<![a-z])(" + "|".join(re.escape(s.lower()) for s in spellings(city)) + r")(?![a-z])"


def _place(job: dict) -> str:
    return " ".join(str(job.get(k) or "") for k in ("location", "city")).lower()


def city_hit(job: dict, cities: Iterable[str]) -> Optional[str]:
    """The first chosen city the job is in, matched on whole words (so "Pune" doesn't match "Punekar")."""
    place = _place(job)
    for c in cities:
        if re.search(_pattern(c), place):
            return c
    return None


def job_matches_locations(job: dict, cities: Iterable[str], all_india: bool = False, remote: bool = False) -> bool:
    if remote and (job.get("work_mode") == "Remote" or re.search(r"(?<![a-z])remote(?![a-z])", _place(job))):
        return True
    if all_india and (job.get("region") == "India" or "india" in f"{_place(job)} {str(job.get('country') or '').lower()}"):
        return True
    return bool(city_hit(job, cities))


def mongo_filter(cities: Iterable[str], all_india: bool = False, remote: bool = False) -> Optional[dict]:
    """The same rule as a MongoDB filter, for paged job lists. None means "no location limit"."""
    ors: List[dict] = []
    for c in cities or []:
        rx = {"$regex": _pattern(c), "$options": "i"}
        ors += [{"location": rx}, {"city": rx}]
    if remote:
        ors += [{"work_mode": "Remote"}, {"location": {"$regex": r"(?<![a-z])remote(?![a-z])", "$options": "i"}}]
    if all_india:
        ors += [{"region": "India"}, {"country": {"$regex": "^india$", "$options": "i"}}]
    return {"$or": ors} if ors else {"_id": None}  # nothing chosen: match nothing rather than everything


def candidate_locations(c: dict) -> dict:
    """A candidate's location choice: canonical cities plus the two explicit wider options."""
    raw = list(c.get("preferred_locations") or [])
    if isinstance(raw, str):
        raw = re.split(r"[,;|]", raw)
    if c.get("preferred_location"):
        raw += re.split(r"[,;|]", str(c["preferred_location"]))
    return {"cities": canon_cities(raw), "all_india": bool(c.get("search_all_india")),
            "remote": bool(c.get("include_remote"))}


def in_candidate_locations(c: dict, job: dict) -> bool:
    loc = candidate_locations(c)
    return job_matches_locations(job, loc["cities"], loc["all_india"], loc["remote"])
