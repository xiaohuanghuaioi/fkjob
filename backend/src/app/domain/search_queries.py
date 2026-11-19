"""Keep site keywords distinct from structured search filters."""

import re
import unicodedata

from app.domain.schemas import SearchGroup

RECRUITMENT_FILLER = {
    "招聘",
    "新岗",
    "新岗位",
    "新发岗位",
    "团队",
    "直招",
    "急招",
    "扩编",
    "名额",
    "新名额",
    "近期",
    "最新",
    "社招",
    "一名",
}


def search_query(query: str, city: str, group: SearchGroup) -> str:
    """Collapse keyword stuffing to a known role, retaining real short variants.

    City and salary are enforced separately by the planner and full-JD checks.
    Adding recruitment filler must not create another supposedly fresh query.
    """
    original = unicodedata.normalize("NFKC", query).strip()
    cleaned = re.sub(
        r"\d+(?:\.\d+)?\s*[kK万]?\s*[-–~至]\s*\d+(?:\.\d+)?\s*[kK万](?:[·•]\d+薪)?",
        " ",
        original,
    ).replace(city, " ")
    words = re.split(r"[\s,，、;；|]+", cleaned)
    cleaned = " ".join(
        word
        for word in words
        if word and word not in RECRUITMENT_FILLER and not re.fullmatch(r"20\d{2}年?", word)
    )
    if not cleaned:
        raise ValueError("搜索词须包含岗位或技术词；城市、薪资和招聘提示由独立条件处理")
    # Preserve useful qualifiers such as 'React 前端' and 'AI Agent Python'.
    # Long concatenations are reduced to the first known role expression.
    if cleaned != original or len(cleaned.split()) > 3 or len(cleaned) > 24:
        candidates = []
        for alias in {*group.queries, *group.roles}:
            match = re.search(
                r"(?<![a-zA-Z0-9])" + re.escape(alias) + r"(?![a-zA-Z0-9])",
                cleaned,
                re.IGNORECASE,
            )
            if match:
                candidates.append((match.start(), -len(alias), alias))
        if candidates:
            return min(candidates)[2]
        if len(cleaned.split()) > 3 or len(cleaned) > 24:
            raise ValueError("请使用一个简短岗位词或技术组合，多个同义词应分批搜索，勿堆叠整句条件")
    return cleaned
