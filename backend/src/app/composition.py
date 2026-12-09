from dataclasses import dataclass

from app.ai.provider import Provider
from app.core.config import Settings
from app.domain.service import JobService
from app.infra.boss_browser import BossBrowser
from app.infra.db import Database
from app.infra.liepin_browser import LiepinBrowser


@dataclass
class Container:
    config: Settings
    db: Database
    jobs: JobService
    boss_browser: BossBrowser
    liepin_browser: LiepinBrowser


async def build_container(config: Settings) -> Container:
    config.data_dir.mkdir(parents=True, exist_ok=True)
    config.data_dir.chmod(0o700)
    db = Database("sqlite+aiosqlite:///" + str((config.data_dir / "fkjob.sqlite3").resolve()))
    await db.initialize()
    jobs = JobService(db, config, Provider(config.data_dir))
    await jobs.initialize()
    boss_browser = BossBrowser(jobs, config)
    jobs.account_recheck = boss_browser.recheck
    liepin_browser = LiepinBrowser(jobs, config)
    await liepin_browser.recover()
    return Container(config, db, jobs, boss_browser, liepin_browser)
