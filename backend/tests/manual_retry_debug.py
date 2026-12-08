# Manual debug: single TEST_ failed log -> email-retry -> watch what happens (parks non-example logs meanwhile)
import os, sys, time, uuid, requests
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from envutil import env_value
from pymongo import MongoClient
db = MongoClient(env_value("MONGO_URL"))[env_value("DB_NAME")]
API = os.environ["REACT_APP_BACKEND_URL"].rstrip("/") + "/api"
u = uuid.uuid4().hex[:6]
park = f"parked_T1_{u}"
ids = [d["email_id"] for d in db.email_logs.find({"delivery_status": "failed", "retry_html": {"$exists": True},
       "to": {"$not": {"$regex": "@example\\.com$"}}}, {"email_id": 1})]
db.email_logs.update_many({"email_id": {"$in": ids}}, {"$set": {"delivery_status": park}})
to = f"test_t1_dbg_{u}@example.com"
try:
    db.email_logs.insert_one({"email_id": f"email_dbg{u}", "candidate_id": None, "to": to, "email_type": "announcement",
                              "subject": "TEST_dbg", "date_sent": "2000-01-01T00:00:00+00:00", "delivery_status": "failed",
                              "error_message": "500: x", "retry_count": 0, "retry_html": "<p>TEST dbg</p>"})
    r = requests.post(f"{API}/cron/email-retry", headers={"Authorization": f"Bearer {env_value('WEBHOOK_CRON_SECRET')}"})
    print(time.strftime("%X"), r.json())
    for i in range(8):
        time.sleep(3)
        print(time.strftime("%X"), [(d["email_id"], d["delivery_status"], d.get("retry_count"), d.get("error_message"), "retry_html" in d)
                                   for d in db.email_logs.find({"to": to}, {"_id": 0})])
finally:
    db.email_logs.delete_many({"to": to})
    db.email_logs.update_many({"email_id": {"$in": ids}, "delivery_status": park}, {"$set": {"delivery_status": "failed"}})
    print("restored parked", db.email_logs.count_documents({"delivery_status": park}) == 0)
