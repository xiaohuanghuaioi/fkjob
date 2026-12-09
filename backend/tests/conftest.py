"""State-machine tests skip wall-clock waits; pacing tests set explicit policies."""

import json

import pytest

from app.domain.profile import RESUME_FILES
from app.domain.resume_template import ADDITIONS_NAME, BASE_NAME, KNOWLEDGE, PORT, WIKI


@pytest.fixture(scope="session")
def sample_reports(tmp_path_factory):
    """Synthetic data for tests that exercise the local Markdown source paths."""
    root = tmp_path_factory.mktemp("sample-reports")
    projects = root / "projects"
    projects.mkdir()
    project_texts = {
        "document.md": "Vue3 TypeScript PDF.js 坐标转换、原文双向定位和表格人工校正",
        "automation.md": "Python FastAPI 文档语义分块、知识抽取、Skills生成、SKIP LOCKED 多实例调度和 Redis Lua 并发槽",
        "audio.md": "React WebSocket 实时转写、录音、PCM 音频采集、WaveSurfer 时间轴",
        "editor.md": "OnlyOffice TypeScript 插件、批注、修订、书签 Range 和 postMessage 跨窗口通信",
        "agent.md": "Agent LangChain Prompt 智能体任务规划与执行，优化多轮对话和模型调用链路",
        "api.md": "Python Django SQLAlchemy 服务端、接口与任务持久化",
        "rag.md": "RAG 检索问答与知识库前端",
    }
    for name, text in project_texts.items():
        (projects / name).write_text(f"# {name}\n## 实现\n{text}。", encoding="utf-8")
    (root / "project-ownership.json").write_text(
        json.dumps({"reports": list(project_texts), "statement": "测试确认的项目职责"}),
        encoding="utf-8",
    )
    catalog = [
        [
            "fact_pdfapp_backend",
            "示例构建服务",
            "负责 Python Celery Redis 任务",
            ["Python"],
            "full",
            "构建服务",
            "项目",
        ],
        [
            "fact_rag",
            "示例知识库",
            "负责 React 知识库前端",
            ["React", "RAG"],
            "front",
            "知识库前端",
            "项目",
        ],
        [
            "fact_rag_backend",
            "示例知识库",
            "负责 Python 检索问答",
            ["Python", "RAG"],
            "full",
            "知识库检索问答",
            "项目",
        ],
        *[
            [
                f"fact_example_{i}",
                "示例工作台",
                f"负责开发示例模块 {i}",
                ["React", "TypeScript", "Agent", "SSE"],
                "front",
                f"示例模块 {i}",
                "项目",
            ]
            for i in range(9)
        ],
    ]
    (root / "facts.json").write_text(json.dumps(catalog, ensure_ascii=False), encoding="utf-8")
    (root / "fact-reports.json").write_text(
        json.dumps(
            {
                "fact_pdfapp_backend": ["build.md"],
                "fact_rag": ["rag.md"],
                "fact_rag_backend": ["rag.md"],
            }
        ),
        encoding="utf-8",
    )
    for key, name in RESUME_FILES.items():
        lines = ["# 示例候选人", "candidate@example.invalid"]
        lines.extend(entry[5] for entry in catalog if entry[4] == key)
        (root / name).write_text("\n".join(lines), encoding="utf-8")
    (root / "profile.json").write_text(
        json.dumps(
            {
                "years": 4,
                "employment": [
                    {"company": "示例公司", "role": "开发工程师", "period": "2022–2026"}
                ],
            }
        ),
        encoding="utf-8",
    )
    (root / BASE_NAME).write_text(
        "# 示例候选人\n\ncandidate@example.invalid\n\n2022–2026\n\n## 代表项目\n\n"
        f"### Phoenix\n\n- 示例抽取。\n\n### PDF2App\n\n- 示例页面生成。\n\n"
        f"### {WIKI}\n\n- 示例知识整理。\n\n### 快查 Agent\n\n- 示例查询。\n\n"
        f"## 其他相关项目\n\n- **{KNOWLEDGE}**：示例问答。\n"
        "- **PDF2X 文档解析平台**：示例文档。\n- **文档编辑器集成**：示例编辑器。\n"
        "\n## 教育经历\n\n- 示例学校。\n",
        encoding="utf-8",
    )
    (root / ADDITIONS_NAME).write_text(
        f"### {PORT}\n\n- 示例三维展示。\n\n### {KNOWLEDGE}\n\n- 示例向量检索。\n\n"
        f"## 其他相关项目\n\n- **{WIKI}**：示例知识整理。\n",
        encoding="utf-8",
    )
    return root


@pytest.fixture(autouse=True)
def deterministic_browser_intervals(monkeypatch, sample_reports):
    monkeypatch.setenv("FKJOB_REPORTS_DIR", str(sample_reports))
    for setting in (
        "BOSS_READ_INTERVAL_SECONDS",
        "BOSS_SEND_INTERVAL_SECONDS",
        "BOSS_REST_SECONDS",
    ):
        monkeypatch.setenv("FKJOB_" + setting, "0")
