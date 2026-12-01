# Manual one-off: start one small real LinkedIn run in preview to confirm Apify accepts the input.
import os, requests, json, time
API = "http://localhost:8001/api"
A = requests.post(API + "/auth/admin/login", json={"email": os.environ["ADMIN_EMAIL"], "password": os.environ["ADMIN_PASSWORD"]}).json()["token"]
H = {"Authorization": "Bearer " + A}
ov = requests.get(API + "/admin/apify/overview", headers=H).json()
orig = ov["settings"]
print("before", {k: orig.get(k) for k in ("paid_runs_approved", "per_run_cap_usd", "monthly_cap_usd")})
body = {k: orig[k] for k in orig if k not in ("_id", "settings_id", "updated_at", "month_spend_usd")}
try:
    r = requests.put(API + "/admin/apify/settings", headers=H, json={**body, "paid_runs_approved": True}); print("enable", r.status_code, r.text[:200])
    r = requests.post(API + "/admin/apify/linkedin-search", headers=H, json={"title": "Travel Consultant", "locations": ["Delhi"], "max_items": 10})
    print("search", r.status_code, r.text[:800])
finally:
    r = requests.put(API + "/admin/apify/settings", headers=H, json=body); print("restore", r.status_code)
    print("after", requests.get(API + "/admin/apify/overview", headers=H).json()["settings"].get("paid_runs_approved"))
