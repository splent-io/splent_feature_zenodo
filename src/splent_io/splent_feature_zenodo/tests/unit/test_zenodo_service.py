"""ZenodoService against a mocked Zenodo API."""

from types import SimpleNamespace
from unittest.mock import patch

import pytest
import requests
from flask import Flask, current_app
from splent_framework.params.schema import ParamError

from splent_io.splent_feature_zenodo import services
from splent_io.splent_feature_zenodo.services import (
    ZenodoAuthError,
    ZenodoConfigurationError,
    ZenodoError,
    ZenodoRateLimitedError,
    ZenodoService,
    ZenodoTimeoutError,
    ZenodoUnavailableError,
    ZenodoValidationError,
)

SETTINGS = (
    "FLASK_ENV",
    "ZENODO_API_URL",
    "ZENODO_ALLOW_PRODUCTION",
    "ZENODO_CONNECT_TIMEOUT",
    "ZENODO_READ_TIMEOUT",
    "ZENODO_UPLOAD_TIMEOUT",
    "ZENODO_MAX_RETRIES",
    "ZENODO_KEYWORDS",
    "ZENODO_COMMUNITY",
    "ZENODO_ACCESS_RIGHT",
)


@pytest.fixture(autouse=True)
def zenodo_settings(monkeypatch, zenodo_app):
    """A token, the defaults for the rest, and no health answer left by
    another test. The test runs in the app the framework resolved them
    into, and changes a setting in its config, which this yields."""
    monkeypatch.setenv("ZENODO_ACCESS_TOKEN", "secret-token")
    monkeypatch.setenv("SPLENT_ENV", "dev")
    for name in SETTINGS:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(ZenodoService, "_health_cache", {})
    app = zenodo_app()
    with app.app_context():
        yield app.config


@pytest.fixture(autouse=True)
def pauses(monkeypatch):
    """The waits between retries, recorded instead of slept."""
    waited = []
    monkeypatch.setattr(services, "_pause", waited.append)
    return waited


def _dataset(authors=None, tags=None, pub_type_value="article", publication_doi=None):
    # The values PublicationType really has (dataset/models.py); an earlier
    # test used "none", which it lost, and hid that every deposit went out
    # as a publication.
    publication_type = SimpleNamespace(value=pub_type_value) if pub_type_value else None
    meta = SimpleNamespace(
        publication_type=publication_type,
        publication_doi=publication_doi,
        authors=authors or [],
        tags=tags,
        title="My title",
        description="My description",
    )
    return SimpleNamespace(ds_meta_data=meta)


def _response(status_code, payload=None, text="", reason=""):
    return SimpleNamespace(
        status_code=status_code, json=lambda: payload, text=text, reason=reason
    )


def test_build_metadata_uses_anonymous_creator_when_anonymous():
    metadata = ZenodoService().build_metadata(_dataset(), anonymous=True)

    assert metadata["creators"] == [{"name": "Anonymous"}]
    assert metadata["title"] == "My title"
    assert metadata["access_right"] == "open"


def test_build_metadata_names_the_license_of_the_hub(monkeypatch):
    """dataset's DATASET_LICENSE (fair_metadata.dataset_license), CC-BY-4.0
    by default, and with a dataset older than it."""
    assert ZenodoService().build_metadata(_dataset())["license"] == "CC-BY-4.0"

    fair = pytest.importorskip("splent_io.splent_feature_dataset.fair_metadata")
    if not hasattr(fair, "dataset_license"):
        pytest.skip("this dataset has no DATASET_LICENSE")
    monkeypatch.setattr(fair, "dataset_license", lambda: fair.LICENSES["CC0-1.0"])

    assert ZenodoService().build_metadata(_dataset())["license"] == "CC0-1.0"


def test_build_metadata_includes_real_authors():
    authors = [
        SimpleNamespace(name="Ada", affiliation="Analytical Engine", orcid="0000-0001")
    ]

    metadata = ZenodoService().build_metadata(_dataset(authors=authors))

    assert metadata["creators"][0]["name"] == "Ada"
    assert metadata["creators"][0]["affiliation"] == "Analytical Engine"
    assert metadata["creators"][0]["orcid"] == "0000-0001"


@pytest.mark.parametrize("pub_type_value", ["article", "conferencepaper", None])
def test_a_deposit_is_always_a_dataset(pub_type_value):
    # The publication type describes the article the dataset goes with. As
    # the record's own type it catalogued datasets as articles, and with no
    # type Zenodo refused the record after it was saved here.
    metadata = ZenodoService().build_metadata(_dataset(pub_type_value=pub_type_value))

    assert metadata["upload_type"] == "dataset"
    assert "publication_type" not in metadata


