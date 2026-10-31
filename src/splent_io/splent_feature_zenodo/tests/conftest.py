import http.client
import tomllib
import urllib.request
from pathlib import Path

import pytest
import requests.adapters

from splent_framework.fixtures.fixtures import *  # noqa: F401,F403


class OutboundHttpBlocked(RuntimeError):
    """A test tried to reach a real service over HTTP."""


_BLOCKED_MESSAGE = (
    "This test tried to open an outbound HTTP connection to {target}.\n"
    "Publishing to Zenodo mints a permanent DOI that nobody can delete, and a "
    "test run has already done that by accident, so the transport is closed for "
    "the whole suite rather than trusting each test to mock it.\n"
    "Substitute the boundary in your test, for example the zenodo_service or the "
    "function under test, instead of letting the request through. Browser tests "
    "need the selenium grid and are exempt through the e2e marker."
)


def _blocked(target):
    raise OutboundHttpBlocked(_BLOCKED_MESSAGE.format(target=target))


@pytest.fixture(autouse=True)
def block_outbound_http(request):
    """Close the HTTP transport for every test that is not browser driven.

    Mocking at the call site is what the suite relied on before, and it failed
    the moment one test undid a shared patch: the run reached production Zenodo
    and minted three permanent DOIs. A guard one layer below the library cannot
    be undone by accident, because nothing in the application talks to Zenodo
    without going through one of these three doors.

    It owns a PRIVATE MonkeyPatch on purpose. Taking the shared monkeypatch
    fixture would put these patches on the same undo stack as the test's own,
    which is precisely how the accident happened: one undo() reopened the
    transport for everything that ran afterwards.

    The database is untouched: it speaks its own protocol on a raw socket, not
    HTTP, so blocking here never hides an infrastructure problem.
    """
    if request.node.get_closest_marker("e2e") or request.node.get_closest_marker(
        "load"
    ):
        yield
        return

    def send(self, req, *args, **kwargs):
        _blocked(getattr(req, "url", "an unknown URL"))

    def urlopen(url, *args, **kwargs):
        _blocked(getattr(url, "full_url", url))

    def http_request(self, method, url, *args, **kwargs):
        _blocked(f"{self.host}{url}")

    with pytest.MonkeyPatch().context() as guard:
        guard.setattr(requests.adapters.HTTPAdapter, "send", send)
        guard.setattr(urllib.request, "urlopen", urlopen)
        guard.setattr(http.client.HTTPConnection, "request", http_request)
        yield


PYPROJECT = Path(__file__).resolve().parents[4] / "pyproject.toml"


@pytest.fixture
def zenodo_app():
    """Build a bare app whose ZENODO_* settings the framework resolved, as
    at boot, from the defaults and the environment as it is when called.
    ZenodoService reads them from app.config."""
    from flask import Flask
    from splent_framework.params import runtime
    from splent_framework.params.schema import read_pyproject

    if not PYPROJECT.is_file():
        pytest.skip("an installed package ships no pyproject.toml")
    declared = read_pyproject(
        "splent_feature_zenodo", tomllib.loads(PYPROJECT.read_text())
    )

    def build(**config):
        app = Flask("zenodo_test")
        app.config.update(config)
        registry = runtime.ParamRegistry()
        registry.add(declared)
        app.extensions[runtime.PARAMS_KEY] = registry
        runtime.resolve_feature(app, "splent_io.splent_feature_zenodo")
        return app

    return build
