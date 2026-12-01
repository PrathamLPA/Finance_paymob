"""Create the two Bitrix fields that "one card per course" needs. Run once, after approval:

    python scripts/create_course_card_fields.py            # shows what it would do
    python scripts/create_course_card_fields.py --create   # creates them
    python scripts/create_course_card_fields.py --create --only LP_CARD_KEY,LP_CARDS_BY_APP

The fields are made hidden: not in list columns, not in the filter, not editable in the
list. The robots can still use them in their conditions.

  * Deal field "Finance app card key" (UF_CRM_LP_CARD_KEY): the app writes a key like
    LP-606210-sales-1 on every card it makes. It finds a card again after a restart, and
    the Bitrix robots that copy deals get the condition "this field is empty".
  * Lead field "Cards made by Finance app" (UF_CRM_LP_CARDS_BY_APP): the app writes "Yes"
    before the lead moves to Deal Won. The lead robots that convert or create deals get the
    condition "this field is empty".

  * Lead field "Cross-sell of lead" (UF_CRM_LP_CROSSSELL_KEY): the key of each Cross-sell
    lead the app splits from a paid lead (LP-<parent>-xs-<n>). bitrix-cleanup can skip
    leads that have it.

Then set on Railway:
    BITRIX_FIELD_DEAL_CARD_KEY=UF_CRM_LP_CARD_KEY
    BITRIX_FIELD_LEAD_CARDS_BY_APP=UF_CRM_LP_CARDS_BY_APP
    BITRIX_FIELD_LEAD_CROSSSELL_KEY=UF_CRM_LP_CROSSSELL_KEY
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import httpx
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parents[2] / ".env")
BASE = os.getenv("BITRIX24_WEBHOOK_URL", "").rstrip("/") + "/"

FIELDS = (
    ("crm.deal.userfield", "LP_CARD_KEY", "Finance app card key",
     "Set by the Finance app on cards it made itself. Do not edit."),
    ("crm.lead.userfield", "LP_CARDS_BY_APP", "Cards made by Finance app",
     "Yes = the Finance app made this lead's cards (one per course). Do not edit."),
    ("crm.lead.userfield", "LP_CROSSSELL_KEY", "Cross-sell of lead",
     "Set by the Finance app on a Cross-sell lead it split from a paid lead. Do not edit."),
)


def call(method: str, params: dict) -> dict:
    data = httpx.post(BASE + method, json=params, timeout=60).json()
    if "error" in data:
        raise SystemExit(f"{method}: {data.get('error')} {data.get('error_description')}")
    return data


def main() -> None:
    if BASE == "/":
        raise SystemExit("BITRIX24_WEBHOOK_URL is not set")
    create = "--create" in sys.argv
    only: set[str] = set()
    if "--only" in sys.argv:
        only = {n.strip() for n in sys.argv[sys.argv.index("--only") + 1].split(",") if n.strip()}
    for prefix, name, label, help_text in FIELDS:
        if only and name not in only:
            continue
        code = f"UF_CRM_{name}"
        existing = call(f"{prefix}.list", {"filter": {"FIELD_NAME": code}}).get("result") or []
        if existing:
            print(f"Already there: {code}")
            continue
        if not create:
            print(f"Would create {code} '{label}' ({prefix.split('.')[1]}, text).")
            continue
        result = call(
            f"{prefix}.add",
            {
                "fields": {
                    "FIELD_NAME": name,
                    "USER_TYPE_ID": "string",
                    "XML_ID": f"LP_{name}",
                    "MANDATORY": "N",
                    # Hidden: the app and the robots use it, people do not need to see it.
                    "SHOW_FILTER": "N",
                    "SHOW_IN_LIST": "N",
                    "EDIT_IN_LIST": "N",
                    "IS_SEARCHABLE": "N",
                    "EDIT_FORM_LABEL": {"en": label},
                    "LIST_COLUMN_LABEL": {"en": label},
                    "LIST_FILTER_LABEL": {"en": label},
                    "HELP_MESSAGE": {"en": help_text},
                }
            },
        )
        print(f"Created {code} (id {result.get('result')}).")
    if not create:
        print("Run again with --create to make them.")


if __name__ == "__main__":
    main()
