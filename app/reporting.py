"""Read-only loader for the nightly reporting database export.

Files are opened for reading only and the loaded data is immutable (frozen dataclasses
behind read-only mappings). Nothing in this module writes to the export folder.
"""

from __future__ import annotations

import csv
import json
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

PRODUCTS_FILE = "products.csv"
CUSTOMERS_FILE = "customers.csv"
CONTRACTS_FILE = "contract_prices.csv"
APPROVERS_FILE = "approvers.csv"
METADATA_FILE = "export_metadata.json"


class ReportingDataError(ValueError):
    """The export is unreadable or malformed."""


@dataclass(frozen=True)
class Product:
    part_number: str
    description: str
    category: str
    unit: str
    list_price: Decimal | None  # None when the export has no price for the part
    status: str
    replaced_by: str | None
    primary_warehouse: str | None


@dataclass(frozen=True)
class Customer:
    customer_id: str
    name: str
    region: str
    pricing_tier: str


@dataclass(frozen=True)
class ContractPrice:
    customer_id: str
    part_number: str
    contract_price: Decimal | None
    valid_from: date
    valid_to: date  # inclusive

    def is_valid_on(self, day: date) -> bool:
        return self.valid_from <= day <= self.valid_to

    def is_expired_on(self, day: date) -> bool:
        return day > self.valid_to


@dataclass(frozen=True)
class Approver:
    approver_id: str
    name: str
    role: str
    region: str
    backup_approver_id: str | None
    out_of_office_from: date | None
    out_of_office_to: date | None  # inclusive


@dataclass(frozen=True)
class ExportMetadata:
    source: str
    exported_at: datetime
    tables: tuple[str, ...]
    note: str


@dataclass(frozen=True)
class ReportingDatabase:
    products: Mapping[str, Product]
    customers: Mapping[str, Customer]
    contracts: Mapping[tuple[str, str], tuple[ContractPrice, ...]]  # (customer_id, part_number)
    approvers: Mapping[str, Approver]
    metadata: ExportMetadata

    def contracts_for(self, customer_id: str, part_number: str) -> tuple[ContractPrice, ...]:
        return self.contracts.get((customer_id, part_number), ())


# --- parsing helpers -------------------------------------------------------------------------


def _blank(value: str | None) -> bool:
    return value is None or value.strip() == ""


def _opt(value: str | None) -> str | None:
    return None if _blank(value) else value.strip()


def _money(value: str | None, where: str) -> Decimal | None:
    if _blank(value):
        return None
    try:
        amount = Decimal(value.strip())
    except InvalidOperation as exc:
        raise ReportingDataError(f"{where}: not a number: {value!r}") from exc
    if not amount.is_finite() or amount < 0:
        raise ReportingDataError(f"{where}: invalid price: {value!r}")
    return amount


def _date(value: str | None, where: str, required: bool = True) -> date | None:
    if _blank(value):
        if required:
            raise ReportingDataError(f"{where}: missing date")
        return None
    try:
        return date.fromisoformat(value.strip())
    except ValueError as exc:
        raise ReportingDataError(f"{where}: not an ISO date: {value!r}") from exc


def _read_csv(path: Path, required: set[str]) -> list[tuple[int, dict[str, str]]]:
    if not path.is_file():
        raise ReportingDataError(f"missing export file: {path}")
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle)
        missing = required - set(reader.fieldnames or ())
        if missing:
            raise ReportingDataError(f"{path.name}: missing columns {sorted(missing)}")
        # Row numbers count the header as line 1, matching what a spreadsheet shows.
        return [(index, row) for index, row in enumerate(reader, start=2)]


# --- table loaders ---------------------------------------------------------------------------


def _load_products(folder: Path) -> dict[str, Product]:
    rows = _read_csv(
        folder / PRODUCTS_FILE,
        {"part_number", "description", "category", "unit", "list_price", "status",
         "replaced_by", "primary_warehouse"},
    )
    products: dict[str, Product] = {}
    for line, row in rows:
        where = f"{PRODUCTS_FILE} line {line}"
        part = (row["part_number"] or "").strip()
        if not part:
            raise ReportingDataError(f"{where}: missing part_number")
        if part in products:
            raise ReportingDataError(f"{where}: duplicate part_number {part}")
        products[part] = Product(
            part_number=part,
            description=(row["description"] or "").strip(),
            category=(row["category"] or "").strip(),
            unit=(row["unit"] or "").strip(),
            list_price=_money(row["list_price"], where),
            status=(row["status"] or "").strip(),
            replaced_by=_opt(row["replaced_by"]),
            primary_warehouse=_opt(row["primary_warehouse"]),
        )
    return products


