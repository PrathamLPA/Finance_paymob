"""The Receivables list: who is overdue, due soon, on track, or fully paid."""

from datetime import date, timedelta
from decimal import Decimal

from app.models.customer_workflow import CustomerWorkflow
from app.models.staff_user import ROLE_EMPLOYEE, ROLE_MANAGER, StaffUser
from app.models.workflow_installment import WorkflowInstallment
from app.services.receivables import build_receivables
from app.services.staff_auth import hash_password

TODAY = date(2026, 12, 18)


def _order(db, lead, name, total, paid, plan):
    """plan: [(amount, days_from_today)], numbered from 1."""
    workflow = CustomerWorkflow(
        bitrix_lead_id=lead, customer_name=name, customer_email=f"{name.lower()}@example.com",
        total_amount=Decimal(total), amount_paid=Decimal(paid), currency="AED",
    )
    db.add(workflow)
    db.flush()
    for number, (amount, days) in enumerate(plan, 1):
        db.add(WorkflowInstallment(
            workflow_id=workflow.id, installment_number=number, amount=Decimal(amount),
            due_date=TODAY + timedelta(days=days)))
    db.commit()
    return workflow


def _seed(db):
    _order(db, 1, "Ada", "3000", "1000", [(1000, -40), (1000, -5), (1000, 25)])     # I2 is late
    _order(db, 2, "Ben", "2000", "1000", [(1000, -30), (1000, 3)])                   # I2 due in 3 days
    _order(db, 3, "Cyd", "3000", "1000", [(1000, -10), (1000, 30), (1000, 60)])      # next is far off
    _order(db, 4, "Dee", "1500", "1500", [(750, -60), (750, -30)])                   # fully paid
    _order(db, 5, "Eve", "900", "0", [])                                             # no plan at all
    _order(db, 6, "Fay", "2000", "1500", [(1000, -20), (1000, -2)])                  # part-paid, late


def _by_name(result):
    return {r["customer_name"]: r for r in result["items"]}


def test_every_order_gets_the_right_status_and_numbers(db_session):
    _seed(db_session)
    result = build_receivables(db_session, today=TODAY)
    rows = _by_name(result)
    assert {n: r["status"] for n, r in rows.items()} == {
        "Ada": "overdue", "Ben": "due_soon", "Cyd": "on_track", "Dee": "paid",
        "Eve": "unscheduled", "Fay": "overdue"}

    ada = rows["Ada"]
    assert (ada["left"], ada["overdue_amount"], ada["days_overdue"]) == ("2000.00", "1000.00", 5)
    assert [i["state"] for i in ada["installments"]] == ["paid", "overdue", "upcoming"]
    assert ada["next_due_date"] == (TODAY - timedelta(days=5)).isoformat()

    assert rows["Ben"]["next_due_amount"] == "1000.00" and rows["Ben"]["days_overdue"] == 0
    assert rows["Cyd"]["next_due_date"] == (TODAY + timedelta(days=30)).isoformat()
    assert rows["Dee"]["left"] == "0.00" and rows["Dee"]["next_due_date"] is None
    assert rows["Eve"]["left"] == "900.00" and rows["Eve"]["installments"] == []

    # Part payment: 1,500 covers I1 and half of I2, so 500 is still late.
    fay = rows["Fay"]
    assert fay["overdue_amount"] == "500.00"
    assert [(i["state"], i["left"]) for i in fay["installments"]] == [("paid", "0.00"), ("overdue", "500.00")]


def test_the_summary_and_the_counts_add_up(db_session):
    _seed(db_session)
    result = build_receivables(db_session, today=TODAY)
    assert result["counts"] == {
        "overdue": 2, "due_soon": 1, "on_track": 1, "unscheduled": 1, "paid": 1, "all": 6}
    s = result["summary"]
    # Still owed: Ada 2000 + Ben 1000 + Cyd 2000 + Eve 900 + Fay 500
    assert s["total_left"] == "6400.00"
    assert s["overdue_amount"] == "1500.00" and s["overdue_count"] == 2
    assert (s["due_soon_count"], s["due_soon_amount"]) == (1, "1000.00")
    assert (s["paid_count"], s["open_count"]) == (1, 5)


