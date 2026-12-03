from __future__ import annotations

from decimal import Decimal
from pathlib import Path

import pytest

from app.config import DEFAULT_RULES_FILE, PROJECT_ROOT, Settings, parse_reference_time
from app.models import Draft
from app.rules import load_rules

REFERENCE = "2026-10-12T09:30:00-05:00"
RULES = load_rules(DEFAULT_RULES_FILE)


def make_settings(reference: str = REFERENCE, folder: Path | None = None, hours: int = 36) -> Settings:
    rules = RULES.model_copy(update={
        "data_freshness": RULES.data_freshness.model_copy(update={"max_export_age_hours": Decimal(hours)})
    })
    return Settings(
        reference_time=parse_reference_time(reference),
        reporting_dir=folder or PROJECT_ROOT / "data" / "reporting_db",
        rules=rules,
    )


def make_draft(lines, customer_id="C1", discount=0, draft_id="D1", rfq_id="R1") -> Draft:
    return Draft.model_validate({
        "draft_id": draft_id,
        "rfq_id": rfq_id,
        "customer_id": customer_id,
        "created_at": "2026-10-12T08:00:00-05:00",
        "prepared_by": "S01",
        "proposed_discount_pct": discount,
        "lines": [
            {"line": i, "part_number": part, "quantity": qty, "unit": "EA",
             "extraction_confidence": 0.97}
            for i, (part, qty) in enumerate(lines, start=1)
        ],
    })


@pytest.fixture
def export_dir(tmp_path: Path):
    """Writes a tiny reporting export. Pass overrides to replace whole files."""

    def build(
        products: str | None = None,
        contracts: str | None = None,
        exported_at: str = "2026-10-11T02:00:00-05:00",
    ) -> Path:
        (tmp_path / "products.csv").write_text(products or (
            "part_number,description,category,unit,list_price,status,replaced_by,primary_warehouse\n"
            "P1,Widget,Misc,EA,10.00,active,,DAL\n"
            "P2,Gadget,Misc,EA,4.99,active,,PHX\n"
            "P3,Unpriced,Misc,EA,,active,,ATL\n"
        ))
        (tmp_path / "customers.csv").write_text(
            "customer_id,name,region,pricing_tier\nC1,Acme,Central,contract\n"
        )
        (tmp_path / "contract_prices.csv").write_text(
            "customer_id,part_number,contract_price,valid_from,valid_to\n" + (contracts or "")
        )
        (tmp_path / "approvers.csv").write_text(
            "approver_id,name,role,region,backup_approver_id,out_of_office_from,out_of_office_to\n"
            "U1,Pat,regional_manager,Central,U2,2026-10-12,2026-10-16\n"
            "U2,Sam,vp_sales,ALL,,,\n"
        )
        (tmp_path / "export_metadata.json").write_text(
            '{"source": "test", "exported_at": "%s", "tables": [], "note": ""}' % exported_at
        )
        return tmp_path

    return build


D = Decimal
