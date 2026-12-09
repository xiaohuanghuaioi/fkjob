import json
from pathlib import Path

import pytest

from app.domain.demo import demo_jobs
from app.domain.matching import classify, greeting, job_id, parse_intent, rank, salary_range
from app.domain.profile import load_profile
from app.domain.resume import build_resume
from app.domain.schemas import Criteria


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("22-30K·14薪", (22, 30)),
        ("2.2-3万", (22, 30)),
        ("年薪30-48万", (25, 40)),
        ("800元/天", None),
        ("薪资面议", None),
        ("20K-3万", (20, 30)),
    ],
)
def test_salary(text, expected):
    assert salary_range(text) == expected


def test_intent_multiple_roles():
    c = parse_intent("上海2.2-3万前端或者全栈，不要外包，选150个boss")
    assert c.roles == ["前端工程师", "全栈工程师"]
    assert c.salaryMin == 22 and c.salaryMax == 30 and c.budget == 150
    assert c.excludes == ["外包"]


def test_intent_preserves_any_known_boss_city_including_hefei():
    c = parse_intent("帮我找合肥市的测试岗位，8-12K")
    assert c.city == "合肥"
    assert c.roles == ["测试工程师"]


def test_profile_missing_sources_never_fabricates(tmp_path):
    p = load_profile(tmp_path)
    assert p["facts"] == [] and p["years"] == 0 and p["employment"] == []
    with pytest.raises(ValueError, match="没有可用"):
        build_resume(demo_jobs("run")[0], p, [])


def test_evidence_ranking_and_html_escape(sample_reports):
    p = load_profile(sample_reports)
    registered = set(json.loads((sample_reports / "project-ownership.json").read_text())["reports"])
    assert {f["reportFile"] for f in p["facts"] if f.get("reportFile")} == registered
    assert len(p["facts"]) == len({f["id"] for f in p["facts"]})
    assert all(
        Path(f["source"]).is_file() and f["excerpt"] in Path(f["source"]).read_text()
        for f in p["facts"]
    )
    job = demo_jobs("r")[0]
    m = rank(job, Criteria(), p)
    assert m["eligible"] and m["score"] >= 80 and m["factIds"]
    p["facts"][0]["status"] = "excluded"
    assert p["facts"][0]["id"] not in rank(job, Criteria(), p)["factIds"]
    assert p["facts"][0]["text"] not in greeting(job, p)
    job["title"] = "<script>alert(1)</script>"
    _, html = build_resume(job, p, [f for f in p["facts"] if f["status"] == "confirmed"])
    assert "<script>" not in html and "&lt;script&gt;" in html


def test_unknown_salary_and_short_jd_excluded(sample_reports):
    p = load_profile(sample_reports)
    job = demo_jobs("r")[0]
    job["salaryText"] = "面议"
    assert not rank(job, Criteria(), p)["eligible"]
    job["salaryText"] = "22-30K"
    job["description"] = "React"
    assert not rank(job, Criteria(), p)["eligible"]


@pytest.mark.parametrize(
    ("text", "intent"),
    [
        ("发份简历看看", "resume_request"),
        ("暂不考虑", "rejection"),
        ("方便约面试吗", "interview"),
        ("能否到岗？", "question"),
    ],
)
def test_classification(text, intent):
    assert classify(text) == intent


def test_mode_ids_isolated():
    assert job_id("boss", "1", "demo") != job_id("boss", "1", "live")


def test_required_missing_stack_stays_out_of_automatic_contacts(sample_reports):
    p = load_profile(sample_reports)
    job = demo_jobs("r")[7]
    match = rank(job, Criteria(roles=["全栈工程师"]), p)
    assert not match["eligible"]
    assert any("Java" in g for g in match["gaps"])


@pytest.mark.parametrize(
    "title",
    [
        "课程顾问 前端（徐汇 ）",
        "前端课程销售顾问",
        "AI应用招生顾问",
        "全栈开发讲师",
        "前端招聘专员",
    ],
)
async def test_development_keyword_does_not_turn_sales_teaching_or_recruiting_into_engineering(
    title, sample_reports
):
    from app.domain.matching import search_filter

    job = demo_jobs("r")[0]
    job["title"] = title
    criteria = Criteria(roles=["前端工程师", "全栈工程师", "AI应用工程师"])
    assert not search_filter(job, criteria)
    assert not rank(job, criteria, load_profile(sample_reports))["eligible"]


def test_full_jd_rejects_misleading_developer_title_with_course_sales_duties(sample_reports):
    from app.domain.matching import search_filter

    job = demo_jobs("r")[0]
    job["title"] = "前端工程师"
    job["description"] = (
        "根据公司提供的客户资源，进行课程咨询，挖掘家长需求；接待来访学员，顾问式销售，促成签约；定期回访跟踪。"
        * 3
    )
    assert not search_filter(job, Criteria(), full=True)
    assert not rank(job, Criteria(), load_profile(sample_reports))["eligible"]


