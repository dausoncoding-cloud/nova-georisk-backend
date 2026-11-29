"""Abliner client (plan §2, §8): signed deposits, one attempt, error mapping, phones, and no secret anywhere.
Placeholders only: tsl_live_TEST / whsec_TEST are not real keys."""
import hashlib
import hmac
import json
import logging

import httpx
import pytest
from pydantic import SecretStr

from app.core.config import get_settings
from app.services.abliner import phone as phones
from app.services.abliner.client import AblinerClient, AblinerError, sign
from app.services.abliner.errors import map_error

API_KEY = "tsl_live_TEST_placeholder_key"
SECRET = "whsec_TEST_placeholder_secret"


@pytest.fixture()
def configured(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "abliner_api_key", SecretStr(API_KEY))
    monkeypatch.setattr(settings, "abliner_webhook_secret", SecretStr(SECRET))
    monkeypatch.setattr(settings, "abliner_api_base_url", "https://abliner.test")


def _client(handler, calls):
    def record(request):
        calls.append(request)
        return handler(request)
    return AblinerClient(transport=httpx.MockTransport(record), clock=lambda: 1_790_000_000)


def test_deposit_is_signed_over_the_exact_bytes_sent(configured):
    calls = []
    client = _client(lambda request: httpx.Response(201, json={"status": "success", "data": {"id": "tx_01", "status": "pending"}}), calls)
    deposit = client.create_deposit(amount=100_000, phone="255712345678", reference="NOVA-ABCDEFGH",
                                    idempotency_key="intent-key-1", callback_url="https://app.example/hook")
    assert (deposit.id, deposit.status, deposit.replay) == ("tx_01", "pending", False)
    assert len(calls) == 1
    request = calls[0]
    body = request.content
    assert request.url == "https://abliner.test/api/v1/deposits"
    assert request.headers["authorization"] == f"Bearer {API_KEY}"
    assert request.headers["idempotency-key"] == "intent-key-1"
    assert request.headers["x-abliner-timestamp"] == "1790000000"
    expected = hmac.new(SECRET.encode(), b"1790000000." + body, hashlib.sha256).hexdigest()
    assert request.headers["x-abliner-signature"] == expected == sign(SECRET, "1790000000", body)
    assert json.loads(body) == {"amount": 100_000, "method": "mobile", "currency": "TZS", "phone": "255712345678",
                                "reference": "NOVA-ABCDEFGH", "callback_url": "https://app.example/hook"}


def test_one_attempt_only_and_uncertain_outcomes(configured):
    calls = []

    def timeout(request):
        raise httpx.ReadTimeout("slow", request=request)

    with pytest.raises(AblinerError) as caught:
        _client(timeout, calls).create_deposit(amount=500, phone="255712345678", reference="NOVA-X", idempotency_key="k" * 8,
                                               callback_url="https://x")
    assert caught.value.code == "timeout" and caught.value.uncertain is True and len(calls) == 1
    calls.clear()
    with pytest.raises(AblinerError) as caught:
        _client(lambda r: httpx.Response(409, json={"status": "error", "code": "ussd_session_busy", "retryable": False}),
                calls).create_deposit(amount=500, phone="255712345678", reference="NOVA-X", idempotency_key="k" * 8,
                                      callback_url="https://x")
    assert (caught.value.code, caught.value.http_status, caught.value.uncertain) == ("ussd_session_busy", 409, False)
    assert len(calls) == 1


def test_not_configured_means_no_call(monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "abliner_api_key", SecretStr(""))
    calls = []
    with pytest.raises(AblinerError) as caught:
        _client(lambda r: httpx.Response(200, json={}), calls).check_connection()
    assert caught.value.code == "not_configured" and calls == []


