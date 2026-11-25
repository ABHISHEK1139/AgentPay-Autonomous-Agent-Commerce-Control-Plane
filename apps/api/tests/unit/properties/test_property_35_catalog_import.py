"""Property 35: Catalog import records provenance and skips bad records (Requirements 25.2, 25.3).

# Feature: production-readiness-gap-closure, Property 35: Catalog import records provenance and skips bad records
Validates: Requirements 25.2, 25.3, 25.4

Specification:
For any batch that mixes valid synthetic records with records that have a missing price,
a non-numeric price, a negative stock level, or an unsupported currency, the Catalog_Loader
SHALL import exactly the valid records, record Evidence with source type, source ID, and
observed-at time for every imported field, and log the ID and reason of each skipped record.
"""

from __future__ import annotations

import logging
from typing import Any

from hypothesis import given, settings
from hypothesis import strategies as st

from agentpay.adapters.catalog.open_data_loader import OpenPricesCatalogLoader
from agentpay.adapters.in_memory.commerce_repository import (
    InMemoryEvidenceRepository,
    InMemoryInventoryRepository,
    InMemoryProductRepository,
    InMemoryVariantRepository,
)
from agentpay.domain.evidence import EvidenceSourceType
from agentpay.domain.money import Money
from properties.strategies import currency_codes, decimal_price_strings

UNSUPPORTED_CURRENCIES = ["XYZ", "FOO", "INVALID", "ZZZ", "ABC", "BTC"]
BAD_PRICES = ["N/A", "free", "12.34.56", "abc", "-10.00", "+50.00"]


@st.composite
def valid_record_strategy(draw: st.DrawFn, record_id: str) -> dict[str, Any]:
    """Generates a valid catalog record."""
    curr = draw(currency_codes())
    price_str = draw(decimal_price_strings(curr))
    stock_val = draw(st.integers(min_value=0, max_value=5000))
    # GS1 restricted circulation prefix 20-29 (12-digit format avoids Luhn check false positives)
    barcode_suffix = draw(st.integers(min_value=1000000000, max_value=9999999999))
    product_code = f"20{barcode_suffix}"
    product_name = draw(
        st.sampled_from(
            [
                "Organic Whole Milk 1L",
                "Sourdough Bread 500g",
                "Extra Virgin Olive Oil 750ml",
                "Green Tea Leaves 100g",
                "Basmati Rice 1kg",
                "Rolled Oats 1kg",
                "Salted Butter 250g",
                "Dark Chocolate 70% 100g",
            ]
        )
    )
    category = draw(
        st.sampled_from(["dairy", "bakery", "condiments", "beverages", "grains", "snacks"])
    )

    return {
        "id": record_id,
        "product_code": product_code,
        "product_name": f"{product_name} ({record_id})",
        "category_tag": category,
        "description": f"Quality {product_name} sourced ethically.",
        "price": price_str,
        "currency": curr,
        "stock": stock_val,
        # Contributor and location fields to verify stripping
        "owner": f"contributor_{record_id}",
        "location_city": "Metropolis",
        "proof_id": 9999,
    }


@st.composite
def bad_record_strategy(draw: st.DrawFn, record_id: str) -> tuple[dict[str, Any], str]:
    """Generates an invalid record with a specific defect and returns (record, expected_reason_keyword)."""
    defect_type = draw(
        st.sampled_from(
            ["missing_price", "non_numeric_price", "negative_stock", "unsupported_currency"]
        )
    )
    base = draw(valid_record_strategy(record_id))

    if defect_type == "missing_price":
        # Missing price: omitted, None, or empty string
        val = draw(st.sampled_from([None, ""]))
        base["price"] = val
        return base, "missing_price"

    if defect_type == "non_numeric_price":
        val = draw(st.sampled_from(BAD_PRICES))
        base["price"] = val
        return base, "non_numeric_price"

    if defect_type == "negative_stock":
        neg_stock = draw(st.integers(min_value=-1000, max_value=-1))
        base["stock"] = neg_stock
        return base, "negative_stock"

    # unsupported_currency
    bad_curr = draw(st.sampled_from(UNSUPPORTED_CURRENCIES))
    base["currency"] = bad_curr
    return base, "unsupported_currency"


@st.composite
def mixed_catalog_batch_strategy(
    draw: st.DrawFn,
) -> tuple[list[dict[str, Any]], set[str], dict[str, str]]:
    """Generates a mixed batch of valid and invalid records with unique IDs.

    Returns:
    - mixed_records: list of all record dicts
    - valid_ids: set of record IDs that are valid
    - expected_skipped: dict mapping skipped record ID -> expected defect keyword
    """
    n_valid = draw(st.integers(min_value=1, max_value=8))
    n_bad = draw(st.integers(min_value=1, max_value=8))

    records: list[dict[str, Any]] = []
    valid_ids: set[str] = set()
    expected_skipped: dict[str, str] = {}

    idx = 1
    for _ in range(n_valid):
        rec_id = f"val_{idx:03d}"
        rec = draw(valid_record_strategy(rec_id))
        records.append(rec)
        valid_ids.add(rec_id)
        idx += 1

    for _ in range(n_bad):
        rec_id = f"bad_{idx:03d}"
        rec, defect = draw(bad_record_strategy(rec_id))
        records.append(rec)
        expected_skipped[rec_id] = defect
        idx += 1

    # Shuffle the batch
    shuffled_indices = draw(st.permutations(range(len(records))))
    mixed_records = [records[i] for i in shuffled_indices]

    return mixed_records, valid_ids, expected_skipped


