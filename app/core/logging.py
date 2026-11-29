"""Structured logging setup, shared by the API process and Celery workers."""
import logging
import sys

from app.core.config import get_settings


# httpx and httpcore log every request URL at INFO, query string included; for Abliner's GET /transactions that is
# our customer_reference, the Idempotency-Key and the Abliner id. The Abliner client writes its own line instead
# (method, path template, status, elapsed ms).
QUIET_LOGGERS = ("urllib3", "google.auth", "googleapiclient", "httpx", "httpcore")


def configure_logging() -> None:
    settings = get_settings()
    level = logging.DEBUG if settings.debug else logging.INFO

    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(
        logging.Formatter(
            fmt="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
            datefmt="%Y-%m-%d %H:%M:%S",
        )
    )

    root = logging.getLogger()
    root.setLevel(level)
    root.handlers = [handler]

    # Quiet down noisy third-party loggers by default
    for noisy in QUIET_LOGGERS:
        logging.getLogger(noisy).setLevel(logging.WARNING)