def test_secrets_never_reach_repr_logs_or_errors(configured, caplog):
    caplog.set_level(logging.DEBUG)
    settings = get_settings()
    assert API_KEY not in repr(settings) and SECRET not in repr(settings)
    client = _client(lambda r: httpx.Response(401, json={"status": "error", "code": "invalid_request_signature"}), [])
    assert API_KEY not in repr(client)
    with pytest.raises(AblinerError) as caught:
        client.create_deposit(amount=500, phone="255712345678", reference="NOVA-X", idempotency_key="k" * 8,
                              callback_url="https://x")
    text = str(caught.value) + repr(caught.value) + caplog.text
    for secret in (API_KEY, SECRET, "255712345678"):
        assert secret not in text


@pytest.mark.parametrize("code, status, ours, http", [
    ("ussd_session_busy", 409, "phone_busy", 409),
    ("request_in_progress", 409, "payment_in_progress", 409),
    ("idempotency_conflict", 409, "payment_in_progress", 409),
    ("amount_out_of_range", 422, "amount_out_of_range", 422),
    ("invalid_phone", 422, "invalid_phone", 422),
    ("unsupported_request", 422, "network_unsupported", 422),
    ("daily_limit_exceeded", 422, "gateway_daily_limit", 422),
    ("rate_limited", 429, "gateway_busy", 429),
    ("provider_error", 502, "gateway_unavailable", 502),
    ("gateway_not_configured", 503, "gateway_unavailable", 502),
    ("timeout", None, "gateway_unavailable", 502),
    ("unauthorized", 401, "gateway_misconfigured", 503),
    ("invalid_request_signature", 401, "gateway_misconfigured", 503),
    ("idempotency_key_required", 400, "gateway_misconfigured", 503),
    ("insufficient_funds", 402, "gateway_misconfigured", 503),
    ("http_403", 403, "gateway_misconfigured", 503),
    ("something_new", 500, "gateway_unavailable", 502),
])
def test_error_mapping(code, status, ours, http):
    mapped = map_error(code, status)
    assert (mapped.code, mapped.status) == (ours, http) and mapped.message


@pytest.mark.parametrize("raw, expected", [
    ("0712 345 678", "255712345678"), ("+255712345678", "255712345678"), ("255 712-345-678", "255712345678"),
    ("712345678", "255712345678"), ("0612345678", "255612345678"),
])
def test_phone_normalisation(raw, expected):
    assert phones.normalise(raw) == expected


@pytest.mark.parametrize("raw", ["", "0812345678", "256712345678", "25571234567", "2557123456789", "+254712345678", "abc"])
def test_phone_rejected(raw):
    with pytest.raises(phones.PhoneInvalid):
        phones.normalise(raw)


def test_phone_is_masked_and_never_hashed():
    assert phones.masked("255712345678") == "2557•••••678"
    assert not hasattr(phones, "digest")  # security review M4: no hash of the number is computed or kept


# --- Fix round r6, item 2 ---------------------------------------------------------------------------------------

@pytest.mark.parametrize("code, uncertain", [("request_in_progress", True), ("idempotency_conflict", False),
                                             ("ussd_session_busy", False)])
def test_r6_2_only_request_in_progress_leaves_the_outcome_uncertain(configured, code, uncertain):
    client = _client(lambda r: httpx.Response(409, json={"status": "error", "code": code}), [])
    with pytest.raises(AblinerError) as caught:
        client.create_deposit(amount=500, phone="255712345678", reference="NOVA-X", idempotency_key="k" * 8,
                              callback_url="https://x")
    assert (caught.value.code, caught.value.http_status, caught.value.uncertain) == (code, 409, uncertain)


@pytest.mark.parametrize("http_status", [200, 201])
def test_r6_2_deposit_success_is_200_or_201(configured, http_status):
    client = _client(lambda r: httpx.Response(http_status, json={"status": "success", "data": {"id": "tx_2", "status": "pending"}}), [])
    deposit = client.create_deposit(amount=500, phone="255712345678", reference="NOVA-X", idempotency_key="k" * 8,
                                    callback_url="https://x")
    assert (deposit.id, deposit.status) == ("tx_2", "pending")


