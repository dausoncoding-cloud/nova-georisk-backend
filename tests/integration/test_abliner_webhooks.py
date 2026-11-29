"""Abliner M2: webhook -> settlement through the existing payments service, review, 30-minute expiry,
reconciliation, duplicates and races. Abliner is mocked; placeholders only."""
import hashlib
import hmac
import json
import logging
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.orm import sessionmaker

from app.core.config import get_settings
from app.models.abliner import AblinerWebhookEvent, IntegrationStatus, PaymentIntent
from app.models.billing import CreditLedgerEntry, Payment, PlatformAudit
from app.services.abliner import reconcile, settlement
from app.services.abliner.client import AblinerClient
from app.services.platform_admin import access
from tests.integration.test_billing_credits import _tenant

@pytest.fixture(autouse=True, params=[False, True], ids=["enforcement-off", "enforcement-on"])
def enforcement(request, monkeypatch):
    """Every Abliner test runs with billing enforcement off (production today) and on."""
    monkeypatch.setattr(get_settings(), "billing_enforcement_enabled", request.param)
    return request.param


SECRET = "whsec_TEST_placeholder"
PATH = "/api/v1/webhooks/abliner"


@pytest.fixture(autouse=True)
def configured(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "abliner_webhook_secret", SecretStr(SECRET))
    monkeypatch.setattr(settings, "abliner_api_key", SecretStr("tsl_live_TEST_placeholder"))


def _intent(db, t, *, purpose="top_up", status="pending", age_minutes=0, amount=100_000):
    today = datetime.now(timezone.utc).date()
    intent = PaymentIntent(
        organization_id=t.org.id, subscription_id=t.sub.id, purpose=purpose, amount=amount, currency="TZS",
        credits=10 if purpose == "top_up" else None,
        covers_from=today if purpose == "renewal" else None,
        covers_until=today + timedelta(days=29) if purpose == "renewal" else None,
        phone_masked="2557•••••678", reference=f"NOVA-{uuid.uuid4().hex[:8].upper()}",
        idempotency_key=str(uuid.uuid4()), request_key=f"r-{uuid.uuid4()}", status=status,
        abliner_tx_id=f"tx_{uuid.uuid4().hex[:8]}", created_by_user_id=t.user.id,
        created_at=datetime.now(timezone.utc) - timedelta(minutes=age_minutes))
    db.add(intent)
    db.commit()
    return intent


def _event(intent, *, status="completed", amount=None, currency="TZS", event=None, webhook_id=None, reference=None):
    return {"id": webhook_id or f"evt_{uuid.uuid4()}_{status}", "event": event or f"transaction.{status}",
            "created_at": "2026-11-21T08:00:00.000Z",
            "data": {"id": str(uuid.uuid4()), "type": "deposit", "method": "mobile",
                     "amount": intent.amount if amount is None else amount, "currency": currency, "status": status,
                     "reference": "ABL1", "customer_reference": reference or intent.reference,
                     "provider_reference": "PRV-1" if status == "completed" else None,
                     "completed_at": "2026-11-21T08:00:00.000Z"}}


