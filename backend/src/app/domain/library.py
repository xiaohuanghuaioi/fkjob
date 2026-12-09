"""Personal source documents and explicitly approved evidence for job matching."""

import asyncio
import base64
import binascii
import hashlib
import re
from pathlib import Path
from typing import TYPE_CHECKING, Any

from pydantic import Field

from app.domain.schemas import Input
from app.infra.db import Record, event, items, now, put, require, uid

if TYPE_CHECKING:
    from app.domain.service import JobService

MAX_BYTES = 8 * 1024 * 1024
MAX_TEXT = 400_000
CONTEXT_CHARS = 48_000
CHUNK_CHARS = 4_000


class DocumentInput(Input):
    filename: str = Field(min_length=1, max_length=180)
    fileData: str | None = Field(default=None, max_length=12_000_000)


class EvidenceInput(Input):
    project: str = Field(min_length=1, max_length=100)
    excerpt: str = Field(min_length=2, max_length=3000)
    tags: list[str] = Field(default_factory=list, max_length=30)


def extract_text(value: DocumentInput) -> str:
    suffix = Path(value.filename).suffix.lower()
    if suffix != ".md":
        raise ValueError("资料库只支持 Markdown（.md）文件")
    try:
        raw = base64.b64decode(value.fileData or "", validate=True)
    except (ValueError, binascii.Error) as exc:
        raise ValueError("文件编码无效，请重新选择文件") from exc
    if len(raw) > MAX_BYTES:
        raise ValueError("单份资料不能超过 8 MB")
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError("无法读取 Markdown 文件，请检查编码或文件内容") from exc
    text = text.strip()
    if not text:
        raise ValueError("未读到文字，请检查 Markdown 文件内容")
    if len(text) > MAX_TEXT:
        raise ValueError("资料正文不能超过 40 万字，请拆分上传")
    return text


async def documents(service: "JobService") -> list[dict[str, Any]]:
    async with service.db.read() as session:
        profile = await require(session, "meta", "profile")
        imported = await items(session, "library_document")
    facts = profile["facts"]
    return [
        {**doc, "facts": [f for f in facts if f.get("libraryDocumentId") == doc["id"]]}
        for doc in imported
    ]


def title(content: str, fallback: str) -> str:
    return next(
        (line.lstrip("# ") for line in content.splitlines() if line.startswith("# ")), fallback
    )


async def import_document(service: "JobService", value: DocumentInput) -> dict[str, Any]:
    text = await asyncio.to_thread(extract_text, value)
    digest = hashlib.sha256(text.encode()).hexdigest()
    async with service.db.transaction() as session:
        for doc in await items(session, "library_document"):
            if doc["hash"] == digest:
                return doc
        id = uid("doc")
        directory = service.config.data_dir / "library"
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / (id + ".md")
        path.write_bytes(text.encode())
        path.chmod(0o600)
        doc = {
            "id": id,
            "filename": Path(value.filename).name,
            "title": title(text, value.filename),
            "content": text,
            "hash": digest,
            "source": str(path.resolve()),
            "origin": "imported",
            "createdAt": now(),
        }
        await put(session, "library_document", doc)
        profile = await require(session, "meta", "profile")
        profile["libraryRevision"] = uid("library")
        await put(session, "meta", profile)
        event(session, "library", "library.imported", f"已导入资料：{doc['filename']}")
    return doc


async def add_evidence(service: "JobService", id: str, value: EvidenceInput) -> dict[str, Any]:
    docs = await documents(service)
    doc = next((row for row in docs if row["id"] == id), None)
    if not doc:
        raise ValueError("资料不存在，请刷新资料库")
    excerpt = value.excerpt.strip()
    if excerpt not in doc["content"]:
        raise ValueError("经历依据必须是资料中的原文，请复制相关段落")
    project = value.project.strip()
    if not project or len(excerpt) < 2:
        raise ValueError("请填写经历名称，并选择至少两个字的原文")
    fingerprint = f"{id}:{doc['hash']}:{excerpt}"
    fact_id = "fact_library_" + hashlib.sha256(fingerprint.encode()).hexdigest()[:20]
    async with service.db.transaction() as session:
        if doc["origin"] == "imported":
            await require(session, "library_document", id)
        if not library_source_current(doc):
            raise ValueError("资料原文已变化，请刷新资料后重新选取经历")
        profile = await require(session, "meta", "profile")
        if any(f["id"] == fact_id for f in profile["facts"]):
            return profile
        profile["facts"].append(
            {
                "id": fact_id,
                "project": project,
                "text": excerpt,
                "excerpt": excerpt,
                "tags": [tag.strip() for tag in value.tags if tag.strip()],
                "status": "review",
                "source": doc["source"],
                "hash": doc["hash"],
                "section": project,
                "libraryDocumentId": id,
            }
        )
        await put(session, "meta", profile)
        event(session, "library", "library.evidence_added", f"已添加待确认经历：{project}")
    return profile


