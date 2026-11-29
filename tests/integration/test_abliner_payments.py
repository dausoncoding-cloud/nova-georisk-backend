"""Abliner Mobile Money M1: offers, creating a payment, status; pending is never paid. Abliner is mocked with
httpx.MockTransport; placeholders only (never real keys)."""
import logging
import uuid

import httpx
import pytest
from pydantic import SecretStr

from app.api.v1.endpoints.abliner_payments import get_abliner_client
from app.core.config import get_settings
from app.models.platform import SubscriptionStatus
from app.models.abliner import PaymentIntent
from app.models.billing import CreditLedgerEntry, Payment
from app.models.identity import MembershipRole, OrganizationMembership, User
from app.services.abliner.client import AblinerClient
from tests.integration.test_billing_credits import _tenant

@pytest.fixture(autouse=True, params=[False, True], ids=["enforcement-off", "enforcement-on"])
def enforcement(request, monkeypatch):
    """Every Abliner test runs with billing enforcement off (production today) and on."""
    monkeypatch.setattr(get_settings(), "billing_enforcement_enabled", request.param)
    return request.param


PHONE = "0712 345 678"
FULL = "255712345678"


class FakeAbliner:
    def __init__(self):
        self.calls = []
        self.reply = lambda request: httpx.Response(201, json={"status": "success", "data": {
            "id": f"tx_{len(self.calls)}", "status": "pending", "reference": "abl-ref"}})

    def handler(self, request):
        self.calls.append(request)
        return self.reply(request)

    def client(self):
        return AblinerClient(transport=httpx.MockTransport(self.handler))


@pytest.fixture()
def abliner(client, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "abliner_payments_enabled", True)
    monkeypatch.setattr(settings, "abliner_api_key", SecretStr("tsl_live_TEST_placeholder"))
    monkeypatch.setattr(settings, "abliner_webhook_secret", SecretStr("whsec_TEST_placeholder"))
    fake = FakeAbliner()
    client.app.dependency_overrides[get_abliner_client] = fake.client
    yield fake
    client.app.dependency_overrides.pop(get_abliner_client, None)


def _key():
    return {"Idempotency-Key": f"pay-{uuid.uuid4()}"}


def _pay(client, t, purpose="top_up", phone=PHONE, headers=None, key=None):
    return client.post("/api/v1/billing/abliner/payments", headers={**(headers or t.headers), **(key or _key())},
                       json={"subscription_id": str(t.sub.id), "purpose": purpose, "phone": phone})


def _as_production_before_apply_catalogue(db, plan_key="frris_wrris.researcher"):
    """Security review M2: the plan as production has it after the migration and before `apply-catalogue --apply`:
    the plans.v1.json prices in force and the plan stamped catalogue version 1. Set explicitly, so the test no
    longer depends on whether an earlier test left v1 (migration seed) or v2 (fixture re-seed) rows behind."""
    import json
    from pathlib import Path

    from app.models.platform import BillingPlan
    from app.services.billing import audit, catalogue
    from app.services.platform_admin import actions

    v1 = json.loads(Path(catalogue.CATALOGUE_PATH).with_name("plans.v1.json").read_text(encoding="utf-8"))
    family = plan_key.split(".")[0]
    item = next(entry for entry in v1["plans"][family] if entry["key"] == plan_key)
    actions.new_price_version(db, plan_key, monthly_price=item["monthly_price"],
                              top_up_credit_price=catalogue.top_up_credit_price(v1, family, item),
                              reason="test: v1 prices in force", actor=audit.Actor.command("pytest"),
                              source="plans.v1.json")
    plan = db.get(BillingPlan, plan_key)
    plan.metadata_json = {**(plan.metadata_json or {}), "catalogue_version": 1}
    db.commit()


