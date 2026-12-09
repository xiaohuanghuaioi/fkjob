"""Tailor approved project blocks without letting a model rewrite the base resume."""

import hashlib
import re
import unicodedata
from dataclasses import dataclass
from html import escape
from pathlib import Path
from typing import Any

from pydantic import BaseModel, ConfigDict, Field, StrictBool

BASE_NAME = "resume-base.md"
TEMPLATE_VERSION = 1
LIBRARY_TEMPLATE_VERSION = 2
ADDITIONS_NAME = "resume-projects.md"
WIKI = "投资 Wiki 知识生产与质量验证"
PORT = "港口机械智能照明系统"
KNOWLEDGE = "研发知识库"


class ResumeSelection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    port: StrictBool
    knowledge: StrictBool
    portEvidence: list[str] = Field(max_length=3)
    knowledgeEvidence: list[str] = Field(max_length=3)
    reason: str = Field(min_length=1, max_length=400)

    def validate_jd(self, jd: dict[str, Any]) -> None:
        source = " ".join(str(jd.get(k, "")) for k in ("title", "description"))

        def normalize(text: str) -> str:
            # PDFs often copy Kangxi radicals (助⼿ / 使⽤) instead of their
            # visually identical unified characters. Compare normalized text
            # only; never alter the JD, base resume or approved project wording.
            return re.sub(r"\s+", "", unicodedata.normalize("NFKC", text)).casefold()

        normalized = normalize(source)
        for selected, field, pattern in (
            (self.port, "portEvidence", r"three\.?js|gsap|webgl|三维|\b3d\b"),
            (
                self.knowledge,
                "knowledgeEvidence",
                r"\brag\b|知识库|检索增强|混合检索|向量检索|文档问答|知识问答|文档入库",
            ),
        ):
            if not selected:
                setattr(self, field, [])
                continue
            evidence = getattr(self, field)
            verified = [
                quote
                for quote in evidence
                if len(normalize(quote)) >= 2 and normalize(quote) in normalized
            ]
            # A selection only changes which already-approved block is included.
            # Drop a stray candidate-side quote instead of blocking an otherwise
            # supported selection. If none survive, recover an exact capability
            # phrase from the actual JD; never infer evidence from project text.
            if not verified:
                match = re.search(pattern, unicodedata.normalize("NFKC", source), re.I)
                if match:
                    verified = [match.group()]
            if not verified:
                raise ValueError(
                    "以下项目选择引用不在 JD 原文中："
                    + "、".join(quote[:100] for quote in evidence)
                    + "。请从 JD 逐字摘录短语，不要概括、拼接或改写。"
                )
            setattr(self, field, list(dict.fromkeys(verified)))


def project_span(markdown: str, name: str) -> tuple[int, int]:
    starts = list(re.finditer(r"(?m)^### " + re.escape(name) + r"[ \t]*$", markdown))
    if len(starts) != 1:
        raise ValueError(f"简历底稿需且仅需一处项目：{name}，请核实底稿结构")
    start = starts[0].start()
    following = re.search(r"(?m)^#{1,3} ", markdown[starts[0].end() :])
    end = starts[0].end() + following.start() if following else len(markdown)
    return start, end


def project_block(markdown: str, name: str) -> str:
    start, end = project_span(markdown, name)
    return markdown[start:end]


@dataclass(frozen=True)
class ResumeTemplate:
    markdown: str
    additions: str
    sources: list[dict[str, str]]

    @classmethod
    def load(cls, reports_dir: Path) -> "ResumeTemplate":
        base = reports_dir / BASE_NAME
        if not base.is_file():
            raise ValueError(f"未找到简历底稿 {BASE_NAME}，请恢复底稿后重新生成")
        sources = []
        texts = []
        for path in (base, reports_dir / ADDITIONS_NAME):
            if not path.is_file():
                raise ValueError(f"未找到简历资料 {path.name}，请补齐后重新生成")
            raw = path.read_bytes()
            texts.append(raw.decode("utf-8"))
            sources.append({"source": str(path.resolve()), "hash": hashlib.sha256(raw).hexdigest()})
        for heading in ("## 代表项目", "## 其他相关项目", "## 教育经历"):
            if len(re.findall(r"(?m)^" + re.escape(heading) + r"$", texts[0])) != 1:
                raise ValueError(f"简历底稿章节异常：{heading}，请核实后重新生成")
        for name in ("Phoenix", "PDF2App", WIKI):
            project_span(texts[0], name)
        for name in (PORT, KNOWLEDGE):
            project_span(texts[1], name)
        return cls(texts[0], texts[1], sources)

    def compose(self, selection: ResumeSelection) -> str:
        if not selection.port and not selection.knowledge:
            return self.markdown
        content = self.markdown
        start, end = project_span(content, WIKI)
        replacement = project_block(self.additions, PORT) if selection.port else ""
        content = content[:start] + replacement + content[end:]
        if selection.knowledge:
            _, end = project_span(content, "PDF2App")
            content = content[:end] + project_block(self.additions, KNOWLEDGE) + content[end:]
            # Remove only the old knowledge-base summary, now duplicated by its full project.
            content, count = re.subn(r"(?m)^- \*\*研发知识库\*\*[^\n]*\n", "", content)
            if count != 1:
                raise ValueError("底稿中的研发知识库摘要异常，请核实后重新生成")
        summary = self.additions.split("## 其他相关项目\n", 1)[1].strip()
        anchor = "## 其他相关项目\n\n"
        if content.count(anchor) != 1:
            raise ValueError("底稿其他项目章节异常，请核实后重新生成")
        content = content.replace(anchor, anchor + summary + "\n", 1)
        # Keep these as explicit invariants even if project swapping changes later.
        for name in ("Phoenix", "PDF2App"):
            if project_block(content, name) != project_block(self.markdown, name):
                raise ValueError(f"{name} 必须原样保留，已停止生成")
        return content


