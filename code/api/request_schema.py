"""HTTP 입력 검증. 피처 값은 바꾸거나 다시 계산하지 않는다."""
from typing import Annotated
from datetime import datetime

from pydantic import (
    AwareDatetime, BaseModel, ConfigDict, Field, StrictStr, field_validator, model_validator,
)

Count = Annotated[int, Field(strict=True, ge=0, le=2**63 - 1)]
PRNumber = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]


class InputModel(BaseModel):
    model_config = ConfigDict(extra="allow")


class Repository(InputModel):
    full_name: StrictStr | None = None
    stars: Count | None = None
    forks: Count | None = None
    language: StrictStr | None = None


class FileChange(InputModel):
    # None/누락은 원본 함수의 SQL NULL 처리와 동일하게 유지한다.
    filename: StrictStr | None = None
    additions: Count | None = None
    deletions: Count | None = None


class Commit(InputModel):
    sha: StrictStr | None = None
    files: list[FileChange] = Field(default_factory=list)


class PRRequest(InputModel):
    agent: StrictStr
    title: StrictStr | None = None
    body: StrictStr | None = None
    repo: Repository | None = None
    repo_prior_prs: Count | None = None
    commits: list[Commit] | None = None
    files: list[FileChange] | None = None
    pr_number: PRNumber | None = None
    created_at: AwareDatetime | None = None

    @field_validator("created_at", mode="before")
    @classmethod
    def require_iso_datetime(cls, value):
        if value is None:
            return None
        if not isinstance(value, str):
            raise ValueError("created_at은 타임존이 있는 ISO 8601 문자열이어야 합니다")
        if value[10:11] != "T":
            raise ValueError("created_at은 YYYY-MM-DDTHH:MM:SS+09:00 형식이어야 합니다")
        # Pydantic의 epoch 숫자 자동 변환은 허용하지 않는다.
        return datetime.fromisoformat(value.replace("Z", "+00:00"))

    @model_validator(mode="after")
    def require_file_field(self):
        if self.commits is None and self.files is None:
            raise ValueError("commits 또는 files가 필요합니다")
        return self


class PredictionResponse(BaseModel):
    merge_probability: float = Field(ge=0, le=1)
    model_version: str
    elapsed_ms: float = Field(ge=0)


class ErrorDetail(BaseModel):
    code: str
    message: str


class ErrorResponse(BaseModel):
    error: ErrorDetail