@pytest.mark.parametrize(
    "publication_doi",
    ["10.1145/3593434.3593441", "https://doi.org/10.1145/3593434.3593441"],
)
def test_the_article_is_a_related_identifier(publication_doi):
    metadata = ZenodoService().build_metadata(_dataset(publication_doi=publication_doi))

    assert metadata["related_identifiers"] == [
        {"identifier": "10.1145/3593434.3593441", "relation": "isSupplementTo"}
    ]


@pytest.mark.parametrize("publication_doi", [None, "", "https://example.org/paper"])
def test_only_a_doi_becomes_a_related_identifier(publication_doi):
    # Zenodo refuses an identifier it cannot read, and with it the record.
    metadata = ZenodoService().build_metadata(_dataset(publication_doi=publication_doi))

    assert "related_identifiers" not in metadata


def test_the_generic_layer_adds_no_keyword_of_its_own():
    # A hub's own name once tagged every record, and so did any hub built on
    # its code: the keyword is the product's to set.
    assert ZenodoService().build_metadata(_dataset())["keywords"] == []


def test_the_hub_keywords_come_from_configuration(zenodo_settings):
    zenodo_settings["ZENODO_KEYWORDS"] = ["acmehub", "feature models"]

    keywords = ZenodoService().build_metadata(_dataset(tags="uvl"))["keywords"]

    assert keywords == ["uvl", "acmehub", "feature models"]


def test_keywords_are_trimmed_without_blanks_or_repeats(zenodo_settings):
    zenodo_settings["ZENODO_KEYWORDS"] = ["acmehub"]

    keywords = ZenodoService().build_metadata(
        _dataset(tags=" automotive ,,AcmeHub,  linux,automotive, ")
    )["keywords"]

    assert keywords == ["automotive", "AcmeHub", "linux"]


def test_a_community_is_requested_when_configured(zenodo_settings):
    assert "communities" not in ZenodoService().build_metadata(_dataset())

    zenodo_settings["ZENODO_COMMUNITY"] = "acmehub"

    assert ZenodoService().build_metadata(_dataset())["communities"] == [
        {"identifier": "acmehub"}
    ]


def test_the_access_right_comes_from_configuration(zenodo_settings):
    zenodo_settings["ZENODO_ACCESS_RIGHT"] = "closed"

    assert ZenodoService().build_metadata(_dataset())["access_right"] == "closed"


@pytest.mark.parametrize("access_right", ["embargoed", "restricted", "opne"])
def test_an_access_right_this_client_cannot_send_is_refused(
    zenodo_settings, access_right
):
    # embargoed and restricted need fields nothing here sends, and a typo
    # must not quietly become open. The schema refuses them at boot; a
    # value set past it (a product's config.py) is refused here.
    zenodo_settings["ZENODO_ACCESS_RIGHT"] = access_right

    with pytest.raises(ZenodoConfigurationError, match="ZENODO_ACCESS_RIGHT"):
        ZenodoService().build_metadata(_dataset())


def test_extract_error_payload_falls_back_to_text():
    response = SimpleNamespace(
        json=lambda: (_ for _ in ()).throw(ValueError()), text="boom"
    )

    assert ZenodoService._extract_error_payload(response) == "boom"


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_create_new_deposition_returns_json_on_success(mock_request):
    mock_request.return_value = SimpleNamespace(
        status_code=201, json=lambda: {"id": 42}
    )

    assert ZenodoService().create_new_deposition(_dataset())["id"] == 42


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_create_new_deposition_raises_unavailable_on_5xx(mock_request):
    mock_request.return_value = SimpleNamespace(
        status_code=503, json=lambda: {}, text="down"
    )

    with pytest.raises(ZenodoUnavailableError):
        ZenodoService().create_new_deposition(_dataset())


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_create_new_deposition_raises_on_client_error(mock_request):
    mock_request.return_value = SimpleNamespace(
        status_code=400, json=lambda: {"error": "bad"}, text="bad"
    )

    with pytest.raises(ZenodoValidationError):
        ZenodoService().create_new_deposition(_dataset())


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_upload_zip_returns_json_on_success(mock_request, tmp_path):
    zip_path = tmp_path / "dataset.zip"
    zip_path.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    mock_request.return_value = _response(201, {"id": 9})

    assert ZenodoService().upload_zip(_dataset(), 9, str(zip_path))["id"] == 9


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_upload_zip_raises_unavailable_on_5xx(mock_request, tmp_path):
    zip_path = tmp_path / "dataset.zip"
    zip_path.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    mock_request.return_value = _response(
        503,
        None,
    )

    with pytest.raises(ZenodoUnavailableError):
        ZenodoService().upload_zip(_dataset(), 9, str(zip_path))


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_publish_deposition_succeeds_on_202(mock_request):
    mock_request.return_value = _response(202)

    ZenodoService().publish_deposition(9)  # must not raise


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_publish_deposition_raises_on_error(mock_request):
    mock_request.return_value = _response(400, {"error": "bad"})

    with pytest.raises(Exception):
        ZenodoService().publish_deposition(9)


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_get_deposition_and_get_doi(mock_request):
    mock_request.return_value = _response(200, {"id": 9, "doi": "10.5072/zenodo.9"})
    service = ZenodoService()

    assert service.get_deposition(9)["id"] == 9
    assert service.get_doi(9) == "10.5072/zenodo.9"


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_update_deposition_edits_updates_and_publishes(mock_request):
    # edit (201) -> update (200) -> publish (202)
    mock_request.side_effect = [
        _response(201),
        _response(200, {"id": 9}),
        _response(202),
    ]

    result = ZenodoService().update_deposition(9, {"title": "t"})

    assert result == {"id": 9}
    assert mock_request.call_count == 3


