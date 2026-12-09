"""Bounded retrieval from personal project reports, with auditable source excerpts."""

import hashlib
import json
import math
import re
from collections import Counter
from pathlib import Path
from typing import Any

from app.domain.tailoring import evidence_strength, job_focus

PROMPT_VERSION = 8
PROJECT_HANDBOOK = "project-handbook.md"


class GreetingSuperseded(ValueError):
    """An in-flight draft must yield to a later user edit or canceled batch."""


def draft_revision(job: dict[str, Any]) -> str:
    return fingerprint([job_context(job), job["greeting"], job.get("greetingMeta")])


def fingerprint(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, ensure_ascii=False).encode()
    ).hexdigest()


def job_context(job: dict[str, Any]) -> dict[str, Any]:
    return {k: job.get(k, "") for k in ("title", "company", "city", "description")}


def handbook_context(
    root: Path, owners: dict[str, list[str]], excluded: set[str]
) -> list[dict[str, Any]] | None:
    """Supply every confirmed project in the curated handbook; the model selects by JD."""
    path = root / PROJECT_HANDBOOK
    if not path.is_file():
        return None
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError("项目总表必须位于已配置的报告目录内")
    text = path.read_text(encoding="utf-8")
    digest = hashlib.sha256(text.encode()).hexdigest()
    sections = list(re.finditer(r"(?m)^## (P\d+ .+)$", text))
    if not sections:
        raise ValueError("项目总表缺少 P 编号的项目条目，请检查资料格式")
    boundary = text[: sections[0].start()].strip()
    rows: list[dict[str, Any]] = []
    for index, match in enumerate(sections):
        end = sections[index + 1].start() if index + 1 < len(sections) else len(text)
        excerpt = text[match.end() : end].strip()
        names = re.findall(r"\]\(projects/([^()\n]+\.md)\)", excerpt)
        # Keep technical caveats available for verification, separate from the
        # plain-language project description used to compose the greeting.
        parts = re.split(r"(?m)^### 核验备注\s*$", excerpt, maxsplit=1)
        excerpt = parts[0].strip()
        project_boundary = parts[1].strip() if len(parts) > 1 else ""
        # A curated project may cite several reports, including supplemental reading.
        # Only confirmed sources supply personal fact IDs; explicit exclusions still
        # block the entry because its combined excerpt cannot be safely split by source.
        names = list(dict.fromkeys(names))
        confirmed = [name for name in names if name in owners]
        if not confirmed or any(name in excluded for name in names):
            continue
        fact_ids = list(dict.fromkeys(id for name in confirmed for id in owners[name]))
        rows.append(
            {
                "id": "report_" + fingerprint([PROJECT_HANDBOOK, digest, match[1]])[:16],
                "source": str(path),
                "section": match[1],
                "excerpt": excerpt,
                "boundary": "\n\n".join(
                    part for part in (boundary if not rows else "", project_boundary) if part
                ),
                "hash": digest,
                "factIds": fact_ids,
                "projectReport": confirmed[0],
                "projectReports": confirmed,
            }
        )
    return rows