# --- POST /deposits timeouts and the one log line per call (Abliner answers after the push is accepted) ----------

import time  # noqa: E402

from app.services.abliner import client as client_module  # noqa: E402

REFERENCE = "NOVA-ABCDEFGH"
IDEMPOTENCY_KEY = "intent-key-secret-ish-1"
CALLBACK = "https://app.example/hook"


def _deposit(client):
    return client.create_deposit(amount=500, phone="255712345678", reference=REFERENCE,
                                 idempotency_key=IDEMPOTENCY_KEY, callback_url=CALLBACK)


def test_deposit_uses_the_deposit_timeouts_and_other_calls_keep_theirs(configured):
    calls = []
    ok = lambda r: httpx.Response(201, json={"status": "success", "data": {"id": "tx_1", "status": "pending"}})
    _deposit(_client(ok, calls))
    _client(lambda r: httpx.Response(200, json={"status": "success", "data": []}), calls).transactions(
        customer_reference=REFERENCE)
    _client(lambda r: httpx.Response(200, json={"status": "success"}), calls).check_connection()
    deposit, listing, balance = (request.extensions["timeout"] for request in calls)
    assert (deposit["connect"], deposit["read"]) == (10.0, 45.0)
    assert listing == balance == {"connect": 5.0, "read": 15.0, "write": 20.0, "pool": 20.0}
    assert client_module.deposit_timeout()[1] == 60.0


def test_deposit_timeouts_follow_the_settings(configured, monkeypatch):
    settings = get_settings()
    monkeypatch.setattr(settings, "abliner_deposit_connect_timeout_seconds", 7.0)
    monkeypatch.setattr(settings, "abliner_deposit_read_timeout_seconds", 33.0)
    monkeypatch.setattr(settings, "abliner_deposit_total_timeout_seconds", 50.0)
    calls = []
    _deposit(_client(lambda r: httpx.Response(201, json={"status": "success", "data": {"id": "tx_1"}}), calls))
    assert (calls[0].extensions["timeout"]["connect"], calls[0].extensions["timeout"]["read"]) == (7.0, 33.0)
    assert client_module.deposit_timeout()[1] == 50.0


def test_past_the_total_deadline_the_deposit_is_an_uncertain_timeout_sent_once(configured, monkeypatch):
    monkeypatch.setattr(get_settings(), "abliner_deposit_total_timeout_seconds", 0.2)
    calls = []

    def slow(request):  # each phase is within its own limit, but the whole attempt is not
        time.sleep(1.0)
        return httpx.Response(201, json={"status": "success", "data": {"id": "tx_late"}})

    started = time.monotonic()
    with pytest.raises(AblinerError) as caught:
        _deposit(_client(slow, calls))
    assert time.monotonic() - started < 0.9
    assert (caught.value.code, caught.value.uncertain) == ("timeout", True)
    assert len(calls) == 1 and calls[0].headers["idempotency-key"] == IDEMPOTENCY_KEY


@pytest.mark.parametrize("error, code", [
    (httpx.ReadTimeout, "timeout"), (httpx.ConnectTimeout, "timeout"), (httpx.WriteTimeout, "timeout"),
    (httpx.PoolTimeout, "timeout"), (httpx.ConnectError, "network"), (httpx.RemoteProtocolError, "network"),
    (httpx.ReadError, "network"),
])
def test_every_timeout_or_transport_error_on_a_deposit_is_uncertain_and_sent_once(configured, error, code):
    calls = []

    def fail(request):
        raise error("boom", request=request)

    with pytest.raises(AblinerError) as caught:
        _deposit(_client(fail, calls))
    assert (caught.value.code, caught.value.uncertain) == (code, True)
    assert len(calls) == 1 and calls[0].headers["idempotency-key"] == IDEMPOTENCY_KEY


