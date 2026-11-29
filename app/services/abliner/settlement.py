"""Settlement: one entry point for the webhook, reconciliation and the operator CLI (plan §4).

Under the intent row lock:
- open intent + remote "completed" with the expected amount, currency and reference -> the existing payments
  service (actor "system:abliner", key "abliner:<intent id>"), so the ledger, platform audit, the shared
  console key namespace, fingerprints and reversal rules all apply; intent -> completed;
- the remote transaction must be this intent's (security review M3): its customer_reference equals our reference,
  or, when it carries no reference, its id equals the intent's abliner_tx_id. Anything else that reports a result
  -> "review", no credits;
- the amount is data.amount (whole shillings); without it, data.amount_cents / 100 when that divides evenly. Both
  present and disagreeing, or neither usable -> "review" with the reason, no credits (fix round r6, item 1); above
  TZS 3,000,000, Abliner's maximum, -> "review", never stored (r6.1, item 1);
- a transaction of ours whose type is present and is not "deposit" (case-insensitive, trimmed) -> "review" with
  the type in the reason, no credits; on a completed payment also an `abliner.alert` (r6.2, item 1);
- any mismatch, or a "completed" arriving for an intent already expired or failed -> "review", no credits;
- remote "failed" -> failed, no credits;
- a completed intent hearing anything but "completed" or an in-progress status (a reversal, refund, failure or an
  unknown event; security review M5) -> "review" with an `abliner.alert` audit row. The credits stay until NOVA ARI
  reverses the payment in the console;
- anything else -> unchanged.
Re-running is idempotent: a terminal intent returns at once, and the payment key replays.
Never logs a phone number, a payload or a header; only intent and Abliner IDs.
"""
from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import date, datetime, timezone
from decimal import Decimal, InvalidOperation

from sqlalchemy.orm import Session

from app.models.abliner import OPEN_STATUSES, PaymentIntent
from app.services.billing import audit, ledger, payments

logger = logging.getLogger(__name__)

SYSTEM = audit.Actor(user_id=None, label="system:abliner")


@dataclass(frozen=True)
class Remote:
    status: str                      # completed, failed, pending or anything Abliner sends
    tx_id: str | None = None         # Abliner's data.id (UUID in webhooks, tx_... in the deposit reply)
    amount: int | None = None
    currency: str | None = None
    reference: str | None = None     # our reference, as Abliner's customer_reference
    provider_reference: str | None = None
    completed_at: datetime | None = None
    source: str = "webhook"          # webhook, reconciliation, operator
    event: str | None = None         # the webhook's event name, when there is one
    amount_problem: str | None = None  # why the reported amount cannot be used (see amount_of); never credited
    unexpected_type: str | None = None  # r6.2 item 1: the reported type when present and not "deposit" (cut to 30)


def unexpected_type(value) -> str | None:
    """Fix round r6.2, item 1: None for a deposit (case-insensitive, trimmed) or a missing type; otherwise the type
    as reported, trimmed and cut to 30 characters, for the review reason."""
    if value is None:
        return None
    text = str(value).strip()
    return None if text.lower() == "deposit" else text[:30]


# Fix round r6.1, item 1: Abliner's documented maximum per transaction (the same as intents.GATEWAY_MAX). Anything
# above it, or beyond what the BigInteger amount columns can hold, is never stored or credited.
REPORTED_MAX = 3_000_000
_TOO_LARGE = "is outside what Abliner allows (at most TZS 3,000,000)"


