"""Finance-manager verification holds side effects only while the switch is on."""

from decimal import Decimal

from app.config import Settings
from app.models.customer_workflow import CustomerWorkflow
from app.models.finance_verification import STATUS_PENDING, FinanceVerification
from app.models.payment_transaction import PaymentTransaction
from app.models.staff_user import ROLE_ADMIN, StaffUser
from app.services.finance_verification_service import FinanceVerificationService
from app.services.staff_auth import hash_password


def _settings(**kwargs) -> Settings:
    base = dict(
        database_url="sqlite://",
        use_mock_integrations=True,
        finance_manager_verification=False,
    )
    base.update(kwargs)
    return Settings(**base)


def _workflow(db) -> CustomerWorkflow:
    row = CustomerWorkflow(
        bitrix_lead_id=595001,
        customer_name="Ada",
        total_amount=Decimal("10.00"),
        amount_paid=Decimal("10.00"),
        currency="AED",
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def _txn(db, workflow: CustomerWorkflow) -> PaymentTransaction:
    row = PaymentTransaction(
        workflow_id=workflow.id,
        transaction_id="PAY-1",
        amount=Decimal("10.00"),
        currency="AED",
        remaining_balance=Decimal("0.00"),
        source_type="online",
        success=True,
    )
    db.add(row)
    db.commit()
    db.refresh(row)
    return row


def test_switch_off_does_not_hold(db_session):
    workflow = _workflow(db_session)
    txn = _txn(db_session, workflow)
    service = FinanceVerificationService(db_session, _settings())
    held = service.hold_if_required(
        workflow,
        txn,
        amount=Decimal("10.00"),
        currency="AED",
        comment_prefix="Payment successful",
        skip_zoho=False,
        skip_deals=False,
        finance_release=False,
        dev_simulate=False,
    )
    assert held is False
    assert db_session.query(FinanceVerification).count() == 0


def test_switch_on_queues_and_admin_can_turn_it_off(db_session):
    workflow = _workflow(db_session)
    txn = _txn(db_session, workflow)
    admin = StaffUser(
        email="admin@example.com",
        name="Admin",
        password_hash=hash_password("secret1"),
        role=ROLE_ADMIN,
        is_active=True,
    )
    db_session.add(admin)
    db_session.commit()
    service = FinanceVerificationService(
        db_session, _settings(finance_manager_verification=True)
    )
    assert service.is_enabled() is True
    held = service.hold_if_required(
        workflow,
        txn,
        amount=Decimal("10.00"),
        currency="AED",
        comment_prefix="Payment successful",
        skip_zoho=False,
        skip_deals=False,
        finance_release=False,
        dev_simulate=False,
    )
    assert held is True
    queued = db_session.query(FinanceVerification).one()
    assert queued.status == STATUS_PENDING
    # A second pass does not create another row.
    assert (
        service.hold_if_required(
            workflow,
            txn,
            amount=Decimal("10.00"),
            currency="AED",
            comment_prefix="Payment successful",
            skip_zoho=False,
            skip_deals=False,
            finance_release=False,
            dev_simulate=False,
        )
        is True
    )
    assert db_session.query(FinanceVerification).count() == 1
    service.set_enabled(False, admin)
    assert service.is_enabled() is False


def _admin(db) -> StaffUser:
    admin = StaffUser(
        email="admin2@example.com", name="Admin", password_hash=hash_password("secret1"),
        role=ROLE_ADMIN, is_active=True,
    )
    db.add(admin)
    db.commit()
    return admin


def _held(service, workflow, txn) -> bool:
    return service.hold_if_required(
        workflow, txn, amount=Decimal("10.00"), currency="AED", comment_prefix="Payment successful",
        skip_zoho=False, skip_deals=False, finance_release=False, dev_simulate=False,
    )


def test_each_payment_type_can_be_switched_on_by_itself(db_session):
    from app.services.finance_verification_service import channel_of

    admin = _admin(db_session)
    service = FinanceVerificationService(db_session, _settings())  # the all-payments switch is off
    assert [c["enabled"] for c in service.channel_settings()] == [False] * 6
    assert service.is_enabled() is False

    service.set_channel("bank_transfer", True, admin)
    service.set_channel("cash", True, admin)
    on = {c["channel"] for c in service.channel_settings() if c["enabled"]}
    assert on == {"bank_transfer", "cash"} and service.is_enabled() is True

    # Cash and bank transfer wait; online card and POS do not.
    for n, (source, expected) in enumerate(
        [("cash", True), ("bank_transfer", True), ("card", False), ("pos", False), ("tabby", False)]
    ):
        workflow = CustomerWorkflow(
            bitrix_lead_id=596000 + n, customer_name="Ada", total_amount=Decimal("10"),
            amount_paid=Decimal("10"), currency="AED")
        db_session.add(workflow)
        db_session.commit()
        txn = PaymentTransaction(
            workflow_id=workflow.id, transaction_id=f"T-{n}", amount=Decimal("10"), currency="AED",
            remaining_balance=Decimal("0"), source_type=source, success=True)
        db_session.add(txn)
        db_session.commit()
        assert _held(service, workflow, txn) is expected, source
    # A Paymob payment type such as "card" or "wallet" counts as online.
    assert channel_of("card") == "online" and channel_of(None) == "online"
    assert channel_of("Bank_Transfer") == "bank_transfer"


def test_a_single_type_can_be_off_while_the_rest_are_on_and_the_master_switch_resets_them(db_session):
    admin = _admin(db_session)
    service = FinanceVerificationService(db_session, _settings(finance_manager_verification=True))
    assert all(c["enabled"] for c in service.channel_settings())

    service.set_channel("cash", False, admin)
    state = {c["channel"]: c["enabled"] for c in service.channel_settings()}
    assert state["cash"] is False and state["online"] is True and service.is_enabled() is True

    service.set_enabled(True, admin)  # "all payments" puts every type back on
    assert all(c["enabled"] for c in service.channel_settings())
    service.set_enabled(False, admin)
    assert not any(c["enabled"] for c in service.channel_settings())
    assert service.is_enabled() is False

    try:
        service.set_channel("crypto", True, admin)
    except ValueError:
        pass
    else:
        raise AssertionError("an unknown payment type must be refused")