@pytest.mark.parametrize(
    "title", ["前端开发工程师（教育平台）", "销售管理系统前端开发", "全栈开发工程师（课程产品）"]
)
def test_real_developers_building_education_or_sales_software_remain_eligible(
    title, sample_reports
):
    from app.domain.matching import search_filter

    job = demo_jobs("r")[0]
    job["title"] = title
    job["description"] = (
        "负责教育机构销售管理系统的前端开发和组件开发，基于React、TypeScript完成课程咨询、意向学员及顾问式销售业务页面，开发接口对接，优化应用性能。"
        * 3
    )
    criteria = Criteria(roles=["前端工程师", "全栈工程师"])
    assert search_filter(job, criteria, full=True)
    assert rank(job, criteria, load_profile(sample_reports))["eligible"]


@pytest.mark.parametrize(
    "title",
    [
        "带薪培训的前端接待-助贷新人保底15000",
        "前端接待 无责7000",
        "前端汽车咨询顾问",
        "前端贷款顾问",
        "AI应用客服",
    ],
)
def test_front_office_sales_titles_are_not_development_jobs_even_with_technical_keywords(
    title, sample_reports
):
    from app.domain.matching import occupation_mismatch, search_filter

    job = demo_jobs("r")[0]
    job["title"] = title
    criteria = Criteria(roles=["前端工程师", "AI应用"])
    assert occupation_mismatch(job, criteria.roles)
    assert not search_filter(job, criteria)
    assert not rank(job, criteria, load_profile(sample_reports))["eligible"]


@pytest.mark.parametrize("title", ["前端工程师", "前端"])
def test_loan_sales_jd_cannot_pass_as_software_engineering(title, sample_reports):
    from app.domain.matching import search_filter

    job = demo_jobs("r")[0]
    job["title"] = title
    job["description"] = (
        "公司提供精准客户资源，通过电话沟通了解客户需求，邀约客户上门面谈，"
        "定制银行融资方案，受理贷款申请。无责底薪加高提成，新人一周开单，"
        "业绩提成上不封顶。带薪培训，一对一教到你会，小白也能快速上手。"
    )
    assert not search_filter(job, Criteria(), full=True)
    assert not rank(job, Criteria(), load_profile(sample_reports))["eligible"]


@pytest.mark.parametrize(
    "title",
    ["助贷系统前端开发工程师", "贷款平台全栈开发", "客户接待系统前端工程师"],
)
def test_engineers_building_loan_or_customer_service_software_are_not_excluded(
    title, sample_reports
):
    from app.domain.matching import search_filter

    job = demo_jobs("r")[0]
    job["title"] = title
    job["description"] = (
        "负责银行融资与贷款申请系统的前端开发，使用 React、TypeScript 编写页面和组件。"
        "开发接口对接，维护客户资源管理模块，支持邀约客户和业绩提成业务。"
        "优化应用性能，完善组件测试和前端工程化。"
    )
    criteria = Criteria(roles=["前端工程师", "全栈工程师"])
    assert search_filter(job, criteria, full=True)
    assert rank(job, criteria, load_profile(sample_reports))["eligible"]


def test_company_size_facet_is_rechecked_when_card_exposes_its_range(sample_reports):
    from app.domain.matching import search_filter

    job = demo_jobs("r")[0]
    criteria = Criteria(companySizeMin=500)
    job["companySizeText"] = "100-499人"
    assert not search_filter(job, criteria)
    assert not rank(job, criteria, load_profile(sample_reports))["eligible"]
    job["companySizeText"] = "500-999人"
    assert search_filter(job, criteria)
    assert rank(job, criteria, load_profile(sample_reports))["eligible"]


@pytest.mark.parametrize(
    ("title", "description"),
    [
        (
            "京东德邦-AI全栈（偏FDE)",
            "负责公司 API 接口的 MCP 设计与封装，设计 workflow，具备后端开发经验。",
        ),
        (
            "软件解决方案专家（NVIDIA 全栈）",
            "构建 PyTorch 推理原型，交付 CUDA 性能优化方案，精通 Python 与 Linux。",
        ),
        (
            "服务器开发工程师（全栈方向）",
            "实现服务端状态同步和网络编程，具有 C++ 调试与多人游戏同步经验。",
        ),
        (
            "OD项目/ python，Java，前端，C语言，测试",
            "招聘 Python、Java、前端、C 语言工程方向，要求具有独立编程能力。",
        ),
        (
            "AI 应用工程师（企业落地方向）",
            "负责内部应用方案的落地与验证，参与业务需求评估、技术方案设计和交付。",
        ),
    ],
)
def test_technical_roles_with_unconventional_titles_are_not_treated_as_front_office(
    title, description
):
    from app.domain.matching import occupation_mismatch

    job = {"title": title, "description": description * 4}
    assert not occupation_mismatch(job, ["前端工程师", "全栈工程师", "AI应用工程师"])


def test_chip_frontend_design_is_distinct_from_software_frontend():
    from app.domain.matching import occupation_mismatch

    job = {"title": "数字前端设计工程师（上海）", "description": "负责芯片 RTL 与 Verilog 逻辑设计"}
    assert "芯片" in occupation_mismatch(job, ["前端工程师", "全栈工程师", "AI应用工程师"])
    assert not occupation_mismatch(job, ["数字前端设计工程师"])