def _whole(value) -> Decimal | None:
    """A whole number from an int, an integral float or a decimal string, as a Decimal (never a giant int); anything
    else is None."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return Decimal(value)
    try:
        number = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    try:
        return number if number.is_finite() and number == number.to_integral_value() else None
    except ArithmeticError:  # an exponent too large to work with (InvalidOperation, Overflow)
        return None


def amount_of(data: dict) -> tuple[int | None, str | None]:
    """Fix round r6, item 1: the amount Abliner reports, in shillings, for reconciliation and webhooks alike.
    Returns (amount, None) when it can be used, else (None, the reason it goes to review).
    - data.amount is used when present;
    - otherwise data.amount_cents / 100, only when it divides evenly;
    - both present must agree; neither present (or usable) is never assumed;
    - r6.1 item 1: a value above TZS 3,000,000 (or below minus that) is a problem, checked before any int is built,
      so the BigInteger columns never see it."""
    raw_amount, raw_cents = data.get("amount"), data.get("amount_cents")
    amount, cents = _whole(raw_amount), _whole(raw_cents)
    if raw_amount is not None and amount is None:
        return None, f"amount {str(raw_amount)[:30]!r} is not a whole number of shillings"
    if amount is not None and amount.copy_abs() > REPORTED_MAX:  # copy_abs: no context, never overflows
        return None, f"amount {str(raw_amount)[:30]!r} {_TOO_LARGE}"
    if cents is not None and cents.copy_abs() > REPORTED_MAX * 100:
        return None, f"amount_cents {str(raw_cents)[:30]!r} {_TOO_LARGE}"
    if raw_cents is not None and (cents is None or cents % 100):
        if amount is None:
            return None, f"amount_cents {str(raw_cents)[:30]!r} is not a whole number of shillings"
        return None, f"amount {int(amount)} disagrees with amount_cents {str(raw_cents)[:30]}"
    if amount is not None and cents is not None:
        if cents // 100 != amount:
            return None, f"amount {int(amount)} disagrees with amount_cents {int(cents)}"
        return int(amount), None
    if amount is not None:
        return int(amount), None
    if cents is not None:
        return int(cents // 100), None
    return None, "no amount reported"


# What a completed intent may still hear without anyone looking (late or repeated deliveries).
QUIET_AFTER_COMPLETED = frozenset({"completed", "pending", "processing", "initiated"})


def _lock(db: Session, intent_id: uuid.UUID) -> PaymentIntent | None:
    return (db.query(PaymentIntent).filter(PaymentIntent.id == intent_id)
            .populate_existing().with_for_update().one_or_none())


def _review(db: Session, intent: PaymentIntent, why: str, remote: Remote) -> str:
    intent.status, intent.review_reason = "review", why[:500]
    intent.provider_reference = intent.provider_reference or (remote.provider_reference or None)
    db.flush()
    audit.record(db, SYSTEM, "abliner.review", reason=f"{why} (Abliner {remote.tx_id or intent.abliner_tx_id or '-'})",
                 organization_id=intent.organization_id, target_type="payment_intent", target_id=intent.id,
                 current={"remote_status": remote.status, "amount": remote.amount, "currency": remote.currency,
                          "source": remote.source})
    logger.warning("Abliner payment needs review intent=%s abliner=%s", intent.id, remote.tx_id or intent.abliner_tx_id)
    return "review"


def _alert(db: Session, intent: PaymentIntent, why: str, remote: Remote) -> str:
    """M5: something happened to money we already counted. Review queue plus a distinct audit row."""
    outcome = _review(db, intent, why, remote)
    audit.record(db, SYSTEM, "abliner.alert", reason=f"{why} (Abliner {remote.tx_id or intent.abliner_tx_id or '-'})",
                 organization_id=intent.organization_id, target_type="payment_intent", target_id=intent.id,
                 current={"remote_status": remote.status, "event": remote.event, "payment_id": str(intent.payment_id),
                          "source": remote.source})
    return outcome


def belongs_to(intent: PaymentIntent, remote: Remote) -> bool:
    """M3: the remote transaction is this intent's own."""
    if remote.reference:
        return remote.reference == intent.reference
    return bool(remote.tx_id) and remote.tx_id == intent.abliner_tx_id


def flag(db: Session, intent_id: uuid.UUID, why: str, remote: Remote) -> str:
    """Send an intent to review from outside apply() (for example a transaction id shared by two intents)."""
    intent = _lock(db, intent_id)
    if intent is None or intent.status == "review":
        return "already"
    return _review(db, intent, why, remote)


def _paid_on(remote: Remote) -> date:
    moment = remote.completed_at or datetime.now(timezone.utc)
    return moment.astimezone(ledger._zone()).date()


