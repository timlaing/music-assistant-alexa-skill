import base64
import json
import logging
import os
import re
import threading
import time
from pathlib import Path

import alexa_api as alexa_api
import music_assistant_api as ma_api
import swagger_ui as maa_swagger
from app_settings import initialize
from ask_sdk_core.skill import CustomSkill
from endpoints import devices_bp, invocations_bp, simulator_bp, status_bp
from env_secrets import get_env_secret
from flask import Flask, Response, g, jsonify, redirect, request, send_from_directory
from private_access import get_allowed_skill_id

# The SDK imports an unused DynamoDB client that still requires a region.
# This internal compatibility default is not an application setting.
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
from flask_ask_sdk.skill_adapter import SkillAdapter
from ingress import IngressMiddleware, ui_path
from ingress import enabled as ingress_enabled
from setup_helpers import ask_home_from_credentials_dir
from signal_helpers import register_signal_handlers
from skill.lambda_function import (
    sb,  # sb is the SkillBuilder from skill/lambda_function.py
)
from skill_deployment import register_setup
from werkzeug.middleware.dispatcher import DispatcherMiddleware
from werkzeug.wrappers import Response as BaseResponse
from werkzeug.middleware.proxy_fix import ProxyFix

initialize()


class _CallbackLogFilter(logging.Filter):
    """Keep OAuth query strings out of Werkzeug logs even with QUIET_HTTP=0."""

    def filter(self, record):
        if isinstance(record.args, tuple):
            record.args = tuple(
                re.sub(r"(/setup/oauth/callback)\?[^\s]*", r"\1", item)
                if isinstance(item, str)
                else item
                for item in record.args
            )
        return True


logging.getLogger("werkzeug").addFilter(_CallbackLogFilter())

app = Flask(__name__)
# Optionally silence HTTP request logs (werkzeug/urllib3) when running
# in container or debugger. Set QUIET_HTTP=0 to keep request logging.
try:
    quiet_http = os.environ.get("QUIET_HTTP", "1").lower()
    if quiet_http in ("1", "true", "yes", "on"):
        logging.getLogger("werkzeug").setLevel(logging.WARNING)
        logging.getLogger("urllib3").setLevel(logging.WARNING)
        # Also reduce Flask's internal request logging
        logging.getLogger("flask.app").setLevel(logging.WARNING)
        app.logger.debug(
            "QUIET_HTTP enabled: werkzeug/urllib3 log level set to WARNING"
        )
except Exception:
    pass
# Allow overriding where ASK CLI stores credentials so they persist across containers.
# If ASK_CREDENTIALS_DIR is set (e.g. /root/.ask), set HOME to its parent so
# tools that rely on ~/.ask (ASK CLI) use the mounted location.
try:
    ask_home = ask_home_from_credentials_dir()
    if ask_home:
        os.environ["HOME"] = ask_home
        app.logger.info("Using ASK credentials under HOME=%s", ask_home)
except Exception:
    pass


class LiveVerifiedSkill(CustomSkill):
    """CustomSkill that checks the live verified skill ID on every invoke.

    ``check_private_access()`` reads ``get_allowed_skill_id()`` per request, so
    the SDK must resolve the same source at invocation time: a redeployment to
    a different skill ID takes effect without restarting the service.
    """

    @property
    def skill_id(self):
        return get_allowed_skill_id() or None

    @skill_id.setter
    def skill_id(self, _startup_id):
        """Ignore the startup ID captured by the SDK builder."""


app.config["ALEXA_SKILL"] = LiveVerifiedSkill(sb.skill_configuration)
skill_adapter = SkillAdapter(
    skill=app.config["ALEXA_SKILL"],
    skill_id="",  # pyright: ignore[reportArgumentType]
    app=app,
)

# Mount the Music Assistant API (only ma routes will be mounted at /ma)
ma_app = ma_api.create_ma_app()
# Alexa-specific API (mounted at /alexa)
alexa_app = alexa_api.create_alexa_app()


class BasicAuthMiddleware:
    """WSGI middleware that enforces HTTP Basic auth using APP_USERNAME/APP_PASSWORD.

    Applied to the `ma_app` WSGI app so requests to `/ma` require the same
    APP_USERNAME/APP_PASSWORD credentials as the rest of the app. If no
    APP_USERNAME/APP_PASSWORD are configured, auth is not enforced.
    """

    def __init__(self, app):
        self.app = app

    def __call__(self, environ, start_response):
        user = get_env_secret("APP_USERNAME")
        pwd = get_env_secret("APP_PASSWORD")
        if not user and not pwd:
            return self.app(environ, start_response)

        auth = environ.get("HTTP_AUTHORIZATION")
        if auth and auth.startswith("Basic "):
            try:
                token = auth.split(" ", 1)[1].strip()
                decoded = base64.b64decode(token).decode("utf-8")
                u, sep, p = decoded.partition(":")
                if sep and u == user and p == pwd:
                    return self.app(environ, start_response)
            except Exception:
                pass

        start_response(
            "401 Unauthorized",
            [
                ("Content-Type", "text/plain"),
                ("WWW-Authenticate", 'Basic realm="music-assistant-skill"'),
            ],
        )
        return [b"Access denied"]


