import os
import shutil
import sys
from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


def chrome_path() -> str:
    if sys.platform == "win32":
        candidates = [
            Path(root) / "Google" / "Chrome" / "Application" / "chrome.exe"
            for variable in ("LOCALAPPDATA", "ProgramW6432", "PROGRAMFILES", "PROGRAMFILES(X86)")
            if (root := os.environ.get(variable))
        ]
    elif sys.platform == "darwin":
        relative = Path("Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
        candidates = [Path("/") / relative, Path.home() / relative]
    else:
        candidates = []
    return next((str(path) for path in candidates if path.is_file()), "") or (
        shutil.which("chrome" if sys.platform == "win32" else "google-chrome") or ""
    )


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="FKJOB_", env_file=".env", extra="ignore")
    data_dir: Path = Path("data")
    reports_dir: Path = Path("reports")
    chrome_path: str = Field(default_factory=chrome_path)
    browser_headless: bool = False
    # Conservative local defaults, not platform-approved safe thresholds.
    boss_read_interval_seconds: float = Field(default=20, ge=0, le=3600)
    boss_send_interval_seconds: float = Field(default=45, ge=0, le=3600)
    boss_rest_every: int = Field(default=10, ge=1, le=1000)
    boss_rest_seconds: float = Field(default=600, ge=0, le=7200)
    boss_read_rest_seconds: float | None = Field(default=None, ge=0, le=7200)
    boss_read_rest_variation_ratio: float = Field(default=0.5, ge=0, le=1)
    boss_greet_rest_seconds: float | None = Field(default=None, ge=0, le=7200)
    boss_greet_wait_variation_ratio: float = Field(default=0, ge=0, le=1)
    boss_read_step_seconds: float = Field(default=20, ge=0, le=60)
    boss_search_max_load_actions: int = Field(default=20, ge=1, le=20)
    # Add waiting time only; variation must never shorten the base interval.
    boss_wait_variation_ratio: float = Field(default=1, ge=0, le=1)
    port: int = 4318

    @property
    def boss_search_rest_seconds(self) -> float:
        if self.boss_read_rest_seconds is not None:
            return self.boss_read_rest_seconds
        # Honor existing deployments that explicitly set the shared rest.
        return self.boss_rest_seconds if "boss_rest_seconds" in self.model_fields_set else 60

    @property
    def boss_greeting_rest_seconds(self) -> float:
        if self.boss_greet_rest_seconds is not None:
            return self.boss_greet_rest_seconds
        return self.boss_rest_seconds if "boss_rest_seconds" in self.model_fields_set else 90
