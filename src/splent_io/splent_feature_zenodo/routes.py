from flask import render_template

from splent_io.splent_feature_auth.decorators import login_required

from splent_io.splent_feature_zenodo import zenodo_bp
from splent_io.splent_feature_zenodo.services import ZenodoService


@zenodo_bp.route("/zenodo", methods=["GET"])
def index():
    return render_template("zenodo/index.html")


@zenodo_bp.route("/zenodo/test", methods=["GET"])
@login_required
def zenodo_test() -> dict:
    # Creates and deletes a real deposition with the hub's token: uvlhub let
    # anyone trigger it; "My datasets" calls it, behind a login.
    service = ZenodoService()
    return service.test_full_connection()
