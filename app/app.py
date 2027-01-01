import base64
import json
import logging
import os
import re
import socket
import time
from pathlib import Path

import alexa_api as alexa_api
import music_assistant_api as ma_api
import swagger_ui as maa_swagger
from app_settings import initialize
from endpoints import (
    devices_bp,
    invocations_bp,
    settings_bp,
    simulator_bp,
    status_bp,
)
from env_secrets import get_env_secret
from flask import Flask, Response, g, jsonify, redirect, request, send_from_directory

# The SDK imports an unused DynamoDB client that still requires a region.
# This internal compatibility default is not an application setting.
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
from flask_ask_sdk.skill_adapter import SkillAdapter
from ingress import IngressMiddleware, ui_path
from ingress import enabled as ingress_enabled
from setup_helpers import ask_home_from_credentials_dir
from skill.lambda_function import (
    sb,  # sb is the SkillBuilder from skill/lambda_function.py
)
from skill_deployment import register_setup
from werkzeug.middleware.dispatcher import DispatcherMiddleware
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

skill_adapter = SkillAdapter(
    skill=sb.create(),
    skill_id="",  # pyright: ignore[reportArgumentType]
    app=app,
)

# Mount the Music Assistant API (only ma routes will be mounted at /ma)
ma_app = ma_api.create_ma_app()
# Alexa-specific API (mounted at /alexa)
alexa_app = alexa_api.create_alexa_app()


_MAX_AUTH_REJECT_DRAIN = 65536


def _drain_rejected_body(environ):
    """Drain up to 64 KiB before a 401 so HTTP/1.1 clients get a clean response."""
    try:
        body = environ.get("wsgi.input")
        if body is None:
            return
        raw_clen = environ.get("CONTENT_LENGTH")
        if raw_clen is not None:
            to_drain = min(max(0, int(raw_clen or 0)), _MAX_AUTH_REJECT_DRAIN)
        elif "chunked" in environ.get("HTTP_TRANSFER_ENCODING", "").lower():
            to_drain = _MAX_AUTH_REJECT_DRAIN
        else:
            return
        if to_drain:
            body.read(to_drain)
    except (ValueError, TypeError, OSError):
        pass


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

        _drain_rejected_body(environ)
        app.logger.warning(
            "BasicAuth rejected %s %s from %s",
            environ.get("REQUEST_METHOD"),
            environ.get("PATH_INFO"),
            environ.get("REMOTE_ADDR"),
        )
        body = b"Access denied"
        start_response(
            "401 Unauthorized",
            [
                ("Content-Type", "text/plain"),
                ("Content-Length", str(len(body))),
                ("WWW-Authenticate", 'Basic realm="music-assistant-skill"'),
            ],
        )
        return [body]


@app.before_request
def _inject_simulator_signature_headers():
    """If the incoming request is from the simulator and lacks Alexa
    signature headers, allow simulator-provided fallbacks to be injected so
    the ask-sdk verifier sees them. This is intended for local development
    only.
    """
    try:
        if request.path == "/" and request.method == "POST":
            # If real Signature headers are missing, accept simulator fallbacks
            env = request.environ
            if not request.headers.get("Signature"):
                sim_sig = request.headers.get(
                    "X-Simulator-Signature"
                ) or request.args.get("sim_signature")
                if sim_sig:
                    env["HTTP_SIGNATURE"] = sim_sig
            if not request.headers.get("SignatureCertChainUrl"):
                sim_cert = request.headers.get(
                    "X-Simulator-CertUrl"
                ) or request.args.get("sim_cert")
                if sim_cert:
                    env["HTTP_SIGNATURECERTCHAINURL"] = sim_cert
    except Exception:
        pass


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


def _attach_api_logging(sub_app, prefix):
    """Log mounted API requests without recording /latest-url poll noise."""

    @sub_app.before_request
    def _api_log_start():
        g._api_t0 = time.monotonic()

    @sub_app.after_request
    def _api_log_end(response):
        if (
            request.method == "GET"
            and request.path == "/latest-url"
            and response.status_code in (200, 304, 404)
        ):
            return response
        dt_ms = (time.monotonic() - getattr(g, "_api_t0", time.monotonic())) * 1000.0
        app.logger.info(
            "API %s %s%s host=%s remote=%s -> %s (%.1fms)",
            request.method,
            prefix,
            request.path,
            request.host,
            request.remote_addr,
            response.status_code,
            dt_ms,
        )
        return response


_attach_api_logging(ma_app, "/ma")
_attach_api_logging(alexa_app, "/alexa")

# Log mount information only when running the module as the main program
try:
    if __name__ == "__main__":
        app.logger.info("Mounted MA API app at /ma and Alexa API at /alexa")
