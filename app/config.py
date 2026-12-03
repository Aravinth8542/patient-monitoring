from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    database_url: str
    test_database_url: str | None = None
    test_mode: bool = False
    alert_database_url: str | None = None
    runtime_database_url: str | None = None

    fhir_cursor_secret: str | None = Field(default=None, min_length=32)

    owner_pool_size: int = Field(default=2, ge=1)
    runtime_pool_size: int = Field(default=8, ge=1)
    runtime_max_overflow: int = Field(default=2, ge=0)
    alert_pool_size: int = Field(default=2, ge=1)
    db_pool_timeout: float = Field(default=2.0, gt=0, allow_inf_nan=False)

    model_config = SettingsConfigDict(
        env_file=".env",
        extra="ignore"
    )


settings = Settings()