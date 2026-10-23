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


def _seconds(name: str, default: float) -> float:
    """A positive number of seconds, or the default when it is not one."""
    raw = (os.getenv(name) or "").strip()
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


def _count(name: str, default: int) -> int:
    """A whole number from zero up, or the default when it is not one."""
    raw = (os.getenv(name) or "").strip()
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


def _flag(name: str) -> bool:
    """True only for an explicit yes: 1, true, yes or on."""
    return (os.getenv(name) or "").strip().lower() in ("1", "true", "yes", "on")


def _list(name: str) -> list[str]:
    """A comma separated list, without blanks."""
    raw = os.getenv(name) or ""
    return [item.strip() for item in raw.split(",") if item.strip()]


def read_settings() -> dict:
    """Every setting of this feature, parsed from the environment."""
    return {
        "ZENODO_ACCESS_TOKEN": (os.getenv("ZENODO_ACCESS_TOKEN") or "").strip(),
        "ZENODO_API_URL": (os.getenv("ZENODO_API_URL") or "").strip(),
        "ZENODO_ALLOW_PRODUCTION": _flag("ZENODO_ALLOW_PRODUCTION"),
        "ZENODO_CONNECT_TIMEOUT": _seconds("ZENODO_CONNECT_TIMEOUT", 5),
        "ZENODO_READ_TIMEOUT": _seconds("ZENODO_READ_TIMEOUT", 30),
        "ZENODO_UPLOAD_TIMEOUT": _seconds("ZENODO_UPLOAD_TIMEOUT", 90),
        "ZENODO_MAX_RETRIES": _count("ZENODO_MAX_RETRIES", 2),
        "ZENODO_KEYWORDS": _list("ZENODO_KEYWORDS"),
        "ZENODO_COMMUNITY": (os.getenv("ZENODO_COMMUNITY") or "").strip(),
        "ZENODO_ACCESS_RIGHT": (
            (os.getenv("ZENODO_ACCESS_RIGHT") or "").strip().lower() or "open"
        ),
    }


def inject_config(app):
    app.config.update(read_settings())
