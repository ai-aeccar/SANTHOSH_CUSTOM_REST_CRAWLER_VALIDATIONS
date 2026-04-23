"""
NetSuite Vendor Bill Field Validations Extractor
================================================
Fetches all fields from the vendorbill record and displays validation info:
- Field ID, Name, Type
- Is Mandatory
- Min/Max Value (for numeric fields)
- Min/Max Length (for text fields)
- Allowed Values / Enum (for list fields)
- Validation Regex (for custom fields)
- Read Only
- Nullable

Requirements:
    pip install requests requests-oauthlib pandas openpyxl tabulate

Usage:
    Set your NetSuite credentials in the CONFIG section below, then run:
    python netsuite_vendorbill_validations.py
"""
import os
import json
import sys
import requests
from requests_oauthlib import OAuth1
from tabulate import tabulate

# ─────────────────────────────────────────────
# CONFIG — Fill in your NetSuite credentials
# ─────────────────────────────────────────────
ACCOUNT_ID       = "TD3028703"          # e.g. "1234567"
CONSUMER_KEY     = "YOUR_CONSUMER_KEY"
CONSUMER_SECRET  = "YOUR_CONSUMER_SECRET"
TOKEN_ID         = "YOUR_TOKEN_ID"
TOKEN_SECRET     = "YOUR_TOKEN_SECRET"

ACCOUNT_ID = os.getenv("NETSUITE_ACCOUNT_ID")
CONSUMER_KEY = os.getenv("NETSUITE_CONSUMER_KEY")
CONSUMER_SECRET = os.getenv("NETSUITE_CONSUMER_SECRET")
TOKEN_ID = os.getenv("NETSUITE_TOKEN_ID")
TOKEN_SECRET = os.getenv("NETSUITE_TOKEN_SECRET")

BASE_URL = f"https://{ACCOUNT_ID.lower()}.suitetalk.api.netsuite.com"
# ─────────────────────────────────────────────


def get_oauth():
    return OAuth1(
        client_key=CONSUMER_KEY,
        client_secret=CONSUMER_SECRET,
        resource_owner_key=TOKEN_ID,
        resource_owner_secret=TOKEN_SECRET,
        signature_method="HMAC-SHA256",
        realm=ACCOUNT_ID.upper(),
    )


def fetch_vendorbill_schema():
    """Fetch the JSON Schema metadata for the vendorbill record."""
    url = f"{BASE_URL}/services/rest/record/v1/metadata-catalog/vendorbill"
    headers = {"Accept": "application/schema+json"}
    response = requests.get(url, auth=get_oauth(), headers=headers)
    response.raise_for_status()
    return response.json()


def fetch_custom_field_validations():
    """Query SuiteQL for custom field validations on vendorbill."""
    url = f"{BASE_URL}/services/rest/query/v1/suiteql"
    headers = {"Prefer": "transient", "Content-Type": "application/json"}
    query = """
        SELECT 
            cf.ScriptID         AS field_id,
            cf.Name             AS field_name,
            cf.FieldType        AS field_type,
            cf.IsMandatory      AS is_mandatory,
            cf.MinValue         AS min_value,
            cf.MaxValue         AS max_value,
            cf.MinLength        AS min_length,
            cf.MaxLength        AS max_length,
            cf.ValidationRegex  AS validation_regex,
            cf.DefaultValue     AS default_value
        FROM CustomField cf
        WHERE cf.RecordType = 
              (SELECT InternalID FROM Transaction WHERE RecordType = 'VendorBill' LIMIT 1)
           OR cf.ScriptID LIKE 'custbody_%'
        ORDER BY cf.ScriptID
    """
    body = {"q": query}
    response = requests.post(url, auth=get_oauth(), headers=headers, json=body)
    if response.status_code != 200:
        print(f"  [Warning] SuiteQL query failed: {response.status_code} — {response.text}")
        return []
    data = response.json()
    return data.get("items", [])


def fetch_all_custom_field_validations():
    """Query SuiteQL for custom field validations on vendorbill."""
    url = f"{BASE_URL}/services/rest/query/v1/suiteql"
    headers = {"Prefer": "transient", "Content-Type": "application/json"}
    query = """
        SELECT 
            cf.ScriptID         AS field_id,
            cf.Name             AS field_name,
            cf.FieldType        AS field_type,
            cf.IsMandatory      AS is_mandatory,
            cf.MinValue         AS min_value,
            cf.MaxValue         AS max_value,
            cf.MinLength        AS min_length,
            cf.MaxLength        AS max_length,
            cf.ValidationRegex  AS validation_regex,
            cf.DefaultValue     AS default_value
        FROM CustomField cf
        WHERE cf.RecordType = 
              (SELECT InternalID FROM Transaction WHERE RecordType = 'VendorBill' LIMIT 1)
           OR cf.ScriptID LIKE 'custbody_%'
        ORDER BY cf.ScriptID
    """
    body = {"q": query}
    response = requests.post(url, auth=get_oauth(), headers=headers, json=body)
    if response.status_code != 200:
        print(f"  [Warning] SuiteQL query failed: {response.status_code} — {response.text}")
        return []
    data = response.json()
    return data.get("items", [])


