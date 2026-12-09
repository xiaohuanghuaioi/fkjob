from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Criteria(Input):
    city: str = "上海"
    roles: list[str] = Field(default_factory=lambda: ["前端工程师"], min_length=1, max_length=60)
    salaryMin: float = Field(default=22, ge=0, le=300)
    salaryMax: float = Field(default=30, ge=0, le=300)
    salaryPolicy: Literal["overlap", "minimum"] = "overlap"
    companySizeMin: int | None = Field(default=None, ge=1, le=1000000)
    budget: int = Field(default=150, ge=1, le=150)
    excludes: list[str] = Field(default_factory=list, max_length=30)
    keywords: list[str] = Field(default_factory=list, max_length=30)

    @model_validator(mode="after")
    def valid_range(self) -> "Criteria":
        if self.salaryMin > self.salaryMax:
            raise ValueError("薪资下限不能高于上限")
        return self


class SearchGroup(Input):
    id: str = Field(pattern=r"^[a-z][a-z0-9_-]{0,39}$")
    name: str = Field(min_length=1, max_length=80)
    roles: list[str] = Field(min_length=1, max_length=12)
    queries: list[str] = Field(min_length=1, max_length=8)
    count: int = Field(ge=1, le=150, strict=True)
    salaryMin: float = Field(ge=0, le=300)
    salaryMax: float = Field(ge=0, le=300)
    salaryPolicy: Literal["overlap", "minimum"] = "overlap"

    @field_validator("roles", "queries")
    @classmethod
    def search_terms(cls, values: list[str]) -> list[str]:
        if any(not value.strip() or len(value.strip()) > 100 for value in values):
            raise ValueError("岗位别名与搜索词必须为 1–100 字")
        return list(dict.fromkeys(value.strip() for value in values))

    @model_validator(mode="after")
    def valid_salary(self) -> "SearchGroup":
        if self.salaryMin > self.salaryMax:
            raise ValueError("分组薪资下限不能高于上限")
        return self


class SearchPlan(Input):
    city: str = Field(min_length=1, max_length=30)
    companySizeMin: int | None = Field(default=None, ge=1, le=1000000)
    total: int = Field(ge=1, le=150, strict=True)
    groups: list[SearchGroup] = Field(min_length=1, max_length=5)
    strategy: Literal["round_robin", "sequential"] = "sequential"
    rotationRequested: bool = Field(default=False, description="用户明确要求穿插或交替搜索")
    listOnly: bool = Field(
        default=False, description="用户明确要求先只收集岗位列表，不逐条读取完整 JD"
    )
    batchSize: int = Field(default=10, ge=1, le=25, strict=True)
    excludeSeen: bool = True
    excludes: list[str] = Field(default_factory=list, max_length=30)
    keywords: list[str] = Field(default_factory=list, max_length=30)
    unsupported: list[str] = Field(default_factory=list, max_length=20)

    @model_validator(mode="after")
    def valid_groups(self) -> "SearchPlan":
        if sum(group.count for group in self.groups) != self.total:
            raise ValueError("每组数量之和必须等于总数量；总数不能超过 150")
        if len({group.id for group in self.groups}) != len(self.groups):
            raise ValueError("分组 ID 不能重复")
        return self

    def criteria(self, group: SearchGroup | None = None) -> Criteria:
        groups = [group] if group else self.groups
        return Criteria(
            city=self.city,
            roles=list(dict.fromkeys(role for item in groups for role in item.roles)),
            salaryMin=min(item.salaryMin for item in groups),
            salaryMax=max(item.salaryMax for item in groups),
            salaryPolicy=group.salaryPolicy if group else "overlap",
            companySizeMin=self.companySizeMin,
            budget=group.count if group else self.total,
            excludes=self.excludes,
            keywords=self.keywords,
        )


class TaskInput(Input):
    prompt: str = Field(min_length=2, max_length=3000)
    mode: Literal["live", "demo"] = "live"
    connector: Literal["boss", "liepin"] | None = None
    criteria: Criteria | None = None
    conversationId: str | None = Field(None, max_length=100)
    scheduledAt: str | None = Field(None, max_length=80)


class MessageInput(TaskInput):
    requestId: str = Field(default_factory=lambda: uuid4().hex, pattern=r"^[a-zA-Z0-9_-]{16,64}$")


