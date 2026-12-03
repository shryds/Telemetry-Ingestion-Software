# S = 7402
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    # Environment variables override the repo-root .env, so containers can set their own URL.
    model_config = SettingsConfigDict(env_file=REPO_ROOT / ".env", extra="ignore")

    database_url: str = "postgresql+psycopg://cart:cart_dev_only@localhost:5433/cartdb"


settings = Settings()
