#!/usr/bin/env python3
"""
netsuite_metadata_crawler_jsonl.py
Exhaustive field extraction for NetSuite record schemas.

Output:
    - One JSONL file per record/component
    - All JSONL files packaged into a single ZIP
    - Optional custom_fields.json and summary JSONL inside artifacts

Requirements:
    pip install requests requests-oauthlib tenacity python-dotenv

Run:
    python netsuite_metadata_crawler_jsonl.py
    python netsuite_metadata_crawler_jsonl.py 
"""

import os
import re
import time
import json
import argparse
import logging
import zipfile
from urllib.parse import urljoin

import requests
from requests_oauthlib import OAuth1
from tenacity import retry, stop_after_attempt, wait_exponential, retry_if_exception_type
from dotenv import load_dotenv

load_dotenv()

# ---------- CONFIG ----------
ACCOUNT_ID      = os.getenv("NETSUITE_ACCOUNT_ID")  
CONSUMER_KEY    = os.getenv("NETSUITE_CONSUMER_KEY")
CONSUMER_SECRET = os.getenv("NETSUITE_CONSUMER_SECRET")
TOKEN_ID        = os.getenv("NETSUITE_TOKEN_ID")
TOKEN_SECRET    = os.getenv("NETSUITE_TOKEN_SECRET")

if not all([ACCOUNT_ID, CONSUMER_KEY, CONSUMER_SECRET, TOKEN_ID, TOKEN_SECRET]):
    raise SystemExit(
        "Missing NetSuite credentials in env "
        "(NETSUITE_ACCOUNT_ID, _CONSUMER_KEY, _CONSUMER_SECRET, _TOKEN_ID, _TOKEN_SECRET)"
    )

BASE_URL = f"https://{ACCOUNT_ID.lower()}.suitetalk.api.netsuite.com"
ARTIFACT_DIR = os.path.abspath("artifacts")
JSONL_DIR = os.path.join(ARTIFACT_DIR, "jsonl_files")
os.makedirs(ARTIFACT_DIR, exist_ok=True)
os.makedirs(JSONL_DIR, exist_ok=True)

ZIP_PATH = os.path.join(ARTIFACT_DIR, "netsuite_validations_jsonl.zip")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

# ---------- HTTP session + auth ----------
def get_oauth():
    return OAuth1(
        client_key=CONSUMER_KEY,
        client_secret=CONSUMER_SECRET,
        resource_owner_key=TOKEN_ID,
        resource_owner_secret=TOKEN_SECRET,
        signature_method="HMAC-SHA256",
        realm=ACCOUNT_ID.upper(),
    )

session = requests.Session()
session.auth = get_oauth()
session.headers.update({"User-Agent": "netsuite-metadata-crawler/1.0"})

@retry(
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=1, min=1, max=30),
    retry=retry_if_exception_type(Exception),
)
def get(url, headers=None, params=None):
    resp = session.get(url, headers=headers or {}, params=params, timeout=30)
    resp.raise_for_status()
    return resp

@retry(
    stop=stop_after_attempt(5),
    wait=wait_exponential(multiplier=1, min=1, max=30),
    retry=retry_if_exception_type(Exception),
)
def post(url, json_body, headers=None):
    resp = session.post(url, json=json_body, headers=headers or {}, timeout=60)
    resp.raise_for_status()
    return resp

# ---------- helpers ----------
def safe_name(name: str) -> str:
    name = re.sub(r"[^A-Za-z0-9_\-\.]", "_", (name or "unknown"))
    return name[:200]

def save_json(obj, filename):
    path = os.path.join(ARTIFACT_DIR, filename)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(obj, fh, indent=2, ensure_ascii=False)
    logging.info("Saved %s", path)
    return path

def save_jsonl(rows, filepath):
    with open(filepath, "w", encoding="utf-8") as fh:
        for row in rows:
            fh.write(json.dumps(row, ensure_ascii=False) + "\n")
    logging.info("Saved %s", filepath)

def pascal_case(name: str) -> str:
    parts = re.split(r"[^A-Za-z0-9]+", name or "")
    return "".join(p.capitalize() for p in parts if p)

# ---------- NetSuite calls ----------
def fetch_metadata_catalog():
    url = urljoin(BASE_URL, "/services/rest/record/v1/metadata-catalog")
    logging.info("Fetching metadata catalog...")
    r = get(url, headers={"Accept": "application/schema+json"})
    data = r.json()
    items = data.get("items", [])
    logging.info("Found %d catalog items", len(items))
    return items