def test_build_metadata_includes_version_when_provided():
    metadata = ZenodoService().build_metadata(_dataset(), version="3")

    assert metadata["version"] == "3"


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_create_new_version_draft_returns_new_deposition_id(mock_request):
    mock_request.return_value = _response(
        201,
        {
            "links": {
                "latest_draft": "https://sandbox.zenodo.org/api/deposit/depositions/777"
            }
        },
    )

    assert ZenodoService().create_new_version_draft(111) == 777


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_create_new_version_draft_raises_without_latest_draft(mock_request):
    mock_request.return_value = _response(201, {"links": {}})

    with pytest.raises(Exception, match="latest_draft"):
        ZenodoService().create_new_version_draft(111)


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_delete_all_deposition_files_deletes_every_file(mock_request):
    mock_request.side_effect = [
        _response(200, [{"id": "a"}, {"id": "b"}]),
        _response(204),
        _response(204),
    ]

    ZenodoService().delete_all_deposition_files(5)

    assert mock_request.call_count == 3


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_file_already_gone_counts_as_deleted(mock_request):
    # A DELETE is sent again after a failed connection, and the first one
    # may have arrived.
    mock_request.side_effect = [
        _response(200, [{"id": "a"}]),
        _response(404, {"message": "not found"}),
    ]

    ZenodoService().delete_all_deposition_files(5)


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_file_that_cannot_be_deleted_stops_the_new_version(mock_request):
    # Logging it and going on published the new version with the previous
    # version's file next to the new one.
    mock_request.side_effect = [
        _response(200, [{"id": "a"}, {"id": "b"}]),
        _response(403, {"message": "forbidden"}),
    ]

    with pytest.raises(ZenodoAuthError):
        ZenodoService().delete_all_deposition_files(5)

    assert mock_request.call_count == 2


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_files_that_cannot_be_listed_stop_the_new_version(mock_request):
    mock_request.return_value = _response(404, {"message": "not found"})

    with pytest.raises(ZenodoError, match="list the files"):
        ZenodoService().delete_all_deposition_files(5)

    assert mock_request.call_count == 1


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_update_draft_metadata_raises_on_error(mock_request):
    mock_request.return_value = _response(400, {"error": "bad"})

    with pytest.raises(Exception):
        ZenodoService().update_draft_metadata(5, {"title": "x"})


# --- Concept DOI ---------------------------------------------------------


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_get_concept_doi_reads_the_conceptdoi_field(mock_request):
    mock_request.return_value = _response(
        200,
        {
            "id": 9,
            "doi": "10.5072/zenodo.9",
            "conceptdoi": "10.5072/zenodo.8",
            "conceptrecid": "8",
        },
    )

    assert ZenodoService().get_concept_doi(9) == "10.5072/zenodo.8"


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_get_concept_doi_falls_back_to_conceptrecid(mock_request):
    # Some depositions come back with the concept record id but no conceptdoi;
    # the concept DOI is then the version DOI with the concept record id.
    mock_request.return_value = _response(
        200, {"id": 9, "doi": "10.5072/zenodo.9", "conceptrecid": "8"}
    )

    assert ZenodoService().get_concept_doi(9) == "10.5072/zenodo.8"


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_get_concept_doi_is_none_when_zenodo_reports_neither(mock_request):
    mock_request.return_value = _response(200, {"id": 9, "doi": "10.5072/zenodo.9"})

    assert ZenodoService().get_concept_doi(9) is None


def test_extract_concept_doi_ignores_blank_values():
    assert (
        ZenodoService._extract_concept_doi(
            {"conceptdoi": "   ", "doi": "10.5072/zenodo.9"}
        )
        is None
    )


def test_extract_concept_doi_needs_a_parseable_version_doi_for_the_fallback():
    assert (
        ZenodoService._extract_concept_doi({"conceptrecid": "8", "doi": "not-a-doi"})
        is None
    )


