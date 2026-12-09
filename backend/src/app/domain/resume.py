import hashlib
import re
from html import escape
from pathlib import Path
from typing import Any

from playwright.async_api import async_playwright

from app.domain.resume_template import resume_html


def build_resume(
    job: dict[str, Any],
    profile: dict[str, Any],
    facts: list[dict[str, Any]],
    draft: dict[str, Any] | None = None,
) -> tuple[str, str]:
    if not facts:
        raise ValueError("没有可用的已确认经历，请先核实我的经历")
    groups: dict[str, list[str]] = {}
    for f in facts:
        groups.setdefault(f["project"], []).append(f["text"])
    if draft:
        groups = {p["project"]: [b["text"] for b in p["bullets"]] for p in draft["projects"]}
    contacts = " · ".join(v for v in [profile["city"], profile["phone"], profile["email"]] if v)
    sections = [
        f"# {profile['name']}",
        f"{job['title']} | {contacts}",
        "## 个人概述",
        f"{profile['years']} 年软件研发经验。"
        + (draft["summary"]["text"] if draft else profile["headline"] + "。"),
        "## 工作经历",
    ]
    sections += [f"- {e['company']}｜{e['role']}｜{e['period']}" for e in profile["employment"]]
    sections += ["## 相关项目"]
    for project, texts in groups.items():
        sections += [f"### {project}"] + ["- " + t for t in texts]
    sections += ["## 教育背景", profile["education"]]
    markdown = "\n\n".join(sections) + "\n"
    body = "".join(
        f"<h{len(line) - len(line.lstrip('#'))}>{escape(line.lstrip('# '))}</h{len(line) - len(line.lstrip('#'))}>"
        if line.startswith("#")
        else f'<p class="bullet">{escape(line)}</p>'
        if line.startswith("- ")
        else f"<p>{escape(line)}</p>"
        for line in sections
    )
    html = (
        '<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>'
        + escape(profile["name"] + " · " + job["title"])
        + """</title><style>
    @page{size:A4;margin:16mm}body{font:12px/1.65 -apple-system,BlinkMacSystemFont,"PingFang SC","Microsoft YaHei",sans-serif;color:#172a2b;max-width:780px;margin:25px auto;padding:0 20px}h1{font-size:27px;margin:0}h2{font-size:15px;margin:20px 0 9px;padding-bottom:5px;border-bottom:1px solid #cbd8d6}h3{font-size:13px;margin:13px 0 5px}p{margin:5px 0}.bullet{padding-left:8px}h2,h3{break-after:avoid}p{orphans:2;widows:2}</style><body>"""
        + body
        + "</body></html>"
    )
    return markdown, html


async def render_pdf(html: str, path: Path, chrome: str) -> None:
    if not chrome:
        raise ValueError("请先安装 Google Chrome，再生成 PDF")
    async with async_playwright() as p:
        browser = await p.chromium.launch(executable_path=chrome, headless=True)
        try:
            page = await browser.new_page()
            await page.set_content(html, wait_until="load")
            await page.pdf(
                path=str(path), format="A4", print_background=True, prefer_css_page_size=True
            )
        finally:
            await browser.close()


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode()).hexdigest()


async def render_template_pdf(markdown: str, path: Path, chrome: str) -> tuple[str, int]:
    for compact in range(3):
        html = resume_html(markdown, compact=compact)
        await render_pdf(html, path, chrome)
        count = len(re.findall(rb"/Type\s*/Page\b", path.read_bytes()))
        if not count:
            raise ValueError("无法核实 PDF 页数，请重新生成")
        if count <= 2:
            return html, count
    raise ValueError("当前底稿内容超出两页，已保留全文；请确认排版或调整项目后重新生成")
