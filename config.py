from datetime import timedelta
import os
import secrets


def normalize_database_url(url: str | None) -> str:
    """Normalize DATABASE_URL for SQLAlchemy 2.x (supports postgres:// and sqlite)."""
    if not url:
        return "sqlite:///database.db"
    clean = url.strip()
    if clean.startswith("postgres://"):
        clean = "postgresql://" + clean[len("postgres://") :]
    return clean


def load_dev_secret_key(instance_path: str) -> str:
    """Load SECRET_KEY from env or persist a random local development key."""
    env_key = os.environ.get("SECRET_KEY", "").strip()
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


class BaseConfig:
    # Configurable brand placeholder (set APP_NAME / APP_TAGLINE in .env)
    APP_NAME = os.environ.get("APP_NAME", "FinPulse")
    APP_TAGLINE = os.environ.get("APP_TAGLINE", "Personal Finance Platform")
    DEFAULT_COUNTRY = os.environ.get("DEFAULT_COUNTRY", "IN")
    DEFAULT_CURRENCY = os.environ.get("DEFAULT_CURRENCY", "INR")
    DEFAULT_TIMEZONE = os.environ.get("DEFAULT_TIMEZONE", "Asia/Kolkata")

    SQLALCHEMY_TRACK_MODIFICATIONS = False
    SQLALCHEMY_ENGINE_OPTIONS = {"pool_pre_ping": True}

    SESSION_COOKIE_HTTPONLY = True
    SESSION_COOKIE_SAMESITE = "Lax"
    SESSION_COOKIE_SECURE = False
    PERMANENT_SESSION_LIFETIME = timedelta(
        minutes=int(os.environ.get("SESSION_LIFETIME_MINUTES", "720"))
    )
    MAX_CONTENT_LENGTH = 5 * 1024 * 1024  # 5 MB

    LOGIN_MAX_ATTEMPTS = int(os.environ.get("LOGIN_MAX_ATTEMPTS", "5"))
    LOGIN_LOCKOUT_MINUTES = int(os.environ.get("LOGIN_LOCKOUT_MINUTES", "15"))

    # Mail settings (dev backend by default; smtp when MAIL_SERVER is configured)
    MAIL_BACKEND = os.environ.get("MAIL_BACKEND", "dev")
    MAIL_SERVER = os.environ.get("MAIL_SERVER", "")
    MAIL_PORT = int(os.environ.get("MAIL_PORT", "587"))
    MAIL_USE_TLS = os.environ.get("MAIL_USE_TLS", "1") == "1"
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME", "")
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD", "")
    MAIL_FROM = os.environ.get("MAIL_FROM", "no-reply@example.com")

    DEBUG = False
    TESTING = False
    TRUST_PROXY = os.environ.get("TRUST_PROXY", "0") == "1"


class DevelopmentConfig(BaseConfig):
    ENV_NAME = "development"
    SQLALCHEMY_DATABASE_URI = normalize_database_url(
        os.environ.get("DATABASE_URL")
    )
    DEBUG = os.environ.get("FLASK_DEBUG", "0") == "1"


class TestingConfig(BaseConfig):
    ENV_NAME = "testing"
    TESTING = True
    DEBUG = False
    MAIL_BACKEND = "memory"
    SQLALCHEMY_DATABASE_URI = "sqlite:///:memory:"


class ProductionConfig(BaseConfig):
    ENV_NAME = "production"
    DEBUG = False
    TESTING = False
    TRUST_PROXY = os.environ.get("TRUST_PROXY", "0") == "1"
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "1") == "1"
    SQLALCHEMY_DATABASE_URI = normalize_database_url(
        os.environ.get("DATABASE_URL")
    )

    @classmethod
    def validate(cls):
        secret = os.environ.get("SECRET_KEY", "").strip()
        if (
            not secret
            or secret in ("replace-with-a-long-random-secret-key", "replace-with-a-random-secret-key")
            or len(secret) < 16
        ):
            raise RuntimeError(
                "SECRET_KEY environment variable must be set to a strong secret (>= 16 chars) in production."
            )
        if not cls.SQLALCHEMY_DATABASE_URI.startswith("sqlite"):
            cls.SQLALCHEMY_ENGINE_OPTIONS = {
                "pool_pre_ping": True,
                "pool_size": int(os.environ.get("DB_POOL_SIZE", "5")),
                "max_overflow": int(os.environ.get("DB_MAX_OVERFLOW", "10")),
            }


def get_config(env_name: str | None = None):
    target = (
        env_name
        or os.environ.get("APP_ENV")
        or os.environ.get("FLASK_ENV")
        or "development"
    ).strip().lower()
    if target == "production":
        return ProductionConfig
    if target == "testing":
        return TestingConfig
    return DevelopmentConfig