def test_m2_mobile_money_never_charges_v1_prices(client, db_session, abliner):
    from app.services.billing import audit, catalogue

    t = _tenant(db_session, "ab-m2")
    _as_production_before_apply_catalogue(db_session)
    assert catalogue.current_price(db_session, "frris_wrris.researcher").top_up_credit_price == 10_000  # v1
    offers = {i["purpose"]: i for i in client.get(f"/api/v1/billing/abliner/offers?subscription_id={t.sub.id}",
                                                  headers=t.headers).json()["offers"]}
    for purpose in ("top_up", "renewal"):
        assert offers[purpose]["available"] is False and offers[purpose]["unavailable_code"] == "catalogue_not_applied"
        assert offers[purpose]["amount"] is None  # the v1 amount is not even quoted
    refused = _pay(client, t)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "catalogue_not_applied"
    assert abliner.calls == [] and db_session.query(PaymentIntent).filter_by(subscription_id=t.sub.id).count() == 0
    # The owner runs apply-catalogue --apply: the v2 price is charged.
    planned = catalogue.apply_catalogue(db_session, apply=True, actor=audit.Actor.command("apply-catalogue"))
    db_session.commit()
    assert {"plan": "frris_wrris.researcher", "change": "catalogue_version", "from": 1, "to": 2} in planned
    offers = {i["purpose"]: i for i in client.get(f"/api/v1/billing/abliner/offers?subscription_id={t.sub.id}",
                                                  headers=t.headers).json()["offers"]}
    assert (offers["top_up"]["available"], offers["top_up"]["amount"]) == (True, 150_000)
    assert _pay(client, t).json()["amount"] == 150_000


def test_offers_follow_plan_prices_and_the_gateway_limits(client, db_session, abliner, monkeypatch):
    from app.services.billing import audit, catalogue

    t = _tenant(db_session, "ab-offers")
    # Deterministic start (M2): whatever earlier tests left, the v1 state, then the v2 catalogue applied.
    _as_production_before_apply_catalogue(db_session)
    catalogue.apply_catalogue(db_session, apply=True, actor=audit.Actor.command("apply-catalogue"))
    db_session.commit()
    offers = client.get(f"/api/v1/billing/abliner/offers?subscription_id={t.sub.id}", headers=t.headers).json()
    by = {item["purpose"]: item for item in offers["offers"]}
    assert offers["enabled"] is True
    # Q1: Researcher top-up 10 credits = TZS 150,000.
    assert (by["top_up"]["available"], by["top_up"]["amount"], by["top_up"]["credits"]) == (True, 150_000, 10)
    assert (by["renewal"]["available"], by["renewal"]["amount"]) == (True, 150_000) and by["renewal"]["covers_from"]
    offers_of = lambda: {i["purpose"]: i for i in client.get(  # noqa: E731
        f"/api/v1/billing/abliner/offers?subscription_id={t.sub.id}", headers=t.headers).json()["offers"]}
    # Q6 seller setting: with VAT "exclusive" the customer pays the price plus 18%.
    monkeypatch.setattr(get_settings(), "seller_vat_mode", "exclusive")
    assert (offers_of()["top_up"]["amount"], offers_of()["renewal"]["amount"]) == (177_000, 177_000)
    monkeypatch.setattr(get_settings(), "seller_vat_mode", "none")
    t.sub.plan_key = "frris_wrris.professional"  # Q1: every other FRRIS/WRRIS plan: TZS 100,000
    db_session.commit()
    assert offers_of()["top_up"]["amount"] == 100_000
    t.sub.plan_key, t.sub.family = "megis.professional", "megis"  # Q2: TZS 25,000 per credit
    db_session.commit()
    assert (offers_of()["top_up"]["available"], offers_of()["top_up"]["amount"]) == (True, 250_000)
    # Q7: top-up credits are usable only with an active plan; renewal stays on offer.
    t.sub.status = SubscriptionStatus.EXPIRED
    db_session.commit()
    expired = offers_of()
    assert expired["top_up"]["unavailable_code"] == "plan_not_active" and expired["renewal"]["available"] is True
    t.sub.status = SubscriptionStatus.ACTIVE
    db_session.commit()
    t.sub.plan_key = "megis.enterprise"  # TZS 3,500,000 a month: above Abliner's per-deposit maximum
    db_session.commit()
    by = {i["purpose"]: i for i in client.get(f"/api/v1/billing/abliner/offers?subscription_id={t.sub.id}",
                                                headers=t.headers).json()["offers"]}
    assert by["renewal"]["unavailable_code"] == "above_gateway_limit" and "NOVAREX" in by["renewal"]["unavailable_message"]
    t.sub.plan_key, t.sub.family = "frris_wrris.custom", "frris_wrris"
    db_session.commit()
    by = {i["purpose"]: i for i in client.get(f"/api/v1/billing/abliner/offers?subscription_id={t.sub.id}",
                                                headers=t.headers).json()["offers"]}
    assert by["renewal"]["unavailable_code"] == "contract_price"
    other = _tenant(db_session, "ab-offers-other")
    assert client.get(f"/api/v1/billing/abliner/offers?subscription_id={t.sub.id}", headers=other.headers).status_code == 404


