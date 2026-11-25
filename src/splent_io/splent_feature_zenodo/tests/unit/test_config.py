"""The ZENODO_* settings, as the framework resolves them at boot.

A product reads the defaults in pyproject.toml, through product:env --merge
and product:build, and the framework puts the same ones in app.config, where
ZenodoService reads them. Every key ZenodoService reads is declared.
"""

import os
import tomllib
from pathlib import Path

import pytest

from splent_io.splent_feature_zenodo.services import SETTINGS, UNSET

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


def test_every_declared_setting_is_read():
    assert set(_declared()) == set(SETTINGS)


def test_the_defaults_are_the_declared_ones(no_settings, zenodo_app):
    config = zenodo_app().config

    for name, default in _declared().items():
        # <SET> is what a deploy is asked for; unset, there is no token.
        expected = "" if default == UNSET else default
        assert config[name] == expected, name


def test_a_product_value_is_parsed_as_product_env_writes_it(monkeypatch, zenodo_app):
    # A list becomes a comma separated string, true becomes "true".
    monkeypatch.setenv("ZENODO_KEYWORDS", "acmehub, feature models,,")
    monkeypatch.setenv("ZENODO_ALLOW_PRODUCTION", "true")
    monkeypatch.setenv("ZENODO_ACCESS_RIGHT", "closed")

    config = zenodo_app().config

    assert config["ZENODO_KEYWORDS"] == ["acmehub", "feature models"]
    assert config["ZENODO_ALLOW_PRODUCTION"] is True
    assert config["ZENODO_ACCESS_RIGHT"] == "closed"
