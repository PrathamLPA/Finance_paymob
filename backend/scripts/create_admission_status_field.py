"""Create the lead field "Admission details" that lets Bitrix block Deal Won.

Run ONCE, only after the field has been approved:

    python scripts/create_admission_status_field.py            # shows what it would do
    python scripts/create_admission_status_field.py --create   # creates it

Then, in Bitrix (no REST method exists for this):
  CRM > Leads > open any lead > hover "Admission details" > Settings > Configure >
  tick "Required at stage" and choose "Deal Won" only.
Finally set BITRIX_FIELD_ADMISSION_STATUS=<the printed code> on Railway.

The app fills the field ("Complete - 2 of 2 courses") only when every course on the lead
has its details, and clears it when a course is added or a detail is removed.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")
BASE = os.getenv("BITRIX24_WEBHOOK_URL", "").rstrip("/") + "/"
FIELD_NAME = "ADMISSION_STATUS"  # Bitrix stores it as UF_CRM_ADMISSION_STATUS


def call(method: str, params: dict) -> dict:
    data = httpx.post(BASE + method, json=params, timeout=60).json()
    if "error" in data:
        raise SystemExit(f"{method}: {data.get('error')} {data.get('error_description')}")
    return data


def main() -> None:
    if BASE == "/":
        raise SystemExit("BITRIX24_WEBHOOK_URL is not set")
    code = f"UF_CRM_{FIELD_NAME}"
    existing = call("crm.lead.userfield.list", {"filter": {"FIELD_NAME": code}}).get("result") or []
    if existing:
        print(f"Already there: {code} (id {existing[0].get('ID')}). Nothing to do.")
        return
    if "--create" not in sys.argv:
        print(f"Would create the lead field {code} 'Admission details' (text, read by the app).")
        print("Run again with --create to do it.")
        return
    result = call(
        "crm.lead.userfield.add",
        {
            "fields": {
                "FIELD_NAME": FIELD_NAME,
                "USER_TYPE_ID": "string",
                "XML_ID": "LP_ADMISSION_STATUS",
                "MANDATORY": "N",
                "SHOW_FILTER": "Y",
                "EDIT_IN_LIST": "N",
                "EDIT_FORM_LABEL": {"en": "Admission details"},
                "LIST_COLUMN_LABEL": {"en": "Admission details"},
                "LIST_FILTER_LABEL": {"en": "Admission details"},
                "HELP_MESSAGE": {
                    "en": "Filled automatically when every course has its details "
                    "(Admissions tab). Do not type here."
                },
            }
        },
    )
    print(f"Created {code} (id {result.get('result')}).")
    print(f"Next: make it required at Deal Won in Bitrix, then set BITRIX_FIELD_ADMISSION_STATUS={code}.")


if __name__ == "__main__":
    main()