def fetch_record_schema(record_name):
    url = urljoin(BASE_URL, f"/services/rest/record/v1/metadata-catalog/{record_name}")
    logging.info("Fetching schema for %s", record_name)
    r = get(url, headers={"Accept": "application/schema+json"})
    return r.json()

# ---------- SuiteQL safe runner ----------
def run_suiteql_safe(query, timeout=60):
    url = urljoin(BASE_URL, "/services/rest/query/v1/suiteql")
    body = {"q": query}
    headers = {
        "Prefer": "transient",
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    try:
        resp = session.post(url, json=body, headers=headers, timeout=timeout)
    except Exception as e:
        logging.warning("SuiteQL network error: %s", e)
        return []
    if resp.status_code != 200:
        text = resp.text[:1000] if resp.text else "<no body>"
        logging.warning("SuiteQL status %d: %s", resp.status_code, text)
        return []
    try:
        j = resp.json()
    except Exception as e:
        logging.warning("SuiteQL parse error: %s", e)
        return []
    return j.get("items", [])

def check_suiteql_available():
    items = run_suiteql_safe("SELECT 1 AS ok FROM DUAL FETCH FIRST 1 ROWS ONLY")
    ok = bool(items)
    if ok:
        logging.info("SuiteQL appears available.")
    else:
        logging.warning("SuiteQL appears unavailable; script will rely on schema parsing only.")
    return ok

# ---------- schema walker ----------
def _build_def_map(schema: dict) -> dict:
    defs = {}
    if not isinstance(schema, dict):
        return defs
    for k in ("definitions", "$defs"):
        part = schema.get(k, {})
        if isinstance(part, dict):
            defs.update(part)
    comp = schema.get("components", {}).get("schemas", {})
    if isinstance(comp, dict):
        defs.update(comp)
    for k, v in schema.items():
        if isinstance(v, dict) and "properties" in v:
            defs.setdefault(k, v)
    return defs

def _resolve_local_ref(ref: str, def_map: dict):
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None
    parts = ref.lstrip("#/").split("/")
    key = parts[-1]
    return def_map.get(key)

def _make_field_row(node: dict, path_parts: list):
    field_id = path_parts[-1] if path_parts else ""
    full_path = ".".join(path_parts) if path_parts else ""
    field_type = ""
    if isinstance(node, dict):
        ftype = node.get("type", "")
        if isinstance(ftype, list):
            ftype = ", ".join(str(t) for t in ftype if t != "null")
        field_type = ftype or node.get("format", "")
    return {
        "Field ID":       field_id,
        "Full Path":      full_path,
        "Field Name":     (node.get("title") if isinstance(node, dict) else "") or field_id,
        "Type":           field_type or "",
        "Mandatory":      "Yes" if isinstance(node, dict) and node.get("nullable") is False else "No",
        "Read Only":      "Yes" if isinstance(node, dict) and node.get("readOnly") else "No",
        "Min Value":      node.get("minimum", "") if isinstance(node, dict) else "",
        "Max Value":      node.get("maximum", "") if isinstance(node, dict) else "",
        "Min Length":     node.get("minLength", "") if isinstance(node, dict) else "",
        "Max Length":     node.get("maxLength", "") if isinstance(node, dict) else "",
        "Allowed Values": ", ".join(str(v) for v in node.get("enum", [])) if isinstance(node, dict) and "enum" in node else "",
        "Format/Pattern": node.get("pattern", node.get("format", "")) if isinstance(node, dict) else "",
        "Nullable":       "Yes" if not (isinstance(node, dict) and node.get("nullable") is False) else "No",
    }

def collect_fields_from_schema(schema: dict, max_depth=8) -> list:
    def_map = _build_def_map(schema)
    collected = []
    visited_nodes = set()

    def walk(node, path_parts, depth):
        if depth > max_depth:
            return
        nid = id(node) if isinstance(node, dict) else None
        if nid and nid in visited_nodes:
            return
        if nid:
            visited_nodes.add(nid)

        if isinstance(node, dict) and "$ref" in node:
            resolved = _resolve_local_ref(node["$ref"], def_map)
            collected.append(_make_field_row(node, path_parts))
            if resolved:
                walk(resolved, path_parts, depth + 1)
            return

        if isinstance(node, dict) and node.get("type") == "array":
            collected.append(_make_field_row(node, path_parts))
            items = node.get("items")
            if isinstance(items, list):
                for idx, it in enumerate(items):
                    walk(it, path_parts + [f"[][{idx}]"], depth + 1)
            elif items:
                walk(items, path_parts + ["[]"], depth + 1)
            return

        if isinstance(node, dict):
            if path_parts and any(k in node for k in ("enum", "pattern", "minimum", "maximum", "minLength", "maxLength", "format", "type")):
                full = ".".join(path_parts)
                if not any(r.get("Full Path") == full for r in collected):
                    collected.append(_make_field_row(node, path_parts))

            props = node.get("properties") or {}
            if isinstance(props, dict) and props:
                for pname, pnode in props.items():
                    current_path = path_parts + [pname]
                    collected.append(_make_field_row(pnode, current_path))
                    walk(pnode, current_path, depth + 1)
                return

            patt = node.get("patternProperties") or {}
            if isinstance(patt, dict) and patt:
                for pname, pnode in patt.items():
                    current_path = path_parts + [f"pattern:{pname}"]
                    collected.append(_make_field_row(pnode, current_path))
                    walk(pnode, current_path, depth + 1)
                return

            addp = node.get("additionalProperties")
            if isinstance(addp, dict):
                current_path = path_parts + ["<additionalProperties>"]
                collected.append(_make_field_row(addp, current_path))
                walk(addp, current_path, depth + 1)

            for candidate in ("links", "subRecords", "subrecords", "relationships"):
                if isinstance(node.get(candidate), dict):
                    for pname, pnode in node.get(candidate).items():
                        current_path = path_parts + [candidate + ":" + pname]
                        collected.append(_make_field_row(pnode, current_path))
                        walk(pnode, current_path, depth + 1)
                    return
                if isinstance(node.get(candidate), list):
                    for idx, pnode in enumerate(node.get(candidate)):
                        current_path = path_parts + [candidate + f"[{idx}]"]
                        collected.append(_make_field_row(pnode, current_path))
                        walk(pnode, current_path, depth + 1)
                    return

        if isinstance(node, dict):
            for comb in ("anyOf", "allOf", "oneOf"):
                arr = node.get(comb)
                if isinstance(arr, list):
                    for sub in arr:
                        walk(sub, path_parts, depth + 1)
                    return

        if isinstance(node, dict) and path_parts:
            full_path = ".".join(path_parts)
            if not any(r.get("Full Path") == full_path for r in collected):
                collected.append(_make_field_row(node, path_parts))
            return

    if isinstance(schema, dict):
        if isinstance(schema.get("properties"), dict):
            for pname, pnode in schema["properties"].items():
                collected.append(_make_field_row(pnode, [pname]))
                walk(pnode, [pname], 0)
        else:
            for k, v in _build_def_map(schema).items():
                walk(v, [k], 0)

    seen = set()
    unique = []
    for r in collected:
        key = (
            r.get("Full Path", ""),
            r.get("Field ID", ""),
            r.get("Type", ""),
            r.get("Field Name", ""),
        )
        if key not in seen:
            seen.add(key)
            unique.append(r)
    return unique

def parse_schema_fields(schema: dict) -> list:
    return collect_fields_from_schema(schema)

# ---------- merging with custom fields ----------
def merge_with_custom_fields(schema_fields: list, custom_fields_map):
    if isinstance(custom_fields_map, dict):
        cf_list = list(custom_fields_map.values())
    else:
        cf_list = list(custom_fields_map or [])

    cf_lookup = {
        (r.get("scriptid") or "").lower(): r
        for r in cf_list
        if r.get("scriptid")
    }

    for cf_scriptid_lc, cf in cf_lookup.items():
        if not cf_scriptid_lc:
            continue
        applied = False
        for f in schema_fields:
            if (
                (f.get("Field ID") or "").lower() == cf_scriptid_lc
                or (f.get("Full Path") or "").split(".")[-1].lower() == cf_scriptid_lc
            ):
                if cf.get("minvalue") not in (None, ""):
                    f["Min Value"] = cf.get("minvalue")
                if cf.get("maxvalue") not in (None, ""):
                    f["Max Value"] = cf.get("maxvalue")
                if cf.get("minlength") not in (None, ""):
                    f["Min Length"] = cf.get("minlength")
                if cf.get("maxlength") not in (None, ""):
                    f["Max Length"] = cf.get("maxlength")
                if cf.get("validationregex"):
                    f["Format/Pattern"] = cf.get("validationregex")
                if cf.get("ismandatory") in ("T", "t", "true", True):
                    f["Mandatory"] = "Yes"
                applied = True
        if not applied:
            schema_fields.append({
                "Field ID":       cf.get("scriptid", ""),
                "Full Path":      (cf.get("recordtype") or "") + "." + (cf.get("scriptid") or ""),
                "Field Name":     cf.get("name", cf.get("scriptid", "")),
                "Type":           cf.get("fieldtype", ""),
                "Mandatory":      "Yes" if cf.get("ismandatory") in ("T", "t", "true", True) else "No",
                "Read Only":      "",
                "Min Value":      cf.get("minvalue", ""),
                "Max Value":      cf.get("maxvalue", ""),
                "Min Length":     cf.get("minlength", ""),
                "Max Length":     cf.get("maxlength", ""),
                "Allowed Values": "",
                "Format/Pattern": cf.get("validationregex", ""),
                "Nullable":       "",
            })
    return schema_fields

# ---------- custom field strategies ----------
def custom_fields_for_record(record_item: dict, suiteql_ok=True):
    if not suiteql_ok:
        return []

    name = (record_item.get("name") or record_item.get("id") or "").strip()
    schema_name = record_item.get("id") or record_item.get("name") or ""
    rt_pascal = pascal_case(name)
    candidates = []
    time.sleep(0.06)

    # A: transaction subquery
    if rt_pascal:
        q_a = f"""
            SELECT cf.scriptid, cf.name, cf.fieldtype, cf.ismandatory,
                   cf.minvalue, cf.maxvalue, cf.minlength, cf.maxlength, cf.validationregex, cf.recordtype
            FROM customfield cf
            WHERE cf.recordtype = (SELECT internalid FROM transaction WHERE recordtype = '{rt_pascal}' FETCH FIRST 1 ROWS ONLY)
               OR cf.scriptid LIKE 'custbody_%'
            ORDER BY cf.scriptid
            FETCH FIRST 500 ROWS ONLY
        """
        items = run_suiteql_safe(q_a)
        if items:
            candidates.extend(items)

    # B: exact recordtype
    for candidate_rt in filter(None, [rt_pascal, schema_name, name]):
        q_b = f"""
            SELECT scriptid, name, fieldtype, ismandatory, minvalue, maxvalue, minlength, maxlength, validationregex, recordtype
            FROM customfield
            WHERE recordtype = '{candidate_rt}'
            ORDER BY scriptid
            FETCH FIRST 500 ROWS ONLY
        """
        items = run_suiteql_safe(q_b)
        if items:
            candidates.extend(items)
            break

    # C: LIKE / patterns
    q_c = f"""
        SELECT scriptid, name, fieldtype, ismandatory, minvalue, maxvalue, minlength, maxlength, validationregex, recordtype
        FROM customfield
        WHERE LOWER(recordtype) LIKE '%{name.lower()}%'
           OR LOWER(recordtype) LIKE '%{schema_name.lower()}%'
           OR scriptid LIKE 'custbody_%'
           OR scriptid LIKE 'custcol_%'
           OR scriptid LIKE 'custrecord_%'
        ORDER BY scriptid
        FETCH FIRST 500 ROWS ONLY
    """
    items = run_suiteql_safe(q_c)
    if items:
        candidates.extend(items)

    # D: generic cust* last-resort
    q_d = """
        SELECT scriptid, name, fieldtype, ismandatory, minvalue, maxvalue, minlength, maxlength, validationregex, recordtype
        FROM customfield
        WHERE scriptid LIKE 'custbody_%' OR scriptid LIKE 'custcol_%' OR scriptid LIKE 'custrecord_%'
        ORDER BY scriptid
        FETCH FIRST 500 ROWS ONLY
    """
    items = run_suiteql_safe(q_d)
    if items:
        candidates.extend(items)

    seen = set()
    unique = []
    for r in candidates:
        sid = (r.get("scriptid") or "").strip()
        if not sid or sid in seen:
            continue
        seen.add(sid)
        unique.append(r)
    return unique

# ---------- filtering ----------
validation_cols = ["Min Value", "Max Value", "Min Length", "Max Length", "Allowed Values", "Format/Pattern"]

NOISE_FIELD_IDS = {"totalResults", "count", "offset"}
NOISE_FULL_PATHS = {"links"}

def is_noise_df(df):
    return (
        df["Field ID"].isin(NOISE_FIELD_IDS) |
        df["Full Path"].isin(NOISE_FULL_PATHS)
    )

def has_constraint_df(df):
    return (
        (df["Mandatory"] == "Yes") |
        df[validation_cols].fillna("").astype(str).apply(
            lambda r: any(v.strip() for v in r),
            axis=1,
        )
    )

def clean_mask_df(df):
    """
    Rows that pass ALL of:
      1. Not noise (no pagination fields, no bare 'links')
      2. Either top-level field OR has a real constraint
    """
    not_noise = ~is_noise_df(df)
    is_top_level = ~df["Full Path"].str.contains(r"\.", na=False)
    is_constrained = has_constraint_df(df)
    return not_noise & (is_top_level | is_constrained)

# ---------- zip helper ----------
def build_zip_from_jsonl_files(jsonl_dir, zip_path):
    with zipfile.ZipFile(zip_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for fname in sorted(os.listdir(jsonl_dir)):
            if not fname.endswith(".jsonl"):
                continue
            full_path = os.path.join(jsonl_dir, fname)
            zf.write(full_path, arcname=fname)
    logging.info("Created ZIP: %s", zip_path)

# ---------- main crawl ----------
def crawl(limit=None):
    catalog = fetch_metadata_catalog()
    if not catalog:
        logging.error("No catalog items returned.")
        return

    if limit is not None:
        catalog = catalog[:limit]
        logging.info("Limiting crawl to first %d catalog items", len(catalog))
    else:
        logging.info("Will fetch all %d catalog items", len(catalog))

    suiteql_ok = check_suiteql_available()

    account_cf_map = {}
    if suiteql_ok:
        account_cf_query = """
            SELECT scriptid, name, fieldtype, ismandatory, minvalue, maxvalue,
                   minlength, maxlength, validationregex, recordtype
            FROM customfield
            ORDER BY scriptid
            FETCH FIRST 1000 ROWS ONLY
        """
        account_custom_fields = run_suiteql_safe(account_cf_query)
        save_json(account_custom_fields, "custom_fields.json")
        account_cf_map = {
            (r.get("scriptid") or "").strip(): {k: v for k, v in r.items()}
            for r in account_custom_fields
        }
    else:
        logging.info("Skipping account-wide custom fields fetch (SuiteQL unavailable).")

    # collect per-record rows
    per_record = {}  # record_name -> list of row dicts
    all_rows = []    # flat list with record_name col, for summary JSONL

    for idx, it in enumerate(catalog, start=1):
        record_name = it.get("name") or it.get("id") or f"record_{idx}"
        record_key = safe_name(it.get("id") or record_name or f"record_{idx}")

        try:
            schema = fetch_record_schema(record_name)
            record_cf = custom_fields_for_record(it, suiteql_ok)
            cf_map = (
                {(r.get("scriptid") or "").strip(): {k: v for k, v in r.items()} for r in record_cf}
                if record_cf else account_cf_map
            )

            schema_fields = parse_schema_fields(schema)
            merged = merge_with_custom_fields(schema_fields, cf_map)

            # Apply the same filtering logic that the Excel version used
            df_rec = None
            try:
                import pandas as pd
                df_rec = pd.DataFrame(merged)
                df_rec_filtered = df_rec[clean_mask_df(df_rec)]
                filtered_rows = df_rec_filtered.to_dict(orient="records")
            except Exception:
                # Fallback if pandas is unavailable or dataframe construction fails
                filtered_rows = merged

            per_record[record_name] = filtered_rows

            for f in filtered_rows:
                row = {"record_name": record_name}
                row.update(f)
                all_rows.append(row)

            out_file = os.path.join(JSONL_DIR, f"{record_key}.jsonl")
            save_jsonl(filtered_rows, out_file)

            logging.info("  %s — %d rows", record_name, len(filtered_rows))
            time.sleep(0.12)

        except Exception as e:
            logging.exception("Failed processing %s: %s", record_name, e)

    if not all_rows:
        logging.warning("No fields collected; skipping ZIP output.")
        return

    # Optional combined summary JSONL
    summary_path = os.path.join(JSONL_DIR, "validations_summary.jsonl")
    save_jsonl(all_rows, summary_path)

    # Package all JSONL files into a ZIP
    build_zip_from_jsonl_files(JSONL_DIR, ZIP_PATH)

    logging.info("Crawl finished. Artifacts in %s", ARTIFACT_DIR)
    logging.info("ZIP ready at: %s", ZIP_PATH)

if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--limit", type=int, default=None, help="Limit number of catalog items to crawl")
    args = parser.parse_args()
    crawl(limit=args.limit)