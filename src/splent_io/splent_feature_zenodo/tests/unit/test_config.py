"""config.py and [tool.splent.config] have to say the same thing.

A product reads the defaults in pyproject.toml, through product:env --merge
and product:build; the service reads them through config.py when a variable
is missing. A default changed in one place only would be a setting that
means one thing in a product's .env and another without it.
"""

import os
import tomllib
from pathlib import Path

import pytest

from splent_io.splent_feature_zenodo.config import read_settings
from splent_io.splent_feature_zenodo.services import UNSET

PYPROJECT = Path(__file__).resolve().parents[5] / "pyproject.toml"


def _declared() -> dict:
    if not PYPROJECT.exists():
        pytest.skip("pyproject.toml is only there in a working copy")
    with open(PYPROJECT, "rb") as handle:
        return tomllib.load(handle)["tool"]["splent"]["config"]


@pytest.fixture
def no_settings(monkeypatch):
    for name in list(os.environ):
        if name.startswith("ZENODO_"):
            monkeypatch.delenv(name)


def test_every_declared_setting_is_read(no_settings):
    assert set(_declared()) == set(read_settings())


def test_the_defaults_are_the_declared_ones(no_settings):
    settings = read_settings()

    for name, default in _declared().items():
        # <SET> is what a deploy is asked for; unset, there is no token.
        expected = "" if default == UNSET else default
        assert settings[name] == expected, name


def test_a_product_value_is_parsed_as_product_env_writes_it(monkeypatch):
    # A list becomes a comma separated string, true becomes "true".
    monkeypatch.setenv("ZENODO_KEYWORDS", "uvlhub, feature models,,")
    monkeypatch.setenv("ZENODO_ALLOW_PRODUCTION", "true")
    monkeypatch.setenv("ZENODO_ACCESS_RIGHT", " Closed ")

    settings = read_settings()

    assert settings["ZENODO_KEYWORDS"] == ["uvlhub", "feature models"]
    assert settings["ZENODO_ALLOW_PRODUCTION"] is True
    assert settings["ZENODO_ACCESS_RIGHT"] == "closed"
