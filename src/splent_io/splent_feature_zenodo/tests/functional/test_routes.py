"""Functional tests for splent_feature_zenodo."""

from unittest.mock import patch

from splent_io.splent_feature_zenodo.services import ZenodoService


def test_connection_test_requires_login(test_client):
    response = test_client.get("/zenodo/test")
    assert response.status_code == 302
    assert "/login" in response.location


def _sign_in(test_client):
    from splent_io.splent_feature_auth.repositories import UserRepository

    with test_client.application.app_context():
        UserRepository().create(
            email="ada@example.com", password="secret-123456", active=True
        )
    test_client.post(
        "/login", data={"email": "ada@example.com", "password": "secret-123456"}
    )


def test_connection_test_for_a_signed_in_user(test_client, monkeypatch):
    monkeypatch.setitem(
        test_client.application.config, "ZENODO_ACCESS_TOKEN", "secret-token"
    )
    _sign_in(test_client)

    with patch.object(ZenodoService, "health", return_value=True) as health:
        response = test_client.get("/zenodo/test")

    assert response.get_json() == {"success": True, "messages": []}
    health.assert_called_once()


def test_connection_test_reports_zenodo_down(test_client, monkeypatch):
    monkeypatch.setitem(
        test_client.application.config, "ZENODO_ACCESS_TOKEN", "secret-token"
    )
    _sign_in(test_client)

    with patch.object(ZenodoService, "health", return_value=False):
        response = test_client.get("/zenodo/test")

    assert response.get_json() == {
        "success": False,
        "messages": ["Zenodo is currently unavailable."],
    }


def test_connection_test_without_a_token_asks_nothing(test_client, monkeypatch):
    monkeypatch.setitem(test_client.application.config, "ZENODO_ACCESS_TOKEN", "")
    _sign_in(test_client)

    with patch.object(ZenodoService, "health") as health:
        response = test_client.get("/zenodo/test")

    assert response.get_json()["success"] is False
    assert "not set up" in response.get_json()["messages"][0]
    health.assert_not_called()


def test_the_connection_test_writes_nothing_to_zenodo(test_client, monkeypatch):
    # An earlier check created, filled and deleted a real deposition with the
    # hub's token each time the retry dialog opened.
    monkeypatch.setitem(
        test_client.application.config, "ZENODO_ACCESS_TOKEN", "secret-token"
    )
    monkeypatch.setattr(ZenodoService, "_health_cache", {})
    _sign_in(test_client)

    with patch(
        "splent_io.splent_feature_zenodo.services.requests.request"
    ) as mock_request:
        mock_request.return_value.status_code = 200
        test_client.get("/zenodo/test")

    assert [call.args[0] for call in mock_request.call_args_list] == ["GET"]


def test_the_api_url_follows_the_environment(monkeypatch, zenodo_app):
    monkeypatch.delenv("ZENODO_API_URL", raising=False)
    monkeypatch.setenv("SPLENT_ENV", "prod")
    with zenodo_app().app_context():
        assert ZenodoService().get_zenodo_url() == (
            "https://zenodo.org/api/deposit/depositions"
        )
        monkeypatch.setenv("SPLENT_ENV", "dev")
        assert "sandbox.zenodo.org" in ZenodoService().get_zenodo_url()
    monkeypatch.setenv("ZENODO_API_URL", "https://example.org/api")
    with zenodo_app().app_context():
        assert ZenodoService().get_zenodo_url() == (
            "https://example.org/api/deposit/depositions"
        )


def test_inside_the_app_the_settings_come_from_its_config(test_client, monkeypatch):
    # The framework put them there at boot, and a product's config may have
    # changed them since: the environment is not read again.
    config = test_client.application.config
    monkeypatch.setitem(config, "ZENODO_READ_TIMEOUT", 12)
    monkeypatch.setitem(config, "ZENODO_MAX_RETRIES", 0)
    monkeypatch.setenv("ZENODO_READ_TIMEOUT", "99")

    with test_client.application.app_context():
        service = ZenodoService()

    assert service.timeout[1] == 12
    assert service.max_retries == 0