def _load_customers(folder: Path) -> dict[str, Customer]:
    rows = _read_csv(folder / CUSTOMERS_FILE, {"customer_id", "name", "region", "pricing_tier"})
    customers: dict[str, Customer] = {}
    for line, row in rows:
        where = f"{CUSTOMERS_FILE} line {line}"
        cid = (row["customer_id"] or "").strip()
        if not cid:
            raise ReportingDataError(f"{where}: missing customer_id")
        if cid in customers:
            raise ReportingDataError(f"{where}: duplicate customer_id {cid}")
        customers[cid] = Customer(
            customer_id=cid,
            name=(row["name"] or "").strip(),
            region=(row["region"] or "").strip(),
            pricing_tier=(row["pricing_tier"] or "").strip(),
        )
    return customers


def _load_contracts(folder: Path) -> dict[tuple[str, str], tuple[ContractPrice, ...]]:
    rows = _read_csv(
        folder / CONTRACTS_FILE,
        {"customer_id", "part_number", "contract_price", "valid_from", "valid_to"},
    )
    grouped: dict[tuple[str, str], list[ContractPrice]] = defaultdict(list)
    for line, row in rows:
        where = f"{CONTRACTS_FILE} line {line}"
        cid = (row["customer_id"] or "").strip()
        part = (row["part_number"] or "").strip()
        if not cid or not part:
            raise ReportingDataError(f"{where}: missing customer_id or part_number")
        valid_from = _date(row["valid_from"], where)
        valid_to = _date(row["valid_to"], where)
        if valid_to < valid_from:
            raise ReportingDataError(f"{where}: valid_to is before valid_from")
        # A customer/part pair may have several rows (e.g. last year's and this year's).
        grouped[(cid, part)].append(
            ContractPrice(
                customer_id=cid,
                part_number=part,
                contract_price=_money(row["contract_price"], where),
                valid_from=valid_from,
                valid_to=valid_to,
            )
        )
    return {key: tuple(value) for key, value in grouped.items()}


def _load_approvers(folder: Path) -> dict[str, Approver]:
    rows = _read_csv(
        folder / APPROVERS_FILE,
        {"approver_id", "name", "role", "region", "backup_approver_id",
         "out_of_office_from", "out_of_office_to"},
    )
    approvers: dict[str, Approver] = {}
    for line, row in rows:
        where = f"{APPROVERS_FILE} line {line}"
        aid = (row["approver_id"] or "").strip()
        if not aid:
            raise ReportingDataError(f"{where}: missing approver_id")
        if aid in approvers:
            raise ReportingDataError(f"{where}: duplicate approver_id {aid}")
        approvers[aid] = Approver(
            approver_id=aid,
            name=(row["name"] or "").strip(),
            role=(row["role"] or "").strip(),
            region=(row["region"] or "").strip(),
            backup_approver_id=_opt(row["backup_approver_id"]),
            out_of_office_from=_date(row["out_of_office_from"], where, required=False),
            out_of_office_to=_date(row["out_of_office_to"], where, required=False),
        )
    return approvers


def _load_metadata(folder: Path) -> ExportMetadata:
    path = folder / METADATA_FILE
    if not path.is_file():
        raise ReportingDataError(f"missing export file: {path}")
    with path.open("r", encoding="utf-8") as handle:
        try:
            raw = json.load(handle)
        except json.JSONDecodeError as exc:
            raise ReportingDataError(f"{METADATA_FILE}: invalid JSON") from exc
    try:
        exported_at = datetime.fromisoformat(raw["exported_at"])
    except (KeyError, TypeError, ValueError) as exc:
        raise ReportingDataError(f"{METADATA_FILE}: missing or invalid exported_at") from exc
    if exported_at.tzinfo is None:
        raise ReportingDataError(f"{METADATA_FILE}: exported_at has no UTC offset")
    return ExportMetadata(
        source=str(raw.get("source", "")),
        exported_at=exported_at,
        tables=tuple(raw.get("tables", ())),
        note=str(raw.get("note", "")),
    )


def load_reporting_database(folder: Path | str) -> ReportingDatabase:
    folder = Path(folder)
    return ReportingDatabase(
        products=MappingProxyType(_load_products(folder)),
        customers=MappingProxyType(_load_customers(folder)),
        contracts=MappingProxyType(_load_contracts(folder)),
        approvers=MappingProxyType(_load_approvers(folder)),
        metadata=_load_metadata(folder),
    )