def test_paying_creates_a_pending_intent_and_adds_nothing(client, db_session, abliner, caplog):
    caplog.set_level(logging.DEBUG)
    t = _tenant(db_session, "ab-pending")
    response = _pay(client, t)
    assert response.status_code == 201, response.text
    body = response.json()
    assert body["status"] == "pending" and body["message"] == "Check your phone to approve the payment of TZS 150,000."
    assert body["phone"] == "2557•••••678" and FULL not in response.text
    assert len(abliner.calls) == 1 and b'"phone":"255712345678"' in abliner.calls[0].content
    intent = db_session.get(PaymentIntent, uuid.UUID(body["id"]))
    assert (intent.status, intent.abliner_tx_id, intent.amount, intent.credits) == ("pending", "tx_1", 150_000, 10)
    assert intent.reference.startswith("NOVA-") and intent.idempotency_key == abliner.calls[0].headers["idempotency-key"]
    # Nothing paid: no payment, no ledger credit, no top-up in the summary.
    assert db_session.query(Payment).count() == 0
    assert db_session.query(CreditLedgerEntry).filter_by(kind="top_up").count() == 0
    # The full number is stored nowhere and logged nowhere.
    row = {column.name: getattr(intent, column.name) for column in PaymentIntent.__table__.columns}
    assert FULL not in str(row) and FULL not in caplog.text and "0712" not in caplog.text
    assert client.get(f"/api/v1/billing/abliner/payments/{intent.id}", headers=t.headers).json()["status"] == "pending"


def test_one_open_payment_per_purpose_and_request_replay(client, db_session, abliner):
    t = _tenant(db_session, "ab-open")
    key = _key()
    first = _pay(client, t, key=key)
    assert _pay(client, t, key=key).json()["id"] == first.json()["id"]  # same click, same intent, one call
    assert len(abliner.calls) == 1
    second = _pay(client, t)
    assert second.status_code == 409 and second.json()["error"]["code"] == "payment_in_progress"
    assert _pay(client, t, purpose="renewal").status_code == 201  # another purpose is a separate payment
    reused = _pay(client, t, purpose="renewal", key=key)
    assert reused.status_code == 409 and reused.json()["error"]["code"] == "idempotency_key_reused"


def test_l7_a_replay_with_a_different_phone_is_refused(client, db_session, abliner):
    """Security review L7: the phone is part of the request. Only the masked form is stored (M4)."""
    t = _tenant(db_session, "ab-l7")
    key = _key()
    first = _pay(client, t, key=key, phone="0712 345 678")
    assert first.status_code == 201
    assert _pay(client, t, key=key, phone="+255712345678").json()["id"] == first.json()["id"]  # same number
    other = _pay(client, t, key=key, phone="0754 999 111")
    assert other.status_code == 409 and other.json()["error"]["code"] == "idempotency_key_reused"
    assert len(abliner.calls) == 1
    intent = db_session.get(PaymentIntent, uuid.UUID(first.json()["id"]))
    assert intent.phone_masked == "2557•••••678" and not hasattr(intent, "phone_sha256")  # M4


