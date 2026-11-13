import logging
import os
import re
import time
from dataclasses import replace
from urllib.parse import urlsplit

import requests
from flask import current_app

from splent_framework.managers.config_manager import resolve_config_name

from splent_io.splent_feature_dataset.fair_metadata import (
    article_identifier,
    deposit_for,
    provenance_note,
)
from splent_io.splent_feature_dataset.models import DataSet
from splent_io.splent_feature_dataset.publication import (
    DOI,
    Creator,
    Deposit,
    ProviderAuthError,
    ProviderError,
    ProviderRateLimited,
    ProviderUnavailable,
    ProviderValidationError,
)

logger = logging.getLogger(__name__)


#: This feature's settings, which [tool.splent.config_schema] declares and
#: the framework resolves into app.config, typed.
SETTINGS = (
    "ZENODO_ACCESS_TOKEN",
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

# Mirrors the width of ds_meta_data.dataset_concept_doi.
CONCEPT_DOI_MAX_LENGTH = 120

PRODUCTION_API_URL = "https://zenodo.org/api/deposit/depositions"
SANDBOX_API_URL = "https://sandbox.zenodo.org/api/deposit/depositions"
PRODUCTION_HOSTS = frozenset({"zenodo.org", "www.zenodo.org"})

# What a template writes for a value only the deployment can give.
UNSET = "<SET>"
# Where the deposition API lives on a Zenodo (or InvenioRDM) host.
DEPOSITIONS_PATH = "/api/deposit/depositions"
# How much of an answer Zenodo gave goes into a log line.
LOGGED_BODY_LIMIT = 300

# The access rights a deposit can take without further fields: embargoed
# needs an embargo date and restricted access conditions, which nothing here
# sends.
ACCESS_RIGHTS = frozenset({"open", "closed"})

# A DOI, bare or inside an address such as https://doi.org/10.1234/abcd.
DOI_PATTERN = re.compile(r"10\.\d{4,9}/[^\s\"<>]*[^\s\"<>.,;:)]")

# How long a health answer is reused. Long enough that a page polling it
# costs Zenodo one request a minute per worker, short enough that a user who
# waits for Zenodo to come back is not told it is down for long after.
HEALTH_TTL_SECONDS = 60

# The only calls sent again after a failure: repeating them changes nothing
# the first attempt did not. A POST could create a second deposition, upload
# a file twice or publish twice, so it is never repeated.
RETRIED_METHODS = frozenset({"GET", "PUT", "DELETE"})
# Answers that mean "try again": rate limited, or a gateway in front of
# Zenodo that could not reach it.
RETRIED_STATUSES = frozenset({429, 502, 503, 504})
# The first pause between attempts, doubled after each one.
RETRY_BACKOFF_SECONDS = 1.0
# A Retry-After longer than this is not waited for inside a request that a
# user is waiting on: the error carries it instead.
RETRY_AFTER_LIMIT_SECONDS = 10
# What the deposition list answers when ZENODO_API_URL is not one.
WRONG_ENDPOINT_STATUSES = frozenset({404, 405})


class ZenodoError(ProviderError):
    """Something Zenodo did not do. Every error this client raises is one.

    ``str()`` is the detail for the log, Zenodo's own answer included when
    there was one. ``user_message`` is what a page or an API response can
    show, and ``http_status`` the status a route of the hub answers with:
    the caller translates, this client knows nothing about the request that
    led to it.

    Each one is also the ProviderError of its kind (dataset's
    publication.py, PB-4), so the dataset feature, which publishes through
    any provider, catches them without knowing this one.
    """

    user_message = "Zenodo could not complete the request."
    http_status = 502

    def __init__(
        self, message=None, *, status_code=None, details=None, user_message=None
    ):
        super().__init__(message or self.user_message, user_message=user_message)
        # What Zenodo answered, or None when it did not answer at all.
        self.status_code = status_code
        # Zenodo's error body, or what went wrong on the way to it.
        self.details = details


class ZenodoUnavailableError(ZenodoError, ProviderUnavailable):
    """Zenodo did not answer, or failed on its side (5xx). Worth trying later."""

    user_message = "Zenodo is currently unavailable."
    http_status = 503


class ZenodoTimeoutError(ZenodoUnavailableError):
    """Zenodo took longer than the configured timeouts to connect or answer."""

    user_message = "Zenodo did not answer in time. Please try again later."


class ZenodoRateLimitedError(ZenodoUnavailableError, ProviderRateLimited):
    """Zenodo answered 429: the hub sent too many requests."""

    user_message = (
        "Zenodo is receiving too many requests from this hub. "
        "Please try again in a few minutes."
    )

    def __init__(self, message=None, *, retry_after=None, **kwargs):
        super().__init__(message, **kwargs)
        # The seconds Zenodo asked to wait, when it said.
        self.retry_after = retry_after


class ZenodoConfigurationError(ZenodoError, ProviderAuthError):
    """The hub's Zenodo setup is wrong, and only an operator can fix it."""

    user_message = (
        "Publishing to Zenodo is not set up correctly on this hub. "
        "Please tell its administrators."
    )
    http_status = 502


class ZenodoAuthError(ZenodoConfigurationError):
    """Zenodo refused the hub's token (401 or 403): wrong, revoked, or
    without the deposit:write and deposit:actions scopes."""


class ZenodoValidationError(ZenodoError, ProviderValidationError):
    """Zenodo refused what was sent (400 or 422), usually the metadata.

    ``user_message`` lists the fields Zenodo complained about, so the person
    who filled them can fix them.
    """

    user_message = "Zenodo did not accept the metadata."
    http_status = 422

    def __init__(self, message=None, **kwargs):
        super().__init__(message, **kwargs)
        problems = _field_problems(self.details)
        if problems and "user_message" not in kwargs:
            self.user_message = f"Zenodo did not accept the metadata: {problems}"


def _field_problems(details, limit: int = 3) -> str:
    """Zenodo's complaints about fields, short enough for a message."""
    if not isinstance(details, dict):
        return ""
    problems = []
    for error in details.get("errors") or []:
        if not isinstance(error, dict):
            continue
        messages = error.get("messages") or error.get("message") or ""
        if isinstance(messages, list):
            messages = " ".join(str(item) for item in messages)
        field = str(error.get("field") or "").removeprefix("metadata.")
        problems.append(f"{field}: {messages}" if field else str(messages))
    if not problems and isinstance(details.get("message"), str):
        problems.append(details["message"])
    return "; ".join(problems[:limit])[:300]


def _retry_after(response) -> float | None:
    """The seconds a Retry-After header asks for, when it gives a number."""
    headers = getattr(response, "headers", None) or {}
    try:
        return max(float(headers.get("Retry-After")), 0)
    except (TypeError, ValueError):
        return None


def deposition_api_url(url: str) -> str:
    """``url`` as the deposition API: without a trailing slash, and with
    /api/deposit/depositions added when it stops at the host or at /api.

    ZENODO_API_URL is the endpoint the client POSTs new depositions to. A
    deployment that wrote https://zenodo.org/api instead got a 404 for every
    publication, reported to users only as "Zenodo could not complete the
    request" for twelve days. Any other path is taken as written: a proxy or
    an InvenioRDM instance may serve the API somewhere else.
    """
    url = (url or "").strip().rstrip("/")
    if not url:
        return url
    path = urlsplit(url).path.rstrip("/")
    if path in ("", "/api"):
        return url.removesuffix(path) + DEPOSITIONS_PATH
    return url


def _body_summary(response, limit: int = LOGGED_BODY_LIMIT) -> str:
    """What Zenodo answered, on one line and short enough for a log."""
    text = " ".join(str(getattr(response, "text", "") or "").split())
    return text if len(text) <= limit else text[:limit] + "..."


def _pause(seconds: float) -> None:
    time.sleep(seconds)


def _relation(relation: str) -> str:
    """A DataCite relation type as Zenodo writes it: IsSupplementTo is
    isSupplementTo."""
    return relation[:1].lower() + relation[1:]


class ZenodoService:
    """Client for the Zenodo deposition API. Owns no relational entity, so it is
    a plain service: any hub can deposit records, regardless of the stored model.

    Every call has a timeout, and every failure is a ZenodoError subclass.
    """

    # So callers that reach it through the service locator (the dataset
    # feature) can catch them without importing this feature.
    Error = ZenodoError
    UnavailableError = ZenodoUnavailableError
    TimeoutError = ZenodoTimeoutError
    RateLimitedError = ZenodoRateLimitedError
    ConfigurationError = ZenodoConfigurationError
    AuthError = ZenodoAuthError
    ValidationError = ZenodoValidationError

    # Answers of health(), shared by every instance of the process: the
    # service locator builds a new one on each access.
    _health_cache: dict = {}

    def __init__(self):
        self.settings = self._settings()
        self.ZENODO_ACCESS_TOKEN = self.get_zenodo_access_token()
        self.ZENODO_API_URL = self.get_zenodo_url()
        # The token travels in a header, never in the query string: a URL
        # ends up in exception messages, tracebacks and proxy logs, and with
        # it a credential that can edit every record of the hub's account.
        self.auth_headers = {"Authorization": f"Bearer {self.ZENODO_ACCESS_TOKEN}"}
        self.headers = {"Content-Type": "application/json", **self.auth_headers}
        connect = self.settings["ZENODO_CONNECT_TIMEOUT"]
        self.timeout = (connect, self.settings["ZENODO_READ_TIMEOUT"])
        self.upload_timeout = (connect, self.settings["ZENODO_UPLOAD_TIMEOUT"])
        self.max_retries = self.settings["ZENODO_MAX_RETRIES"]

    @staticmethod
    def _settings() -> dict:
        """This feature's settings, as the framework resolved them into
        app.config: the default, the product's value, then the deployment's."""
        config = current_app.config
        return {key: config[key] for key in SETTINGS}

    def get_zenodo_url(self):
        """The deposition API: ZENODO_API_URL, else Zenodo in production and
        its sandbox anywhere else (SPLENT_ENV, then FLASK_ENV, as the
        framework reads them). Production Zenodo is still refused without
        ZENODO_ALLOW_PRODUCTION (see _refusal)."""
        explicit = deposition_api_url(self.settings["ZENODO_API_URL"])
        if explicit:
            if explicit != self.settings["ZENODO_API_URL"]:
                logger.info(
                    "[ZENODO] ZENODO_API_URL %r is read as %s",
                    self.settings["ZENODO_API_URL"],
                    explicit,
                )
            return explicit
        return PRODUCTION_API_URL if self._in_production() else SANDBOX_API_URL

    def get_zenodo_access_token(self):
        token = self.settings["ZENODO_ACCESS_TOKEN"]
        return "" if token == UNSET else token

    @staticmethod
    def _in_production() -> bool:
        return resolve_config_name() == "production"

    def _refusal(self) -> str | None:
        """Why nothing may be sent to Zenodo, or None when nothing stops it.

        The production API is refused unless ZENODO_ALLOW_PRODUCTION says
        otherwise, in production too. A DOI minted there is permanent, and a
        test run once minted three. The profile cannot tell the hub that
        publishes the real records from a staging server: product:build
        writes SPLENT_ENV=prod into every deploy it makes. So the deployment
        that publishes real DOIs says so, and a laptop, a CI job or a staging
        server never reaches production Zenodo through a default or a URL
        alone.
        """
        if not self.ZENODO_ACCESS_TOKEN:
            return "ZENODO_ACCESS_TOKEN is not set, so nothing is sent to Zenodo."
        host = (urlsplit(self.ZENODO_API_URL).hostname or "").lower()
        if host in PRODUCTION_HOSTS and not self.settings["ZENODO_ALLOW_PRODUCTION"]:
            where = "in production" if self._in_production() else "outside production"
            return (
                "ZENODO_ALLOW_PRODUCTION is not true, so production Zenodo "
                f"({self.ZENODO_API_URL}) is refused {where}: its DOIs are "
                "permanent. Set it to true on the deployment that publishes "
                "the hub's real records, or use the sandbox."
            )
        return None

    @staticmethod
    def _extract_error_payload(response):
        try:
            return response.json()
        except ValueError:
            return response.text

    @staticmethod
    def _answer(response, failure_message: str, *, required: bool = True):
        """The JSON body of an answer that had the expected status.

        A body that is not JSON, such as a proxy's page served with a 200,
        is a ZenodoError when the caller needs what it says: the id of a new
        deposition, the deposition it asked for. After a call whose effect is
        already done (an upload, an update, a publish) ``required`` is False
        and the answer is None instead, since failing there would make the
        caller undo what Zenodo has already published.
        """
        try:
            return response.json()
        except ValueError as exc:
            logger.warning(
                "[ZENODO] %s: status %s without a JSON body",
                failure_message,
                response.status_code,
            )
            if not required:
                return None
            raise ZenodoError(
                f"{failure_message}. Status code: {response.status_code}, "
                "but the answer is not JSON.",
                status_code=response.status_code,
                details=getattr(response, "text", None),
            ) from exc

    def _request(
        self, method: str, url: str, *, timeout=None, retry: bool = True, **kwargs
    ):
        """Send one call to Zenodo, bounded by the configured timeouts.

        A GET, PUT or DELETE that could not connect, or that Zenodo answered
        with 429, 502, 503 or 504, is sent again up to ZENODO_MAX_RETRIES
        times, waiting longer each time, unless ``retry`` is False. A read
        that timed out is not: it already waited as long as the hub will, and
        a user is still waiting on the request that made it.
        """
        refusal = self._refusal()
        if refusal:
            logger.error("[ZENODO] %s", refusal)
            raise ZenodoConfigurationError(refusal)
        repeatable = retry and method in RETRIED_METHODS
        attempts = 1 + (self.max_retries if repeatable else 0)
        for attempt in range(attempts):
            last = attempt + 1 == attempts
            try:
                response = requests.request(
                    method, url, timeout=timeout or self.timeout, **kwargs
                )
            except requests.RequestException as exc:
                error_class = (
                    ZenodoTimeoutError
                    if isinstance(exc, requests.Timeout)
                    else ZenodoUnavailableError
                )
                # Only a failed connection is worth another go. A read that
                # timed out (not a ConnectionError) already waited as long as
                # the hub will.
                if last or not isinstance(exc, requests.ConnectionError):
                    logger.warning("[ZENODO] %s %s failed: %s", method, url, exc)
                    raise error_class(details=f"{method} {url}: {exc}") from exc
                pause = RETRY_BACKOFF_SECONDS * 2**attempt
            else:
                pause = None if last else self._retry_pause(response, attempt)
                if pause is None:
                    return response
            logger.warning(
                "[ZENODO] %s %s failed (attempt %s of %s), retrying in %s s",
                method,
                url,
                attempt + 1,
                attempts,
                pause,
            )
            _pause(pause)

    @staticmethod
    def _retry_pause(response, attempt: int) -> float | None:
        """How long to wait before sending again, or None to stop here."""
        if response.status_code not in RETRIED_STATUSES:
            return None
        retry_after = _retry_after(response)
        if retry_after is None:
            return RETRY_BACKOFF_SECONDS * 2**attempt
        return retry_after if retry_after <= RETRY_AFTER_LIMIT_SECONDS else None

    def _raise_for_zenodo_response(
        self,
        response,
        *,
        expected_status: int | tuple,
        failure_message: str,
    ) -> None:
        """Raise the ZenodoError subclass that says what went wrong, unless
        Zenodo answered with ``expected_status`` (one status or several)."""
        expected = (
            expected_status
            if isinstance(expected_status, tuple)
            else (expected_status,)
        )
        status = response.status_code
        if status in expected:
            return

        logger.warning(
            "[ZENODO] %s: %s %s answered %s: %s",
            failure_message,
            getattr(getattr(response, "request", None), "method", "") or "-",
            getattr(response, "url", "") or "-",
            status,
            _body_summary(response) or "(empty body)",
        )
        error_payload = self._extract_error_payload(response)
        if status == 429:
            raise ZenodoRateLimitedError(
                status_code=status,
                details=error_payload,
                retry_after=_retry_after(response),
            )
        if status >= 500:
            raise ZenodoUnavailableError(status_code=status, details=error_payload)

        message = (
            f"{failure_message}. Status code: {status}. Error details: {error_payload}"
        )
        error_class = ZenodoError
        if status in (401, 403):
            error_class = ZenodoAuthError
        elif status in (400, 422):
            error_class = ZenodoValidationError
        raise error_class(message, status_code=status, details=error_payload)

    def _wrong_endpoint(self, status: int) -> str:
        """What a 404 or 405 from the deposition list means."""
        return (
            f"{self.ZENODO_API_URL} answered {status}, so ZENODO_API_URL "
            "is not a deposition API. It should end in /api/deposit/depositions, "
            f"as {PRODUCTION_API_URL} or {SANDBOX_API_URL} do."
        )

    def is_configured(self) -> bool:
        """Whether the hub may talk to Zenodo: it has a token, and an API it
        is allowed to use from here (see _refusal)."""
        return self._refusal() is None

    def health(self) -> bool:
        """Whether Zenodo answers and accepts the hub's token, read only.

        One GET of the deposition list, a page of one, so checking never
        writes to the account: uvlhub's check created and deleted a real
        deposition each time a user opened the retry dialog. The answer is
        reused for HEALTH_TTL_SECONDS.
        """
        if not self.is_configured():
            return False
        key = (self.ZENODO_API_URL, self.ZENODO_ACCESS_TOKEN)
        now = time.monotonic()
        cached = self._health_cache.get(key)
        if cached and now - cached[0] < HEALTH_TTL_SECONDS:
            return cached[1]
        try:
            # Not retried: a dialog is waiting on the answer, and the next
            # check comes soon enough.
            response = self._request(
                "GET",
                self.ZENODO_API_URL,
                params={"size": 1},
                headers=self.headers,
                retry=False,
            )
            status = response.status_code
            healthy = status == 200
            if status in WRONG_ENDPOINT_STATUSES:
                reason = self._wrong_endpoint(status)
            elif not healthy:
                reason = f"status {status}: {_body_summary(response) or '(empty body)'}"
        except ZenodoError as exc:
            healthy = False
            reason = str(exc)
        if not healthy:
            logger.warning(
                "[ZENODO] Health check failed for %s: %s", self.ZENODO_API_URL, reason
            )
        self._health_cache[key] = (now, healthy)
        return healthy

    def build_metadata(
        self, dataset: DataSet, anonymous: bool = False, version: str = None
    ) -> dict:
        """The deposition metadata Zenodo receives for ``dataset``: its
        Deposit, the record dataset builds from the same source as its FAIR
        metadata (fair_metadata.deposit_for, PB-6), in Zenodo's words
        (metadata_for).

        A dataset that is anonymous is deposited anonymously whatever the
        caller passes (DS-3): ``anonymous`` can make a record anonymous,
        never name the authors of one that is. ``version`` replaces the
        dataset's version number.
        """
        deposit = deposit_for(dataset)
        if anonymous and not deposit.anonymous:
            deposit = replace(
                deposit, creators=(Creator("Anonymous"),), anonymous=True, notes=None
            )
        if version is not None:
            deposit = replace(deposit, version=str(version))
        return self.metadata_for(deposit)

    def metadata_for(self, deposit: Deposit) -> dict:
        """What Zenodo is sent for ``deposit``.

        Nothing in it names a product: the keywords, the community and the
        access right a hub adds come from its configuration. The record is
        a dataset (upload_type), whatever the article it goes with is, and
        that article travels as a related identifier, by its DOI only: an
        address Zenodo cannot read would refuse the whole record.
        """
        access_right = str(self.settings["ZENODO_ACCESS_RIGHT"] or "").lower()
        if access_right not in ACCESS_RIGHTS:
            raise ZenodoConfigurationError(
                f"ZENODO_ACCESS_RIGHT is {access_right!r}; this client sends "
                f"{' or '.join(sorted(ACCESS_RIGHTS))}."
            )

        metadata = {
            "title": deposit.title,
            "upload_type": deposit.resource_type,
            "description": deposit.description,
            "creators": [
                {
                    "name": creator.name,
                    **(
                        {"affiliation": creator.affiliation}
                        if creator.affiliation
                        else {}
                    ),
                    **({"orcid": creator.orcid} if creator.orcid else {}),
                }
                for creator in deposit.creators
            ],
            "keywords": self.build_keywords(deposit.keywords),
            "access_right": access_right,
            "license": deposit.license,
        }

        related = [
            {"identifier": item.identifier, "relation": _relation(item.relation)}
            for item in deposit.related
            if item.scheme == DOI
        ]
        if related:
            metadata["related_identifiers"] = related

        community = str(self.settings["ZENODO_COMMUNITY"] or "").strip()
        if community:
            metadata["communities"] = [{"identifier": community}]

        if deposit.version:
            metadata["version"] = str(deposit.version)

        if deposit.notes:
            metadata["notes"] = deposit.notes

        return metadata

    def build_keywords(self, tags) -> list[str]:
        """The dataset's keywords (its tags, normalized as every record of
        it names them) and then ZENODO_KEYWORDS, each once.

        Trimmed, without blanks, and compared regardless of case, so a hub
        keyword the user already typed as a tag is not repeated. ``tags``
        is the comma separated column or the keywords of a Deposit.
        """
        if isinstance(tags, str) or tags is None:
            tags = (tags or "").split(",")
        extra = self.settings["ZENODO_KEYWORDS"]
        if isinstance(extra, str):
            extra = extra.split(",")
        keywords, seen = [], set()
        for keyword in [*tags, *(extra or [])]:
            keyword = " ".join(str(keyword).split())
            if keyword and keyword.casefold() not in seen:
                seen.add(keyword.casefold())
                keywords.append(keyword)
        return keywords

    @staticmethod
    def build_related_identifiers(meta) -> list[dict]:
        """The article the dataset supplements, by its DOI, as Zenodo is
        sent it (the IsSupplementTo of the dataset's DataCite metadata)."""
        article = article_identifier(meta)
        if not article or article[1] != DOI:
            return []
        return [{"identifier": article[0], "relation": "isSupplementTo"}]

    @staticmethod
    def build_api_provenance_note(dataset: DataSet) -> str | None:
        """Who published ``dataset`` through the API, as its record says it
        (dataset's fair_metadata.provenance_note)."""
        return provenance_note(dataset)

    def create_new_deposition(self, dataset: DataSet, anonymous: bool = False) -> dict:
        """
        Create a new deposition in Zenodo.

        Args:
            dataset (DataSet): The DataSet object containing the metadata of the deposition.
            anonymous (bool): Whether to anonymize the creators metadata.

        Returns:
            dict: The response in JSON format with the details of the created deposition.
        """

        logger.info(f"Dataset sending to Zenodo (anonymous: {anonymous})")
        return self.create_deposition(self.build_metadata(dataset, anonymous=anonymous))

    def create_deposition(self, metadata: dict) -> dict:
        """Create a draft deposition holding ``metadata``, and answer it as
        Zenodo returns it, with its id. Never sent twice (a POST).

        A 404 or a 405 here is not Zenodo failing: the address it was sent to
        is not a deposition API, and that is the deployment's to fix.
        """
        response = self._request(
            "POST",
            self.ZENODO_API_URL,
            json={"metadata": metadata},
            headers=self.headers,
        )
        if response.status_code in WRONG_ENDPOINT_STATUSES:
            message = self._wrong_endpoint(response.status_code)
            logger.error(
                "[ZENODO] Failed to create deposition: %s Zenodo said: %s",
                message,
                _body_summary(response) or "(empty body)",
            )
            raise ZenodoConfigurationError(
                message,
                status_code=response.status_code,
                details=self._extract_error_payload(response),
            )
        self._raise_for_zenodo_response(
            response,
            expected_status=201,
            failure_message="Failed to create deposition",
        )

        return self._answer(response, "Failed to create deposition")

    def upload_zip(
        self, dataset: DataSet | None, deposition_id: int, zip_path: str
    ) -> dict | None:
        """
        Upload the ZIP of a dataset's files to a Zenodo deposition, under
        its own name. ``dataset`` is not read: the ZIP is the dataset's.

        Returns the file as Zenodo describes it, or None when its answer
        cannot be read: the file is there all the same.
        """
        file_name = os.path.basename(zip_path)
        data = {"name": file_name}
        with open(zip_path, "rb") as file_obj:
            files = {"file": file_obj}
            upload_url = f"{self.ZENODO_API_URL}/{deposition_id}/files"
            response = self._request(
                "POST",
                upload_url,
                data=data,
                files=files,
                headers=self.auth_headers,
                timeout=self.upload_timeout,
            )

        self._raise_for_zenodo_response(
            response,
            expected_status=201,
            failure_message="Failed to upload the ZIP",
        )

        return self._answer(response, "Failed to upload the ZIP", required=False)

    def publish_deposition(self, deposition_id: int) -> dict | None:
        """
        Publish a deposition on Zenodo.

        Not retried: a publish that timed out may have minted the DOI, and
        the caller has to look before trying again (get_deposition).

        Args:
            deposition_id (int): The ID of the deposition to be published.

        Returns:
            dict | None: The published deposition as Zenodo returns it, with
            its DOI, or None when the answer cannot be read. The DOI is
            minted all the same, and get_doi asks for it.
        """
        publish_url = f"{self.ZENODO_API_URL}/{deposition_id}/actions/publish"
        logger.info(f"Publishing deposition {deposition_id} at {publish_url}")

        response = self._request(
            "POST",
            publish_url,
            headers=self.headers,
        )

        logger.info(f"Zenodo publish response code: {response.status_code}")

        self._raise_for_zenodo_response(
            response,
            expected_status=202,
            failure_message="Failed to publish deposition",
        )
        return self._answer(response, "Failed to publish deposition", required=False)

    def update_deposition(self, deposition_id: int, metadata: dict) -> dict | None:
        """
        Update a deposition in Zenodo.

        Args:
            deposition_id (int): The ID of the deposition in Zenodo.
            metadata (dict): The metadata to update the deposition with.

        Returns:
            dict | None: The response in JSON format with the details of the
            updated deposition, or None when it cannot be read.
        """

        # Step 1: Change the deposition to an editable draft
        edit_url = f"{self.ZENODO_API_URL}/{deposition_id}/actions/edit"
        logger.info(f"Zenodo edit URL: {edit_url}")
        edit_response = self._request(
            "POST",
            edit_url,
            headers=self.headers,
        )
        self._raise_for_zenodo_response(
            edit_response,
            expected_status=201,
            failure_message="Failed to change deposition to editable draft",
        )

        try:
            # Step 2: Update the deposition metadata
            data = {"metadata": metadata}
            update_url = f"{self.ZENODO_API_URL}/{deposition_id}"
            logger.info(f"Zenodo update URL: {update_url}")
            update_response = self._request(
                "PUT",
                update_url,
                json=data,
                headers=self.headers,
            )
            self._raise_for_zenodo_response(
                update_response,
                expected_status=200,
                failure_message="Failed to update deposition",
            )

            # Step 3: Re-publish deposition
            self.publish_deposition(deposition_id=deposition_id)
        except ZenodoError:
            # The record is left as it was published, not open for editing
            # with half of the change in it (PB-3).
            self._discard_quietly(deposition_id)
            raise

        return self._answer(
            update_response, "Failed to update deposition", required=False
        )

    def discard_deposition(self, deposition_id: int) -> None:
        """Drop the changes of a published deposition open for editing: it
        stays as it was published."""
        response = self._request(
            "POST",
            f"{self.ZENODO_API_URL}/{deposition_id}/actions/discard",
            headers=self.headers,
            retry=False,
        )
        self._raise_for_zenodo_response(
            response,
            expected_status=(200, 201),
            failure_message=f"Failed to discard the edit of deposition {deposition_id}",
        )

    def _discard_quietly(self, deposition_id) -> None:
        try:
            self.discard_deposition(deposition_id)
        except ZenodoError as exc:
            logger.error(
                "[ZENODO] Deposition %s stays open for editing: %s", deposition_id, exc
            )

    def delete_deposition(self, deposition_id: int) -> None:
        """Delete a deposition that was never published (PB-3). One already
        gone (404, 410) counts as deleted: a DELETE is sent again after a
        failed connection, and the first one may have arrived. Zenodo
        refuses to delete a published one."""
        response = self._request(
            "DELETE",
            f"{self.ZENODO_API_URL}/{deposition_id}",
            headers=self.auth_headers,
        )
        self._raise_for_zenodo_response(
            response,
            expected_status=(200, 201, 202, 204, 404, 410),
            failure_message=f"Failed to delete deposition {deposition_id}",
        )

    def record_url(self, deposition_id) -> str:
        """The page of the record on the Zenodo the hub uses (production or
        the sandbox), read off ZENODO_API_URL."""
        parts = urlsplit(self.ZENODO_API_URL)
        return f"{parts.scheme or 'https'}://{parts.netloc}/records/{deposition_id}"

    def get_deposition(self, deposition_id: int) -> dict:
        """
        Get a deposition from Zenodo.

        Args:
            deposition_id (int): The ID of the deposition in Zenodo.

        Returns:
            dict: The response in JSON format with the details of the deposition.
        """
        deposition_url = f"{self.ZENODO_API_URL}/{deposition_id}"
        response = self._request(
            "GET",
            deposition_url,
            headers=self.headers,
        )
        self._raise_for_zenodo_response(
            response,
            expected_status=200,
            failure_message="Failed to get deposition",
        )
        return self._answer(response, "Failed to get deposition")

    def get_doi(self, deposition_id: int) -> str:
        """
        Get the DOI of a deposition from Zenodo.

        Args:
            deposition_id (int): The ID of the deposition in Zenodo.

        Returns:
            str: The DOI of the deposition.
        """
        return self.get_deposition(deposition_id).get("doi")

    def get_concept_doi(self, deposition_id: int) -> str | None:
        """Get the concept DOI of a deposition from Zenodo.

        The concept DOI is the permanent identifier of the whole version
        lineage: it always resolves to the newest version, while the version
        DOI returned by ``get_doi`` pins one specific version.

        Zenodo exposes it as ``conceptdoi``; when only the numeric
        ``conceptrecid`` is present it is expanded with the same DOI prefix as
        the version DOI. Returns None when Zenodo reports neither, which is a
        tolerated state: the dataset keeps working without it.

        Args:
            deposition_id (int): The ID of the deposition in Zenodo.

        Returns:
            str | None: The concept DOI of the deposition, or None.
        """
        return self._extract_concept_doi(self.get_deposition(deposition_id))

    @staticmethod
    def _extract_concept_doi(deposition: dict) -> str | None:
        concept_doi = (deposition.get("conceptdoi") or "").strip()
        if concept_doi:
            return ZenodoService._fit_concept_doi(concept_doi)

        concept_recid = str(deposition.get("conceptrecid") or "").strip()
        version_doi = (deposition.get("doi") or "").strip()
        if concept_recid and "/" in version_doi:
            prefix, _, suffix = version_doi.partition("/")
            # Zenodo suffixes look like "zenodo.<recid>"; keep the same shape.
            namespace = suffix.rpartition(".")[0]
            if namespace:
                return ZenodoService._fit_concept_doi(
                    f"{prefix}/{namespace}.{concept_recid}"
                )
        return None

    @staticmethod
    def _fit_concept_doi(concept_doi: str) -> str | None:
        """Drop a concept DOI that cannot be stored.

        ``ds_meta_data.dataset_concept_doi`` is 120 characters. A longer value
        would blow up on INSERT after the version DOI is already committed, and
        the concept DOI is an optimisation, not a requirement, so an unusable
        one is discarded with a warning instead.
        """
        if len(concept_doi) > CONCEPT_DOI_MAX_LENGTH:
            logger.warning(
                "[ZENODO] Ignoring a concept DOI of %s characters (max %s): %s",
                len(concept_doi),
                CONCEPT_DOI_MAX_LENGTH,
                concept_doi[:60],
            )
            return None
        return concept_doi

    def create_new_version_draft(self, prev_deposition_id: int) -> int:
        """Create a new-version draft of a published deposition (newversion action).

        Zenodo copies the previous version's files into the draft and returns it
        under links.latest_draft. Returns the new draft deposition id.
        """
        url = f"{self.ZENODO_API_URL}/{prev_deposition_id}/actions/newversion"
        response = self._request(
            "POST",
            url,
            headers=self.headers,
        )
        self._raise_for_zenodo_response(
            response,
            expected_status=201,
            failure_message="Failed to create new version draft on Zenodo",
        )
        answer = self._answer(response, "Failed to create new version draft on Zenodo")
        links = answer.get("links") if isinstance(answer, dict) else None
        latest_draft_url = (links or {}).get("latest_draft")
        if not latest_draft_url:
            raise ZenodoError(
                "Zenodo did not return a latest_draft URL for the new version."
            )
        try:
            new_deposition_id = int(str(latest_draft_url).rstrip("/").split("/")[-1])
        except ValueError:
            raise ZenodoError(
                f"Zenodo returned a latest_draft URL without a deposition id: "
                f"{latest_draft_url}"
            ) from None
        logger.info(
            f"[ZENODO] New version draft {new_deposition_id} created from {prev_deposition_id}"
        )
        return new_deposition_id

    def delete_all_deposition_files(self, deposition_id: int) -> None:
        """Delete every file on a draft (clears the files copied from the previous version).

        Fails, with a ZenodoError, when the files cannot be listed or one of
        them cannot be deleted. uvlhub logged it and went on, and the draft
        was then published with the previous version's file next to the new
        one, under a DOI nobody can correct, or refused because the file name
        was taken. A file already gone (404) counts as deleted: a DELETE is
        sent again after a failed connection, and the first one may have
        arrived.
        """
        files_url = f"{self.ZENODO_API_URL}/{deposition_id}/files"
        failure = f"Failed to list the files of deposition {deposition_id}"
        response = self._request(
            "GET",
            files_url,
            headers=self.headers,
        )
        self._raise_for_zenodo_response(
            response, expected_status=200, failure_message=failure
        )
        entries = self._answer(response, failure)
        if not isinstance(entries, list):
            raise ZenodoError(f"{failure}: Zenodo did not answer with a list.")
        for entry in entries:
            file_id = entry.get("id") if isinstance(entry, dict) else None
            if not file_id:
                continue
            del_response = self._request(
                "DELETE",
                f"{files_url}/{file_id}",
                headers=self.auth_headers,
            )
            self._raise_for_zenodo_response(
                del_response,
                expected_status=(200, 204, 404),
                failure_message=(
                    f"Failed to delete file {file_id} of deposition {deposition_id}"
                ),
            )

    def update_draft_metadata(self, deposition_id: int, metadata: dict) -> None:
        """Set metadata on an editable draft (no edit/publish cycle needed)."""
        url = f"{self.ZENODO_API_URL}/{deposition_id}"
        response = self._request(
            "PUT",
            url,
            json={"metadata": metadata},
            headers=self.headers,
        )
        self._raise_for_zenodo_response(
            response,
            expected_status=200,
            failure_message="Failed to update metadata on new version draft",
        )
