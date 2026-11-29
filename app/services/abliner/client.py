"""Abliner HTTP client (plan §2).

- Authorization: Bearer <ABLINER_API_KEY>, read from the environment at call time (SecretStr).
- POST /api/v1/deposits is always signed (x-abliner-timestamp, x-abliner-signature = hex HMAC-SHA256 of
  "<timestamp>.<exact body bytes>" keyed with ABLINER_WEBHOOK_SECRET, as in Abliner's code sample). The
  body is serialised once; the same bytes are signed and sent.
- One HTTP attempt per call, never an automatic retry (and never a new Idempotency-Key). Timeouts: POST /deposits
  uses the ABLINER_DEPOSIT_* settings (default connect 10 s, read 45 s, total 60 s), because Abliner answers only
  after the mobile network accepts the push; every other call keeps TIMEOUT (connect 5 s, read 15 s, 20 s for write
  and pool). httpx has no overall limit, so the total is a deadline around the one attempt: past it the caller
  gets a timeout (uncertain, so the intent becomes pending_unknown). The attempt itself is not cut off: its worker
  thread and socket end at httpx's phase timeouts, and its late answer is discarded.
- One log line per HTTP call: method, path template, status code or exception class, elapsed milliseconds. Never a
  body, header, query string, phone number, key or reference.
- Any 2xx with a JSON object that is not {"status": "error"} is success (200 and 201 both seen in Abliner's docs).
- No secret, phone number, body or header ever reaches a log line, an exception message or repr().
"""
from __future__ import annotations

import hashlib
import hmac
import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor
from concurrent.futures import TimeoutError as FutureTimeout
from dataclasses import dataclass
from typing import Any, Callable

import httpx

from app.core.config import get_settings

logger = logging.getLogger(__name__)

TIMEOUT = httpx.Timeout(20.0, connect=5.0, read=15.0)
# Error codes after which a push may already have been sent (fix round r6, item 2).
IN_PROGRESS_CODES = frozenset({"request_in_progress"})
# A definite refusal of the Idempotency-Key itself: recorded in the platform audit as well (fix round r6, item 2).
IDEMPOTENCY_CONFLICT = "idempotency_conflict"


class AblinerError(Exception):
    """A failed call. `code` is Abliner's error code (or timeout / network / bad_response / not_configured);
    `created` is True when Abliner says a transaction exists (transaction_id in the error)."""

    def __init__(self, code: str, http_status: int | None = None, *, retryable: bool = False,
                 transaction_id: str | None = None, uncertain: bool = False):
        super().__init__(code)
        self.code = code
        self.http_status = http_status
        self.retryable = retryable
        self.transaction_id = transaction_id
        # True when we cannot tell whether a push was sent (timeout, network, unreadable answer).
        self.uncertain = uncertain


@dataclass(frozen=True)
class Deposit:
    id: str | None
    status: str
    replay: bool


class TotalTimeout(Exception):
    """The whole attempt took longer than its deadline (httpx itself limits only each phase)."""


def deposit_timeout() -> tuple[httpx.Timeout, float]:
    """POST /deposits: (per-phase timeout, overall deadline in seconds), from the settings."""
    settings = get_settings()
    connect = settings.abliner_deposit_connect_timeout_seconds
    return (httpx.Timeout(connect, connect=connect, read=settings.abliner_deposit_read_timeout_seconds),
            settings.abliner_deposit_total_timeout_seconds)


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return hmac.new(secret.encode("utf-8"), timestamp.encode("ascii") + b"." + body, hashlib.sha256).hexdigest()


# Tests replace this with httpx.MockTransport; production uses the default transport.
transport_factory: Callable[[], httpx.BaseTransport | None] = lambda: None