def test_roles_flag_scope_and_validation(client, db_session, abliner, monkeypatch):
    t = _tenant(db_session, "ab-roles")
    viewer = User(issuer="https://identity.billing.test/", subject=str(uuid.uuid4()), email="v@ab.test")
    db_session.add(viewer)
    db_session.flush()
    db_session.add(OrganizationMembership(organization_id=t.org.id, user_id=viewer.id, role=MembershipRole.VIEWER))
    db_session.commit()
    viewer_headers = {**t.headers, "X-Nova-User-Id": str(viewer.id), "X-Nova-Role": "viewer"}
    assert _pay(client, t, headers=viewer_headers).status_code == 403
    assert _pay(client, t, phone="0812345678").json()["error"]["code"] == "invalid_phone"
    no_key = client.post("/api/v1/billing/abliner/payments", headers=t.headers,
                         json={"subscription_id": str(t.sub.id), "purpose": "top_up", "phone": PHONE})
    assert no_key.json()["error"]["code"] == "idempotency_key_required"
    other = _tenant(db_session, "ab-roles-other")
    assert _pay(client, other, headers=other.headers, phone=PHONE).status_code == 201
    created = _pay(client, t).json()
    assert client.get(f"/api/v1/billing/abliner/payments/{created['id']}", headers=other.headers).status_code == 404
    monkeypatch.setattr(get_settings(), "abliner_payments_enabled", False)
    off = _pay(client, t, purpose="renewal")
    assert off.status_code == 404 and off.json()["error"]["code"] == "payments_unavailable"
    assert len(abliner.calls) == 2  # nothing reached Abliner for the refused requests


def test_organisation_rate_limit(client, db_session, abliner):
    t = _tenant(db_session, "ab-rate")
    for index in range(5):
        db_session.add(PaymentIntent(organization_id=t.org.id, subscription_id=t.sub.id, purpose="top_up", credits=10,
                                     amount=100_000, currency="TZS", phone_masked="2557•••••678",
                                     reference=f"NOVA-RATE{index}", idempotency_key=str(uuid.uuid4()),
                                     request_key=f"r-{uuid.uuid4()}", status="failed", created_by_user_id=t.user.id))
    db_session.commit()
    response = _pay(client, t)
    assert response.status_code == 429 and response.json()["error"]["code"] == "too_many_payments"


@pytest.mark.parametrize("reply, status, code, intent_status", [
    (lambda r: httpx.Response(409, json={"status": "error", "code": "ussd_session_busy"}), 409, "phone_busy", "failed"),
    (lambda r: httpx.Response(422, json={"status": "error", "code": "daily_limit_exceeded"}), 422, "gateway_daily_limit", "failed"),
    (lambda r: httpx.Response(401, json={"status": "error", "code": "invalid_request_signature"}), 503,
     "gateway_misconfigured", "failed"),
    (lambda r: httpx.Response(502, json={"status": "error", "code": "provider_error", "transaction_id": "tx_9"}), 201,
     None, "pending_unknown"),
])
def test_abliner_refusals_and_uncertain_answers(client, db_session, abliner, reply, status, code, intent_status):
    t = _tenant(db_session, f"ab-err-{uuid.uuid4().hex[:6]}")
    abliner.reply = reply
    response = _pay(client, t)
    assert response.status_code == status, response.text
    if code:
        assert response.json()["error"]["code"] == code
    intent = db_session.query(PaymentIntent).filter_by(organization_id=t.org.id).one()
    db_session.refresh(intent)
    assert intent.status == intent_status and len(abliner.calls) == 1
    assert db_session.query(Payment).count() == 0