def rule_selection(job: dict[str, Any]) -> ResumeSelection:
    """Demo-only fallback. Live generation always uses a model for JD interpretation."""
    source = str(job.get("title", "")) + "\n" + str(job.get("description", ""))
    port = re.search(r"three\.?js|gsap|webgl|三维|\b3d\b", source, re.I)
    knowledge = re.search(r"\brag\b|知识库|检索增强|混合检索|向量检索", source, re.I)
    return ResumeSelection(
        port=bool(port),
        knowledge=bool(knowledge),
        portEvidence=[port.group()] if port else [],
        knowledgeEvidence=[knowledge.group()] if knowledge else [],
        reason="演示模式按 JD 的明确要求选择项目，正文沿用已确认底稿。",
    )


def resume_template_current(resume: dict[str, Any]) -> bool:
    return resume.get("generation", {}).get("templateVersion") in {
        TEMPLATE_VERSION,
        LIBRARY_TEMPLATE_VERSION,
    }


def resume_generation_current(
    job: dict[str, Any], profile: dict[str, Any], resume: dict[str, Any]
) -> bool:
    from app.domain.greetings import fingerprint, job_context
    from app.domain.library import library_source_current

    meta = resume.get("generation", {})
    sources = meta.get("sources", [])
    if meta.get("jdHash") != fingerprint(job_context(job)):
        return False
    if meta.get("templateVersion") == LIBRARY_TEMPLATE_VERSION:
        return (
            bool(sources)
            and meta.get("libraryRevision") == profile.get("libraryRevision")
            and all(library_source_current(source) for source in sources)
        )
    return (
        resume_template_current(resume)
        and resume.get("identityHash")
        == fingerprint({k: v for k, v in profile.items() if k not in {"facts", "libraryRevision"}})
        and len(sources) == 2
        and all(library_source_current(source) for source in sources)
    )


def resume_html(markdown: str, *, compact: int = 0) -> str:
    """Render the approved Markdown subset, escaping all content before inline markup."""

    def inline(text: str) -> str:
        return re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escape(text))

    body: list[str] = []
    listed = False
    for line in markdown.splitlines():
        if line.startswith("- "):
            if not listed:
                body.append("<ul>")
                listed = True
            body.append("<li>" + inline(line[2:]) + "</li>")
            continue
        if listed:
            body.append("</ul>")
            listed = False
        if not line.strip():
            continue
        heading = re.match(r"^(#{1,3}) (.*)$", line)
        if heading:
            level = len(heading[1])
            body.append(f"<h{level}>" + inline(heading[2]) + f"</h{level}>")
        else:
            body.append("<p>" + inline(line) + "</p>")
    if listed:
        body.append("</ul>")
    # Match the existing black-and-white A4 resume. Compact levels only adjust
    # spacing/type size; project text is never removed to satisfy the page limit.
    size, leading, gap = [(10.5, 1.47, 7), (10.25, 1.4, 6), (10, 1.35, 5)][compact]
    css = f"""
@page{{size:A4;margin:14mm 18.5mm}}
*{{box-sizing:border-box}}html{{color-scheme:light}}
body{{font:{size}pt/{leading} -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;color:#111;background:#fff;margin:0}}
h1{{font-size:23pt;margin:0 0 6pt}}h2{{font-size:12pt;margin:{gap + 4}pt 0 {gap - 2}pt;padding-bottom:3pt;border-bottom:0.6pt solid #bbb}}
h3{{font-size:11pt;margin:{gap}pt 0 3pt}}p{{margin:3pt 0}}ul{{margin:3pt 0 5pt;padding-left:14pt}}li{{margin:1pt 0}}
h1,h2,h3{{break-after:avoid}}p,li{{orphans:2;widows:2}}strong{{font-weight:600}}
@media screen{{body{{max-width:595pt;margin:24px auto;padding:30px 52pt;box-shadow:0 1px 8px #0001}}}}
"""
    return (
        '<!doctype html><html lang="zh-CN"><head><meta charset="utf-8"><title>岗位简历</title><style>'
        + css
        + "</style></head><body>"
        + "\n".join(body)
        + "</body></html>"
    )