def apply(db: Session, intent_id: uuid.UUID, remote: Remote) -> str:
    """Returns the outcome: settled, failed, review, unchanged or already. The caller commits."""
    intent = _lock(db, intent_id)
    if intent is None:
        return "unchanged"
    if remote.unexpected_type is not None:  # r6.2 item 1: ours, but not a deposit: never credited, never silent
        if intent.status == "review" or not belongs_to(intent, remote):
            return "already" if intent.status == "review" else "unchanged"
        what = f"Abliner reported a transaction of type '{remote.unexpected_type}' for this payment, not a deposit"
        if intent.status == "completed":
            return _alert(db, intent, f"{what}, after the payment was completed and credited. Check it in the console.",
                          remote)
        return _review(db, intent, f"{what}; nothing was credited.", remote)
    status = (remote.status or "").lower()
    if intent.status == "completed":
        if status in QUIET_AFTER_COMPLETED:
            return "already"
        if not belongs_to(intent, remote):
            return _review(db, intent, f"Abliner reported '{status or remote.event or 'an unknown event'}' for a "
                                       "transaction that is not this payment's.", remote)
        return _alert(db, intent, f"Abliner reported '{status or remote.event or 'an unknown event'}' after the "
                                  "payment was completed and credited. Reverse it in the console if the money went back.",
                      remote)
    if intent.status not in OPEN_STATUSES:
        if status == "completed" and intent.status in {"expired", "failed"}:
            # Money moved after we stopped waiting: never a silent credit; a person decides.
            return _review(db, intent, f"Abliner reported completed after the payment was {intent.status}.", remote)
        return "already"
    if status not in {"completed", "failed"}:
        return "unchanged"
    if not belongs_to(intent, remote):
        return _review(db, intent, f"Abliner reported {status} for a transaction that is not this payment's "
                                   "(no matching reference or transaction id).", remote)
    if remote.tx_id and remote.source == "webhook":
        intent.abliner_event_tx_id = intent.abliner_event_tx_id or remote.tx_id[:80]
    if status == "failed":
        intent.status, intent.failure_code = "failed", intent.failure_code or "abliner_failed"
        db.flush()
        logger.info("Abliner payment failed intent=%s abliner=%s", intent.id, remote.tx_id or intent.abliner_tx_id)
        return "failed"
    problems = []
    if remote.amount_problem:
        problems.append(remote.amount_problem)
    elif remote.amount is not None and int(remote.amount) != intent.amount:
        problems.append(f"amount {remote.amount} instead of {intent.amount}")
    currency = str(remote.currency or "").strip().upper()
    if not currency:  # security review round 4, item 4: a missing currency is never assumed to be TZS
        problems.append("no currency reported")
    elif currency != intent.currency:
        problems.append(f"currency {remote.currency} instead of {intent.currency}")
    if remote.amount is None and not remote.amount_problem:
        problems.append("no amount reported")
    if problems:
        return _review(db, intent, "Abliner completed payment does not match: " + "; ".join(problems) + ".", remote)
    tx = remote.tx_id or intent.abliner_tx_id or "-"
    common = dict(amount=intent.amount, method="mobile_money", paid_on=_paid_on(remote), actor=SYSTEM,
                  key=f"abliner:{intent.id}", reference=(remote.provider_reference or tx)[:255],
                  note=f"Abliner {tx}", currency=intent.currency)
    try:
        with db.begin_nested():
            if intent.purpose == "test":  # the owner's live test: labelled test-only, no credits (owner decision)
                result = payments.record_test_payment(db, intent.subscription_id, **{
                    **common, "note": f"TEST: Abliner live test {tx}, no credits"})
            elif intent.purpose == "top_up":
                result = payments.record_top_up_payment(db, intent.subscription_id, credits=intent.credits, **common)
            else:
                result = payments.record_plan_payment(db, intent.subscription_id, covers_from=intent.covers_from,
                                                      covers_until=intent.covers_until, **common)
    except payments.PaymentError as exc:
        return _review(db, intent, f"The payment could not be recorded automatically ({exc.code}).", remote)
    intent.status, intent.payment_id = "completed", result.payment.id
    intent.completed_at = remote.completed_at or datetime.now(timezone.utc)
    intent.provider_reference = (remote.provider_reference or intent.provider_reference or None)
    db.flush()
    logger.info("Abliner payment settled intent=%s abliner=%s payment=%s", intent.id, tx, result.payment.id)
    return "settled"


def expire(db: Session, intent_id: uuid.UUID) -> str:
    """No result within the expiry window: expired, no credits. A later "completed" goes to review."""
    intent = _lock(db, intent_id)
    if intent is None or intent.status not in OPEN_STATUSES:
        return "already"
    intent.status, intent.failure_code = "expired", "no_result"
    db.flush()
    logger.info("Abliner payment expired intent=%s abliner=%s", intent.id, intent.abliner_tx_id)
    return "expired"
