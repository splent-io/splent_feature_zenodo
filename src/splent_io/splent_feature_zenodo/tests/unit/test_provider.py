"""zenodo as a publication provider of dataset (F5-2): the calls each step
makes, what it undoes when a step fails (PB-3), the kind of error each answer
is (PB-4), and the record a deposit makes, the same as the DataCite record
the hub serves (PB-6).

Zenodo is never called: requests.request is replaced, and the suite closes
the transport besides (conftest.py).
"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
from flask import Flask

from splent_io.splent_feature_dataset.fair_metadata import (
    build_datacite_json,
    deposit_for,
)
from splent_io.splent_feature_dataset.publication import (
    DepositPackage,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimited,
    ProviderUnavailable,
    ProviderValidationError,
    accept_provider,
)
from splent_io.splent_feature_zenodo import services
from splent_io.splent_feature_zenodo.provider import ZenodoProvider
from splent_io.splent_feature_zenodo.services import (
    ZenodoAuthError,
    ZenodoConfigurationError,
    ZenodoRateLimitedError,
    ZenodoTimeoutError,
    ZenodoUnavailableError,
    ZenodoValidationError,
)

REQUEST = "splent_io.splent_feature_zenodo.services.requests.request"
API = "https://sandbox.zenodo.org/api/deposit/depositions"


@pytest.fixture(autouse=True)
def zenodo_settings(monkeypatch):
    monkeypatch.setenv("ZENODO_ACCESS_TOKEN", "secret-token")
    monkeypatch.setenv("SPLENT_ENV", "dev")
    for name in (
        "ZENODO_API_URL",
        "ZENODO_ALLOW_PRODUCTION",
        "ZENODO_MAX_RETRIES",
        "ZENODO_KEYWORDS",
        "ZENODO_COMMUNITY",
        "ZENODO_ACCESS_RIGHT",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(services, "_pause", lambda seconds: None)


def _response(status_code, payload=None):
    return SimpleNamespace(
        status_code=status_code, json=lambda: payload, text="", headers={}
    )


def _calls(mock_request):
    return [(call.args[0], call.args[1]) for call in mock_request.call_args_list]


def _dataset(**meta):
    authors = meta.pop(
        "authors",
        [
            SimpleNamespace(
                name="Ada", affiliation="Engine", orcid="0000-0002-1825-0097"
            )
        ],
    )
    values = {
        "title": "Models",
        "description": "<p>Some models</p>",
        "tags": "cars, Linux,cars",
        "publication_doi": "https://doi.org/10.1145/3593434.3593441",
        "dataset_doi": "10.5072/zenodo.9",
        "deposition_id": 9,
        "authors": authors,
        **meta,
    }
    return SimpleNamespace(
        id=1,
        dataset_version=2,
        created_at=None,
        ds_meta_data=SimpleNamespace(**values),
        files=lambda: [],
    )


def _deposit(**meta):
    return deposit_for(_dataset(**meta))


# ── The provider ─────────────────────────────────────────────────────────────


def test_it_implements_the_interface_dataset_declares(test_app):
    accept_provider(Flask(__name__), ZenodoProvider)

    assert (ZenodoProvider.name, ZenodoProvider.pid_scheme) == ("zenodo", "doi")


def test_the_app_publishes_through_it(test_app):
    from splent_io.splent_feature_dataset.publication import (
        get_provider,
        provider_names,
    )

    with test_app.app_context():
        assert "zenodo" in provider_names()
        assert isinstance(get_provider("zenodo"), ZenodoProvider)


@pytest.mark.parametrize(
    "error, kind, status",
    [
        (ZenodoUnavailableError, ProviderUnavailable, 503),
        (ZenodoTimeoutError, ProviderUnavailable, 503),
        (ZenodoRateLimitedError, ProviderRateLimited, 503),
        (ZenodoConfigurationError, ProviderAuthError, 502),
        (ZenodoAuthError, ProviderAuthError, 502),
        (ZenodoValidationError, ProviderValidationError, 422),
    ],
)
def test_each_zenodo_error_is_the_provider_error_of_its_kind(error, kind, status):
    """PB-4: dataset catches them without knowing this feature."""
    raised = error("detail")

    assert isinstance(raised, kind)
    assert isinstance(raised, ProviderError)
    assert raised.http_status == status
    assert raised.user_message


@patch(REQUEST)
def test_create_opens_a_draft_with_the_deposit_and_answers_its_id(
    mock_request, zenodo_app
):
    mock_request.return_value = _response(201, {"id": 31})

    with zenodo_app().app_context():
        record_id = ZenodoProvider().create(_deposit())

    assert record_id == "31"
    method, url = _calls(mock_request)[0]
    assert (method, url) == ("POST", API)
    sent = mock_request.call_args.kwargs["json"]["metadata"]
    assert sent["upload_type"] == "dataset"
    assert sent["title"] == "Models"


@patch(REQUEST)
def test_a_new_version_is_a_draft_emptied_of_the_files_before_it(
    mock_request, zenodo_app
):
    mock_request.side_effect = [
        _response(201, {"links": {"latest_draft": f"{API}/32"}}),
        _response(200, [{"id": "f1"}, {"id": "f2"}]),
        _response(204),
        _response(204),
        _response(200, {"id": 32}),
    ]

    with zenodo_app().app_context():
        draft = ZenodoProvider().new_version("9", _deposit())

    assert draft == "32"
    assert _calls(mock_request) == [
        ("POST", f"{API}/9/actions/newversion"),
        ("GET", f"{API}/32/files"),
        ("DELETE", f"{API}/32/files/f1"),
        ("DELETE", f"{API}/32/files/f2"),
        ("PUT", f"{API}/32"),
    ]


@patch(REQUEST)
def test_a_new_version_that_cannot_be_made_right_is_deleted(mock_request, zenodo_app):
    """PB-3: nothing has recorded the draft yet, so it is deleted here."""
    mock_request.side_effect = [
        _response(201, {"links": {"latest_draft": f"{API}/33"}}),
        _response(500, {"message": "boom"}),
        _response(204),
    ]

    with pytest.raises(ProviderUnavailable):
        with zenodo_app().app_context():
            ZenodoProvider().new_version("9", _deposit())

    assert _calls(mock_request)[-1] == ("DELETE", f"{API}/33")


@patch(REQUEST)
def test_the_upload_sends_the_package(mock_request, tmp_path, zenodo_app):
    archive = tmp_path / "dataset_1.zip"
    archive.write_bytes(b"PK")
    mock_request.return_value = _response(201, {"id": "file"})

    with zenodo_app().app_context():
        ZenodoProvider().upload(
            "31", DepositPackage(str(archive), archive.name, (), 2, "0" * 64)
        )

    assert _calls(mock_request) == [("POST", f"{API}/31/files")]
    assert mock_request.call_args.kwargs["data"] == {"name": "dataset_1.zip"}


@patch(REQUEST)
def test_publish_answers_the_record_with_its_doi_and_concept_doi(
    mock_request, zenodo_app
):
    mock_request.return_value = _response(
        202,
        {
            "id": 31,
            "submitted": True,
            "doi": "10.5072/zenodo.31",
            "conceptdoi": "10.5072/zenodo.30",
        },
    )

    with zenodo_app().app_context():
        record = ZenodoProvider().publish("31")

    assert (record.published, record.pid, record.concept_pid) == (
        True,
        "10.5072/zenodo.31",
        "10.5072/zenodo.30",
    )


@patch(REQUEST)
def test_a_publish_whose_answer_cannot_be_read_is_published_without_its_doi(
    mock_request, zenodo_app
):
    """The DOI is minted all the same: the orchestrator asks for it."""
    mock_request.return_value = SimpleNamespace(
        status_code=202,
        json=lambda: (_ for _ in ()).throw(ValueError()),
        text="<html>",
        headers={},
    )

    with zenodo_app().app_context():
        record = ZenodoProvider().publish("31")

    assert (record.published, record.pid) == (True, None)


@patch(REQUEST)
def test_fetch_record_tells_a_draft_from_a_published_record(mock_request, zenodo_app):
    mock_request.side_effect = [
        _response(200, {"id": 31, "submitted": False, "doi": ""}),
        _response(200, {"id": 31, "submitted": True, "doi": "10.5072/zenodo.31"}),
    ]

    with zenodo_app().app_context():
        draft, published = (
            ZenodoProvider().fetch_record("31"),
            ZenodoProvider().fetch_record("31"),
        )

    assert (draft.published, draft.pid) == (False, None)
    assert (published.published, published.pid) == (True, "10.5072/zenodo.31")


@pytest.mark.parametrize("status", [204, 404, 410])
@patch(REQUEST)
def test_delete_unpublished_deletes_and_a_draft_already_gone_counts(
    mock_request, status, zenodo_app
):
    mock_request.return_value = _response(status)

    with zenodo_app().app_context():
        ZenodoProvider().delete_unpublished("31")

    assert _calls(mock_request) == [("DELETE", f"{API}/31")]


@patch(REQUEST)
def test_a_metadata_change_that_fails_half_way_is_discarded(mock_request, zenodo_app):
    """PB-3: the record is left as it was published, not open for editing."""
    mock_request.side_effect = [
        _response(201),
        _response(400, {"errors": [{"field": "metadata.title", "messages": ["x"]}]}),
        _response(201),
    ]

    with pytest.raises(ProviderValidationError):
        with zenodo_app().app_context():
            ZenodoProvider().update_metadata("9", _deposit())

    assert _calls(mock_request) == [
        ("POST", f"{API}/9/actions/edit"),
        ("PUT", f"{API}/9"),
        ("POST", f"{API}/9/actions/discard"),
    ]


def test_the_record_is_on_the_zenodo_the_hub_uses(monkeypatch, zenodo_app):
    with zenodo_app().app_context():
        assert ZenodoProvider().record_url("31") == (
            "https://sandbox.zenodo.org/records/31"
        )
    monkeypatch.setenv("ZENODO_API_URL", "https://zenodo.org/api/deposit/depositions")
    monkeypatch.setenv("ZENODO_ALLOW_PRODUCTION", "true")
    with zenodo_app().app_context():
        assert ZenodoProvider().record_url("31") == "https://zenodo.org/records/31"
        assert ZenodoProvider().deposition_id("31") == 31


# ── What a deposit says (PB-6) ───────────────────────────────────────────────


def test_a_deposit_says_what_the_datacite_record_of_the_hub_says(
    monkeypatch, zenodo_app
):
    """The same source as the FAIR metadata, field by field. Zenodo adds
    what is its own (its keywords, community and access right), and is sent
    the article only by its DOI."""
    monkeypatch.setenv("ZENODO_KEYWORDS", "acmehub")
    monkeypatch.setenv("ZENODO_COMMUNITY", "acmehub")
    app = zenodo_app(SITE_NAME="acmehub")
    with app.app_context():
        dataset = _dataset()
        datacite = build_datacite_json(dataset)["data"]["attributes"]
        sent = ZenodoProvider().client.metadata_for(deposit_for(dataset))

    assert sent["title"] == datacite["titles"][0]["title"]
    assert sent["description"] == datacite["descriptions"][0]["description"]
    assert [c["name"] for c in sent["creators"]] == [
        c["name"] for c in datacite["creators"]
    ]
    assert (
        sent["creators"][0]["orcid"]
        in (datacite["creators"][0]["nameIdentifiers"][0]["nameIdentifier"])
    )
    assert (
        sent["creators"][0]["affiliation"]
        == (datacite["creators"][0]["affiliation"][0]["name"])
    )
    subjects = [subject["subject"] for subject in datacite["subjects"]]
    assert subjects == ["cars", "Linux"]
    assert sent["keywords"] == [*subjects, "acmehub"]
    assert sent["license"].lower() == datacite["rightsList"][0]["rightsIdentifier"]
    assert sent["upload_type"] == datacite["types"]["resourceTypeGeneral"].lower()
    assert sent["version"] == datacite["version"] == "2"
    supplements = [
        relation["relatedIdentifier"]
        for relation in datacite["relatedIdentifiers"]
        if relation["relationType"] == "IsSupplementTo"
    ]
    assert [item["identifier"] for item in sent["related_identifiers"]] == supplements
    assert sent["related_identifiers"][0]["relation"] == "isSupplementTo"
    assert sent["communities"] == [{"identifier": "acmehub"}]
    assert sent["access_right"] == "open"


def test_an_anonymous_deposit_names_nobody_as_its_datacite_record(
    monkeypatch, zenodo_app
):
    with zenodo_app().app_context():
        dataset = _dataset(dataset_anonymous=True)
        datacite = build_datacite_json(dataset)["data"]["attributes"]
        sent = ZenodoProvider().client.metadata_for(deposit_for(dataset))

    assert sent["creators"] == datacite["creators"] == [{"name": "Anonymous"}]
    assert "notes" not in sent
