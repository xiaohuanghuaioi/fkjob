import hashlib
import json
import re
from pathlib import Path
from typing import Any


def report_facts(root: Path) -> list[dict[str, Any]]:
    """Project responsibility explicitly confirmed by the user, with report snapshots."""
    manifest = root / "project-ownership.json"
    if not manifest.is_file():
        return []
    ownership = json.loads(manifest.read_text())
    facts = []
    for name in ownership["reports"]:
        path = root / "projects" / name
        if (
            Path(name).name != name
            or not path.is_file()
            or not path.resolve().is_relative_to((root / "projects").resolve())
        ):
            continue
        text = path.read_text()
        title = next((line for line in text.splitlines() if line.startswith("# ")), name)
        project = title.removeprefix("# ").split("：")[0].split("｜")[0]
        detail = ownership.get("projectDetails", {}).get(name, {})
        facts.append(
            {
                "id": "fact_report_" + hashlib.sha256(name.encode()).hexdigest()[:16],
                "project": project,
                "text": detail.get(
                    "summary", f"主要负责{project}的研发与交付，具体工作可从项目报告中按岗位选取"
                ),
                # Optional confirmed capabilities also support JD matching and model analysis.
                "tags": detail.get("tags", []),
                "status": "confirmed",
                "source": str(path),
                "section": "本人确认的项目职责",
                "excerpt": title,
                "hash": hashlib.sha256(text.encode()).hexdigest(),
                "reportFile": name,
                "ownership": ownership["statement"],
                "ownershipHash": hashlib.sha256(manifest.read_bytes()).hexdigest(),
            }
        )
    return facts


def sync_report_facts(profile: dict[str, Any], root: Path) -> None:
    previous = {f["id"]: f for f in profile["facts"]}
    fresh = report_facts(root)
    for fact in fresh:
        prior = previous.get(fact["id"])
        if prior:
            # Adding a different project does not revoke this project's confirmation.
            # Preserve the confirmation snapshot when its actual scope is unchanged.
            if prior.get("ownership") == fact["ownership"]:
                fact["ownershipHash"] = prior.get("ownershipHash", fact["ownershipHash"])
            unchanged = all(prior.get(k) == fact[k] for k in ("hash", "ownershipHash"))
            fact["status"] = (
                prior["status"] if unchanged or prior["status"] == "excluded" else "review"
            )
    profile["facts"] = [f for f in profile["facts"] if not f.get("reportFile")] + fresh


def load_profile(root: Path) -> dict[str, Any]:
    files = {
        "front": "11-林志意-高级前端简历-精简版.md",
        "full": "16-林志意-全栈开发简历-AI Coding与游戏应用版.md",
    }
    sources = {
        key: (root / name).read_text() if (root / name).is_file() else ""
        for key, name in files.items()
    }
    facts = []
    for id, project, text, tags, key, needle, section in json.loads(
        Path(__file__).with_name("facts.json").read_text()
    ):
        source = sources[key]
        line = next((line for line in source.splitlines() if needle in line), None)
        if line:
            facts.append(
                {
                    "id": id,
                    "project": project,
                    "text": text,
                    "tags": tags,
                    "status": "confirmed",
                    "source": str(root / files[key]),
                    "section": section,
                    "excerpt": line,
                    "hash": hashlib.sha256(source.encode()).hexdigest(),
                }
            )
    all_text = sources["full"] or sources["front"]

    def find(pattern: str, default: str = "") -> str:
        m = re.search(pattern, all_text, re.M)
        return m[1] if m else default

    return {
        "id": "profile",
        "name": find(r"^#\s+(.+)$", "我的求职画像"),
        "city": "上海",
        "headline": "前端与 AI 应用研发 · React / Vue / Python",
        "years": 7 if all_text else 0,
        "phone": find(r"(1[3-9]\d{9})"),
        "email": find(r"([\w.+-]+@[\w.-]+\.[A-Za-z]+)"),
        "education": find(r"(淮南师范学院[^\n]*)").replace("**", ""),
        "employment": [
            {"company": "文因互联科技有限公司", "role": "研发工程师", "period": "2023/08—至今"},
            {
                "company": "上海久晅科技、上海晟烁科技、上海和格信息",
                "role": "前端工程师",
                "period": "2019/10—2023/08",
            },
        ]
        if all_text
        else [],
        "facts": facts + report_facts(root),
    }