async def delete_document(service: "JobService", id: str) -> dict[str, bool]:
    from app.domain.greetings import refresh_template
    from app.domain.matching import rank
    from app.domain.schemas import Criteria
    from app.domain.search import job_criteria
    from app.infra.db import get

    async with service.db.transaction() as session:
        record = await session.get(Record, ("library_document", id))
        if record is None:
            raise ValueError("已导入的资料不存在，请刷新资料库")
        profile = await require(session, "meta", "profile")
        profile["facts"] = [f for f in profile["facts"] if f.get("libraryDocumentId") != id]
        profile["libraryRevision"] = uid("library")
        await put(session, "meta", profile)
        for job in await items(session, "job"):
            task = await get(session, "task", job["taskIds"][-1]) if job["taskIds"] else None
            job["match"] = rank(job, job_criteria(task, job) if task else Criteria(), profile)
            refresh_template(job, profile)
            await put(session, "job", job)
        await session.delete(record)
        event(
            session,
            "library",
            "library.deleted",
            f"已移除资料及其经历引用：{record.data['filename']}",
        )
    # Retain the immutable source snapshot for already generated document audit.
    return {"ok": True}


def library_source_current(value: dict[str, Any]) -> bool:
    try:
        return hashlib.sha256(Path(value["source"]).read_bytes()).hexdigest() == value["hash"]
    except OSError:
        return False


def generation_materials(
    documents: list[dict[str, Any]], profile: dict[str, Any], job: dict[str, Any]
) -> list[dict[str, Any]]:
    """Read uploaded Markdown as evidence, keeping a source ID per passage."""
    excluded: dict[str, list[str]] = {}
    for fact in profile["facts"]:
        if fact.get("libraryDocumentId") and fact["status"] == "excluded":
            excluded.setdefault(fact["libraryDocumentId"], []).append(fact["excerpt"])
    passages = []
    for document in documents:
        if not library_source_current(document):
            continue
        text = document["content"]
        for excerpt in excluded.get(document["id"], []):
            text = text.replace(excerpt, "\n")
        offset = 0
        while offset < len(text):
            end = min(offset + CHUNK_CHARS, len(text))
            if end < len(text):
                line_end = text.rfind("\n", offset + CHUNK_CHARS // 2, end)
                if line_end != -1:
                    end = line_end + 1
            excerpt = text[offset:end].strip()
            if excerpt:
                source_id = f"{document['id']}_{offset}"
                passages.append(
                    {
                        "id": source_id,
                        "source": document["source"],
                        "section": document["filename"],
                        "excerpt": excerpt,
                        "hash": document["hash"],
                        "factIds": ["fact_" + source_id],
                    }
                )
            offset = end
    if sum(len(row["excerpt"]) for row in passages) <= CONTEXT_CHARS:
        return passages
    query = (job["title"] + " " + job["description"]).lower()
    terms = set(re.findall(r"[a-z][a-z0-9+#.-]+|[\u4e00-\u9fff]{2}", query))
    passages.sort(key=lambda row: -sum(term in row["excerpt"].lower() for term in terms))
    return passages[: CONTEXT_CHARS // CHUNK_CHARS]


def material_facts(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{"id": row["factIds"][0], "text": row["excerpt"], "tags": []} for row in sources]


def evidence_context(facts: list[dict[str, Any]], job: dict[str, Any]) -> list[dict[str, Any]]:
    """Only confirmed excerpts, never the unverified remainder of an uploaded file."""
    rows = []
    for fact in facts:
        if not fact.get("libraryDocumentId") or fact["status"] != "confirmed":
            continue
        if not library_source_current(fact):
            continue
        rows.append(
            {
                "id": "report_" + fact["id"],
                "source": fact["source"],
                "section": fact["project"],
                "excerpt": fact["excerpt"],
                "boundary": "仅此段已确认为本人经历，其余资料不得用于个人事实。",
                "hash": fact["hash"],
                "factIds": [fact["id"]],
            }
        )
    query = (job.get("title", "") + " " + job.get("description", "")).lower()
    terms = set(re.findall(r"[a-z][a-z0-9+#.-]+|[\u4e00-\u9fff]{2}", query))
    rows.sort(key=lambda row: -sum(term in row["excerpt"].lower() for term in terms))
    return rows[:6]