def parse_schema_fields(schema: dict) -> list:
    """Extract field validation info from JSON Schema."""
    fields = []
    properties = schema.get("properties", {})
    required_fields = set(schema.get("required", []))

    for field_id, field_def in properties.items():
        field_type = field_def.get("type", "")
        if isinstance(field_type, list):
            field_type = ", ".join(t for t in field_type if t != "null")

        # Handle $ref (subrecord references)
        if "$ref" in field_def or field_def.get("type") == "object":
            field_type = "object/reference"

        nullable = field_def.get("nullable", True)
        is_mandatory = field_id in required_fields or not nullable

        row = {
            "Field ID":        field_id,
            "Field Name":      field_def.get("title", field_id),
            "Type":            field_type or field_def.get("format", ""),
            "Mandatory":       "Yes" if is_mandatory else "No",
            "Read Only":       "Yes" if field_def.get("readOnly") else "No",
            "Min Value":       field_def.get("minimum", ""),
            "Max Value":       field_def.get("maximum", ""),
            "Min Length":      field_def.get("minLength", ""),
            "Max Length":      field_def.get("maxLength", ""),
            "Allowed Values":  ", ".join(str(v) for v in field_def.get("enum", [])) if "enum" in field_def else "",
            "Format/Pattern":  field_def.get("pattern", field_def.get("format", "")),
            "Nullable":        "Yes" if field_def.get("nullable", True) else "No",
        }
        fields.append(row)

    return sorted(fields, key=lambda x: x["Field ID"])


def merge_with_custom_fields(schema_fields: list, custom_fields: list) -> list:
    """Overlay custom field SuiteQL data onto schema fields where available."""
    custom_map = {cf["field_id"]: cf for cf in custom_fields}

    for field in schema_fields:
        fid = field["Field ID"]
        if fid in custom_map:
            cf = custom_map[fid]
            # Override with SuiteQL data where schema may be incomplete
            if cf.get("min_value"):  field["Min Value"]  = cf["min_value"]
            if cf.get("max_value"):  field["Max Value"]  = cf["max_value"]
            if cf.get("min_length"): field["Min Length"] = cf["min_length"]
            if cf.get("max_length"): field["Max Length"] = cf["max_length"]
            if cf.get("validation_regex"): field["Format/Pattern"] = cf["validation_regex"]
            if cf.get("is_mandatory") == "T": field["Mandatory"] = "Yes"

    # Append any custom fields not already in schema
    schema_ids = {f["Field ID"] for f in schema_fields}
    for cf in custom_fields:
        if cf["field_id"] not in schema_ids:
            schema_fields.append({
                "Field ID":       cf["field_id"],
                "Field Name":     cf["field_name"],
                "Type":           cf["field_type"],
                "Mandatory":      "Yes" if cf.get("is_mandatory") == "T" else "No",
                "Read Only":      "",
                "Min Value":      cf.get("min_value", ""),
                "Max Value":      cf.get("max_value", ""),
                "Min Length":     cf.get("min_length", ""),
                "Max Length":     cf.get("max_length", ""),
                "Allowed Values": "",
                "Format/Pattern": cf.get("validation_regex", ""),
                "Nullable":       "",
            })

    return schema_fields


def save_to_excel(fields: list, filename: str = "vendorbill_field_validations.xlsx"):
    """Save the results to an Excel file."""
    try:
        import pandas as pd
        df = pd.DataFrame(fields)
        df.to_excel(filename, index=False)
        print(f"\n✅ Saved to: {filename}")
    except ImportError:
        print("\n[Info] pandas/openpyxl not installed — skipping Excel export.")


def print_table(fields: list):
    """Print fields as a formatted table."""
    # Only show rows where there's something interesting in validation columns
    headers = list(fields[0].keys()) if fields else []
    rows = [list(f.values()) for f in fields]
    print(tabulate(rows, headers=headers, tablefmt="grid", maxcolwidths=30))
    print(f"\nTotal fields: {len(fields)}")


def main():
    print("=" * 70)
    print("  NetSuite — Vendor Bill Field Validations")
    print("=" * 70)

    # 1. Fetch JSON Schema (standard + custom field types/lengths)
    print("\n[1/3] Fetching vendorbill JSON Schema from REST metadata catalog...")
    try:
        schema = fetch_vendorbill_schema()
        schema_fields = parse_schema_fields(schema)
        print(f"      → {len(schema_fields)} fields found in schema")
    except Exception as e:
        print(f"      ✗ Error: {e}")
        print("      Make sure your OAuth credentials are correct.")
        sys.exit(1)

    # 2. Fetch custom field validations via SuiteQL
    print("\n[2/3] Fetching custom field validation details via SuiteQL...")
    try:
        custom_fields = fetch_all_custom_field_validations()
        print(f"      → {len(custom_fields)} custom fields found")
    except Exception as e:
        print(f"      [Warning] SuiteQL failed: {e}")
        custom_fields = []

    # 3. Merge and display
    print("\n[3/3] Merging and displaying results...\n")
    all_fields = merge_with_custom_fields(schema_fields, custom_fields)

    # Print summary of fields WITH validations
    fields_with_validations = [
        f for f in all_fields
        if any(f[k] for k in ["Min Value", "Max Value", "Min Length", "Max Length",
                               "Allowed Values", "Format/Pattern"])
        or f["Mandatory"] == "Yes"
    ]

    print(f"\n{'='*70}")
    print(f"  Fields WITH Validations ({len(fields_with_validations)} of {len(all_fields)} total)")
    print(f"{'='*70}\n")
    print_table(fields_with_validations)

    print(f"\n{'='*70}")
    print(f"  ALL Fields ({len(all_fields)} total)")
    print(f"{'='*70}\n")
    print_table(all_fields)

    # Save to Excel
    save_to_excel(all_fields, "vendorbill_all_field_validations.xlsx")


if __name__ == "__main__":
    main()