def test_extract_concept_doi_drops_a_value_that_does_not_fit_the_column():
    # ds_meta_data.dataset_concept_doi is 120 characters. Returning a longer
    # value would blow up the UPDATE that runs after the version DOI has
    # already been minted and committed.
    oversized = "10.5072/zenodo." + "9" * 120

    assert (
        ZenodoService._extract_concept_doi(
            {"conceptdoi": oversized, "doi": "10.5072/zenodo.9"}
        )
        is None
    )
    assert ZenodoService._extract_concept_doi(
        {"conceptdoi": "10.5072/zenodo.8", "doi": "10.5072/zenodo.9"}
    ) == ("10.5072/zenodo.8")


# --- API provenance -------------------------------------------------------


def _site(name):
    """An app context whose SITE_NAME is ``name``, as the theme sets it,
    with the settings of the test's app."""
    app = Flask(__name__)
    app.config.update(current_app.config)
    app.config["SITE_NAME"] = name
    return app.app_context()


def test_build_metadata_records_the_publishing_account_when_it_came_from_the_api():
    # Author credit sent by an API client is a claim about somebody else, and a
    # Zenodo DOI is permanent, so the record has to say where the claim came
    # from. Only the account id travels: enough to trace it, without putting an
    # email address on a public page.
    dataset = _dataset(
        authors=[SimpleNamespace(name="Ada", affiliation=None, orcid=None)]
    )
    dataset.ds_meta_data.api_publisher_user_id = 42

    with _site("acmehub"):
        notes = ZenodoService().build_metadata(dataset)["notes"]

    assert "acmehub account 42" in notes
    assert "not verified by acmehub" in notes


def test_the_provenance_note_names_no_product_without_a_site_name():
    dataset = _dataset()
    dataset.ds_meta_data.api_publisher_user_id = 42

    notes = ZenodoService().build_metadata(dataset)["notes"]

    assert notes.startswith("Published through the hub's API by account 42.")
    assert "acmehub" not in notes


def test_an_anonymous_record_carries_no_provenance_note():
    # It names nobody, so it claims nothing about anybody, and the account
    # id on a public page would undo the anonymity.
    dataset = _dataset(
        authors=[SimpleNamespace(name="Ada", affiliation=None, orcid=None)]
    )
    dataset.ds_meta_data.api_publisher_user_id = 42

    with _site("acmehub"):
        metadata = ZenodoService().build_metadata(dataset, anonymous=True)

    assert "notes" not in metadata
    assert metadata["creators"] == [{"name": "Anonymous"}]


def test_an_anonymous_dataset_is_deposited_anonymously_whatever_the_caller_says():
    # The anonymity is the dataset's, not the request's (DS-3): a caller
    # that forgets anonymous=True names nobody, and leaves no account id.
    dataset = _dataset(
        authors=[SimpleNamespace(name="Ada", affiliation=None, orcid=None)]
    )
    dataset.ds_meta_data.api_publisher_user_id = 42
    dataset.is_anonymous = lambda: True

    with _site("acmehub"):
        metadata = ZenodoService().build_metadata(dataset, anonymous=False)

    assert metadata["creators"] == [{"name": "Anonymous"}]
    assert "notes" not in metadata


def test_the_flag_of_an_older_dataset_feature_counts_too():
    dataset = _dataset(
        authors=[SimpleNamespace(name="Ada", affiliation=None, orcid=None)]
    )
    dataset.ds_meta_data.dataset_anonymous = True

    metadata = ZenodoService().build_metadata(dataset)

    assert metadata["creators"] == [{"name": "Anonymous"}]


def test_build_metadata_adds_no_provenance_note_for_a_web_upload():
    dataset = _dataset()
    dataset.ds_meta_data.api_publisher_user_id = None

    assert "notes" not in ZenodoService().build_metadata(dataset)


# --- Credentials ----------------------------------------------------------


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_the_token_travels_in_a_bearer_header_and_never_in_the_url(mock_request):
    # A URL ends up in exception messages and proxy logs; with an
    # ?access_token= it carried a credential that edits every record.
    mock_request.return_value = _response(200, {"id": 9, "doi": "10.5072/zenodo.9"})

    ZenodoService().get_deposition(9)

    _, url = mock_request.call_args.args
    kwargs = mock_request.call_args.kwargs
    assert "secret-token" not in url
    assert "access_token" not in (kwargs.get("params") or {})
    assert kwargs["headers"]["Authorization"] == "Bearer secret-token"


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_the_upload_is_authenticated_without_a_json_content_type(
    mock_request, tmp_path
):
    zip_path = tmp_path / "dataset.zip"
    zip_path.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    mock_request.return_value = _response(201, {"id": 9})

    ZenodoService().upload_zip(_dataset(), 9, str(zip_path))

    headers = mock_request.call_args.kwargs["headers"]
    assert headers == {"Authorization": "Bearer secret-token"}