class AblinerClient:
    def __init__(self, transport: httpx.BaseTransport | None = None, clock: Callable[[], float] = time.time):
        self._transport = transport
        self._clock = clock

    def __repr__(self) -> str:  # never the key
        return "AblinerClient()"

    @staticmethod
    def configured() -> dict[str, bool]:
        settings = get_settings()
        return {"api_key": bool(settings.abliner_api_key.get_secret_value()),
                "webhook_secret": bool(settings.abliner_webhook_secret.get_secret_value())}

    def _send(self, method: str, url: str, timeout: httpx.Timeout, total: float | None, **kwargs) -> httpx.Response:
        http = httpx.Client(timeout=timeout, transport=self._transport or transport_factory())
        if total is None:
            with http:
                return http.request(method, url, **kwargs)
        runner = ThreadPoolExecutor(max_workers=1, thread_name_prefix="abliner-call")
        try:
            return runner.submit(http.request, method, url, **kwargs).result(timeout=total)
        except FutureTimeout:
            raise TotalTimeout() from None
        finally:
            # Past the deadline the caller gets "timeout" at once, but this does not stop the attempt: the worker thread
            # and its socket end only at httpx's own phase timeouts (connect / read above). Any late answer is discarded.
            http.close()
            runner.shutdown(wait=False)

    def _request(self, method: str, path: str, *, body: bytes | None = None, headers: dict | None = None,
                 params: dict | None = None, timeout: httpx.Timeout = TIMEOUT, total: float | None = None) -> dict:
        """`path` is a fixed template ("/deposits", "/transactions", "/balance"): it carries no id, and it is what the
        log line shows. Identifiers only ever travel in `params` or the body, which are never logged."""
        settings = get_settings()
        key = settings.abliner_api_key.get_secret_value()
        if not key:
            raise AblinerError("not_configured")
        all_headers = {"Authorization": f"Bearer {key}", "Accept": "application/json", **(headers or {})}
        url = f"{settings.abliner_api_base_url.rstrip('/')}/api/v1{path}"
        started = time.monotonic()
        outcome = "-"
        try:
            response = self._send(method, url, timeout, total, content=body, headers=all_headers, params=params)
            outcome = str(response.status_code)
        except (httpx.TimeoutException, TotalTimeout) as exc:
            outcome = type(exc).__name__
            raise AblinerError("timeout", uncertain=True) from None
        except httpx.HTTPError as exc:
            outcome = type(exc).__name__
            raise AblinerError("network", uncertain=True) from None
        except Exception as exc:  # logged as well, then raised unchanged
            outcome = type(exc).__name__
            raise
        finally:
            logger.info("Abliner HTTP %s %s -> %s in %d ms", method, path, outcome,
                        round((time.monotonic() - started) * 1000))
        try:
            payload: Any = response.json()
        except ValueError:
            raise AblinerError("bad_response", response.status_code, uncertain=response.status_code < 400) from None
        if response.status_code >= 400 or not isinstance(payload, dict) or payload.get("status") == "error":
            payload = payload if isinstance(payload, dict) else {}
            code = str(payload.get("code") or ("rate_limited" if response.status_code == 429 else f"http_{response.status_code}"))
            # Fix round r6, item 2: "request_in_progress" means Abliner is still handling this Idempotency-Key, so a
            # push may already be on the phone: uncertain, like a timeout. Reconciliation decides.
            raise AblinerError(code[:60], response.status_code, retryable=bool(payload.get("retryable")),
                               transaction_id=str(payload["transaction_id"])[:80] if payload.get("transaction_id") else None,
                               uncertain=code in IN_PROGRESS_CODES)
        return payload

    def create_deposit(self, *, amount: int, phone: str, reference: str, idempotency_key: str,
                       callback_url: str) -> Deposit:
        secret = get_settings().abliner_webhook_secret.get_secret_value()
        if not secret:
            raise AblinerError("not_configured")
        body = json.dumps({"amount": amount, "method": "mobile", "currency": "TZS", "phone": phone,
                           "reference": reference, "callback_url": callback_url},
                          separators=(",", ":")).encode("utf-8")
        timestamp = str(int(self._clock()))
        timeout, total = deposit_timeout()
        payload = self._request("POST", "/deposits", body=body, headers={
            "Content-Type": "application/json", "Idempotency-Key": idempotency_key,
            "x-abliner-timestamp": timestamp, "x-abliner-signature": sign(secret, timestamp, body)},
            timeout=timeout, total=total)
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        return Deposit(id=str(data["id"])[:80] if data.get("id") else None, status=str(data.get("status") or "pending"),
                       replay=bool(data.get("idempotent_replay") or payload.get("idempotent_replay")))

    def transactions(self, *, customer_reference: str | None = None, idempotency_key: str | None = None,
                     transaction_id: str | None = None) -> list[dict]:
        params = {key: value for key, value in (("customer_reference", customer_reference),
                                                 ("idempotency_key", idempotency_key),
                                                 ("id", transaction_id)) if value}
        payload = self._request("GET", "/transactions", params={**params, "limit": 10})
        data = payload.get("data")
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def check_connection(self) -> None:
        """GET /balance; raises AblinerError on failure. The balance itself is discarded, never returned."""
        self._request("GET", "/balance")


def get_client() -> AblinerClient:
    return AblinerClient()
