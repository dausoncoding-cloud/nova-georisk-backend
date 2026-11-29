"""Reconciliation (plan §5): the safety net for webhooks (Abliner retries them only twice).

Open intents (created, pending, pending_unknown) older than ABLINER_RECONCILE_MIN_AGE_MINUTES (3) are looked up
at Abliner by our reference (customer_reference), falling back to the intent's Idempotency-Key, then (fix round
r6, item 4) to ?id=<abliner_tx_id> when we have one, at most 50 per run (Abliner allows 120 reads a minute).
- only our own transaction is used (fix round r6.1, item 2): its customer_reference equals ours, or it carries no
  reference and its id is the intent's abliner_tx_id. Anything else Abliner returns (security review M3: a
  reference-less deposit of a common amount is not this payment; another reference) is never handed to
  settlement and never credited: the intent stays open and expires normally, and the Integrations status records
  "reconcile_foreign_items";
- ours with a type that is present and not "deposit" (case-insensitive, trimmed; a withdrawal, "mobile_deposit",
  ...) -> review with the type in the reason, no credits (fix round r6.2, item 1); a missing type is accepted;
- completed -> settle (settlement.apply; a late result for an expired intent goes to review there);
- failed -> failed;
- no result (pending, unknown, or not found) and older than ABLINER_INTENT_EXPIRY_MINUTES (30) -> expired.
An Abliner error leaves the intent alone for the next run (until the expiry window ends). Each intent is
committed on its own, so one failure never blocks the others. Dry run unless apply=True.
"""
from __future__ import annotations

import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from sqlalchemy.orm import Session

from app.core.config import get_settings
from app.models.abliner import OPEN_STATUSES, PaymentIntent
from app.services.abliner import settlement
from app.services.abliner.client import AblinerClient, AblinerError
from app.services.abliner.webhooks import _time
from app.services.integrations import status as integration_status

logger = logging.getLogger(__name__)
BATCH = 50


@dataclass
class Report:
    mode: str
    checked: int = 0
    counts: dict = field(default_factory=dict)

    def add(self, outcome: str) -> None:
        self.counts[outcome] = self.counts.get(outcome, 0) + 1


def _ours(intent: PaymentIntent, item: dict) -> bool:
    """r6.1 item 2: this intent's own transaction. Its customer_reference equals ours, or it carries no reference
    and its id is the intent's abliner_tx_id (the type is judged separately, see _pick)."""
    reference = item.get("customer_reference")
    if reference:
        return reference == intent.reference
    return bool(intent.abliner_tx_id) and str(item.get("id") or "") == intent.abliner_tx_id


def _pick(intent: PaymentIntent, items: list[dict]) -> dict | None:
    """Our own transaction, else None: anything that is not ours is never handed to settlement, so the intent stays
    open and expires normally (r6.1 item 2; the "first returned item" fallback is gone). Among ours, one with an
    unexpected type (present, not "deposit" case-insensitively after trimming) comes first, so it goes to review and
    is never silent (r6.2 item 1); otherwise our reference first, then our Abliner id with no reference."""
    own = [item for item in items if _ours(intent, item)]
    odd = [item for item in own if settlement.unexpected_type(item.get("type")) is not None]
    by_reference = [item for item in own if item.get("customer_reference")]
    return (odd or by_reference or own or [None])[0]


def _lookup(client: AblinerClient, intent: PaymentIntent) -> tuple[settlement.Remote | None, bool]:
    """(our transaction or None, whether Abliner returned items that are not ours)."""
    items = client.transactions(customer_reference=intent.reference)
    if not items:
        items = client.transactions(idempotency_key=intent.idempotency_key)
    if not items and intent.abliner_tx_id:
        # r6-4: only our own id counts, even if Abliner ignored the filter and returned other transactions.
        items = [item for item in client.transactions(transaction_id=intent.abliner_tx_id)
                 if str(item.get("id") or "") == intent.abliner_tx_id]
    item = _pick(intent, items)
    foreign = any(not _ours(intent, other) for other in items)
    if item is None:
        return None, foreign
    amount, problem = settlement.amount_of(item)  # fix round r6, item 1: the same rule as the webhook
    return settlement.Remote(
        status=str(item.get("status") or "")[:30], tx_id=str(item.get("id") or "")[:80] or None,
        amount=amount, amount_problem=problem, currency=item.get("currency"),
        reference=str(item.get("customer_reference") or "")[:80] or None,
        provider_reference=str(item.get("provider_reference") or "")[:120] or None,
        completed_at=_time(item.get("completed_at")), source="reconciliation",
        unexpected_type=settlement.unexpected_type(item.get("type"))), foreign


def run(db: Session, client: AblinerClient, *, apply: bool, now: datetime | None = None) -> Report:
    settings = get_settings()
    now = now or datetime.now(timezone.utc)
    min_age = timedelta(minutes=settings.abliner_reconcile_min_age_minutes)
    expiry = timedelta(minutes=settings.abliner_intent_expiry_minutes)
    report = Report(mode="apply" if apply else "dry-run")
    ids = [row.id for row in db.query(PaymentIntent.id).filter(PaymentIntent.status.in_(OPEN_STATUSES),
                                                               PaymentIntent.created_at <= now - min_age)
           .order_by(PaymentIntent.created_at).limit(BATCH)]
    for intent_id in ids:
        intent = db.get(PaymentIntent, intent_id)
        report.checked += 1
        expired = intent.created_at <= now - expiry
        try:
            remote, foreign = _lookup(client, intent)
            integration_status.success(db, "abliner")
            if foreign:  # r6.1 item 2: visible on the Integrations status; the items themselves are never used
                integration_status.error(db, "abliner", "reconcile_foreign_items")
                logger.warning("Abliner reconcile ignored transactions that are not ours intent=%s", intent.id)
        except AblinerError as exc:
            integration_status.error(db, "abliner", f"reconcile_{exc.code}")
            remote = None
            if not expired:
                report.add("error")
                db.commit() if apply else db.rollback()
                continue
        status = (remote.status if remote else "").lower()
        if remote is not None and remote.unexpected_type is not None:  # r6.2 item 1: ours, not a deposit -> review
            outcome = settlement.apply(db, intent.id, remote) if apply else "would_review"
        elif status in {"completed", "failed"}:
            outcome = settlement.apply(db, intent.id, remote) if apply else f"would_{status}"
        elif expired:
            outcome = settlement.expire(db, intent.id) if apply else "would_expire"
        else:
            outcome = "unchanged"
        report.add(outcome)
        if apply:
            db.commit()
            logger.info("Abliner reconcile intent=%s abliner=%s outcome=%s", intent.id, intent.abliner_tx_id, outcome)
        else:
            db.rollback()
    return report