# --- Health ---------------------------------------------------------------


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_health_is_a_single_read(mock_request):
    mock_request.return_value = _response(200, [])

    assert ZenodoService().health() is True

    method, url = mock_request.call_args.args
    assert method == "GET"
    assert url.endswith("/api/deposit/depositions")
    assert mock_request.call_args.kwargs["params"] == {"size": 1}


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_health_is_false_when_zenodo_refuses_the_token(mock_request):
    mock_request.return_value = _response(401, {"message": "bad token"})

    assert ZenodoService().health() is False


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_health_is_false_on_a_network_error(mock_request):
    mock_request.side_effect = requests.ConnectionError("boom")

    assert ZenodoService().health() is False


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_health_asks_nothing_without_a_token(mock_request, zenodo_settings):
    zenodo_settings["ZENODO_ACCESS_TOKEN"] = ""

    assert ZenodoService().is_configured() is False
    assert ZenodoService().health() is False
    mock_request.assert_not_called()


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_health_reuses_its_answer(mock_request):
    # Every instance shares it: the service locator builds a new one on each
    # access, and the retry dialog asks every time it opens.
    mock_request.return_value = _response(200, [])

    assert ZenodoService().health() is True
    assert ZenodoService().health() is True

    assert mock_request.call_count == 1


# --- Timeouts -------------------------------------------------------------


def _zip(tmp_path):
    zip_path = tmp_path / "dataset.zip"
    zip_path.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
    return str(zip_path)


@pytest.mark.parametrize(
    "call",
    [
        lambda service: service.create_new_deposition(_dataset()),
        lambda service: service.get_deposition(9),
        lambda service: service.publish_deposition(9),
        lambda service: service.update_draft_metadata(9, {"title": "t"}),
        lambda service: service.create_new_version_draft(9),
        lambda service: service.delete_all_deposition_files(9),
        lambda service: service.health(),
    ],
)
@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_every_call_has_a_timeout(mock_request, call):
    # Without one a Zenodo that accepts the connection and never answers
    # holds the worker until gunicorn kills it, in the middle of a publish.
    mock_request.side_effect = requests.ConnectionError("down")

    try:
        call(ZenodoService())
    except ZenodoUnavailableError:
        pass  # health() answers False instead

    assert mock_request.call_args_list
    for sent in mock_request.call_args_list:
        assert sent.kwargs["timeout"] == (5, 30)


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_the_upload_has_its_own_timeout(mock_request, tmp_path):
    mock_request.return_value = _response(201, {"id": 9})

    ZenodoService().upload_zip(_dataset(), 9, _zip(tmp_path))

    assert mock_request.call_args.kwargs["timeout"] == (5, 90)


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_the_timeouts_are_configurable(mock_request, zenodo_settings, tmp_path):
    zenodo_settings["ZENODO_CONNECT_TIMEOUT"] = 2.0
    zenodo_settings["ZENODO_READ_TIMEOUT"] = 7.5
    zenodo_settings["ZENODO_UPLOAD_TIMEOUT"] = 300.0
    mock_request.return_value = _response(201, {"id": 9})
    service = ZenodoService()

    service.upload_zip(_dataset(), 9, _zip(tmp_path))
    assert mock_request.call_args.kwargs["timeout"] == (2, 300)

    mock_request.return_value = _response(200, {"id": 9})
    service.get_deposition(9)
    assert mock_request.call_args.kwargs["timeout"] == (2, 7.5)


def test_the_default_timeouts(zenodo_settings):
    service = ZenodoService()

    assert service.timeout == (5, 30)
    assert service.max_retries == 2


@pytest.mark.parametrize(
    "key, value",
    [
        ("ZENODO_READ_TIMEOUT", "never"),
        ("ZENODO_CONNECT_TIMEOUT", "0"),
        ("ZENODO_MAX_RETRIES", "-1"),
    ],
)
def test_a_timeout_that_is_not_a_number_of_seconds_stops_the_start(
    monkeypatch, zenodo_app, key, value
):
    """It used to keep the default with a line in the log; the start now
    names the key instead."""
    monkeypatch.setenv(key, value)

    with pytest.raises(ParamError, match=key):
        zenodo_app()


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_timeout_is_a_typed_unavailable_error(mock_request):
    mock_request.side_effect = requests.ReadTimeout("slow")

    with pytest.raises(ZenodoTimeoutError) as raised:
        ZenodoService().get_deposition(9)

    # dataset already treats "unavailable" as "saved here, sync later".
    assert isinstance(raised.value, ZenodoUnavailableError)
    assert raised.value.http_status == 503
    assert "in time" in raised.value.user_message


