"""zenodo as a publication provider of the dataset feature (F5-2).

ZenodoProvider is the DepositionProvider dataset publishes through
(dataset's publication.py): it turns the neutral calls into the deposition
API's, through ZenodoService, the client, and Zenodo's answers into
Records. Every error it raises is a ZenodoError, which is also the
ProviderError of its kind (PB-4), so dataset never names this feature.

    create             POST /deposit/depositions
    new_version        POST .../actions/newversion, then the files the new
                       draft copied from the version before deleted, and
                       its metadata set
    upload             POST .../files, the ZIP of the deposit
    publish            POST .../actions/publish
    fetch_record       GET /deposit/depositions/<id>
    delete_unpublished DELETE /deposit/depositions/<id>
    discard            POST .../actions/discard
    update_metadata    edit, PUT, publish; discard when it fails half way

A record id is Zenodo's deposition id, as text.
"""

import logging

from flask import current_app, has_app_context
from splent_framework.services.service_locator import get_service_class

from splent_io.splent_feature_dataset.publication import (
    DOI,
    Deposit,
    DepositionProvider,
    DepositPackage,
    Record,
)
from splent_io.splent_feature_zenodo.services import ZenodoError, ZenodoService

logger = logging.getLogger(__name__)


class ZenodoProvider(DepositionProvider):
    """Publishes a dataset as a Zenodo record, with a DOI."""

    name = "zenodo"
    label = "Zenodo"
    pid_scheme = DOI

    def __init__(self):
        # The client the service locator has, so a refinement of
        # ZenodoService is the one that talks to Zenodo.
        client = ZenodoService
        if has_app_context():
            try:
                client = get_service_class(current_app, "ZenodoService")
            except KeyError:
                pass
        self.client = client()

    def is_configured(self) -> bool:
        return self.client.is_configured()

    def health(self) -> bool:
        return self.client.health()

    def create(self, deposit: Deposit) -> str:
        answer = self.client.create_deposition(self.client.metadata_for(deposit))
        deposition_id = (answer or {}).get("id")
        if not deposition_id:
            raise ZenodoError("Zenodo did not return a deposition id.")
        return str(deposition_id)

    def new_version(self, record_id: str, deposit: Deposit) -> str:
        """A draft of a new version of ``record_id``: Zenodo copies the
        version before into it, files included, so its files are deleted
        and its metadata set. A draft that cannot be made right is deleted
        again: nothing here has recorded it yet."""
        draft = self.client.create_new_version_draft(int(record_id))
        try:
            self.client.delete_all_deposition_files(draft)
            self.client.update_draft_metadata(draft, self.client.metadata_for(deposit))
        except ZenodoError:
            self._delete_quietly(draft)
            raise
        return str(draft)

    def upload(self, record_id: str, package: DepositPackage) -> None:
        self.client.upload_zip(None, int(record_id), package.path)

    def publish(self, record_id: str) -> Record:
        """Publish the draft. Zenodo's answer carries the DOI; when it
        cannot be read the record is published all the same, and the DOI
        is asked for (fetch_record) by the caller."""
        answer = self.client.publish_deposition(int(record_id))
        if isinstance(answer, dict) and answer.get("doi"):
            return self._record(record_id, answer, published=True)
        return Record(record_id=str(record_id), published=True, pid_scheme=DOI)

    def fetch_record(self, record_id: str) -> Record:
        return self._record(record_id, self.client.get_deposition(int(record_id)))

    def delete_unpublished(self, record_id: str) -> None:
        self.client.delete_deposition(int(record_id))

    def discard(self, record_id: str) -> None:
        self.client.discard_deposition(int(record_id))

    def update_metadata(self, record_id: str, deposit: Deposit) -> None:
        self.client.update_deposition(int(record_id), self.client.metadata_for(deposit))

    def record_url(self, record_id: str) -> str | None:
        return self.client.record_url(record_id)

    def deposition_id(self, record_id: str) -> int | None:
        return int(record_id) if str(record_id).isdigit() else None

    @staticmethod
    def _record(record_id, answer: dict, published=None) -> Record:
        """A deposition as Zenodo describes it, as a Record: published once
        it was submitted, with its DOI and concept DOI then."""
        answer = answer if isinstance(answer, dict) else {}
        if published is None:
            published = answer.get("submitted") is True or answer.get("state") == "done"
        return Record(
            record_id=str(record_id),
            published=bool(published),
            pid=(answer.get("doi") or None) if published else None,
            pid_scheme=DOI,
            concept_pid=(
                ZenodoService._extract_concept_doi(answer) if published else None
            ),
        )

    def _delete_quietly(self, deposition_id) -> None:
        try:
            self.client.delete_deposition(deposition_id)
        except ZenodoError as exc:
            logger.error(
                "[ZENODO] Could not delete the draft %s of a new version: %s",
                deposition_id,
                exc,
            )