# Respect X-Forwarded-* headers when running behind a reverse proxy so
# `request.host_url` and `request.scheme` reflect the external client URL.
# Apply ProxyFix to both apps before wiring the dispatcher.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)
ma_app.wsgi_app = ProxyFix(ma_app.wsgi_app, x_for=1, x_proto=1, x_host=1)
alexa_app.wsgi_app = ProxyFix(alexa_app.wsgi_app, x_for=1, x_proto=1, x_host=1)
ma_app.wsgi_app = BasicAuthMiddleware(ma_app.wsgi_app)
alexa_app.wsgi_app = BasicAuthMiddleware(alexa_app.wsgi_app)
app.wsgi_app = DispatcherMiddleware(
    app.wsgi_app, {"/ma": ma_app.wsgi_app, "/alexa": alexa_app.wsgi_app}
)
app.wsgi_app = IngressMiddleware(app.wsgi_app)


_IMAGEPROXY_ID_RE = re.compile(r"^[0-9a-fA-F]{16,128}$")
_IMAGEPROXY_PATH_RE = re.compile(r"^/imageproxy/[0-9a-fA-F]{16,128}$")
_IMAGEPROXY_MAX_BYTES = 8 * 1024 * 1024
_IMAGEPROXY_ALLOWED_FMTS = frozenset({"jpg", "jpeg", "png", "webp"})
_IMAGEPROXY_CONTENT_TYPES = (
    "image/jpeg",
    "image/png",
    "image/webp",
    "image/gif",
)
_imageproxy_tls = threading.local()


def _imageproxy_enabled():
    return os.environ.get("IMAGE_PROXY_VIA_SKILL", "false").lower() in (
        "1",
        "true",
        "yes",
        "on",
    )


def _imageproxy_session():
    """Return a thread-local requests.Session for upstream artwork fetches."""
    import requests as _requests

    sess = getattr(_imageproxy_tls, "session", None)
    if sess is None:
        sess = _requests.Session()
        _imageproxy_tls.session = sess
    return sess


def _imageproxy_ma_base():
    """Return the validated MA artwork base URL, or None if misconfigured."""
    ma_base = (
        os.environ.get("MA_IMAGE_BASE_URL", "http://127.0.0.1:8095").strip().rstrip("/")
    )
    if not ma_base.startswith(("http://", "https://")):
        return None
    return ma_base


def _imageproxy_safe_params():
    """Return only validated size/fmt query parameters to forward upstream."""
    safe_params = {}
    raw_size = request.args.get("size", "").strip()
    if raw_size.isascii() and raw_size.isdigit():
        size_val = int(raw_size)
        if 1 <= size_val <= 2048:
            safe_params["size"] = str(size_val)
    raw_fmt = request.args.get("fmt", "").strip().lower()
    if raw_fmt in _IMAGEPROXY_ALLOWED_FMTS:
        safe_params["fmt"] = raw_fmt
    return safe_params


def _imageproxy_content_type(header_value):
    """Return the allowlisted image MIME type for an upstream Content-Type."""
    mime = (header_value or "").split(";", 1)[0].strip().lower()
    for allowed in _IMAGEPROXY_CONTENT_TYPES:
        if mime == allowed:
            return allowed
    return None


def _imageproxy_read_body(upstream, upstream_url):
    """Read upstream chunks up to _IMAGEPROXY_MAX_BYTES, or return None."""
    chunks = []
    total = 0
    for chunk in upstream.iter_content(chunk_size=65536):
        if not chunk:
            continue
        total += len(chunk)
        if total > _IMAGEPROXY_MAX_BYTES:
            app.logger.warning(
                "ImageProxy response exceeded %s bytes for %s",
                _IMAGEPROXY_MAX_BYTES,
                upstream_url,
            )
            return None
        chunks.append(chunk)
    return b"".join(chunks)