def test_filters_search_sort_and_the_due_date_range(db_session):
    _seed(db_session)
    late = build_receivables(db_session, today=TODAY, status="overdue")
    # The most overdue first: Fay is 2 days late, Ada 5, so Ada leads.
    assert [r["customer_name"] for r in late["items"]] == ["Ada", "Fay"]
    # The counts still describe everything, so the filter buttons keep their numbers.
    assert late["counts"]["all"] == 6

    assert [r["customer_name"] for r in build_receivables(db_session, today=TODAY, q="ben")["items"]] == ["Ben"]
    assert [r["customer_name"] for r in build_receivables(db_session, today=TODAY, q="eve@")["items"]] == ["Eve"]

    by_left = build_receivables(db_session, today=TODAY, status="all", sort_by="left", sort_dir="desc")
    assert [r["customer_name"] for r in by_left["items"]][:2] == ["Ada", "Cyd"]

    soon = build_receivables(
        db_session, today=TODAY, date_from=TODAY, date_to=TODAY + timedelta(days=7))
    assert [r["customer_name"] for r in soon["items"]] == ["Ben"]

    by_due = build_receivables(db_session, today=TODAY, sort_by="next_due", sort_dir="asc")
    assert [r["customer_name"] for r in by_due["items"]][-2:] == ["Dee", "Eve"]  # no due date: last


def test_the_receivables_route_is_for_managers_only(client, db_session):
    _seed(db_session)
    for email, role in (("fin@example.com", ROLE_MANAGER), ("desk@example.com", ROLE_EMPLOYEE)):
        db_session.add(StaffUser(email=email, name=email, password_hash=hash_password("secret1"),
                                 role=role, is_active=True))
    db_session.commit()

    def token(email):
        res = client.post("/api/staff/login", json={"email": email, "password": "secret1"})
        return {"Authorization": f"Bearer {res.json()['token']}"}

    ok = client.get("/api/staff/receivables?status=overdue", headers=token("fin@example.com"))
    assert ok.status_code == 200
    assert {r["customer_name"] for r in ok.json()["items"]} <= {"Ada", "Fay", "Ben", "Cyd", "Dee", "Eve"}
    assert client.get("/api/staff/receivables", headers=token("desk@example.com")).status_code == 403
    assert client.get("/api/staff/receivables?date_from=nope", headers=token("fin@example.com")).status_code == 400


def test_paymob_transaction_ids_show_and_can_be_searched(db_session):
    from app.models.payment_transaction import PaymentTransaction
    from app.services.cash_collection_service import CashCollectionService

    workflow = _order(db_session, 10, "Gus", "1000", "400", [(400, -3), (600, 20)])
    db_session.add_all([
        PaymentTransaction(workflow_id=workflow.id, transaction_id="130837277", paymob_order_id="9988",
                           amount=Decimal("400"), currency="AED", remaining_balance=Decimal("600"),
                           source_type="card"),
        PaymentTransaction(workflow_id=workflow.id, transaction_id="CASH-5", amount=Decimal("0"),
                           currency="AED", remaining_balance=Decimal("600"), source_type="cash"),
    ])
    db_session.commit()

    # Receivables: the payments sit on the order, and the id finds the order.
    row = _by_name(build_receivables(db_session, today=TODAY, q="130837277"))["Gus"]
    assert [(p["transaction_id"], p["channel"], p["amount"]) for p in row["payments"]] == [
        ("130837277", "online", "400.00"), ("CASH-5", "cash", "0.00")]

    # Transactions: the Paymob id and order id are returned and searchable.
    service = CashCollectionService(db_session)
    found = service.list_transactions(q="130837277")
    assert [t["transaction_id"] for t in found] == ["130837277"]
    assert found[0]["paymob_order_id"] == "9988"
    assert [t["transaction_id"] for t in service.list_transactions(q="9988")] == ["130837277"]
