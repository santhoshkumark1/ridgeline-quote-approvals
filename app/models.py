"""Pydantic models for incoming drafts and priced quotes."""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal
from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

# --- input: drafts from the extraction team --------------------------------------------------


class DraftLine(BaseModel):
    model_config = ConfigDict(frozen=True)

    line: int
    part_number: str = Field(min_length=1)
    description: str = ""
    quantity: int = Field(gt=0)
    unit: str
    extraction_confidence: float = Field(ge=0, le=1)


class Draft(BaseModel):
    model_config = ConfigDict(frozen=True)

    draft_id: str = Field(min_length=1)
    rfq_id: str = Field(min_length=1)
    customer_id: str = Field(min_length=1)
    created_at: datetime
    prepared_by: str
    proposed_discount_pct: Decimal = Field(ge=0, le=100)
    lines: tuple[DraftLine, ...] = Field(min_length=1)
    note: str | None = None


class DraftBatch(BaseModel):
    drafts: list[Draft]


# --- output: priced quote --------------------------------------------------------------------


class FlagCode(StrEnum):
    # line level
    CONTRACT_EXPIRED = "contract_expired"          # rule 4: list price used, specialist must look
    CONTRACT_PRICE_MISSING = "contract_price_missing"
    CONTRACT_CONFLICT = "contract_conflict"        # several valid contracts with different prices
    PART_NOT_FOUND = "part_not_found"
    LIST_PRICE_MISSING = "list_price_missing"
    # quote level
    CUSTOMER_NOT_FOUND = "customer_not_found"
    PRICE_MISSING = "price_missing"                # totals left empty
    EXPORT_STALE = "export_stale"                  # rule 10
    EXPORT_AFTER_REFERENCE_TIME = "export_after_reference_time"


class Flag(BaseModel):
    model_config = ConfigDict(frozen=True)

    code: FlagCode
    message: str


class PricedLine(BaseModel):
    line: int
    part_number: str
    quantity: int
    list_unit_price: Decimal | None
    price_source: Literal["contract", "list"] | None
    unit_price: Decimal | None              # contract or list price, before the draft discount
    list_amount: Decimal | None             # quantity x list price
    line_amount: Decimal | None             # quantity x unit_price
    net_amount: Decimal | None              # line_amount after the proposed discount, 2 dp
    flags: list[Flag] = []


class PricedQuote(BaseModel):
    draft_id: str
    rfq_id: str
    customer_id: str
    reference_time: datetime
    proposed_discount_pct: Decimal
    lines: list[PricedLine]
    list_total: Decimal | None
    net_total: Decimal | None
    effective_discount: Decimal | None      # exact fraction, 1 - net/list; use for thresholds
    effective_discount_pct: Decimal | None  # same, as a percentage rounded to 2 dp for display
    export_exported_at: datetime
    export_age_hours: Decimal
    flags: list[Flag] = []

    @property
    def all_flags(self) -> list[Flag]:
        return [*self.flags, *(flag for line in self.lines for flag in line.flags)]

    @property
    def is_flagged(self) -> bool:
        return bool(self.all_flags)