# --- Retries --------------------------------------------------------------


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_read_that_timed_out_is_not_sent_again(mock_request):
    # It already waited as long as the hub will; a second wait would hold
    # the user's request past the worker timeout.
    mock_request.side_effect = requests.ReadTimeout("slow")

    with pytest.raises(ZenodoTimeoutError):
        ZenodoService().get_deposition(9)

    assert mock_request.call_count == 1


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_read_is_sent_again_when_the_connection_failed(mock_request, pauses):
    mock_request.side_effect = [
        requests.ConnectionError("refused"),
        requests.ConnectTimeout("no route"),
        _response(200, {"id": 9, "doi": "10.5072/zenodo.9"}),
    ]

    assert ZenodoService().get_doi(9) == "10.5072/zenodo.9"
    assert mock_request.call_count == 3
    assert pauses == [1.0, 2.0]


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_retries_are_bounded(mock_request, pauses):
    mock_request.side_effect = requests.ConnectionError("refused")

    with pytest.raises(ZenodoUnavailableError):
        ZenodoService().get_deposition(9)

    assert mock_request.call_count == 3  # the call and ZENODO_MAX_RETRIES = 2


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_the_number_of_retries_is_configurable(mock_request, zenodo_settings):
    zenodo_settings["ZENODO_MAX_RETRIES"] = 0
    mock_request.side_effect = requests.ConnectionError("refused")

    with pytest.raises(ZenodoUnavailableError):
        ZenodoService().get_deposition(9)

    assert mock_request.call_count == 1


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_gateway_error_is_retried_for_a_read(mock_request):
    mock_request.side_effect = [
        _response(503, {"message": "down"}),
        _response(200, {"id": 9}),
    ]

    assert ZenodoService().get_deposition(9) == {"id": 9}


@pytest.mark.parametrize(
    "call",
    [
        lambda service: service.create_new_deposition(_dataset()),
        lambda service: service.publish_deposition(9),
        lambda service: service.create_new_version_draft(9),
    ],
)
@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_post_is_never_sent_twice(mock_request, call):
    # A second create is a second deposition, a second publish may be a
    # second DOI: whoever called decides, after looking at what happened.
    mock_request.return_value = _response(503, {"message": "down"})

    with pytest.raises(ZenodoUnavailableError):
        call(ZenodoService())

    assert mock_request.call_count == 1


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_short_retry_after_is_obeyed(mock_request, pauses):
    limited = _response(429, {"message": "slow down"})
    limited.headers = {"Retry-After": "3"}
    mock_request.side_effect = [limited, _response(200, {"id": 9})]

    assert ZenodoService().get_deposition(9) == {"id": 9}
    assert pauses == [3.0]


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_long_retry_after_is_handed_back_instead_of_waited(mock_request, pauses):
    limited = _response(429, {"message": "slow down"})
    limited.headers = {"Retry-After": "120"}
    mock_request.return_value = limited

    with pytest.raises(ZenodoRateLimitedError) as raised:
        ZenodoService().get_deposition(9)

    assert raised.value.retry_after == 120
    assert raised.value.http_status == 503
    assert pauses == []
    assert mock_request.call_count == 1


# --- Typed errors ---------------------------------------------------------


@pytest.mark.parametrize("status", [401, 403])
@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_refused_token_is_a_configuration_error(mock_request, status):
    mock_request.return_value = _response(status, {"message": "bad token"})

    with pytest.raises(ZenodoAuthError) as raised:
        ZenodoService().get_deposition(9)

    assert isinstance(raised.value, ZenodoConfigurationError)
    assert raised.value.status_code == status
    assert raised.value.http_status == 502
    # The user cannot fix it, and the message does not pretend otherwise.
    assert "administrators" in raised.value.user_message


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_validation_error_names_the_fields(mock_request):
    mock_request.return_value = _response(
        400,
        {
            "status": 400,
            "message": "Validation error.",
            "errors": [
                {"field": "metadata.creators", "messages": ["Missing data."]},
                {"field": "metadata.title", "message": "Too short."},
            ],
        },
    )

    with pytest.raises(ZenodoValidationError) as raised:
        ZenodoService().create_new_deposition(_dataset())

    error = raised.value
    assert error.http_status == 422
    assert error.user_message == (
        "Zenodo did not accept the metadata: creators: Missing data.; title: Too short."
    )
    # The full answer stays in the message for the log.
    assert "Status code: 400" in str(error)


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_an_unexpected_answer_is_still_a_zenodo_error(mock_request):
    mock_request.return_value = _response(404, {"message": "not found"})

    with pytest.raises(ZenodoError) as raised:
        ZenodoService().get_deposition(9)

    assert type(raised.value) is ZenodoError
    assert raised.value.status_code == 404


def _not_json():
    raise requests.JSONDecodeError("Expecting value", "<html>", 0)