def test_a_timeout_is_pending_unknown_not_failed_and_not_retried(client, db_session, abliner):
    t = _tenant(db_session, "ab-timeout")

    def slow(request):
        raise httpx.ReadTimeout("slow", request=request)

    abliner.reply = slow
    response = _pay(client, t)
    assert response.status_code == 201 and response.json()["status"] == "pending"
    assert "haven't heard back" in response.json()["message"]
    intent = db_session.query(PaymentIntent).filter_by(organization_id=t.org.id).one()
    db_session.refresh(intent)
    assert intent.status == "pending_unknown" and len(abliner.calls) == 1
    # Still one open payment: the customer cannot start a second prompt while this one is unresolved.
    assert _pay(client, t).json()["error"]["code"] == "payment_in_progress"


@pytest.mark.parametrize("failure", ["read-timeout", "connect-timeout", "total-deadline", "connect-error",
                                     "protocol-error"])
def test_any_timeout_or_transport_error_on_the_deposit_is_pending_unknown_with_no_credit(client, db_session, abliner,
                                                                                         monkeypatch, failure):
    """The live TZS 500 test: our POST /deposits timed out while Abliner had already created the deposit. Whatever the
    transport failure, the payment is pending_unknown (never failed), nothing is credited, the POST is sent once with
    its Idempotency-Key and never retried; the webhook or reconciliation decides."""
    import time

    t = _tenant(db_session, f"ab-transport-{failure}")
    monkeypatch.setattr(get_settings(), "abliner_deposit_total_timeout_seconds", 0.2)

    def reply(request):
        if failure == "total-deadline":
            time.sleep(1.0)  # Abliner creates the deposit, but answers after our deadline
            return httpx.Response(201, json={"status": "success", "data": {"id": "tx_late", "status": "pending"}})
        raise {"read-timeout": httpx.ReadTimeout, "connect-timeout": httpx.ConnectTimeout,
               "connect-error": httpx.ConnectError, "protocol-error": httpx.RemoteProtocolError}[failure](
            "boom", request=request)

    abliner.reply = reply
    before = db_session.query(CreditLedgerEntry).filter_by(subscription_id=t.sub.id).count()
    response = _pay(client, t)
    assert response.status_code == 201 and response.json()["status"] == "pending", response.text
    assert "haven't heard back" in response.json()["message"]
    intent = db_session.query(PaymentIntent).filter_by(organization_id=t.org.id).one()
    db_session.refresh(intent)
    assert (intent.status, intent.failure_code, intent.payment_id) == ("pending_unknown", None, None)
    assert len(abliner.calls) == 1 and abliner.calls[0].headers["idempotency-key"] == intent.idempotency_key
    assert db_session.query(Payment).count() == 0
    assert db_session.query(CreditLedgerEntry).filter_by(subscription_id=t.sub.id).count() == before
    if failure == "total-deadline":
        time.sleep(1.0)  # the late answer arrives after the deadline and changes nothing
        db_session.expire_all()
        assert db_session.get(PaymentIntent, intent.id).status == "pending_unknown" and len(abliner.calls) == 1


# --- Fix round r6, item 2: 409 request_in_progress is undecided, 409 idempotency_conflict is a refusal -----------

def test_r6_2_request_in_progress_stays_pending_unknown_and_reconciliation_decides(client, db_session, abliner):
    from datetime import datetime, timedelta, timezone

    from app.services.abliner import reconcile

    t = _tenant(db_session, "ab-r6-in-progress")
    abliner.reply = lambda r: httpx.Response(409, json={"status": "error", "code": "request_in_progress"})
    response = _pay(client, t)
    assert response.status_code == 201, response.text  # a push may already be on the phone: never "failed"
    assert response.json()["status"] == "pending" and "haven't heard back" in response.json()["message"]
    intent = db_session.query(PaymentIntent).filter_by(organization_id=t.org.id).one()
    db_session.refresh(intent)
    assert (intent.status, intent.failure_code) == ("pending_unknown", None) and len(abliner.calls) == 1
    assert _pay(client, t).json()["error"]["code"] == "payment_in_progress"  # still the one open payment
    # Reconciliation then finds the deposit Abliner was still handling, and settles it.
    abliner.reply = lambda r: httpx.Response(200, json={"status": "success", "data": [{
        "id": "tx_late", "type": "deposit", "status": "completed", "amount": intent.amount, "currency": "TZS",
        "customer_reference": intent.reference}]})
    report = reconcile.run(db_session, abliner.client(), apply=True,
                           now=datetime.now(timezone.utc) + timedelta(minutes=5))
    assert report.counts == {"settled": 1}
    db_session.refresh(intent)
    assert intent.status == "completed" and db_session.query(Payment).filter_by(id=intent.payment_id).count() == 1


