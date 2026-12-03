"""Runtime settings, read from environment variables.

RIDGELINE_REFERENCE_TIME              ISO 8601 with a UTC offset; "now" for pricing, freshness and
                                      out-of-office checks. Default: 2026-10-12T09:30:00-05:00.
RIDGELINE_REPORTING_DIR               Reporting database export folder. Default: data/reporting_db
RIDGELINE_RULES_FILE                  Approval thresholds. Default: config/approval_rules.json
RIDGELINE_DB_PATH                     SQLite file for quotes, approval steps and audit log.
                                      Default: var/ridgeline.db

Stock API client:
RIDGELINE_STOCK_API_URL               Default: http://localhost:8080
RIDGELINE_STOCK_TIMEOUT_SECONDS       Per-request timeout. Default: 5
RIDGELINE_STOCK_MAX_RETRIES           Retries after the first attempt. Default: 3
RIDGELINE_STOCK_BACKOFF_BASE_SECONDS  First retry delay, doubled each retry. Default: 0.5
RIDGELINE_STOCK_BACKOFF_MAX_SECONDS   Cap on any single wait, including Retry-After. Default: 8
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

from app.rules import ApprovalRules, load_rules

PROJECT_ROOT = Path(__file__).resolve().parent.parent
CENTRAL = ZoneInfo("America/Chicago")

DEFAULT_REFERENCE_TIME = "2026-10-12T09:30:00-05:00"
DEFAULT_REPORTING_DIR = PROJECT_ROOT / "data" / "reporting_db"
DEFAULT_RULES_FILE = PROJECT_ROOT / "config" / "approval_rules.json"
DEFAULT_DB_PATH = PROJECT_ROOT / "var" / "ridgeline.db"


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class StockApiSettings:
    base_url: str = "http://localhost:8080"
    timeout_seconds: float = 5.0
    max_retries: int = 3
    backoff_base_seconds: float = 0.5
    backoff_max_seconds: float = 8.0


@dataclass(frozen=True)
class Settings:
    reference_time: datetime
    reporting_dir: Path
    rules: ApprovalRules
    stock_api: StockApiSettings = StockApiSettings()
    db_path: Path = DEFAULT_DB_PATH

    @property
    def business_date(self) -> date:
        """The calendar date in Central time: contract validity and out-of-office checks."""
        return self.reference_time.astimezone(CENTRAL).date()

    @property
    def export_max_age(self) -> timedelta:
        return timedelta(hours=float(self.rules.data_freshness.max_export_age_hours))


def parse_reference_time(value: str) -> datetime:
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError as exc:
        raise ConfigError(f"RIDGELINE_REFERENCE_TIME is not ISO 8601: {value!r}") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ConfigError(
            f"RIDGELINE_REFERENCE_TIME must include a UTC offset, e.g. -05:00: {value!r}"
        )
    return parsed


def _number(env, name: str, default: float, *, integer: bool = False, minimum: float = 0) -> float:
    raw = env.get(name)
    if not raw:
        return default
    try:
        value = int(raw) if integer else float(raw)
    except ValueError as exc:
        raise ConfigError(f"{name} is not a number: {raw!r}") from exc
    if value < minimum or value != value:  # also rejects NaN
        raise ConfigError(f"{name} must be at least {minimum}: {raw!r}")
    return value


def load_settings(env: dict[str, str] | None = None) -> Settings:
    env = os.environ if env is None else env
    defaults = StockApiSettings()
    stock = StockApiSettings(
        base_url=(env.get("RIDGELINE_STOCK_API_URL") or defaults.base_url).rstrip("/"),
        timeout_seconds=_number(env, "RIDGELINE_STOCK_TIMEOUT_SECONDS", defaults.timeout_seconds, minimum=0.01),
        max_retries=int(_number(env, "RIDGELINE_STOCK_MAX_RETRIES", defaults.max_retries, integer=True)),
        backoff_base_seconds=_number(env, "RIDGELINE_STOCK_BACKOFF_BASE_SECONDS", defaults.backoff_base_seconds),
        backoff_max_seconds=_number(env, "RIDGELINE_STOCK_BACKOFF_MAX_SECONDS", defaults.backoff_max_seconds),
    )
    return Settings(
        reference_time=parse_reference_time(
            env.get("RIDGELINE_REFERENCE_TIME") or DEFAULT_REFERENCE_TIME
        ),
        reporting_dir=Path(env.get("RIDGELINE_REPORTING_DIR") or DEFAULT_REPORTING_DIR),
        rules=load_rules(env.get("RIDGELINE_RULES_FILE") or DEFAULT_RULES_FILE),
        stock_api=stock,
        db_path=Path(env.get("RIDGELINE_DB_PATH") or DEFAULT_DB_PATH),
    )