@pytest.mark.parametrize(
    "call, status",
    [
        (lambda service: service.create_new_deposition(_dataset()), 201),
        (lambda service: service.get_deposition(9), 200),
        (lambda service: service.create_new_version_draft(9), 201),
        (lambda service: service.delete_all_deposition_files(9), 200),
    ],
)
@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_an_answer_that_is_not_json_is_a_zenodo_error(mock_request, call, status):
    # A proxy's page served with the expected status: the caller catches
    # ZenodoError, not the ValueError of a JSON parser.
    mock_request.return_value = SimpleNamespace(
        status_code=status, json=_not_json, text="<html>"
    )

    with pytest.raises(ZenodoError, match="not JSON") as raised:
        call(ZenodoService())

    assert raised.value.status_code == status


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_publish_that_was_accepted_does_not_fail_on_its_answer(mock_request):
    # The DOI is minted once Zenodo says 202. Failing on the body would make
    # the caller undo a record that is already published.
    mock_request.return_value = SimpleNamespace(
        status_code=202, json=_not_json, text="<html>"
    )

    assert ZenodoService().publish_deposition(9) is None


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_latest_draft_without_a_deposition_id_is_a_zenodo_error(mock_request):
    mock_request.return_value = _response(
        201, {"links": {"latest_draft": "https://sandbox.zenodo.org/api/x/draft"}}
    )

    with pytest.raises(ZenodoError, match="without a deposition id"):
        ZenodoService().create_new_version_draft(111)


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_nothing_is_sent_without_a_token(mock_request, zenodo_settings):
    zenodo_settings["ZENODO_ACCESS_TOKEN"] = ""

    with pytest.raises(ZenodoConfigurationError):
        ZenodoService().create_new_deposition(_dataset())

    mock_request.assert_not_called()


def test_the_errors_are_reachable_through_the_service():
    # dataset gets the service from the locator and must not import this
    # feature to catch what it raises.
    assert ZenodoService.Error is ZenodoError
    assert ZenodoService.UnavailableError is ZenodoUnavailableError
    assert ZenodoService.TimeoutError is ZenodoTimeoutError
    assert ZenodoService.RateLimitedError is ZenodoRateLimitedError
    assert ZenodoService.ConfigurationError is ZenodoConfigurationError
    assert ZenodoService.AuthError is ZenodoAuthError
    assert ZenodoService.ValidationError is ZenodoValidationError


# --- The sandbox, and production Zenodo only when allowed ------------------


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_outside_production_the_sandbox_is_the_default(mock_request):
    mock_request.return_value = _response(200, {"id": 9})

    ZenodoService().get_deposition(9)

    assert mock_request.call_args.args[1].startswith("https://sandbox.zenodo.org/")


@pytest.mark.parametrize(
    "url",
    [
        "https://zenodo.org/api/deposit/depositions",
        "https://www.zenodo.org/api/deposit/depositions",
        "https://ZENODO.org/api/deposit/depositions/",
    ],
)
@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_outside_production_the_production_api_is_refused(
    mock_request, zenodo_settings, url
):
    # A test run once minted three permanent DOIs on production Zenodo.
    # Pointing a laptop, a CI job or a staging server at it has to be a
    # decision, not a URL copied from a production .env.
    zenodo_settings["ZENODO_API_URL"] = url
    service = ZenodoService()

    with pytest.raises(ZenodoConfigurationError, match="ZENODO_ALLOW_PRODUCTION"):
        service.create_new_deposition(_dataset())

    assert service.is_configured() is False
    assert service.health() is False
    mock_request.assert_not_called()


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_the_production_api_can_be_allowed_outside_production(
    mock_request, zenodo_settings
):
    zenodo_settings["ZENODO_API_URL"] = "https://zenodo.org/api/deposit/depositions"
    zenodo_settings["ZENODO_ALLOW_PRODUCTION"] = True
    mock_request.return_value = _response(200, {"id": 9})

    assert ZenodoService().get_deposition(9) == {"id": 9}


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_in_production_the_production_api_still_needs_permission(
    mock_request, monkeypatch
):
    # product:build writes SPLENT_ENV=prod into every deploy, a staging
    # server's included, so the profile alone cannot say this hub publishes
    # the real records.
    monkeypatch.setenv("SPLENT_ENV", "prod")
    service = ZenodoService()

    with pytest.raises(ZenodoConfigurationError, match="ZENODO_ALLOW_PRODUCTION"):
        service.get_deposition(9)

    assert service.is_configured() is False
    mock_request.assert_not_called()


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_in_production_the_allowed_default_is_production_zenodo(
    mock_request, monkeypatch, zenodo_settings
):
    monkeypatch.setenv("SPLENT_ENV", "prod")
    zenodo_settings["ZENODO_ALLOW_PRODUCTION"] = True
    mock_request.return_value = _response(200, {"id": 9})

    assert ZenodoService().get_deposition(9) == {"id": 9}
    assert mock_request.call_args.args[1].startswith("https://zenodo.org/")


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_in_production_the_sandbox_needs_no_permission(
    mock_request, monkeypatch, zenodo_settings
):
    # What a staging server built as production does instead.
    monkeypatch.setenv("SPLENT_ENV", "prod")
    zenodo_settings["ZENODO_API_URL"] = (
        "https://sandbox.zenodo.org/api/deposit/depositions"
    )
    mock_request.return_value = _response(200, {"id": 9})

    assert ZenodoService().get_deposition(9) == {"id": 9}
    assert mock_request.call_args.args[1].startswith("https://sandbox.zenodo.org/")