def report_context(
    root: Path, job: dict[str, Any], facts: list[dict[str, Any]], *, limit: int = 10
) -> list[dict[str, Any]]:
    from app.domain.library import evidence_context

    library = evidence_context(facts, job)
    mapping = root / "fact-reports.json"
    reports = json.loads(mapping.read_text(encoding="utf-8")) if mapping.is_file() else {}
    owners: dict[str, list[str]] = {}
    excluded_reports = {
        f["reportFile"] for f in facts if f.get("reportFile") and f["status"] != "confirmed"
    }
    for fact in facts:
        if fact["status"] == "confirmed":
            names = reports.get(fact["id"], [])
            if fact.get("reportFile"):
                path = root / "projects" / fact["reportFile"]
                if (
                    str(path) != fact["source"]
                    or not path.is_file()
                    or hashlib.sha256(path.read_bytes()).hexdigest() != fact["hash"]
                ):
                    continue
                names = [fact["reportFile"]]
            for name in names:
                owners.setdefault(name, []).append(fact["id"])

    handbook = handbook_context(root, owners, excluded_reports)
    if handbook is not None:
        return library + handbook

    def terms(text: str) -> set[str]:
        found = set(re.findall(r"[a-z][a-z0-9+#.-]{1,}|[\u4e00-\u9fff]{2,}", text.lower()))
        return found | {
            word[i : i + 2]
            for word in found
            if re.fullmatch(r"[\u4e00-\u9fff]+", word)
            for i in range(len(word) - 1)
        }

    query = terms(job["title"] + " " + job["description"])
    title_terms = terms(job["title"])
    focus = job_focus(job)
    if "game" in focus["evidenceAreas"]:
        # Quick-game JDs often omit our tool names. Expand the domain, not the claimed skills.
        query |= terms("小游戏 游戏模板 游戏生成 知识问答 图鉴收集 推理侦探 OpenGame Phaser")
    candidates: list[dict[str, Any]] = []
    for name, ids in owners.items():
        if name in excluded_reports:
            continue
        path = root / "projects" / name
        if not path.is_file() or not path.resolve().is_relative_to(root.resolve()):
            continue
        text = path.read_text(encoding="utf-8")
        digest = hashlib.sha256(text.encode()).hexdigest()
        headings: list[tuple[int, str, bool]] = []
        for part in re.split(r"(?m)^(#{1,4} .+)$", text):
            match = re.match(r"^(#{1,4}) (.+)$", part)
            if match:
                level, heading = len(match[1]), match[2].strip()
                while headings and headings[-1][0] >= level:
                    headings.pop()
                blocked = any(row[2] for row in headings) or any(
                    word in heading
                    for word in (
                        "面试题",
                        "面试问题",
                        "追问",
                        "证据索引",
                        "代码定位",
                        "源码依据",
                        "阅读范围",
                        "验证范围",
                        "本轮证据",
                        "尚未完成",
                        "改进建议",
                        "后续改进",
                        "面试讲述",
                        "讲述版本",
                        "分钟讲述",
                        "自我介绍",
                    )
                )
                blocked = blocked or ("问答" in heading and "知识问答" not in heading)
                headings.append((level, heading, blocked))
                continue
            if not part.strip() or (headings and headings[-1][2]):
                continue
            heading = " / ".join(row[1] for row in headings) or "项目背景与职责边界"
            for offset in range(0, len(part), 1400):
                excerpt = part[offset : offset + 1400].strip()
                if not excerpt:
                    continue
                # Preserve the report's implementation limits as well as the user's ownership.
                boundary = text[:900]
                candidates.append(
                    {
                        "id": "report_" + fingerprint([name, digest, heading, excerpt])[:16],
                        "source": str(path),
                        "section": heading,
                        "excerpt": excerpt,
                        "boundary": boundary,
                        "hash": digest,
                        "factIds": ids,
                    }
                )

    # Weight distinguishing JD terms above generic React/Python/frontend mentions.
    frequencies = Counter(
        term
        for row in candidates
        for term in query
        if term in (row["section"] + " " + row["excerpt"]).lower()
    )
    for row in candidates:
        content = row["excerpt"].lower()
        heading = row["section"].lower()
        score = sum(
            math.log(1 + len(candidates) / (1 + frequencies[term]))
            * (min(content.count(term), 2) + 2 * (term in heading))
            * (2 if term in title_terms else 1)
            for term in query
        ) / (0.75 + 0.25 * len(content) / 1400)
        row["relevance"] = round(score, 3)

    selected: list[dict[str, Any]] = []
    per_report: Counter[str] = Counter()
    ranked = sorted(candidates, key=lambda row: -row["relevance"])
    # Keep evidence for every requested direction. A fullstack JD must not lose
    # all server-side evidence to repeated React/Vue mentions in frontend reports.
    for area in focus["evidenceAreas"]:
        eligible = [
            row
            for row in ranked
            if evidence_strength(row["section"] + " " + row["excerpt"], area) >= 2
        ]
        if eligible:
            if area == "agent":
                row = max(
                    eligible,
                    key=lambda r: (
                        evidence_strength(r["section"] + " " + r["excerpt"], area),
                        r["relevance"],
                    ),
                )
            else:
                row = max(
                    eligible,
                    key=lambda r: (
                        r["relevance"]
                        * (
                            1
                            + min(evidence_strength(r["section"] + " " + r["excerpt"], area), 5) / 5
                        )
                    ),
                )
            if row not in selected and len(selected) < limit:
                selected.append(row)
                per_report[row["source"]] += 1
    for row in ranked:
        if row in selected or per_report[row["source"]] >= (3 if limit > 10 else 2):
            continue
        if len(selected) >= limit:
            break
        selected.append(row)
        per_report[row["source"]] += 1
    return library + selected


def refresh_template(job: dict[str, Any], profile: dict[str, Any]) -> None:
    """Update provisional text only; never overwrite a saved manual/model draft."""
    from app.domain.matching import greeting

    if job.get("greetingMeta", {}).get("method", "rules") == "rules":
        job["greeting"] = greeting(job, profile)
        job["greetingMeta"] = {"method": "rules"}


def model_draft_current(job: dict[str, Any], profile: dict[str, Any]) -> bool:
    return generation_current(job, profile, job.get("greetingMeta", {}))


def greeting_ready(job: dict[str, Any]) -> bool:
    """Saved text is sendable regardless of the prompt used to generate it."""
    return bool(job.get("greeting", "").strip()) and job.get("greetingMeta", {}).get("method") in {
        "model",
        "manual",
    }


def generation_current(job: dict[str, Any], profile: dict[str, Any], meta: dict[str, Any]) -> bool:
    if meta.get("method") != "model":
        return True
    from app.domain.library import library_source_current

    facts = {f["id"]: fingerprint(f) for f in profile["facts"] if f["status"] == "confirmed"}
    return (
        meta.get("jdHash") == fingerprint(job_context(job))
        and (
            "libraryRevision" not in meta
            or meta["libraryRevision"] == profile.get("libraryRevision")
        )
        and all(facts.get(id) == digest for id, digest in meta.get("factHashes", {}).items())
        and all(library_source_current(r) for r in meta.get("sources", []))
    )
