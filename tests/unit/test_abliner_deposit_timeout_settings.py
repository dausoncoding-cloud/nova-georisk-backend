"""POST /deposits timeouts are settings (default connect 10 s, read 45 s, total 60 s) with a validator: each above 0,
connect <= 30, read <= 120, total <= 300 (inside the BFF's and the edge's 330 s), total >= read and total >= connect.
Anything else stops the application at start-up with a clear error."""
import pytest
from pydantic import ValidationError

from app.core.config import Settings

MESSAGE = "ABLINER_DEPOSIT_\\*_TIMEOUT_SECONDS"
NAMES = ("ABLINER_DEPOSIT_CONNECT_TIMEOUT_SECONDS", "ABLINER_DEPOSIT_READ_TIMEOUT_SECONDS",
         "ABLINER_DEPOSIT_TOTAL_TIMEOUT_SECONDS")


def _set(monkeypatch, connect, read, total):
    for name, value in zip(NAMES, (connect, read, total)):
        monkeypatch.setenv(name, value)


def test_defaults_are_10_45_60(monkeypatch):
    for name in NAMES:
        monkeypatch.delenv(name, raising=False)
    settings = Settings(_env_file=None)
    assert (settings.abliner_deposit_connect_timeout_seconds, settings.abliner_deposit_read_timeout_seconds,
            settings.abliner_deposit_total_timeout_seconds) == (10.0, 45.0, 60.0)


@pytest.mark.parametrize("connect,read,total", [("10", "45", "60"), ("0.5", "1", "1"), ("30", "120", "300"),
                                                ("5", "15", "20"), ("10", "45", "45")])
def test_sane_values_are_accepted(monkeypatch, connect, read, total):
    _set(monkeypatch, connect, read, total)
    settings = Settings(_env_file=None)
    assert (settings.abliner_deposit_connect_timeout_seconds, settings.abliner_deposit_read_timeout_seconds,
            settings.abliner_deposit_total_timeout_seconds) == (float(connect), float(read), float(total))


@pytest.mark.parametrize("connect,read,total", [
    ("0", "45", "60"), ("-1", "45", "60"), ("10", "0", "60"), ("10", "-45", "60"), ("10", "45", "0"),
    ("31", "45", "60"),            # connect above 30
    ("10", "121", "200"),          # read above 120
    ("10", "45", "301"),           # total above 300
    ("10", "45", "44"),            # total shorter than read
    ("20", "5", "15"),             # total shorter than connect
    ("nan", "45", "60"), ("10", "inf", "60"), ("10", "45", "inf"),
])
def test_unsafe_values_refuse_to_start(monkeypatch, connect, read, total):
    _set(monkeypatch, connect, read, total)
    with pytest.raises(ValidationError, match=MESSAGE):
        Settings(_env_file=None)


@pytest.mark.parametrize("value", ["ten", "", " "])
def test_anything_that_is_not_a_number_refuses_to_start(monkeypatch, value):
    _set(monkeypatch, value, "45", "60")
    with pytest.raises(ValidationError):
        Settings(_env_file=None)
