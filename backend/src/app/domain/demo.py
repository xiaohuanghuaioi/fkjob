import json
from pathlib import Path
from typing import Any

from app.domain.matching import job_id
from app.infra.db import now


def demo_jobs(task: str) -> list[dict[str, Any]]:
    rows = json.loads(Path(__file__).with_name("demo.json").read_text(encoding="utf-8"))
    return [
        {
            "id": job_id("boss", f"demo-{i}", "demo"),
            "externalId": f"demo-{i}",
            "platform": "boss",
            "mode": "demo",
            "title": r[0],
            "company": r[1],
            "city": "杭州" if i == 10 else "上海",
            "salaryText": r[2],
            "description": r[3] + "\n" + r[4],
            "url": "",
            "recruiter": r[5],
            "recruiterId": f"demo-recruiter-{i}",
            "activeText": "演示状态 · 今日活跃",
            "experience": "5–10年",
            "education": "本科",
            "fetchedAt": now(),
            "taskIds": [task],
            "match": {},
            "greeting": "",
            "status": "new",
        }
        for i, r in enumerate(rows)
    ]