@pytest.mark.parametrize("transaction_id", [None, "tx_conflict"])
def test_r6_2_idempotency_conflict_is_a_definite_rejection_and_is_audited(client, db_session, abliner, transaction_id):
    from app.models.billing import PlatformAudit

    t = _tenant(db_session, f"ab-r6-conflict-{transaction_id or 'none'}")
    body = {"status": "error", "code": "idempotency_conflict", **({"transaction_id": transaction_id} if transaction_id else {})}
    abliner.reply = lambda r: httpx.Response(409, json=body)
    response = _pay(client, t)
    assert response.status_code == 409 and response.json()["error"]["code"] == "payment_in_progress"
    intent = db_session.query(PaymentIntent).filter_by(organization_id=t.org.id).one()
    db_session.refresh(intent)
    assert (intent.status, intent.failure_code, intent.abliner_tx_id) == ("failed", "payment_in_progress", transaction_id)
    row = db_session.query(PlatformAudit).filter_by(action="abliner.idempotency_conflict", target_id=str(intent.id)).one()
    assert row.actor_label == "system:abliner" and row.organization_id == t.org.id
    assert "idempotency_conflict" in row.reason and row.current["http_status"] == 409
    assert row.current["abliner_tx_id"] == transaction_id
    assert db_session.query(Payment).count() == 0


@pytest.mark.parametrize("http_status", [200, 201])
def test_r6_2_deposit_create_accepts_200_and_201(client, db_session, abliner, http_status):
    t = _tenant(db_session, f"ab-r6-ok-{http_status}")
    abliner.reply = lambda r: httpx.Response(http_status, json={"status": "success", "data": {
        "id": f"tx_ok_{http_status}", "status": "pending"}})
    response = _pay(client, t)
    assert response.status_code == 201 and response.json()["status"] == "pending", response.text
    intent = db_session.query(PaymentIntent).filter_by(organization_id=t.org.id).one()
    db_session.refresh(intent)
    assert (intent.status, intent.abliner_tx_id) == ("pending", f"tx_ok_{http_status}")


@pytest.mark.parametrize("code, expected_status, audited", [
    ("request_in_progress", "pending_unknown", False), ("idempotency_conflict", "failed", True)])
def test_r6_2_the_operator_test_payment_follows_the_same_rules(db_session, monkeypatch, code, expected_status, audited):
    from app.models.billing import PlatformAudit
    from app.services.abliner import intents
    from app.services.platform_admin import access

    settings = get_settings()
    monkeypatch.setattr(settings, "abliner_api_key", SecretStr("tsl_live_TEST_placeholder"))
    monkeypatch.setattr(settings, "abliner_webhook_secret", SecretStr("whsec_TEST_placeholder"))
    t = _tenant(db_session, f"ab-r6-test-{code[:8]}")
    admin_t = _tenant(db_session, f"ab-r6-admin-{code[:8]}", plan_key="frris_wrris.internal")
    access.grant(db_session, email=None, user_id=admin_t.user.id, reason="operator", operator="test")
    db_session.commit()
    fake = AblinerClient(transport=httpx.MockTransport(
        lambda r: httpx.Response(409, json={"status": "error", "code": code})))
    intent = intents.create_test(db_session, admin_user_id=admin_t.user.id, subscription_id=t.sub.id,
                                 phone_number=PHONE, operator="test", client=fake)
    assert intent.status == expected_status
    count = db_session.query(PlatformAudit).filter_by(action="abliner.idempotency_conflict", target_id=str(intent.id)).count()
    assert count == (1 if audited else 0)


