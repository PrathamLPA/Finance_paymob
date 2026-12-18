"""Bitrix24 integration — real stub and mock implementation."""

from __future__ import annotations

import logging
import re
import time
from decimal import Decimal
from typing import Any

import httpx

from app.integrations.http_pool import STALE_CONNECTION_ERRORS, shared_client

from app.config import Settings, get_settings
from app.integrations.base import InvoiceReference, PaymentSummary

logger = logging.getLogger(__name__)

# Scopes an inbound webhook needs, per feature, for the error hints below.
SCOPE_HINTS = {
    "catalog.": "catalog",
    "im.": "im",
    "mail.": "mail",
    "user.": "user",
    "crm.": "crm",
}


def _csv_tokens(raw: str) -> set[str]:
    return {part.strip().casefold() for part in (raw or "").split(",") if part.strip()}


def resolve_catalog_min_price_type_id(
    price_types: list[dict[str, Any]],
    *,
    xml_ids: str,
    names: str,
) -> int | None:
    """Pick the catalogGroupId for MIN_PRICE (not retail/BASE)."""
    want_xml = _csv_tokens(xml_ids)
    want_names = _csv_tokens(names)
    for item in price_types:
        if not isinstance(item, dict):
            continue
        xml_id = str(item.get("xmlId") or item.get("XML_ID") or "").strip().casefold()
        name = str(item.get("name") or item.get("NAME") or "").strip().casefold()
        try:
            type_id = int(item.get("id") or item.get("ID") or 0)
        except (TypeError, ValueError):
            type_id = 0
        if type_id <= 0:
            continue
        if xml_id and xml_id in want_xml:
            return type_id
        if name and name in want_names:
            return type_id
    return None


def price_amount_for_catalog_group(
    prices: list[dict[str, Any]],
    catalog_group_id: int,
) -> Decimal | None:
    """Return the price for a specific catalog price type id."""
    amounts: list[Decimal] = []
    for item in prices:
        if not isinstance(item, dict):
            continue
        try:
            group_id = int(
                item.get("catalogGroupId")
                or item.get("CATALOG_GROUP_ID")
                or 0
            )
        except (TypeError, ValueError):
            group_id = 0
        if group_id != catalog_group_id:
            continue
        raw = item.get("price") if "price" in item else item.get("PRICE")
        if raw is None or not str(raw).strip():
            continue
        amounts.append(Decimal(str(raw).replace(",", "").strip()))
    if not amounts:
        return None
    return min(amounts)


def _is_blank(value: Any) -> bool:
    return value in (None, "", [], {}, 0, "0")


def _parse_positive_int(raw: Any) -> int:
    if raw in (None, "", [], {}, 0, "0"):
        return 0
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 0
    return value if value > 0 else 0


def lead_id_from_deal_fields(deal: dict[str, Any]) -> int:
    """Extract origin lead id from a Bitrix deal (native + common custom fields)."""
    for key in (
        "LEAD_ID",
        "leadId",
        "PARENT_ID_1",
        "UF_CRM_LEAD_ID",
        "UF_CRM_LEAD",
    ):
        lead_id = _parse_positive_int(deal.get(key))
        if lead_id:
            return lead_id
    return 0


def original_deal_id_from_deal_fields(
    deal: dict[str, Any], field_name: str | None = None
) -> int:
    """Finance copy → Sales deal id (UF Original Deal ID), plus common aliases."""
    keys: list[str] = []
    if field_name and str(field_name).strip():
        keys.append(str(field_name).strip())
    keys.extend(
        (
            "UF_CRM_64461C4D5CF41",
            "ORIGINAL_DEAL_ID",
            "UF_CRM_ORIGINAL_DEAL_ID",
        )
    )
    for key in keys:
        deal_id = _parse_positive_int(deal.get(key))
        if deal_id:
            return deal_id
    return 0


def _as_bitrix_date(value: Any) -> str | None:
    if _is_blank(value):
        return None
    text = str(value).strip()
    if not text:
        return None
    return text[:10]


def _as_bitrix_money(value: Any, currency: str = "AED") -> str | None:
    if _is_blank(value):
        return None
    text = str(value).strip()
    if not text:
        return None
    if "|" in text:
        return text
    try:
        amount = Decimal(text.replace(",", "").replace("AED", "").strip())
    except Exception:
        return text
    return f"{amount.quantize(Decimal('0.01'))}|{(currency or 'AED').strip() or 'AED'}"


def build_complete_lead_autofill_fields(
    settings: Settings, lead: dict[str, Any], context: dict[str, Any]
) -> dict[str, Any]:
    """Populate Learners Point 'Complete lead' form fields before CONVERTED conversion.

    Only fills empty fields — never overwrites values already set on the lead.
    Prefer values already on the lead card / payment section; fall back to payment context.
    """
    from datetime import date

    fields: dict[str, Any] = {}
    currency = str(context.get("currency") or lead.get("CURRENCY_ID") or "AED")

    def set_if_empty(code: str | None, value: Any) -> None:
        if not code or _is_blank(value):
            return
        if not _is_blank(lead.get(code)):
            return
        fields[code] = value

    # --- Paid / total ---
    paid = (
        context.get("amount_paid")
        or context.get("payment_amount")
        or context.get("total_amount")
        or lead.get("OPPORTUNITY")
    )
    set_if_empty(
        settings.bitrix_field_complete_paid_amount,
        str(paid).split("|")[0].strip() if paid not in (None, "") else None,
    )
    total = (
        context.get("total_amount")
        or lead.get("OPPORTUNITY")
        or context.get("product_total")
    )
    try:
        paid_decimal = Decimal(str(paid).split("|")[0].replace(",", "").strip())
        total_decimal = Decimal(str(total).split("|")[0].replace(",", "").strip())
    except (ArithmeticError, ValueError):
        paid_decimal = None
        total_decimal = None

    paid_status_enum: str | None = None
    if paid_decimal is not None and paid_decimal > 0:
        paid_status_enum = (
            settings.bitrix_complete_paid_status_fully_paid_enum
            if total_decimal is not None
            and total_decimal > 0
            and paid_decimal >= total_decimal
            else settings.bitrix_complete_paid_status_partially_paid_enum
        )
    set_if_empty(settings.bitrix_field_complete_paid_status, paid_status_enum)

    # Lead Payment Section "Total Amount_" (UF_CRM_1684374599490) + legacy deal total UF if empty
    set_if_empty(
        settings.bitrix_field_lead_total_amount, _as_bitrix_money(total, currency)
    )
    set_if_empty(settings.bitrix_field_total_amount, _as_bitrix_money(total, currency))
    if _is_blank(lead.get("OPPORTUNITY")) and not _is_blank(total):
        try:
            fields["OPPORTUNITY"] = str(
                Decimal(str(total).split("|")[0].replace(",", "").strip())
            )
        except Exception:
            fields["OPPORTUNITY"] = str(total).split("|")[0]

    # Dedicated comment UF on Complete-lead form (in addition to standard COMMENTS)
    set_if_empty(
        settings.bitrix_field_complete_comment_uf,
        context.get("comment")
        or (
            "Auto-completed on first payment via Finance Paymob."
            + (
                f" Course: {context.get('course_title')}"
                if context.get("course_title")
                else ""
            )
        ),
    )

    # Training / ops fields — keep lead values; placeholder only for configured string UFs.
    set_if_empty(
        settings.bitrix_field_training_start_date,
        _as_bitrix_date(context.get("training_start_date")),
    )
    set_if_empty(
        settings.bitrix_field_training_mode,
        context.get("training_mode_enum") or settings.bitrix_complete_training_mode_enum,
    )
    set_if_empty(
        settings.bitrix_field_industry_domain,
        context.get("industry_domain_enum")
        or settings.bitrix_complete_industry_domain_enum,
    )
    set_if_empty(
        settings.bitrix_field_department_training,
        context.get("department_enum") or settings.bitrix_complete_department_enum,
    )
    set_if_empty(
        settings.bitrix_field_mode_of_training,
        context.get("mode_of_training_enum")
        or settings.bitrix_complete_mode_of_training_enum,
    )
    # String ops fields — lead value wins; else context; else placeholder list below.
    for code, value in (
        (settings.bitrix_field_company_website, context.get("company_website")),
        (settings.bitrix_field_designation, context.get("designation")),
        (settings.bitrix_field_course_duration, context.get("course_duration")),
        (settings.bitrix_field_class_timing, context.get("class_timing")),
        (settings.bitrix_field_study_materials, context.get("study_materials")),
        (
            settings.bitrix_field_certificates_promised,
            context.get("certificates_promised"),
        ),
    ):
        set_if_empty(code, value)

    # --- Student / enrollment / Complete-lead enums ---
    name = context.get("customer_name")
    if _is_blank(name):
        name_parts = [lead.get("NAME"), lead.get("LAST_NAME")]
        joined = " ".join(str(p).strip() for p in name_parts if p and str(p).strip())
        name = joined or lead.get("TITLE")
    set_if_empty(settings.bitrix_field_complete_student_name, name)
    student_email = context.get("student_email") or context.get("customer_email")
    student_phone = context.get("student_phone") or context.get("customer_phone")
    set_if_empty(settings.bitrix_field_student_mail, student_email)
    set_if_empty(settings.bitrix_field_student_contact, student_phone)
    set_if_empty(
        settings.bitrix_field_complete_enrollment_date, date.today().isoformat()
    )
    set_if_empty(
        settings.bitrix_field_complete_schedule_finalized,
        settings.bitrix_complete_schedule_finalized_enum,
    )
    set_if_empty(
        settings.bitrix_field_complete_trainer_shared,
        settings.bitrix_complete_trainer_shared_enum,
    )
    set_if_empty(
        settings.bitrix_field_complete_student_type,
        settings.bitrix_complete_student_type_enum,
    )
    set_if_empty(
        settings.bitrix_field_complete_batch_type,
        settings.bitrix_complete_batch_type_enum,
    )
    set_if_empty(
        settings.bitrix_field_complete_ops_notes,
        "Auto-filled on first successful payment by Finance Paymob (Complete lead).",
    )
    set_if_empty(
        settings.bitrix_field_complete_credit_card, context.get("credit_card_no")
    )
    set_if_empty(settings.bitrix_field_complete_tenure, context.get("tenure_period"))

    # --- Comments (required on Complete lead at Learners Point) ---
    if _is_blank(lead.get("COMMENTS")):
        course = context.get("course_title") or context.get("product_names") or ""
        comment = context.get("comment") or (
            f"Auto-completed on first payment via Finance Paymob."
            + (f" Course: {course}" if course else "")
        )
        fields["COMMENTS"] = comment

    # --- Payment section: keep lead-card values; fill empties from context ---
    set_if_empty(
        settings.bitrix_field_installment_1,
        _as_bitrix_money(
            context.get("installment_1_amount") or context.get("amount_paid") or paid,
            currency,
        ),
    )
    set_if_empty(
        settings.bitrix_field_installment_2,
        _as_bitrix_money(context.get("installment_2_amount"), currency),
    )
    set_if_empty(
        settings.bitrix_field_installment_3,
        _as_bitrix_money(context.get("installment_3_amount"), currency),
    )
    set_if_empty(
        settings.bitrix_field_installment_4,
        _as_bitrix_money(context.get("installment_4_amount"), currency),
    )
    set_if_empty(
        settings.bitrix_field_installment_1_date,
        _as_bitrix_date(context.get("installment_1_date")) or date.today().isoformat(),
    )
    # When payment stamped a paid date into context, always write it (overwrite planned date).
    paid_i1 = _as_bitrix_date(context.get("installment_1_date"))
    if paid_i1 and settings.bitrix_field_installment_1_date:
        fields[settings.bitrix_field_installment_1_date] = paid_i1
    set_if_empty(
        settings.bitrix_field_payment_1_mode,
        context.get("payment_1_mode_enum") or context.get("payment_mode_enum"),
    )

    # Number of installments — keep lead value; else from context enum id.
    set_if_empty(
        settings.bitrix_field_installment_count,
        context.get("installment_count_enum"),
    )

    # TEMP: 2nd payment due date remapped to Installment 3 Due Date UF.
    i2_field = settings.bitrix_field_installment_2_due_date
    legacy = settings.bitrix_field_installment_2_due_date_legacy
    if i2_field and legacy and i2_field != legacy:
        legacy_val = lead.get(legacy)
        if not _is_blank(legacy_val) and _is_blank(lead.get(i2_field)):
            fields[i2_field] = _as_bitrix_date(legacy_val)
    if i2_field and _is_blank(lead.get(i2_field)) and i2_field not in fields:
        due = context.get("installment_2_due_date") or context.get("second_payment_due_date")
        set_if_empty(i2_field, _as_bitrix_date(due))

    set_if_empty(
        settings.bitrix_field_installment_3_due_date,
        _as_bitrix_date(context.get("installment_3_due_date")),
    )
    set_if_empty(
        settings.bitrix_field_installment_4_due_date,
        _as_bitrix_date(context.get("installment_4_due_date")),
    )

    # Extra required Complete-lead string UFs (Designation, Course Duration, etc.)
    # when empty: use lead value under same code (already checked) or placeholder.
    placeholder = (settings.bitrix_complete_required_placeholder or "").strip()
    extra = (settings.bitrix_complete_required_string_fields or "").strip()
    if placeholder and extra:
        for code in [c.strip() for c in extra.split(",") if c.strip()]:
            set_if_empty(code, placeholder)

    return {k: v for k, v in fields.items() if v is not None}


# Catalog enrichment keys stamped onto deal/lead product rows before bundling.
CATALOG_PRODUCT_KIND_KEY = "_catalog_product_kind"
CATALOG_ASSOCIATED_IDS_KEY = "_catalog_associated_ids"

_ADDON_LIST_CACHE: tuple[float, list[dict[str, Any]]] | None = None
_ADDON_LIST_TTL = 600

PRODUCT_KIND_COURSE = "course"
PRODUCT_KIND_LAB = "lab"
PRODUCT_KIND_STUDY = "study_material"
PRODUCT_KIND_UNSET = "unset"


def _product_row_id(row: dict[str, Any]) -> int | None:
    raw = row.get("productId") if "productId" in row else row.get("PRODUCT_ID")
    if raw in (None, "", 0, "0"):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def parse_product_type_enum_id(raw: Any) -> str | None:
    """Extract Product Type list enum id (e.g. 494/496/498) from crm.product field."""
    if raw in (None, "", [], {}):
        return None
    if isinstance(raw, dict):
        for key in ("value", "VALUE", "id", "ID"):
            if raw.get(key) not in (None, ""):
                return str(raw.get(key)).strip() or None
        return None
    if isinstance(raw, (list, tuple)):
        for item in raw:
            parsed = parse_product_type_enum_id(item)
            if parsed:
                return parsed
        return None
    return str(raw).strip() or None


def hawkeye_label(settings: Settings, raw: Any) -> str | None:
    """Hawkeye / Non Hawkeye from the catalog list value (its enum id, or already the text)."""
    labels: dict[str, str] = {}
    for pair in str(settings.bitrix_product_hawkeye_labels or "").split(","):
        key, _, text = pair.partition(":")
        if key.strip() and text.strip():
            labels[key.strip()] = text.strip()
    if isinstance(raw, dict):
        raw = raw.get("valueEnumId") or raw.get("value") or raw.get("VALUE") or raw.get("id")
    value = parse_product_type_enum_id(raw)
    if value is None:
        return None
    if value in labels:
        return labels[value]
    return next((text for text in labels.values() if text.lower() == value.lower()), None)


def parse_associated_product_ids(raw: Any) -> list[int]:
    """Extract Associated course product ids from PROPERTY_414 (element / multi)."""
    if raw in (None, "", [], {}):
        return []
    out: list[int] = []

    def add(value: Any) -> None:
        if value in (None, "", [], {}):
            return
        if isinstance(value, dict):
            for key in ("value", "VALUE", "id", "ID", "PRODUCT_ID"):
                if value.get(key) not in (None, ""):
                    add(value.get(key))
                    return
            return
        if isinstance(value, (list, tuple)):
            for item in value:
                add(item)
            return
        try:
            pid = int(str(value).strip())
        except (TypeError, ValueError):
            return
        if pid > 0 and pid not in out:
            out.append(pid)

    add(raw)
    return out


def classify_product_kind(
    type_enum_id: str | None,
    *,
    course_enum: str = "494",
    lab_enum: str = "496",
    study_enum: str = "498",
) -> str:
    """Map Product Type enum → course / lab / study_material / unset."""
    eid = (type_enum_id or "").strip()
    if not eid:
        return PRODUCT_KIND_UNSET
    if eid == str(course_enum).strip():
        return PRODUCT_KIND_COURSE
    if eid == str(lab_enum).strip():
        return PRODUCT_KIND_LAB
    if eid == str(study_enum).strip():
        return PRODUCT_KIND_STUDY
    return PRODUCT_KIND_UNSET


def is_catalog_addon_kind(kind: str | None) -> bool:
    return kind in (PRODUCT_KIND_LAB, PRODUCT_KIND_STUDY)


def _property_code_keys(code: str) -> list[str]:
    """crm.product uses PROPERTY_400; catalog.product uses property400."""
    raw = (code or "").strip()
    keys: list[str] = []
    if raw:
        keys.append(raw)
    upper = raw.upper()
    if upper.startswith("PROPERTY_"):
        number = upper.split("_", 1)[1]
        keys.extend([f"property{number}", f"PROPERTY_{number}"])
    out: list[str] = []
    for key in keys:
        if key not in out:
            out.append(key)
    return out


def catalog_property(product: dict[str, Any] | None, code: str) -> Any:
    if not isinstance(product, dict):
        return None
    for key in _property_code_keys(code):
        value = product.get(key)
        if value not in (None, "", [], {}):
            return value
    return None


def catalog_enum_text(raw: Any) -> str:
    """The readable text of a catalog list value ("Premium"), not its id."""
    if isinstance(raw, list):
        raw = raw[0] if raw else None
    if isinstance(raw, dict):
        raw = raw.get("valueEnum") or raw.get("value") or raw.get("VALUE")
    text = str(raw or "").strip()
    return "" if text.isdigit() else text


def catalog_parent_id(product: dict[str, Any] | None) -> int | None:
    if not isinstance(product, dict):
        return None
    raw = product.get("parentId")
    if raw in (None, "", 0, "0"):
        raw = product.get("PARENT_ID")
    if isinstance(raw, dict):
        raw = raw.get("value") or raw.get("VALUE") or raw.get("id") or raw.get("ID")
    try:
        pid = int(str(raw).strip())
    except (TypeError, ValueError):
        return None
    return pid if pid > 0 else None


def is_catalog_offer(product: dict[str, Any] | None) -> bool:
    """Bitrix catalog type 4 is an SKU/offer. Type and Associated course live on the parent."""
    if not isinstance(product, dict):
        return False
    raw = product.get("type") if "type" in product else product.get("TYPE")
    try:
        return int(raw) == 4
    except (TypeError, ValueError):
        return False


def prefer_parent_catalog_fields(
    child: dict[str, Any] | None,
    parent: dict[str, Any] | None,
    *codes: str,
) -> dict[str, Any]:
    """Copy Product Type / Associated course from the parent when the offer has none."""
    merged = dict(child or {})
    if not isinstance(parent, dict) or not parent:
        return merged
    child_has_all = all(catalog_property(child, code) is not None for code in codes)
    if not is_catalog_offer(child) and child_has_all:
        return merged
    for code in codes:
        if catalog_property(merged, code) is not None:
            continue
        value = catalog_property(parent, code)
        if value is None:
            continue
        for key in _property_code_keys(code):
            merged[key] = value
    return merged


def bitrix_webhook_auth_token(webhook_url: str) -> str:
    """Incoming webhook code from .../rest/{user}/{token}/."""
    parts = [part for part in (webhook_url or "").strip().rstrip("/").split("/") if part]
    try:
        index = parts.index("rest")
    except ValueError:
        return ""
    if index + 2 < len(parts):
        return parts[index + 2]
    return ""


def bitrix_file_url_with_auth(url: str, token: str) -> str:
    """CRM show_file links come back with an empty auth= and otherwise return the login page."""
    import re

    cleaned = (url or "").strip()
    secret = (token or "").strip()
    if not cleaned or not secret:
        return cleaned
    if re.search(r"(?:^|[?&])auth=(?:&|$)", cleaned):
        return re.sub(r"([?&]auth=)(?=&|$)", rf"\g<1>{secret}", cleaned, count=1)
    if re.search(r"(?:^|[?&])auth=[^&]+", cleaned):
        return cleaned
    separator = "&" if "?" in cleaned else "?"
    return f"{cleaned}{separator}auth={secret}"


def bitrix_download_is_login_html(content: bytes, content_type: str = "") -> bool:
    ctype = (content_type or "").lower()
    if "text/html" in ctype:
        return True
    head = content[:300].lstrip().lower()
    return head.startswith(b"<!doctype") or head.startswith(b"<html")


def crm_show_file_ref(url: str) -> dict[str, Any] | None:
    """Parse owner, field, and file id from a CRM show_file.php link."""
    from urllib.parse import parse_qs, urlparse

    cleaned = (url or "").strip()
    if not cleaned or "show_file.php" not in cleaned.lower():
        return None
    parsed = urlparse(cleaned)
    path = parsed.path.lower()
    if "crm.deal.show" in path:
        entity_type_id = 2
    elif "crm.lead.show" in path:
        entity_type_id = 1
    else:
        return None
    query = parse_qs(parsed.query, keep_blank_values=True)

    def one(key: str) -> str:
        values = query.get(key) or []
        return str(values[0]).strip() if values else ""

    owner = one("ownerId")
    field_name = one("fieldName")
    file_id = one("fileId")
    if not owner.isdigit() or not field_name or not file_id.isdigit():
        return None
    return {
        "entity_type_id": entity_type_id,
        "owner_id": int(owner),
        "field_name": field_name,
        "file_id": int(file_id),
    }


def uf_code_to_item_field(code: str) -> str:
    """UF_CRM_69D39E301706D → ufCrm_69D39E301706D (crm.item.get key)."""
    raw = (code or "").strip()
    upper = raw.upper()
    if upper.startswith("UF_CRM_"):
        return "ufCrm_" + raw.split("_", 2)[-1]
    return raw


def url_machine_for_file(value: Any, file_id: int) -> str | None:
    items = value if isinstance(value, list) else [value]
    fallback = ""
    for item in items:
        if not isinstance(item, dict):
            continue
        machine = str(item.get("urlMachine") or "").strip()
        if not machine:
            continue
        try:
            item_id = int(item.get("id") or 0)
        except (TypeError, ValueError):
            item_id = 0
        if item_id == int(file_id):
            return machine
        fallback = fallback or machine
    return fallback or None


def _product_row_qty(row: dict[str, Any]) -> int:
    raw_qty = row.get("quantity") if "quantity" in row else row.get("QUANTITY") or 1
    try:
        qty = int(Decimal(str(raw_qty).replace(",", "").split("|")[0]))
    except Exception:
        qty = 1
    return max(1, qty)


def _with_qty_one(row: dict[str, Any]) -> dict[str, Any]:
    unit = dict(row)
    unit["quantity"] = 1
    if "QUANTITY" in unit:
        unit["QUANTITY"] = 1
    return unit


