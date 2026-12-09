import hashlib
import re
import unicodedata
from typing import Any

from app.domain.connectors import BOSS_CITY_CODES, normalize_city
from app.domain.schemas import Criteria

CITY_NAMES = re.compile(
    "|".join(re.escape(city) for city in sorted([*BOSS_CITY_CODES, "远程"], key=len, reverse=True))
)

ALIASES = {
    "React": ["react", "next.js", "nextjs"],
    "Vue": ["vue", "nuxt"],
    "TypeScript": ["typescript", " ts"],
    "Python": ["python", "fastapi"],
    "Agent": ["agent", "智能体", "langgraph"],
    "SSE": ["sse", "流式"],
    "Docker": ["docker", "容器"],
    "PDF": ["pdf", "文档", "ocr"],
    "Redis": ["redis", "celery", "异步任务"],
    "PostgreSQL": ["postgres", "sqlalchemy"],
    "Web游戏": ["游戏开发", "游戏前端", "快游戏", "小游戏", "游戏全栈", "h5", "phaser", "opengame"],
    "Three.js": ["three.js", "threejs", "three js"],
    "3D可视化": ["3d", "三维", "webgl"],
}


def parse_intent(text: str, previous: Criteria | None = None) -> Criteria:
    salary = re.search(
        r"(\d+(?:\.\d+)?)\s*([kK万])?\s*[-–—~到至]\s*(\d+(?:\.\d+)?)\s*([kK万])?", text
    )
    low, high = 22.0, 30.0
    if salary:
        low = float(salary[1]) * (10 if (salary[2] or salary[4]) == "万" else 1)
        high = float(salary[3]) * (10 if salary[4] == "万" else 1)
    roles = []
    if re.search(r"前端|frontend|front-end|react|vue", text, re.I):
        roles.append("前端工程师")
    if re.search(r"全栈|full.?stack", text, re.I):
        roles.append("全栈工程师")
    if not roles and re.search(r"后端|backend", text, re.I):
        roles.append("后端工程师")
    if not roles and re.search(r"测试|\bQA\b|质量保障", text, re.I):
        roles.append("测试工程师")
    city = CITY_NAMES.search(text)
    budget = re.search(r"(\d+)\s*(?:个|位|家|条)\s*(?:boss|招聘方|岗位)?", text, re.I)
    excludes = [
        w
        for w in ["外包", "驻场", "实习", "校招", "销售"]
        if re.search(r"(?:不要|排除|不考虑|不接受)[^，。；]{0,8}" + w, text)
    ]
    result = Criteria(
        city=normalize_city(city[0]) if city else "上海",
        roles=roles or ["前端工程师"],
        salaryMin=min(low, high),
        salaryMax=max(low, high),
        salaryPolicy="minimum" if re.search(r"最低|起薪|底薪|不能低于|不低于", text) else "overlap",
        budget=max(1, min(150, int(budget[1]) if budget else 150)),
        excludes=excludes,
        keywords=[w for w in ["AI", "Agent", "文档"] if w.lower() in text.lower()],
    )
    if previous:
        if not city:
            result.city = previous.city
        if not salary:
            result.salaryMin, result.salaryMax = previous.salaryMin, previous.salaryMax
        if not roles:
            result.roles = previous.roles
        if not budget:
            result.budget = previous.budget
        if not re.search(r"最低|起薪|底薪|不能低于|不低于|重叠|覆盖", text):
            result.salaryPolicy = previous.salaryPolicy
        result.excludes = list(dict.fromkeys(previous.excludes + excludes))
        result.keywords = list(dict.fromkeys(previous.keywords + result.keywords))
    return result


def salary_range(text: str) -> tuple[float, float] | None:
    if re.search(r"日薪|时薪|元/天|元/时|[kK千]/天", text):
        return None
    text = re.sub(r"[\s,，]", "", text)
    match = re.search(r"(\d+(?:\.\d+)?)([kK万千])?[-–—~至到](\d+(?:\.\d+)?)([kK万千])", text)
    if match:
        low = float(match[1]) * (10 if (match[2] or match[4]) == "万" else 1)
        high = float(match[3]) * (10 if match[4] == "万" else 1)
    else:
        single = re.search(r"(\d+(?:\.\d+)?)([kK万千])", text)
        if not single:
            return None
        low = high = float(single[1]) * (10 if single[2] == "万" else 1)
    if re.search(r"年薪|万/年|K/年|万一年", text, re.I):
        low, high = low / 12, high / 12
    return min(low, high), max(low, high)


