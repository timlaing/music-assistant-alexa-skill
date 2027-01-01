"""Local runtime settings page (no Amazon skill deployment involved)."""

from flask import Blueprint, render_template
from page_nav import nav_html

settings_bp = Blueprint("settings_bp", __name__)


@settings_bp.route("/settings", methods=["GET"])
def settings_page():
    return render_template("settings.html").replace("__NAV__", nav_html("settings"))
