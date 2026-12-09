from app.domain.boss_filters import boss_filters
from app.domain.schemas import Criteria


def test_native_salary_filter_uses_boss_superset_and_local_exact_check():
    assert boss_filters(Criteria(salaryMin=20, salaryMax=30), None)["salary"] == "406"
    assert boss_filters(Criteria(salaryMin=25, salaryMax=40), None)["salary"] == "406"


def test_native_scale_filter_selects_all_bands_from_minimum():
    assert boss_filters(Criteria(), 500)["scale"] == "304,305,306"