class ListLogHandler(logging.Handler):
    """Custom log handler capturing records per Hypothesis iteration."""

    def __init__(self) -> None:
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


@given(
    batch_data=mixed_catalog_batch_strategy(),
    tenant_id=st.sampled_from(["tenant_alpha", "tenant_beta"]),
)
@settings(max_examples=100, deadline=None)
def test_property_35_catalog_import_records_provenance_and_skips_bad(
    batch_data: tuple[list[dict[str, Any]], set[str], dict[str, str]],
    tenant_id: str,
) -> None:
    # Feature: production-readiness-gap-closure, Property 35: Catalog import records provenance and skips bad records
    mixed_records, valid_ids, expected_skipped = batch_data

    product_repo = InMemoryProductRepository()
    variant_repo = InMemoryVariantRepository()
    inventory_repo = InMemoryInventoryRepository()
    evidence_repo = InMemoryEvidenceRepository()

    loader = OpenPricesCatalogLoader(
        product_repo=product_repo,
        variant_repo=variant_repo,
        inventory_repo=inventory_repo,
        evidence_repo=evidence_repo,
    )

    log_handler = ListLogHandler()
    target_logger = logging.getLogger("agentpay.adapters.catalog.open_data_loader")
    target_logger.disabled = False
    old_level = target_logger.level
    target_logger.setLevel(logging.WARNING)
    target_logger.addHandler(log_handler)

    try:
        result = loader.import_records(mixed_records, tenant_id=tenant_id)
    finally:
        target_logger.removeHandler(log_handler)
        target_logger.setLevel(old_level)

    # 1. Count conservation: imported == valid, skipped == bad
    assert len(result.imported) == len(valid_ids), (
        f"Expected {len(valid_ids)} imported, got {len(result.imported)}"
    )
    assert len(result.skipped) == len(expected_skipped), (
        f"Expected {len(expected_skipped)} skipped, got {len(result.skipped)}"
    )
    assert result.total_records == len(mixed_records)
    assert result.imported_count == len(valid_ids)
    assert result.skipped_count == len(expected_skipped)

    # 2. Skip accuracy: verify every bad record ID and reason
    actual_skipped_ids = {s.record_id for s in result.skipped}
    assert actual_skipped_ids == set(expected_skipped.keys())

    for skipped_rec in result.skipped:
        expected_keyword = expected_skipped[skipped_rec.record_id]
        assert expected_keyword in skipped_rec.reason, (
            f"Record {skipped_rec.record_id}: expected reason to contain '{expected_keyword}', "
            f"got '{skipped_rec.reason}'"
        )
        # Check that warning was emitted in logs for each skipped record
        assert any(
            skipped_rec.record_id in record.getMessage() and expected_keyword in record.getMessage()
            for record in log_handler.records
            if record.levelno >= logging.WARNING
        ), f"Missing log warning for skipped record {skipped_rec.record_id}"

    # Index valid raw records for exact matching
    raw_by_id = {r["id"]: r for r in mixed_records if r["id"] in valid_ids}

    # 3. Provenance & Exact Conversion for each imported record
    for imported_rec in result.imported:
        rec_id = imported_rec.product.product_id.removeprefix("prod_")
        assert rec_id in valid_ids
        raw_rec = raw_by_id[rec_id]

        # Exact money conversion without floating point
        expected_money = Money.from_decimal(str(raw_rec["price"]), str(raw_rec["currency"]).upper())
        assert imported_rec.variant.price == expected_money
        assert imported_rec.variant.price.minor_units == expected_money.minor_units

        # Inventory stock conservation
        assert imported_rec.inventory.available == raw_rec["stock"]

        # Provenance: Evidence records generated for every imported field
        assert len(imported_rec.evidence) >= 4
        ev_field_names = {ev.field_name for ev in imported_rec.evidence}
        assert {"price", "inventory", "name", "description"}.issubset(ev_field_names)

        for ev in imported_rec.evidence:
            assert ev.tenant_id == tenant_id
            assert ev.observed_at.tzinfo is not None
            assert ev.source.type in (EvidenceSourceType.EXTERNAL_API, EvidenceSourceType.SYSTEM)
            assert f"open_prices:{rec_id}" in ev.source.id or "default_stock" in ev.source.id
            assert ev.resource_id in (
                imported_rec.product.product_id,
                imported_rec.variant.variant_id,
            )

            # PII & location fields are never stored in evidence
            assert raw_rec["owner"] not in ev.value
            assert raw_rec["location_city"] not in ev.value

        # PII & location fields are never stored in product or variant
        assert raw_rec["owner"] not in imported_rec.product.name
        assert raw_rec["owner"] not in imported_rec.product.description
        assert raw_rec["location_city"] not in imported_rec.product.name
        assert raw_rec["location_city"] not in imported_rec.product.description

        # Repositories persistence verification
        persisted_prod = product_repo.get(tenant_id, imported_rec.product.product_id)
        assert persisted_prod == imported_rec.product

        persisted_var = variant_repo.get(tenant_id, imported_rec.variant.variant_id)
        assert persisted_var == imported_rec.variant

        persisted_inv = inventory_repo.get(tenant_id, imported_rec.variant.variant_id)
        assert persisted_inv == imported_rec.inventory
