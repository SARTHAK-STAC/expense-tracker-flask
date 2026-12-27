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


def _env_bool(name: str, default: bool = False) -> bool:
    """Parse boolean environment flags consistently."""
    raw = os.environ.get(name)
    if raw is None:
        return default
    return raw.strip().lower() in ("1", "true", "yes", "on")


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
    MAIL_USE_SSL = os.environ.get("MAIL_USE_SSL", "0") == "1"
    MAIL_USERNAME = os.environ.get("MAIL_USERNAME", "")
    MAIL_PASSWORD = os.environ.get("MAIL_PASSWORD", "")
    MAIL_FROM = os.environ.get("MAIL_FROM", "no-reply@example.com")

    BACKUP_DIR = os.environ.get("BACKUP_DIR", "backups")
    BACKUP_RETENTION_COUNT = int(os.environ.get("BACKUP_RETENTION_COUNT", "14"))
    HEALTH_METRICS_TOKEN = os.environ.get("HEALTH_METRICS_TOKEN", "")
    ERROR_MONITOR_WEBHOOK_URL = os.environ.get("ERROR_MONITOR_WEBHOOK_URL", "")

    # Phase 4 AI Intelligence configuration (optional providers; deterministic fallback always works)
    AI_PROVIDER = os.environ.get("AI_PROVIDER", "auto")  # auto | deterministic | openai | ollama
    OPENAI_MODEL = os.environ.get("OPENAI_MODEL", "gpt-4o-mini")
    OLLAMA_BASE_URL = os.environ.get("OLLAMA_BASE_URL", "http://127.0.0.1:11434")
    OLLAMA_MODEL = os.environ.get("OLLAMA_MODEL", "llama3.1:8b")
    AI_REQUEST_TIMEOUT_SECONDS = int(os.environ.get("AI_REQUEST_TIMEOUT_SECONDS", "12"))
    AI_MAX_OUTPUT_TOKENS = int(os.environ.get("AI_MAX_OUTPUT_TOKENS", "450"))
    AI_FREE_DAILY_LIMIT = int(os.environ.get("AI_FREE_DAILY_LIMIT", "3"))
    AI_PRO_DAILY_LIMIT = int(os.environ.get("AI_PRO_DAILY_LIMIT", "50"))
    AI_FREE_MONTHLY_TOKEN_LIMIT = int(os.environ.get("AI_FREE_MONTHLY_TOKEN_LIMIT", "12000"))
    AI_PRO_MONTHLY_TOKEN_LIMIT = int(os.environ.get("AI_PRO_MONTHLY_TOKEN_LIMIT", "250000"))

    # Reversible feature flag: temporarily unlock Pro Analysis without changing paid subscriptions
    PRO_ANALYSIS_FREE = _env_bool("PRO_ANALYSIS_FREE", default=True)

    # Read-only INDmoney / INDstocks configuration (never commit real secrets)
    INDSTOCKS_CLIENT_ID = os.environ.get("INDSTOCKS_CLIENT_ID", "")
    INDSTOCKS_TOKEN = os.environ.get("INDSTOCKS_TOKEN", "")
    INDSTOCKS_MPIN = os.environ.get("INDSTOCKS_MPIN", "")
    INDSTOCKS_TOTP_SECRET = os.environ.get("INDSTOCKS_TOTP_SECRET", "")
    INDSTOCKS_INDIA_BASE_URL = os.environ.get("INDSTOCKS_INDIA_BASE_URL", "https://api.indstocks.com")
    INDSTOCKS_GLOBAL_BASE_URL = os.environ.get("INDSTOCKS_GLOBAL_BASE_URL", "https://api.indmoney.com/global")
    INDSTOCKS_TOKEN_URL = os.environ.get("INDSTOCKS_TOKEN_URL", "https://api.indmoney.com/generate/token")
    INDSTOCKS_TIMEOUT_SECONDS = int(os.environ.get("INDSTOCKS_TIMEOUT_SECONDS", "10"))

    DEBUG = False
    TESTING = False
    TRUST_PROXY = os.environ.get("TRUST_PROXY", "0") == "1"
    PREFERRED_URL_SCHEME = "http"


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
    # Preserve default Free-vs-Pro entitlement tests unless explicitly enabled in env or test_config
    PRO_ANALYSIS_FREE = _env_bool("PRO_ANALYSIS_FREE", default=False)


class ProductionConfig(BaseConfig):
    ENV_NAME = "production"
    DEBUG = False
    TESTING = False
    PRO_ANALYSIS_FREE = _env_bool("PRO_ANALYSIS_FREE", default=False)
    TRUST_PROXY = os.environ.get("TRUST_PROXY", "1") == "1"
    SESSION_COOKIE_SECURE = os.environ.get("SESSION_COOKIE_SECURE", "1") == "1"
    PREFERRED_URL_SCHEME = "https" if SESSION_COOKIE_SECURE else "http"
    SQLALCHEMY_DATABASE_URI = normalize_database_url(
        os.environ.get("DATABASE_URL")
    )

    @classmethod
    def validate(cls):
        cls.PRO_ANALYSIS_FREE = _env_bool("PRO_ANALYSIS_FREE", default=False)
        secret = os.environ.get("SECRET_KEY", "").strip()
        if (
            not secret
            or secret in ("replace-with-a-long-random-secret-key", "replace-with-a-random-secret-key")
            or len(secret) < 16
        ):
            raise RuntimeError(
                "SECRET_KEY environment variable must be set to a strong secret (>= 16 chars) in production."
            )
        db_url = normalize_database_url(os.environ.get("DATABASE_URL"))
        cls.SQLALCHEMY_DATABASE_URI = db_url
        if os.environ.get("REQUIRE_POSTGRES", "0") == "1" and db_url.startswith("sqlite"):
            raise RuntimeError(
                "REQUIRE_POSTGRES=1 is set: production requires a PostgreSQL DATABASE_URL."
            )
        if not db_url.startswith("sqlite"):
            cls.SQLALCHEMY_ENGINE_OPTIONS = {
                "pool_pre_ping": True,
                "pool_size": int(os.environ.get("DB_POOL_SIZE", "5")),
                "max_overflow": int(os.environ.get("DB_MAX_OVERFLOW", "10")),
                "pool_recycle": int(os.environ.get("DB_POOL_RECYCLE", "1800")),
            }


def validate_runtime_environment(app) -> list[str]:
    """Return non-fatal configuration diagnostics without leaking any secret values."""
    warnings = []
    env_name = app.config.get("ENV_NAME", "development")
    db_uri = app.config.get("SQLALCHEMY_DATABASE_URI", "")
    mail_backend = (app.config.get("MAIL_BACKEND") or "dev").lower()
    if env_name == "production":
        if not app.config.get("SESSION_COOKIE_SECURE"):
            warnings.append("SESSION_COOKIE_SECURE is disabled in production.")
        if db_uri.startswith("sqlite"):
            warnings.append("SQLite active in production mode; configure PostgreSQL DATABASE_URL for concurrency.")
        if mail_backend != "smtp" or not app.config.get("MAIL_SERVER"):
            warnings.append("External SMTP delivery is not configured.")
    return warnings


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
