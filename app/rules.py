"""Approval thresholds, loaded from config/approval_rules.json (approval_rules.md, made configurable)."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path

from pydantic import BaseModel, ConfigDict, Field, model_validator


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class SpecialistOnlyRule(_Frozen):
    max_effective_discount_pct: Decimal = Field(ge=0, le=100)  # inclusive: "15% or less"
    net_total_below: Decimal = Field(gt=0)                     # exclusive: "under $25,000"


class RegionalManagerRule(_Frozen):
    role: str = Field(min_length=1)
    max_effective_discount_pct: Decimal = Field(ge=0, le=100)  # inclusive: "up to 25%"


class VpRule(_Frozen):
    role: str = Field(min_length=1)


class LineReviewRule(_Frozen):
    min_extraction_confidence: Decimal = Field(ge=0, le=1)     # below this needs a specialist
    max_stock_age_hours: Decimal = Field(gt=0)


class DataFreshnessRule(_Frozen):
    max_export_age_hours: Decimal = Field(gt=0)


class DuplicateRule(_Frozen):
    window_hours: Decimal = Field(gt=0)


class ApprovalRules(_Frozen):
    specialist_role: str = Field(min_length=1)
    specialist_only: SpecialistOnlyRule
    regional_manager: RegionalManagerRule
    vp: VpRule
    line_review: LineReviewRule
    data_freshness: DataFreshnessRule
    duplicates: DuplicateRule

    @model_validator(mode="after")
    def _tiers_ascend(self) -> "ApprovalRules":
        if self.specialist_only.max_effective_discount_pct > self.regional_manager.max_effective_discount_pct:
            raise ValueError("specialist_only discount limit must not exceed the regional_manager limit")
        return self


def load_rules(path: Path | str) -> ApprovalRules:
    with Path(path).open("r", encoding="utf-8") as handle:
        return ApprovalRules.model_validate_json(handle.read())
