from splent_framework.blueprints.base_blueprint import create_blueprint
from splent_framework.services.service_locator import register_service

from splent_io.splent_feature_dataset.publication import register_deposition_provider
from splent_io.splent_feature_zenodo.provider import ZenodoProvider
from splent_io.splent_feature_zenodo.services import ZenodoService

zenodo_bp = create_blueprint(__name__)


def init_feature(app):
    # The client of Zenodo's deposition API, and the provider the dataset
    # feature publishes through (dataset's publication.py), next to
    # local_publication. Without a provider datasets stay local drafts.
    register_service(app, "ZenodoService", ZenodoService)
    register_deposition_provider(app, ZenodoProvider)


def inject_context_vars(app):
    return {}
