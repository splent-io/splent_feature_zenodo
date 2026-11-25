from flask import current_app, jsonify

from splent_framework.services.service_locator import get_service_class
from splent_io.splent_feature_auth.decorators import login_required

from splent_io.splent_feature_zenodo import zenodo_bp


@zenodo_bp.route("/zenodo/test", methods=["GET"])
@login_required
def zenodo_test():
    """Whether Zenodo can be reached right now, for the retry dialog of
    "My datasets". Read only and cached (ZenodoService.health), so any
    signed-in user may ask: an earlier check created and deleted a real
    deposition here on every call.

    The service comes from the locator, so a feature that refines it is the
    one asked.
    """
    service = get_service_class(current_app, "ZenodoService")()
    if not service.is_configured():
        message = "Zenodo is not set up on this hub."
    elif service.health():
        return jsonify({"success": True, "messages": []})
    else:
        message = "Zenodo is currently unavailable."
    return jsonify({"success": False, "messages": [message]})
