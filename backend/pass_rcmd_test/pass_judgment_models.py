"""패스 적용 판정과 일자별 근거 검수의 구조화 응답."""

from typing import Literal

from pydantic import BaseModel, Field

Status = Literal["applies", "does_not_apply", "conditional", "insufficient_info"]


class Finding(BaseModel):
    status: Status
    reason: str
    conditions: list[str]
    missing_information: list[str]
    chunk_ids: list[str]


class FareFinding(Finding):
    kind: Literal["base_fare", "seat_train", "extra_charge"]


class SegmentFinding(BaseModel):
    segment_id: str
    coverage: Finding
    fare_findings: list[FareFinding]


class DayFinding(BaseModel):
    day_index: int
    date_rule: Finding
    segments: list[SegmentFinding]


class PassJudgment(BaseModel):
    eligibility: Finding
    days: list[DayFinding]


class ReviewIssue(BaseModel):
    scope_id: str
    kind: Literal["contradiction", "missing_evidence", "omission"]
    topic: Literal[
        "date", "eligibility", "coverage", "train_or_seat", "fare_or_supplement"
    ]
    reason: str
    evidence_ids: list[str]


class DayReview(BaseModel):
    day_index: int
    date: str
    verdict: Literal["entailment", "contradiction", "neutral"]
    reason: str
    evidence_ids: list[str]
    issues: list[ReviewIssue]


class Traveler(BaseModel):
    age: int | None = Field(default=None, ge=0, strict=True)