def _send(client, payload, *, ts=None, secret=SECRET, webhook_id=None):
    body = json.dumps(payload).encode()
    ts = str(int(ts if ts is not None else time.time()))
    signature = hmac.new(secret.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    headers = {"Content-Type": "application/json", "x-webhook-timestamp": ts, "x-webhook-signature": signature}
    if webhook_id is not False:
        headers["x-webhook-id"] = webhook_id or payload.get("id", "")
    return client.post(PATH, content=body, headers=headers)


def _payments(db, intent):
    return db.query(Payment).filter(Payment.subscription_id == intent.subscription_id).all()


def test_completed_webhook_settles_through_the_payments_service(client, db_session, caplog):
    caplog.set_level(logging.DEBUG)
    t = _tenant(db_session, "abw-done")
    intent = _intent(db_session, t)
    payload = _event(intent)
    response = _send(client, payload)
    assert response.status_code == 200 and response.json() == {"status": "ok"}
    db_session.refresh(intent)
    assert intent.status == "completed" and intent.payment_id and intent.abliner_event_tx_id == payload["data"]["id"]
    payment = db_session.get(Payment, intent.payment_id)
    assert (payment.purpose, payment.method, payment.amount, payment.credits) == ("top_up", "mobile_money", 100_000, 10)
    assert payment.idempotency_key == f"abliner:{intent.id}" and payment.recorded_by_user_id is None
    entry = db_session.query(CreditLedgerEntry).filter_by(payment_id=payment.id).one()
    assert (entry.kind, entry.amount) == ("top_up", 10)
    event = db_session.query(PlatformAudit).filter_by(action="payment.record_top_up", target_id=str(payment.id)).one()
    assert event.actor_label == "system:abliner" and event.actor_user_id is None
    assert payload["data"]["id"] in event.reason
    labels = [item["label"] for item in client.get("/api/v1/billing/ledger", headers=t.headers).json()["items"]]
    assert "Top-up" in labels
    view = client.get(f"/api/v1/billing/abliner/payments/{intent.id}", headers=t.headers).json()
    assert view["status"] == "completed" and view["message"] == "Payment received. 10 credits added."
    assert db_session.get(IntegrationStatus, "abliner").last_webhook_event == "transaction.completed"
    # Never logged: the body, the signature, the secret or a phone number.
    for forbidden in (SECRET, payload["data"]["customer_reference"] + '"', "x-webhook-signature", "255712345678", '"amount"'):
        assert forbidden not in caplog.text, forbidden


def test_renewal_records_the_plan_period(client, db_session):
    t = _tenant(db_session, "abw-renew")
    intent = _intent(db_session, t, purpose="renewal", amount=150_000)
    assert _send(client, _event(intent)).status_code == 200
    db_session.refresh(intent)
    payment = db_session.get(Payment, intent.payment_id)
    assert (payment.purpose, payment.covers_from, payment.covers_until) == ("plan_period", intent.covers_from, intent.covers_until)


def test_duplicates_and_signatures(client, db_session):
    t = _tenant(db_session, "abw-dup")
    intent = _intent(db_session, t)
    payload = _event(intent)
    assert _send(client, payload).json() == {"status": "ok"}
    assert _send(client, payload).json() == {"status": "duplicate"}  # retried with a fresh timestamp, same id
    assert _send(client, payload, webhook_id=False).json() == {"status": "duplicate"}  # header missing: payload id
    assert len(_payments(db_session, intent)) == 1
    other = _intent(db_session, t, purpose="renewal", amount=150_000)
    bad = _send(client, _event(other), secret="whsec_wrong")
    assert bad.status_code == 401 and bad.json()["code"] == "invalid_signature"
    stale = _send(client, _event(other), ts=time.time() - 301)
    assert stale.status_code == 401 and stale.json()["code"] == "stale_timestamp"
    db_session.refresh(other)
    assert other.status == "pending" and db_session.query(AblinerWebhookEvent).count() == 1  # nothing stored
    status = db_session.get(IntegrationStatus, "abliner")
    db_session.refresh(status)
    assert status.last_error_code == "webhook_invalid_signature"  # L3: the second rejection within a minute is not written
    no_secret = client.post(PATH, content=b"{}", headers={"x-webhook-timestamp": "1"})
    assert no_secret.status_code == 401


def test_failed_unknown_and_checkout_events(client, db_session):
    t = _tenant(db_session, "abw-fail")
    intent = _intent(db_session, t)
    assert _send(client, _event(intent, status="failed")).status_code == 200
    db_session.refresh(intent)
    assert intent.status == "failed" and not _payments(db_session, intent)
    assert client.get(f"/api/v1/billing/abliner/payments/{intent.id}", headers=t.headers).json()["status"] == "failed"
    stranger = {"id": "evt_x", "event": "transaction.completed", "data": {"id": "u", "status": "completed",
                                                                          "customer_reference": "NOT-OURS", "amount": 1}}
    assert _send(client, stranger).status_code == 200
    assert db_session.get(AblinerWebhookEvent, "evt_x").outcome == "ignored"
    checkout = {"event": "checkout.paid", "id": "chk_1", "token": "t", "reference": "ORDER-1", "amount": 500,
                "currency": "TZS", "paid_at": "2026-11-21T08:00:00Z"}
    assert _send(client, checkout, webhook_id="whk_checkout_1").json() == {"status": "ok"}
    assert db_session.get(AblinerWebhookEvent, "whk_checkout_1").outcome == "ignored"


def test_mismatch_goes_to_review_and_an_admin_resolves_it(client, db_session):
    t = _tenant(db_session, "abw-review")
    admin_t = _tenant(db_session, "abw-review-admin", plan_key="frris_wrris.internal")
    access.grant(db_session, email=None, user_id=admin_t.user.id, reason="operator", operator="test")
    db_session.commit()
    intent = _intent(db_session, t)
    assert _send(client, _event(intent, amount=1_000)).status_code == 200
    db_session.refresh(intent)
    assert intent.status == "review" and "amount 1000 instead of 100000" in intent.review_reason
    assert not _payments(db_session, intent)
    assert db_session.query(PlatformAudit).filter_by(action="abliner.review", target_id=str(intent.id)).count() == 1
    view = client.get(f"/api/v1/billing/abliner/payments/{intent.id}", headers=t.headers).json()
    assert view["status"] == "review" and "NOVAREX will contact you" in view["message"]
    queue = client.get("/api/v1/platform-admin/mobile-payments", headers=admin_t.headers).json()
    assert [item["id"] for item in queue["items"]] == [str(intent.id)] and queue["items"][0]["phone"] == "2557•••••678"
    rows = client.get(f"/api/v1/platform-admin/customers?q={t.org.slug}", headers=admin_t.headers).json()["items"]
    assert "payment_review" in rows[0]["flags"]
    resolve = f"/api/v1/platform-admin/mobile-payments/{intent.id}/resolve"
    assert client.post(resolve, headers=admin_t.headers, json={"resolution": "no_action", "reason": ""}).status_code == 422
    assert client.post(resolve, headers=admin_t.headers, json={"resolution": "no_action",
                                                               "reason": "Customer confirmed a test amount"}).status_code == 200
    assert client.post(resolve, headers=admin_t.headers, json={"resolution": "no_action", "reason": "again"}).status_code == 409
    assert client.get("/api/v1/platform-admin/mobile-payments", headers=admin_t.headers).json()["total"] == 0
    assert client.get("/api/v1/platform-admin/mobile-payments", headers=t.headers).status_code == 403  # owners: no


class Remote:
    def __init__(self):
        self.items, self.calls, self.fail = {}, [], False

    def handler(self, request):
        self.calls.append(str(request.url))
        if self.fail:
            return httpx.Response(503, json={"status": "error", "code": "gateway_not_configured"})
        reference = request.url.params.get("customer_reference")
        return httpx.Response(200, json={"status": "success", "data": self.items.get(reference, [])})

    def client(self):
        return AblinerClient(transport=httpx.MockTransport(self.handler))


def _remote_item(intent, status, amount=None):
    return {"id": f"tx_{uuid.uuid4().hex[:6]}", "type": "deposit", "status": status,
            "amount": intent.amount if amount is None else amount, "currency": "TZS",
            "customer_reference": intent.reference, "provider_reference": "PRV-9", "completed_at": "2026-11-21T08:00:00Z"}


def test_reconciliation_settles_fails_waits_and_expires(db_session):
    t = _tenant(db_session, "abw-recon")
    remote = Remote()
    done = _intent(db_session, t, age_minutes=5)
    failed = _intent(db_session, t, purpose="renewal", amount=150_000, age_minutes=6)
    t2 = _tenant(db_session, "abw-recon-2")
    young = _intent(db_session, t2, age_minutes=1)                   # too young: not looked at
    waiting = _intent(db_session, t2, purpose="renewal", amount=150_000, age_minutes=10)
    t3 = _tenant(db_session, "abw-recon-3")
    old = _intent(db_session, t3, age_minutes=31)                    # no result after 30 minutes
    remote.items = {done.reference: [_remote_item(done, "completed")], failed.reference: [_remote_item(failed, "failed")],
                    waiting.reference: [_remote_item(waiting, "pending")]}
    dry = reconcile.run(db_session, remote.client(), apply=False)
    assert dry.counts == {"would_completed": 1, "would_failed": 1, "unchanged": 1, "would_expire": 1}
    db_session.refresh(done)
    assert done.status == "pending"
    report = reconcile.run(db_session, remote.client(), apply=True)
    assert report.counts == {"settled": 1, "failed": 1, "unchanged": 1, "expired": 1}
    for intent, expected in ((done, "completed"), (failed, "failed"), (young, "pending"), (waiting, "pending"),
                             (old, "expired")):
        db_session.refresh(intent)
        assert intent.status == expected, (intent.reference, intent.status)
    assert len(_payments(db_session, done)) == 1 and not _payments(db_session, old)


def test_abliner_errors_wait_until_the_expiry_window(db_session):
    t = _tenant(db_session, "abw-recon-err")
    remote = Remote()
    remote.fail = True
    young = _intent(db_session, t, age_minutes=10)
    t2 = _tenant(db_session, "abw-recon-err-2")
    old = _intent(db_session, t2, age_minutes=40)
    report = reconcile.run(db_session, remote.client(), apply=True)
    assert report.counts == {"error": 1, "expired": 1}
    db_session.refresh(young)
    db_session.refresh(old)
    assert (young.status, old.status) == ("pending", "expired")
    assert db_session.get(IntegrationStatus, "abliner").last_error_code == "reconcile_gateway_not_configured"


def test_completed_after_expiry_goes_to_review_never_silent_credit(client, db_session):
    t = _tenant(db_session, "abw-late")
    intent = _intent(db_session, t, age_minutes=31)
    reconcile.run(db_session, Remote().client(), apply=True)
    db_session.refresh(intent)
    assert intent.status == "expired"
    view = client.get(f"/api/v1/billing/abliner/payments/{intent.id}", headers=t.headers).json()
    assert view["status"] == "expired" and "not completed within 30 minutes" in view["message"]
    assert _send(client, _event(intent)).status_code == 200
    db_session.refresh(intent)
    assert intent.status == "review" and "after the payment was expired" in intent.review_reason
    assert not _payments(db_session, intent)


def test_webhook_before_and_after_reconciliation(client, db_session):
    t = _tenant(db_session, "abw-order")
    first = _intent(db_session, t, age_minutes=5)
    assert _send(client, _event(first)).status_code == 200            # webhook first
    remote = Remote()
    remote.items = {first.reference: [_remote_item(first, "completed")]}
    assert reconcile.run(db_session, remote.client(), apply=True).checked == 0   # nothing open any more
    second = _intent(db_session, t, purpose="renewal", amount=150_000, age_minutes=5)
    remote.items = {second.reference: [_remote_item(second, "completed")]}
    reconcile.run(db_session, remote.client(), apply=True)          # reconciliation first
    assert _send(client, _event(second)).json() == {"status": "ok"}    # the late webhook changes nothing
    db_session.refresh(second)
    assert second.status == "completed"
    assert len(_payments(db_session, first)) == 2  # one per intent, never more


def test_webhook_and_reconciliation_racing_settle_once(engine, db_session):
    t = _tenant(db_session, "abw-race")
    intent = _intent(db_session, t, age_minutes=5)
    Session = sessionmaker(bind=engine)
    remote_state = settlement.Remote(status="completed", tx_id="u-1", amount=intent.amount, currency="TZS",
                                     reference=intent.reference, provider_reference="PRV-R")
    barrier, outcomes = threading.Barrier(2), []

    def run(source):
        session = Session()
        try:
            barrier.wait()
            outcomes.append(settlement.apply(session, intent.id, settlement.Remote(**{**remote_state.__dict__, "source": source})))
            session.commit()
        except Exception as exc:  # noqa: BLE001
            session.rollback()
            outcomes.append(type(exc).__name__)
        finally:
            session.close()

    threads = [threading.Thread(target=run, args=(source,)) for source in ("webhook", "reconciliation")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sorted(outcomes) == ["already", "settled"], outcomes
    db_session.expire_all()
    assert len(_payments(db_session, intent)) == 1


def test_parallel_duplicate_webhooks_store_and_settle_once(engine, db_session):
    from app.services.abliner import webhooks

    t = _tenant(db_session, "abw-race-dup")
    intent = _intent(db_session, t)
    payload = _event(intent)
    body = json.dumps(payload).encode()
    ts = str(int(time.time()))
    headers = {"x-webhook-id": payload["id"], "x-webhook-timestamp": ts,
               "x-webhook-signature": hmac.new(SECRET.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()}
    Session = sessionmaker(bind=engine)
    barrier, outcomes = threading.Barrier(2), []

    def run():
        session = Session()
        try:
            barrier.wait()
            outcomes.append(webhooks.process(session, body, headers).outcome)
        except Exception as exc:  # noqa: BLE001
            outcomes.append(type(exc).__name__)
        finally:
            session.close()

    threads = [threading.Thread(target=run) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert sorted(outcomes) == ["duplicate", "settled"], outcomes
    db_session.expire_all()
    assert len(_payments(db_session, intent)) == 1


# --- the owner's TZS 500 live test (owner decision: 0 credits, labelled test-only) --------------------------

def test_operator_test_payment_adds_no_credits_and_is_labelled_test_only(client, db_session, monkeypatch, capsys):
    from types import SimpleNamespace

    from app.services.abliner.cli import _test_payment
    from app.services.billing import audit, payments

    monkeypatch.setattr(get_settings(), "abliner_payments_enabled", False)  # the live test runs before the switch
    t = _tenant(db_session, "abw-live-test")
    admin_t = _tenant(db_session, "abw-live-admin", plan_key="frris_wrris.internal")
    access.grant(db_session, email=None, user_id=admin_t.user.id, reason="operator", operator="test")
    db_session.commit()
    calls = []

    def handler(request):
        calls.append(json.loads(request.content))
        return httpx.Response(201, json={"status": "success", "data": {"id": "tx_live", "status": "pending"}})

    fake = AblinerClient(transport=httpx.MockTransport(handler))
    args = SimpleNamespace(subscription_id=t.sub.id, admin_email=admin_t.user.email, operator="Dauson", phone=None, apply=False)
    assert _test_payment(db_session, args, client=fake) == 0 and calls == []          # dry run: nothing sent
    assert '"credits": 0' in capsys.readouterr().out
    outsider = SimpleNamespace(**{**args.__dict__, "admin_email": t.user.email, "apply": True})
    with pytest.raises(SystemExit, match="platform_admin_required"):
        _test_payment(db_session, outsider, ask=lambda _prompt: "0712345678", client=fake)
    db_session.rollback()
    _test_payment(db_session, SimpleNamespace(**{**args.__dict__, "apply": True}), ask=lambda _prompt: "0712345678", client=fake)
    printed = capsys.readouterr().out
    assert "255712345678" not in printed and "2557•••••678" in printed
    assert calls == [{"amount": 500, "method": "mobile", "currency": "TZS", "phone": "255712345678",
                      "reference": calls[0]["reference"], "callback_url": get_settings().abliner_callback_url}]
    intent = db_session.query(PaymentIntent).filter_by(subscription_id=t.sub.id, purpose="test").one()
    assert (intent.status, intent.amount, intent.credits) == ("pending", 500, None)
    created = db_session.query(PlatformAudit).filter_by(action="abliner.test_payment", target_id=str(intent.id)).one()
    assert created.actor_label == "operator command: abliner test-payment (Dauson)" and created.reason.startswith("TEST:")
    before = db_session.query(CreditLedgerEntry).filter_by(subscription_id=t.sub.id).count()
    assert _send(client, _event(intent)).status_code == 200
    db_session.refresh(intent)
    payment = db_session.get(Payment, intent.payment_id)
    assert (intent.status, payment.purpose, payment.amount, payment.credits) == ("completed", "test", 500, None)
    assert payment.note.startswith("TEST: Abliner live test")
    assert db_session.query(CreditLedgerEntry).filter_by(subscription_id=t.sub.id).count() == before  # 0 credits
    recorded = db_session.query(PlatformAudit).filter_by(action="payment.record_test", target_id=str(payment.id)).one()
    assert recorded.actor_label == "system:abliner" and recorded.reason.startswith("TEST:")
    # Security review L5: the operator's test is NOVA ARI's, not the customer's: hidden from their lists.
    assert client.get(f"/api/v1/billing/abliner/payments/{intent.id}", headers=t.headers).status_code == 404
    assert client.get("/api/v1/billing/payments", headers=t.headers).json()["items"] == []
    # Then reversed in the console, like any payment: nothing to take back from the ledger.
    reversal = payments.reverse_payment(db_session, payment.id, reason="Live test done", key="admin:reverse-live-test",
                                        actor=audit.Actor(user_id=admin_t.user.id, label="Admin"))
    db_session.commit()
    assert reversal.payment.amount == -500 and reversal.entry is None
    assert client.get("/api/v1/billing/payments", headers=t.headers).json()["items"] == []  # its reversal too (L5)
    assert db_session.query(CreditLedgerEntry).filter_by(subscription_id=t.sub.id).count() == before


# --- Security review fixes (M3, M5, L3, L4, L5, L7) ---------------------------------------------------------------

def _credits(db, intent):
    return sum(row.amount for row in db.query(CreditLedgerEntry).filter(
        CreditLedgerEntry.subscription_id == intent.subscription_id, CreditLedgerEntry.kind == "top_up"))


def test_m3_a_reference_less_completed_deposit_of_a_common_amount_never_credits(db_session):
    """Abliner's idempotency-key fallback returns someone's reference-less completed deposit of the same amount:
    no payment, no credits.

    Fix round r6.1, item 2 changed the expected outcome from "review" to "the intent stays open": reconciliation no
    longer hands a transaction that is not ours to settlement (the "first returned item" fallback is gone), so
    there is nothing to review; the intent expires normally and the Integrations status records
    "reconcile_foreign_items". Every no-credit assertion is kept."""
    t = _tenant(db_session, "abw-m3")
    intent = _intent(db_session, t, age_minutes=5)  # TZS 100,000, the common top-up amount
    remote = Remote()
    stranger = {"id": "tx_someone_else", "type": "deposit", "status": "completed", "amount": intent.amount,
                "currency": "TZS", "customer_reference": None, "completed_at": "2026-11-21T08:00:00Z"}
    remote.items = {intent.reference: [], None: [stranger]}  # reference query empty; the fallback returns it
    report = reconcile.run(db_session, remote.client(), apply=True)
    assert report.counts == {"unchanged": 1}  # was {"review": 1} before r6.1 item 2
    db_session.refresh(intent)
    assert intent.status == "pending" and intent.review_reason is None and intent.payment_id is None
    assert db_session.get(IntegrationStatus, "abliner").last_error_code == "reconcile_foreign_items"
    assert not _payments(db_session, intent) and _credits(db_session, intent) == 0
    # A different, non-empty reference is not ours either.
    other = _intent(db_session, _tenant(db_session, "abw-m3-b"), age_minutes=5)
    remote.items = {other.reference: [], None: [{**stranger, "customer_reference": "NOVA-SOMEONE"}]}
    reconcile.run(db_session, remote.client(), apply=True)
    db_session.refresh(other)
    assert other.status == "pending" and not _payments(db_session, other)  # was "review" before r6.1 item 2
    assert _credits(db_session, other) == 0


def test_m3_reference_less_transaction_with_our_own_abliner_id_settles(db_session):
    t = _tenant(db_session, "abw-m3-own")
    intent = _intent(db_session, t, age_minutes=5)
    remote = Remote()
    own = {"id": intent.abliner_tx_id, "type": "deposit", "status": "completed", "amount": intent.amount,
           "currency": "TZS", "customer_reference": None, "completed_at": "2026-11-21T08:00:00Z"}
    decoy = {**own, "id": "tx_decoy"}
    remote.items = {intent.reference: [], None: [decoy, own]}  # ours is picked even when it is not first
    assert reconcile.run(db_session, remote.client(), apply=True).counts == {"settled": 1}
    db_session.refresh(intent)
    assert intent.status == "completed" and len(_payments(db_session, intent)) == 1


def test_m3_settlement_refuses_a_transaction_that_is_not_the_intents(db_session):
    t = _tenant(db_session, "abw-m3-unit")
    probe = _intent(db_session, t)
    assert settlement.belongs_to(probe, settlement.Remote(status="completed", reference=probe.reference))
    assert settlement.belongs_to(probe, settlement.Remote(status="completed", tx_id=probe.abliner_tx_id))
    assert not settlement.belongs_to(probe, settlement.Remote(status="completed", tx_id="tx_other"))
    assert not settlement.belongs_to(probe, settlement.Remote(status="completed"))
    assert not settlement.belongs_to(probe, settlement.Remote(status="completed", tx_id=probe.abliner_tx_id,
                                                              reference="NOVA-OTHER"))  # a reference must be ours
    db_session.delete(probe)
    db_session.commit()
    for remote in (settlement.Remote(status="completed", tx_id="tx_other"),
                   settlement.Remote(status="completed"),
                   settlement.Remote(status="failed", tx_id="tx_other")):
        intent = _intent(db_session, t)
        remote = settlement.Remote(**{**remote.__dict__, "amount": intent.amount, "currency": "TZS"})
        assert settlement.apply(db_session, intent.id, remote) == "review"
        db_session.commit()
        db_session.refresh(intent)
        assert intent.status == "review" and intent.payment_id is None  # review is not open: the next may start
    assert not _payments(db_session, intent) and _credits(db_session, intent) == 0


@pytest.mark.parametrize("status,event", [("reversed", "transaction.reversed"), ("refunded", "transaction.refunded"),
                                          ("failed", "transaction.failed"), ("", "transaction.chargeback")])
def test_m5_a_reversal_or_unknown_event_after_completion_goes_to_review_with_an_alert(client, db_session, status, event):
    t = _tenant(db_session, f"abw-m5-{event.split('.')[1]}")
    intent = _intent(db_session, t)
    assert _send(client, _event(intent)).status_code == 200
    db_session.refresh(intent)
    assert intent.status == "completed" and _credits(db_session, intent) == 10
    late = _event(intent, status=status or "completed", event=event)
    if not status:
        late["data"].pop("status")
    assert _send(client, late).json() == {"status": "ok"}
    db_session.refresh(intent)
    assert intent.status == "review" and "after the payment was completed" in intent.review_reason
    assert _credits(db_session, intent) == 10 and len(_payments(db_session, intent)) == 1  # a person reverses it
    alerts = db_session.query(PlatformAudit).filter(PlatformAudit.action == "abliner.alert",
                                                    PlatformAudit.target_id == str(intent.id)).all()
    assert len(alerts) == 1
    queue = client.get("/api/v1/platform-admin/mobile-payments", headers=_admin(db_session).headers).json()
    assert str(intent.id) in {item["id"] for item in queue["items"]}


def test_m5_late_pending_or_repeated_completed_after_completion_stays_quiet(client, db_session):
    t = _tenant(db_session, "abw-m5-quiet")
    intent = _intent(db_session, t)
    _send(client, _event(intent))
    for status in ("pending", "completed", "processing"):
        assert _send(client, _event(intent, status=status)).status_code == 200
    db_session.refresh(intent)
    assert intent.status == "completed"
    assert not db_session.query(PlatformAudit).filter(PlatformAudit.action == "abliner.alert",
                                                      PlatformAudit.target_id == str(intent.id)).count()


def test_l3_unverified_rejections_are_throttled_and_never_hide_a_real_error(client, db_session):
    from app.services.integrations import status as integration_status

    t = _tenant(db_session, "abw-l3")
    intent = _intent(db_session, t)
    for _ in range(20):
        assert _send(client, _event(intent), secret="whsec_wrong").status_code == 401
    row = db_session.get(IntegrationStatus, "abliner")
    db_session.refresh(row)
    first = row.last_error_at
    assert row.last_error_code == "webhook_invalid_signature"
    later = first + timedelta(seconds=61)
    assert integration_status.unverified_error(db_session, "abliner", "stale_timestamp", now=later)  # a minute on
    db_session.commit()
    integration_status.error(db_session, "abliner", "settlement_error")  # a real error, from settlement
    db_session.commit()
    real_at = db_session.get(IntegrationStatus, "abliner").last_error_at
    assert not integration_status.unverified_error(db_session, "abliner", "invalid_signature",
                                                   now=real_at + timedelta(hours=2))
    assert integration_status.unverified_error(db_session, "abliner", "invalid_signature",
                                               now=real_at + timedelta(hours=25))  # older than a day: may replace it
    db_session.rollback()


def test_l4_a_transaction_id_shared_by_two_intents_settles_neither(client, db_session):
    t = _tenant(db_session, "abw-l4")
    first = _intent(db_session, t)
    second = _intent(db_session, _tenant(db_session, "abw-l4-b"))
    second.abliner_tx_id = first.abliner_tx_id
    db_session.commit()
    payload = _event(first)
    payload["data"]["customer_reference"] = None
    payload["data"]["id"] = first.abliner_tx_id
    response = _send(client, payload)
    assert response.status_code == 200 and response.json() == {"status": "ok"}
    for intent in (first, second):
        db_session.refresh(intent)
        assert intent.status == "review" and "shared by 2 payments" in intent.review_reason
        assert not _payments(db_session, intent)


def test_l5_the_operator_test_payment_is_not_shown_to_the_customer(client, db_session):
    t = _tenant(db_session, "abw-l5")
    test_intent = _intent(db_session, t, purpose="test", amount=500)
    assert _send(client, _event(test_intent)).status_code == 200
    db_session.refresh(test_intent)
    assert test_intent.status == "completed"
    own = _intent(db_session, t, purpose="renewal", amount=150_000)
    listed = client.get("/api/v1/billing/abliner/payments", headers=t.headers).json()
    assert [item["id"] for item in listed] == [str(own.id)]
    assert client.get(f"/api/v1/billing/abliner/payments/{test_intent.id}", headers=t.headers).status_code == 404
    payments = client.get("/api/v1/billing/payments", headers=t.headers).json()
    assert all(item["purpose"] != "test" for item in payments["items"]) and payments["total"] == 0
    admin_view = client.get("/api/v1/platform-admin/mobile-payments?state=all", headers=_admin(db_session).headers).json()
    assert str(test_intent.id) in {item["id"] for item in admin_view["items"]}  # NOVA ARI still sees it


def _admin(db):
    admin_t = _tenant(db, f"abw-admin-{uuid.uuid4().hex[:8]}", plan_key="frris_wrris.internal")
    access.grant(db, email=None, user_id=admin_t.user.id, reason="operator", operator="test")
    db.commit()
    return admin_t


def test_r4_1_a_settlement_error_is_retried_by_abliner_and_settles_exactly_once(client, db_session, monkeypatch):
    """Review round 4, item 1: a settlement error must not leave the payment to the cron. The event is kept as
    "error" and answered 503, so Abliner's retry (same webhook id) settles it; after success a retry is a duplicate."""
    from app.services.billing import payments as billing_payments
    t = _tenant(db_session, "abw-r4-retry")
    intent = _intent(db_session, t)
    real, calls = billing_payments.record_top_up_payment, {"n": 0}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("database hiccup")
        return real(*args, **kwargs)

    monkeypatch.setattr(billing_payments, "record_top_up_payment", flaky)
    payload = _event(intent)
    first = _send(client, payload)
    assert first.status_code == 503 and first.json() == {"status": "retry"}  # Abliner retries a non-2xx answer
    db_session.expire_all()
    assert db_session.get(AblinerWebhookEvent, payload["id"]).outcome == "error"  # kept, for the record
    assert db_session.get(PaymentIntent, intent.id).status == "pending" and not _payments(db_session, intent)
    retry = _send(client, payload)  # Abliner's retry: same webhook id, fresh timestamp
    assert retry.status_code == 200 and retry.json() == {"status": "ok"}
    db_session.expire_all()
    assert db_session.get(PaymentIntent, intent.id).status == "completed"
    assert db_session.get(AblinerWebhookEvent, payload["id"]).outcome == "settled"
    assert _send(client, payload).json() == {"status": "duplicate"}  # a retry after success never credits twice
    assert len(_payments(db_session, intent)) == 1 and _credits(db_session, intent) == 10
    assert calls["n"] == 2


@pytest.mark.parametrize("currency", ["absent", None, ""], ids=["key-absent", "null", "empty"])
def test_r4_4_a_completed_event_with_no_currency_goes_to_review_with_no_credit(client, db_session, currency):
    """Review round 4, item 4: a missing currency is never taken to be TZS."""
    t = _tenant(db_session, f"abw-r4-cur-{currency or 'none'}")
    intent = _intent(db_session, t)
    payload = _event(intent)
    if currency == "absent":
        del payload["data"]["currency"]
    else:
        payload["data"]["currency"] = currency
    assert _send(client, payload).json() == {"status": "ok"}
    db_session.expire_all()
    intent = db_session.get(PaymentIntent, intent.id)
    assert intent.status == "review" and "no currency reported" in intent.review_reason
    assert intent.payment_id is None and not _payments(db_session, intent) and _credits(db_session, intent) == 0
    assert db_session.get(AblinerWebhookEvent, payload["id"]).outcome == "review"


def test_r4_4_reconciliation_with_no_currency_goes_to_review_with_no_credit(db_session):
    t = _tenant(db_session, "abw-r4-cur-rec")
    intent = _intent(db_session, t, age_minutes=5)
    item = _remote_item(intent, "completed")
    del item["currency"]
    remote = Remote()
    remote.items = {intent.reference: [item]}
    assert reconcile.run(db_session, remote.client(), apply=True).counts == {"review": 1}
    db_session.refresh(intent)
    assert intent.status == "review" and "no currency reported" in intent.review_reason
    assert not _payments(db_session, intent) and _credits(db_session, intent) == 0


def test_r4_6_reference_less_and_foreign_reference_events_through_the_webhook_never_credit(client, db_session):
    """Review round 4, item 6, through the signed webhook route (M3 on the webhook path).

    * no customer_reference and an Abliner id that is not ours: no intent can be attributed, the event is stored
      as "ignored", nothing is credited and the open payment is untouched;
    * our Abliner id but someone else's customer_reference: the intent goes to review, nothing is credited."""
    t = _tenant(db_session, "abw-r4-noref")
    intent = _intent(db_session, t)  # TZS 100,000, the common top-up amount
    stranger = _event(intent)
    stranger["data"]["customer_reference"] = None
    stranger["data"]["id"] = "tx_someone_else"
    assert _send(client, stranger).json() == {"status": "ok"}
    db_session.expire_all()
    assert db_session.get(AblinerWebhookEvent, stranger["id"]).outcome == "ignored"
    assert db_session.get(PaymentIntent, intent.id).status == "pending"
    assert not _payments(db_session, intent) and _credits(db_session, intent) == 0

    foreign = _event(intent, reference="NOVA-SOMEONE")
    foreign["data"]["id"] = intent.abliner_tx_id
    assert _send(client, foreign).json() == {"status": "ok"}
    db_session.expire_all()
    reviewed = db_session.get(PaymentIntent, intent.id)
    assert reviewed.status == "review" and "not this payment's" in reviewed.review_reason
    assert db_session.get(AblinerWebhookEvent, foreign["id"]).outcome == "review"
    assert reviewed.payment_id is None and not _payments(db_session, intent) and _credits(db_session, intent) == 0


def test_r5_3_a_failed_retry_never_overwrites_an_outcome_another_delivery_settled(client, db_session, monkeypatch):
    """Fix round r5, item 3: retry A's settlement fails and A rolls back (releasing the event row's lock); retry B
    of the same event then settles it and commits "settled". A must not then write "error" over B's outcome."""
    from sqlalchemy import event as sa_event
    from app.services.abliner import webhooks
    from app.services.billing import payments as billing_payments
    t = _tenant(db_session, "abw-r5-race")
    intent = _intent(db_session, t)
    real, calls, state = billing_payments.record_top_up_payment, {"n": 0}, {"armed": False, "winner": None}

    def flaky(*args, **kwargs):
        calls["n"] += 1
        if calls["n"] in (1, 2):  # the first delivery and retry A fail; retry B (call 3) succeeds
            state["armed"] = calls["n"] == 2
            raise RuntimeError("database hiccup")
        return real(*args, **kwargs)

    payload = _event(intent)
    body = json.dumps(payload).encode()

    def retry_b(session, transaction):
        # Only when A's top-level transaction has ended (its rollback released the row lock), not a savepoint's.
        if not state["armed"] or transaction.parent is not None or transaction.nested:
            return
        state["armed"] = False
        ts = str(int(time.time()))
        headers = {"x-webhook-timestamp": ts, "x-webhook-id": payload["id"],
                   "x-webhook-signature": hmac.new(SECRET.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()}
        other = sessionmaker(bind=db_session.get_bind())()
        try:
            state["winner"] = webhooks.process(other, body, headers)
        finally:
            other.close()

    monkeypatch.setattr(billing_payments, "record_top_up_payment", flaky)
    assert _send(client, payload).status_code == 503  # first delivery: stored as "error"
    sa_event.listen(db_session, "after_transaction_end", retry_b)
    try:
        retry_a = _send(client, payload)
    finally:
        sa_event.remove(db_session, "after_transaction_end", retry_b)
    assert state["winner"] is not None and state["winner"].outcome == "settled"  # B ran inside A's window and won
    assert retry_a.status_code == 503  # A's own attempt failed
    db_session.expire_all()
    assert db_session.get(AblinerWebhookEvent, payload["id"]).outcome == "settled"  # never overwritten by A
    assert db_session.get(PaymentIntent, intent.id).status == "completed"
    assert _send(client, payload).json() == {"status": "duplicate"}
    assert len(_payments(db_session, intent)) == 1 and _credits(db_session, intent) == 10 and calls["n"] == 3


# --- Fix round r6, item 1: data.amount, else amount_cents / 100 when it divides evenly ------------------------

# (name, fields of the Abliner transaction for an intent of TZS 100,000, expected outcome, reason fragment)
R6_AMOUNTS = [
    ("only-amount", {"amount": 100_000}, "settled", None),
    ("only-cents", {"amount_cents": 10_000_000}, "settled", None),
    ("only-cents-uneven", {"amount_cents": 10_000_050}, "review", "amount_cents '10000050' is not a whole number"),
    ("both-equal", {"amount": 100_000, "amount_cents": 10_000_000}, "settled", None),
    ("both-different", {"amount": 100_000, "amount_cents": 1_000_000}, "review",
     "amount 100000 disagrees with amount_cents 1000000"),
    ("neither", {}, "review", "no amount reported"),
]


def _with_amounts(data: dict, fields: dict) -> dict:
    data = {key: value for key, value in data.items() if key not in {"amount", "amount_cents"}}
    return {**data, **fields}


def _assert_r6_amount(db, intent, expected, why):
    db.refresh(intent)
    if expected == "settled":
        assert intent.status == "completed" and len(_payments(db, intent)) == 1 and _credits(db, intent) == 10
    else:
        assert intent.status == "review" and why in intent.review_reason, intent.review_reason
        assert intent.payment_id is None and not _payments(db, intent) and _credits(db, intent) == 0
        assert db.query(PlatformAudit).filter_by(action="abliner.review", target_id=str(intent.id)).count() == 1


@pytest.mark.parametrize("name,fields,expected,why", R6_AMOUNTS, ids=[case[0] for case in R6_AMOUNTS])
def test_r6_1_reconcile_amount_handling(db_session, name, fields, expected, why):
    t = _tenant(db_session, f"abw-r6a-{name}")
    intent = _intent(db_session, t, age_minutes=5)
    remote = Remote()
    remote.items = {intent.reference: [_with_amounts(_remote_item(intent, "completed"), fields)]}
    report = reconcile.run(db_session, remote.client(), apply=True)
    assert report.counts == {expected: 1}
    _assert_r6_amount(db_session, intent, expected, why)


@pytest.mark.parametrize("name,fields,expected,why", R6_AMOUNTS, ids=[case[0] for case in R6_AMOUNTS])
def test_r6_1_webhook_amount_handling(client, db_session, name, fields, expected, why):
    t = _tenant(db_session, f"abw-r6w-{name}")
    intent = _intent(db_session, t)
    payload = _event(intent)
    payload["data"] = _with_amounts(payload["data"], fields)
    assert _send(client, payload).json() == {"status": "ok"}
    _assert_r6_amount(db_session, intent, expected, why)
    assert db_session.get(AblinerWebhookEvent, payload["id"]).outcome == expected


def test_r6_1_amount_rule():
    of = settlement.amount_of
    assert of({"amount": 500}) == (500, None)
    assert of({"amount": "500"}) == (500, None) and of({"amount": 500.0}) == (500, None)
    assert of({"amount_cents": 50_000}) == (500, None)
    assert of({"amount": 500, "amount_cents": 50_000}) == (500, None)
    assert of({"amount": None, "amount_cents": None}) == (None, "no amount reported")
    for data in ({"amount_cents": 50_001}, {"amount": 500.5}, {"amount": True}, {"amount": "abc"},
                 {"amount": 500, "amount_cents": 50_001}, {"amount": 500, "amount_cents": 60_000},
                 {"amount": 600, "amount_cents": 50_000}, {}):
        amount, problem = of(data)
        assert amount is None and problem, data


# --- Fix round r6.1, item 1: an amount beyond Abliner's maximum (TZS 3,000,000) or the BigInteger column ------

R61_HUGE = "__R61_HUGE_AMOUNT__"  # replaced in the raw body, to send a JSON number Python's json.dumps cannot write

R61_AMOUNTS = [
    ("number-1e20", {"amount": 1e20}),
    ("string-1e400", {"amount": "1e400"}),
    ("json-number-1e400", {"amount": R61_HUGE}),            # parsed as float infinity
    ("bigint-plus-one", {"amount": str(2 ** 63)}),
    ("one-above-maximum", {"amount": 3_000_001}),
    ("cents-1e22", {"amount_cents": 10 ** 22}),
    ("cents-above-maximum", {"amount_cents": 300_000_100}),
    ("both-huge-and-equal", {"amount": 10 ** 20, "amount_cents": 10 ** 22}),
]


def _send_raw(client, payload):
    body = json.dumps(payload).encode().replace(f'"{R61_HUGE}"'.encode(), b"1e400")
    ts = str(int(time.time()))
    signature = hmac.new(SECRET.encode(), ts.encode() + b"." + body, hashlib.sha256).hexdigest()
    return client.post(PATH, content=body, headers={"Content-Type": "application/json", "x-webhook-timestamp": ts,
                                                     "x-webhook-signature": signature, "x-webhook-id": payload["id"]})


@pytest.mark.parametrize("name,fields", R61_AMOUNTS, ids=[case[0] for case in R61_AMOUNTS])
def test_r61_1_a_huge_amount_in_a_signed_webhook_goes_to_review_never_500(client, db_session, name, fields):
    t = _tenant(db_session, f"abw-r61w-{name}")
    intent = _intent(db_session, t)
    payload = _event(intent)
    payload["data"] = _with_amounts(payload["data"], fields)
    response = _send_raw(client, payload)
    assert response.status_code == 200 and response.json() == {"status": "ok"}, response.text
    db_session.expire_all()
    stored = db_session.get(AblinerWebhookEvent, payload["id"])
    assert stored.outcome == "review" and stored.amount is None
    db_session.refresh(intent)
    assert intent.status == "review" and intent.payment_id is None, intent.review_reason
    assert "TZS 3,000,000" in intent.review_reason or "not a whole number" in intent.review_reason, intent.review_reason
    assert not _payments(db_session, intent) and _credits(db_session, intent) == 0


@pytest.mark.parametrize("name,fields", [case for case in R61_AMOUNTS if case[1].get("amount") != R61_HUGE],
                         ids=[case[0] for case in R61_AMOUNTS if case[1].get("amount") != R61_HUGE])
def test_r61_1_a_huge_amount_in_reconciliation_goes_to_review(db_session, name, fields):
    t = _tenant(db_session, f"abw-r61r-{name}")
    intent = _intent(db_session, t, age_minutes=5)
    remote = Remote()
    remote.items = {intent.reference: [_with_amounts(_remote_item(intent, "completed"), fields)]}
    report = reconcile.run(db_session, remote.client(), apply=True)
    assert report.counts == {"review": 1}
    db_session.refresh(intent)
    assert intent.status == "review" and "TZS 3,000,000" in intent.review_reason, intent.review_reason
    assert intent.payment_id is None and not _payments(db_session, intent) and _credits(db_session, intent) == 0


def test_r61_1_amount_bound_rule():
    from app.services.abliner import intents
    assert settlement.REPORTED_MAX == intents.GATEWAY_MAX == 3_000_000
    of = settlement.amount_of
    assert of({"amount": 3_000_000}) == (3_000_000, None)            # Abliner's documented maximum is allowed
    assert of({"amount_cents": 300_000_000}) == (3_000_000, None)
    assert of({"amount": "3e6"}) == (3_000_000, None)
    started = time.monotonic()
    for data in ({"amount": 3_000_001}, {"amount": 1e20}, {"amount": "1e400"}, {"amount": "1e999999999"},
                 {"amount": -(10 ** 20)}, {"amount": str(2 ** 63)}, {"amount_cents": 300_000_100},
                 {"amount_cents": "1e999999999"}, {"amount": 10 ** 20, "amount_cents": 10 ** 22}):
        amount, problem = of(data)
        assert amount is None and "TZS 3,000,000" in problem, (data, problem)
    assert time.monotonic() - started < 1  # never builds a giant integer


# --- Fix round r6, item 3: only deposits settle -------------------------------------------------------------

def _withdrawal(intent, event="withdrawal.completed", data_type="withdrawal"):
    payload = _event(intent, event=event)
    payload["data"]["type"] = data_type
    return payload


@pytest.mark.parametrize("event,data_type", [
    ("withdrawal.completed", "withdrawal"),     # a payout carrying our reference
    ("withdrawal.completed", "deposit"),        # contradictory: the event name decides
    ("withdrawal.failed", "withdrawal"),
    # ("transaction.completed", "withdrawal") with our reference was here until fix round r6.2, item 1: an event of
    # ours with an unexpected type is no longer silent, it goes to review with no credit; that case (with its
    # no-settle and no-credit assertions) is now test_r62_1_webhook_type_handling[transaction-withdrawal-type].
    ("transaction.completed", None),            # no type: not known to be a deposit
], ids=["withdrawal-completed", "withdrawal-event-deposit-type", "withdrawal-failed", "no-type"])
def test_r6_3_non_deposit_events_are_stored_ignored_and_never_settle(client, db_session, event, data_type):
    t = _tenant(db_session, f"abw-r6-wd-{uuid.uuid4().hex[:6]}")
    intent = _intent(db_session, t)
    payload = _withdrawal(intent, event=event, data_type=data_type)
    if data_type is None:
        payload["data"].pop("type")
    assert payload["data"]["customer_reference"] == intent.reference  # one of ours
    assert _send(client, payload).json() == {"status": "ok"}
    row = db_session.get(AblinerWebhookEvent, payload["id"])
    assert row.outcome == "ignored" and row.intent_id is None
    db_session.refresh(intent)
    assert intent.status == "pending" and intent.payment_id is None and intent.abliner_event_tx_id is None
    assert not _payments(db_session, intent) and _credits(db_session, intent) == 0
    assert _send(client, payload).json() == {"status": "duplicate"}  # stored once, never retried into settlement
    # The real deposit still settles afterwards.
    assert _send(client, _event(intent)).json() == {"status": "ok"}
    db_session.refresh(intent)
    assert intent.status == "completed" and len(_payments(db_session, intent)) == 1


def test_r6_3_a_withdrawal_never_touches_a_completed_payment(client, db_session):
    t = _tenant(db_session, "abw-r6-wd-done")
    intent = _intent(db_session, t)
    assert _send(client, _event(intent)).json() == {"status": "ok"}
    for event, status in (("withdrawal.completed", "completed"), ("withdrawal.reversed", "reversed")):
        payload = _withdrawal(intent, event=event)
        payload["data"]["status"] = status  # a "reversed" deposit would raise an M5 alert; a withdrawal must not
        assert _send(client, payload).json() == {"status": "ok"}
        assert db_session.get(AblinerWebhookEvent, payload["id"]).outcome == "ignored"
    db_session.refresh(intent)
    assert intent.status == "completed" and intent.review_reason is None and len(_payments(db_session, intent)) == 1
    assert db_session.query(PlatformAudit).filter(PlatformAudit.action.in_(["abliner.review", "abliner.alert"]),
                                                  PlatformAudit.target_id == str(intent.id)).count() == 0


# --- Fix round r6, item 4: reconcile falls back to ?id=<abliner_tx_id> ------------------------------------------

class ByIdRemote:
    """Abliner's GET /transactions by customer_reference, idempotency_key or id; records each query."""

    def __init__(self, by_id=None, ignore_id_filter=None):
        self.by_id, self.ignore_id_filter, self.queries = by_id or {}, ignore_id_filter, []

    def handler(self, request):
        params = {key: value for key, value in request.url.params.items() if key != "limit"}
        self.queries.append(params)
        if "id" in params:
            items = self.ignore_id_filter if self.ignore_id_filter is not None else self.by_id.get(params["id"], [])
        else:
            items = []  # neither our reference nor our Idempotency-Key finds anything
        return httpx.Response(200, json={"status": "success", "data": items})

    def client(self):
        return AblinerClient(transport=httpx.MockTransport(self.handler))


def _by_id_item(intent, reference, tx_id=None, status="completed"):
    return {"id": tx_id or intent.abliner_tx_id, "type": "deposit", "status": status, "amount": intent.amount,
            "currency": "TZS", "customer_reference": reference, "completed_at": "2026-11-21T08:00:00Z"}


@pytest.mark.parametrize("case", ["our-reference", "no-reference"])
def test_r6_4_reconcile_finds_our_transaction_by_abliner_id(db_session, case):
    t = _tenant(db_session, f"abw-r6-id-{case}")
    intent = _intent(db_session, t, age_minutes=5)
    remote = ByIdRemote(by_id={intent.abliner_tx_id: [
        _by_id_item(intent, intent.reference if case == "our-reference" else None)]})
    assert reconcile.run(db_session, remote.client(), apply=True).counts == {"settled": 1}
    assert remote.queries == [{"customer_reference": intent.reference}, {"idempotency_key": intent.idempotency_key},
                              {"id": intent.abliner_tx_id}]
    db_session.refresh(intent)
    assert intent.status == "completed" and len(_payments(db_session, intent)) == 1 and _credits(db_session, intent) == 10


def test_r6_4_an_id_match_with_another_reference_never_settles(db_session):
    """Fix round r6.1, item 2 changed the expected outcome from "review" to "the intent stays open": an id match
    whose customer_reference is someone else's is not ours, so reconciliation no longer hands it to settlement.
    The no-settle and no-credit assertions are kept."""
    t = _tenant(db_session, "abw-r6-id-other")
    intent = _intent(db_session, t, age_minutes=5)
    remote = ByIdRemote(by_id={intent.abliner_tx_id: [_by_id_item(intent, "NOVA-SOMEONE")]})
    assert reconcile.run(db_session, remote.client(), apply=True).counts == {"unchanged": 1}  # was {"review": 1}
    assert remote.queries[-1] == {"id": intent.abliner_tx_id}
    db_session.refresh(intent)
    assert intent.status == "pending" and intent.review_reason is None  # was "review" before r6.1 item 2
    assert db_session.get(IntegrationStatus, "abliner").last_error_code == "reconcile_foreign_items"
    assert intent.payment_id is None and not _payments(db_session, intent) and _credits(db_session, intent) == 0


def test_r6_4_an_ignored_id_filter_never_hands_over_someone_elses_transaction(db_session):
    t = _tenant(db_session, "abw-r6-id-ignored")
    intent = _intent(db_session, t, age_minutes=5)
    stranger = _by_id_item(intent, None, tx_id="tx_someone_else")  # same amount, no reference, another id
    remote = ByIdRemote(ignore_id_filter=[stranger])
    assert reconcile.run(db_session, remote.client(), apply=True).counts == {"unchanged": 1}
    db_session.refresh(intent)
    assert intent.status == "pending" and intent.review_reason is None and not _payments(db_session, intent)


def test_r6_4_no_id_query_without_an_abliner_id(db_session):
    t = _tenant(db_session, "abw-r6-id-none")
    intent = _intent(db_session, t, age_minutes=5)
    intent.abliner_tx_id = None
    db_session.commit()
    remote = ByIdRemote()
    assert reconcile.run(db_session, remote.client(), apply=True).counts == {"unchanged": 1}
    assert remote.queries == [{"customer_reference": intent.reference}, {"idempotency_key": intent.idempotency_key}]


# --- Fix round r6.1, item 2: reconciliation uses only our own deposit; a foreign item is never handed on --------

def _foreign(intent, case):
    item = _remote_item(intent, "completed")
    if case == "other-reference":
        item["customer_reference"] = "NOVA-SOMEONE"
    elif case == "no-reference-other-id":
        item.update(customer_reference=None, id="tx_someone_else")
    elif case == "our-reference-withdrawal":
        item["type"] = "withdrawal"
    elif case == "our-id-no-reference-withdrawal":
        item.update(customer_reference=None, id=intent.abliner_tx_id, type="withdrawal")
    elif case == "our-reference-other-type":
        item["type"] = "payout"
    elif case == "other-reference-odd-type":
        item.update(customer_reference="NOVA-SOMEONE", type="mobile_deposit")
    return item


# Fix round r6.2, item 1: "our-reference-withdrawal", "our-id-no-reference-withdrawal" and "our-reference-other-type"
# were here until r6.2. They are ours with an unexpected type, which is no longer left to expire silently: they
# now go to review with no credit (test_r62_1_reconcile_type_handling, which keeps their no-credit assertions).
R61_FOREIGN = ["other-reference", "no-reference-other-id", "other-reference-odd-type"]


@pytest.mark.parametrize("case", R61_FOREIGN)
def test_r61_2_a_foreign_item_leaves_the_intent_open_until_it_expires(db_session, case):
    t = _tenant(db_session, f"abw-r61-f-{case}")
    intent = _intent(db_session, t, age_minutes=5)
    remote = Remote()
    remote.items = {intent.reference: [_foreign(intent, case)]}  # Abliner hands back something that is not ours
    assert reconcile.run(db_session, remote.client(), apply=True).counts == {"unchanged": 1}
    db_session.refresh(intent)
    assert intent.status == "pending" and intent.review_reason is None and intent.payment_id is None
    assert db_session.query(PlatformAudit).filter_by(action="abliner.review", target_id=str(intent.id)).count() == 0
    assert db_session.get(IntegrationStatus, "abliner").last_error_code == "reconcile_foreign_items"
    later = datetime.now(timezone.utc) + timedelta(minutes=30)
    assert reconcile.run(db_session, remote.client(), apply=True, now=later).counts == {"expired": 1}
    db_session.refresh(intent)
    assert intent.status == "expired" and intent.payment_id is None
    assert not _payments(db_session, intent) and _credits(db_session, intent) == 0


@pytest.mark.parametrize("case", ["our-reference-no-type", "our-reference-deposit"])
def test_r61_2_our_own_deposit_still_settles(db_session, case):
    t = _tenant(db_session, f"abw-r61-own-{case}")
    intent = _intent(db_session, t, age_minutes=5)
    item = _remote_item(intent, "completed")
    if case == "our-reference-no-type":
        del item["type"]
    remote = Remote()
    remote.items = {intent.reference: [_foreign(intent, "other-reference"), item]}  # ours need not be first
    assert reconcile.run(db_session, remote.client(), apply=True).counts == {"settled": 1}
    db_session.refresh(intent)
    assert intent.status == "completed" and len(_payments(db_session, intent)) == 1 and _credits(db_session, intent) == 10


# --- Fix round r6.2, item 1: an unexpected type on a transaction of ours is never silent -------------------------

def _assert_type_review(client, db, intent, shown):
    """Review with no credit, the type value (cut to 30 characters) in the reason and in the review queue."""
    db.expire_all()
    intent = db.get(PaymentIntent, intent.id)
    assert intent.status == "review" and intent.payment_id is None, (intent.status, intent.review_reason)
    assert f"type '{shown}'" in intent.review_reason, intent.review_reason
    assert not _payments(db, intent) and _credits(db, intent) == 0
    assert db.query(PlatformAudit).filter_by(action="abliner.review", target_id=str(intent.id)).count() == 1
    queue = client.get("/api/v1/platform-admin/mobile-payments", headers=_admin(db).headers).json()
    assert {item["id"]: item["review_reason"] for item in queue["items"]}.get(str(intent.id)) == intent.review_reason


LONG_TYPE = "deposit_" + "x" * 40   # 48 characters; the reason shows the first 30


# (name, event, data.type, which reference, expected outcome, the type as shown in the reason)
R62_WEBHOOK = [
    ("capital-deposit", "transaction.completed", "Deposit", "ours", "settled", None),
    ("padded-deposit", "transaction.completed", " deposit ", "ours", "settled", None),
    ("mobile-deposit", "transaction.completed", "mobile_deposit", "ours", "review", "mobile_deposit"),
    ("transaction-withdrawal-type", "transaction.completed", "withdrawal", "ours", "review", "withdrawal"),
    ("long-type", "transaction.completed", LONG_TYPE, "ours", "review", LONG_TYPE[:30]),
    ("our-id-no-reference-odd-type", "transaction.completed", "payout", "our-id", "review", "payout"),
    ("withdrawal-event-our-reference", "withdrawal.completed", "withdrawal", "ours", "ignored", None),
    ("foreign-reference-odd-type", "transaction.completed", "mobile_deposit", "foreign", "ignored", None),
]


@pytest.mark.parametrize("name,event,data_type,which,expected,shown", R62_WEBHOOK, ids=[c[0] for c in R62_WEBHOOK])
def test_r62_1_webhook_type_handling(client, db_session, name, event, data_type, which, expected, shown):
    t = _tenant(db_session, f"abw-r62w-{name}")
    intent = _intent(db_session, t)
    payload = _event(intent, event=event)
    payload["data"]["type"] = data_type
    if which == "our-id":
        payload["data"].update(customer_reference=None, id=intent.abliner_tx_id)
    elif which == "foreign":
        payload["data"]["customer_reference"] = "NOVA-SOMEONE"
    assert _send(client, payload).json() == {"status": "ok"}
    assert db_session.get(AblinerWebhookEvent, payload["id"]).outcome == expected
    db_session.refresh(intent)
    if expected == "settled":
        assert intent.status == "completed" and len(_payments(db_session, intent)) == 1 and _credits(db_session, intent) == 10
    elif expected == "review":
        _assert_type_review(client, db_session, intent, shown)
        assert len(shown) <= 30 and (shown != LONG_TYPE[:30] or LONG_TYPE[:31] not in intent.review_reason)
    else:  # not ours, or a withdrawal.* event: ignored, the payment untouched
        assert intent.status == "pending" and intent.review_reason is None and intent.payment_id is None
        assert not _payments(db_session, intent) and _credits(db_session, intent) == 0


def test_r62_1_an_odd_type_on_a_completed_payment_raises_an_alert_and_keeps_the_credits(client, db_session):
    t = _tenant(db_session, "abw-r62w-done")
    intent = _intent(db_session, t)
    assert _send(client, _event(intent)).json() == {"status": "ok"}
    payload = _event(intent)
    payload["data"]["type"] = "reversal"
    assert _send(client, payload).json() == {"status": "ok"}
    db_session.expire_all()
    intent = db_session.get(PaymentIntent, intent.id)
    assert intent.status == "review" and "type 'reversal'" in intent.review_reason
    assert len(_payments(db_session, intent)) == 1 and _credits(db_session, intent) == 10  # nothing added or taken
    assert db_session.query(PlatformAudit).filter_by(action="abliner.alert", target_id=str(intent.id)).count() == 1


# (name, the item Abliner returns, expected outcome, the type as shown in the reason)
R62_RECONCILE = [
    ("capital-deposit", {"type": "Deposit"}, "settled", None),
    ("padded-deposit", {"type": " deposit "}, "settled", None),
    ("mobile-deposit", {"type": "mobile_deposit"}, "review", "mobile_deposit"),
    ("our-reference-withdrawal", {"type": "withdrawal"}, "review", "withdrawal"),
    ("our-reference-other-type", {"type": "payout"}, "review", "payout"),
    ("our-id-no-reference-withdrawal", {"type": "withdrawal", "customer_reference": None, "id": "OUR_ID"}, "review",
     "withdrawal"),
    ("long-type", {"type": LONG_TYPE}, "review", LONG_TYPE[:30]),
    ("foreign-reference-odd-type", {"type": "mobile_deposit", "customer_reference": "NOVA-SOMEONE"}, "unchanged", None),
]


@pytest.mark.parametrize("name,fields,expected,shown", R62_RECONCILE, ids=[c[0] for c in R62_RECONCILE])
def test_r62_1_reconcile_type_handling(client, db_session, name, fields, expected, shown):
    t = _tenant(db_session, f"abw-r62r-{name}")
    intent = _intent(db_session, t, age_minutes=5)
    item = {**_remote_item(intent, "completed"), **fields}
    if item["id"] == "OUR_ID":
        item["id"] = intent.abliner_tx_id
    remote = Remote()
    remote.items = {intent.reference: [item]}
    assert reconcile.run(db_session, remote.client(), apply=True).counts == {expected: 1}
    db_session.refresh(intent)
    if expected == "settled":
        assert intent.status == "completed" and len(_payments(db_session, intent)) == 1 and _credits(db_session, intent) == 10
    elif expected == "review":
        _assert_type_review(client, db_session, intent, shown)
    else:  # not ours: stays open, recorded as foreign, never credited
        assert intent.status == "pending" and intent.review_reason is None and intent.payment_id is None
        assert db_session.get(IntegrationStatus, "abliner").last_error_code == "reconcile_foreign_items"
        assert not _payments(db_session, intent) and _credits(db_session, intent) == 0


# --- Pin today's behaviour for an empty and a missing type (test only, no code change) ----------------------------

def test_an_empty_type_goes_to_review_and_a_missing_type_is_ignored_by_the_webhook(client, db_session):
    t = _tenant(db_session, "abw-type-pin-webhook")
    empty = _intent(db_session, t)
    payload = _event(empty)
    payload["data"]["type"] = ""
    assert _send(client, payload).json() == {"status": "ok"}
    assert db_session.get(AblinerWebhookEvent, payload["id"]).outcome == "review"
    _assert_type_review(client, db_session, empty, "")

    missing = _intent(db_session, _tenant(db_session, "abw-type-pin-webhook-missing"))
    payload = _event(missing)
    del payload["data"]["type"]
    assert _send(client, payload).json() == {"status": "ok"}
    assert db_session.get(AblinerWebhookEvent, payload["id"]).outcome == "ignored"
    db_session.expire_all()
    missing = db_session.get(PaymentIntent, missing.id)
    assert missing.status == "pending" and missing.review_reason is None and missing.payment_id is None
    assert not _payments(db_session, missing) and _credits(db_session, missing) == 0


@pytest.mark.parametrize("case", ["empty", "missing"])
def test_reconcile_sends_an_empty_type_to_review_and_accepts_a_missing_type(client, db_session, case):
    t = _tenant(db_session, f"abw-type-pin-reconcile-{case}")
    intent = _intent(db_session, t, age_minutes=5)
    item = _remote_item(intent, "completed")
    if case == "empty":
        item["type"] = ""
    else:
        del item["type"]
    remote = Remote()
    remote.items = {intent.reference: [item]}
    expected = "review" if case == "empty" else "settled"
    assert reconcile.run(db_session, remote.client(), apply=True).counts == {expected: 1}
    db_session.refresh(intent)
    if case == "empty":
        _assert_type_review(client, db_session, intent, "")
    else:
        assert intent.status == "completed" and len(_payments(db_session, intent)) == 1 and _credits(db_session, intent) == 10
