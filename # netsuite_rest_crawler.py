# netsuite_metadata_crawler.py
# pip: requests requests-oauthlib tenacity
import os
import time
import json
import logging
from urllib.parse import urljoin
import argparse
import requests
from requests_oauthlib import OAuth1
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
import re

# CONFIG (use env vars)
ACCOUNT_ID       = os.getenv("NETSUITE_ACCOUNT_ID")
CONSUMER_KEY     = os.getenv("NETSUITE_CONSUMER_KEY")
CONSUMER_SECRET  = os.getenv("NETSUITE_CONSUMER_SECRET")
TOKEN_ID         = os.getenv("NETSUITE_TOKEN_ID")
TOKEN_SECRET     = os.getenv("NETSUITE_TOKEN_SECRET")

if not all([ACCOUNT_ID, CONSUMER_KEY, CONSUMER_SECRET, TOKEN_ID, TOKEN_SECRET]):
    raise SystemExit("Missing NetSuite credentials in env (NETSUITE_ACCOUNT_ID, _CONSUMER_KEY, _CONSUMER_SECRET, _TOKEN_ID, _TOKEN_SECRET)")

BASE_URL = f"https://{ACCOUNT_ID.lower()}.suitetalk.api.netsuite.com"
ARTIFACT_DIR = os.path.abspath("artifacts")
os.makedirs(ARTIFACT_DIR, exist_ok=True)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

def get_oauth():
    return OAuth1(
        client_key=CONSUMER_KEY,
        client_secret=CONSUMER_SECRET,
        resource_owner_key=TOKEN_ID,
        resource_owner_secret=TOKEN_SECRET,
        signature_method="HMAC-SHA256",
        realm=ACCOUNT_ID.upper()
    )

session = requests.Session()
session.auth = get_oauth()
session.headers.update({"User-Agent": "netsuite-metadata-crawler/1.0"})

# resilient request helpers
@retry(stop=stop_after_attempt(5), wait=wait_exponential(multiplier=1, min=1, max=30), retry=retry_if_exception_type(Exception))
def get(url, headers=None, params=None):
    resp = session.get(url, headers=headers or {}, params=params, timeout=30)
    resp.raise_for_status()
    return resp

@retry(stop=stop_after_attempt(5), wait=wait_exponential(multiplier=1, min=1, max=30), retry=retry_if_exception_type(Exception))
def post(url, json_body, headers=None):
    resp = session.post(url, json=json_body, headers=headers or {}, timeout=60)
    resp.raise_for_status()
    return resp

def fetch_metadata_catalog():
    url = urljoin(BASE_URL, "/services/rest/record/v1/metadata-catalog")
    logging.info("Fetching metadata catalog...")
    r = get(url, headers={"Accept": "application/json"})
    data = r.json()
    items = data.get("items", [])
    logging.info("Found %d catalog items", len(items))
    return items

def safe_name(name):
    # simple sanitizer for filenames
    name = re.sub(r"[^A-Za-z0-9_\-\.]", "_", name or "unknown")
    return name[:200]

def fetch_record_schema(record_name):
    url = urljoin(BASE_URL, f"/services/rest/record/v1/metadata-catalog/{record_name}")
    logging.info("Fetching schema for %s", record_name)
    r = get(url, headers={"Accept": "application/schema+json"})
    return r.json()

def run_suiteql(query):
    url = urljoin(BASE_URL, "/services/rest/query/v1/suiteql")
    body = {"q": query}
    logging.info("Running SuiteQL (len %d chars)", len(query))
    try:
        r = post(url, json_body=body, headers={"Prefer": "transient", "Content-Type": "application/json"})
        j = r.json()
        return j.get("items", [])
    except requests.HTTPError as e:
        logging.warning("SuiteQL failed: %s\nResponse: %s", e, getattr(e.response, "text", ""))
        return []

def save_json(obj, filename):
    path = os.path.join(ARTIFACT_DIR, filename)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, ensure_ascii=False)
    logging.info("Saved %s", path)

def crawl(limit=10):
    items = fetch_metadata_catalog()
    if not items:
        logging.warning("No items in metadata catalog.")
        return

    # limit how many records to fetch
    items_to_fetch = items[:limit]
    logging.info("Will fetch %d record schemas (limit=%d)", len(items_to_fetch), limit)

    for idx, it in enumerate(items_to_fetch, start=1):
        name = it.get("name") or it.get("id") or f"record_{idx}"
        safe = safe_name(name)
        try:
            schema = fetch_record_schema(name)
            filename = f"{idx:02d}_{safe}.schema.json"
            save_json(schema, filename)
            time.sleep(0.2)
        except Exception as e:
            logging.exception("Failed to fetch/save schema for %s: %s", name, e)

    # export account-level custom record types and custom fields via SuiteQL
    q_crt = "SELECT scriptid, name, internalid FROM CustomRecordType ORDER BY scriptid"
    custom_record_types = run_suiteql(q_crt)
    save_json(custom_record_types, "custom_record_types.json")

    q_cf = "SELECT scriptid, name, fieldtype, ismandatory, minvalue, maxvalue, minlength, maxlength, validationregex, recordtype FROM CustomField ORDER BY scriptid"
    custom_fields = run_suiteql(q_cf)
    save_json(custom_fields, "custom_fields.json")

    logging.info("Crawl complete. Artifacts in %s", ARTIFACT_DIR)

if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="NetSuite metadata crawler (limited)")
    parser.add_argument("--limit", "-n", type=int, default=10, help="How many catalog components to fetch (default 10)")
    args = parser.parse_args()
    crawl(limit=args.limit)