def test_r61_3_a_subscription_without_a_plan_is_not_reported_as_the_internal_plan(client, db_session, abliner):
    """Fix round r6.1, item 3: plan_key NULL is "no plan", not "Internal". The subscription page treats an
    "internal_plan" answer for every offer as "Not paid for" and hides top-ups and storage requests; a
    subscription without a plan must keep them (and is still never charged through Mobile Money)."""
    from app.services.billing import catalogue

    t = _tenant(db_session, "ab-r61-noplan")
    t.sub.plan_key = None
    db_session.commit()
    offers_of = lambda: {i["purpose"]: i for i in client.get(  # noqa: E731
        f"/api/v1/billing/abliner/offers?subscription_id={t.sub.id}", headers=t.headers).json()["offers"]}
    for purpose, item in offers_of().items():
        assert item["available"] is False and item["amount"] is None, purpose
        assert item["unavailable_code"] == "no_plan" and "NOVAREX" in item["unavailable_message"], item
    refused = _pay(client, t)
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "no_plan"
    assert abliner.calls == [] and db_session.query(PaymentIntent).filter_by(subscription_id=t.sub.id).count() == 0
    # The Internal plan keeps its own answer.
    t.sub.plan_key = catalogue.internal_plan_key(t.sub.family)
    db_session.commit()
    assert {item["unavailable_code"] for item in offers_of().values()} == {"internal_plan"}


# --- The signed webhook settles the payment while our POST /deposits is still waiting (reviewer should-fix) ---------

def _webhook_settles(engine, intent_id):
    """What the signed webhook does in its own request and transaction, while ours waits in create_deposit."""
    import hashlib
    import hmac
    import json
    import time

    from sqlalchemy.orm import Session

    from app.services.abliner import webhooks

    with Session(bind=engine) as side:
        intent = side.get(PaymentIntent, intent_id)
        assert intent.status == "created"  # our thread has not written yet
        payload = {"id": f"evt_{uuid.uuid4()}", "event": "transaction.completed", "created_at": "2026-11-30T08:00:00.000Z",
                   "data": {"id": str(uuid.uuid4()), "type": "deposit", "method": "mobile", "amount": intent.amount,
                            "currency": "TZS", "status": "completed", "reference": "ABL1",
                            "customer_reference": intent.reference, "provider_reference": "PRV-1",
                            "completed_at": "2026-11-30T08:00:00.000Z"}}
        body = json.dumps(payload).encode()
        ts = str(int(time.time()))
        signature = hmac.new(b"whsec_TEST_placeholder", ts.encode() + b"." + body, hashlib.sha256).hexdigest()
        webhooks.process(side, body, {"x-webhook-timestamp": ts, "x-webhook-signature": signature,
                                      "x-webhook-id": payload["id"]})
        side.expire_all()
        intent = side.get(PaymentIntent, intent_id)
        assert intent.status == "completed", intent.status
        return _snapshot(side, intent)


def _snapshot(db, intent):
    from app.models.billing import PlatformAudit

    return {
        "status": intent.status, "payment_id": intent.payment_id, "abliner_tx_id": intent.abliner_tx_id,
        "payments": sorted((str(p.id), p.amount) for p in db.query(Payment).filter_by(subscription_id=intent.subscription_id)),
        "ledger": sorted((str(e.id), e.kind, e.amount) for e in db.query(CreditLedgerEntry).filter_by(
            subscription_id=intent.subscription_id)),
        "audit": sorted((a.action, str(a.id)) for a in db.query(PlatformAudit).filter_by(target_id=str(intent.id))),
    }


def _racing(engine, reply):
    """A mocked Abliner whose POST /deposits lets the webhook settle the intent first, then answers `reply`."""
    import json

    from sqlalchemy.orm import Session

    seen = {}

    def handler(request):
        with Session(bind=engine) as side:
            intent_id = side.query(PaymentIntent.id).filter_by(reference=json.loads(request.content)["reference"]).scalar()
        seen["intent_id"] = intent_id
        seen["after_webhook"] = _webhook_settles(engine, intent_id)
        return reply(request)

    return AblinerClient(transport=httpx.MockTransport(handler)), seen


