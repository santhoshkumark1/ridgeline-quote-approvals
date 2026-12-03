"""Reads draft quotes produced by the extraction team."""

from __future__ import annotations

from pathlib import Path

from app.models import Draft, DraftBatch


def load_drafts(path: Path | str) -> list[Draft]:
    with Path(path).open("r", encoding="utf-8") as handle:
        return DraftBatch.model_validate_json(handle.read()).drafts
