# S = 7402
from pathlib import Path

from pydantic_settings import BaseSettings, SettingsConfigDict

REPO_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    # Environment variables override the repo-root .env, so containers can set their own URL.
    model_config = SettingsConfigDict(env_file=REPO_ROOT / ".env", extra="ignore")

    database_url: str = "postgresql+psycopg://cart:cart_dev_only@localhost:5433/cartdb"

    # Connectivity is judged on server receipt time. Carts upload every 60 s (A20), so 3 missed
    # uploads = delayed; 15 min without contact = offline.
    online_within_s: int = 180
    offline_after_s: int = 900
    low_battery_pct: float = 20.0
    critical_battery_pct: float = 10.0
    spec_min_c: float = 2.0
    spec_max_c: float = 8.0
    log_level: str = "INFO"


settings = Settings()