except Exception:
    # Fallback: do not allow logging failures to crash import
    pass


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
    """Retain the request, response and simulator origin for status diagnostics."""
    if getattr(g, "_incoming_alexa_payload", None) is not None:
        try:
            logs = app.config.setdefault("INTENT_LOGS", [])
            entry = {
                "incoming": g._incoming_alexa_payload,
                "response_status": response.status_code,
                "simulator": bool(
                    request.headers.get("X-Simulator-Bypass")
                    or request.headers.get("X-Simulator-Signature")
                ),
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

for blueprint in (
    status_bp,
    invocations_bp,
    simulator_bp,
    devices_bp,
    settings_bp,
):
    app.register_blueprint(blueprint)


def shutdown_setup_children(_signum):
    """Called by Gunicorn before the worker exits."""
    manager = app.extensions.get("skill_deployment")
    if manager:
        manager.stop()


@app.route("/", methods=["POST"])
def invoke_skill():
    # Allow simulator-originated requests to bypass signature/timestamp
    # verification for local testing when the simulator provides a
    # simulator-specific header. This creates a temporary handler with
    # verification disabled and dispatches the request through it. For
    # normal requests we keep the existing behavior.
    try:
        if request.headers.get("X-Simulator-Bypass") or request.headers.get(
            "X-Simulator-Signature"
        ):
            # Simulator bypass is available only to authenticated API users.
            try:
                user = get_env_secret("APP_USERNAME")
                password = get_env_secret("APP_PASSWORD")
            except Exception:
                # Without credentials there is nothing to authenticate
                # against: deny instead of falling through to normal
                # dispatch, which would skip this app-credential check.
                app.logger.exception("Cannot read the simulator credentials")
                return Response("Simulator authentication required", 403)
            auth = request.authorization
            if (
                not user
                or not password
                or not auth
                or auth.username != user
                or auth.password != password
            ):
                return Response("Simulator authentication required", 403)
            try:
                from ask_sdk_webservice_support import verifier_constants
                from ask_sdk_webservice_support.webservice_handler import (
                    WebserviceSkillHandler,
                )

                content = request.data.decode(verifier_constants.CHARACTER_ENCODING)
                handler = WebserviceSkillHandler(
                    skill_adapter._skill,
                    verify_signature=False,
                    verify_timestamp=False,
                    verifiers=[],
                )
                response = handler.verify_request_and_dispatch(
                    http_request_headers=request.headers, http_request_body=content
                )
                return jsonify(response)
            except Exception:
                app.logger.exception("Simulator dispatch without verification failed")
                # fallthrough to normal dispatch
    except Exception:
        pass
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


def _server_host():
    """Host for the local server: $HOST when set, else all interfaces."""
    return os.environ.get("HOST") or "0.0.0.0"


def _waitress_threads():
    """Worker thread count for the Waitress WSGI server."""
    try:
        return max(1, int(os.environ.get("WAITRESS_THREADS", "8")))
    except (ValueError, TypeError):
        return 8


def _ipv6_available():
    """Check whether an independent IPv6 wildcard listener can be bound."""
    try:
        with socket.socket(socket.AF_INET6, socket.SOCK_STREAM) as probe:
            if hasattr(socket, "IPPROTO_IPV6") and hasattr(socket, "IPV6_V6ONLY"):
                probe.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            # Derive the wildcard address without a literal so the bind
            # probe is not mistaken for a public listener.
            wildcard_v6 = socket.inet_ntop(socket.AF_INET6, bytes(16))
            probe.bind((wildcard_v6, 0))
        return True
    except (OSError, ValueError):
        return False


def _waitress_listen(host, port, ipv6_available=None):
    """Build space-delimited Waitress listen targets for host/port.

    On a wildcard HOST bind IPv4 and (when available) IPv6 separately so
    IPv6 localhost clients (e.g. aiohttp on HAOS) can connect too.
    """
    host = (host or "").strip()
    if host in ("", "*", "0.0.0.0", "::"):
        if ipv6_available is None:
            ipv6_available = _ipv6_available()
        targets = [f"0.0.0.0:{port}"]
        if ipv6_available:
            targets.append(f"[::]:{port}")
        return " ".join(targets)
    if ":" in host and not host.startswith("["):
        host = f"[{host}]"
    return f"{host}:{port}"


def _serve():
    """Run Waitress normally, or the Flask dev server when FLASK_DEBUG=1."""
    port = int(os.environ.get("PORT", "5000"))
    host = _server_host()
    # Respect FLASK_DEBUG (1 enables debug mode) and FLASK_RELOADER (1 enables reloader)
    flask_debug = os.environ.get("FLASK_DEBUG", "0") == "1"
    use_reloader = flask_debug and os.environ.get("FLASK_RELOADER", "0") == "1"
    if flask_debug:
        app.run(
            debug=flask_debug,
            use_reloader=use_reloader,
            host=host,
            port=port,
        )
        return

    from waitress import serve

    threads = _waitress_threads()
    listen = _waitress_listen(host, port)
    app.logger.info("Starting Waitress WSGI server on %s (threads=%s)", listen, threads)
    # ProxyFix is already applied inside app.wsgi_app, with IngressMiddleware
    # outside it checking raw socket metadata. Leave Waitress's proxy-header
    # middleware disabled so forwarded headers cannot rewrite REMOTE_ADDR or
    # SERVER_PORT before IngressMiddleware validates them.
    serve(
        app.wsgi_app,
        listen=listen,
        threads=threads,
        clear_untrusted_proxy_headers=False,
    )


if __name__ == "__main__":
    _serve()
