"""Cross-sell split: one lead per course once a multi-course lead is paid.

When a paid lead with three courses reaches Deal Won (every course has its admission
details), and the switch in Settings is on:

  * the lead keeps only its FIRST course (and that course's lab / study material),
  * every other course becomes a new lead with the parent's name and Source "Cross Sell", with:
      - every field of the parent lead (contact, company, source, notes, all custom fields),
      - that course's products and price,
      - the payment information as that course's share (split by course price),
      - that course's admission details,
      - the parent's files (payment proof, invoice, every file field),
      - every comment and file from the parent's timeline, and a summary of the payment,
  * each cross-sell lead goes through the same Bitrix trigger as the parent, so the robots
    make its cards exactly as they do for any paid lead.

The parent's payment fields become its own course's share too (see ``split_amounts``); the
app keeps the whole order and puts it on the one Finance, Balance Due and General card,
which the robots make from the parent's Sales card (they skip the cross-sell Sales cards).
Every new lead carries its split key; a retry finds it instead of making another.

When the Admissions form holds the order (``bought_courses``), the courses are the ones
BOUGHT and the lead's Products (the enquiry) are left as they are. The lead keeps the
bought course it enquired about; when none of it was bought, every bought course gets a
new lead and the enquiry lead keeps its amounts (the payment follow-up closes it as lost).
"""

from __future__ import annotations

import logging
from decimal import Decimal
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.config import Settings, get_settings
from app.integrations.bitrix import CATALOG_PRODUCT_KIND_KEY, _product_row_id
from app.integrations.factory import get_bitrix_client
from app.models.app_setting import AppSetting
from app.models.customer_workflow import CustomerWorkflow
from app.models.lead_admission import LeadAdmission, LeadBoughtCourse
from app.models.lead_split import LeadSplit
from app.services.course_cards import CENT
from app.services import bought_courses, split_amounts

logger = logging.getLogger(__name__)

SETTING_ENABLED = "crosssell_split_enabled"

# Never copied from the parent: identity, history and what the split sets itself.
NOT_COPIED = {
    "ID", "TITLE", "STATUS_ID", "STATUS_SEMANTIC_ID", "STATUS_DESCRIPTION", "OPPORTUNITY",
    "IS_MANUAL_OPPORTUNITY", "DATE_CREATE", "DATE_MODIFY", "CREATED_BY_ID", "MODIFY_BY_ID",
    "DATE_CLOSED", "MOVED_BY_ID", "MOVED_TIME", "LAST_ACTIVITY_TIME", "LAST_ACTIVITY_BY",
    "LAST_COMMUNICATION_TIME", "IS_RETURN_CUSTOMER", "ORIGINATOR_ID", "ORIGIN_ID",
    "HAS_PHONE", "HAS_EMAIL", "HAS_IMOL", "LEAD_SUMMARY",
}
MULTI_FIELDS = ("PHONE", "EMAIL", "WEB", "IM")


def _blank(value: Any) -> bool:
    return value in (None, "", [], {})


