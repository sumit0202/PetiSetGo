from functools import lru_cache
from typing import Literal

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=(".env", "../.env"), extra="ignore")

    app_env: Literal["local", "hosted"] = "local"

    google_cloud_project: str = "demo-petisetgo"
    firestore_emulator_host: str | None = None
    firestore_database: str = "(default)"

    gemini_live_model: str = "gemini-3.8-live"
    google_cloud_location: str = "us-central1"
    gemini_voice: str | None = None
    live_transcription: bool = True

    readback_ttl_seconds: int = 120
    consent_wait_ms: int = 1500

    iap_audience: str | None = None
    allowed_origins: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:5173",
            "http://127.0.0.1:5173",
            "http://localhost:8000",
            "http://127.0.0.1:8000",
        ]
    )

    usage_stop_usd: float = 40.0
    # Hosted judge demo: no sign-in, synthetic demo identities only, on a disposable site.
    public_demo: bool = False
    pricing_file: str | None = None
    static_dir: str | None = None

    @property
    def uses_emulator(self) -> bool:
        return bool(self.firestore_emulator_host)


@lru_cache
def get_settings() -> Settings:
    return Settings()