def _ok(request):
    return httpx.Response(201, json={"status": "success", "data": {"id": "tx_reply", "status": "pending"}})


def _slow(request):
    raise httpx.ReadTimeout("slow", request=request)


def _refused(request):
    return httpx.Response(422, json={"status": "error", "code": "invalid_phone"})


@pytest.mark.parametrize("path, reply", [("success", _ok), ("timeout", _slow), ("refusal", _refused)])
def test_a_webhook_settling_during_the_deposit_call_is_never_overwritten(client, db_session, engine, abliner, caplog,
                                                                         path, reply):
    caplog.set_level(logging.INFO, logger="app.services.abliner.intents")
    t = _tenant(db_session, f"ab-race-{path}")
    fake, seen = _racing(engine, reply)
    client.app.dependency_overrides[get_abliner_client] = lambda: fake
    response = _pay(client, t)
    assert response.status_code == 201, response.text  # never an error: the payment did complete
    assert response.json()["status"] == "completed"
    db_session.expire_all()
    intent = db_session.get(PaymentIntent, seen["intent_id"])
    assert _snapshot(db_session, intent) == seen["after_webhook"]  # status, payment, credits, audit: all unchanged
    assert intent.status == "completed" and len(seen["after_webhook"]["payments"]) == 1
    assert not [a for a, _ in seen["after_webhook"]["audit"] if a in {"abliner.alert", "abliner.review"}]
    lines = [r.getMessage() for r in caplog.records if "not applied" in r.getMessage()]
    assert lines == ["Abliner deposit answer not applied: the payment had already moved on to completed"]
    for value in (str(intent.id), intent.reference, intent.abliner_tx_id or "-", FULL, "tx_reply"):
        assert value not in lines[0]


@pytest.mark.parametrize("path, reply", [("success", _ok), ("timeout", _slow)])
def test_the_operator_test_payment_is_never_overwritten_by_a_late_answer(db_session, engine, monkeypatch, path, reply):
    from app.services.abliner import intents
    from app.services.platform_admin import access

    settings = get_settings()
    monkeypatch.setattr(settings, "abliner_api_key", SecretStr("tsl_live_TEST_placeholder"))
    monkeypatch.setattr(settings, "abliner_webhook_secret", SecretStr("whsec_TEST_placeholder"))
    t = _tenant(db_session, f"ab-race-op-{path}")
    admin_t = _tenant(db_session, f"ab-race-admin-{path}", plan_key="frris_wrris.internal")
    access.grant(db_session, email=None, user_id=admin_t.user.id, reason="operator", operator="test")
    db_session.commit()
    fake, seen = _racing(engine, reply)
    intent = intents.create_test(db_session, admin_user_id=admin_t.user.id, subscription_id=t.sub.id,
                                 phone_number=PHONE, operator="test", client=fake)
    assert intent.status == "completed"
    db_session.expire_all()
    intent = db_session.get(PaymentIntent, seen["intent_id"])
    assert _snapshot(db_session, intent) == seen["after_webhook"]
    assert not [a for a, _ in seen["after_webhook"]["audit"] if a in {"abliner.alert", "abliner.review"}]


@pytest.mark.parametrize("path, reply, expected", [("success", _ok, "pending"), ("timeout", _slow, "pending_unknown")])
def test_without_a_race_the_answer_is_still_written(client, db_session, abliner, path, reply, expected):
    t = _tenant(db_session, f"ab-norace-{path}")
    abliner.reply = reply
    assert _pay(client, t).json()["status"] == "pending"
    intent = db_session.query(PaymentIntent).filter_by(organization_id=t.org.id).one()
    db_session.refresh(intent)
    assert intent.status == expected and (intent.abliner_tx_id == "tx_reply") == (path == "success")
