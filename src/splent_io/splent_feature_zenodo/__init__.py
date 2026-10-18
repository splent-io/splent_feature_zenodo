from splent_framework.blueprints.base_blueprint import create_blueprint
from splent_framework.services.service_locator import register_service

from splent_io.splent_feature_zenodo.services import ZenodoService

zenodo_bp = create_blueprint(__name__)


def init_feature(app):
    # The dataset feature publishes through it when it is registered; without
    # this feature datasets stay local drafts.
    register_service(app, "ZenodoService", ZenodoService)


def inject_context_vars(app):
    return {}