def _imageproxy_upstream_response(upstream, upstream_url):
    """Convert a successful upstream connection into a validated artwork response."""
    if upstream.status_code != 200:
        app.logger.warning(
            "ImageProxy upstream %s returned %s",
            upstream_url,
            upstream.status_code,
        )
        return Response(
            "Upstream artwork unavailable",
            status=404 if upstream.status_code == 404 else 502,
        )
    content_type = _imageproxy_content_type(upstream.headers.get("Content-Type", ""))
    if content_type is None:
        app.logger.warning(
            "ImageProxy blocked non-image Content-Type %r from %s",
            upstream.headers.get("Content-Type", ""),
            upstream_url,
        )
        return Response("Invalid artwork content type", status=502)
    if request.method == "HEAD":
        body = b""
    else:
        body = _imageproxy_read_body(upstream, upstream_url)
        if body is None:
            return Response("Artwork too large", status=502)
    return BaseResponse(
        body,
        status=200,
        headers={
            "Content-Type": content_type,
            "Cache-Control": "public, max-age=86400",
        },
    )


@app.route("/imageproxy/<image_id>", methods=["GET", "HEAD"])
def proxy_ma_artwork(image_id):
    """Scoped read-only artwork proxy to serve MA /imageproxy/<hex> over SKILL_HOSTNAME."""
    if not _imageproxy_enabled() or not _IMAGEPROXY_ID_RE.fullmatch(image_id):
        return Response("Not found", status=404)
    ma_base = _imageproxy_ma_base()
    if ma_base is None:
        return Response("Image proxy misconfigured", status=502)

    upstream_url = f"{ma_base}/imageproxy/{image_id}"
    try:
        with _imageproxy_session().get(
            upstream_url,
            params=_imageproxy_safe_params(),
            timeout=5,
            allow_redirects=False,
            stream=True,
        ) as upstream:
            return _imageproxy_upstream_response(upstream, upstream_url)
    except Exception as exc:
        app.logger.warning("ImageProxy error fetching %s: %s", upstream_url, exc)
        return Response("Upstream artwork fetch failed", status=502)


# Global basic auth for the app (protect everything except the root Alexa skill endpoint)
@app.before_request
def _check_app_basic_auth():
    if request.environ.get("ma.trusted_ingress"):
        if request.path == "/":
            return redirect(request.script_root + "/status")
        return None
    if request.path in (
        "/setup/oauth/callback",
        "/ma-alexa-skill/setup/oauth/callback",
    ):
        return None  # one-time state validation; connection completes in the UI browser
    if ingress_enabled() and ui_path(request.path):
        return Response("Open this page through Home Assistant ingress", 403)
    # Allow the scoped artwork proxy to be called without app-level auth.
    if (
        _imageproxy_enabled()
        and request.method in ("GET", "HEAD")
        and _IMAGEPROXY_PATH_RE.fullmatch(request.path)
    ):
        return None
    # Allow the Alexa skill POST endpoint to be called without app-level auth
    if request.path in ("/health", "/test-audio.mp3") or (
        request.path == "/" and request.method == "POST"
    ):
        return None
    # Read credentials from secrets (APP_USERNAME/APP_PASSWORD)
    app_user = get_env_secret("APP_USERNAME")
    app_pass = get_env_secret("APP_PASSWORD")
    # If no app credentials configured, do not enforce auth
    if not app_user and not app_pass:
        return None
    auth = request.authorization
    if not auth or auth.username != app_user or auth.password != app_pass:
        resp = Response("Access denied", 401)
        resp.headers["WWW-Authenticate"] = 'Basic realm="music-assistant-skill"'
        return resp


@app.after_request
def _ingress_response(response):
    if not request.environ.get("ma.trusted_ingress"):
        return response
    prefix = request.script_root

    def links(content):
        return re.sub(
            r"(href=[\"']|action=[\"']|src=[\"']|fetch\([\"']|window.location=[\"'])/(?!/)",
            lambda match: match.group(1) + prefix + "/",
            content,
        )

    if response.mimetype == "text/html":
        response.set_data(links(response.get_data(as_text=True)))
    elif response.is_json:
        body = response.get_json()
        if isinstance(body, dict):
            for key, value in body.items():
                if key.endswith("_html") and isinstance(value, str):
                    body[key] = links(value)
            response.set_data(app.json.dumps(body))
    response.headers["X-Frame-Options"] = "SAMEORIGIN"
    response.headers["Cache-Control"] = "no-store"
    return response


# Reject other skills before capturing request payloads.
from private_access import check_private_access  # noqa: E402

app.before_request(check_private_access)


# Capture incoming Alexa POST payloads so we can show them on the status page
def _payload_from_json_body():
    """Parse the Alexa payload from a JSON request body, if present."""
    try:
        return request.get_json(silent=True) or None
    except Exception:
        return None


def _payload_from_raw_body():
    """Parse the Alexa payload from the raw request body, if it is JSON."""
    try:
        raw = request.get_data(as_text=True)
        return json.loads(raw) if raw else None
    except Exception:
        return None


