import os
import secrets

from flask import Flask

from models import db, ensure_schema
from routes import register_routes


def _load_secret_key(instance_path: str) -> str:
    """Load SECRET_KEY from environment or persist a local key in instance/."""
    env_key = os.environ.get("SECRET_KEY")
    if env_key:
        return env_key

    os.makedirs(instance_path, exist_ok=True)
    key_file = os.path.join(instance_path, ".secret_key")
    if os.path.exists(key_file):
        with open(key_file, "r", encoding="utf-8") as handle:
            stored = handle.read().strip()
            if stored:
                return stored

    generated = secrets.token_hex(32)
    with open(key_file, "w", encoding="utf-8") as handle:
        handle.write(generated)
    return generated


def create_app(test_config: dict | None = None) -> Flask:
    """Application factory supporting isolated test and production configs."""
    flask_app = Flask(__name__)
    flask_app.secret_key = _load_secret_key(flask_app.instance_path)
    flask_app.config["SQLALCHEMY_DATABASE_URI"] = os.environ.get(
        "DATABASE_URL", "sqlite:///database.db"
    )
    flask_app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
    flask_app.config["SESSION_COOKIE_HTTPONLY"] = True
    flask_app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    flask_app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024  # 5 MB

    if test_config:
        flask_app.config.update(test_config)

    db.init_app(flask_app)
    register_routes(flask_app)

    with flask_app.app_context():
        ensure_schema()

    return flask_app


app = create_app()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5000")),
        debug=os.environ.get("FLASK_DEBUG", "0") == "1",
    )
