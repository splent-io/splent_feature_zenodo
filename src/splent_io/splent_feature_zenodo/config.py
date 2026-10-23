"""
zenodo feature configuration.

Injects environment variables into Flask app.config. The defaults are the
ones [tool.splent.config] declares in pyproject.toml, where each setting is
documented; keep both in step.

ZenodoService reads app.config inside an app and read_settings() outside one
(a script, a unit test), so both see the same parsing and the same defaults.
"""

import logging
import os

logger = logging.getLogger(__name__)


def _text(raw) -> str:
    """The value without surrounding blanks, empty when it is not set."""
    return (raw or "").strip()


def _seconds(name: str, raw, default: float) -> float:
    """A positive number of seconds, or the default when it is not one."""
    raw = _text(raw)
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        value = 0
    if value <= 0:
        logger.warning(
            "%s is %r, not a number of seconds. Using %s.", name, raw, default
        )
        return default
    return value


def _count(name: str, raw, default: int) -> int:
    """A whole number from zero up, or the default when it is not one."""
    raw = _text(raw)
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        value = -1
    if value < 0:
        logger.warning("%s is %r, not a whole number. Using %s.", name, raw, default)
        return default
    return value


def _flag(raw) -> bool:
    """True only for an explicit yes: 1, true, yes or on."""
    return _text(raw).lower() in ("1", "true", "yes", "on")


def _list(raw) -> list[str]:
    """A comma separated list, without blanks."""
    return [item.strip() for item in (raw or "").split(",") if item.strip()]


def read_settings() -> dict:
    """Every setting of this feature, parsed from the environment.

    Each variable is named in an os.getenv call of its own: that is how
    feature:contract finds what a feature reads.
    """
    return {
        "ZENODO_ACCESS_TOKEN": _text(os.getenv("ZENODO_ACCESS_TOKEN")),
        "ZENODO_API_URL": _text(os.getenv("ZENODO_API_URL")),
        "ZENODO_ALLOW_PRODUCTION": _flag(os.getenv("ZENODO_ALLOW_PRODUCTION")),
        "ZENODO_CONNECT_TIMEOUT": _seconds(
            "ZENODO_CONNECT_TIMEOUT", os.getenv("ZENODO_CONNECT_TIMEOUT"), 5
        ),
        "ZENODO_READ_TIMEOUT": _seconds(
            "ZENODO_READ_TIMEOUT", os.getenv("ZENODO_READ_TIMEOUT"), 30
        ),
        "ZENODO_UPLOAD_TIMEOUT": _seconds(
            "ZENODO_UPLOAD_TIMEOUT", os.getenv("ZENODO_UPLOAD_TIMEOUT"), 90
        ),
        "ZENODO_MAX_RETRIES": _count(
            "ZENODO_MAX_RETRIES", os.getenv("ZENODO_MAX_RETRIES"), 2
        ),
        "ZENODO_KEYWORDS": _list(os.getenv("ZENODO_KEYWORDS")),
        "ZENODO_COMMUNITY": _text(os.getenv("ZENODO_COMMUNITY")),
        "ZENODO_ACCESS_RIGHT": _text(os.getenv("ZENODO_ACCESS_RIGHT")).lower()
        or "open",
    }


def inject_config(app):
    app.config.update(read_settings())
