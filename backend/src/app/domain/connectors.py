"""Executable search capabilities shared by chat routing and task planning."""

import json
from pathlib import Path
from typing import Any

# Snapshot of zpData.cityList[*].subLevelModelList from the BOSS city selector:
# https://www.zhipin.com/wapi/zpCommon/data/city.json (2026-12-09).
# Keep city entries only; province and district codes are not city filters.
BOSS_CITY_CODES: dict[str, str] = json.loads(
    Path(__file__).with_name("boss_cities.json").read_text(encoding="utf-8")
)
LIEPIN_CITY_CODES = {
    "上海": ("sh", "020"),
    "合肥": ("hf", "080020"),
    "北京": ("bj", "010"),
    "广州": ("gz", "050020"),
    "深圳": ("sz", "050090"),
    "杭州": ("hz", "070020"),
    "成都": ("cd", "280020"),
    "南京": ("nj", "060020"),
    "苏州": ("su", "060080"),
    "武汉": ("wh", "170020"),
    "重庆": ("cq", "040"),
}


def normalize_city(city: str) -> str:
    city = city.strip()
    if city in BOSS_CITY_CODES:
        return city
    short = city.removesuffix("市")
    return short if short in BOSS_CITY_CODES else city


def search_city_error(connector: str, city: str) -> str:
    codes = LIEPIN_CITY_CODES if connector == "liepin" else BOSS_CITY_CODES
    if city in codes:
        return ""
    name = "猎聘" if connector == "liepin" else "BOSS 直聘"
    return f"未能在{name}的城市选项中识别「{city}」，未执行该地区的自动搜索。"


def search_capabilities(connector: str) -> dict[str, Any]:
    liepin = connector == "liepin"
    return {
        "connector": connector,
        "name": "猎聘" if liepin else "BOSS直聘",
        **(
            {"cities": list(LIEPIN_CITY_CODES)}
            if liepin
            else {"citySource": "BOSS 城市清单，后端根据用户指定的城市名称解析"}
        ),
        "filters": ["city", "roles", "salaryMin", "salaryMax", "salaryPolicy", "excludes"]
        + ([] if liepin else ["companySizeMin"]),
        "multipleRoles": True,
        "perRoleSalary": True,
        "scheduledSearch": {
            "supported": True,
            "recurring": False,
            "timezone": "Asia/Shanghai",
            "tool": "schedule_search",
            "requiresRunningBackend": True,
            "requiresAwakeComputer": True,
            "missedRunPolicy": "启动时间已过时，在后端和浏览器恢复就绪后补执行一次",
        },
        "description": (
            "猎聘支持已列城市、多个岗位方向及各方向月薪区间的组合搜索。"
            "各方向使用简短岗位词，先应用并核实猎聘页面的城市及自定义薪资筛选，"
            "再批量读取职位卡片，复核标题和薪资，逐条读取初筛结果的职位介绍。"
            "保存各关键词的页码和已读岗位，以读完完整JD且符合条件的总数计算目标，"
            "某个方向结果不足可由其他方向补足，不把读完一轮关键词当成收齐。"
            "例如上海25–40K的全栈和AI应用工程师可以直接创建搜索任务。"
            "搜索后与BOSS一样，可生成招呼、明确授权批量发送并查看逐条回执；"
            "发送状态以猎聘聊天记录为准，简历投递仍在原页完成。公司规模筛选暂不支持。"
            if liepin
            else "BOSS支持城市、多个岗位方向、各方向月薪、公司最低人数和排除词组合搜索，"
            "使用页面筛选与后端校验，批量分页读取岗位和完整JD。"
        ),
    }