def _production_levels(caplog):
    """Capture everything at DEBUG, except the third-party loggers production keeps at WARNING."""
    from app.core.logging import QUIET_LOGGERS

    for name in QUIET_LOGGERS:
        caplog.set_level(logging.WARNING, logger=name)
    caplog.set_level(logging.DEBUG)  # last: set_level also sets the capture handler's level


def test_production_logging_keeps_httpx_request_urls_out_of_the_log():
    from app.core.logging import QUIET_LOGGERS, configure_logging

    root = logging.getLogger()
    saved = (root.level, root.handlers[:], {name: logging.getLogger(name).level for name in QUIET_LOGGERS})
    try:
        configure_logging()
        assert {"httpx", "httpcore"} <= set(QUIET_LOGGERS)
        assert all(logging.getLogger(name).getEffectiveLevel() == logging.WARNING for name in ("httpx", "httpcore"))
    finally:
        root.setLevel(saved[0])
        root.handlers = saved[1]
        for name, level in saved[2].items():
            logging.getLogger(name).setLevel(level)


def _call_lines(caplog):
    return [record for record in caplog.records if record.name == client_module.__name__
            and record.getMessage().startswith("Abliner HTTP ")]


@pytest.mark.parametrize("reply, outcome", [
    (lambda r: httpx.Response(201, json={"status": "success", "data": {"id": "tx_1", "status": "pending"}}), "201"),
    (lambda r: httpx.Response(422, json={"status": "error", "code": "invalid_phone", "message": "255712345678"}), "422"),
    (lambda r: (_ for _ in ()).throw(httpx.ReadTimeout("slow 255712345678", request=r)), "ReadTimeout"),
    (lambda r: (_ for _ in ()).throw(httpx.ConnectError(f"refused {REFERENCE}", request=r)), "ConnectError"),
])
def test_one_log_line_per_call_with_elapsed_time_and_nothing_secret(configured, caplog, reply, outcome):
    _production_levels(caplog)
    try:
        _deposit(_client(reply, []))
    except AblinerError:
        pass
    lines = _call_lines(caplog)
    assert len(lines) == 1
    message = lines[0].getMessage()
    assert message.startswith(f"Abliner HTTP POST /deposits -> {outcome} in ") and message.endswith(" ms")
    assert int(message.rsplit(" in ", 1)[1].removesuffix(" ms")) >= 0
    text = caplog.text + "".join(str(record.args) for record in caplog.records)
    for value in (API_KEY, SECRET, "255712345678", "0712345678", "712345678", REFERENCE, IDEMPOTENCY_KEY, CALLBACK,
                  "Bearer", "x-abliner-signature", "Idempotency-Key"):
        assert value not in text, value


def test_listing_logs_the_path_template_without_the_query(configured, caplog):
    _production_levels(caplog)
    _client(lambda r: httpx.Response(200, json={"status": "success", "data": []}), []).transactions(
        customer_reference=REFERENCE, idempotency_key=IDEMPOTENCY_KEY, transaction_id="tx_secretid")
    lines = [record.getMessage() for record in _call_lines(caplog)]
    assert len(lines) == 1 and lines[0].startswith("Abliner HTTP GET /transactions -> 200 in ")
    for value in (REFERENCE, IDEMPOTENCY_KEY, "tx_secretid", "limit", "?", API_KEY):
        assert value not in caplog.text, value


def test_a_slow_deadline_timeout_is_logged_with_its_class_and_elapsed_time(configured, monkeypatch, caplog):
    caplog.set_level(logging.DEBUG)
    monkeypatch.setattr(get_settings(), "abliner_deposit_total_timeout_seconds", 0.2)
    with pytest.raises(AblinerError):
        _deposit(_client(lambda r: (time.sleep(0.6), httpx.Response(201, json={}))[1], []))
    (line,) = [record.getMessage() for record in _call_lines(caplog)]
    assert line.startswith("Abliner HTTP POST /deposits -> TotalTimeout in ")
    assert 150 <= int(line.rsplit(" in ", 1)[1].removesuffix(" ms")) < 600
