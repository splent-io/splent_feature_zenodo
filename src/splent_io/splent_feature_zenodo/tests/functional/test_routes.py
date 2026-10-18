"""Functional tests for splent_feature_zenodo."""

from unittest.mock import patch

from flask import jsonify

from splent_io.splent_feature_zenodo.services import ZenodoService


def test_zenodo_index_renders(test_client):
    assert test_client.get("/zenodo").status_code == 200


def test_connection_test_requires_login(test_client):
    response = test_client.get("/zenodo/test")
    assert response.status_code == 302
    assert "/login" in response.location


def test_connection_test_for_a_signed_in_user(test_client):
    from splent_io.splent_feature_auth.repositories import UserRepository

    with test_client.application.app_context():
        UserRepository().create(
            email="ada@example.com", password="secret-123456", active=True
        )
    test_client.post(
        "/login", data={"email": "ada@example.com", "password": "secret-123456"}
    )

    with patch.object(
        ZenodoService,
        "test_full_connection",
        return_value=jsonify({"success": True, "messages": []}),
    ):
        response = test_client.get("/zenodo/test")

    assert response.get_json() == {"success": True, "messages": []}


def test_the_api_url_follows_the_environment(monkeypatch):
    monkeypatch.delenv("ZENODO_API_URL", raising=False)
    monkeypatch.setenv("SPLENT_ENV", "prod")
    assert (
        ZenodoService().get_zenodo_url() == "https://zenodo.org/api/deposit/depositions"
    )
    monkeypatch.setenv("SPLENT_ENV", "dev")
    assert "sandbox.zenodo.org" in ZenodoService().get_zenodo_url()
    monkeypatch.setenv("ZENODO_API_URL", "https://example.org/api")
    assert ZenodoService().get_zenodo_url() == "https://example.org/api"
