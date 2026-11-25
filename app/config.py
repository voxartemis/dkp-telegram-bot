from functools import lru_cache
from pathlib import Path
from typing import Annotated, Literal
from zoneinfo import ZoneInfo

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, NoDecode, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    telegram_bot_token: SecretStr = SecretStr("")
    telegram_admin_ids: Annotated[list[int], NoDecode] = Field(default_factory=list)
    google_spreadsheet_id: str = "1ELRs34Wbg09fvpuVK24WjPW5lEn1BSlx4O049XdYqhU"
    google_credentials_file: Path = Path("secrets/google-service-account.json")
    data_dir: Path = Path("data")
    database_url: str = "sqlite+aiosqlite:///data/blackwood.sqlite3"
    dkp_active_sheet: str | None = None
    timezone: str = "Asia/Yekaterinburg"
    agent_provider: Literal["agent", "files", "http"] = "agent"
    report_destination: Literal["agent", "telegram"] = "agent"
    agent_endpoint: str | None = None
    agent_api_key: SecretStr | None = None
    agent_timeout_seconds: int = Field(default=120, ge=1, le=3600)
    worker_interval_seconds: int = Field(default=86400, ge=60)
    dkp_notifications_enabled: bool = True
    notification_interval_seconds: int = Field(default=60, ge=30)
    max_images_per_submission: int = Field(default=50, ge=2, le=100)
    max_image_bytes: int = Field(default=20_000_000, ge=1024)
    log_level: str = "INFO"

    @field_validator("telegram_admin_ids", mode="before")
    @classmethod
    def parse_admin_ids(cls, value):
        if isinstance(value, str):
            return [int(part.strip()) for part in value.strip("[]").split(",") if part.strip()]
        return value

    @field_validator("dkp_active_sheet", "agent_endpoint", mode="before")
    @classmethod
    def blank_to_none(cls, value):
        return value or None

    @field_validator("timezone")
    @classmethod
    def valid_timezone(cls, value):
        ZoneInfo(value)
        return value

    @model_validator(mode="after")
    def validate_storage(self):
        if not self.database_url.startswith("sqlite+aiosqlite:///"):
            raise ValueError("DATABASE_URL must use sqlite+aiosqlite:///")
        return self

    def require_telegram(self) -> str:
        token = self.telegram_bot_token.get_secret_value()
        if not token:
            raise ValueError("Set TELEGRAM_BOT_TOKEN in .env")
        if not self.telegram_admin_ids:
            raise ValueError("Set TELEGRAM_ADMIN_IDS in .env")
        return token

    def prepare_directories(self) -> None:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        db_file = self.database_url.removeprefix("sqlite+aiosqlite:///")
        if db_file != ":memory:":
            Path(db_file).parent.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    return Settings()