def company_size_floor(text: str) -> int | None:
    normalized = unicodedata.normalize("NFKC", text).replace(",", "").replace("，", "")
    match = re.search(r"(\d+)\s*(?:-|–|~|至|到)\s*\d+\s*人", normalized)
    if match:
        return int(match[1])
    match = re.search(r"(\d+)\s*人\s*(?:以上|及以上|\+)", normalized)
    return int(match[1]) if match else None


def matching_facts(job: dict[str, Any], facts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    text = (job["title"] + " " + job["description"]).lower()
    scored = [
        (sum(any(a in text for a in ALIASES.get(tag, [tag.lower()])) for tag in f["tags"]), f)
        for f in facts
        if f["status"] == "confirmed"
    ]
    return [f for score, f in sorted(scored, key=lambda p: -p[0]) if score > 0]


ROLE_PATTERNS = {
    "前端工程师": r"前端|front.?end",
    "全栈工程师": r"全栈|full.?stack",
    "后端工程师": r"后端|back.?end",
}
AI_APPLICATION = r"(?:AI|人工智能|生成式AI|LLM|大模型|AIGC)(?:应用|Agent)|智能体|(?<![a-z])Agent"
AI_ROLE = re.compile(AI_APPLICATION, re.I)
AI_ENGINEERING = r"开发|研发|工程师|架构师|工程化|技术(?:专家|负责人)|Engineer|Developer|Architect"
AI_ENGINEERING_TITLE = re.compile(
    rf"(?:{AI_APPLICATION}).{{0,16}}(?:{AI_ENGINEERING})|"
    rf"(?:{AI_ENGINEERING}).{{0,12}}(?:{AI_APPLICATION})",
    re.I,
)
AI_NON_ENGINEERING = re.compile(
    r"产品(?:经理|专家|总监)|项目经理|运营(?:专员|经理|总监)|销售|售前(?:工程师|顾问)|"
    r"招生|客服|讲师|培训师|课程顾问|实施顾问|招聘专员|测试(?:开发)?工程师",
    re.I,
)
AI_CANDIDATE_TITLE = re.compile(
    rf"(?:AI|人工智能|大模型|LLM|AIGC|RAG|LangChain|LangGraph|MCP).{{0,20}}(?:{AI_ENGINEERING})|"
    rf"(?:{AI_ENGINEERING}).{{0,20}}(?:AI|人工智能|大模型|LLM|AIGC|RAG|LangChain|LangGraph|MCP)",
    re.I,
)
AI_APPLICATION_EVIDENCE = re.compile(
    rf"{AI_APPLICATION}|\b(?:RAG|LangChain|LangGraph|MCP)\b|检索增强|"
    r"知识库|提示词|Prompt|工具调用|function.?calling|文档智能|智能文档|文档解析",
    re.I,
)


def compact_title(title: str) -> str:
    return re.sub(r"\s+", "", unicodedata.normalize("NFKC", title))


def ai_application_roles(roles: list[str]) -> bool:
    return any(AI_ROLE.search(compact_title(role)) for role in roles)


def literal_role_match(title: str, roles: list[str]) -> bool:
    compact = compact_title(title)
    return any(
        re.search(ROLE_PATTERNS.get(role, re.escape(compact_title(role))), compact, re.I)
        for role in roles
    )


def role_matches(title: str, roles: list[str]) -> bool:
    if literal_role_match(title, roles):
        return True
    return ai_application_roles(roles) and bool(AI_ENGINEERING_TITLE.search(compact_title(title)))


def job_role_matches(job: dict[str, Any], roles: list[str], *, full: bool = False) -> bool:
    if role_matches(job["title"], roles):
        return True
    if not ai_application_roles(roles):
        return False
    title = compact_title(job["title"])
    # Broad engineering titles need a JD read before their actual direction
    # can be judged. A keyword on a list card is not proof of an application job.
    if not (AI_CANDIDATE_TITLE.search(title) or AI_ROLE.search(title)):
        return False
    if not full:
        return True
    description = job.get("description", "")
    return bool(
        AI_APPLICATION_EVIDENCE.search(description)
        and re.search(
            r"开发|研发|构建|实现|集成|设计|部署|编排|优化|维护|落地|接入|搭建", description
        )
    )


def occupation_mismatch(job: dict[str, Any], roles: list[str]) -> str:
    """Reject occupations where a search word describes a product, not the work."""
    ai_application = ai_application_roles(roles)
    engineering = ai_application or any(
        re.search(
            r"前端|后端|全栈|开发|研发|工程师|frontend|backend|full.?stack|agent|智能体|AI应用",
            role,
            re.I,
        )
        for role in roles
    )
    if not engineering:
        return ""
    title = unicodedata.normalize("NFKC", job["title"])
    chip_frontend = r"(?:数字|芯片|ASIC|IC)前端|前端(?:逻辑|芯片|IC)设计"
    if re.search(chip_frontend, title, re.I) and not any(
        re.search(chip_frontend + r"|RTL|集成电路", role, re.I) for role in roles
    ):
        return "实际岗位为芯片数字前端设计，不属于软件前端、全栈或 AI 应用开发"
    if ai_application and re.search(
        r"摄像头模组|电路(?:设计|开发)|硬件(?:开发|设计)|芯片(?:设计|验证)", title, re.I
    ):
        return "实际岗位为硬件、芯片或模组设计，非 AI 应用软件研发岗位"
    wrong = re.search(
        r"课程顾问|课程销售|招生(?:顾问|老师|专员)|教育咨询师|学习规划师|学业规划师|"
        r"销售(?:顾问|代表|专员|经理|总监)|商务拓展|客户经理|招聘(?:顾问|专员)|猎头|"
        r"(?:前端|全栈|编程|软件|AI|人工智能|Python|Java).{0,12}(?:讲师|培训师|授课老师)|"
        r"(?:课程|培训).{0,8}(?:讲师|老师)|\b(?:sales representative|course consultant|recruiter)\b",
        title,
        re.I,
    )
    if wrong:
        return "实际岗位为课程咨询、销售、教学或招聘，非软件研发岗位"
    compact = compact_title(title)
    category = (
        AI_NON_ENGINEERING.search(compact)
        if ai_application and (AI_ROLE.search(compact) or AI_CANDIDATE_TITLE.search(compact))
        else None
    )
    if category and not any(category.group() in compact_title(role) for role in roles):
        return "职位名称指向产品、运营、咨询或销售，非 AI 应用研发岗位"
    software_title = (ai_application and AI_ENGINEERING_TITLE.search(compact)) or re.search(
        r"(?:前端|后端|全栈|软件|Web|H5|AI应用|智能体|Agent|大模型应用).{0,8}"
        r"(?:开发|研发|工程师|架构师|技术负责人)|"
        r"(?:开发|研发).{0,4}(?:工程师|架构师)|"
        r"\b(?:front.?end|back.?end|full.?stack)\s*(?:developer|engineer|architect)\b",
        compact,
        re.I,
    )
    if not software_title and re.search(
        r"接待|客服|助贷|贷款|融资顾问|咨询顾问|营业员|置业顾问|电销|销售|招生",
        title,
        re.I,
    ):
        return "实际岗位为接待、客服、咨询或销售，非软件研发岗位"
    description = unicodedata.normalize("NFKC", job.get("description", ""))
    sales_signals = [
        r"课程咨询|招生咨询|意向学员|来访学员|预约家长",
        r"顾问式销售|促成签约|销售业绩|业绩提成|高额.{0,4}提成|高提成|开单|销冠",
        r"客户资源|回访跟踪|精准获客|邀约客户|开发客户|拓展客户",
        r"贷款申请|贷款咨询|银行融资|融资.{0,6}方案|贷款.{0,6}方案",
    ]
    engineering_duties = re.search(
        r"(?:负责|主导|承担|独立|完成|进行|从事).{0,35}(?:前端开发|后端开发|全栈开发|软件开发|系统开发|功能开发|组件开发|接口开发|代码编写|编码|技术架构|研发)|"
        r"(?:开发|维护|实现|优化).{0,25}(?:页面|组件|接口|代码|应用|系统|性能)|"
        r"(?:React|Vue|Angular|TypeScript|JavaScript|HTML5?|CSS3?|Python|Java|C\+\+).{0,20}(?:开发|编程|工程化)",
        description,
        re.I,
    )
    if (
        sum(bool(re.search(pattern, description)) for pattern in sales_signals) >= 2
        and not engineering_duties
    ):
        return "JD 的核心职责是客户咨询与销售，未发现软件研发职责"
    # Ambiguous titles such as “前端接待” and “前端汽车咨询顾问” cannot
    # become engineering jobs merely by containing a search keyword.
    software_requirements = re.search(
        r"\b(?:React|Vue|Angular|TypeScript|JavaScript|HTML5?|CSS3?|FastAPI|Django|"
        r"LangGraph|LangChain|MCP|PyTorch|TensorFlow|CUDA)\b|Node\.js|"
        r"软件开发|软件研发|前端开发|后端开发|全栈开发|代码编写|编码|编程|前端工程化",
        description,
        re.I,
    )
    if (
        len(description.strip()) >= 80
        and not software_title
        and not engineering_duties
        and not software_requirements
    ):
        return "岗位名称含搜索词，但完整 JD 未发现软件研发职责或技术要求"
    return ""


def search_filter(job: dict[str, Any], criteria: Criteria, *, full: bool = False) -> bool:
    """Search constraints are separate from candidate experience / contact eligibility."""
    if not job_role_matches(job, criteria.roles, full=full) or occupation_mismatch(
        job, criteria.roles
    ):
        return False
    if (full or job["city"]) and criteria.city != "远程" and criteria.city not in job["city"]:
        return False
    size_floor = company_size_floor(job.get("companySizeText", ""))
    if (
        criteria.companySizeMin is not None
        and size_floor is not None
        and size_floor < criteria.companySizeMin
    ):
        return False
    salary = salary_range(job["salaryText"])
    if salary is None:
        if full:
            return False
    elif not (
        salary[0] >= criteria.salaryMin
        if criteria.salaryPolicy == "minimum"
        else salary[1] >= criteria.salaryMin and salary[0] <= criteria.salaryMax
    ):
        return False
    text = (job["title"] + " " + job["company"] + " " + job["description"]).casefold()
    return (
        not any(term.casefold() in text for term in criteria.excludes)
        and not re.search(r"已下线|暂停招聘|职位关闭", job["activeText"])
        and (not full or len(job["description"].strip()) >= 80)
    )


def rank(job: dict[str, Any], criteria: Criteria, profile: dict[str, Any]) -> dict[str, Any]:
    text = (job["title"] + " " + job["company"] + " " + job["description"]).lower()
    score, eligible, reasons, gaps = 28, True, [], []
    if criteria.city not in job["city"] and criteria.city != "远程":
        eligible = False
        gaps.append("工作地点不符合")
    else:
        score += 12
        reasons.append(criteria.city + "工作地点")
    size_floor = company_size_floor(job.get("companySizeText", ""))
    if criteria.companySizeMin is not None and size_floor is not None:
        if size_floor < criteria.companySizeMin:
            eligible = False
            gaps.append("公司规模低于要求")
        else:
            reasons.append(f"公司规模至少 {criteria.companySizeMin} 人")
    mismatch = occupation_mismatch(job, criteria.roles)
    if not job_role_matches(job, criteria.roles, full=True) or mismatch:
        eligible = False
        gaps.append(mismatch or "岗位方向不符合")
    else:
        score += 12
    salary = salary_range(job["salaryText"])
    if salary is None:
        eligible = False
        gaps.append("薪资待核实，暂不进入自动联系名单")
        score -= 10
    elif not (
        salary[0] >= criteria.salaryMin
        if criteria.salaryPolicy == "minimum"
        else salary[1] >= criteria.salaryMin and salary[0] <= criteria.salaryMax
    ):
        eligible = False
        gaps.append("薪资不符合当前规则")
    else:
        score += 12
        reasons.append(f"薪资覆盖 {criteria.salaryMin:g}–{criteria.salaryMax:g}K 目标")
    for term in criteria.excludes:
        if term.lower() in text:
            eligible = False
            gaps.append("排除项：" + term)
    facts = matching_facts(job, profile["facts"])
    score += min(16, 3 * len(facts))
    required_tags = [tag for tag, aliases in ALIASES.items() if any(a in text for a in aliases)]
    known_tags = {tag for f in profile["facts"] if f["status"] == "confirmed" for tag in f["tags"]}
    if required_tags:
        score += round(12 * sum(tag in known_tags for tag in required_tags) / len(required_tags))
    preferred = [word for word in criteria.keywords if word.lower() in text]
    if preferred:
        score += min(8, 4 * len(preferred))
        reasons.append("符合方向偏好：" + " / ".join(preferred))
    reasons += [f["project"] + "：" + f["text"] for f in facts[:3]]
    for tech in ["Java", "Go", "Kubernetes", "Rust", "C++", "Perforce"]:
        if re.search(
            r"(?:必须|熟练|精通|掌握|要求)[^。；\n]{0,25}(?<!\w)" + re.escape(tech) + r"(?!\w)",
            job["description"],
            re.I,
        ) and not any(
            tech.lower() in (f["text"] + " " + " ".join(f["tags"])).lower()
            for f in profile["facts"]
            if f["status"] == "confirmed"
        ):
            gaps.append(tech + " 要求缺少已确认项目证据，需人工核实")
            score -= 8
            eligible = False
    if len(job["description"].strip()) < 80:
        gaps.append("完整 JD 尚未读取，暂不自动联系")
        score -= 12
        eligible = False
    if re.search(r"已下线|暂停招聘|职位关闭", job["activeText"]):
        eligible = False
        gaps.append("职位已关闭")
    return {
        "score": max(0, min(98, score)),
        "eligible": eligible,
        "reasons": reasons,
        "gaps": gaps,
        "factIds": [f["id"] for f in facts[:6]],
        "method": "rules",
    }


def greeting(job: dict[str, Any], profile: dict[str, Any]) -> str:
    evidence = "；".join(
        f["text"].rstrip("。；") for f in matching_facts(job, profile["facts"])[:2]
    )
    return f"您好，看到贵司的「{job['title']}」岗位。我有{profile['years']}年软件研发经验，{evidence or profile['headline']}。目前关注{job['city'] or profile['city']}的相关机会，希望进一步沟通。"


def classify(text: str) -> str:
    if re.search(
        r"不(?:太|是很|怎么)?(?:合适|匹配|符合)|暂不考虑|暂时不考虑|已招满|停止招聘|不予考虑|不再招聘|暂时没有合适|暂时没有匹配|祝.{0,6}(?:求职|找工作).{0,4}(?:顺利|成功)",
        text,
    ):
        return "rejection"
    if re.search(
        r"(?:发|给|提供|投递|发送|交换|上传).{0,10}简历|简历.{0,10}(?:发|提供|看|投|交换)|(?:求|要|看看).{0,4}简历|resume|\bCV\b",
        text,
        re.I,
    ):
        return "resume_request"
    if re.search(r"面试|约.{0,6}时间|方便.{0,6}时间", text):
        return "interview"
    if re.search(r"自动回复|欢迎咨询|感谢关注|您好，欢迎", text):
        return "welcome"
    if re.search(r"[？?]|多久|几年|是否|能否|薪资|到岗|离职|技术", text):
        return "question"
    return "unknown"


def is_recruiter_text(text: str) -> bool:
    # BOSS inserts competitor-analysis cards into the message list. They are
    # platform notices, even when the DOM uses the inbound-message container.
    return not bool(re.search(r"你与该职位竞争者|优秀竞争者会|查看.{0,4}竞争力分析", text))


def classify_thread(messages: list[dict[str, Any]]) -> str:
    tail = []
    for message in reversed(messages):
        if message["role"] == "recruiter":
            tail.append(message["text"])
        elif tail:
            break
    return classify("\n".join(reversed(tail)))


def job_id(platform: str, external: str, mode: str) -> str:
    return "job_" + hashlib.sha256(f"{mode}:{platform}:{external}".encode()).hexdigest()[:20]


def recipient(job: dict[str, Any]) -> str:
    # Unknown recruiter IDs are conservatively grouped by company and recruiter name.
    return job["platform"] + ":" + (job["recruiterId"] or (job["company"] + ":" + job["recruiter"]))
