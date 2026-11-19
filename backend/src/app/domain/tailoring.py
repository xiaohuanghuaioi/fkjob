"""Shared JD positioning for report retrieval, greetings and resume writing."""

import re
from typing import Any

AREA_TERMS = {
    "frontend": ("前端", "frontend", "react", "vue", "typescript", "交互", "组件", "阅读器"),
    "backend": ("后端", "backend", "fastapi", "django", "数据库", "sqlalchemy", "worker", "调度"),
    "ai_application": ("模型", "llm", "rag", "知识库", "知识抽取", "分块", "检索", "推理"),
    "agent": (
        "agent",
        "智能体",
        "工具调用",
        "mcp",
        "checkpoint",
        "会话",
        "恢复",
        "评估",
        "langgraph",
        "deepagents",
        "权限",
        "工具访问",
        "工作区",
    ),
    "game": (
        "opengame",
        "phaser",
        "游戏生成",
        "游戏模板",
        "小游戏",
        "web 游戏",
        "h5 游戏",
        "知识问答",
        "图鉴收集",
        "推理侦探",
        "game_quiz",
        "game_collection",
    ),
}

POSITIONING_RULES = (
    "先读完整 JD，找出岗位的主要职责、业务场景和最重要的 2—3 个需求，"
    "再从本人主要负责的项目中选能证明这些能力的具体工作。"
    "前端 JD：重点写前端架构、复杂交互、状态与异步处理、组件和性能等相关交付；"
    "后端工作只有确实支撑岗位重点时才简短补充。"
    "全栈 JD：必须考察并呈现相关的前端与后端实际工作，说明页面、接口、数据、任务或部署怎样衔接；"
    "不能把两个前端项目加上接口联调称为全栈，也不能只有框架名没有后端职责。"
    "AI 应用 JD：重点写模型接入、文档/知识处理、检索或结构化输出到产品功能的实际链路，"
    "按 JD 决定取舍；AI Coding 工具使用不能代替 AI 应用研发。"
    "Agent JD：重点写任务执行、工具调用、状态/会话、流式事件、恢复或评估中与 JD 对应的实际实现；"
    "不要只介绍普通 CRUD 或聊天页面。"
    "游戏/Web游戏/H5游戏/小游戏/快游戏 JD：优先找游戏模板、内容与玩法交互、游戏生成、"
    "相关接口、资源校验、构建预览和发布的实际工作，按 JD 的重点取舍；"
    "不要用会议转写或普通管理台代替已有游戏相关证据。"
    "OpenGame CLI 生成与 OpenGame Local 的 Phaser/Vite 脚手架须按报告区分，"
    "接入生成工具不能改写为自研引擎，Web 静态发布不能改写为快游戏厂商 SDK、广告、支付或渠道发布。"
    "首次招呼集中写已有的相关交付，不主动罗列缺少的 SDK、渠道或引擎经验，"
    "不写‘尚无直接交付、可以迁移、愿尽快熟悉’等句子；"
    "这些差距留在岗位匹配分析中，不得因此暗示具备精通平台或多款商业游戏履历。"
    "只选最有价值的两项工作，不逐项罗列所有工具和脚手架示例。"
    "混合岗位应合并重点，例如 AI 全栈需要 AI 业务链路以及前后端职责。"
    "这决定选材、篇幅和叙述顺序，不是换一个岗位名称或几个技术词。"
    "候选人已确认主要负责报告中的多数工作，具体职责从已确认范围和报告实现选择；"
    "写主导/负责，不能降格为参与。"
    "不得把 JD 中的要求反写成已有经历；缺少的语言、框架、算法或业务经验不能编造。"
)


def job_focus(job: dict[str, Any]) -> dict[str, Any]:
    """Title sets the initial direction; the model still reads the complete JD."""
    title = job.get("title", "").lower()
    description = job.get("description", "").lower()
    fullstack = bool(re.search(r"全栈|full[\s-]?stack|前后端", title))
    frontend = bool(re.search(r"前端|front[\s-]?end|web开发", title))
    backend = bool(re.search(r"后端|back[\s-]?end|服务端", title))
    agent = bool(re.search(r"agent|智能体", title))
    ai = bool(re.search(r"ai|大模型|人工智能|llm|rag", title))
    game = bool(
        re.search(r"游戏|小游戏|game\b|phaser|cocos", title)
        or re.search(
            r"(?:快游戏|小游戏|游戏)(?:开发|研发|接口|引擎|生成)|phaser|cocos", description
        )
    )
    # A generic AI application title can conceal an Agent engineering role.
    if ai and not frontend and re.search(r"agent|智能体|工具调用", description):
        agent = True
    areas: list[str] = []
    if fullstack:
        areas += ["frontend", "backend"]
    elif frontend:
        areas.append("frontend")
    elif backend:
        areas.append("backend")
    if agent:
        areas.append("agent")
    if ai:
        areas.append("ai_application")
    if not areas:
        # Unknown titles need JD evidence; do not force them into frontend.
        if re.search(r"agent|智能体|工具调用", description):
            areas.append("agent")
        if re.search(r"大模型|llm|rag|模型接入|ai应用", description):
            areas.append("ai_application")
        if re.search(r"前端|react|vue", description):
            areas.append("frontend")
        if re.search(r"后端|fastapi|django|数据库设计", description):
            areas.append("backend")
    if game:
        areas.append("game")
    return {
        "directions": (["fullstack"] if fullstack else []) + areas,
        "evidenceAreas": areas,
        "instruction": "以完整 JD 的实际职责校准这些方向，再选择、排序和改写相关经历；仅输出有证据的能力。",
    }


def evidence_strength(text: str, area: str) -> int:
    content = text.lower()
    if area == "game" and not any(term in content for term in AREA_TERMS["game"]):
        # Working at a game company is not evidence of implementing games or their toolchain.
        return 0
    if area == "backend" and not any(
        term in content
        for term in (
            "fastapi",
            "django",
            "sqlalchemy",
            "celery",
            "worker",
            "skip locked",
            "redis lua",
            "spring",
            "flask",
            "nestjs",
            "express",
            "服务端接口",
            "数据模型",
        )
    ):
        # A frontend report saying "depends on backend/database" isn't backend implementation.
        return 0
    if area == "agent" and not any(
        term in content
        for term in (
            "checkpoint",
            "baseagentbackend",
            "langgraph",
            "deepagents",
            "mcp",
            "工具执行",
            "工具访问",
            "工具 guard",
            "执行循环",
            "规划与执行",
        )
    ):
        # Agent UI integration alone must not crowd out Agent execution evidence.
        return 0
    return sum(term in content for term in AREA_TERMS[area])
