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
    rows = report_context(tmp_path, {"title": "前端", "description": "React"}, profile["facts"], limit=2)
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


def test_handbook_rejects_unregistered_paths_and_ambiguous_project_references(tmp_path):
    profile = corpus(tmp_path)
    path = tmp_path / PROJECT_HANDBOOK
    path.write_text(
        path.read_text()
        + "\n## P21 其他资料\n[不可用](projects/../../other.md)\n"
        + "\n## P22 混合项目\n[1](projects/01-project.md) [2](projects/02-project.md)\n"
    )
    rows = report_context(tmp_path, {"title": "前端", "description": "React"}, profile["facts"])
    assert len(rows) == 20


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
