import copy
import json
from pathlib import Path

from app.domain.greetings import report_context
from app.domain.profile import report_facts, sync_report_facts


def test_adding_an_owned_project_preserves_existing_confirmations_and_draft_evidence(tmp_path):
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "react.md").write_text("# React 平台\n## 前端工作\nReact TypeScript 状态管理")
    manifest = tmp_path / "project-ownership.json"
    manifest.write_text(json.dumps({"reports": ["react.md"], "statement": "本人主要负责"}))
    profile = {"facts": report_facts(tmp_path)}
    original = copy.deepcopy(profile["facts"][0])
    (projects / "port.md").write_text("# 港口照明系统\nThree.js 与 GSAP 三维交互和动画")
    manifest.write_text(
        json.dumps(
            {
                "reports": ["react.md", "port.md"],
                "statement": "本人主要负责",
                "projectDetails": {
                    "port.md": {
                        "summary": "负责港口 Three.js 三维展示交互与 GSAP 动画",
                        "tags": ["Three.js", "GSAP"],
                    }
                },
            }
        )
    )
    sync_report_facts(profile, tmp_path)
    assert profile["facts"][0] == original
    port = profile["facts"][1]
    assert port["status"] == "confirmed" and "GSAP" in port["text"]
    assert port["tags"] == ["Three.js", "GSAP"]
    # Changing the responsibility statement still requires review.
    ownership = json.loads(manifest.read_text())
    ownership["statement"] = "职责范围发生变化"
    manifest.write_text(json.dumps(ownership))
    sync_report_facts(profile, tmp_path)
    assert all(fact["status"] == "review" for fact in profile["facts"])


def test_3d_requirements_retrieve_port_work_alongside_react_experience(tmp_path):
    projects = tmp_path / "projects"
    projects.mkdir()
    (projects / "react.md").write_text(
        "# React 工作台\n## 前端实现\n"
        + "React 18 TypeScript Hooks 组件 状态管理 Vite 页面性能优化。" * 35
    )
    (projects / "port.md").write_text(
        "# 港口机械智能照明系统\n## 三维展示与动画\n"
        "负责前端 Three.js 三维展示交互和 GSAP 动画，使用 Vue、ECharts 与 WebSocket。"
    )
    (tmp_path / "project-ownership.json").write_text(
        json.dumps({"reports": ["react.md", "port.md"], "statement": "本人主要负责"})
    )
    rows = report_context(
        tmp_path,
        {
            "title": "高级前端工程师",
            "description": (
                "React 18 TypeScript Hooks 状态管理，维护 Vite 工程和组件库。"
                "负责 3D 定制器，Three.js WebGL 材质、相机、动画与交互，"
                "引擎基于 Verge3D，加分项 GSAP、glTF、Playwright。"
            ),
        },
        report_facts(tmp_path),
    )
    assert "port.md" in {Path(row["source"]).name for row in rows[:3]}
    assert any("Three.js" in row["excerpt"] and "GSAP" in row["excerpt"] for row in rows)
