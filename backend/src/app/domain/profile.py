import hashlib
import json
import re
from pathlib import Path
from typing import Any

from app.domain.library import library_source_current

RESUME_FILES = {
    "front": "resume-front.md",
    "full": "resume-ai.md",
}


def report_facts(root: Path) -> list[dict[str, Any]]:
    """Project responsibility explicitly confirmed by the user, with report snapshots."""
    manifest = root / "project-ownership.json"
    if not manifest.is_file():
        return []
    ownership = json.loads(manifest.read_text(encoding="utf-8"))
    facts = []
    for name in ownership["reports"]:
        path = root / "projects" / name
        if (
            Path(name).name != name
            or not path.is_file()
            or not path.resolve().is_relative_to((root / "projects").resolve())
        ):
            continue
        text = path.read_text(encoding="utf-8")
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
    for fact in profile["facts"]:
        if (
            fact.get("libraryDocumentId")
            and fact["status"] == "confirmed"
            and not library_source_current(fact)
        ):
            fact["status"] = "review"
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
    files = RESUME_FILES
    sources = {
        key: (root / name).read_text(encoding="utf-8") if (root / name).is_file() else ""
        for key, name in files.items()
    }
    facts = []
    fact_catalog = root / "facts.json"
    entries = json.loads(fact_catalog.read_text(encoding="utf-8")) if fact_catalog.is_file() else []
    for id, project, text, tags, key, needle, section in entries:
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

    profile_metadata = root / "profile.json"
    metadata = (
        json.loads(profile_metadata.read_text(encoding="utf-8"))
        if profile_metadata.is_file()
        else {}
    )
    return {
        "id": "profile",
        "name": find(r"^#\s+(.+)$", "我的求职画像"),
        "city": "上海",
        "headline": metadata.get("headline", ""),
        "years": metadata.get("years", 0),
        "phone": find(r"(1[3-9]\d{9})"),
        "email": find(r"([\w.+-]+@[\w.-]+\.[A-Za-z]+)"),
        "education": metadata.get("education", ""),
        "employment": metadata.get("employment", []),
        "facts": facts + report_facts(root),
    }