class ConversationPatch(Input):
    title: str = Field(min_length=1, max_length=120)

    @field_validator("title")
    @classmethod
    def nonempty_title(cls, value: str) -> str:
        title = " ".join(value.split())
        if not title:
            raise ValueError("对话标题不能为空")
        return title


class JobInput(Input):
    externalId: str = Field(min_length=1, max_length=500)
    platform: Literal["boss", "liepin", "51job", "manual"] = "boss"
    title: str = Field(min_length=1, max_length=300)
    company: str = Field(min_length=1, max_length=300)
    companySizeText: str = Field(default="", max_length=80)
    city: str = Field(default="", max_length=300)
    salaryText: str = Field(default="", max_length=200)
    description: str = Field(default="", max_length=50000)
    url: str = Field(default="", max_length=3000)
    recruiter: str = ""
    recruiterId: str = ""
    activeText: str = ""
    experience: str = ""
    education: str = ""


class ImportInput(Input):
    jobs: list[JobInput] = Field(min_length=1, max_length=1000)
    taskId: str | None = None


class LiepinImportInput(Input):
    jobs: list[JobInput] = Field(min_length=1, max_length=1000)


class ContactInput(Input):
    jobIds: list[str] = Field(min_length=1, max_length=150)
    taskId: str | None = Field(None, max_length=100)


class LiepinContactInput(Input):
    jobId: str = Field(min_length=1, max_length=100)


class GreetingBatchInput(Input):
    taskId: str = Field(min_length=1, max_length=100)
    force: bool = False


class JobPatch(Input):
    greeting: str | None = Field(None, max_length=3000)
    status: Literal["shortlisted", "skipped", "new"] | None = None


class SettingsInput(Input):
    dailyBudget: int = Field(default=150, ge=1, le=150)
    monitorReplies: bool = False
    autoPrepareResume: bool = True
    searchBatchReview: bool = False
    baseUrl: str = "https://api.deepseek.com/v1"
    model: str = Field("deepseek-flash", min_length=1, max_length=200)
    apiKey: str | None = Field(None, max_length=500)


class SearchReviewInput(Input):
    reviewId: str = Field(min_length=1, max_length=100)
    choice: Literal["keep", "skip", "pause"]
    selectedIds: list[str] | None = Field(default=None, max_length=150)
    autoAcceptFuture: bool = False


class FactInput(Input):
    id: str
    status: Literal["confirmed", "review", "excluded"]


class ResultInput(Input):
    ok: bool
    uncertain: bool = False
    code: str | None = Field(None, max_length=80)
    message: str = Field(default="", max_length=2000)
    data: Any = None
    observedData: list[dict[str, Any]] | None = Field(default=None, max_length=1000)
    meta: dict[str, Any] | None = None


class BossContactLimitInput(Input):
    code: Literal["BOSS_CONTACT_LIMIT"]
    message: str = Field(max_length=500)
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    accountId: str = Field(default="", max_length=128)


class BossAccessGuardInput(Input):
    code: Literal["BOSS_ACCESS_RESTRICTED", "VERIFICATION_REQUIRED", "SECURITY_CHECK_LOOP"]
    message: str = Field(max_length=500)
    resumeAfter: str | None = Field(None, max_length=50)


class BossRecoveryCheckInput(Input):
    userConfirmedRestored: bool = False


class HeartbeatInput(Input):
    tabUrl: str = Field(max_length=3000)
    version: str = Field(max_length=30)
    armed: bool = False
    availableQuota: int | None = Field(None, ge=0, le=150)
    accountId: str = Field(default="", max_length=128)
    contactLimit: BossContactLimitInput | None = None
    communicationQuota: "BossCommunicationQuotaInput | None" = None
    accessGuard: BossAccessGuardInput | None = None


class BossCommunicationQuotaInput(Input):
    used: int | None = Field(None, ge=0, le=10000, strict=True)
    remaining: int | None = Field(None, ge=0, le=10000, strict=True)
    message: str = Field(max_length=500)
    day: str = Field(pattern=r"^\d{4}-\d{2}-\d{2}$")
    accountId: str = Field(max_length=128)


class ResolveInput(Input):
    outcome: Literal["sent", "not_sent"]


class BrowserPermissionInput(Input):
    armed: bool
