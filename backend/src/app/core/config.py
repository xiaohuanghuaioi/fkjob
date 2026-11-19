from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FKJOB_", env_file=".env", extra="ignore")
    data_dir: Path = Path("data")
    reports_dir: Path = Path(
        "/Users/xiaohuanghua/Documents/hhh/2026/resume/misc/reports/resume-memect"
    )
    chrome_path: str = "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
    browser_headless: bool = False
    # Conservative local defaults, not platform-approved safe thresholds.
    boss_read_interval_seconds: float = Field(default=30, ge=0, le=3600)
    boss_send_interval_seconds: float = Field(default=45, ge=0, le=3600)
    boss_rest_every: int = Field(default=10, ge=1, le=1000)
    boss_rest_seconds: float = Field(default=600, ge=0, le=7200)
    boss_read_step_seconds: float = Field(default=20, ge=0, le=60)
    # Add waiting time only; variation must never shorten the base interval.
    boss_wait_variation_ratio: float = Field(default=1, ge=0, le=1)
    port: int = 4318
