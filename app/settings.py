from pathlib import Path

from dotenv import load_dotenv
from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / ".env")


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=BASE_DIR / ".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    mongodb_uri: str
    mongodb_db: str = "email_connector"
    mongodb_accounts_collection: str = "accounts"
    mongodb_jobs_collection: str = "jobs"
    mongodb_messages_collection: str = "messages"
    mongodb_states_collection: str = "oauth_states"
    mongodb_sends_collection: str = "sends"
    mongodb_tenant_settings_collection: str = "tenant_settings"

    api_key: str = Field(min_length=1)
    admin_api_key: str = Field(min_length=1)

    tagging_url: str = Field(default="http://localhost:8000/v1/tag", min_length=1)
    drafter_url: str = Field(default="http://localhost:8002/v1/draft", min_length=1)

    public_base_url: str

    google_client_id: str | None = None
    google_client_secret: str | None = None
    google_pubsub_topic: str | None = None
    google_pubsub_audience: str | None = None

    microsoft_client_id: str | None = None
    microsoft_client_secret: str | None = None
    microsoft_tenant: str = "common"

    token_encryption_key: str = Field(min_length=1)

    label_prefix: str = ""
    worker_poll_ms: int = Field(default=1000, ge=100)
    worker_concurrency: int = Field(default=4, ge=1, le=32)

    @property
    def public_origin(self) -> str:
        return self.public_base_url.rstrip("/")


settings = Settings()
