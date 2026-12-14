import os
import re

from flask import Flask, jsonify, render_template, request
from sqlalchemy import event, text
from werkzeug.middleware.proxy_fix import ProxyFix

from config import TestingConfig, get_config, load_dev_secret_key
from models import db, ensure_schema
from routes import register_routes
from services.logging_config import configure_logging


def _wants_json_response() -> bool:
    return (
        request.path.startswith("/api/")
        or request.path.startswith("/health")
        or request.accept_mimetypes.best == "application/json"
    )


def register_error_handlers(flask_app: Flask):
    """Centralized error handling returning clean HTML or JSON responses."""

    @flask_app.errorhandler(400)
    @flask_app.errorhandler(403)
    @flask_app.errorhandler(404)
    @flask_app.errorhandler(429)
    @flask_app.errorhandler(500)
    def handle_http_error(error):
        code = getattr(error, "code", 500)
        titles = {
            400: "Bad Request",
            403: "Access Denied",
            404: "Page Not Found",
            429: "Too Many Requests",
            500: "Internal Server Error",
        }
        descriptions = {
            400: "The request could not be processed due to invalid input.",
            403: "You do not have permission or your security token expired.",
            404: "The requested resource or record was not found.",
            429: "Too many attempts. Please wait a moment before trying again.",
            500: "An unexpected error occurred. No sensitive data was exposed.",
        }
        if code >= 500:
            flask_app.logger.error(
                "Unhandled server error",
                extra={"extra_data": {"path": request.path, "status": code}},
            )

        if _wants_json_response():
            return (
                jsonify(
                    {
                        "error": titles.get(code, "Error"),
                        "message": getattr(error, "description", descriptions.get(code, "")),
                        "status": code,
                    }
                ),
                code,
            )

        return (
            render_template(
                "error.html",
                status_code=code,
                title=titles.get(code, "Error"),
                message=descriptions.get(code, "An error occurred."),
            ),
            code,
        )


def register_health_routes(flask_app: Flask):
    """Liveness and database connectivity health checks."""

    @flask_app.route("/health")
    def health_check():
        return jsonify(
            {
                "status": "ok",
                "environment": flask_app.config.get("ENV_NAME", "development"),
                "app": flask_app.config.get("APP_NAME", "Ledger"),
            }
        )

    @flask_app.route("/health/db")
    def health_db_check():
        try:
            db.session.execute(text("SELECT 1"))
            return jsonify(
                {
                    "status": "ok",
                    "database": "connected",
                    "dialect": db.engine.dialect.name,
                }
            )
        except Exception as exc:
            sanitized_err = re.sub(r"://[^/@]+@", "://***@", str(exc))
            flask_app.logger.error(
                "Database health check failed",
                extra={"extra_data": {"error": sanitized_err}},
            )
            return jsonify({"status": "error", "database": "unreachable"}), 503


def register_security_headers(flask_app: Flask):
    """Attach security headers and disable caching on sensitive dynamic responses."""

    @flask_app.after_request
    def apply_security_headers(response):
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
        response.headers.setdefault(
            "Permissions-Policy", "camera=(), microphone=(), geolocation=()"
        )
        if not request.path.startswith("/static/"):
            response.headers.setdefault(
                "Cache-Control", "no-store, no-cache, must-revalidate, max-age=0"
            )
        if flask_app.config.get("SESSION_COOKIE_SECURE"):
            response.headers.setdefault(
                "Strict-Transport-Security", "max-age=31536000; includeSubDomains"
            )
        return response


def create_app(test_config: dict | None = None, env_name: str | None = None) -> Flask:
    """Application factory supporting development, testing, and production configs."""
    flask_app = Flask(__name__)

    if test_config and test_config.get("TESTING"):
        cfg_cls = TestingConfig
    else:
        cfg_cls = get_config(env_name)

    if hasattr(cfg_cls, "validate"):
        cfg_cls.validate()

    flask_app.config.from_object(cfg_cls)
    if test_config:
        flask_app.config.update(test_config)

    if not flask_app.config.get("SECRET_KEY"):
        flask_app.secret_key = load_dev_secret_key(flask_app.instance_path)

    # Ensure engine options remain valid for SQLite (pool_size isn't valid for SQLite)
    db_uri = flask_app.config.get("SQLALCHEMY_DATABASE_URI", "")
    if db_uri.startswith("sqlite"):
        flask_app.config["SQLALCHEMY_ENGINE_OPTIONS"] = {"pool_pre_ping": True}

    if flask_app.config.get("TRUST_PROXY"):
        flask_app.wsgi_app = ProxyFix(
            flask_app.wsgi_app, x_for=1, x_proto=1, x_host=1, x_port=1
        )

    configure_logging(flask_app)
    db.init_app(flask_app)

    if db_uri.startswith("sqlite"):
        with flask_app.app_context():
            @event.listens_for(db.engine, "connect")
            def _set_sqlite_pragma(dbapi_connection, _connection_record):
                cursor = dbapi_connection.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.close()

    register_security_headers(flask_app)
    register_error_handlers(flask_app)
    register_health_routes(flask_app)
    register_routes(flask_app)

    with flask_app.app_context():
        ensure_schema()

    return flask_app


app = create_app()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5000")),
        debug=bool(app.config.get("DEBUG", False)),
    )