def test_the_placeholder_token_is_no_token(monkeypatch, zenodo_app):
    # [tool.splent.config] says <SET> so a deploy asks for it; in a
    # development .env the placeholder is all there is.
    monkeypatch.setenv("ZENODO_ACCESS_TOKEN", "<SET>")

    with zenodo_app().app_context():
        assert ZenodoService().is_configured() is False


# ── A ZENODO_API_URL that is not the deposition API ──────────────────────────
# A hub published nothing for twelve days with https://zenodo.org/api: every
# POST got a 404, users read "Zenodo could not complete the request" and the
# log said nothing.


@pytest.mark.parametrize(
    "written",
    [
        "https://sandbox.zenodo.org/api",
        "https://sandbox.zenodo.org/api/",
        "https://sandbox.zenodo.org",
        " https://sandbox.zenodo.org/api/deposit/depositions/ ",
    ],
)
def test_a_short_api_url_is_read_as_the_deposition_api(zenodo_settings, written):
    zenodo_settings["ZENODO_API_URL"] = written

    assert ZenodoService().get_zenodo_url() == (
        "https://sandbox.zenodo.org/api/deposit/depositions"
    )


def test_any_other_path_is_taken_as_written(zenodo_settings):
    # A proxy or an InvenioRDM instance may serve the API elsewhere.
    zenodo_settings["ZENODO_API_URL"] = "https://proxy.example.org/zenodo/deposit"

    assert ZenodoService().get_zenodo_url() == (
        "https://proxy.example.org/zenodo/deposit"
    )


@pytest.mark.parametrize("status", [404, 405])
@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_deposition_list_that_is_not_there_is_a_configuration_error(
    mock_request, zenodo_settings, caplog, status
):
    zenodo_settings["ZENODO_API_URL"] = "https://sandbox.zenodo.org/api/records/deposit"
    mock_request.return_value = _response(status, None, text="<h1>Not Found</h1>")

    with pytest.raises(ZenodoConfigurationError) as raised:
        ZenodoService().create_deposition({"title": "t"})

    assert "ZENODO_API_URL is not a deposition API" in str(raised.value)
    assert raised.value.status_code == status
    assert "administrators" in raised.value.user_message
    logged = caplog.text
    assert "ZENODO_API_URL is not a deposition API" in logged
    assert "<h1>Not Found</h1>" in logged


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_refusal_is_logged_with_what_zenodo_answered(mock_request, caplog):
    answer = SimpleNamespace(
        status_code=400,
        json=lambda: {"message": "Validation error."},
        text='{"message":   "Validation error.",\n "errors": []}',
        reason="",
        url="https://sandbox.zenodo.org/api/deposit/depositions",
        request=SimpleNamespace(method="POST"),
    )
    mock_request.return_value = answer

    with pytest.raises(ZenodoValidationError):
        ZenodoService().create_deposition({"title": "t"})

    assert (
        "POST https://sandbox.zenodo.org/api/deposit/depositions answered 400: "
        '{"message": "Validation error.", "errors": []}'
    ) in caplog.text


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_long_answer_is_cut_in_the_log(mock_request, caplog):
    mock_request.return_value = _response(400, {}, text="x" * 2000)

    with pytest.raises(ZenodoValidationError):
        ZenodoService().create_deposition({"title": "t"})

    assert "x" * services.LOGGED_BODY_LIMIT + "..." in caplog.text
    assert "x" * (services.LOGGED_BODY_LIMIT + 1) not in caplog.text


@patch("splent_io.splent_feature_zenodo.services.requests.request")
def test_a_failed_health_check_says_why(mock_request, zenodo_settings, caplog):
    zenodo_settings["ZENODO_API_URL"] = "https://sandbox.zenodo.org/api/nowhere"
    mock_request.return_value = _response(404, None, text="Not Found")

    assert ZenodoService().health() is False
    assert "answered 404, so ZENODO_API_URL is not a deposition API" in caplog.text
