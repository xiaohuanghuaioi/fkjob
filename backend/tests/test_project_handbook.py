import hashlib
import json
from pathlib import Path

from app.domain.greetings import (
    PROJECT_HANDBOOK,
    fingerprint,
    generation_current,
    job_context,
    report_context,
)
from app.domain.profile import report_facts, sync_report_facts


def corpus(root):
    (root / "projects").mkdir()
    names = [f"{index:02}-project.md" for index in range(1, 21)]
    for name in names:
        (root / "projects" / name).write_text(f"# {name}\n本人主要负责")
    (root / "project-ownership.json").write_text(
        json.dumps({"reports": names, "statement": "本人主要负责"})
    )
    (root / PROJECT_HANDBOOK).write_text(
        "# 项目总表\n## 使用口径\n按 JD 选择\n"
        + "".join(
            f"## P{index:02} 项目{index}\n"
            + ("Three.js GSAP" if index == 19 else "Canvas 儿童手表" if index == 20 else "React")
            + f"\n原始报告：[项目](projects/{name})。\n"
            for index, name in enumerate(names, 1)
        )
    )
    return {"facts": report_facts(root)}


def test_all_projects_are_supplied_even_when_tail_project_has_no_jd_keyword(tmp_path):
    profile = corpus(tmp_path)
    rows = report_context(
        tmp_path, {"title": "前端", "description": "React"}, profile["facts"], limit=2
    )
    assert len(rows) == 20
    assert "Three.js GSAP" in rows[18]["excerpt"]
    assert "Canvas 儿童手表" in rows[19]["excerpt"]
    assert all(Path(row["source"]).name == PROJECT_HANDBOOK for row in rows)
    assert len({row["id"] for row in rows}) == 20
    owners = {fact["reportFile"]: fact["id"] for fact in profile["facts"]}
    assert all(row["factIds"] == [owners[row["projectReport"]]] for row in rows)


def test_excluded_or_changed_project_is_not_reintroduced_by_handbook(tmp_path):
    profile = corpus(tmp_path)
    profile["facts"][18]["status"] = "excluded"
    (tmp_path / "projects" / "20-project.md").write_text("# changed source")
    sync_report_facts(profile, tmp_path)
    rows = report_context(tmp_path, {"title": "IoT", "description": "Canvas"}, profile["facts"])
    assert len(rows) == 18
    assert not any("P19" in row["section"] or "P20" in row["section"] for row in rows)


def test_handbook_rejects_unregistered_paths_and_combines_confirmed_references(tmp_path):
    profile = corpus(tmp_path)
    path = tmp_path / PROJECT_HANDBOOK
    path.write_text(
        path.read_text()
        + "\n## P21 其他资料\n[不可用](projects/../../other.md)\n"
        + "\n## P22 混合项目\n[1](projects/01-project.md) [2](projects/02-project.md)\n"
    )
    rows = report_context(tmp_path, {"title": "前端", "description": "React"}, profile["facts"])
    assert len(rows) == 21
    mixed = rows[-1]
    assert mixed["projectReports"] == ["01-project.md", "02-project.md"]
    assert mixed["factIds"] == [profile["facts"][i]["id"] for i in (0, 1)]


def test_rag_project_with_supplemental_report_keeps_confirmed_evidence(tmp_path, sample_reports):
    (tmp_path / "fact-reports.json").write_bytes(
        (sample_reports / "fact-reports.json").read_bytes()
    )
    path = tmp_path / PROJECT_HANDBOOK
    path.write_text(
        "# 项目总表\n## P15 企业知识库与 AI 应用平台\n"
        "负责知识库前端，提供切分预览和 PDF 原文证据展示。匹配点：RAG。\n"
        "[补充材料](projects/supplement.md)、[知识库平台](projects/rag.md)\n"
    )
    facts = [{"id": "fact_rag", "status": "confirmed"}]
    rows = report_context(tmp_path, {"title": "AI应用工程师", "description": "RAG"}, facts)
    assert len(rows) == 1
    assert "RAG" in rows[0]["excerpt"]
    assert rows[0]["factIds"] == ["fact_rag"]
    assert rows[0]["projectReports"] == ["rag.md"]


def test_combined_project_cannot_reintroduce_an_explicitly_excluded_report(tmp_path):
    profile = corpus(tmp_path)
    path = tmp_path / PROJECT_HANDBOOK
    path.write_text(
        path.read_text()
        + "\n## P21 混合项目\n[1](projects/01-project.md) [2](projects/02-project.md)\n"
    )
    profile["facts"][1]["status"] = "excluded"
    rows = report_context(tmp_path, {"title": "前端", "description": "React"}, profile["facts"])
    assert len(rows) == 19
    assert not any(row["section"].startswith("P21 ") for row in rows)


def test_editing_the_actual_handbook_invalidates_a_saved_source(tmp_path):
    path = tmp_path / PROJECT_HANDBOOK
    path.write_text("old source")
    meta = {
        "method": "model",
        "jdHash": "not-current",
        "sources": [{"source": str(path), "hash": hashlib.sha256(path.read_bytes()).hexdigest()}],
    }
    job = {"title": "前端", "description": "React"}
    meta["jdHash"] = fingerprint(job_context(job))
    assert generation_current(job, {"facts": []}, meta)
    path.write_text("new confirmed material")
    assert not generation_current(job, {"facts": []}, meta)


def test_handbook_keeps_project_caveats_separate_from_writing_material(tmp_path):
    profile = corpus(tmp_path)
    path = tmp_path / PROJECT_HANDBOOK
    path.write_text(
        "# 项目总表\n全局职责边界\n"
        "## P01 文档工作台\n主导上传和原文查看页面。\n"
        "### 核验备注\nOCR 算法由引擎团队负责。\n[报告](projects/01-project.md)\n"
        "## P02 应用生成\n用 React 做应用预览页面。\n"
        "### 核验备注\n未确认 WebGPU 经验。\n[报告](projects/02-project.md)\n"
    )
    rows = report_context(tmp_path, {"title": "前端", "description": "React"}, profile["facts"])
    assert len(rows) == 2
    assert "OCR" not in rows[0]["excerpt"]
    assert "全局职责边界" in rows[0]["boundary"]
    assert "OCR 算法由引擎团队负责" in rows[0]["boundary"]
    assert "WebGPU" not in rows[1]["excerpt"]
    assert "未确认 WebGPU 经验" in rows[1]["boundary"]
    assert rows[0]["projectReports"] == ["01-project.md"]
    assert rows[1]["projectReports"] == ["02-project.md"]