def single_home_for_addons(bundles: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A lab or study material linked to several courses on the lead appears in each
    course's bundle. B2C Ops shows it on every card; a split lead carries money, so it
    stays with the FIRST course only and is not copied (or charged) twice."""
    from app.integrations.bitrix import (
        CATALOG_PRODUCT_KIND_KEY,
        PRODUCT_KIND_UNSET,
        _product_row_id,
        is_catalog_addon_kind,
    )

    seen: set[int] = set()
    out: list[dict[str, Any]] = []
    for bundle in bundles:
        kept = []
        for product in bundle["products"]:
            pid = _product_row_id(product)
            kind = str(product.get(CATALOG_PRODUCT_KIND_KEY) or PRODUCT_KIND_UNSET)
            if pid is not None and is_catalog_addon_kind(kind):
                if pid in seen:
                    continue
                seen.add(pid)
            kept.append(product)
        out.append(dict(bundle, products=kept))
    return out


class CrossSellSplit:
    def __init__(self, db: Session, settings: Settings | None = None, bitrix: Any = None):
        self.db = db
        self.settings = settings or get_settings()
        self.bitrix = bitrix or get_bitrix_client(self.settings)

    # ── the switch ────────────────────────────────────────────────────────────
    def is_on(self) -> bool:
        row = self.db.get(AppSetting, SETTING_ENABLED)
        return bool(row and row.value == "1")

    def missing_setup(self) -> list[str]:
        if not (self.settings.bitrix_field_lead_crosssell_key or "").strip():
            return ["BITRIX_FIELD_LEAD_CROSSSELL_KEY (lead field for the cross-sell key)"]
        return []

    def active(self) -> bool:
        return self.is_on() and not self.missing_setup()

    def status(self) -> dict[str, Any]:
        rows = self.db.scalars(select(LeadSplit).order_by(LeadSplit.id.desc()).limit(200)).all()
        parents: dict[int, dict[str, Any]] = {}
        for row in rows:
            parent = parents.setdefault(row.parent_lead_id, {"parent_lead_id": row.parent_lead_id, "leads": []})
            parent["leads"].append({"course": row.course_name, "lead_id": row.child_lead_id,
                                    "triggered": bool(row.triggered)})
        return {
            "enabled": self.is_on(),
            "missing_setup": self.missing_setup(),
            "recent": list(parents.values())[:20],
        }

    def set_on(self, on: bool, staff_id: int | None) -> dict[str, Any]:
        if on and self.missing_setup():
            raise ValueError("Set up first: " + "; ".join(self.missing_setup()))
        row = self.db.get(AppSetting, SETTING_ENABLED)
        if row is None:
            row = AppSetting(key=SETTING_ENABLED, value="0")
            self.db.add(row)
        row.value = "1" if on else "0"
        row.updated_by_id = staff_id
        self.db.commit()
        return self.status()

    # ── planning ──────────────────────────────────────────────────────────────
    async def _order(self, lead_id: int) -> tuple[list[dict[str, Any]], int | None, bool]:
        """(course bundles of the order, which one the lead keeps, whether the Admissions
        form holds the order). The kept one is None when no enquired course was bought."""
        from app.integrations.bitrix import group_course_product_bundles

        bought = bought_courses.holds_order(self.db, self.settings, lead_id) and bool(
            bought_courses.entries(self.db, lead_id)
        )
        if bought:
            rows = bought_courses.all_rows(self.db, lead_id)
        else:
            rows = await self.bitrix.list_product_rows(owner_type="L", owner_id=lead_id)
        rows = await self.bitrix.enrich_product_rows_with_catalog(rows)
        bundles = single_home_for_addons(group_course_product_bundles(rows))
        keep: int | None = 0 if bundles else None
        if bought:
            asked = await bought_courses.enquired(self.bitrix, lead_id)
            # A lead with no Products enquired about nothing in particular: it keeps the first.
            if asked:
                keep = bought_courses.matching_bundle(self.db, lead_id, bundles, asked)
        return bundles, keep, bought

    def _plan(self, workflow: CustomerWorkflow, bundles: list[dict[str, Any]]) -> list[LeadSplit]:
        """Save which of these courses goes to which new lead, once. Later runs reuse
        the plan."""
        from app.integrations.bitrix import _bundle_display_name, _bundle_opportunity
        from app.services.admission_service import product_key
        from app.integrations.bitrix import CATALOG_PRODUCT_KIND_KEY, is_catalog_addon_kind

        lead_id = int(workflow.bitrix_lead_id)
        saved = self.db.scalars(
            select(LeadSplit).where(LeadSplit.parent_lead_id == lead_id).order_by(LeadSplit.id)
        ).all()
        if saved:
            return list(saved)
        plan: list[LeadSplit] = []
        for n, bundle in enumerate(bundles, start=1):
            qty = int(bundle.get("quantity") or 1)
            products = [dict(p, quantity=qty) for p in bundle["products"]]
            anchor = next(
                (p for p in products if not is_catalog_addon_kind(p.get(CATALOG_PRODUCT_KIND_KEY))),
                products[0],
            )
            amount = Decimal(str(_bundle_opportunity(bundle["products"]) or "0")) * qty
            row = LeadSplit(
                workflow_id=workflow.id,
                parent_lead_id=lead_id,
                split_key=f"LP-{lead_id}-xs-{n}",
                course_key=product_key(anchor),
                course_name=_bundle_display_name(bundle["products"])[:500],
                rows=[{k: v for k, v in p.items() if not str(k).startswith("_")} for p in products],
                amount=amount.quantize(CENT),
            )
            self.db.add(row)
            plan.append(row)
        self.db.commit()
        return plan

    # ── the split ─────────────────────────────────────────────────────────────
    async def split(
        self, workflow: CustomerWorkflow, *, fire_trigger: bool
    ) -> dict[str, Any]:
        """Split the paid lead. Returns {"status": "split", ...}; anything else = untouched."""
        from app.integrations.bitrix import _bundle_display_name, _bundle_opportunity
        from app.services import admission_fields as af

        if not self.active():
            return {"status": "off"}
        lead_id = int(workflow.bitrix_lead_id)
        parent = await self.bitrix.get_lead(lead_id)
        bundles, keep, bought = await self._order(lead_id)
        moving = [b for i, b in enumerate(bundles) if i != keep]
        already = self.db.scalars(
            select(LeadSplit).where(LeadSplit.parent_lead_id == lead_id)
        ).first()
        if not moving and already is None:
            return {"status": "single_course"}

        plan = self._plan(workflow, moving)
        not_bought = bought and keep is None
        if not_bought:
            bought_courses.mark_not_bought(self.db, lead_id)
        # The parent's share is the course it keeps (its first one), whether or not an
        # earlier attempt already trimmed the lead down to it.
        kept = bundles[keep] if keep is not None else None
        kept_amount = Decimal("0")
        if kept is not None:
            kept_amount = Decimal(str(_bundle_opportunity(kept["products"]) or "0")) * int(
                kept.get("quantity") or 1
            )
        split_amounts.remember_parent_amount(self.db, lead_id, kept_amount)
        shares = dict(zip(
            [p.split_key for p in plan],
            (await self._shares(workflow, plan))[1:],
        ))

        meta = await self.bitrix.get_lead_field_meta()
        lead_enums = await self.bitrix.get_entity_enum_ids("lead")
        base = self._copyable(parent, meta)
        who, missing_identity = await self.identity(workflow, parent)
        base.update(who)
        try:
            files = await self.bitrix.lead_file_payloads(parent)
        except Exception:
            files = {}
            logger.exception("Cross-sell: parent files not copied | lead=%s", lead_id)
        currency = str(parent.get("CURRENCY_ID") or workflow.currency or "AED")
        title = str(parent.get("TITLE") or workflow.customer_name or f"Lead {lead_id}")
        prefix = self.settings.crosssell_title_prefix or ""
        source_id = (self.settings.crosssell_source_id or "").strip()
        key_field = self.settings.bitrix_field_lead_crosssell_key
        records = {
            r.product_key: r for r in self.db.scalars(
                select(LeadAdmission).where(LeadAdmission.lead_id == lead_id)
            ).all()
        }

        hawkeye_field = (self.settings.bitrix_field_lead_hawkeye or "").strip()
        source_field = (self.settings.bitrix_field_lead_source_crosssell or "").strip()
        yes = self.settings.bitrix_lead_source_crosssell_yes_enum
        no = self.settings.bitrix_lead_source_crosssell_no_enum

        made: list[dict[str, Any]] = []
        for position, item in enumerate(plan):
            if not item.child_lead_id:
                found = await self.bitrix.find_lead_ids_by_field(key_field, item.split_key)
                if found:
                    item.child_lead_id = found[0]
                else:
                    fields = dict(base)
                    fields.update(files)
                    record = records.get(item.course_key)
                    if record is not None and record.values:
                        fields.update(af.to_bitrix_fields(
                            record.values, entity="lead", enum_ids=lead_enums, currency=currency
                        ))
                    if hawkeye_field:
                        hawkeye = await self._hawkeye(item)
                        if hawkeye:
                            fields[hawkeye_field] = hawkeye
                    if source_id:
                        fields["SOURCE_ID"] = source_id
                    if bought and source_field:
                        # One lead of the order makes its Finance card: the first new one
                        # when the enquiry lead is not part of the order.
                        fields[source_field] = yes if not_bought and position == 0 else no
                    fields.update({
                        "TITLE": f"{prefix}{title}",
                        "STATUS_ID": parent.get("STATUS_ID"),
                        "OPPORTUNITY": str(Decimal(item.amount).quantize(CENT)),
                        "CURRENCY_ID": currency,
                        key_field: item.split_key,
                    })
                    if bought:
                        fields["IS_MANUAL_OPPORTUNITY"] = "Y"
                    try:
                        item.child_lead_id = await self.bitrix.add_lead(fields)
                    except Exception as exc:
                        await self._explain_refusal(lead_id, item.course_name, missing_identity, exc)
                        raise
                self.db.commit()
                await self.bitrix.set_lead_product_rows(int(item.child_lead_id), list(item.rows))
                if bought:
                    self._copy_bought(lead_id, int(item.child_lead_id), list(item.rows))
                # Its course already has details: copy them so nobody is asked again.
                record = records.get(item.course_key)
                if record is not None and self.db.scalar(
                    select(LeadAdmission).where(
                        LeadAdmission.lead_id == int(item.child_lead_id),
                        LeadAdmission.product_key == item.course_key,
                    )
                ) is None:
                    self.db.add(LeadAdmission(
                        lead_id=int(item.child_lead_id), product_key=item.course_key,
                        product_id=record.product_id, product_name=record.product_name,
                        values=dict(record.values or {}), complete=record.complete,
                        updated_by_id=record.updated_by_id, updated_by_name=record.updated_by_name,
                    ))
                    self.db.commit()
            if not item.comments_copied:
                await self._copy_timeline(workflow, parent, item, shares[item.split_key], currency)
                item.comments_copied = True
                self.db.commit()
            made.append({"course": item.course_name, "lead_id": int(item.child_lead_id)})

        if bought:
            # The lead's Products stay: they are what the customer enquired about.
            closed = False
            if not_bought:
                # Here, not after the triggers: one of them failing must not leave the
                # enquiry lead open.
                closed = await bought_courses.close_as_lost(self.bitrix, lead_id)
            await self._note_split(
                lead_id, made, kept and _bundle_display_name(kept["products"]), closed=closed
            )
            if source_field and not not_bought:
                await self.bitrix.update_lead_fields(lead_id, {source_field: yes})
        # The parent keeps its first course only.
        elif len(bundles) > 1:
            # Still lists several courses (first run, or a retry after a failed attempt).
            await self.bitrix.set_lead_product_rows(
                lead_id,
                [dict(p, quantity=int(bundles[0].get("quantity") or 1)) for p in bundles[0]["products"]],
            )
            links = ", ".join(f"lead {m['lead_id']} ({m['course']})" for m in made)
            await self.bitrix.add_timeline_comment(
                entity_type="lead", entity_id=lead_id,
                comment=f"Split by course after payment. This lead keeps its first course; "
                        f"the other courses are now cross-sell leads: {links}.",
            )

        # Every lead, the parent included, now shows its own share of the money, before
        # the robots copy it onto the Sales cards.
        await split_amounts.write_course_shares(self.db, self.settings, self.bitrix, workflow)
        if bought and not not_bought:
            # The lead's Amount follows its enquiry Products unless it is set by hand.
            share = (await self._shares(workflow, plan))[0]
            await self.bitrix.update_lead_fields(
                lead_id, {"OPPORTUNITY": str(share.total), "IS_MANUAL_OPPORTUNITY": "Y"}
            )

        if fire_trigger:
            for item in plan:
                if item.triggered:
                    continue
                try:
                    triggered = await self.bitrix.trigger_invoice_sent(int(item.child_lead_id))
                except Exception:
                    triggered = False
                    logger.exception("Cross-sell lead not triggered | lead=%s", item.child_lead_id)
                if triggered:
                    item.triggered = True
                    self.db.commit()
                else:
                    raise RuntimeError(f"The trigger did not run for cross-sell lead {item.child_lead_id}")

        logger.info("Cross-sell split | lead=%s new leads=%s", lead_id, made)
        return {"status": "split", "leads": made}

    def _copy_bought(self, parent_id: int, child_id: int, rows: list[dict[str, Any]]) -> None:
        """The new lead's Admissions form shows what it holds and for how much."""
        wanted = {int(r.get("productId") or 0) for r in rows}
        have = {int(e.product_id) for e in bought_courses.entries(self.db, child_id)}
        for position, entry in enumerate(bought_courses.entries(self.db, parent_id)):
            if int(entry.product_id) in wanted - have:
                self.db.add(LeadBoughtCourse(
                    lead_id=child_id, product_id=entry.product_id, family_id=entry.family_id,
                    product_name=entry.product_name, price=entry.price,
                    tax_rate=entry.tax_rate, position=position,
                    updated_by_id=entry.updated_by_id,
                ))
        self.db.commit()

    async def _note_split(
        self, lead_id: int, made: list[dict[str, Any]], kept: str | None, *, closed: bool
    ) -> None:
        """Say once, on the enquiry lead, where each bought course went."""
        key = f"split_note:{lead_id}"
        if self.db.get(AppSetting, key) is not None:
            return
        links = ", ".join(f"lead {m['lead_id']} ({m['course']})" for m in made)
        text = (
            f"Split by course after payment. This lead keeps {kept}; the other bought "
            f"courses are now cross-sell leads: {links}."
            if kept else
            "The course enquired about was not bought. "
            + ("This lead is closed as Deal Lost" if closed else "Move this lead to Deal Lost by hand")
            + f"; the bought courses are on these leads: {links}."
        )
        await self.bitrix.add_timeline_comment(entity_type="lead", entity_id=lead_id, comment=text)
        self.db.add(AppSetting(key=key, value="1"))
        self.db.commit()

    async def _shares(
        self, workflow: CustomerWorkflow, plan: list[LeadSplit]
    ) -> list[split_amounts.Share]:
        """The parent's share, then each moved course's, in the order of the plan."""
        first = await split_amounts.parent_amount(self.db, self.bitrix, workflow.bitrix_lead_id)
        return split_amounts.allocate(
            [first] + [Decimal(p.amount) for p in plan],
            workflow.total_amount,
            split_amounts.order_plan(workflow),
            workflow.amount_paid,
        )

    async def identity(
        self, workflow: CustomerWorkflow, parent: dict[str, Any]
    ) -> tuple[dict[str, Any], list[str]]:
        """Name, phone and email for a new lead, and what is still missing.

        Many leads keep these only on the contact card, so the lead's own fields are
        empty. Bitrix will not make a lead without them, so take them from the lead, then
        the contact card, then what the customer gave the app.
        """
        contact: dict[str, Any] = {}
        contact_id = parent.get("CONTACT_ID")
        if contact_id:
            try:
                contact = await self.bitrix.get_contact(int(contact_id)) or {}
            except Exception:
                logger.exception("Cross-sell: contact %s not read | lead=%s", contact_id, parent.get("ID"))

        def multi(code: str, fallback: str | None) -> list[dict[str, str]]:
            for source in (parent, contact):
                rows = [
                    {"VALUE": v.get("VALUE"), "VALUE_TYPE": v.get("VALUE_TYPE") or "WORK"}
                    for v in (source.get(code) or []) if isinstance(v, dict) and v.get("VALUE")
                ]
                if rows:
                    return rows
            return [{"VALUE": fallback, "VALUE_TYPE": "WORK"}] if fallback else []

        out: dict[str, Any] = {}
        phone = multi("PHONE", workflow.customer_phone)
        email = multi("EMAIL", workflow.customer_email)
        if phone:
            out["PHONE"] = phone
        if email:
            out["EMAIL"] = email
        for code in ("NAME", "LAST_NAME", "COMPANY_TITLE"):
            value = parent.get(code) or contact.get(code)
            if not value and code == "NAME":
                value = workflow.customer_name
            if not value and code == "COMPANY_TITLE":
                # Agents type the company into a custom "Company Name" field; Bitrix's
                # own company name is what a new lead is checked against.
                for field in (self.settings.bitrix_field_lead_company_name_fields or "").split(","):
                    field = field.strip()
                    text = str(parent.get(field) or "").strip() if field else ""
                    if text:
                        value = text
                        break
            if value:
                out[code] = value
        missing: list[str] = []
        if not phone:
            missing.append("phone number")
        if not email:
            missing.append("email")
        if not (out.get("NAME") or out.get("LAST_NAME") or out.get("COMPANY_TITLE")):
            missing.append("name")
        return out, missing

    async def problems(
        self, workflow: CustomerWorkflow, lead: dict[str, Any] | None = None
    ) -> list[str]:
        """Before payment: what would make the split of this lead come out wrong, as
        sentences an agent can act on. Empty when the lead has one course or all is fine."""
        from app.integrations.bitrix import (
            CATALOG_PRODUCT_KIND_KEY,
            PRODUCT_KIND_UNSET,
            _bundle_opportunity,
            is_catalog_addon_kind,
        )

        lead_id = int(workflow.bitrix_lead_id)
        if not self.active():
            if bought_courses.holds_order(self.db, self.settings, lead_id):
                bundles, keep, bought = await self._order(lead_id)
                if bought and (keep is None or len(bundles) > 1):
                    return [
                        "This order needs a lead for each course. Switch on the cross-sell "
                        "split in Settings."
                    ]
            return []
        bundles, keep, bought = await self._order(lead_id)
        if not bundles or (len(bundles) < 2 and keep is not None):
            return []
        lead = lead or await self.bitrix.get_lead(lead_id)
        found: list[str] = []
        for bundle in bundles:
            title = str(bundle.get("title") or "A product")
            only_addons = all(
                is_catalog_addon_kind(str(p.get(CATALOG_PRODUCT_KIND_KEY) or PRODUCT_KIND_UNSET))
                for p in bundle["products"]
            )
            if only_addons:
                found.append(
                    f"{title} is a lab / study material that is not linked to any course on "
                    "this lead, so it would become a lead of its own. Set its Associated "
                    "course in the catalog, or remove it from the lead."
                )
            amount = Decimal(str(_bundle_opportunity(bundle["products"]) or "0"))
            if amount <= 0:
                found.append(f"{title} has no price, so its lead would carry AED 0.")
        who, missing = await self.identity(workflow, lead)
        if missing:
            found.append(f"The contact card and the lead have no {' and no '.join(missing)}.")
        if not who.get("COMPANY_TITLE"):
            found.append(
                "The lead has no Company Name. Bitrix will not make the other courses' "
                "leads without one."
            )
        return found

    async def preflight(self, workflow: CustomerWorkflow, lead: dict[str, Any] | None = None) -> list[str]:
        """Before payment: what a split of this lead would be missing (empty when fine)."""
        if not self.active():
            return []
        bundles, keep, _ = await self._order(int(workflow.bitrix_lead_id))
        if not bundles or (len(bundles) < 2 and keep is not None):
            return []
        lead = lead or await self.bitrix.get_lead(int(workflow.bitrix_lead_id))
        _, missing = await self.identity(workflow, lead)
        return missing

    async def _hawkeye(self, item: Any) -> str | None:
        """Hawkeye / Non Hawkeye of the new lead's own course, from the catalog. The parent's
        value belongs to the parent's course, so it must not be copied. None when the catalog
        does not say: the copied value then stays."""
        rows = sorted(
            (r for r in item.rows if isinstance(r, dict)),
            key=lambda r: r.get(CATALOG_PRODUCT_KIND_KEY) != "course",
        )
        for row in rows:
            product_id = _product_row_id(row)
            if product_id is None:
                continue
            try:
                label = await self.bitrix.get_course_hawkeye(product_id)
            except Exception:
                logger.warning("Cross-sell: Hawkeye not read | product=%s", product_id, exc_info=True)
                continue
            if label:
                return label
        return None

    def _copyable(self, parent: dict[str, Any], meta: dict[str, dict[str, Any]]) -> dict[str, Any]:
        """Every field of the parent that a new lead can take (files are added separately)."""
        own_markers = {
            (self.settings.bitrix_field_lead_crosssell_key or "").strip(),
            (self.settings.bitrix_field_lead_cards_by_app or "").strip(),
            (self.settings.bitrix_field_admission_status or "").strip(),
        }
        if bought_courses.active(self.settings):
            own_markers.add((self.settings.bitrix_field_lead_source_crosssell or "").strip())
        out: dict[str, Any] = {}
        for code, value in parent.items():
            if code in NOT_COPIED or code in own_markers or code.startswith("~") or _blank(value):
                continue
            spec = meta.get(code) or {}
            if spec.get("isReadOnly") or spec.get("type") == "file":
                continue
            if code in MULTI_FIELDS and isinstance(value, list):
                value = [
                    {"VALUE": v.get("VALUE"), "VALUE_TYPE": v.get("VALUE_TYPE") or "WORK"}
                    for v in value if isinstance(v, dict) and v.get("VALUE")
                ]
                if not value:
                    continue
            out[code] = value
        return out

    async def _explain_refusal(
        self, lead_id: int, course: str, missing: list[str], exc: Exception
    ) -> None:
        """Say on the lead why a cross-sell lead could not be made, so someone can fix it."""
        reason = str(exc)
        if "error_description" in reason:
            reason = reason.split('"error_description":', 1)[-1].strip(' "}{')
        todo = (
            f"Add the {' and '.join(missing)} to the contact card (or the lead). "
            if missing else ""
        )
        if "company name" in reason.lower():
            todo += (
                "Fill the lead's Company Name field (the app copies it to the new lead). "
            )
        try:
            await self.bitrix.add_timeline_comment(
                entity_type="lead", entity_id=lead_id,
                comment=(
                    f"Cross-sell lead for {course} could not be made: {reason[:300]}\n"
                    f"{todo}The app tries again by itself, or press Create & send invoice "
                    f"in Finance once it is fixed."
                ),
            )
        except Exception:
            logger.exception("Cross-sell: refusal note not posted | lead=%s", lead_id)

    async def _copy_timeline(
        self,
        workflow: CustomerWorkflow,
        parent: dict[str, Any],
        item: LeadSplit,
        share: split_amounts.Share,
        currency: str,
    ) -> None:
        """A payment summary, then every parent timeline comment with its files."""
        child = int(item.child_lead_id)
        await self.bitrix.add_timeline_comment(
            entity_type="lead", entity_id=child,
            comment=(
                f"Cross-sell lead made from lead {parent.get('ID')} after payment.\n"
                f"Course: {item.course_name}\n"
                f"This course: {share.paid:,.2f} paid of {share.total:,.2f} {currency} "
                f"(order: {Decimal(workflow.amount_paid):,.2f} paid of "
                f"{Decimal(workflow.total_amount):,.2f}, status {workflow.payment_status})"
            ),
        )
        comments = await self.bitrix.list_timeline_comments(
            entity_type="lead", entity_id=int(parent.get("ID") or workflow.bitrix_lead_id)
        )
        for comment in comments:
            files: list[tuple[str, bytes]] = []
            raw_files = comment.get("FILES") or {}
            entries = raw_files.values() if isinstance(raw_files, dict) else raw_files
            missed: list[str] = []
            for entry in entries or []:
                if not isinstance(entry, dict):
                    continue
                got = await self.bitrix.download_timeline_file(entry)
                if got:
                    files.append(got)
                else:
                    missed.append(str(entry.get("name") or "file"))
            text = str(comment.get("COMMENT") or "").strip()
            when = str(comment.get("CREATED") or "")[:16].replace("T", " ")
            note = f"[From lead {parent.get('ID')}, {when}]\n{text}".strip()
            if missed:
                note += "\n(Files not copied: " + ", ".join(missed) + ")"
            await self.bitrix.add_timeline_comment(
                entity_type="lead", entity_id=child, comment=note, files=files or None
            )
