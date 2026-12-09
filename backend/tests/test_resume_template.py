import shutil

import pytest
from pydantic import ValidationError

from app.ai.provider import Provider
from app.domain.resume import render_template_pdf
from app.domain.resume_template import (
    ADDITIONS_NAME,
    BASE_NAME,
    KNOWLEDGE,
    PORT,
    WIKI,
    ResumeSelection,
    ResumeTemplate,
    project_block,
    resume_html,
)


def selection(port=False, knowledge=False):
    return ResumeSelection(
        port=port,
        knowledge=knowledge,
        portEvidence=["Three.js"] if port else [],
        knowledgeEvidence=["知识库"] if knowledge else [],
        reason="按 JD 选择相关项目。",
    )


@pytest.mark.parametrize(
    "port,knowledge", [(False, False), (True, False), (False, True), (True, True)]
)
def test_only_approved_project_swaps_leave_every_other_section_verbatim(
    tmp_path, port, knowledge, sample_reports
):
    shutil.copy2(sample_reports / BASE_NAME, tmp_path / BASE_NAME)
    shutil.copy2(sample_reports / ADDITIONS_NAME, tmp_path / ADDITIONS_NAME)
    template = ResumeTemplate.load(tmp_path)
    content = template.compose(selection(port, knowledge))
    assert content.split("## 代表项目")[0] == template.markdown.split("## 代表项目")[0]
    assert content.split("## 教育经历")[1] == template.markdown.split("## 教育经历")[1]
    for name in ("Phoenix", "PDF2App", "快查 Agent"):
        assert project_block(content, name) == project_block(template.markdown, name)
    if not port and not knowledge:
        assert content == template.markdown
        return
    main, other = content.split("## 其他相关项目")
    assert "### " + WIKI not in main
    assert "- **" + WIKI + "**" in other
    if port:
        assert project_block(content, PORT) == project_block(template.additions, PORT)
    else:
        assert "### " + PORT not in main
    if knowledge:
        assert project_block(content, KNOWLEDGE) == project_block(template.additions, KNOWLEDGE)
        assert (
            main.index("### PDF2App") < main.index("### 研发知识库") < main.index("### 快查 Agent")
        )
        assert "- **研发知识库**" not in other
    else:
        assert "- **研发知识库**" in other
    for name in ("PDF2X 文档解析平台", "文档编辑器集成"):
        original = next(
            line for line in template.markdown.splitlines() if line.startswith("- **" + name)
        )
        assert original in content
    assert (tmp_path / BASE_NAME).read_text() == template.markdown


def test_missing_or_changed_base_structure_does_not_fall_back_to_rewriting(
    tmp_path, sample_reports
):
    with pytest.raises(ValueError, match="未找到简历底稿"):
        ResumeTemplate.load(tmp_path)
    (tmp_path / BASE_NAME).write_text(
        (sample_reports / BASE_NAME).read_text().replace("### Phoenix", "### 其他")
    )
    shutil.copy2(sample_reports / ADDITIONS_NAME, tmp_path / ADDITIONS_NAME)
    with pytest.raises(ValueError, match="Phoenix"):
        ResumeTemplate.load(tmp_path)


def test_selection_requires_actual_jd_quotes_and_strict_booleans():
    selection(True, True).validate_jd({"title": "Three.js", "description": "负责知识库开发"})
    with pytest.raises(ValueError, match="原文"):
        selection(True).validate_jd({"title": "全栈工程师", "description": "Python API"})
    with pytest.raises(ValidationError):
        ResumeSelection.model_validate({**selection().model_dump(), "knowledge": "false"})
    with pytest.raises(ValidationError):
        ResumeSelection.model_validate({**selection().model_dump(), "projects": []})


def test_pdf_radicals_fullwidth_letters_and_layout_spaces_do_not_reject_valid_jd_evidence():
    selected = selection(knowledge=True)
    selected.knowledgeEvidence = ["AI 撮合助手", "RAG", "知识库问答"]
    selected.validate_jd({"description": "使⽤ ＲＡＧ 实现知识库问答、AI撮合助⼿。"})
    with pytest.raises(ValueError, match="不要概括"):
        selected.validate_jd({"description": "普通 Web 页面开发"})


def test_stray_candidate_side_quote_is_removed_when_the_jd_supports_the_selection():
    selected = selection(knowledge=True)
    selected.knowledgeEvidence = ["RAG", "文档入库流程"]
    selected.validate_jd({"description": "使用 RAG 实现知识库问答。"})
    assert selected.knowledgeEvidence == ["RAG"]
    selected.knowledgeEvidence = ["文档入库流程"]
    selected.validate_jd({"description": "使用 RAG 实现知识库问答。"})
    assert selected.knowledgeEvidence == ["RAG"]
    with pytest.raises(ValueError, match="原文"):
        selected.validate_jd({"description": "React 前端页面开发"})


def test_demo_short_chinese_capability_evidence_is_valid():
    from app.domain.resume_template import rule_selection

    job = {"title": "三维前端工程师", "description": "三维交互开发"}
    result = rule_selection(job)
    result.validate_jd(job)
    assert result.port


async def test_model_can_only_choose_projects_and_gets_full_base_and_approved_words(
    tmp_path, monkeypatch
):
    provider = Provider(tmp_path)
    calls = []

    async def fake(settings, system, data):
        assert "禁止生成或改写简历正文" in system
        assert "knowledge=true" in system
        assert data["baseResume"] == "完整底稿"
        assert data["approvedProjects"] == "已确认补充项目"
        calls.append(data["validationFeedback"])
        output = selection(True, True).model_dump()
        if len(calls) == 1:
            output["summary"] = "不允许重写"
        return output

    monkeypatch.setattr(provider, "call", fake)
    result = await provider.select_resume_projects(
        {}, {"title": "Three.js", "description": "知识库应用"}, "完整底稿", "已确认补充项目"
    )
    assert result.port and result.knowledge
    assert len(calls) == 2 and "summary" in calls[1]


def test_markdown_rendering_preserves_text_and_escapes_html():
    html = resume_html("# 姓名\n\n**技术栈：** Three.js\n\n- <script>bad()</script>\n")
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<strong>技术栈：</strong> Three.js" in html
    assert "<ul>" in html and "<li>" in html
    assert "color:#111" in html


async def test_pdf_fits_by_spacing_without_deleting_any_project(tmp_path, monkeypatch):
    calls = []

    async def render(html, path, chrome):
        calls.append(html)
        path.write_bytes(b"/Type /Page\n" * (3 if len(calls) == 1 else 2))

    monkeypatch.setattr("app.domain.resume.render_pdf", render)
    html, count = await render_template_pdf(
        "# 姓名\n\n### Phoenix\n\n- 原文", tmp_path / "test.pdf", "chrome"
    )
    assert count == 2 and len(calls) == 2
    assert all("Phoenix" in page and "原文" in page for page in calls)
    assert html == calls[-1]


async def test_pdf_too_long_is_rejected_without_dropping_text(tmp_path, monkeypatch):
    async def render(html, path, chrome):
        assert "全文" in html
        path.write_bytes(b"/Type /Page\n" * 3)

    monkeypatch.setattr("app.domain.resume.render_pdf", render)
    with pytest.raises(ValueError, match="超出两页"):
        await render_template_pdf("# 全文", tmp_path / "test.pdf", "chrome")
