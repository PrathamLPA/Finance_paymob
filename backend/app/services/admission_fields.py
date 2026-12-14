"""The admission details an agent fills for every course on a lead.

These are the fields agents already fill on the lead at Deal Won (all 12 are filled on
every recent Deal Won lead). Each one names the lead field and the deal field it lands
in, so the values can be written onto the lead before Deal Won and onto each B2C Ops
card. The mapping was checked on live Sales deals: each lead field lands in exactly one
deal field.

The form is drawn from this list, so adding a field here is all it takes to show it.
Choice values are stored as their labels ("Online"), never as Bitrix option IDs,
because the lead and the deal use different IDs for the same choice.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any


@dataclass(frozen=True)
class AdmissionField:
    key: str
    label: str
    # date | text | select | money
    kind: str
    lead_code: str
    deal_code: str
    options: tuple[str, ...] = field(default_factory=tuple)
    required: bool = True
    placeholder: str = ""
    # Text fields with a free format on the lead (a date kept as text, for example).
    lead_text_date: bool = False

    def as_dict(self) -> dict[str, Any]:
        return {
            "key": self.key,
            "label": self.label,
            "kind": self.kind,
            "options": list(self.options),
            "required": self.required,
            "placeholder": self.placeholder,
        }


YES_NO = ("Yes", "No")

FIELDS: tuple[AdmissionField, ...] = (
    AdmissionField(
        "training_start_date", "Training start date", "date",
        lead_code="UF_CRM_1771401869239", deal_code="UF_CRM_1724931489",
        lead_text_date=True,
    ),
    AdmissionField(
        "mode_of_training", "Mode of training", "select",
        lead_code="UF_CRM_1771499914629", deal_code="UF_CRM_6996F9CA2369A",
        options=("Offline", "Online", "Hybrid"),
    ),
    AdmissionField(
        "course_package", "Course package", "select",
        lead_code="UF_CRM_1797226037661", deal_code="UF_CRM_6B1FB27C1FA7A",
        options=("Self Paced Package", "Standard Package", "Premium Package"),
        required=False,
    ),
    AdmissionField(
        "batch_type", "Batch type", "select",
        lead_code="UF_CRM_1772455024093", deal_code="UF_CRM_69A5880225A00",
        options=("Public Batch", "Private Batch"),
    ),
    AdmissionField(
        "course_duration", "Course duration", "text",
        lead_code="UF_CRM_1771238558828", deal_code="UF_CRM_6992F5AE7DBBD",
        placeholder="e.g. 24 Hours",
    ),
    AdmissionField(
        "class_timing", "Class timing", "text",
        lead_code="UF_CRM_1771238691110", deal_code="UF_CRM_6992F5B7D10ED",
        placeholder="e.g. 10:00 AM - 02:00 PM",
    ),
    AdmissionField(
        "enrollment_date", "Date of enrollment", "date",
        lead_code="UF_CRM_1771503410009", deal_code="UF_CRM_699706DDD23F9",
    ),
    AdmissionField(
        "schedule_finalized", "Is the schedule finalized?", "select",
        lead_code="UF_CRM_1771500430277", deal_code="UF_CRM_6996F9D3B4024",
        options=YES_NO,
    ),
    AdmissionField(
        "trainer_profile_shared", "Is a trainer profile shared?", "select",
        lead_code="UF_CRM_1771501047627", deal_code="UF_CRM_6996F9DD75A95",
        options=YES_NO,
    ),
    AdmissionField(
        "certificates_promised", "Certificates promised", "text",
        lead_code="UF_CRM_1771240323579", deal_code="UF_CRM_699304D4C53F6",
        placeholder="e.g. LP & KHDA",
    ),
    AdmissionField(
        "training_cost", "Training cost (AED)", "money",
        lead_code="UF_CRM_1793426033300", deal_code="UF_CRM_6B056E34544CA",
    ),
    AdmissionField(
        "exam_voucher_cost", "Exam voucher cost (AED)", "money",
        lead_code="UF_CRM_1793426068518", deal_code="UF_CRM_6B056E3A92DC1",
        required=False,
    ),
    AdmissionField(
        "exam_kit_cost", "Exam kit / study material cost (AED)", "money",
        lead_code="UF_CRM_1793426151816", deal_code="UF_CRM_6B056E4E8844E",
        required=False,
    ),
)

BY_KEY: dict[str, AdmissionField] = {f.key: f for f in FIELDS}

MAX_TEXT = 255


def definitions() -> list[dict[str, Any]]:
    return [f.as_dict() for f in FIELDS]


def clean_values(raw: dict[str, Any]) -> tuple[dict[str, str], dict[str, str]]:
    """Validate one course's values. Returns (values, errors), both keyed by field key.

    Blank values are allowed (the agent may save part of a course); `missing` decides
    whether the course is complete.
    """
    values: dict[str, str] = {}
    errors: dict[str, str] = {}
    for key, value in (raw or {}).items():
        spec = BY_KEY.get(str(key))
        if spec is None:
            continue
        text = "" if value is None else str(value).strip()
        if not text:
            continue
        if spec.kind == "date":
            try:
                text = date.fromisoformat(text[:10]).isoformat()
            except ValueError:
                errors[spec.key] = "Pick a date"
                continue
        elif spec.kind == "select":
            match = next((o for o in spec.options if o.lower() == text.lower()), None)
            if match is None:
                errors[spec.key] = "Pick one of the options"
                continue
            text = match
        elif spec.kind == "money":
            try:
                amount = Decimal(text.replace(",", ""))
            except InvalidOperation:
                errors[spec.key] = "Enter an amount"
                continue
            if amount < 0 or amount > Decimal("10000000"):
                errors[spec.key] = "Enter an amount"
                continue
            text = format(amount.quantize(Decimal("0.01")), "f")
            if text.endswith(".00"):
                text = text[:-3]
        else:
            text = text[:MAX_TEXT]
        values[spec.key] = text
    return values, errors


def missing(values: dict[str, Any]) -> list[str]:
    """Labels of the required fields that are still empty."""
    return [f.label for f in FIELDS if f.required and not str(values.get(f.key) or "").strip()]


def _display_date(iso: str) -> str:
    try:
        return date.fromisoformat(iso).strftime("%d-%b-%Y")
    except ValueError:
        return iso


def to_bitrix_fields(
    values: dict[str, Any],
    *,
    entity: str,
    enum_ids: dict[str, dict[str, str]],
    currency: str = "AED",
) -> dict[str, Any]:
    """Bitrix field codes and values for one course, for the lead or a deal.

    `enum_ids` is {field_code: {label_lower: option_id}} for that entity; a choice whose
    label is not found is left out rather than guessed.
    """
    out: dict[str, Any] = {}
    for spec in FIELDS:
        value = str(values.get(spec.key) or "").strip()
        if not value:
            continue
        code = spec.lead_code if entity == "lead" else spec.deal_code
        if spec.kind == "select":
            option = (enum_ids.get(code) or {}).get(value.lower())
            if option:
                out[code] = option
        elif spec.kind == "money":
            out[code] = f"{value}|{currency or 'AED'}"
        elif spec.kind == "date":
            # Both sides keep the start date as text; show it the way agents write it.
            out[code] = _display_date(value) if spec.lead_text_date else value
        else:
            out[code] = value
    return out


def merge_for_lead(courses: list[tuple[str, dict[str, Any]]]) -> dict[str, Any]:
    """One set of values for the lead's single Deal Won fields.

    With one course these are that course's values. With several, choices and dates come
    from the first course and text fields list every course ("ACCA: 24 Hours | CMA: ...").
    The full per-course detail goes onto each course's own Ops card.
    """
    if not courses:
        return {}
    if len(courses) == 1:
        return dict(courses[0][1])
    merged = dict(courses[0][1])
    for spec in FIELDS:
        if spec.kind != "text":
            continue
        parts = [
            f"{name}: {vals.get(spec.key)}"
            for name, vals in courses
            if str(vals.get(spec.key) or "").strip()
        ]
        if parts:
            merged[spec.key] = " | ".join(parts)[:MAX_TEXT]
    return merged
