"""Search page facets published by BOSS's filter options catalogue."""

from app.domain.schemas import Criteria, SearchGroup

SALARY_BANDS = (
    (0, 3, "402"),
    (3, 5, "403"),
    (5, 10, "404"),
    (10, 20, "405"),
    (20, 50, "406"),
    (50, float("inf"), "407"),
)
SCALE_BANDS = ((20, "301"), (99, "302"), (499, "303"), (999, "304"), (9999, "305"))


def boss_filters(criteria: Criteria | SearchGroup, company_size_min: int | None) -> dict[str, str]:
    filters = {}
    high = criteria.salaryMax if criteria.salaryPolicy == "overlap" else float("inf")
    # The page accepts just one salary band. Only use a band that covers
    # the requested interval; exact salary matching still happens locally.
    for lower, upper, code in SALARY_BANDS:
        if criteria.salaryPolicy == "minimum":
            if lower <= criteria.salaryMin <= upper:
                filters["salary"] = code
                break
        elif lower <= criteria.salaryMin <= high <= upper:
            filters["salary"] = code
            break
    if company_size_min is not None:
        selected = [code for upper, code in SCALE_BANDS if upper >= company_size_min]
        if len(selected) < len(SCALE_BANDS):
            filters["scale"] = ",".join([*selected, "306"])
    return filters