def _payload_from_form():
    """Build an Alexa payload from a form-encoded request, if present."""
    try:
        if not request.form:
            return None
        intent = request.form.get("intent")
        if not intent:
            return None
        payload = {
            "version": "1.0",
            "request": {"type": "IntentRequest", "intent": {"name": intent}},
        }
        raw_slots = request.form.get("slots")
        if raw_slots:
            try:
                payload["request"]["intent"]["slots"] = json.loads(raw_slots)
            except Exception:
                pass
        return payload
    except Exception:
        return None


@app.before_request
def _capture_incoming_intent():
    if request.path == "/" and request.method == "POST":
        payload = (
            _payload_from_json_body()
            or _payload_from_raw_body()
            or _payload_from_form()
        )
        g._incoming_alexa_payload = payload or {}
        g._incoming_alexa_ts = time.time()


@app.after_request
def _record_incoming_intent(response):
    """Retain the request and response for status diagnostics."""
    if getattr(g, "_incoming_alexa_payload", None) is not None:
        try:
            logs = app.config.setdefault("INTENT_LOGS", [])
            entry = {
                "incoming": g._incoming_alexa_payload,
                "response_status": response.status_code,
                "response_body": response.get_data(as_text=True),
                "ts": getattr(g, "_incoming_alexa_ts", None),
            }
            logs.append(entry)
            maxlen = app.config.get("INTENT_LOGS_MAXLEN", 500)
            if len(logs) > maxlen:
                del logs[0 : len(logs) - maxlen]
        except Exception:
            pass
    return response


# Deployment jobs share this single-worker application with playback requests.
register_setup(app)
app.config["INTENT_LOGS"] = []
app.config["INTENT_LOGS_MAXLEN"] = 500

for blueprint in (status_bp, invocations_bp, simulator_bp, devices_bp):
    app.register_blueprint(blueprint)


def shutdown_setup_children(_signum):
    """Called by Gunicorn before the worker exits."""
    manager = app.extensions.get("skill_deployment")
    if manager:
        manager.stop()


@app.route("/", methods=["POST"])
def invoke_skill():
    return skill_adapter.dispatch_request()


# Expose OpenAPI spec and Swagger UI from the main app so docs are available
# at `/openapi.json` and `/docs` (keeps documentation separate from the API
# implementation which is mounted at `/ma`).
@app.route("/openapi.json", methods=["GET"])
def openapi_json():
    return maa_swagger.openapi_spec()


@app.route("/docs", methods=["GET"])
def docs():
    return maa_swagger.render()


# Packaged UI assets (app icon, stylesheet, shell script). Copied to
# /app/assets by the image build next to the copied application directories.
ASSETS_DIR = Path(__file__).resolve().parents[1] / "assets"


@app.route("/assets/<path:filename>", methods=["GET"])
def ui_assets(filename):
    response = send_from_directory(ASSETS_DIR, filename, conditional=True)
    # Revalidate on every use (cheap 304s when unchanged) so an upgraded image
    # can never pair stale cached styles/scripts with newer markup.
    response.headers["Cache-Control"] = "no-cache"
    return response


@app.before_request
def _request_playback_snapshot():
    from skill import data

    data.begin_request()


@app.route("/health", methods=["GET"])
def health():
    return jsonify({"status": "ok"})


def _dev_server_host():
    """Host for the Flask dev server: $HOST when set, else all interfaces."""
    return os.environ.get("HOST") or "0.0.0.0"


def _setup_procs():
    """Setup subprocesses no longer live in-process; the manager owns cleanup."""
    return {}


def _serve():
    port = int(os.environ.get("PORT", "5000"))
    # Respect FLASK_DEBUG (1 enables debug mode) and FLASK_RELOADER (1 enables reloader)
    flask_debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    use_reloader = flask_debug and os.environ.get("FLASK_RELOADER", "0") == "1"
    reloader_options = {}
    if use_reloader:
        from dev_reloader import install_graceful_reloader

        install_graceful_reloader()
        reloader_options["reloader_type"] = "graceful"
    # Stop an in-flight deployment before the signal handler re-raises it.
    register_signal_handlers(
        _setup_procs, on_shutdown=lambda: shutdown_setup_children(None)
    )
    try:
        app.run(
            debug=flask_debug,
            use_reloader=use_reloader,
            host=_dev_server_host(),
            port=port,
            **reloader_options,
        )
    finally:
        # The reloader installs its own SIGTERM handler (sys.exit(0)), which
        # bypasses the handlers above; clean up when the server exits this way.
        try:
            shutdown_setup_children(None)
        except Exception:
            pass


if __name__ == "__main__":
    _serve()
