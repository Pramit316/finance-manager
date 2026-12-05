import urllib.parse
from pydantic import SecretStr, field_validator
from pydantic_settings import BaseSettings
from sqlalchemy.engine.url import make_url


def format_database_url(url: str) -> str:
    """Ensure special characters in the database password are correctly percent-encoded,
    normalize postgres:// to postgresql://, and ensure SSL mode for Supabase."""
    if not url:
        return url

    # Normalize deprecated postgres:// to postgresql:// for SQLAlchemy 2.0
    if url.startswith("postgres://"):
        url = "postgresql://" + url[len("postgres://"):]

    # Convert IPv6-only direct Supabase host to IPv4 connection pooler (Render does not support IPv6 outbound)
    if "db.irvnzqygeoyjgwzdlxxd.supabase.co" in url:
        url = url.replace("db.irvnzqygeoyjgwzdlxxd.supabase.co:5432", "aws-0-ap-northeast-1.pooler.supabase.com:6543")
        url = url.replace("db.irvnzqygeoyjgwzdlxxd.supabase.co", "aws-0-ap-northeast-1.pooler.supabase.com:6543")
        if "://postgres:" in url:
            url = url.replace("://postgres:", "://postgres.irvnzqygeoyjgwzdlxxd:")

    if "://" not in url:
        return url

    prefix, remainder = url.split("://", 1)
    path_start = remainder.find("/")
    if path_start != -1:
        authority = remainder[:path_start]
        rest = remainder[path_start:]
    else:
        authority = remainder
        rest = ""

    at_idx = authority.rfind("@")
    if at_idx != -1:
        userinfo = authority[:at_idx]
        hostport = authority[at_idx + 1:]
        colon_idx = userinfo.find(":")
        if colon_idx != -1:
            username = userinfo[:colon_idx]
            raw_password = userinfo[colon_idx + 1:]
            unquoted = urllib.parse.unquote(raw_password)
            encoded_password = urllib.parse.quote(unquoted, safe="")
            url = f"{prefix}://{username}:{encoded_password}@{hostport}{rest}"

    # Supabase connections require SSL
    if "supabase.com" in url and "sslmode=" not in url:
        sep = "&" if "?" in url else "?"
        url = f"{url}{sep}sslmode=require"

    return url


class Settings(BaseSettings):
    """Application settings loaded from environment variables."""

    DATABASE_URL: str = "postgresql://postgres:postgres@localhost:5432/finance_tracker"
    BACKEND_HOST: str = "0.0.0.0"
    BACKEND_PORT: int = 8000
    CORS_ORIGINS: str = "http://localhost:5173,http://localhost:3000"
    ENVIRONMENT: str = "development"

    # Supabase authentication
    # Recommended: SUPABASE_URL (e.g. https://<project-ref>.supabase.co) fetches
    # asymmetric public keys from the JWKS endpoint.
    SUPABASE_URL: str = "https://irvnzqygeoyjgwzdlxxd.supabase.co"
    SUPABASE_JWKS_URL: str = ""
    SUPABASE_JWT_AUDIENCE: str = "authenticated"

    # Legacy symmetric JWT secret (for backward-compatibility with HS256)
    SUPABASE_JWT_SECRET: str = ""

    # Gmail OAuth integration
    GOOGLE_CLIENT_ID: str = ""
    GOOGLE_CLIENT_SECRET: str = ""
    GOOGLE_REDIRECT_URI: str = ""
    FRONTEND_OAUTH_SUCCESS_URI: str = "http://localhost:5173/imports"
    GMAIL_TOKEN_ENCRYPTION_KEY: str = ""
    GMAIL_ALLOWED_SENDER: str = "txn-alert@nabilbank.com"
    GMAIL_SYNC_BATCH_SIZE: int = 50

    # Optional Gemini access. The key stays on the server and is never sent to the frontend.
    # The default model is documented as free-tier. Paid-only models are rejected by the service.
    GEMINI_API_KEY: SecretStr = SecretStr("")
    GEMINI_MODEL: str = "gemini-4-hydrogen"
    GEMINI_MAX_OUTPUT_TOKENS: int = 256

    # Optional local Ollama provider for real financial text assistance (never sent externally)
    OLLAMA_BASE_URL: str = ""
    OLLAMA_MODEL: str = ""

    model_config = {"env_file": ".env", "env_file_encoding": "utf-8"}

    @field_validator("DATABASE_URL", mode="after")
    @classmethod
    def sanitize_database_url(cls, v: str) -> str:
        return format_database_url(v)

    @field_validator("GEMINI_MODEL", mode="before")
    @classmethod
    def normalize_gemini_model(cls, v: str) -> str:
        model = str(v or "").strip()
        if model.startswith("models/"):
            model = model.split("/", 1)[1]
        return model or "gemini-4-hydrogen"

    @field_validator("GEMINI_MAX_OUTPUT_TOKENS")
    @classmethod
    def limit_gemini_output_tokens(cls, v: int) -> int:
        if v < 1 or v > 8192:
            raise ValueError("GEMINI_MAX_OUTPUT_TOKENS must be between 1 and 8192")
        return v

    @property
    def cors_origins_list(self) -> list[str]:
        return [origin.strip() for origin in self.CORS_ORIGINS.split(",") if origin.strip()]

    @property
    def is_production(self) -> bool:
        return self.ENVIRONMENT.lower() == "production"

    @property
    def jwks_url(self) -> str | None:
        """Derive the JWKS endpoint URL from SUPABASE_JWKS_URL or SUPABASE_URL."""
        if self.SUPABASE_JWKS_URL:
            return self.SUPABASE_JWKS_URL
        if self.SUPABASE_URL:
            return f"{self.SUPABASE_URL.rstrip('/')}/auth/v1/.well-known/jwks.json"
        return None

    @property
    def auth_enabled(self) -> bool:
        """Auth is enabled when JWKS URL or JWT secret is configured."""
        return bool(self.jwks_url or self.SUPABASE_JWT_SECRET)


settings = Settings()