def expand_product_units(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Expand product rows by quantity into unit slots (each with quantity 1)."""
    units: list[dict[str, Any]] = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        unit = _with_qty_one(row)
        for _ in range(_product_row_qty(row)):
            units.append(dict(unit))
    return units


def group_course_product_bundles(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group Sales products into one Ops card per Course (+ Lab / Study Material).

    Uses crm.product fields stamped on rows:
      - Product Type (Course / Lab / Study Material / unset)
      - Associated course (links Lab/Material ↔ Course)

    Rules:
      - Course or unset Product Type → bundle anchor (own card).
      - Lab / Study Material → join every Associated course that is also on the deal
        (one lab may link to multiple courses → appears on each matching Ops card).
      - If a Lab/Material has no Associated course on the deal → own card.
      - Course Associated course links also pull those products onto the course card.
    """
    if not rows:
        return []

    deal_product_ids: set[int] = set()
    row_kind: dict[int, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        pid = _product_row_id(row)
        if pid is None:
            continue
        deal_product_ids.add(pid)
        row_kind[pid] = str(row.get(CATALOG_PRODUCT_KIND_KEY) or PRODUCT_KIND_UNSET)

    def is_anchor(pid: int) -> bool:
        return not is_catalog_addon_kind(row_kind.get(pid, PRODUCT_KIND_UNSET))

    # product_id → set of bundle root ids (anchors) it belongs to on this deal
    membership: dict[int, set[int]] = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        pid = _product_row_id(row)
        if pid is None:
            continue
        kind = str(row.get(CATALOG_PRODUCT_KIND_KEY) or PRODUCT_KIND_UNSET)
        assoc = [
            int(x)
            for x in (row.get(CATALOG_ASSOCIATED_IDS_KEY) or [])
            if str(x).strip().isdigit() and int(x) > 0
        ]
        roots = membership.setdefault(pid, set())
        if is_catalog_addon_kind(kind):
            parents_on_deal = [p for p in assoc if p in deal_product_ids and is_anchor(p)]
            if parents_on_deal:
                roots.update(parents_on_deal)
            else:
                # No matching course on this Sales deal → separate Ops card
                roots.add(pid)
        else:
            roots.add(pid)
            for linked in assoc:
                if linked in deal_product_ids:
                    membership.setdefault(linked, set()).add(pid)

    bundles: dict[int, dict[str, Any]] = {}
    order: list[int] = []

    def ensure_bundle(root: int, seed_row: dict[str, Any]) -> dict[str, Any]:
        if root not in bundles:
            bundles[root] = {
                "key": str(root),
                "title": _product_row_name(seed_row),
                "products": [],
                "primary_qty": 0,
                "max_qty": 1,
                "_seen_pids": set(),
            }
            order.append(root)
        return bundles[root]

    for row in rows:
        if not isinstance(row, dict):
            continue
        pid = _product_row_id(row)
        if pid is None:
            # Keep unnamed rows as their own card
            root = id(row)
            bucket = ensure_bundle(root, row)
            bucket["products"].append(dict(row))
            continue

        roots = membership.get(pid) or {pid}
        kind = str(row.get(CATALOG_PRODUCT_KIND_KEY) or PRODUCT_KIND_UNSET)
        qty = _product_row_qty(row)

        for root in sorted(roots):
            bucket = ensure_bundle(root, row)
            # Avoid duplicating the same product line onto one card
            seen = bucket["_seen_pids"]
            if pid in seen:
                continue
            seen.add(pid)
            bucket["products"].append(dict(row))
            bucket["max_qty"] = max(int(bucket["max_qty"]), qty)
            if not is_catalog_addon_kind(kind):
                bucket["primary_qty"] = max(int(bucket["primary_qty"]), qty)
                bucket["title"] = _product_row_name(row)

    out: list[dict[str, Any]] = []
    for root in order:
        bucket = bundles[root]
        if not any(
            not is_catalog_addon_kind(
                str(p.get(CATALOG_PRODUCT_KIND_KEY) or PRODUCT_KIND_UNSET)
            )
            for p in bucket["products"]
        ):
            bucket["title"] = _product_row_name(bucket["products"][0])
        qty = int(bucket["primary_qty"] or bucket["max_qty"] or 1)
        out.append(
            {
                "key": str(bucket["key"]),
                "title": str(bucket["title"] or bucket["key"]),
                "products": list(bucket["products"]),
                "quantity": max(1, qty),
            }
        )
    return out


def expand_course_bundle_units(
    rows: list[dict[str, Any]],
) -> list[list[dict[str, Any]]]:
    """One Ops card slot per course bundle unit; each slot has all related products at qty 1."""
    units: list[list[dict[str, Any]]] = []
    for bundle in group_course_product_bundles(rows):
        products = [_with_qty_one(p) for p in bundle["products"]]
        if not products:
            continue
        for _ in range(int(bundle["quantity"])):
            units.append([dict(p) for p in products])
    return units


def _bundle_display_name(products: list[dict[str, Any]] | None) -> str:
    if not products:
        return "Course"
    for row in products:
        kind = str(row.get(CATALOG_PRODUCT_KIND_KEY) or PRODUCT_KIND_UNSET)
        if not is_catalog_addon_kind(kind):
            return _product_row_name(row)
    return _product_row_name(products[0])


def _bundle_opportunity(products: list[dict[str, Any]] | None) -> str | None:
    if not products:
        return None
    total = Decimal("0.00")
    any_price = False
    for row in products:
        price = _product_row_unit_price(row)
        if price is None:
            continue
        any_price = True
        try:
            total += Decimal(str(price))
        except Exception:
            continue
    if not any_price:
        return None
    return str(total.quantize(Decimal("0.01")))


def _product_row_name(row: dict[str, Any]) -> str:
    return str(
        row.get("productName")
        or row.get("PRODUCT_NAME")
        or row.get("name")
        or "Course"
    ).strip() or "Course"


def _product_row_unit_price(row: dict[str, Any]) -> str | None:
    raw = row.get("price") if "price" in row else row.get("PRICE")
    if raw in (None, ""):
        return None
    try:
        return str(Decimal(str(raw).replace(",", "").split("|")[0]).quantize(Decimal("0.01")))
    except Exception:
        return str(raw).split("|")[0].strip() or None


def _lead_deal_file_pairs(settings: Settings) -> list[tuple[str, str, bool, str]]:
    """(lead field, deal field, takes several files, name) of the files a deal needs."""
    pairs = [
        (settings.bitrix_field_complete_payment_proof, settings.bitrix_field_deal_payment_proof,
         False, "Payment Proof"),
        (settings.bitrix_field_lead_invoice_file, settings.bitrix_field_deal_invoice_file,
         True, "Invoice"),
    ]
    return [
        (lead.strip(), deal.strip(), multiple, label)
        for lead, deal, multiple, label in pairs
        if (lead or "").strip() and (deal or "").strip()
    ]


def payment_field_codes(settings: Settings) -> list[str]:
    """Lead UF codes that belong on the PAYMENT INFO card (source for deal copy)."""
    codes = [
        settings.bitrix_field_lead_total_amount,
        settings.bitrix_field_total_amount,
        settings.bitrix_field_amount_paid,
        settings.bitrix_field_remaining_balance,
        settings.bitrix_field_installment_count,
        settings.bitrix_field_installment_1,
        settings.bitrix_field_installment_1_date,
        settings.bitrix_field_payment_1_mode,
        settings.bitrix_field_installment_2,
        settings.bitrix_field_installment_2_due_date,
        settings.bitrix_field_installment_2_due_date_legacy,
        settings.bitrix_field_payment_2_mode,
        settings.bitrix_field_installment_3,
        settings.bitrix_field_installment_3_due_date,
        settings.bitrix_field_payment_3_mode,
        settings.bitrix_field_installment_4,
        settings.bitrix_field_installment_4_due_date,
        settings.bitrix_field_payment_4_mode,
        settings.bitrix_field_complete_paid_amount,
    ]
    seen: set[str] = set()
    out: list[str] = []
    for code in codes:
        key = (code or "").strip()
        if not key or key in seen:
            continue
        seen.add(key)
        out.append(key)
    return out


def _parse_id_map(raw: str | None) -> dict[str, str]:
    mapping: dict[str, str] = {}
    for part in (raw or "").split(","):
        piece = part.strip()
        if not piece or ":" not in piece:
            continue
        src, dst = piece.split(":", 1)
        src, dst = src.strip(), dst.strip()
        if src and dst:
            mapping[src] = dst
    return mapping


def _remap_enum_id(value: Any, mapping: dict[str, str]) -> Any:
    if value in (None, "", [], {}) or not mapping:
        return value
    if isinstance(value, list):
        return [_remap_enum_id(v, mapping) for v in value]
    key = str(value).strip()
    return mapping.get(key, value)


def _lead_value(lead: dict[str, Any], *codes: str | None) -> Any:
    for code in codes:
        if not code:
            continue
        value = lead.get(code)
        if not _is_blank(value):
            return value
    return None


def build_deal_payment_fields_from_lead(
    settings: Settings,
    lead: dict[str, Any],
    context: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Map lead PAYMENT INFO UFs onto Deal field codes (separate Bitrix UF IDs + enums)."""
    context = context or {}
    fields: dict[str, Any] = {}

    def put(deal_code: str | None, value: Any, *, enum_map: str | None = None) -> None:
        code = (deal_code or "").strip()
        if not code or _is_blank(value):
            return
        if enum_map:
            value = _remap_enum_id(value, _parse_id_map(enum_map))
        fields[code] = value

    # Prefer explicit deal_* codes; fall back to lead codes for tests/local mocks.
    def deal_or_lead(deal_code: str | None, lead_code: str | None) -> str | None:
        return (deal_code or "").strip() or (lead_code or "").strip() or None

    currency = (
        context.get("currency")
        or lead.get("CURRENCY_ID")
        or settings.default_currency
        or "AED"
    )
    total = context.get("total_amount") or lead.get("OPPORTUNITY")
    paid = context.get("amount_paid") or context.get("payment_amount")
    remaining = context.get("remaining_balance")

    put(
        deal_or_lead(settings.bitrix_field_deal_total_amount, settings.bitrix_field_lead_total_amount),
        _lead_value(lead, settings.bitrix_field_lead_total_amount)
        or _as_bitrix_money(total, currency),
    )
    # Optional placeholder total used in tests when deal-specific total is unset
    if (
        settings.bitrix_field_total_amount
        and settings.bitrix_field_total_amount not in fields
        and not (settings.bitrix_field_deal_total_amount or "").strip()
    ):
        put(settings.bitrix_field_total_amount, _as_bitrix_money(total, currency))

    put(
        deal_or_lead(settings.bitrix_field_deal_amount_paid, settings.bitrix_field_amount_paid),
        _lead_value(lead, settings.bitrix_field_amount_paid, settings.bitrix_field_complete_paid_amount)
        or (str(paid).split("|")[0].strip() if paid else None),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_remaining_balance,
            settings.bitrix_field_remaining_balance,
        ),
        _lead_value(lead, settings.bitrix_field_remaining_balance)
        or (
            str(remaining).split("|")[0].strip()
            if remaining not in (None, "")
            else None
        ),
    )

    put(
        deal_or_lead(
            settings.bitrix_field_deal_installment_count,
            settings.bitrix_field_installment_count,
        ),
        _lead_value(lead, settings.bitrix_field_installment_count),
        enum_map=settings.bitrix_deal_installment_count_enum_map,
    )
    put(
        deal_or_lead(settings.bitrix_field_deal_installment_1, settings.bitrix_field_installment_1),
        _lead_value(lead, settings.bitrix_field_installment_1)
        or _as_bitrix_money(context.get("installment_1_amount") or paid, currency),
    )
    paid_i1_date = _as_bitrix_date(context.get("installment_1_date")) or _lead_value(
        lead, settings.bitrix_field_installment_1_date
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_installment_1_date,
            settings.bitrix_field_installment_1_date,
        ),
        paid_i1_date,
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_payment_1_mode, settings.bitrix_field_payment_1_mode
        ),
        _lead_value(lead, settings.bitrix_field_payment_1_mode),
        enum_map=settings.bitrix_deal_payment_1_mode_enum_map,
    )

    put(
        deal_or_lead(settings.bitrix_field_deal_installment_2, settings.bitrix_field_installment_2),
        _lead_value(lead, settings.bitrix_field_installment_2),
    )
    # Lead I2 due may live on the legacy field while TEMP points I2→I3 code.
    put(
        deal_or_lead(
            settings.bitrix_field_deal_installment_2_due_date,
            settings.bitrix_field_installment_2_due_date_legacy
            or settings.bitrix_field_installment_2_due_date,
        ),
        _lead_value(
            lead,
            settings.bitrix_field_installment_2_due_date_legacy,
            settings.bitrix_field_installment_2_due_date,
        ),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_payment_2_mode, settings.bitrix_field_payment_2_mode
        ),
        _lead_value(lead, settings.bitrix_field_payment_2_mode),
        enum_map=settings.bitrix_deal_payment_2_mode_enum_map,
    )

    put(
        deal_or_lead(settings.bitrix_field_deal_installment_3, settings.bitrix_field_installment_3),
        _lead_value(lead, settings.bitrix_field_installment_3),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_installment_3_due_date,
            settings.bitrix_field_installment_3_due_date,
        ),
        _lead_value(lead, settings.bitrix_field_installment_3_due_date),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_payment_3_mode, settings.bitrix_field_payment_3_mode
        ),
        _lead_value(lead, settings.bitrix_field_payment_3_mode),
        enum_map=settings.bitrix_deal_payment_3_mode_enum_map,
    )

    put(
        deal_or_lead(settings.bitrix_field_deal_installment_4, settings.bitrix_field_installment_4),
        _lead_value(lead, settings.bitrix_field_installment_4),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_installment_4_due_date,
            settings.bitrix_field_installment_4_due_date,
        ),
        _lead_value(lead, settings.bitrix_field_installment_4_due_date),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_payment_4_mode, settings.bitrix_field_payment_4_mode
        ),
        _lead_value(lead, settings.bitrix_field_payment_4_mode),
        enum_map=settings.bitrix_deal_payment_4_mode_enum_map,
    )

    # --- Complete-lead / Ops / identity (deal uses different UF codes) ---
    put(
        deal_or_lead(
            settings.bitrix_field_deal_student_name,
            settings.bitrix_field_complete_student_name,
        ),
        _lead_value(lead, settings.bitrix_field_complete_student_name),
    )
    put(
        deal_or_lead(settings.bitrix_field_deal_student_mail, settings.bitrix_field_student_mail),
        _lead_value(lead, settings.bitrix_field_student_mail),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_student_contact, settings.bitrix_field_student_contact
        ),
        _lead_value(lead, settings.bitrix_field_student_contact),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_enrollment_date,
            settings.bitrix_field_complete_enrollment_date,
        ),
        _as_bitrix_date(_lead_value(lead, settings.bitrix_field_complete_enrollment_date))
        or _lead_value(lead, settings.bitrix_field_complete_enrollment_date),
    )
    put(
        deal_or_lead(settings.bitrix_field_deal_ops_notes, settings.bitrix_field_complete_ops_notes),
        _lead_value(lead, settings.bitrix_field_complete_ops_notes),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_comment, settings.bitrix_field_complete_comment_uf
        ),
        _lead_value(lead, settings.bitrix_field_complete_comment_uf),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_schedule_finalized,
            settings.bitrix_field_complete_schedule_finalized,
        ),
        _lead_value(lead, settings.bitrix_field_complete_schedule_finalized),
        enum_map=settings.bitrix_deal_schedule_finalized_enum_map,
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_trainer_shared,
            settings.bitrix_field_complete_trainer_shared,
        ),
        _lead_value(lead, settings.bitrix_field_complete_trainer_shared),
        enum_map=settings.bitrix_deal_trainer_shared_enum_map,
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_student_type,
            settings.bitrix_field_complete_student_type,
        ),
        _lead_value(lead, settings.bitrix_field_complete_student_type),
        enum_map=settings.bitrix_deal_student_type_enum_map,
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_batch_type, settings.bitrix_field_complete_batch_type
        ),
        _lead_value(lead, settings.bitrix_field_complete_batch_type),
        enum_map=settings.bitrix_deal_batch_type_enum_map,
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_training_mode, settings.bitrix_field_training_mode
        ),
        _lead_value(lead, settings.bitrix_field_training_mode),
        enum_map=settings.bitrix_deal_training_mode_enum_map,
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_course_duration, settings.bitrix_field_course_duration
        ),
        _lead_value(lead, settings.bitrix_field_course_duration),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_class_timing, settings.bitrix_field_class_timing
        ),
        _lead_value(lead, settings.bitrix_field_class_timing),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_study_materials, settings.bitrix_field_study_materials
        ),
        _lead_value(lead, settings.bitrix_field_study_materials),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_certificates_promised,
            settings.bitrix_field_certificates_promised,
        ),
        _lead_value(lead, settings.bitrix_field_certificates_promised),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_company_website, settings.bitrix_field_company_website
        ),
        _lead_value(lead, settings.bitrix_field_company_website),
    )
    put(
        deal_or_lead(settings.bitrix_field_deal_designation, settings.bitrix_field_designation),
        _lead_value(lead, settings.bitrix_field_designation),
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_industry_domain, settings.bitrix_field_industry_domain
        ),
        _lead_value(lead, settings.bitrix_field_industry_domain),
        enum_map=settings.bitrix_deal_industry_domain_enum_map,
    )
    put(
        deal_or_lead(
            settings.bitrix_field_deal_department_training,
            settings.bitrix_field_department_training,
        ),
        _lead_value(lead, settings.bitrix_field_department_training),
        enum_map=settings.bitrix_deal_department_training_enum_map,
    )

    # Link back to source lead on the Sales/Finance deal card.
    lead_id = lead.get("ID") or context.get("lead_id")
    if lead_id not in (None, ""):
        put(settings.bitrix_field_deal_lead_id, lead_id)
        put(settings.bitrix_field_original_deal_id, lead_id)

    # Prefer remapping lead Complete-lead paid status; else derive from amounts.
    put(
        settings.bitrix_field_deal_paid_status,
        _lead_value(lead, settings.bitrix_field_complete_paid_status),
        enum_map=settings.bitrix_deal_paid_status_enum_map,
    )
    if settings.bitrix_field_deal_paid_status not in fields:
        try:
            paid_amt = Decimal(str(paid).split("|")[0]) if paid not in (None, "") else None
            total_amt = (
                Decimal(str(total).split("|")[0]) if total not in (None, "") else None
            )
        except (ArithmeticError, ValueError):
            paid_amt = total_amt = None
        if paid_amt is not None and total_amt is not None and paid_amt > 0:
            if paid_amt >= total_amt:
                put(
                    settings.bitrix_field_deal_paid_status,
                    settings.bitrix_deal_paid_status_fully_paid_enum,
                )
            else:
                put(
                    settings.bitrix_field_deal_paid_status,
                    settings.bitrix_deal_paid_status_partially_paid_enum,
                )

    # Standard CRM text fields when present on the lead
    if not _is_blank(lead.get("COMMENTS")):
        fields["COMMENTS"] = lead.get("COMMENTS")
    if not _is_blank(lead.get("SOURCE_ID")):
        fields["SOURCE_ID"] = lead.get("SOURCE_ID")

    opportunity = lead.get("OPPORTUNITY") or total
    if not _is_blank(opportunity):
        fields["OPPORTUNITY"] = str(opportunity).split("|")[0].strip()
    if not _is_blank(currency):
        fields["CURRENCY_ID"] = currency
    return fields


# crm.lead.fields / crm.deal.fields list options, per process: method -> (at, map).
_ENUM_CACHE: dict[str, tuple[float, dict[str, dict[str, str]]]] = {}


def _trigger_code(value: str) -> str:
    """The code of a Bitrix trigger, given the code itself or the trigger's whole URL."""
    from urllib.parse import parse_qs, urlparse

    value = (value or "").strip()
    if "code=" in value:
        return (parse_qs(urlparse(value).query).get("code") or [""])[0].strip()
    return value


class BitrixApiError(RuntimeError):
    """A Bitrix REST call failed; carries the reason Bitrix put in the body."""

    def __init__(self, method: str, *, status_code: int, code: str, description: str):
        self.method = method
        self.status_code = status_code
        self.code = code
        self.description = description
        super().__init__(f"{method} failed ({status_code} {code}): {description}")

    @property
    def missing_scope(self) -> str | None:
        """Best-guess scope to tick on the webhook, when this looks like a permission gap."""
        permissionish = {
            "insufficient_scope",
            "access_denied",
            "error_method_not_found",
            "method_not_found",
            "http_error",
        }
        if self.code.lower() not in permissionish and self.status_code not in (401, 403, 404):
            return None
        for prefix, scope in SCOPE_HINTS.items():
            if self.method.startswith(prefix):
                return scope
        return None


def extract_amount(entity: dict[str, Any], fallback_field: str = "") -> Decimal:
    """Read OPPORTUNITY, falling back to a configured custom amount field."""
    candidates = [entity.get("OPPORTUNITY")]
    if fallback_field:
        candidates.append(entity.get(fallback_field))

    for candidate in candidates:
        if candidate is None or not str(candidate).strip():
            continue
        try:
            return Decimal(str(candidate).replace(",", "").strip())
        except (ArithmeticError, ValueError):
            logger.warning("Could not parse Bitrix amount value %r", candidate)
    return Decimal("0.00")


def _lookup_field(entity: dict[str, Any], field_code: str) -> Any:
    if not field_code:
        return None
    if field_code in entity:
        return entity.get(field_code)
    lowered = {str(k).lower(): v for k, v in entity.items()}
    return lowered.get(field_code.lower())


def coerce_email(raw: Any) -> str | None:
    if raw in (None, "", [], {}):
        return None
    if isinstance(raw, str):
        value = raw.replace(";", ",").split(",")[0].strip()
        return value or None
    if isinstance(raw, dict):
        return coerce_email(raw.get("VALUE") or raw.get("value") or raw.get("EMAIL"))
    if isinstance(raw, (list, tuple)):
        for item in raw:
            email = coerce_email(item)
            if email:
                return email
    return None


def parse_lead_customer_details(
    lead: dict[str, Any],
    *,
    client_email_field: str = "",
    fallback_email_field: str = "",
) -> tuple[str | None, str | None]:
    """Name from NAME/LAST_NAME; email prefers the client UF field, then EMAIL."""
    name_parts = [lead.get("NAME"), lead.get("LAST_NAME")]
    name = " ".join(p for p in name_parts if p).strip() or None
    email = coerce_email(_lookup_field(lead, client_email_field)) if client_email_field else None
    if not email and fallback_email_field:
        email = coerce_email(_lookup_field(lead, fallback_email_field))
    if not email:
        email = coerce_email(lead.get("EMAIL"))
    return (email, name)


def _contact_id_from_lead(lead: dict[str, Any]) -> int | None:
    raw = lead.get("CONTACT_ID") or lead.get("contactId")
    if raw in (None, "", "0", 0):
        return None
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def parse_contact_customer_details(contact: dict[str, Any]) -> tuple[str | None, str | None]:
    name_parts = [contact.get("NAME"), contact.get("LAST_NAME")]
    name = " ".join(str(p).strip() for p in name_parts if p and str(p).strip()) or None
    email = coerce_email(contact.get("EMAIL"))
    return email, name


class MockBitrixClient:
    """Placeholder Bitrix client for prototype — logs actions and returns fake IDs."""

    MOCK_SALES_DEAL_BASE = 900001
    MOCK_FINANCE_DEAL_BASE = 900002
    MOCK_B2C_DEAL_BASE = 900003
    MOCK_ESTIMATE_BASE = 700000

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self._mock_leads: dict[int, dict[str, Any]] = {}
        self._mock_deals: dict[int, dict[str, Any]] = {}
        self._mock_contacts: dict[int, dict[str, Any]] = {}
        self._mock_comments: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._mock_product_rows: dict[tuple[str, int], list[dict[str, Any]]] = {}
        self._mock_catalog_prices: dict[int, Decimal] = {}
        self._mock_estimates: dict[int, dict[str, Any]] = {}
        self._mock_users: dict[int, dict[str, Any]] = {}
        self._mock_department_managers: dict[int, list[int]] = {}
        self._mock_departments: dict[int, dict[str, Any]] = {}
        self._mock_mail_sent: list[dict[str, Any]] = []
        self._mock_notifications: list[dict[str, Any]] = []
        self._mock_invoice_sent_triggers: list[int] = []
        self._mock_lead_lost_triggers: list[int] = []
        self._mock_deal_triggers: list[tuple[int, str]] = []
        self._next_estimate_id = self.MOCK_ESTIMATE_BASE
        self._next_b2c_deal_id = self.MOCK_B2C_DEAL_BASE
        self.seed_user(101, email="agent@test.com", name="Sales Agent")

    def seed_lead(self, lead_id: int, *, email: str, name: str, amount: Decimal) -> None:
        contact_id = 800000 + int(lead_id)
        self._mock_contacts[contact_id] = {
            "ID": contact_id,
            "NAME": name.split()[0] if name else "Customer",
            "LAST_NAME": " ".join(name.split()[1:]) if name and " " in name else "",
            "EMAIL": [{"VALUE": email, "VALUE_TYPE": "WORK"}],
        }
        self._mock_leads[lead_id] = {
            "ID": lead_id,
            "TITLE": f"Lead {lead_id}",
            "EMAIL": [{"VALUE": email, "VALUE_TYPE": "WORK"}],
            "NAME": name.split()[0] if name else "Customer",
            "LAST_NAME": " ".join(name.split()[1:]) if name and " " in name else "",
            "OPPORTUNITY": str(amount),
            "CURRENCY_ID": self.settings.default_currency,
            "STATUS_ID": self.settings.bitrix_lead_payment_stage_id,
            "CONTACT_ID": contact_id,
            "ASSIGNED_BY_ID": 101,
        }

    def seed_catalog_product(
        self,
        product_id: int,
        *,
        name: str,
        price: Decimal,
        product_type_enum: str | int | None = None,
        associated_course_ids: list[int] | None = None,
        parent_id: int | None = None,
        hawkeye_enum: str | int | None = None,
        package: str | None = None,
    ) -> None:
        self._mock_catalog_prices[product_id] = Decimal(str(price))
        setattr(self, f"_catalog_name_{product_id}", name)
        catalog = getattr(self, "_mock_product_catalog", None)
        if not isinstance(catalog, dict):
            catalog = {}
            self._mock_product_catalog = catalog
        type_code = (self.settings.bitrix_product_property_type or "PROPERTY_400").strip()
        assoc_code = (
            self.settings.bitrix_product_property_associated_course or "PROPERTY_414"
        ).strip()
        entry: dict[str, Any] = {"ID": product_id, "NAME": name}
        if product_type_enum not in (None, ""):
            entry[type_code] = {"value": str(product_type_enum)}
        if associated_course_ids:
            entry[assoc_code] = list(associated_course_ids)
        if parent_id:
            entry["PARENT_ID"] = int(parent_id)
        if package:
            entry["PACKAGE"] = package
        if hawkeye_enum not in (None, ""):
            entry[(self.settings.bitrix_product_property_hawkeye or "").strip()] = {
                "value": str(hawkeye_enum)
            }
        catalog[int(product_id)] = entry

    async def search_catalog_courses(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        wanted = str(query or "").strip().lower()
        found = [
            {"product_id": pid, "name": entry["NAME"],
             "price": str(self._mock_catalog_prices.get(pid) or "")}
            for pid, entry in (getattr(self, "_mock_product_catalog", {}) or {}).items()
            if not entry.get("PARENT_ID") and wanted in str(entry["NAME"]).lower()
        ]
        return sorted(found, key=lambda c: c["name"])[:limit]

    async def list_course_packages(self, course_id: int) -> list[dict[str, Any]]:
        catalog = getattr(self, "_mock_product_catalog", {}) or {}
        found = []
        for pid, entry in sorted(catalog.items()):
            if entry.get("PARENT_ID") == int(course_id):
                price = Decimal(str(self._mock_catalog_prices.get(pid) or "0"))
                found.append({"product_id": pid, "package": entry.get("PACKAGE") or entry["NAME"],
                              "price": f"{price:.2f}" if price > 0 else ""})
        return found

    async def list_course_addons(self, course_id: int) -> list[dict[str, Any]]:
        s = self.settings
        type_code = (s.bitrix_product_property_type or "PROPERTY_400").strip()
        assoc_code = (s.bitrix_product_property_associated_course or "PROPERTY_414").strip()
        catalog = getattr(self, "_mock_product_catalog", {}) or {}
        own = set(parse_associated_product_ids((catalog.get(int(course_id)) or {}).get(assoc_code)))
        found = []
        for pid, entry in catalog.items():
            kind = classify_product_kind(
                parse_product_type_enum_id(entry.get(type_code)),
                course_enum=s.bitrix_product_type_course_enum,
                lab_enum=s.bitrix_product_type_lab_enum,
                study_enum=s.bitrix_product_type_study_material_enum,
            )
            if not is_catalog_addon_kind(kind):
                continue
            if int(course_id) in parse_associated_product_ids(entry.get(assoc_code)) or pid in own:
                price = Decimal(str(self._mock_catalog_prices.get(pid) or "0"))
                found.append({"product_id": pid, "name": entry["NAME"], "kind": kind,
                              "price": f"{price:.2f}" if price > 0 else ""})
        return sorted(found, key=lambda a: (a["kind"], a["name"]))

    async def get_course_hawkeye(self, product_id: int) -> str | None:
        entry = (getattr(self, "_mock_product_catalog", {}) or {}).get(int(product_id)) or {}
        code = (self.settings.bitrix_product_property_hawkeye or "").strip()
        return hawkeye_label(self.settings, entry.get(code)) if code else None

    async def get_catalog_course(self, product_id: int) -> dict[str, Any] | None:
        catalog = getattr(self, "_mock_product_catalog", {}) or {}
        entry = catalog.get(int(product_id))
        if entry is None:
            return None
        if entry.get("PARENT_ID"):
            label = f"{entry['NAME']} - {entry['PACKAGE']}" if entry.get("PACKAGE") else entry["NAME"]
            return {"product_id": int(product_id), "name": label,
                    "family_id": int(entry["PARENT_ID"])}
        offers = sorted(pid for pid, e in catalog.items() if e.get("PARENT_ID") == int(product_id))
        return {"product_id": offers[0] if offers else int(product_id), "name": entry["NAME"],
                "family_id": int(product_id)}

    async def enrich_product_rows_with_catalog(
        self, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        catalog = getattr(self, "_mock_product_catalog", {}) or {}
        type_code = (self.settings.bitrix_product_property_type or "PROPERTY_400").strip()
        assoc_code = (
            self.settings.bitrix_product_property_associated_course or "PROPERTY_414"
        ).strip()
        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            enriched = dict(row)
            if CATALOG_PRODUCT_KIND_KEY in enriched:
                out.append(enriched)
                continue
            pid = _product_row_id(enriched)
            meta = catalog.get(int(pid)) if pid is not None else None
            if isinstance(meta, dict):
                enum_id = parse_product_type_enum_id(meta.get(type_code))
                enriched[CATALOG_PRODUCT_KIND_KEY] = classify_product_kind(
                    enum_id,
                    course_enum=self.settings.bitrix_product_type_course_enum,
                    lab_enum=self.settings.bitrix_product_type_lab_enum,
                    study_enum=self.settings.bitrix_product_type_study_material_enum,
                )
                enriched[CATALOG_ASSOCIATED_IDS_KEY] = parse_associated_product_ids(
                    meta.get(assoc_code)
                )
            else:
                enriched[CATALOG_PRODUCT_KIND_KEY] = PRODUCT_KIND_UNSET
                enriched[CATALOG_ASSOCIATED_IDS_KEY] = []
            out.append(enriched)
        return out

    def seed_lead_products(self, lead_id: int, rows: list[dict[str, Any]]) -> None:
        self._mock_product_rows[("L", lead_id)] = [dict(row) for row in rows]

    def seed_user(
        self,
        user_id: int,
        *,
        email: str,
        name: str,
        department_ids: list[int] | None = None,
        handling_department_enum_id: int | None = None,
        active: bool = True,
    ) -> None:
        parts = name.split()
        user: dict[str, Any] = {
            "ID": user_id,
            "EMAIL": email,
            "NAME": parts[0] if parts else name,
            "LAST_NAME": " ".join(parts[1:]) if len(parts) > 1 else "",
            "UF_DEPARTMENT": department_ids or [],
            "ACTIVE": active,
        }
        field = (
            self.settings.bitrix_field_user_handling_department or "UF_USR_1790154777183"
        ).strip()
        if handling_department_enum_id is not None:
            user[field] = int(handling_department_enum_id)
        self._mock_users[user_id] = user

    def seed_department_manager(self, department_id: int, manager_user_id: int) -> None:
        self._mock_department_managers.setdefault(department_id, [])
        if manager_user_id not in self._mock_department_managers[department_id]:
            self._mock_department_managers[department_id].append(manager_user_id)

    def seed_department(self, department_id: int, *, name: str) -> None:
        self._mock_departments[int(department_id)] = {
            "ID": int(department_id),
            "NAME": name,
        }

    async def get_lead(self, lead_id: int) -> dict[str, Any]:
        if lead_id in self._mock_leads:
            return self._mock_leads[lead_id]
        return {
            "ID": lead_id,
            "TITLE": f"Lead {lead_id}",
            "OPPORTUNITY": "10000.00",
            "CURRENCY_ID": self.settings.default_currency,
            "STATUS_ID": self.settings.bitrix_lead_payment_stage_id,
        }

    async def trigger_lead_lost(self, lead_id: int) -> bool:
        if not self.settings.bitrix_lead_lost_trigger_code:
            return False
        self._mock_lead_lost_triggers.append(lead_id)
        self._mock_leads.setdefault(lead_id, {"ID": lead_id})["STATUS_ID"] = "JUNK"
        return True

    async def trigger_deal(self, deal_id: int, code: str) -> bool:
        code = _trigger_code(code)
        if not code:
            return False
        self._mock_deal_triggers.append((deal_id, code))
        return True

    async def trigger_invoice_sent(self, lead_id: int) -> bool:
        if not self.settings.bitrix_invoice_sent_trigger_url:
            return False
        self._mock_invoice_sent_triggers.append(lead_id)
        logger.info("[MockBitrix] Triggered invoice-sent automation for lead %s", lead_id)
        return True

    async def get_contact(self, contact_id: int) -> dict[str, Any] | None:
        return self._mock_contacts.get(int(contact_id))

    async def get_lead_userfield_enum_map(self, field_name: str) -> dict[str, str]:
        """Mock Payment Mode enums including the live Cash ID 5774."""
        if not field_name:
            return {}
        return {
            "5774": "cash",
            "5786": "cash",
            "5776": "website payment",
            "5778": "bank transfer",
            "5782": "tabby",
            "5784": "tamara",
            "5788": "online",
            "5790": "bank_transfer",
            "5792": "purchase_order",
            "5794": "tabby",
            "5796": "others",
            "13156": "card",
        }

    async def get_deal(self, deal_id: int) -> dict[str, Any]:
        if deal_id in self._mock_deals:
            return self._mock_deals[deal_id]
        return {"ID": deal_id, "TITLE": f"Deal {deal_id}", "STAGE_ID": "NEW"}

    async def list_deals_by_contact(self, contact_id: int) -> list[dict[str, Any]]:
        cid = str(contact_id)
        rows = [
            dict(deal)
            for deal in self._mock_deals.values()
            if str(deal.get("CONTACT_ID") or "") == cid
        ]
        rows.sort(key=lambda d: int(d.get("ID") or 0), reverse=True)
        return rows

    async def list_leads_by_contact(self, contact_id: int) -> list[dict[str, Any]]:
        cid = str(contact_id)
        rows = [
            dict(lead)
            for lead in self._mock_leads.values()
            if str(lead.get("CONTACT_ID") or "") == cid
        ]
        rows.sort(key=lambda d: int(d.get("ID") or 0), reverse=True)
        return rows

    async def find_sales_deal_id_for_lead(self, lead_id: int) -> int | None:
        """Lookup only — does not convert. Prefers Sales pipeline deals with LEAD_ID."""
        sales_pipe = str(self.settings.bitrix_sales_pipeline_id or "16")
        sales: list[int] = []
        others: list[int] = []
        for deal in self._mock_deals.values():
            if lead_id_from_deal_fields(deal) != lead_id:
                continue
            try:
                deal_id = int(deal.get("ID") or 0)
            except (TypeError, ValueError):
                continue
            if deal_id <= 0:
                continue
            if str(deal.get("CATEGORY_ID") or "") == sales_pipe:
                sales.append(deal_id)
            else:
                others.append(deal_id)
        if sales:
            return max(sales)
        return max(others) if others else None

    async def convert_lead_to_sales_deal(self, lead_id: int, context: dict[str, Any]) -> int:
        await self.prepare_lead_for_complete_conversion(lead_id, context)
        deal_id = self.MOCK_SALES_DEAL_BASE + lead_id
        lead = await self.get_lead(lead_id)
        pipeline_id = str(self.settings.bitrix_sales_pipeline_id or "16")
        deal: dict[str, Any] = {
            "ID": deal_id,
            "TITLE": f"Sales Deal - {lead.get('TITLE', lead_id)}",
            "STAGE_ID": "NEW",
            "CATEGORY_ID": pipeline_id,
            "OPPORTUNITY": lead.get("OPPORTUNITY"),
            "CURRENCY_ID": lead.get("CURRENCY_ID"),
            "ASSIGNED_BY_ID": lead.get("ASSIGNED_BY_ID"),
            "LEAD_ID": lead_id,
        }
        # Mirror live path: payment UFs land on create (not only a later update).
        deal.update(build_deal_payment_fields_from_lead(self.settings, lead, context))
        self._mock_deals[deal_id] = deal
        lead["STATUS_ID"] = "CONVERTED"
        self._mock_leads[lead_id] = lead
        await self.copy_lead_products_to_deal(lead_id, deal_id)
        await self.copy_lead_payment_fields_to_deal(lead_id, deal_id, context)
        logger.info(
            "[MockBitrix] Converted lead %s to Sales pipeline %s deal %s",
            lead_id,
            pipeline_id,
            deal_id,
        )
        return deal_id

    async def prepare_lead_for_complete_conversion(
        self, lead_id: int, context: dict[str, Any]
    ) -> dict[str, Any]:
        if not self.settings.bitrix_complete_lead_autofill_enabled:
            return {}
        lead = await self.get_lead(lead_id)
        fields = build_complete_lead_autofill_fields(self.settings, lead, context)
        if fields:
            await self.update_lead_fields(lead_id, fields)
        return fields

    async def ensure_lead_converted(
        self, lead_id: int, context: dict[str, Any] | None = None
    ) -> bool:
        lead = await self.get_lead(lead_id)
        if str(lead.get("STATUS_ID") or "").upper() == "CONVERTED":
            return True
        if self.settings.bitrix_complete_lead_autofill_enabled:
            await self.prepare_lead_for_complete_conversion(lead_id, context or {})
        lead = await self.get_lead(lead_id)
        lead["STATUS_ID"] = "CONVERTED"
        self._mock_leads[lead_id] = lead
        return True

    async def create_finance_deal(self, lead_id: int, context: dict[str, Any]) -> int:
        deal_id = self.MOCK_FINANCE_DEAL_BASE + lead_id
        lead = await self.get_lead(lead_id)
        deal = {
            "ID": deal_id,
            "TITLE": f"Finance Deal - {lead.get('TITLE', lead_id)}",
            "STAGE_ID": self.settings.bitrix_finance_generate_link_stage_id,
            "OPPORTUNITY": lead.get("OPPORTUNITY"),
            "CURRENCY_ID": lead.get("CURRENCY_ID"),
        }
        deal.update(build_deal_payment_fields_from_lead(self.settings, lead, context))
        self._mock_deals[deal_id] = deal
        logger.info("[MockBitrix] Created finance deal %s for lead %s", deal_id, lead_id)
        return deal_id

    async def create_b2c_deal(self, lead_id: int, context: dict[str, Any]) -> int:
        deal_id = self.MOCK_B2C_DEAL_BASE + lead_id
        lead = await self.get_lead(lead_id)
        deal = {
            "ID": deal_id,
            "TITLE": f"B2C Deal - {lead.get('TITLE', lead_id)}",
            "STAGE_ID": "NEW",
            "OPPORTUNITY": lead.get("OPPORTUNITY"),
            "CURRENCY_ID": lead.get("CURRENCY_ID"),
        }
        deal.update(build_deal_payment_fields_from_lead(self.settings, lead, context))
        self._mock_deals[deal_id] = deal
        logger.info("[MockBitrix] Created B2C deal %s for lead %s", deal_id, lead_id)
        return deal_id

    async def create_b2c_ops_deals_from_sales(
        self,
        *,
        sales_deal_id: int,
        lead_id: int,
        context: dict[str, Any] | None = None,
        assignee_user_ids: list[int] | None = None,
        extra_fields_for: Any = None,
    ) -> list[int]:
        pipeline = (self.settings.bitrix_b2c_pipeline_id or "").strip()
        if not pipeline:
            logger.error(
                "[MockBitrix] B2C Ops split skipped — BITRIX_B2C_PIPELINE_ID empty | "
                "sales_deal_id=%s lead_id=%s",
                sales_deal_id,
                lead_id,
            )
            return []

        context = context or {}
        sales = await self.get_deal(sales_deal_id)
        rows = await self.list_product_rows(owner_type="D", owner_id=sales_deal_id)
        if not rows:
            rows = await self.list_product_rows(owner_type="L", owner_id=lead_id)
        rows = await self.enrich_product_rows_with_catalog(rows)
        units = expand_course_bundle_units(rows)
        if not units:
            units = [[]]  # one card with no products

        created: list[int] = []
        base_title = str(sales.get("TITLE") or f"Sales {sales_deal_id}")
        for index, products in enumerate(units):
            self._next_b2c_deal_id += 1
            deal_id = self._next_b2c_deal_id
            course_name = _bundle_display_name(products)
            unit_price = _bundle_opportunity(products)
            assignee = sales.get("ASSIGNED_BY_ID")
            if assignee_user_ids and index < len(assignee_user_ids):
                candidate = assignee_user_ids[index]
                if candidate not in (None, "", 0, "0"):
                    assignee = candidate
            deal: dict[str, Any] = {
                "ID": deal_id,
                "TITLE": f"{base_title} — {course_name}",
                "STAGE_ID": "NEW",
                "CATEGORY_ID": pipeline,
                "OPPORTUNITY": unit_price or sales.get("OPPORTUNITY"),
                "CURRENCY_ID": sales.get("CURRENCY_ID") or self.settings.default_currency,
                "ASSIGNED_BY_ID": assignee,
                "LEAD_ID": lead_id,
                "CONTACT_ID": sales.get("CONTACT_ID"),
                "COMPANY_ID": sales.get("COMPANY_ID"),
            }
            deal.update(build_deal_payment_fields_from_lead(self.settings, sales, context))
            if extra_fields_for is not None and products:
                deal.update(await extra_fields_for(products) or {})
            if unit_price:
                deal["OPPORTUNITY"] = unit_price
            orig = (self.settings.bitrix_field_original_deal_id or "").strip()
            if orig:
                deal[orig] = sales_deal_id
            self._mock_deals[deal_id] = deal
            if products:
                self._mock_product_rows[("D", deal_id)] = [dict(p) for p in products]
            created.append(deal_id)

        logger.info(
            "[MockBitrix] Created %s B2C Ops deal(s) from sales %s lead %s | ids=%s assignees=%s",
            len(created),
            sales_deal_id,
            lead_id,
            created,
            assignee_user_ids,
        )
        return created

    async def list_b2c_ops_deal_ids_for_sales(self, sales_deal_id: int) -> list[int]:
        """B2C Ops cards already created for this Sales deal (not for the lead)."""
        orig = (self.settings.bitrix_field_original_deal_id or "").strip()
        pipeline = (self.settings.bitrix_b2c_pipeline_id or "").strip()
        if not orig:
            return []
        found: list[int] = []
        for deal_id, deal in self._mock_deals.items():
            if not isinstance(deal, dict):
                continue
            if pipeline and str(deal.get("CATEGORY_ID") or "") != pipeline:
                continue
            if str(deal.get(orig) or "") != str(sales_deal_id):
                continue
            found.append(int(deal_id))
        return found

    async def attach_invoice_reference(self, deal_id: int, invoice: InvoiceReference) -> None:
        deal = await self.get_deal(deal_id)
        deal[self.settings.bitrix_field_invoice_reference] = invoice.invoice_number
        deal[self.settings.bitrix_field_invoice_url] = invoice.pdf_url or invoice.pdf_path
        self._mock_deals[deal_id] = deal
        logger.info(
            "[MockBitrix] Attached invoice %s to deal %s",
            invoice.invoice_id,
            deal_id,
        )

    async def attach_lead_payment_proof_if_empty(
        self,
        lead_id: int,
        *,
        filename: str,
        content: bytes,
    ) -> bool:
        field = self.settings.bitrix_field_complete_payment_proof
        if not field or not content:
            return False
        lead = await self.get_lead(lead_id)
        if not _is_blank(lead.get(field)):
            logger.info(
                "[MockBitrix] Payment Proof already set on lead %s — leaving as-is",
                lead_id,
            )
            return False
        lead[field] = [{"name": filename, "size": len(content)}]
        self._mock_leads[lead_id] = lead
        logger.info(
            "[MockBitrix] Attached invoice PDF as Payment Proof on lead %s | file=%s",
            lead_id,
            filename,
        )
        return True

    async def attach_lead_invoice_file_if_empty(
        self,
        lead_id: int,
        *,
        filename: str,
        content: bytes,
    ) -> bool:
        field = self.settings.bitrix_field_lead_invoice_file
        if not field or not content:
            return False
        lead = await self.get_lead(lead_id)
        if not _is_blank(lead.get(field)):
            logger.info(
                "[MockBitrix] Invoice file already set on lead %s — leaving as-is",
                lead_id,
            )
            return False
        lead[field] = [{"name": filename, "size": len(content)}]
        self._mock_leads[lead_id] = lead
        logger.info(
            "[MockBitrix] Attached invoice PDF to Invoice field on lead %s | file=%s",
            lead_id,
            filename,
        )
        return True

    async def attach_deal_next_payment_proof(
        self,
        deal_id: int,
        *,
        filename: str,
        content: bytes,
    ) -> bool:
        field = (self.settings.bitrix_field_next_payment_proof or "").strip()
        if not field or not content:
            return False
        deal = await self.get_deal(deal_id)
        deal[field] = [{"name": filename, "size": len(content)}]
        self._mock_deals[deal_id] = deal
        logger.info(
            "[MockBitrix] Attached invoice PDF as Proof of Next payment on deal %s | file=%s",
            deal_id,
            filename,
        )
        return True

    async def update_deal_payment_summary(self, deal_id: int, summary: PaymentSummary) -> None:
        deal = await self.get_deal(deal_id)
        total_code = (
            self.settings.bitrix_field_deal_total_amount
            or self.settings.bitrix_field_total_amount
            or self.settings.bitrix_field_lead_total_amount
        )
        paid_code = (
            self.settings.bitrix_field_deal_amount_paid
            or self.settings.bitrix_field_amount_paid
            or self.settings.bitrix_field_complete_paid_amount
        )
        remaining_code = (
            self.settings.bitrix_field_deal_remaining_balance
            or self.settings.bitrix_field_remaining_balance
        )
        if total_code:
            deal[total_code] = str(summary.total_amount)
        if paid_code:
            deal[paid_code] = str(summary.amount_paid)
        if remaining_code:
            deal[remaining_code] = str(summary.remaining_balance)
        if summary.payment_percentage is not None and self.settings.bitrix_field_payment_percentage:
            deal[self.settings.bitrix_field_payment_percentage] = str(summary.payment_percentage)
        if summary.payment_status and self.settings.bitrix_field_payment_status:
            deal[self.settings.bitrix_field_payment_status] = summary.payment_status
        if (
            summary.amount_paid > 0
            and self.settings.bitrix_field_deal_paid_status
        ):
            deal[self.settings.bitrix_field_deal_paid_status] = (
                self.settings.bitrix_deal_paid_status_fully_paid_enum
                if summary.payment_status == "paid" or summary.remaining_balance <= 0
                else self.settings.bitrix_deal_paid_status_partially_paid_enum
            )
        if summary.latest_transaction_id and self.settings.bitrix_field_transaction_id:
            deal[self.settings.bitrix_field_transaction_id] = summary.latest_transaction_id
        self._mock_deals[deal_id] = deal
        logger.info("[MockBitrix] Updated payment summary on deal %s", deal_id)

    async def set_deal_payment_link(self, deal_id: int, payment_url: str) -> None:
        deal = await self.get_deal(deal_id)
        link_code = (
            self.settings.bitrix_field_deal_payment_link
            or self.settings.bitrix_field_payment_link
        )
        if link_code:
            deal[link_code] = payment_url
        self._mock_deals[deal_id] = deal
        logger.info("[MockBitrix] Set payment link on deal %s: %s", deal_id, payment_url)

    async def add_timeline_comment(
        self,
        *,
        entity_type: str,
        entity_id: int,
        comment: str,
        files: list[tuple[str, bytes]] | None = None,
    ) -> int | None:
        comments = self._mock_comments.setdefault((entity_type.upper(), entity_id), [])
        comment_id = len(comments) + 1
        entry: dict[str, Any] = {"id": comment_id, "COMMENT": comment}
        if files:
            entry["FILES"] = [name for name, _ in files]
        comments.append(entry)
        logger.info(
            "[MockBitrix] Timeline comment on %s %s: %s files=%s",
            entity_type,
            entity_id,
            comment[:120],
            len(files or []),
        )
        return comment_id

    async def set_deal_stage(self, deal_id: int, stage_id: str) -> None:
        deal = await self.get_deal(deal_id)
        deal["STAGE_ID"] = stage_id
        self._mock_deals[deal_id] = deal
        logger.info("[MockBitrix] Set deal %s stage to %s", deal_id, stage_id)

    async def sync_deal_customer_details(
        self,
        deal_id: int,
        *,
        name: str | None,
        email: str | None,
        phone: str | None,
    ) -> None:
        deal = await self.get_deal(deal_id)
        if name and self.settings.bitrix_field_customer_name:
            deal[self.settings.bitrix_field_customer_name] = name
        if email and self.settings.bitrix_field_customer_email:
            deal[self.settings.bitrix_field_customer_email] = email
        if phone and self.settings.bitrix_field_customer_phone:
            deal[self.settings.bitrix_field_customer_phone] = phone
        self._mock_deals[deal_id] = deal
        logger.info("[MockBitrix] Synced customer details on deal %s", deal_id)

    async def sync_lead_student_details(
        self,
        lead_id: int,
        *,
        name: str | None,
        email: str | None,
        phone: str | None,
    ) -> None:
        lead = self._mock_leads.setdefault(lead_id, {"ID": lead_id})
        if name and self.settings.bitrix_field_complete_student_name:
            lead[self.settings.bitrix_field_complete_student_name] = name
        if email and self.settings.bitrix_field_student_mail:
            lead[self.settings.bitrix_field_student_mail] = email
        if phone and self.settings.bitrix_field_student_contact:
            lead[self.settings.bitrix_field_student_contact] = phone
        self._mock_leads[lead_id] = lead
        logger.info(
            "[MockBitrix] Synced student details on lead %s name=%s email=%s",
            lead_id,
            bool(name),
            bool(email),
        )

    async def list_product_rows(self, *, owner_type: str, owner_id: int) -> list[dict[str, Any]]:
        return list(self._mock_product_rows.get((owner_type.upper(), owner_id), []))

    async def get_catalog_min_price(self, product_id: int) -> Decimal | None:
        if product_id in self._mock_catalog_prices:
            return self._mock_catalog_prices[product_id]
        return None

    async def create_estimate(
        self,
        *,
        lead_id: int,
        title: str,
        currency: str,
        opportunity: Decimal,
        tax_value: Decimal,
        contact_id: int | None,
        product_rows: list[dict[str, Any]],
        comments: str = "",
    ) -> int:
        self._next_estimate_id += 1
        estimate_id = self._next_estimate_id
        self._mock_estimates[estimate_id] = {
            "id": estimate_id,
            "title": title,
            "leadId": lead_id,
            "contactId": contact_id,
            "currencyId": currency,
            "opportunity": str(opportunity),
            "taxValue": str(tax_value),
            "comments": comments,
        }
        self._mock_product_rows[("Q", estimate_id)] = [dict(row) for row in product_rows]
        logger.info(
            "[MockBitrix] Created estimate %s for lead %s opportunity=%s %s",
            estimate_id,
            lead_id,
            opportunity,
            currency,
        )
        return estimate_id

    async def update_estimate(
        self,
        estimate_id: int,
        *,
        currency: str,
        opportunity: Decimal,
        tax_value: Decimal,
        product_rows: list[dict[str, Any]],
        comments: str | None = None,
    ) -> None:
        estimate = self._mock_estimates.get(estimate_id)
        if estimate is None:
            estimate = {"id": estimate_id}
            self._mock_estimates[estimate_id] = estimate
        estimate["currencyId"] = currency
        estimate["opportunity"] = str(opportunity)
        estimate["taxValue"] = str(tax_value)
        if comments is not None:
            estimate["comments"] = comments
        self._mock_product_rows[("Q", estimate_id)] = [dict(row) for row in product_rows]
        logger.info(
            "[MockBitrix] Updated estimate %s opportunity=%s %s rows=%s",
            estimate_id,
            opportunity,
            currency,
            len(product_rows),
        )

    async def update_lead_fields(self, lead_id: int, fields: dict[str, Any]) -> None:
        lead = self._mock_leads.setdefault(lead_id, {"ID": lead_id})
        lead.update(fields)
        logger.info("[MockBitrix] Updated lead %s fields=%s", lead_id, list(fields))

    async def set_lead_product_rows(
        self, lead_id: int, product_rows: list[dict[str, Any]]
    ) -> None:
        self._mock_product_rows[("L", lead_id)] = [dict(row) for row in product_rows]
        logger.info(
            "[MockBitrix] Set lead %s product rows=%s", lead_id, len(product_rows)
        )

    async def copy_lead_products_to_deal(self, lead_id: int, deal_id: int) -> int:
        rows = list(self._mock_product_rows.get(("L", lead_id), []))
        if not rows:
            return 0
        self._mock_product_rows[("D", deal_id)] = [dict(row) for row in rows]
        logger.info(
            "[MockBitrix] Copied %s product rows from lead %s to deal %s",
            len(rows),
            lead_id,
            deal_id,
        )
        return len(rows)

    async def copy_lead_payment_fields_to_deal(
        self,
        lead_id: int,
        deal_id: int,
        context: dict[str, Any] | None = None,
    ) -> int:
        lead = await self.get_lead(lead_id)
        fields = build_deal_payment_fields_from_lead(self.settings, lead, context)
        if not fields:
            return 0
        deal = self._mock_deals.setdefault(deal_id, {"ID": deal_id})
        deal.update(fields)
        self._mock_deals[deal_id] = deal
        logger.info(
            "[MockBitrix] Copied %s payment fields from lead %s to deal %s",
            len(fields),
            lead_id,
            deal_id,
        )
        return len(fields)

    async def copy_missing_lead_files_to_deal(self, lead_id: int, deal_id: int) -> list[str]:
        lead = await self.get_lead(lead_id)
        deal = self._mock_deals.setdefault(deal_id, {"ID": deal_id})
        added: list[str] = []
        for lead_code, deal_code, _multiple, label in _lead_deal_file_pairs(self.settings):
            if lead.get(lead_code) and not deal.get(deal_code):
                deal[deal_code] = lead[lead_code]
                added.append(label)
        return added

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        return self._mock_users.get(user_id)

    async def resolve_manager_for_user(self, user_id: int) -> dict[str, Any] | None:
        user = await self.get_user(user_id)
        if not user:
            return None
        departments = user.get("UF_DEPARTMENT") or []
        if not isinstance(departments, list):
            departments = [departments]
        for dept in departments:
            try:
                dept_id = int(dept)
            except (TypeError, ValueError):
                continue
            for manager_id in self._mock_department_managers.get(dept_id, []):
                if manager_id == user_id:
                    continue
                manager = await self.get_user(manager_id)
                if manager and manager.get("EMAIL"):
                    return manager
        return None

    async def find_department_id_by_name(self, name: str) -> int | None:
        needle = (name or "").strip().casefold()
        if not needle:
            return None
        for dept_id, dept in self._mock_departments.items():
            if str(dept.get("NAME") or "").strip().casefold() == needle:
                return int(dept_id)
        return None

    async def list_department_employees(
        self, department_id: int
    ) -> list[dict[str, Any]]:
        field = (
            self.settings.bitrix_field_user_handling_department or "UF_USR_1790154777183"
        ).strip()
        out: list[dict[str, Any]] = []
        for user in self._mock_users.values():
            depts = user.get("UF_DEPARTMENT") or []
            if not isinstance(depts, list):
                depts = [depts]
            try:
                ids = {int(d) for d in depts}
            except (TypeError, ValueError):
                continue
            if int(department_id) not in ids:
                continue
            if user.get("ACTIVE") is False:
                continue
            hand_raw = user.get(field)
            hand_id: int | None = None
            if hand_raw not in (None, "", [], {}):
                try:
                    hand_id = int(hand_raw)
                except (TypeError, ValueError):
                    hand_id = None
            out.append(
                {
                    "id": int(user["ID"]),
                    "name": f"{user.get('NAME') or ''} {user.get('LAST_NAME') or ''}".strip(),
                    "email": user.get("EMAIL"),
                    "active": True,
                    "handling_department": hand_id,
                }
            )
        out.sort(key=lambda row: row["id"])
        return out

    async def list_b2c_ops_employees(self) -> list[dict[str, Any]]:
        dept_ids = self._b2c_ops_department_ids()
        if not dept_ids:
            name = (self.settings.bitrix_b2c_ops_department_name or "").strip()
            found = await self.find_department_id_by_name(name) if name else None
            if found:
                dept_ids = [found]
        if not dept_ids:
            logger.warning(
                "[MockBitrix] B2C Ops department not found | name=%r id=%r",
                self.settings.bitrix_b2c_ops_department_name,
                self.settings.bitrix_b2c_ops_department_id,
            )
            return []
        merged: dict[int, dict[str, Any]] = {}
        for dept_id in dept_ids:
            for emp in await self.list_department_employees(dept_id):
                merged[int(emp["id"])] = emp
        return [merged[i] for i in sorted(merged)]

    def _b2c_ops_department_ids(self) -> list[int]:
        raw = (self.settings.bitrix_b2c_ops_department_id or "").strip()
        if not raw:
            return []
        out: list[int] = []
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                out.append(int(part))
            except ValueError:
                continue
        return out

    async def find_user_id_by_handling_department(
        self, handling_dept_enum_id: int
    ) -> int | None:
        """First active B2C - Student Support user with this Handiling Department."""
        employees = await self.list_b2c_ops_employees()
        target = int(handling_dept_enum_id)
        for emp in employees:
            if emp.get("handling_department") == target:
                return int(emp["id"])
        return None

    async def send_mail(
        self,
        *,
        to_email: str,
        subject: str,
        body: str,
        from_email: str | None = None,
    ) -> bool:
        sender = from_email or self.settings.bitrix_mail_from or "noreply@bitrix.local"
        self._mock_mail_sent.append(
            {"from": sender, "to": to_email, "subject": subject, "body": body}
        )
        logger.info("[MockBitrix] Mail '%s' to %s from %s", subject, to_email, sender)
        return True

    # ── order cards (Finance, Balance Due, ... of a split order) ──────────────
    async def find_deals(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        """Deals whose fields equal every value in `filters`, oldest first."""
        out = [
            dict(d) for d in self._mock_deals.values()
            if all(str(d.get(k)) == str(v) for k, v in filters.items())
        ]
        return sorted(out, key=lambda d: int(d["ID"]))

    async def update_deal_fields(self, deal_id: int, fields: dict[str, Any]) -> None:
        self._mock_deals.setdefault(int(deal_id), {"ID": int(deal_id)}).update(fields)

    # ── cross-sell leads ─────────────────────────────────────────────────────
    async def get_lead_field_meta(self) -> dict[str, dict[str, Any]]:
        return dict(getattr(self, "_mock_lead_field_meta", {}) or {})

    async def add_lead(self, fields: dict[str, Any]) -> int:
        self._next_lead_id = getattr(self, "_next_lead_id", 600000) + 1
        lead_id = self._next_lead_id
        self._mock_leads[lead_id] = {"ID": lead_id, **{k: v for k, v in fields.items() if v not in (None, "")}}
        return lead_id

    async def find_lead_ids_by_field(self, code: str, value: str) -> list[int]:
        return [int(i) for i, lead in self._mock_leads.items() if str(lead.get(code) or "") == str(value)]

    async def lead_file_payloads(self, lead: dict[str, Any]) -> dict[str, Any]:
        return {}

    async def list_timeline_comments(self, *, entity_type: str, entity_id: int) -> list[dict[str, Any]]:
        return [dict(c) for c in self._mock_comments.get((entity_type.upper(), int(entity_id)), [])]

    async def download_timeline_file(self, file_meta: dict[str, Any]) -> tuple[str, bytes] | None:
        name = str(file_meta.get("name") or "file")
        return name, b"mock"

    # ── AM card of a returning student ───────────────────────────────────────
    async def list_deals_in_category(
        self, *, category_id: str, contact_id: int
    ) -> list[dict[str, Any]]:
        return [
            dict(d)
            for d in self._mock_deals.values()
            if str(d.get("CATEGORY_ID")) == str(category_id)
            and str(d.get("CONTACT_ID")) == str(contact_id)
        ]

    async def add_timeline_note(self, deal_id: int, *, title: str, text: str) -> None:
        notes = getattr(self, "_mock_timeline_notes", [])
        notes.append({"deal_id": int(deal_id), "title": title, "text": text})
        self._mock_timeline_notes = notes

    async def add_deal_todo(
        self, deal_id: int, *, title: str, description: str, responsible_id: Any, deadline: str
    ) -> None:
        todos = getattr(self, "_mock_todos", [])
        todos.append({"deal_id": int(deal_id), "title": title, "responsible_id": responsible_id})
        self._mock_todos = todos

    # ── cards made by the app (one per course) ───────────────────────────────
    async def add_deal(self, fields: dict[str, Any]) -> int:
        self._next_card_id = getattr(self, "_next_card_id", 700000) + 1
        deal_id = self._next_card_id
        self._mock_deals[deal_id] = {
            "ID": deal_id,
            **{k: v for k, v in fields.items() if v not in (None, "")},
        }
        return deal_id

    async def find_deal_ids_by_field(self, code: str, value: str) -> list[int]:
        return [
            int(deal_id)
            for deal_id, deal in self._mock_deals.items()
            if str(deal.get(code) or "") == str(value)
        ]

    async def set_deal_rows(self, deal_id: int, rows: list[dict[str, Any]]) -> None:
        self._mock_product_rows[("D", int(deal_id))] = [dict(r) for r in rows]

    async def file_payloads_from_lead(self, lead: dict[str, Any]) -> dict[str, Any]:
        return {}

    async def get_entity_enum_ids(self, entity: str) -> dict[str, dict[str, str]]:
        """{field_code: {label_lower: option_id}} for the admission choice fields."""
        from app.services.admission_fields import FIELDS

        out: dict[str, dict[str, str]] = {}
        for spec in FIELDS:
            if spec.kind != "select":
                continue
            code = spec.lead_code if entity == "lead" else spec.deal_code
            out[code] = {
                option.lower(): f"{entity}-{spec.key}-{index}"
                for index, option in enumerate(spec.options)
            }
        return out

    async def notify_user(self, *, user_id: int, message: str) -> bool:
        self._mock_notifications.append({"user_id": user_id, "message": message})
        logger.info("[MockBitrix] Notification to user %s", user_id)
        return True

    def extract_lead_amount(self, lead: dict[str, Any]) -> Decimal:
        return extract_amount(lead, self.settings.bitrix_field_lead_amount)

    def extract_customer_details(self, lead: dict[str, Any]) -> tuple[str | None, str | None]:
        return parse_lead_customer_details(
            lead,
            client_email_field=self.settings.bitrix_field_client_email,
            fallback_email_field=self.settings.bitrix_field_customer_email,
        )

    async def resolve_customer_details(
        self, lead: dict[str, Any]
    ) -> tuple[str | None, str | None]:
        """Prefer Contact card email over lead 'Email domains' UF."""
        email, name = self.extract_customer_details(lead)
        contact_id = _contact_id_from_lead(lead)
        if not contact_id:
            return email, name
        contact = await self.get_contact(contact_id)
        if not contact:
            return email, name
        contact_email, contact_name = parse_contact_customer_details(contact)
        # Contact card wins for email when present (Email domains is often empty).
        if contact_email:
            email = contact_email
        if not name and contact_name:
            name = contact_name
        return email, name


class RealBitrixClient:
    """Real Bitrix24 REST client — replace mock when credentials are configured."""

    def __init__(self, settings: Settings | None = None):
        self.settings = settings or get_settings()
        self.base_url = self.settings.bitrix24_webhook_url.rstrip("/") + "/"
        self._min_price_type_id: int | None = None
        self._min_price_type_resolved: bool = False

    async def _resolve_min_price_type_id(self) -> int | None:
        if self._min_price_type_resolved:
            return self._min_price_type_id
        self._min_price_type_resolved = True
        try:
            listed = await self._call(
                "catalog.priceType.list",
                {
                    "select": ["id", "name", "xmlId", "base"],
                    "order": {"id": "ASC"},
                },
            )
            types = listed.get("priceTypes") or listed.get("result") or []
            if isinstance(types, dict):
                types = types.get("priceTypes") or []
            if not isinstance(types, list):
                types = []
            type_id = resolve_catalog_min_price_type_id(
                types,
                xml_ids=self.settings.bitrix_catalog_min_price_type_xml_ids,
                names=self.settings.bitrix_catalog_min_price_type_names,
            )
            self._min_price_type_id = type_id
            if type_id:
                logger.info(
                    "Catalog MIN_PRICE type resolved | catalogGroupId=%s "
                    "xml_ids=%s names=%s",
                    type_id,
                    self.settings.bitrix_catalog_min_price_type_xml_ids,
                    self.settings.bitrix_catalog_min_price_type_names,
                )
            else:
                logger.warning(
                    "Catalog MIN_PRICE type not found among %s price type(s) | "
                    "wanted xml=%s names=%s — minimum-price gate will treat "
                    "products as missing catalog floor (not retail/BASE)",
                    len(types),
                    self.settings.bitrix_catalog_min_price_type_xml_ids,
                    self.settings.bitrix_catalog_min_price_type_names,
                )
        except Exception:
            logger.exception("catalog.priceType.list failed while resolving MIN_PRICE")
            self._min_price_type_id = None
        return self._min_price_type_id

    async def _call(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.settings.bitrix24_webhook_url:
            raise RuntimeError("BITRIX24_WEBHOOK_URL is not configured")

        url = f"{self.base_url}{method}"
        # Connect timeouts are common from Railway → Bitrix; keep connect short and
        # retry once so a single blip does not fail the whole payment flow.
        timeout = httpx.Timeout(connect=12.0, read=30.0, write=30.0, pool=12.0)
        last_exc: Exception | None = None
        for attempt in range(2):
            try:
                response = await shared_client().post(
                    url, json=params or {}, timeout=timeout
                )
                break
            except STALE_CONNECTION_ERRORS as exc:
                last_exc = exc
                if attempt == 0:
                    logger.warning(
                        "Bitrix %s transport blip (%s); retrying once",
                        method,
                        type(exc).__name__,
                    )
                    continue
                raise BitrixApiError(
                    method,
                    status_code=0,
                    code="connect_timeout",
                    description=(
                        f"Could not reach Bitrix ({type(exc).__name__}). "
                        "Check BITRIX24_WEBHOOK_URL and Bitrix/network availability."
                    ),
                ) from exc
        else:
            raise BitrixApiError(
                method,
                status_code=0,
                code="connect_timeout",
                description=str(last_exc or "unreachable"),
            )

        try:
            payload = response.json()
        except ValueError:
            payload = {}

        # Bitrix returns the useful reason (insufficient_scope, ERROR_METHOD_NOT_FOUND…)
        # in the body, so never surface a bare HTTP status.
        if isinstance(payload, dict) and payload.get("error"):
            raise BitrixApiError(
                method,
                status_code=response.status_code,
                code=str(payload.get("error")),
                description=str(payload.get("error_description") or ""),
            )
        if response.is_error:
            raise BitrixApiError(
                method,
                status_code=response.status_code,
                code="http_error",
                description=response.text[:300],
            )

        result = payload.get("result", payload)
        return result if isinstance(result, dict) else {"result": result}

    @staticmethod
    def _scalar(result: dict[str, Any]) -> Any:
        """_call wraps non-dict REST results as {"result": value}; unwrap them."""
        if isinstance(result, dict) and set(result) == {"result"}:
            return result["result"]
        return result

    async def get_lead(self, lead_id: int) -> dict[str, Any]:
        return await self._call("crm.lead.get", {"id": lead_id})

    async def trigger_lead_lost(self, lead_id: int) -> bool:
        """Run the Deal Lost stage's "Track inbound webhook" trigger. False when not set."""
        code = _trigger_code(self.settings.bitrix_lead_lost_trigger_code)
        if not code:
            return False
        response = await self._call(
            "crm.automation.trigger", {"target": f"LEAD_{lead_id}", "code": code}
        )
        return self._scalar(response) is True

    async def trigger_deal(self, deal_id: int, code: str) -> bool:
        """Run a deal stage's "Track inbound webhook" trigger. False when not set or
        Bitrix did not run it."""
        code = _trigger_code(code)
        if not code:
            return False
        response = await self._call(
            "crm.automation.trigger", {"target": f"DEAL_{deal_id}", "code": code}
        )
        return self._scalar(response) is True

    async def trigger_invoice_sent(self, lead_id: int) -> bool:
        """Invoke Bitrix Track inbound webhook after first invoice delivery."""
        template = (self.settings.bitrix_invoice_sent_trigger_url or "").strip()
        if not template:
            logger.warning(
                "Bitrix invoice-sent trigger skipped: URL is not configured | lead=%s",
                lead_id,
            )
            return False
        if lead_id <= 0:
            raise ValueError("A positive Bitrix lead id is required")

        # The generated URL supplies the trigger's unique code. Invoke the
        # documented method through our existing CRM-scoped webhook instead of
        # calling the generated webhook credential directly; some portals return
        # a misleading 404 "Method not found" for that direct URL.
        from urllib.parse import parse_qs, urlparse

        code = (parse_qs(urlparse(template).query).get("code") or [""])[0].strip()
        if not code:
            raise ValueError(
                "BITRIX_INVOICE_SENT_TRIGGER_URL is missing its code parameter"
            )

        try:
            lead_before = await self.get_lead(lead_id)
        except BitrixApiError as exc:
            lead_before = {}
            logger.warning(
                "Could not read lead before invoice-sent trigger; continuing | "
                "lead=%s code=%s detail=%s",
                lead_id,
                code,
                exc,
            )
        status_before = str(lead_before.get("STATUS_ID") or "")
        paid_status = lead_before.get(
            self.settings.bitrix_field_complete_paid_status
        )
        logger.info(
            "Calling Bitrix invoice-sent automation | lead=%s target=LEAD_%s "
            "code=%s status_before=%s paid_status=%s payment_proof=%s invoice_file=%s",
            lead_id,
            lead_id,
            code,
            status_before or None,
            paid_status,
            not _is_blank(
                lead_before.get(self.settings.bitrix_field_complete_payment_proof)
            ),
            not _is_blank(
                lead_before.get(self.settings.bitrix_field_lead_invoice_file)
            ),
        )

        response = await self._call(
            "crm.automation.trigger",
            {
                "target": f"LEAD_{lead_id}",
                "code": code,
            },
        )
        activated = self._scalar(response) is True
        if not activated:
            logger.error(
                "Bitrix invoice-sent automation was NOT activated | "
                "lead=%s target=LEAD_%s code=%s status=%s api_result=%r. "
                "Check that Track inbound webhook is active on a reachable lead stage "
                "and that its current generated code matches BITRIX_INVOICE_SENT_TRIGGER_URL.",
                lead_id,
                lead_id,
                code,
                status_before or None,
                self._scalar(response),
            )
            return False

        try:
            lead_after = await self.get_lead(lead_id)
        except BitrixApiError as exc:
            logger.info(
                "Bitrix invoice-sent trigger activated; lead is no longer readable "
                "(it may already be converted) | lead=%s code=%s detail=%s",
                lead_id,
                code,
                exc,
            )
            return True

        status_after = str(lead_after.get("STATUS_ID") or "")
        if status_after == status_before:
            logger.warning(
                "Bitrix accepted invoice-sent trigger but lead stage is unchanged | "
                "lead=%s code=%s status=%s. Check the trigger's destination stage, "
                "automation conditions, and whether the trigger is enabled.",
                lead_id,
                code,
                status_after or None,
            )
        else:
            logger.info(
                "Bitrix invoice-sent trigger activated | lead=%s code=%s "
                "status_before=%s status_after=%s",
                lead_id,
                code,
                status_before or None,
                status_after or None,
            )
        return True

    async def get_contact(self, contact_id: int) -> dict[str, Any] | None:
        try:
            result = await self._call("crm.contact.get", {"id": contact_id})
        except Exception:
            logger.exception("crm.contact.get failed for contact %s", contact_id)
            return None
        return result if isinstance(result, dict) and result.get("ID") else None

    async def get_lead_userfield_enum_map(self, field_name: str) -> dict[str, str]:
        """Return {enum_id: label_lower} for a lead UF enumeration field (cached)."""
        if not field_name:
            return {}
        cache: dict[str, dict[str, str]] = getattr(self, "_uf_enum_cache", {})
        if not hasattr(self, "_uf_enum_cache"):
            self._uf_enum_cache = cache
        if field_name in cache:
            return cache[field_name]

        result = await self._call(
            "crm.lead.userfield.list",
            {"filter": {"FIELD_NAME": field_name}},
        )
        rows: Any = result
        if isinstance(result, dict) and "result" in result:
            rows = result.get("result")
        if not isinstance(rows, list):
            rows = [rows] if rows else []

        labels: dict[str, str] = {}
        for row in rows:
            if not isinstance(row, dict):
                continue
            for item in row.get("LIST") or []:
                if not isinstance(item, dict):
                    continue
                enum_id = str(item.get("ID") or "").strip()
                value = str(item.get("VALUE") or "").strip().lower()
                if enum_id and value:
                    labels[enum_id] = value

        cache[field_name] = labels
        logger.info(
            "Loaded Bitrix lead userfield enums | field=%s count=%s",
            field_name,
            len(labels),
        )
        return labels

    async def get_deal(self, deal_id: int) -> dict[str, Any]:
        return await self._call("crm.deal.get", {"id": deal_id})

    async def list_deals_by_contact(self, contact_id: int) -> list[dict[str, Any]]:
        result = await self._call(
            "crm.deal.list",
            {
                "filter": {"CONTACT_ID": contact_id},
                "select": ["ID", "TITLE", "LEAD_ID", "CONTACT_ID", "CATEGORY_ID", "STAGE_ID"],
                "order": {"ID": "DESC"},
                "start": 0,
            },
        )
        raw = self._scalar(result)
        if not isinstance(raw, list):
            return []
        return [row for row in raw if isinstance(row, dict)]

    async def list_leads_by_contact(self, contact_id: int) -> list[dict[str, Any]]:
        result = await self._call(
            "crm.lead.list",
            {
                "filter": {"CONTACT_ID": contact_id},
                "select": ["ID", "TITLE", "STATUS_ID", "CONTACT_ID", "DATE_CREATE"],
                "order": {"ID": "DESC"},
                "start": 0,
            },
        )
        raw = self._scalar(result)
        if not isinstance(raw, list):
            return []
        return [row for row in raw if isinstance(row, dict)]

    async def find_sales_deal_id_for_lead(self, lead_id: int) -> int | None:
        """Lookup only — does not convert. Lists deals with LEAD_ID and prefers Sales pipeline."""
        return await self._find_sales_deal_for_lead(lead_id, self._sales_pipeline_id())

    async def convert_lead_to_sales_deal(self, lead_id: int, context: dict[str, Any]) -> int:
        """Fill Complete-lead form fields (empty only), convert like the Bitrix UI, Sales deal."""
        await self.prepare_lead_for_complete_conversion(lead_id, context)
        pipeline_id = self._sales_pipeline_id()

        # Prefer native convert (creates contact/company/deal + CONVERTED like the UI).
        try:
            result = await self._call(
                "crm.lead.convert",
                {
                    "id": lead_id,
                    "params": {"DEAL": {"CATEGORY_ID": pipeline_id}},
                },
            )
            deal_ids = result.get("DEAL") or []
            if deal_ids:
                deal_id = int(deal_ids[0] if isinstance(deal_ids, list) else deal_ids)
                try:
                    await self._ensure_lead_converted(lead_id, context)
                except Exception:
                    logger.exception(
                        "Lead %s convert created deal %s but Complete-lead STATUS_ID failed",
                        lead_id,
                        deal_id,
                    )
                await self.copy_lead_products_to_deal(lead_id, deal_id)
                await self.copy_lead_payment_fields_to_deal(lead_id, deal_id, context)
                await self._propagate_sales_fields_to_cloned_deals(
                    deal_id, lead_id, context
                )
                logger.info(
                    "Converted lead %s via crm.lead.convert to Sales deal %s pipeline=%s",
                    lead_id,
                    deal_id,
                    pipeline_id,
                )
                return deal_id
        except BitrixApiError as exc:
            if not self._is_missing_method(exc):
                logger.warning(
                    "crm.lead.convert failed for lead %s (%s: %s) — "
                    "falling back to Complete-lead STATUS_ID + Sales deal",
                    lead_id,
                    exc.code,
                    exc.description,
                )
            else:
                logger.warning(
                    "crm.lead.convert unavailable (%s) — Complete-lead STATUS_ID + Sales deal | lead_id=%s",
                    exc.code,
                    lead_id,
                )

        # UI-style fallback: submit Complete-lead fields + STATUS_ID=CONVERTED together,
        # then attach/create the Sales-pipeline deal.
        try:
            await self._ensure_lead_converted(lead_id, context)
        except Exception:
            logger.exception(
                "Complete-lead CONVERTED failed for lead %s — still creating/finding Sales deal",
                lead_id,
            )
        existing = await self._find_sales_deal_for_lead(lead_id, pipeline_id)
        if existing:
            await self.copy_lead_products_to_deal(lead_id, existing)
            await self.copy_lead_payment_fields_to_deal(lead_id, existing, context)
            await self._propagate_sales_fields_to_cloned_deals(
                existing, lead_id, context
            )
            logger.info(
                "Lead %s already has Sales deal %s after CONVERTED — reusing",
                lead_id,
                existing,
            )
            return existing
        deal_id = await self._create_sales_deal_from_lead(
            lead_id, pipeline_id, context
        )
        await self.copy_lead_products_to_deal(lead_id, deal_id)
        # Safety net if create-time files/scalars were dropped; skips non-empty file UFs.
        await self.copy_lead_payment_fields_to_deal(lead_id, deal_id, context)
        await self._propagate_sales_fields_to_cloned_deals(deal_id, lead_id, context)
        return deal_id

    async def prepare_lead_for_complete_conversion(
        self, lead_id: int, context: dict[str, Any]
    ) -> dict[str, Any]:
        """Fill empty Complete-lead form fields from lead card + payment context."""
        if not self.settings.bitrix_complete_lead_autofill_enabled:
            return {}
        lead = await self.get_lead(lead_id)
        enriched = dict(context or {})

        # Pull product rows from the lead card so totals/names can fill empties.
        try:
            rows = await self.list_product_rows(owner_type="L", owner_id=lead_id)
        except Exception:
            logger.exception("Could not list lead %s products for Complete-lead autofill", lead_id)
            rows = []
        if rows:
            names: list[str] = []
            total = Decimal("0.00")
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = (
                    row.get("productName")
                    or row.get("PRODUCT_NAME")
                    or row.get("name")
                    or ""
                )
                if name:
                    names.append(str(name))
                raw_price = row.get("price") if "price" in row else row.get("PRICE")
                raw_qty = row.get("quantity") if "quantity" in row else row.get("QUANTITY") or 1
                try:
                    price = Decimal(str(raw_price or "0").replace(",", "").split("|")[0])
                    qty = Decimal(str(raw_qty or "1").replace(",", ""))
                    total += price * qty
                except Exception:
                    continue
            if names and not enriched.get("product_names"):
                enriched["product_names"] = ", ".join(names[:5])
            if names and not enriched.get("course_title"):
                enriched["course_title"] = names[0]
            if total > 0 and not enriched.get("product_total"):
                enriched["product_total"] = str(total.quantize(Decimal("0.01")))
            if total > 0 and not enriched.get("total_amount"):
                enriched["total_amount"] = str(total.quantize(Decimal("0.01")))

        fields = build_complete_lead_autofill_fields(self.settings, lead, enriched)
        if not fields:
            logger.info(
                "Complete lead autofill skipped for lead %s — required fields already set",
                lead_id,
            )
            return {}
        await self.update_lead_fields(lead_id, fields)
        logger.info(
            "Prepared Complete lead fields for lead %s | filled=%s",
            lead_id,
            list(fields),
        )
        return fields

    async def _ensure_lead_converted(
        self, lead_id: int, context: dict[str, Any] | None = None
    ) -> bool:
        """Move lead to CONVERTED with any still-empty Complete-lead fields (UI form submit).

        Returns True when the lead is CONVERTED afterwards. Raises BitrixApiError on API failure
        so callers can see why Complete-lead did not move in the UI.
        """
        lead = await self.get_lead(lead_id)
        if str(lead.get("STATUS_ID") or "").upper() == "CONVERTED":
            return True
        fields: dict[str, Any] = {}
        if self.settings.bitrix_complete_lead_autofill_enabled:
            fields = build_complete_lead_autofill_fields(
                self.settings, lead, context or {}
            )
        fields["STATUS_ID"] = "CONVERTED"
        try:
            await self._call("crm.lead.update", {"id": lead_id, "fields": fields})
        except BitrixApiError:
            logger.exception(
                "Lead %s could not be moved to CONVERTED (Complete lead) | attempted_fields=%s",
                lead_id,
                [k for k in fields if k != "STATUS_ID"],
            )
            raise
        refreshed = await self.get_lead(lead_id)
        status = str(refreshed.get("STATUS_ID") or "").upper()
        if status != "CONVERTED":
            logger.error(
                "Lead %s STATUS_ID still %r after Complete-lead update — UI will stay on Generate Payment",
                lead_id,
                refreshed.get("STATUS_ID"),
            )
            return False
        logger.info(
            "Lead %s moved to CONVERTED (Complete lead) | extra_fields=%s",
            lead_id,
            [k for k in fields if k != "STATUS_ID"],
        )
        return True

    async def ensure_lead_converted(
        self, lead_id: int, context: dict[str, Any] | None = None
    ) -> bool:
        return await self._ensure_lead_converted(lead_id, context)

    async def _find_sales_deal_for_lead(self, lead_id: int, pipeline_id: int) -> int | None:
        try:
            result = await self._call(
                "crm.deal.list",
                {
                    "filter": {"LEAD_ID": lead_id},
                    "select": ["ID", "CATEGORY_ID", "LEAD_ID"],
                    "order": {"ID": "DESC"},
                },
            )
        except Exception:
            logger.exception("Could not list deals for lead %s", lead_id)
            return None

        raw = self._scalar(result)
        rows: list[Any]
        if isinstance(raw, list):
            rows = raw
        elif isinstance(raw, dict):
            rows = [raw] if raw.get("ID") or raw.get("id") else list(raw.values())
        else:
            rows = []

        sales: list[int] = []
        others: list[int] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                deal_id = int(row.get("ID") or row.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if deal_id <= 0:
                continue
            try:
                cat = int(row.get("CATEGORY_ID") or 0)
            except (TypeError, ValueError):
                cat = 0
            if cat == pipeline_id:
                sales.append(deal_id)
            else:
                others.append(deal_id)
        if sales:
            return sales[0]
        # Bitrix auto-deal from CONVERTED may land on default pipeline — retarget to Sales.
        if others:
            deal_id = others[0]
            try:
                await self._call(
                    "crm.deal.update",
                    {"id": deal_id, "fields": {"CATEGORY_ID": pipeline_id}},
                )
                logger.info(
                    "Moved deal %s for lead %s onto Sales pipeline %s",
                    deal_id,
                    lead_id,
                    pipeline_id,
                )
                return deal_id
            except Exception:
                logger.exception(
                    "Could not move deal %s to Sales pipeline %s", deal_id, pipeline_id
                )
                return deal_id
        return None

    def _sales_pipeline_id(self) -> int:
        raw = str(self.settings.bitrix_sales_pipeline_id or "16").strip()
        try:
            return int(raw)
        except ValueError:
            logger.warning("Invalid BITRIX_SALES_PIPELINE_ID=%r — using 16 (Sales)", raw)
            return 16

    @staticmethod
    def _is_missing_method(exc: BitrixApiError) -> bool:
        blob = f"{exc.code} {exc.description}".lower()
        return "not_found" in blob or "method not found" in blob

    async def _create_sales_deal_from_lead(
        self,
        lead_id: int,
        pipeline_id: int,
        context: dict[str, Any] | None = None,
    ) -> int:
        """Create Sales deal with payment/Complete UFs + invoice files in the same crm.deal.add.

        Bitrix pipeline-clone robots fire on create and only snapshot fields present at
        add-time; a follow-up crm.deal.update is too late for Finance/other clones.
        """
        lead = await self.get_lead(lead_id)
        enriched = dict(context or {})
        enriched.setdefault("lead_id", lead_id)
        fields: dict[str, Any] = {
            "TITLE": lead.get("TITLE") or f"Sales - Lead {lead_id}",
            "CATEGORY_ID": pipeline_id,
            "OPPORTUNITY": lead.get("OPPORTUNITY"),
            "CURRENCY_ID": lead.get("CURRENCY_ID") or self.settings.default_currency,
            "ASSIGNED_BY_ID": lead.get("ASSIGNED_BY_ID"),
            "LEAD_ID": lead_id,
        }
        contact_id = lead.get("CONTACT_ID")
        if contact_id not in (None, "", "0", 0):
            fields["CONTACT_ID"] = contact_id
        company_id = lead.get("COMPANY_ID")
        if company_id not in (None, "", "0", 0):
            fields["COMPANY_ID"] = company_id

        payment_fields = build_deal_payment_fields_from_lead(
            self.settings, lead, enriched
        )
        fields.update(payment_fields)
        file_fields = await self._file_payloads_for_deal_from_lead(lead)
        fields.update(file_fields)

        result = await self._call(
            "crm.deal.add",
            {
                "fields": {
                    key: value for key, value in fields.items() if value not in (None, "")
                }
            },
        )
        deal_id = int(self._scalar(result))
        await self._ensure_lead_converted(lead_id, {})
        logger.info(
            "Created Sales deal %s from lead %s pipeline=%s "
            "(crm.deal.add with %s payment fields, %s file fields)",
            deal_id,
            lead_id,
            pipeline_id,
            len([k for k in payment_fields if str(k).startswith("UF_")]),
            list(file_fields),
        )
        return deal_id

    async def _file_payloads_for_deal_from_lead(
        self, lead: dict[str, Any]
    ) -> dict[str, Any]:
        """Build deal file UF payloads (Payment Proof + Invoice) from lead file UFs."""
        import base64

        pairs = [
            (
                self.settings.bitrix_field_complete_payment_proof,
                self.settings.bitrix_field_deal_payment_proof,
                False,
            ),
            (
                self.settings.bitrix_field_lead_invoice_file,
                self.settings.bitrix_field_deal_invoice_file,
                True,
            ),
        ]
        out: dict[str, Any] = {}
        for lead_code, deal_code, multiple in pairs:
            lead_code = (lead_code or "").strip()
            deal_code = (deal_code or "").strip()
            if not lead_code or not deal_code:
                continue
            raw = lead.get(lead_code)
            if _is_blank(raw):
                continue
            payloads: list[dict[str, list[str]]] = []
            for entry in self._iter_crm_file_entries(raw):
                downloaded = await self._download_bitrix_file_bytes(entry)
                if not downloaded:
                    continue
                filename, content = downloaded
                payloads.append(
                    {
                        "fileData": [
                            filename,
                            base64.b64encode(content).decode("ascii"),
                        ]
                    }
                )
            if not payloads:
                logger.warning(
                    "No downloadable lead files for deal create field %s (from %s)",
                    deal_code,
                    lead_code,
                )
                continue
            out[deal_code] = payloads if multiple else payloads[0]
        return out

    async def _file_payloads_for_b2c_from_sales_or_lead(
        self,
        sales: dict[str, Any],
        lead: dict[str, Any],
    ) -> dict[str, Any]:
        """Payment Proof + Invoice for new B2C cards: Sales deal files, else lead."""
        import base64

        out: dict[str, Any] = {}
        for deal_code, multiple in (
            (self.settings.bitrix_field_deal_payment_proof, False),
            (self.settings.bitrix_field_deal_invoice_file, True),
        ):
            deal_code = (deal_code or "").strip()
            if not deal_code:
                continue
            raw = sales.get(deal_code) if sales else None
            if _is_blank(raw):
                continue
            payloads: list[dict[str, list[str]]] = []
            for entry in self._iter_crm_file_entries(raw):
                downloaded = await self._download_bitrix_file_bytes(entry)
                if not downloaded:
                    continue
                filename, content = downloaded
                payloads.append(
                    {
                        "fileData": [
                            filename,
                            base64.b64encode(content).decode("ascii"),
                        ]
                    }
                )
            if payloads:
                out[deal_code] = payloads if multiple else payloads[0]
        if out:
            return out
        return await self._file_payloads_for_deal_from_lead(lead or {})

    async def _propagate_sales_fields_to_cloned_deals(
        self,
        sales_deal_id: int,
        lead_id: int,
        context: dict[str, Any] | None = None,
    ) -> int:
        """Push payment/invoice/products from Sales onto Bitrix-cloned deals.

        Pipeline robots often clone Sales immediately with only TITLE/OPPORTUNITY.
        We copy from the fully populated Sales deal (not the lead) so invoice files
        and payment UFs land on Finance/other clones even if the lead is gone.

        Retries once after a short delay because clone robots may finish after add.
        """
        import asyncio
        import base64

        orig = (self.settings.bitrix_field_original_deal_id or "").strip()
        if not orig:
            return 0

        try:
            sales = await self.get_deal(sales_deal_id)
        except Exception:
            logger.exception(
                "Cannot propagate clones — Sales deal %s unreadable", sales_deal_id
            )
            return 0

        # Scalars already on Sales (payment + Complete/Ops UFs + comments).
        skip = {
            "ID",
            "TITLE",
            "CATEGORY_ID",
            "STAGE_ID",
            "ASSIGNED_BY_ID",
            "LEAD_ID",
            "CONTACT_ID",
            "COMPANY_ID",
            "DATE_CREATE",
            "DATE_MODIFY",
            "CREATED_BY_ID",
            "MODIFY_BY_ID",
        }
        file_codes = {
            (self.settings.bitrix_field_deal_payment_proof or "").strip(),
            (self.settings.bitrix_field_deal_invoice_file or "").strip(),
        }
        file_codes.discard("")
        scalar_fields: dict[str, Any] = {}
        for key, value in sales.items():
            if key in skip or key in file_codes or _is_blank(value):
                continue
            if str(key).startswith("UF_") or key in ("COMMENTS", "SOURCE_ID", "OPPORTUNITY", "CURRENCY_ID"):
                scalar_fields[key] = value
        scalar_fields[orig] = sales_deal_id

        # Rebuild file payloads from Sales so each clone gets its own file IDs.
        file_fields: dict[str, Any] = {}
        for deal_code, multiple in (
            (self.settings.bitrix_field_deal_payment_proof, False),
            (self.settings.bitrix_field_deal_invoice_file, True),
        ):
            deal_code = (deal_code or "").strip()
            if not deal_code:
                continue
            raw = sales.get(deal_code)
            if _is_blank(raw):
                continue
            payloads: list[dict[str, list[str]]] = []
            for entry in self._iter_crm_file_entries(raw):
                downloaded = await self._download_bitrix_file_bytes(entry)
                if not downloaded:
                    continue
                filename, content = downloaded
                payloads.append(
                    {
                        "fileData": [
                            filename,
                            base64.b64encode(content).decode("ascii"),
                        ]
                    }
                )
            if payloads:
                file_fields[deal_code] = payloads if multiple else payloads[0]

        try:
            product_rows = self._scalar(
                await self._call("crm.deal.productrows.get", {"id": sales_deal_id})
            )
        except Exception:
            logger.exception("Could not read product rows on Sales %s", sales_deal_id)
            product_rows = []
        if not isinstance(product_rows, list):
            product_rows = []

        updated = 0
        seen: set[int] = set()
        for attempt in range(2):
            if attempt:
                await asyncio.sleep(3)
            try:
                result = await self._call(
                    "crm.deal.list",
                    {
                        "filter": {orig: sales_deal_id},
                        "select": ["ID", "CATEGORY_ID", "TITLE"],
                        "start": 0,
                    },
                )
            except Exception:
                logger.exception(
                    "Could not list clone deals for sales %s (filter %s=%s)",
                    sales_deal_id,
                    orig,
                    sales_deal_id,
                )
                break
            raw = self._scalar(result)
            rows = raw if isinstance(raw, list) else []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                try:
                    clone_id = int(row.get("ID") or 0)
                except (TypeError, ValueError):
                    continue
                if clone_id <= 0 or clone_id == sales_deal_id or clone_id in seen:
                    continue
                seen.add(clone_id)
                try:
                    fields = dict(scalar_fields)
                    fields.update(file_fields)
                    if fields:
                        await self._call(
                            "crm.deal.update",
                            {"id": clone_id, "fields": fields},
                        )
                    if product_rows:
                        await self._set_deal_product_rows(clone_id, product_rows)
                    updated += 1
                    logger.info(
                        "Propagated Sales %s → clone %s (category=%s) "
                        "scalars=%s files=%s products=%s",
                        sales_deal_id,
                        clone_id,
                        row.get("CATEGORY_ID"),
                        len(scalar_fields),
                        list(file_fields),
                        len(product_rows),
                    )
                except Exception:
                    logger.exception(
                        "Failed propagating Sales %s → clone deal %s",
                        sales_deal_id,
                        clone_id,
                    )
        if updated:
            logger.info(
                "Propagated Sales %s onto %s Bitrix clone deal(s) (lead=%s)",
                sales_deal_id,
                updated,
                lead_id,
            )
        return updated

    async def create_finance_deal(self, lead_id: int, context: dict[str, Any]) -> int:
        lead = await self.get_lead(lead_id)
        fields = {
            "TITLE": f"Finance - {lead.get('TITLE', lead_id)}",
            "OPPORTUNITY": lead.get("OPPORTUNITY"),
            "CURRENCY_ID": lead.get("CURRENCY_ID") or self.settings.default_currency,
            "CATEGORY_ID": self.settings.bitrix_finance_pipeline_id or None,
            "LEAD_ID": lead_id,
        }
        fields.update(build_deal_payment_fields_from_lead(self.settings, lead, context))
        result = await self._call(
            "crm.deal.add", {"fields": {k: v for k, v in fields.items() if v is not None}}
        )
        deal_id = int(self._scalar(result))
        logger.info(
            "Created finance deal %s for lead %s | payment_fields=%s",
            deal_id,
            lead_id,
            [k for k in fields if str(k).startswith("UF_")],
        )
        return deal_id

    async def create_b2c_deal(self, lead_id: int, context: dict[str, Any]) -> int:
        lead = await self.get_lead(lead_id)
        fields = {
            "TITLE": f"B2C - {lead.get('TITLE', lead_id)}",
            "OPPORTUNITY": lead.get("OPPORTUNITY"),
            "CURRENCY_ID": lead.get("CURRENCY_ID") or self.settings.default_currency,
            "CATEGORY_ID": self.settings.bitrix_b2c_pipeline_id or None,
            "LEAD_ID": lead_id,
        }
        fields.update(build_deal_payment_fields_from_lead(self.settings, lead, context))
        result = await self._call(
            "crm.deal.add", {"fields": {k: v for k, v in fields.items() if v is not None}}
        )
        deal_id = int(self._scalar(result))
        logger.info(
            "Created B2C deal %s for lead %s | payment_fields=%s",
            deal_id,
            lead_id,
            [k for k in fields if str(k).startswith("UF_")],
        )
        return deal_id

    async def create_b2c_ops_deals_from_sales(
        self,
        *,
        sales_deal_id: int,
        lead_id: int,
        context: dict[str, Any] | None = None,
        assignee_user_ids: list[int] | None = None,
        extra_fields_for: Any = None,
    ) -> list[int]:
        """Create one B2C Ops deal per Sales product unit (qty expands to N cards)."""
        pipeline = (self.settings.bitrix_b2c_pipeline_id or "").strip()
        if not pipeline:
            logger.error(
                "B2C Ops split skipped — BITRIX_B2C_PIPELINE_ID empty | "
                "sales_deal_id=%s lead_id=%s",
                sales_deal_id,
                lead_id,
            )
            return []

        context = context or {}
        sales = await self.get_deal(sales_deal_id)
        try:
            rows = await self.list_product_rows(owner_type="D", owner_id=sales_deal_id)
        except Exception:
            logger.exception(
                "Could not list products on sales deal %s for B2C Ops split", sales_deal_id
            )
            rows = []
        if not rows:
            try:
                rows = await self.list_product_rows(owner_type="L", owner_id=lead_id)
            except Exception:
                logger.exception(
                    "Could not list products on lead %s for B2C Ops split", lead_id
                )
                rows = []

        try:
            rows = await self.enrich_product_rows_with_catalog(rows)
        except Exception:
            logger.exception(
                "Could not enrich Sales products with Product Type / Associated course "
                "| sales=%s",
                sales_deal_id,
            )

        units = expand_course_bundle_units(rows)
        if not units:
            units = [[]]

        try:
            lead = await self.get_lead(lead_id)
        except Exception:
            lead = {}
        payment_source = lead if lead else sales
        payment_fields = build_deal_payment_fields_from_lead(
            self.settings, payment_source, context
        )
        file_fields = await self._file_payloads_for_b2c_from_sales_or_lead(sales, lead)

        created: list[int] = []
        base_title = str(sales.get("TITLE") or f"Sales {sales_deal_id}")
        for index, products in enumerate(units):
            course_name = _bundle_display_name(products)
            unit_price = _bundle_opportunity(products)
            assignee = sales.get("ASSIGNED_BY_ID")
            if assignee_user_ids and index < len(assignee_user_ids):
                candidate = assignee_user_ids[index]
                if candidate not in (None, "", 0, "0"):
                    assignee = candidate
            fields: dict[str, Any] = {
                "TITLE": f"{base_title} — {course_name}",
                "CATEGORY_ID": pipeline,
                "OPPORTUNITY": unit_price or sales.get("OPPORTUNITY"),
                "CURRENCY_ID": sales.get("CURRENCY_ID") or self.settings.default_currency,
                "ASSIGNED_BY_ID": assignee,
                "LEAD_ID": lead_id,
            }
            contact_id = sales.get("CONTACT_ID")
            if contact_id not in (None, "", "0", 0):
                fields["CONTACT_ID"] = contact_id
            company_id = sales.get("COMPANY_ID")
            if company_id not in (None, "", "0", 0):
                fields["COMPANY_ID"] = company_id
            # Payment UFs + invoice/proof files from lead (post-payment) or Sales.
            fields.update(payment_fields)
            fields.update(file_fields)
            # This course's admission details (start date, mode, timing, costs...).
            if extra_fields_for is not None and products:
                try:
                    fields.update(await extra_fields_for(products) or {})
                except Exception:
                    logger.exception(
                        "Admission details not added to Ops card | sales=%s course=%s",
                        sales_deal_id,
                        course_name,
                    )
            if unit_price:
                fields["OPPORTUNITY"] = unit_price
            orig = (self.settings.bitrix_field_original_deal_id or "").strip()
            if orig:
                fields[orig] = sales_deal_id

            result = await self._call(
                "crm.deal.add",
                {"fields": {k: v for k, v in fields.items() if v not in (None, "")}},
            )
            deal_id = int(self._scalar(result))
            if products:
                await self._set_deal_product_rows(deal_id, products)
            created.append(deal_id)

        logger.info(
            "Created %s B2C Ops deal(s) from sales %s lead %s | ids=%s assignees=%s pipeline=%s",
            len(created),
            sales_deal_id,
            lead_id,
            created,
            assignee_user_ids,
            pipeline,
        )
        return created

    async def list_b2c_ops_deal_ids_for_sales(self, sales_deal_id: int) -> list[int]:
        """B2C Ops cards whose Original deal field is this Sales deal."""
        orig = (self.settings.bitrix_field_original_deal_id or "").strip()
        pipeline = (self.settings.bitrix_b2c_pipeline_id or "").strip()
        if not orig or not pipeline or sales_deal_id <= 0:
            return []
        result = await self._call(
            "crm.deal.list",
            {
                "filter": {orig: sales_deal_id, "CATEGORY_ID": pipeline},
                "select": ["ID", "CATEGORY_ID", orig],
            },
        )
        raw = self._scalar(result)
        rows = raw if isinstance(raw, list) else []
        found: list[int] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            try:
                deal_id = int(row.get("ID") or row.get("id") or 0)
            except (TypeError, ValueError):
                continue
            if deal_id > 0 and deal_id not in found:
                found.append(deal_id)
        return found

    async def _set_deal_product_rows(
        self, deal_id: int, rows: list[dict[str, Any]]
    ) -> None:
        """Attach product rows (qty 1 each) to a B2C Ops deal."""
        modern_rows: list[dict[str, Any]] = []
        legacy_rows: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            product_id = row.get("productId") or row.get("PRODUCT_ID")
            price = row.get("price") if "price" in row else row.get("PRICE")
            tax_rate = row.get("taxRate") if "taxRate" in row else row.get("TAX_RATE")
            tax_included = (
                row.get("taxIncluded") if "taxIncluded" in row else row.get("TAX_INCLUDED")
            )
            product_name = (
                row.get("productName") or row.get("PRODUCT_NAME") or row.get("name")
            )
            modern = {
                k: v
                for k, v in {
                    "productId": product_id,
                    "price": price,
                    "quantity": 1,
                    "taxRate": tax_rate,
                    "taxIncluded": tax_included,
                    "productName": product_name,
                }.items()
                if v is not None
            }
            legacy = {
                k: v
                for k, v in {
                    "PRODUCT_ID": product_id,
                    "PRICE": price,
                    "QUANTITY": 1,
                    "TAX_RATE": tax_rate,
                    "TAX_INCLUDED": tax_included,
                    "PRODUCT_NAME": product_name,
                }.items()
                if v is not None
            }
            if modern:
                modern_rows.append(modern)
            if legacy:
                legacy_rows.append(legacy)
        if not modern_rows and not legacy_rows:
            return
        try:
            await self._call(
                "crm.item.productrow.set",
                {
                    "ownerType": "D",
                    "ownerId": deal_id,
                    "productRows": modern_rows or legacy_rows,
                },
            )
        except BitrixApiError:
            await self._call(
                "crm.deal.productrows.set",
                {"id": deal_id, "rows": legacy_rows or modern_rows},
            )

    async def _set_deal_single_product_row(
        self, deal_id: int, row: dict[str, Any]
    ) -> None:
        await self._set_deal_product_rows(deal_id, [row])

    async def attach_invoice_reference(self, deal_id: int, invoice: InvoiceReference) -> None:
        fields = {
            self.settings.bitrix_field_invoice_reference: invoice.invoice_number,
            self.settings.bitrix_field_invoice_url: invoice.pdf_url or invoice.pdf_path,
        }
        await self._call("crm.deal.update", {"id": deal_id, "fields": fields})

    async def _attach_lead_file_uf_if_empty(
        self,
        lead_id: int,
        field: str,
        *,
        filename: str,
        content: bytes,
        label: str,
        multiple: bool = False,
    ) -> bool:
        """Attach a PDF to a lead file UF when empty.

        Bitrix file userfields require ``{\"fileData\": [name, base64]}`` (or a list of
        those for multiple fields). Plain ``[[name, base64]]`` returns success but stores nothing.
        """
        import base64

        code = (field or "").strip()
        if not code or not content:
            return False
        lead = await self.get_lead(lead_id)
        if not _is_blank(lead.get(code)):
            logger.info(
                "%s already set on lead %s — not overwriting with invoice",
                label,
                lead_id,
            )
            return False

        safe_name = (filename or "Invoice.pdf").strip() or "Invoice.pdf"
        file_value: dict[str, list[str]] = {
            "fileData": [safe_name, base64.b64encode(content).decode("ascii")],
        }
        field_value: Any = [file_value] if multiple else file_value
        await self._call(
            "crm.lead.update",
            {
                "id": lead_id,
                "fields": {code: field_value},
            },
        )
        # Confirm Bitrix actually stored the file (API can return true and still drop bad payloads).
        refreshed = await self.get_lead(lead_id)
        if _is_blank(refreshed.get(code)):
            logger.error(
                "Bitrix accepted %s update but field stayed empty | lead=%s field=%s",
                label,
                lead_id,
                code,
            )
            return False
        logger.info(
            "Attached invoice PDF as %s | lead=%s field=%s file=%s bytes=%s",
            label,
            lead_id,
            code,
            safe_name,
            len(content),
        )
        return True

    async def attach_lead_payment_proof_if_empty(
        self,
        lead_id: int,
        *,
        filename: str,
        content: bytes,
    ) -> bool:
        """Set Complete-lead Payment Proof file UF to the invoice PDF when empty."""
        return await self._attach_lead_file_uf_if_empty(
            lead_id,
            self.settings.bitrix_field_complete_payment_proof,
            filename=filename,
            content=content,
            label="Complete-lead Payment Proof",
            multiple=False,
        )

    async def attach_lead_invoice_file_if_empty(
        self,
        lead_id: int,
        *,
        filename: str,
        content: bytes,
    ) -> bool:
        """Set lead card Invoice (tile multi-file UF) to the Zoho invoice PDF when empty."""
        return await self._attach_lead_file_uf_if_empty(
            lead_id,
            self.settings.bitrix_field_lead_invoice_file,
            filename=filename,
            content=content,
            label="Invoice file",
            multiple=True,
        )

    async def attach_deal_next_payment_proof(
        self,
        deal_id: int,
        *,
        filename: str,
        content: bytes,
    ) -> bool:
        """Attach installment 2+ invoice PDF to Finance deal Proof of Next payment UF."""
        import base64

        code = (self.settings.bitrix_field_next_payment_proof or "").strip()
        if not code or not content or deal_id <= 0:
            return False
        safe_name = (filename or "Invoice.pdf").strip() or "Invoice.pdf"
        file_value: dict[str, list[str]] = {
            "fileData": [safe_name, base64.b64encode(content).decode("ascii")],
        }
        # Multi-file tile: send as a one-item list.
        await self._call(
            "crm.deal.update",
            {"id": deal_id, "fields": {code: [file_value]}},
        )
        refreshed = await self.get_deal(deal_id)
        if _is_blank(refreshed.get(code)):
            logger.error(
                "Bitrix accepted Proof of Next payment update but field stayed empty | "
                "deal=%s field=%s",
                deal_id,
                code,
            )
            return False
        logger.info(
            "Attached invoice PDF as Proof of Next payment | deal=%s field=%s file=%s bytes=%s",
            deal_id,
            code,
            safe_name,
            len(content),
        )
        return True

    async def update_deal_payment_summary(self, deal_id: int, summary: PaymentSummary) -> None:
        total_code = (
            self.settings.bitrix_field_deal_total_amount
            or self.settings.bitrix_field_total_amount
            or self.settings.bitrix_field_lead_total_amount
        )
        paid_code = (
            self.settings.bitrix_field_deal_amount_paid
            or self.settings.bitrix_field_amount_paid
            or self.settings.bitrix_field_complete_paid_amount
        )
        remaining_code = (
            self.settings.bitrix_field_deal_remaining_balance
            or self.settings.bitrix_field_remaining_balance
        )
        fields = {
            total_code: str(summary.total_amount),
            paid_code: str(summary.amount_paid),
            remaining_code: str(summary.remaining_balance),
        }
        if summary.payment_percentage is not None and self.settings.bitrix_field_payment_percentage:
            fields[self.settings.bitrix_field_payment_percentage] = str(summary.payment_percentage)
        if summary.payment_status and self.settings.bitrix_field_payment_status:
            fields[self.settings.bitrix_field_payment_status] = summary.payment_status
        if (
            summary.amount_paid > 0
            and self.settings.bitrix_field_deal_paid_status
        ):
            fields[self.settings.bitrix_field_deal_paid_status] = (
                self.settings.bitrix_deal_paid_status_fully_paid_enum
                if summary.payment_status == "paid" or summary.remaining_balance <= 0
                else self.settings.bitrix_deal_paid_status_partially_paid_enum
            )
        if summary.latest_transaction_id and self.settings.bitrix_field_transaction_id:
            fields[self.settings.bitrix_field_transaction_id] = summary.latest_transaction_id
        await self._call(
            "crm.deal.update",
            {"id": deal_id, "fields": {k: v for k, v in fields.items() if k}},
        )

    async def set_deal_payment_link(self, deal_id: int, payment_url: str) -> None:
        link_code = (
            self.settings.bitrix_field_deal_payment_link
            or self.settings.bitrix_field_payment_link
        )
        if not link_code:
            raise RuntimeError(
                "BITRIX_FIELD_DEAL_PAYMENT_LINK / BITRIX_FIELD_PAYMENT_LINK is not configured"
            )
        await self._call(
            "crm.deal.update",
            {"id": deal_id, "fields": {link_code: payment_url}},
        )
        logger.info("Set payment link on Bitrix deal %s", deal_id)

    async def add_timeline_comment(
        self,
        *,
        entity_type: str,
        entity_id: int,
        comment: str,
        files: list[tuple[str, bytes]] | None = None,
    ) -> int | None:
        import base64

        fields: dict[str, Any] = {
            "ENTITY_TYPE": (
                "quote"
                if entity_type.strip().upper() == "QUOTE"
                else entity_type.strip().upper()
            ),
            "ENTITY_ID": entity_id,
            "COMMENT": comment,
        }
        if files:
            # Bitrix expects [[filename, base64content], ...]
            fields["FILES"] = [
                [name, base64.b64encode(data).decode("ascii")] for name, data in files
            ]
        result = await self._call(
            "crm.timeline.comment.add",
            {"fields": fields},
        )
        raw = self._scalar(result)
        try:
            comment_id = int(raw) if raw is not None else None
        except (TypeError, ValueError):
            comment_id = None
        logger.info(
            "Added Bitrix timeline comment id=%s on %s %s files=%s",
            comment_id if comment_id is not None else "-",
            entity_type,
            entity_id,
            len(files or []),
        )
        return comment_id

    async def set_deal_stage(self, deal_id: int, stage_id: str) -> None:
        await self._call("crm.deal.update", {"id": deal_id, "fields": {"STAGE_ID": stage_id}})
        logger.info("Set Bitrix deal %s stage to %s", deal_id, stage_id)

    async def sync_deal_customer_details(
        self,
        deal_id: int,
        *,
        name: str | None,
        email: str | None,
        phone: str | None,
    ) -> None:
        fields: dict[str, Any] = {}
        if name and self.settings.bitrix_field_customer_name:
            fields[self.settings.bitrix_field_customer_name] = name
        if email and self.settings.bitrix_field_customer_email:
            fields[self.settings.bitrix_field_customer_email] = email
        if phone and self.settings.bitrix_field_customer_phone:
            fields[self.settings.bitrix_field_customer_phone] = phone
        if not fields:
            return
        await self._call("crm.deal.update", {"id": deal_id, "fields": fields})

    async def sync_lead_student_details(
        self,
        lead_id: int,
        *,
        name: str | None,
        email: str | None,
        phone: str | None,
    ) -> None:
        fields: dict[str, Any] = {}
        if name and self.settings.bitrix_field_complete_student_name:
            fields[self.settings.bitrix_field_complete_student_name] = name
        if email and self.settings.bitrix_field_student_mail:
            fields[self.settings.bitrix_field_student_mail] = email
        if phone and self.settings.bitrix_field_student_contact:
            fields[self.settings.bitrix_field_student_contact] = phone
        if not fields:
            return
        await self.update_lead_fields(lead_id, fields)
        logger.info(
            "Synced student details on Bitrix lead %s fields=%s",
            lead_id,
            list(fields),
        )

    async def list_product_rows(self, *, owner_type: str, owner_id: int) -> list[dict[str, Any]]:
        result = await self._call(
            "crm.item.productrow.list",
            {
                "filter": {
                    "=ownerType": owner_type.upper(),
                    "=ownerId": owner_id,
                }
            },
        )
        rows = result.get("productRows") or result.get("result") or []
        if isinstance(rows, dict):
            rows = rows.get("productRows") or []
        return list(rows) if isinstance(rows, list) else []

    async def _load_product_catalog_record(
        self,
        product_id: int,
        *,
        type_code: str,
        assoc_code: str,
    ) -> dict[str, Any]:
        """Product Type and Associated course, including catalog offers.

        Deal rows often store the SKU id. crm.product.get cannot see those offers.
        catalog.product.get can, and the Course/Lab fields are on the parent.
        """
        record: dict[str, Any] = {}
        try:
            crm = await self._call("crm.product.get", {"id": product_id})
            if isinstance(crm, dict) and (
                crm.get("ID") or crm.get("id") or crm.get("NAME") or crm.get("name")
            ):
                record = crm
        except Exception:
            logger.info(
                "crm.product.get missed product %s — reading catalog offer/parent",
                product_id,
            )

        if not record or is_catalog_offer(record):
            catalog_record = await self._catalog_product_by_id(product_id)
            if catalog_record:
                record = catalog_record

        parent_id = catalog_parent_id(record)
        if parent_id and parent_id != product_id and (
            is_catalog_offer(record) or catalog_property(record, type_code) is None
        ):
            parent = await self._catalog_product_by_id(parent_id)
            if parent:
                record = prefer_parent_catalog_fields(
                    record, parent, type_code, assoc_code
                )
        return record

    async def _catalog_product_by_id(self, product_id: int) -> dict[str, Any]:
        try:
            payload = await self._call("catalog.product.get", {"id": product_id})
        except Exception:
            logger.info("catalog.product.get missed product %s", product_id)
            return {}
        if not isinstance(payload, dict):
            return {}
        product = payload.get("product")
        if isinstance(product, dict) and product:
            return product
        if payload.get("id") or payload.get("ID") or payload.get("name") or payload.get("NAME"):
            return payload
        return {}

    async def enrich_product_rows_with_catalog(
        self, rows: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Load Product Type + Associated course from crm.product for B2C Ops bundling."""
        type_code = (self.settings.bitrix_product_property_type or "PROPERTY_400").strip()
        assoc_code = (
            self.settings.bitrix_product_property_associated_course or "PROPERTY_414"
        ).strip()
        cache: dict[int, dict[str, Any]] = getattr(
            self, "_product_catalog_cache", None
        ) or {}
        self._product_catalog_cache = cache

        needed: list[int] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if CATALOG_PRODUCT_KIND_KEY in row:
                continue
            pid = _product_row_id(row)
            if pid is None or pid in cache:
                continue
            needed.append(pid)

        for pid in needed:
            cache[pid] = await self._load_product_catalog_record(
                pid,
                type_code=type_code,
                assoc_code=assoc_code,
            )

        out: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            enriched = dict(row)
            if CATALOG_PRODUCT_KIND_KEY in enriched:
                out.append(enriched)
                continue
            pid = _product_row_id(enriched)
            meta = cache.get(int(pid)) if pid is not None else None
            if isinstance(meta, dict) and meta:
                enum_id = parse_product_type_enum_id(meta.get(type_code))
                enriched[CATALOG_PRODUCT_KIND_KEY] = classify_product_kind(
                    enum_id,
                    course_enum=self.settings.bitrix_product_type_course_enum,
                    lab_enum=self.settings.bitrix_product_type_lab_enum,
                    study_enum=self.settings.bitrix_product_type_study_material_enum,
                )
                enriched[CATALOG_ASSOCIATED_IDS_KEY] = parse_associated_product_ids(
                    meta.get(assoc_code)
                )
            else:
                enriched[CATALOG_PRODUCT_KIND_KEY] = PRODUCT_KIND_UNSET
                enriched[CATALOG_ASSOCIATED_IDS_KEY] = []
            out.append(enriched)
        return out

    async def search_catalog_courses(self, query: str, limit: int = 20) -> list[dict[str, Any]]:
        """Active catalog products whose name contains the text (variations are not listed
        separately: a course with variations appears once)."""
        # A list answer comes back wrapped; unwrap it before reading the rows.
        rows = self._scalar(await self._call(
            "crm.product.list",
            {
                "filter": {"%NAME": str(query or "").strip(), "ACTIVE": "Y"},
                "select": ["ID", "NAME", "PRICE"],
                "order": {"NAME": "ASC"},
            },
        ))
        found = []
        for row in rows if isinstance(rows, list) else []:
            price = str(row.get("PRICE") or "").strip()
            try:
                price = f"{Decimal(price):.2f}" if price and Decimal(price) > 0 else ""
            except ArithmeticError:
                price = ""
            found.append(
                {"product_id": int(row["ID"]), "name": str(row.get("NAME") or "").strip(),
                 "price": price}
            )
        return found[:limit]

    async def list_course_packages(self, course_id: int) -> list[dict[str, Any]]:
        """The packages (variations) a course is sold in, each with its own catalog price."""
        code = (self.settings.bitrix_offer_property_package or "PROPERTY_432").strip()
        key = (_property_code_keys(code) + [code])[1]
        payload = await self._call(
            "catalog.product.list",
            {
                "select": ["id", "iblockId", "name", "parentId", "active", key],
                "filter": {
                    "iblockId": int(self.settings.bitrix_catalog_offers_iblock_id),
                    "parentId": int(course_id),
                    "active": "Y",
                },
                "order": {"id": "ASC"},
            },
        )
        offers = payload.get("products") if isinstance(payload, dict) else None
        if not offers:
            return []
        ids = [int(o["id"]) for o in offers]
        base = await self._base_price_type_id()
        listed = await self._call(
            "catalog.price.list",
            {"filter": {"productId": ids, **({"catalogGroupId": base} if base else {})},
             "select": ["productId", "price", "catalogGroupId"]},
        )
        prices: dict[int, str] = {}
        for row in (listed.get("prices") if isinstance(listed, dict) else None) or []:
            try:
                amount = Decimal(str(row.get("price") or "0"))
            except ArithmeticError:
                continue
            if amount > 0:
                prices.setdefault(int(row["productId"]), f"{amount:.2f}")
        return [
            {
                "product_id": int(o["id"]),
                "package": catalog_enum_text(catalog_property(o, code)) or str(o.get("name") or "").strip(),
                "price": prices.get(int(o["id"]), ""),
            }
            for o in offers
        ]

    async def _base_price_type_id(self) -> int | None:
        """The catalog's normal selling price type (BASE), as opposed to the minimum."""
        cached = getattr(self, "_base_price_type", 0)
        if cached != 0:
            return cached
        found: int | None = None
        try:
            listed = await self._call("catalog.priceType.list", {"select": ["id", "base"]})
            types = listed.get("priceTypes") if isinstance(listed, dict) else None
            found = next((int(t["id"]) for t in types or [] if str(t.get("base")) == "Y"), None)
        except Exception:  # noqa: BLE001 - without it every price type is read
            logger.info("catalog.priceType.list unavailable for package prices")
        self._base_price_type = found
        return found

    async def _catalog_addons(self) -> list[dict[str, Any]]:
        """Every active lab and study material with the courses it is linked to.

        One catalog scan, kept for ten minutes, so opening courses on the form is quick."""
        global _ADDON_LIST_CACHE
        now = time.monotonic()
        if _ADDON_LIST_CACHE and now - _ADDON_LIST_CACHE[0] < _ADDON_LIST_TTL:
            return _ADDON_LIST_CACHE[1]
        s = self.settings
        type_code = (s.bitrix_product_property_type or "PROPERTY_400").strip()
        assoc_code = (s.bitrix_product_property_associated_course or "PROPERTY_414").strip()
        type_key, assoc_key = ((_property_code_keys(c) + [c])[1] for c in (type_code, assoc_code))
        enums = [int(s.bitrix_product_type_lab_enum), int(s.bitrix_product_type_study_material_enum)]
        items: list[dict[str, Any]] = []
        for page in range(40):  # 50 a page: far more than the catalog holds
            payload = await self._call(
                "catalog.product.list",
                {
                    "select": ["id", "iblockId", "name", type_key, assoc_key],
                    "filter": {
                        "iblockId": int(s.bitrix_catalog_iblock_id),
                        type_key: enums,
                        "active": "Y",
                    },
                    "order": {"id": "ASC"},
                    "start": page * 50,
                },
            )
            rows = payload.get("products") if isinstance(payload, dict) else None
            for row in rows or []:
                kind = classify_product_kind(
                    parse_product_type_enum_id(catalog_property(row, type_code)),
                    course_enum=s.bitrix_product_type_course_enum,
                    lab_enum=s.bitrix_product_type_lab_enum,
                    study_enum=s.bitrix_product_type_study_material_enum,
                )
                if is_catalog_addon_kind(kind):
                    items.append({
                        "product_id": int(row["id"]),
                        "name": str(row.get("name") or "").strip(),
                        "kind": kind,
                        "course_ids": parse_associated_product_ids(catalog_property(row, assoc_code)),
                    })
            if len(rows or []) < 50:
                break
        _ADDON_LIST_CACHE = (now, items)
        return items

    async def list_course_addons(self, course_id: int) -> list[dict[str, Any]]:
        """The labs and study materials that go with a course, each with its catalog price.

        A lab or material lists the course in its Associated course; a course may also list
        them in its own Associated course. Either side links them."""
        wanted = int(course_id)
        s = self.settings
        assoc_code = (s.bitrix_product_property_associated_course or "PROPERTY_414").strip()
        items = await self._catalog_addons()
        own = set(parse_associated_product_ids(
            catalog_property(await self._catalog_product_by_id(wanted), assoc_code)
        ))
        chosen = [i for i in items if wanted in i["course_ids"] or i["product_id"] in own]
        prices: dict[int, str] = {}
        for start in range(0, len(chosen), 50):
            ids = [i["product_id"] for i in chosen[start:start + 50]]
            rows = self._scalar(await self._call(
                "crm.product.list",
                {"filter": {"ID": ids}, "select": ["ID", "PRICE"]},
            ))
            for row in rows if isinstance(rows, list) else []:
                try:
                    amount = Decimal(str(row.get("PRICE") or "0"))
                except ArithmeticError:
                    amount = Decimal("0")
                prices[int(row["ID"])] = f"{amount:.2f}" if amount > 0 else ""
        return sorted(
            ({"product_id": i["product_id"], "name": i["name"], "kind": i["kind"],
              "price": prices.get(i["product_id"], "")} for i in chosen),
            key=lambda a: (a["kind"], a["name"]),
        )

    async def get_course_hawkeye(self, product_id: int) -> str | None:
        """Hawkeye / Non Hawkeye of a catalog course (an offer reads it from its course)."""
        code = (self.settings.bitrix_product_property_hawkeye or "").strip()
        if not code:
            return None
        record = await self._load_product_catalog_record(
            int(product_id), type_code=code, assoc_code=code
        )
        return hawkeye_label(self.settings, catalog_property(record, code))

    async def get_catalog_course(self, product_id: int) -> dict[str, Any] | None:
        """The product as it goes on a product row, and the course it belongs to.

        A product with variations (type 3) is sold as its first active offer, which is
        what Bitrix puts on a lead's Products."""
        record = await self._catalog_product_by_id(int(product_id))
        if not record:
            return None
        name = str(record.get("name") or record.get("NAME") or "").strip()
        parent = catalog_parent_id(record)
        if parent and parent != int(product_id):
            package = catalog_enum_text(catalog_property(
                record, self.settings.bitrix_offer_property_package))
            if package:
                name = f"{name} - {package}"
            return {"product_id": int(product_id), "name": name, "family_id": parent}
        row_id = int(product_id)
        if str(record.get("type") or record.get("TYPE") or "") == "3":
            payload = await self._call(
                "catalog.product.list",
                {
                    "select": ["id", "iblockId", "name", "parentId", "active"],
                    "filter": {
                        "iblockId": int(self.settings.bitrix_catalog_offers_iblock_id),
                        "parentId": int(product_id),
                        "active": "Y",
                    },
                    "order": {"id": "ASC"},
                },
            )
            offers = payload.get("products") if isinstance(payload, dict) else payload
            if offers:
                row_id = int(offers[0].get("id") or offers[0].get("ID"))
        return {"product_id": row_id, "name": name, "family_id": int(product_id)}

    async def get_catalog_min_price(self, product_id: int) -> Decimal | None:
        """Resolve catalog floor from the MIN_PRICE type (not retail/BASE)."""
        if product_id <= 0:
            return None

        group_id = await self._resolve_min_price_type_id()
        if not group_id:
            return None

        try:
            listed = await self._call(
                "catalog.price.list",
                {
                    "filter": {
                        "productId": product_id,
                        "catalogGroupId": group_id,
                    },
                    "select": ["id", "productId", "price", "currency", "catalogGroupId"],
                },
            )
            prices = listed.get("prices") or listed.get("result") or []
            if isinstance(prices, dict):
                prices = prices.get("prices") or []
            if not isinstance(prices, list):
                prices = []
            amount = price_amount_for_catalog_group(prices, group_id)
            if amount is not None:
                return amount
            logger.info(
                "No MIN_PRICE row for product_id=%s catalogGroupId=%s",
                product_id,
                group_id,
            )
            return None
        except BitrixApiError as exc:
            scope = exc.missing_scope
            logger.info(
                "catalog.price.list unavailable for MIN_PRICE | product_id=%s "
                "reason=%s%s",
                product_id,
                exc.code,
                f" add_scope={scope}" if scope else "",
            )
            return None
        except Exception:
            logger.exception(
                "catalog.price.list failed for MIN_PRICE | product_id=%s",
                product_id,
            )
            return None

    async def create_estimate(
        self,
        *,
        lead_id: int,
        title: str,
        currency: str,
        opportunity: Decimal,
        tax_value: Decimal,
        contact_id: int | None,
        product_rows: list[dict[str, Any]],
        comments: str = "",
    ) -> int:
        fields: dict[str, Any] = {
            "title": title,
            "leadId": lead_id,
            "currencyId": currency,
            "opportunity": float(opportunity),
            "taxValue": float(tax_value),
            "isManualOpportunity": "Y",
            "opened": "Y",
            "comments": comments,
        }
        if contact_id:
            fields["contactId"] = contact_id

        created = await self._call(
            "crm.item.add",
            {
                "entityTypeId": 7,  # Estimate
                "fields": fields,
            },
        )
        item = created.get("item") or created
        estimate_id = int(item.get("id") or item.get("ID") or self._scalar(created))

        cleaned_rows = []
        for row in product_rows:
            cleaned = {k: v for k, v in row.items() if v is not None}
            cleaned_rows.append(cleaned)

        if cleaned_rows:
            await self._call(
                "crm.item.productrow.set",
                {
                    "ownerType": "Q",
                    "ownerId": estimate_id,
                    "productRows": cleaned_rows,
                },
            )

        logger.info(
            "Created Bitrix estimate %s for lead %s opportunity=%s %s",
            estimate_id,
            lead_id,
            opportunity,
            currency,
        )
        return estimate_id

    async def update_estimate(
        self,
        estimate_id: int,
        *,
        currency: str,
        opportunity: Decimal,
        tax_value: Decimal,
        product_rows: list[dict[str, Any]],
        comments: str | None = None,
    ) -> None:
        fields: dict[str, Any] = {
            "currencyId": currency,
            "opportunity": float(opportunity),
            "taxValue": float(tax_value),
            "isManualOpportunity": "Y",
        }
        if comments is not None:
            fields["comments"] = comments
        await self._call(
            "crm.item.update",
            {
                "entityTypeId": 7,
                "id": estimate_id,
                "fields": fields,
            },
        )
        cleaned_rows = []
        for row in product_rows:
            cleaned = {k: v for k, v in row.items() if v is not None}
            cleaned_rows.append(cleaned)
        if cleaned_rows:
            await self._call(
                "crm.item.productrow.set",
                {
                    "ownerType": "Q",
                    "ownerId": estimate_id,
                    "productRows": cleaned_rows,
                },
            )
        logger.info(
            "Updated Bitrix estimate %s opportunity=%s %s rows=%s",
            estimate_id,
            opportunity,
            currency,
            len(cleaned_rows),
        )

    async def update_lead_fields(self, lead_id: int, fields: dict[str, Any]) -> None:
        cleaned = {k: v for k, v in fields.items() if k and v is not None}
        if not cleaned:
            return
        await self._call("crm.lead.update", {"id": lead_id, "fields": cleaned})
        logger.info("Updated Bitrix lead %s fields=%s", lead_id, list(cleaned))

    async def set_lead_product_rows(
        self, lead_id: int, product_rows: list[dict[str, Any]]
    ) -> None:
        cleaned_rows = []
        for row in product_rows:
            cleaned = {k: v for k, v in row.items() if v is not None}
            # crm.lead.productrows.set uses uppercase legacy keys.
            legacy = {
                "PRODUCT_ID": cleaned.get("productId") or cleaned.get("PRODUCT_ID"),
                "PRICE": cleaned.get("price") if "price" in cleaned else cleaned.get("PRICE"),
                "QUANTITY": cleaned.get("quantity")
                if "quantity" in cleaned
                else cleaned.get("QUANTITY"),
                "TAX_RATE": cleaned.get("taxRate")
                if "taxRate" in cleaned
                else cleaned.get("TAX_RATE"),
                "TAX_INCLUDED": cleaned.get("taxIncluded")
                if "taxIncluded" in cleaned
                else cleaned.get("TAX_INCLUDED"),
            }
            cleaned_rows.append({k: v for k, v in legacy.items() if v is not None})
        await self._call(
            "crm.lead.productrows.set",
            {"id": lead_id, "rows": cleaned_rows},
        )
        logger.info("Set Bitrix lead %s product rows=%s", lead_id, len(cleaned_rows))

    async def copy_lead_payment_fields_to_deal(
        self,
        lead_id: int,
        deal_id: int,
        context: dict[str, Any] | None = None,
    ) -> int:
        """Copy lead PAYMENT + Complete/Ops UFs onto deal (mapped deal field codes + enums)."""
        lead = await self.get_lead(lead_id)
        fields = build_deal_payment_fields_from_lead(self.settings, lead, context)
        copied = 0
        if fields:
            await self._call("crm.deal.update", {"id": deal_id, "fields": fields})
            copied = len(fields)
            logger.info(
                "Copied %s lead→deal fields from lead %s to deal %s | fields=%s",
                len(fields),
                lead_id,
                deal_id,
                list(fields),
            )
        else:
            logger.info(
                "No scalar fields to copy from lead %s to deal %s",
                lead_id,
                deal_id,
            )
        files_copied = await self._copy_lead_file_fields_to_deal(lead, deal_id)
        return copied + files_copied

    async def copy_missing_lead_files_to_deal(self, lead_id: int, deal_id: int) -> list[str]:
        """Put the lead's Payment Proof / Invoice on a deal that has none. Returns what was added."""
        lead = await self.get_lead(lead_id)
        deal = await self.get_deal(deal_id)
        added: list[str] = []
        for lead_code, deal_code, multiple, label in _lead_deal_file_pairs(self.settings):
            if _is_blank(lead.get(lead_code)) or not _is_blank(deal.get(deal_code)):
                continue
            try:
                if await self._reupload_lead_files_to_deal_field(
                    deal_id, deal_code, lead.get(lead_code), multiple=multiple, label=label
                ):
                    added.append(label)
            except Exception:
                logger.exception("Failed adding %s to deal %s from lead %s", label, deal_id, lead_id)
        return added

    async def _copy_lead_file_fields_to_deal(
        self, lead: dict[str, Any], deal_id: int
    ) -> int:
        """Re-upload lead file UFs onto matching deal file UFs (Bitrix file IDs are not shareable)."""
        copied = 0
        for lead_code, deal_code, multiple, label in _lead_deal_file_pairs(self.settings):
            raw = lead.get(lead_code)
            if _is_blank(raw):
                continue
            try:
                ok = await self._reupload_lead_files_to_deal_field(
                    deal_id,
                    deal_code,
                    raw,
                    multiple=multiple,
                    label=label,
                )
                if ok:
                    copied += 1
            except Exception:
                logger.exception(
                    "Failed copying %s from lead to deal %s field %s",
                    label,
                    deal_id,
                    deal_code,
                )
        return copied

    def _iter_crm_file_entries(self, raw: Any) -> list[dict[str, Any]]:
        if raw in (None, "", [], {}):
            return []
        if isinstance(raw, dict):
            return [raw]
        if isinstance(raw, list):
            return [item for item in raw if isinstance(item, dict)]
        return []

    async def _machine_url_for_crm_file(self, show_url: str, file_id: Any) -> str | None:
        """crm.item.get urlMachine works with the incoming webhook. show_file.php does not."""
        ref = crm_show_file_ref(show_url)
        if not ref:
            return None
        try:
            wanted = int(file_id or ref["file_id"])
        except (TypeError, ValueError):
            wanted = int(ref["file_id"])
        payload = await self._call(
            "crm.item.get",
            {"entityTypeId": ref["entity_type_id"], "id": ref["owner_id"]},
        )
        item = payload.get("item") if isinstance(payload, dict) else None
        if not isinstance(item, dict):
            return None
        return url_machine_for_file(item.get(uf_code_to_item_field(ref["field_name"])), wanted)

    async def _download_bitrix_file_bytes(
        self, file_meta: dict[str, Any]
    ) -> tuple[str, bytes] | None:
        """Download a CRM UF file. Prefer crm.item urlMachine over show_file.php."""
        file_id = file_meta.get("id") or file_meta.get("ID") or file_meta.get("fileId")
        filename = (
            str(file_meta.get("name") or file_meta.get("FILE_NAME") or "").strip()
            or f"file-{file_id or 'bin'}"
        )
        download_url = (
            file_meta.get("downloadUrl")
            or file_meta.get("DOWNLOAD_URL")
            or file_meta.get("showUrl")
            or file_meta.get("url")
            or file_meta.get("urlMachine")
        )

        if download_url and (
            "show_file.php" in str(download_url).lower() or file_meta.get("urlMachine")
        ):
            machine_url = str(file_meta.get("urlMachine") or "").strip()
            if not machine_url and "show_file.php" in str(download_url).lower():
                try:
                    machine_url = await self._machine_url_for_crm_file(str(download_url), file_id) or ""
                except Exception:
                    logger.info(
                        "crm.item.get file link missed for file id=%s",
                        file_id,
                    )
                    machine_url = ""
            if machine_url:
                downloaded = await self._http_get_bitrix_file(machine_url, filename, file_id)
                if downloaded:
                    return downloaded

        # CRM UF ids are not Disk object ids. disk.file.get still fails for those
        # even after the Disk scope is granted; the show_file URL is the real path.
        if file_id not in (None, "", 0, "0"):
            try:
                disk = await self._call("disk.file.get", {"id": int(file_id)})
                if isinstance(disk, dict):
                    download_url = (
                        disk.get("DOWNLOAD_URL")
                        or disk.get("downloadUrl")
                        or download_url
                    )
                    filename = str(disk.get("NAME") or filename)
            except Exception:
                logger.info(
                    "disk.file.get unavailable for CRM file id=%s — using show_file URL",
                    file_id,
                )

        if not download_url:
            return None
        url = str(download_url)
        if url.startswith("/"):
            # Relative CRM download path — prefix portal origin from webhook URL
            base = (self.settings.bitrix24_webhook_url or "").split("/rest/")[0].rstrip("/")
            url = f"{base}{url}"
        url = bitrix_file_url_with_auth(
            url,
            bitrix_webhook_auth_token(self.settings.bitrix24_webhook_url),
        )
        return await self._http_get_bitrix_file(url, filename, file_id)

    async def _http_get_bitrix_file(
        self, url: str, filename: str, file_id: Any
    ) -> tuple[str, bytes] | None:
        try:
            async with httpx.AsyncClient(timeout=120, follow_redirects=True) as client:
                resp = await client.get(url)
                resp.raise_for_status()
                content = resp.content
            if not content or bitrix_download_is_login_html(
                content, resp.headers.get("content-type") or ""
            ):
                logger.warning(
                    "Bitrix file download was a login page, not the file | id=%s name=%s",
                    file_id,
                    filename,
                )
                return None
            if filename.startswith("file-") and "." not in filename:
                ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
                extension = {
                    "application/pdf": ".pdf",
                    "image/jpeg": ".jpg",
                    "image/png": ".png",
                    "image/webp": ".webp",
                }.get(ctype, "")
                if extension:
                    filename = f"{filename}{extension}"
            return filename, content
        except Exception:
            logger.exception("Failed downloading Bitrix file id=%s", file_id)
            return None

    async def _reupload_lead_files_to_deal_field(
        self,
        deal_id: int,
        deal_field: str,
        raw: Any,
        *,
        multiple: bool,
        label: str,
    ) -> bool:
        import base64

        deal = await self.get_deal(deal_id)
        if not _is_blank(deal.get(deal_field)):
            logger.info(
                "%s already set on deal %s — not overwriting",
                label,
                deal_id,
            )
            return False

        payloads: list[dict[str, list[str]]] = []
        for entry in self._iter_crm_file_entries(raw):
            downloaded = await self._download_bitrix_file_bytes(entry)
            if not downloaded:
                continue
            filename, content = downloaded
            payloads.append(
                {
                    "fileData": [
                        filename,
                        base64.b64encode(content).decode("ascii"),
                    ]
                }
            )
        if not payloads:
            logger.warning(
                "No downloadable files for %s → deal %s field %s",
                label,
                deal_id,
                deal_field,
            )
            return False

        field_value: Any = payloads if multiple else payloads[0]
        await self._call(
            "crm.deal.update",
            {"id": deal_id, "fields": {deal_field: field_value}},
        )
        refreshed = await self.get_deal(deal_id)
        if _is_blank(refreshed.get(deal_field)):
            logger.error(
                "Bitrix accepted %s copy but deal field stayed empty | deal=%s field=%s",
                label,
                deal_id,
                deal_field,
            )
            return False
        logger.info(
            "Copied %s file(s) as %s onto deal %s field %s",
            len(payloads),
            label,
            deal_id,
            deal_field,
        )
        return True

    async def copy_lead_products_to_deal(self, lead_id: int, deal_id: int) -> int:
        """Copy lead product rows onto the Sales deal (Complete-lead convert must keep products)."""
        if not self.settings.bitrix_complete_copy_products_to_deal:
            return 0
        try:
            rows = await self.list_product_rows(owner_type="L", owner_id=lead_id)
        except Exception:
            logger.exception("Could not list products on lead %s for deal copy", lead_id)
            return 0
        if not rows:
            logger.info("No product rows on lead %s to copy to deal %s", lead_id, deal_id)
            return 0

        modern_rows: list[dict[str, Any]] = []
        legacy_rows: list[dict[str, Any]] = []
        for row in rows:
            if not isinstance(row, dict):
                continue
            product_id = row.get("productId") or row.get("PRODUCT_ID")
            price = row.get("price") if "price" in row else row.get("PRICE")
            quantity = row.get("quantity") if "quantity" in row else row.get("QUANTITY") or 1
            tax_rate = row.get("taxRate") if "taxRate" in row else row.get("TAX_RATE")
            tax_included = (
                row.get("taxIncluded") if "taxIncluded" in row else row.get("TAX_INCLUDED")
            )
            product_name = (
                row.get("productName") or row.get("PRODUCT_NAME") or row.get("name")
            )
            modern = {
                k: v
                for k, v in {
                    "productId": product_id,
                    "price": price,
                    "quantity": quantity,
                    "taxRate": tax_rate,
                    "taxIncluded": tax_included,
                    "productName": product_name,
                }.items()
                if v is not None
            }
            legacy = {
                k: v
                for k, v in {
                    "PRODUCT_ID": product_id,
                    "PRICE": price,
                    "QUANTITY": quantity,
                    "TAX_RATE": tax_rate,
                    "TAX_INCLUDED": tax_included,
                    "PRODUCT_NAME": product_name,
                }.items()
                if v is not None
            }
            if modern:
                modern_rows.append(modern)
            if legacy:
                legacy_rows.append(legacy)

        if not modern_rows and not legacy_rows:
            return 0

        try:
            await self._call(
                "crm.item.productrow.set",
                {
                    "ownerType": "D",
                    "ownerId": deal_id,
                    "productRows": modern_rows or legacy_rows,
                },
            )
        except BitrixApiError:
            await self._call(
                "crm.deal.productrows.set",
                {"id": deal_id, "rows": legacy_rows or modern_rows},
            )
        logger.info(
            "Copied %s product row(s) from lead %s to deal %s",
            len(modern_rows or legacy_rows),
            lead_id,
            deal_id,
        )
        return len(modern_rows or legacy_rows)

    async def get_user(self, user_id: int) -> dict[str, Any] | None:
        try:
            result = await self._call("user.get", {"ID": user_id})
        except BitrixApiError as exc:
            scope = exc.missing_scope
            logger.warning(
                "user.get unavailable | user_id=%s reason=%s%s",
                user_id,
                exc.code,
                f" add_scope={scope}" if scope else "",
            )
            return None
        users = result.get("result") if isinstance(result, dict) and "result" in result else result
        if isinstance(users, list) and users:
            return users[0] if isinstance(users[0], dict) else None
        if isinstance(users, dict) and users.get("ID"):
            return users
        # Some portals return the user object directly as the _call result.
        if isinstance(result, dict) and (result.get("ID") or result.get("EMAIL")):
            return result
        return None

    async def resolve_manager_for_user(self, user_id: int) -> dict[str, Any] | None:
        user = await self.get_user(user_id)
        if not user:
            return None
        departments = user.get("UF_DEPARTMENT") or []
        if not isinstance(departments, list):
            departments = [departments]
        dept_ids = []
        for dept in departments:
            try:
                dept_ids.append(int(dept))
            except (TypeError, ValueError):
                continue
        if not dept_ids:
            return None

        try:
            managers_by_dept = await self._call(
                "im.department.managers.get",
                {"ID": dept_ids, "USER_DATA": "Y"},
            )
        except BitrixApiError as exc:
            scope = exc.missing_scope
            logger.warning(
                "Manager lookup unavailable | user_id=%s departments=%s reason=%s%s",
                user_id,
                dept_ids,
                exc.code,
                f" add_scope={scope}" if scope else "",
            )
            return None
        except Exception:
            logger.exception("im.department.managers.get failed for user %s", user_id)
            return None

        raw = managers_by_dept.get("result") if isinstance(managers_by_dept, dict) else managers_by_dept
        if not isinstance(raw, dict):
            raw = managers_by_dept if isinstance(managers_by_dept, dict) else {}

        for _dept, managers in raw.items():
            if _dept in ("result", "time"):
                continue
            if not isinstance(managers, list):
                continue
            for manager in managers:
                if isinstance(manager, dict):
                    try:
                        mid = int(manager.get("id") or manager.get("ID") or 0)
                    except (TypeError, ValueError):
                        mid = 0
                    if mid == user_id:
                        continue
                    email = manager.get("email") or manager.get("EMAIL")
                    if email:
                        return {
                            "ID": mid,
                            "EMAIL": email,
                            "NAME": manager.get("first_name") or manager.get("NAME") or "",
                            "LAST_NAME": manager.get("last_name") or manager.get("LAST_NAME") or "",
                        }
                else:
                    try:
                        mid = int(manager)
                    except (TypeError, ValueError):
                        continue
                    if mid == user_id:
                        continue
                    fetched = await self.get_user(mid)
                    if fetched and fetched.get("EMAIL"):
                        return fetched
        return None

    async def find_department_id_by_name(self, name: str) -> int | None:
        needle = (name or "").strip()
        if not needle:
            return None
        try:
            result = await self._call("department.get", {"NAME": needle})
        except BitrixApiError as exc:
            logger.warning(
                "department.get failed | name=%r reason=%s%s",
                needle,
                exc.code,
                f" add_scope={exc.missing_scope}" if exc.missing_scope else "",
            )
            return None
        rows = result.get("result") if isinstance(result, dict) else result
        if not isinstance(rows, list):
            rows = self._scalar(result) if not isinstance(result, list) else result
        if not isinstance(rows, list):
            return None
        needle_cf = needle.casefold()
        for row in rows:
            if not isinstance(row, dict):
                continue
            if str(row.get("NAME") or "").strip().casefold() == needle_cf:
                try:
                    return int(row.get("ID"))
                except (TypeError, ValueError):
                    continue
        return None

    async def list_department_employees(
        self, department_id: int
    ) -> list[dict[str, Any]]:
        """Active employees in a department, including Handiling Department enum.

        Prefers ``user.get`` so UF_USR_* (Handiling Department) is available for
        course-based B2C Ops assignment. Falls back to im.department without UF.
        """
        field = (
            self.settings.bitrix_field_user_handling_department or "UF_USR_1790154777183"
        ).strip()
        employees: list[dict[str, Any]] = []

        # Prefer user.get — includes custom user fields needed for assignment.
        try:
            result = await self._call(
                "user.get",
                {
                    "FILTER": {"UF_DEPARTMENT": int(department_id), "ACTIVE": True},
                    "sort": "ID",
                    "order": "ASC",
                },
            )
            rows = result.get("result") if isinstance(result, dict) else result
            if not isinstance(rows, list):
                rows = []
            for user in rows:
                if not isinstance(user, dict):
                    continue
                try:
                    uid = int(user.get("ID") or 0)
                except (TypeError, ValueError):
                    continue
                if uid <= 0:
                    continue
                hand_raw = user.get(field)
                hand_id: int | None = None
                if hand_raw not in (None, "", [], {}):
                    if isinstance(hand_raw, list) and hand_raw:
                        hand_raw = hand_raw[0]
                    try:
                        hand_id = int(hand_raw)
                    except (TypeError, ValueError):
                        hand_id = None
                name = f"{user.get('NAME') or ''} {user.get('LAST_NAME') or ''}".strip()
                employees.append(
                    {
                        "id": uid,
                        "name": name,
                        "email": user.get("EMAIL"),
                        "active": True,
                        "handling_department": hand_id,
                    }
                )
            if employees:
                employees.sort(key=lambda row: row["id"])
                return employees
        except BitrixApiError as exc:
            logger.warning(
                "user.get by department failed | dept=%s reason=%s%s — "
                "falling back to im.department",
                department_id,
                exc.code,
                f" add_scope={exc.missing_scope}" if exc.missing_scope else "",
            )
        except Exception:
            logger.exception(
                "user.get by department failed | dept=%s — falling back to im.department",
                department_id,
            )

        try:
            result = await self._call(
                "im.department.employees.get",
                {"ID": [int(department_id)], "USER_DATA": "Y"},
            )
            raw = result.get("result") if isinstance(result, dict) else result
            bucket = None
            if isinstance(raw, dict):
                bucket = raw.get(str(department_id)) or raw.get(int(department_id))
            if isinstance(bucket, list):
                for item in bucket:
                    if not isinstance(item, dict):
                        continue
                    if item.get("active") is False:
                        continue
                    try:
                        uid = int(item.get("id") or item.get("ID") or 0)
                    except (TypeError, ValueError):
                        continue
                    if uid <= 0:
                        continue
                    employees.append(
                        {
                            "id": uid,
                            "name": str(item.get("name") or "").strip(),
                            "email": item.get("email"),
                            "active": True,
                            "handling_department": None,
                        }
                    )
        except BitrixApiError as exc:
            logger.warning(
                "im.department.employees.get unavailable | dept=%s reason=%s",
                department_id,
                exc.code,
            )
        except Exception:
            logger.exception(
                "im.department.employees.get failed | dept=%s", department_id
            )

        employees.sort(key=lambda row: row["id"])
        return employees

    async def list_b2c_ops_employees(self) -> list[dict[str, Any]]:
        dept_ids = self._b2c_ops_department_ids()
        if not dept_ids:
            name = (self.settings.bitrix_b2c_ops_department_name or "").strip()
            if name:
                found = await self.find_department_id_by_name(name)
                if found:
                    dept_ids = [found]
        if not dept_ids:
            logger.warning(
                "B2C Ops department not found | name=%r id=%r "
                "action=set_BITRIX_B2C_OPS_DEPARTMENT_NAME_or_ID",
                self.settings.bitrix_b2c_ops_department_name,
                self.settings.bitrix_b2c_ops_department_id,
            )
            return []
        merged: dict[int, dict[str, Any]] = {}
        for dept_id in dept_ids:
            for emp in await self.list_department_employees(dept_id):
                merged[int(emp["id"])] = emp
        employees = [merged[i] for i in sorted(merged)]
        logger.info(
            "Loaded %s B2C Ops employee(s) from department(s) %s "
            "(with_handling=%s)",
            len(employees),
            dept_ids,
            sum(1 for e in employees if e.get("handling_department") is not None),
        )
        return employees

    def _b2c_ops_department_ids(self) -> list[int]:
        raw = (self.settings.bitrix_b2c_ops_department_id or "").strip()
        if not raw:
            return []
        out: list[int] = []
        for part in raw.split(","):
            part = part.strip()
            if not part:
                continue
            try:
                out.append(int(part))
            except ValueError:
                continue
        return out

    async def find_user_id_by_handling_department(
        self, handling_dept_enum_id: int
    ) -> int | None:
        """Active B2C - Student Support user with matching Handiling Department."""
        employees = await self.list_b2c_ops_employees()
        target = int(handling_dept_enum_id)
        for emp in employees:
            if emp.get("handling_department") == target:
                return int(emp["id"])
        return None

    async def send_mail(
        self,
        *,
        to_email: str,
        subject: str,
        body: str,
        from_email: str | None = None,
    ) -> bool:
        """Send via Bitrix Mail. Returns False and logs a clear diagnosis on failure."""
        sender = (from_email or self.settings.bitrix_mail_from or "").strip()
        if not sender:
            try:
                senders = await self._call("mail.mailbox.senders", {})
                items = senders.get("result") if isinstance(senders, dict) else senders
                if isinstance(items, dict):
                    items = items.get("senders") or items.get("result") or []
                if isinstance(items, list) and items:
                    first = items[0]
                    if isinstance(first, dict):
                        sender = str(first.get("email") or first.get("EMAIL") or "")
                    else:
                        sender = str(first)
            except BitrixApiError as exc:
                logger.warning(
                    "FAIL Bitrix mail | step=list_senders to=%s reason=%s fix=%s detail=%s",
                    to_email,
                    exc.code,
                    _mail_fix_hint(exc),
                    (exc.description or "")[:200] or "-",
                )
            except Exception:
                logger.exception(
                    "FAIL Bitrix mail | step=list_senders to=%s reason=unexpected_error",
                    to_email,
                )
        if not sender:
            logger.error(
                "FAIL Bitrix mail | step=choose_from to=%s reason=no_from_address "
                "fix=set_BITRIX_MAIL_FROM_or_connect_Bitrix_mailbox "
                "detail=mail.mailbox.senders returned no sender and BITRIX_MAIL_FROM is empty",
                to_email,
            )
            return False

        try:
            result = await self._call(
                "mail.message.send",
                {
                    "from": sender,
                    "to": [to_email],
                    "subject": subject,
                    "body": body,
                },
            )
        except BitrixApiError as exc:
            logger.error(
                "FAIL Bitrix mail | step=send to=%s from=%s reason=%s fix=%s detail=%s",
                to_email,
                sender,
                exc.code,
                _mail_fix_hint(exc),
                (exc.description or "")[:200] or "-",
            )
            return False
        except Exception:
            logger.exception(
                "FAIL Bitrix mail | step=send to=%s from=%s reason=unexpected_error",
                to_email,
                sender,
            )
            return False

        success = True
        if isinstance(result, dict):
            if "success" in result:
                success = bool(result.get("success"))
            nested = result.get("result")
            if isinstance(nested, dict) and "success" in nested:
                success = bool(nested.get("success"))
        if success:
            logger.info(
                "OK Bitrix mail | to=%s from=%s subject=%s",
                to_email,
                sender,
                subject,
            )
        else:
            logger.error(
                "FAIL Bitrix mail | step=send to=%s from=%s reason=bitrix_rejected "
                "fix=check_mailbox_connected_and_BITRIX_MAIL_FROM_matches_a_sender "
                "detail=%s",
                to_email,
                sender,
                str(result)[:300],
            )
        return success

    # ── order cards (Finance, Balance Due, ... of a split order) ──────────────
    async def find_deals(self, filters: dict[str, Any]) -> list[dict[str, Any]]:
        """Deals whose fields equal every value in `filters` (all fields), oldest first."""
        result = await self._call(
            "crm.deal.list",
            {"filter": filters, "select": ["*", "UF_*"], "order": {"ID": "ASC"}},
        )
        rows = self._scalar(result)
        if isinstance(rows, dict):
            rows = rows.get("result") or []
        return [r for r in rows or [] if isinstance(r, dict)]

    async def update_deal_fields(self, deal_id: int, fields: dict[str, Any]) -> None:
        clean = {k: v for k, v in fields.items() if k}
        if clean:
            await self._call("crm.deal.update", {"id": int(deal_id), "fields": clean})

    # ── cross-sell leads ─────────────────────────────────────────────────────
    async def get_lead_field_meta(self) -> dict[str, dict[str, Any]]:
        """crm.lead.fields, kept for an hour per process."""
        import time as _time

        cached = _ENUM_CACHE.get("lead.meta")
        if cached and _time.monotonic() - cached[0] < 3600:
            return cached[1]  # type: ignore[return-value]
        meta = await self._call("crm.lead.fields", {})
        _ENUM_CACHE["lead.meta"] = (_time.monotonic(), meta)  # type: ignore[assignment]
        return meta

    async def add_lead(self, fields: dict[str, Any]) -> int:
        result = await self._call(
            "crm.lead.add",
            {
                "fields": {k: v for k, v in fields.items() if v not in (None, "")},
                "params": {"REGISTER_SONET_EVENT": "N"},
            },
        )
        return int(self._scalar(result))

    async def find_lead_ids_by_field(self, code: str, value: str) -> list[int]:
        result = await self._call("crm.lead.list", {"filter": {code: value}, "select": ["ID"]})
        rows = self._scalar(result)
        if isinstance(rows, dict):
            rows = rows.get("result") or []
        return [int(r["ID"]) for r in rows or [] if isinstance(r, dict) and r.get("ID")]

    async def lead_file_payloads(self, lead: dict[str, Any]) -> dict[str, Any]:
        """Every file field of the lead, downloaded and ready to put on another lead."""
        import base64

        meta = await self.get_lead_field_meta()
        out: dict[str, Any] = {}
        for code, spec in (meta or {}).items():
            if not isinstance(spec, dict) or spec.get("type") != "file":
                continue
            raw = lead.get(code)
            if _is_blank(raw):
                continue
            payloads = []
            for entry in self._iter_crm_file_entries(raw):
                downloaded = await self._download_bitrix_file_bytes(entry)
                if downloaded:
                    name, content = downloaded
                    payloads.append({"fileData": [name, base64.b64encode(content).decode("ascii")]})
            if payloads:
                out[code] = payloads if spec.get("isMultiple") else payloads[0]
        return out

    async def list_timeline_comments(self, *, entity_type: str, entity_id: int) -> list[dict[str, Any]]:
        """Every comment on a CRM item's timeline, oldest first (up to 500)."""
        out: list[dict[str, Any]] = []
        start = 0
        while len(out) < 500:
            payload = await self._call(
                "crm.timeline.comment.list",
                {
                    "filter": {"ENTITY_ID": int(entity_id), "ENTITY_TYPE": entity_type.lower()},
                    "select": ["ID", "CREATED", "AUTHOR_ID", "COMMENT", "FILES"],
                    "order": {"ID": "ASC"},
                    "start": start,
                },
            )
            rows = self._scalar(payload)
            if isinstance(rows, dict):
                rows = rows.get("result") or []
            rows = [r for r in rows or [] if isinstance(r, dict)]
            out.extend(rows)
            if len(rows) < 50:
                break
            start += 50
        return out

    async def download_timeline_file(self, file_meta: dict[str, Any]) -> tuple[str, bytes] | None:
        """A file attached to a timeline comment (a Disk attachment)."""
        from app.integrations.http_pool import shared_client

        name = str(file_meta.get("name") or file_meta.get("NAME") or "file")
        attached = file_meta.get("id") or file_meta.get("ID")
        url = None
        if attached:
            try:
                obj = await self._call("disk.attachedObject.get", {"id": int(attached)})
                url = obj.get("DOWNLOAD_URL") if isinstance(obj, dict) else None
            except Exception:
                url = None
        url = url or file_meta.get("urlDownload") or file_meta.get("DOWNLOAD_URL")
        if not url:
            return None
        try:
            response = await shared_client().get(str(url), timeout=60.0, follow_redirects=True)
        except Exception:
            logger.warning("Timeline file %s could not be downloaded", name)
            return None
        if response.status_code != 200 or not response.content:
            return None
        return name, response.content

    # ── AM card of a returning student ───────────────────────────────────────
    async def list_deals_in_category(
        self, *, category_id: str, contact_id: int
    ) -> list[dict[str, Any]]:
        result = await self._call(
            "crm.deal.list",
            {
                "filter": {"CATEGORY_ID": category_id, "CONTACT_ID": contact_id},
                "select": ["ID", "TITLE", "ASSIGNED_BY_ID", "DATE_CREATE", "CONTACT_ID"],
            },
        )
        rows = self._scalar(result)
        if isinstance(rows, dict):
            rows = rows.get("result") or []
        return [r for r in rows or [] if isinstance(r, dict)]

    async def add_timeline_note(self, deal_id: int, *, title: str, text: str) -> None:
        """A record on the card's timeline (not a comment, not a task)."""
        try:
            await self._call(
                "crm.timeline.logmessage.add",
                {"fields": {"entityTypeId": 2, "entityId": int(deal_id), "title": title,
                            "text": text, "iconCode": "repeat-sale"}},
            )
        except BitrixApiError:
            await self.add_timeline_comment(
                entity_type="deal", entity_id=int(deal_id), comment=title + chr(10) + text
            )

    async def add_deal_todo(
        self, deal_id: int, *, title: str, description: str, responsible_id: Any, deadline: str
    ) -> None:
        params: dict[str, Any] = {
            "ownerTypeId": 2,
            "ownerId": int(deal_id),
            "deadline": deadline,
            "title": title,
            "description": description,
            "pingOffsets": [0],
        }
        if str(responsible_id or "").isdigit():
            params["responsibleId"] = int(responsible_id)
        await self._call("crm.activity.todo.add", params)

    # ── cards made by the app (one per course) ───────────────────────────────
    async def add_deal(self, fields: dict[str, Any]) -> int:
        result = await self._call(
            "crm.deal.add",
            {"fields": {k: v for k, v in fields.items() if v not in (None, "")}},
        )
        return int(self._scalar(result))

    async def find_deal_ids_by_field(self, code: str, value: str) -> list[int]:
        result = await self._call(
            "crm.deal.list", {"filter": {code: value}, "select": ["ID"]}
        )
        rows = self._scalar(result)
        if isinstance(rows, dict):
            rows = rows.get("result") or []
        return [int(r["ID"]) for r in rows or [] if isinstance(r, dict) and r.get("ID")]

    async def set_deal_rows(self, deal_id: int, rows: list[dict[str, Any]]) -> None:
        """Product rows as they are on the lead: price, quantity, discount and tax kept."""
        keep = (
            "productId", "productName", "price", "quantity", "discountTypeId",
            "discountRate", "discountSum", "taxRate", "taxIncluded", "measureCode",
            "measureName", "sort",
        )
        clean = [
            {k: row[k] for k in keep if k in row and row[k] is not None}
            for row in rows
            if isinstance(row, dict)
        ]
        if not clean:
            return
        try:
            await self._call(
                "crm.item.productrow.set",
                {"ownerType": "D", "ownerId": int(deal_id), "productRows": clean},
            )
        except BitrixApiError:
            logger.warning("Full product rows refused for deal %s; writing simple rows", deal_id)
            await self._set_deal_product_rows(int(deal_id), rows)

    async def file_payloads_from_lead(self, lead: dict[str, Any]) -> dict[str, Any]:
        """Invoice and payment proof files of the lead, ready for a new deal."""
        return await self._file_payloads_for_b2c_from_sales_or_lead({}, lead)

    async def get_entity_enum_ids(self, entity: str) -> dict[str, dict[str, str]]:
        """{field_code: {label_lower: option_id}} for every list field of leads or deals.

        One crm.lead.fields / crm.deal.fields call, kept for an hour per process.
        """
        import time as _time

        method = "crm.lead.fields" if entity == "lead" else "crm.deal.fields"
        cached = _ENUM_CACHE.get(method)
        if cached and _time.monotonic() - cached[0] < 3600:
            return cached[1]
        fields = await self._call(method, {})
        out: dict[str, dict[str, str]] = {}
        for code, meta in (fields or {}).items():
            if not isinstance(meta, dict):
                continue
            items = meta.get("items") or []
            if not isinstance(items, list) or not items:
                continue
            out[str(code)] = {
                str(item.get("VALUE") or "").strip().lower(): str(item.get("ID"))
                for item in items
                if isinstance(item, dict) and item.get("ID") is not None
            }
        _ENUM_CACHE[method] = (_time.monotonic(), out)
        return out

    async def notify_user(self, *, user_id: int, message: str) -> bool:
        """Bitrix chat notification — works when mail is not available to the webhook."""
        try:
            await self._call(
                "im.notify.system.add",
                {"USER_ID": user_id, "MESSAGE": message},
            )
        except BitrixApiError as exc:
            logger.warning(
                "FAIL Bitrix chat | user_id=%s reason=%s fix=%s detail=%s",
                user_id,
                exc.code,
                (
                    "retry_later_or_check_bitrix_reachability"
                    if exc.code == "connect_timeout"
                    else (
                        f"add_scope={exc.missing_scope}"
                        if exc.missing_scope
                        else "check_im_scope_and_user_id"
                    )
                ),
                (exc.description or "")[:200] or "-",
            )
            return False
        except Exception:
            logger.exception("FAIL Bitrix chat | user_id=%s reason=unexpected_error", user_id)
            return False
        logger.info("OK Bitrix chat | user_id=%s", user_id)
        return True

    def extract_lead_amount(self, lead: dict[str, Any]) -> Decimal:
        return extract_amount(lead, self.settings.bitrix_field_lead_amount)

    def extract_customer_details(self, lead: dict[str, Any]) -> tuple[str | None, str | None]:
        return parse_lead_customer_details(
            lead,
            client_email_field=self.settings.bitrix_field_client_email,
            fallback_email_field=self.settings.bitrix_field_customer_email,
        )

    async def resolve_customer_details(
        self, lead: dict[str, Any]
    ) -> tuple[str | None, str | None]:
        """Prefer Contact card email over lead 'Email domains' UF."""
        email, name = self.extract_customer_details(lead)
        contact_id = _contact_id_from_lead(lead)
        if not contact_id:
            return email, name
        contact = await self.get_contact(contact_id)
        if not contact:
            return email, name
        contact_email, contact_name = parse_contact_customer_details(contact)
        if contact_email:
            email = contact_email
        if not name and contact_name:
            name = contact_name
        return email, name


def _mail_fix_hint(exc: BitrixApiError) -> str:
    """Human-readable next step for the common Bitrix mail failures."""
    code = (exc.code or "").lower()
    detail = (exc.description or "").lower()

    if code in ("error_method_not_found", "method_not_found") or "method not found" in detail:
        return (
            "Bitrix portal does not expose mail.message.send — "
            "connect a mailbox in Bitrix Mail (Mail → connect mailbox), "
            "then set BITRIX_MAIL_FROM to that sender address; "
            "scope alone is not enough"
        )
    if code == "insufficient_scope" or exc.missing_scope == "mail":
        return "add_mail_scope_on_inbound_webhook_and_reconnect_token"
    if code in ("access_denied", "forbidden"):
        return "webhook_user_needs_mail_permission_or_mailbox_access"
    if "sender" in detail or "from" in detail:
        return "set_BITRIX_MAIL_FROM_to_an_address_returned_by_mail.mailbox.senders"
    if exc.missing_scope:
        return f"add_scope={exc.missing_scope}"
    return "check_BITRIX_MAIL_FROM_and_connected_Bitrix_mailbox"
