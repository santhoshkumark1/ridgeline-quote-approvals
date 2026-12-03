from datetime import date, timedelta
from decimal import Decimal

import pytest

from app.config import ConfigError, load_settings
from app.reporting import ReportingDataError, load_reporting_database


def test_loads_export_into_typed_read_only_data(export_dir):
    db = load_reporting_database(export_dir())

    assert db.products["P1"].list_price == Decimal("10.00")
    assert db.products["P3"].list_price is None
    assert db.approvers["U1"].out_of_office_to == date(2026, 10, 16)
    assert db.approvers["U2"].backup_approver_id is None
    with pytest.raises(TypeError):
        db.products["P9"] = db.products["P1"]  # mappings are read-only


def test_loader_never_writes_to_the_export(export_dir):
    folder = export_dir()
    before = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.iterdir()}
    load_reporting_database(folder)
    after = {p.name: (p.stat().st_mtime_ns, p.read_bytes()) for p in folder.iterdir()}
    assert before == after


def test_keeps_every_contract_row_for_a_customer_part(export_dir):
    db = load_reporting_database(export_dir(contracts=(
        "C1,P1,8.00,2025-01-01,2025-12-31\n"
        "C1,P1,9.00,2026-01-01,2026-12-31\n"
    )))
    assert [c.contract_price for c in db.contracts_for("C1", "P1")] == [Decimal("8.00"), Decimal("9.00")]


@pytest.mark.parametrize("products, message", [
    ("part_number,description\nP1,x\n", "missing columns"),
    ("part_number,description,category,unit,list_price,status,replaced_by,primary_warehouse\n"
     "P1,x,c,EA,abc,active,,DAL\n", "not a number"),
    ("part_number,description,category,unit,list_price,status,replaced_by,primary_warehouse\n"
     "P1,x,c,EA,1,active,,DAL\nP1,x,c,EA,1,active,,DAL\n", "duplicate"),
])
def test_rejects_malformed_export(export_dir, products, message):
    with pytest.raises(ReportingDataError, match=message):
        load_reporting_database(export_dir(products=products))


def test_real_export_loads():
    settings = load_settings({})
    db = load_reporting_database(settings.reporting_dir)
    assert len(db.customers) == 10
    assert db.products["RL150432"].replaced_by == "RL120374"
    assert db.metadata.exported_at.isoformat() == "2026-10-11T02:00:00-05:00"


def test_settings_default_reference_time_is_oct_12_0930_central():
    settings = load_settings({})
    assert settings.reference_time.isoformat() == "2026-10-12T09:30:00-05:00"
    assert settings.business_date == date(2026, 10, 12)
    assert settings.export_max_age == timedelta(hours=36)


def test_settings_reference_time_from_environment():
    settings = load_settings({"RIDGELINE_REFERENCE_TIME": "2026-10-13T04:30:00+00:00"})
    # 04:30 UTC is still Oct 12 in Central, so contract validity uses Oct 12.
    assert settings.business_date == date(2026, 10, 12)


@pytest.mark.parametrize("value", ["2026-10-12T09:30:00", "yesterday"])
def test_settings_reject_bad_reference_time(value):
    with pytest.raises(ConfigError):
        load_settings({"RIDGELINE_REFERENCE_TIME": value})


def test_rules_json_loads_exact_thresholds():
    rules = load_settings({}).rules
    assert rules.line_review.min_extraction_confidence == Decimal("0.85")
    assert rules.specialist_only.net_total_below == Decimal("25000")
    assert rules.specialist_only.max_effective_discount_pct == Decimal("15")
    assert rules.regional_manager.max_effective_discount_pct == Decimal("25")
    assert (rules.regional_manager.role, rules.vp.role) == ("regional_manager", "vp_sales")


def test_rules_reject_tiers_out_of_order(tmp_path):
    import json
    from app.rules import load_rules
    raw = json.loads((load_settings({}).rules.model_dump_json()))
    raw["specialist_only"]["max_effective_discount_pct"] = 30
    path = tmp_path / "rules.json"
    path.write_text(json.dumps(raw))
    with pytest.raises(ValueError, match="must not exceed"):
        load_rules(path)
