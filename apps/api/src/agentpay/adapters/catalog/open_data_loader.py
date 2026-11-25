"""Open Prices catalog loader with provenance tracking and defect skipping (§30, Req 25).

Imports external/synthetic catalog records into tenant-partitioned repositories.
Converts prices strictly using integer minor units via Money.from_decimal without float steps.
Drops personal, location, and proof fields.
Records complete Evidence provenance for every imported field.
Skips malformed records and logs reasons.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any

from agentpay.application.ports.commerce_port import (
    EvidenceRepository,
    InventoryRepository,
    MerchantRepository,
    ProductRepository,
    VariantRepository,
)
from agentpay.domain.commerce import (
    Inventory,
    Product,
    ProductVariant,
)
from agentpay.domain.currencies import CurrencyRegistry
from agentpay.domain.errors import (
    InvalidCommerceError,
    InvalidCurrencyError,
    InvalidMoneyError,
    NegativeMoneyError,
)
from agentpay.domain.evidence import (
    Evidence,
    EvidenceSource,
    EvidenceSourceType,
    EvidenceType,
)
from agentpay.domain.money import Money

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class SkippedRecord:
    """Record of a skipped catalog entry and its reason (Req 25.3)."""

    record_id: str
    reason: str
    raw_record: dict[str, Any] | None = None
    details: str = ""


@dataclass(frozen=True, slots=True)
class ImportedRecord:
    """Imported domain entities and captured evidence for a valid catalog item (Req 25.2)."""

    product: Product
    variant: ProductVariant
    inventory: Inventory
    evidence: list[Evidence]


@dataclass(frozen=True, slots=True)
class CatalogImportResult:
    """Consolidated summary of a catalog import run (Req 25.2, 25.3, Property 35)."""

    imported: list[ImportedRecord]
    skipped: list[SkippedRecord]

    @property
    def total_records(self) -> int:
        return len(self.imported) + len(self.skipped)

    @property
    def imported_count(self) -> int:
        return len(self.imported)

    @property
    def skipped_count(self) -> int:
        return len(self.skipped)

    @property
    def skipped_records(self) -> list[SkippedRecord]:
        return self.skipped

    @property
    def imported_product_ids(self) -> list[str]:
        return [r.product.product_id for r in self.imported]

    @property
    def imported_variant_ids(self) -> list[str]:
        return [r.variant.variant_id for r in self.imported]

    @property
    def evidence_records_count(self) -> int:
        return sum(len(r.evidence) for r in self.imported)


class OpenPricesCatalogLoader:
    """Catalog loader for Open Prices and compatible product datasets (§30, Req 25)."""

    def __init__(
        self,
        product_repo: ProductRepository | None = None,
        variant_repo: VariantRepository | None = None,
        inventory_repo: InventoryRepository | None = None,
        evidence_repo: EvidenceRepository | None = None,
        merchant_repo: MerchantRepository | None = None,
        default_stock: int = 100,
    ) -> None:
        self._product_repo = product_repo
        self._variant_repo = variant_repo
        self._inventory_repo = inventory_repo
        self._evidence_repo = evidence_repo
        self._merchant_repo = merchant_repo
        self._default_stock = default_stock

    def load_file(
        self,
        path: str | Path,
        tenant_id: str,
        merchant_id: str = "open_prices_merchant",
    ) -> CatalogImportResult:
        """Load catalog records from a JSON file path."""
        file_path = Path(path)
        content = file_path.read_text(encoding="utf-8")
        parsed: Any = json.loads(content, parse_float=Decimal)
        records: list[dict[str, Any]] = []
        if isinstance(parsed, list):
            records = [r for r in parsed if isinstance(r, dict)]
        elif isinstance(parsed, dict):
            items = parsed.get("items") or parsed.get("prices") or parsed.get("data")
            if isinstance(items, list):
                records = [r for r in items if isinstance(r, dict)]
            else:
                records = [parsed]
        return self.import_records(records, tenant_id=tenant_id, merchant_id=merchant_id)

    def load_records(
        self,
        records: Sequence[Mapping[str, Any]],
        tenant_id: str,
        merchant_id: str = "open_prices_merchant",
    ) -> CatalogImportResult:
        """Alias for import_records."""
        return self.import_records(records, tenant_id=tenant_id, merchant_id=merchant_id)

    def import_records(
        self,
        records: Sequence[Mapping[str, Any]],
        tenant_id: str,
        merchant_id: str = "open_prices_merchant",
    ) -> CatalogImportResult:
        """Process a sequence of catalog records into domain models and evidence.

        Enforces:
        - Exact integer minor units conversion via Money.from_decimal (no floats).
        - Stripping of contributor, location, and proof fields.
        - Defect detection and skipping (missing_price, non_numeric_price, negative_stock,
          unsupported_currency, missing_product_code).
        - Evidence recording with source type, source ID, and UTC timestamp.
        """
        imported: list[ImportedRecord] = []
        skipped: list[SkippedRecord] = []

        for record in records:
            # 1. Resolve record identifier & product code
            raw_id = record.get("id")
            raw_code = record.get("product_code") or record.get("code")

            candidate_id = str(raw_id).strip() if raw_id is not None else ""
            candidate_code = str(raw_code).strip() if raw_code is not None else ""

            if not candidate_id and not candidate_code:
                reason = "missing_product_code: record missing both id and product_code"
                logger.warning("Skipped catalog record: %s", reason)
                skipped.append(
                    SkippedRecord(
                        record_id="unknown",
                        reason=reason,
                        raw_record=dict(record),
                        details=reason,
                    )
                )
                continue

            record_id = candidate_id or candidate_code
            product_code = candidate_code or candidate_id

            # 2. Validate currency
            raw_currency = record.get("currency")
            if not raw_currency or not isinstance(raw_currency, str):
                reason = (
                    f"unsupported_currency: record {record_id} has missing or invalid currency code"
                )
                logger.warning("Skipped catalog record %s: %s", record_id, reason)
                skipped.append(
                    SkippedRecord(
                        record_id=record_id,
                        reason=reason,
                        raw_record=dict(record),
                        details=reason,
                    )
                )
                continue

            currency = raw_currency.strip().upper()
            if not CurrencyRegistry.is_supported(currency):
                reason = f"unsupported_currency: record {record_id} has unsupported currency '{currency}'"
                logger.warning("Skipped catalog record %s: %s", record_id, reason)
                skipped.append(
                    SkippedRecord(
                        record_id=record_id,
                        reason=reason,
                        raw_record=dict(record),
                        details=reason,
                    )
                )
                continue

            # 3. Validate price
            if "price" not in record or record["price"] is None or record["price"] == "":
                reason = f"missing_price: record {record_id} has missing or empty price"
                logger.warning("Skipped catalog record %s: %s", record_id, reason)
                skipped.append(
                    SkippedRecord(
                        record_id=record_id,
                        reason=reason,
                        raw_record=dict(record),
                        details=reason,
                    )
                )
                continue

            raw_price = record["price"]
            if isinstance(raw_price, bool) or not isinstance(raw_price, (int, float, str, Decimal)):
                reason = f"non_numeric_price: record {record_id} has non-numeric price of type {type(raw_price).__name__}"
                logger.warning("Skipped catalog record %s: %s", record_id, reason)
                skipped.append(
                    SkippedRecord(
                        record_id=record_id,
                        reason=reason,
                        raw_record=dict(record),
                        details=reason,
                    )
                )
                continue

            try:
                # Convert string representation through Decimal to prevent binary floating-point step
                price_str = str(raw_price)
                money_price = Money.from_decimal(price_str, currency)
            except (
                InvalidCurrencyError,
                InvalidMoneyError,
                NegativeMoneyError,
                ValueError,
                ArithmeticError,
            ) as e:
                reason = f"non_numeric_price: record {record_id} has invalid price value '{raw_price}': {e}"
                logger.warning("Skipped catalog record %s: %s", record_id, reason)
                skipped.append(
                    SkippedRecord(
                        record_id=record_id,
                        reason=reason,
                        raw_record=dict(record),
                        details=reason,
                    )
                )
                continue

            # 4. Validate stock level
            has_explicit_stock = "stock" in record and record["stock"] is not None
            if has_explicit_stock:
                raw_stock = record["stock"]
                if isinstance(raw_stock, bool):
                    reason = f"negative_stock: record {record_id} has boolean stock level"
                    logger.warning("Skipped catalog record %s: %s", record_id, reason)
                    skipped.append(
                        SkippedRecord(
                            record_id=record_id,
                            reason=reason,
                            raw_record=dict(record),
                            details=reason,
                        )
                    )
                    continue
                try:
                    stock_level = int(raw_stock)
                except (ValueError, TypeError):
                    reason = f"negative_stock: record {record_id} has non-integer stock level '{raw_stock}'"
                    logger.warning("Skipped catalog record %s: %s", record_id, reason)
                    skipped.append(
                        SkippedRecord(
                            record_id=record_id,
                            reason=reason,
                            raw_record=dict(record),
                            details=reason,
                        )
                    )
                    continue

                if stock_level < 0:
                    reason = f"negative_stock: record {record_id} has negative stock {stock_level}"
                    logger.warning("Skipped catalog record %s: %s", record_id, reason)
                    skipped.append(
                        SkippedRecord(
                            record_id=record_id,
                            reason=reason,
                            raw_record=dict(record),
                            details=reason,
                        )
                    )
                    continue
            else:
                stock_level = self._default_stock

            # 5. Extract product metadata (PII & location fields intentionally dropped)
            product_name = str(
                record.get("product_name") or record.get("name") or f"Product {record_id}"
            ).strip()
            category = str(
                record.get("category_tag") or record.get("category") or "general"
            ).strip()
            description = str(record.get("description") or product_name).strip()

            product_id = f"prod_{record_id}"
            variant_id = f"var_{record_id}"

            try:
                product = Product(
                    product_id=product_id,
                    tenant_id=tenant_id,
                    merchant_id=merchant_id,
                    name=product_name,
                    category=category,
                    description=description,
                )
                variant = ProductVariant(
                    variant_id=variant_id,
                    product_id=product_id,
                    sku=product_code,
                    name=product_name,
                    price=money_price,
                )
                inventory = Inventory(
                    variant_id=variant_id,
                    tenant_id=tenant_id,
                    available=stock_level,
                    reserved=0,
                )
            except InvalidCommerceError as e:
                reason = f"invalid_commerce: record {record_id} failed entity construction: {e}"
                logger.warning("Skipped catalog record %s: %s", record_id, reason)
                skipped.append(
                    SkippedRecord(
                        record_id=record_id,
                        reason=reason,
                        raw_record=dict(record),
                        details=reason,
                    )
                )
                continue

            # 6. Generate provenance Evidence for every imported attribute (Req 25.2)
            observed_at = datetime.now(UTC)
            source_id = f"open_prices:{record_id}"

            evidence_items: list[Evidence] = [
                Evidence(
                    evidence_id=f"ev_price_{record_id}",
                    tenant_id=tenant_id,
                    resource_id=variant_id,
                    field_name="price",
                    value=str(money_price.minor_units),
                    evidence_type=EvidenceType.PRICE,
                    source=EvidenceSource(
                        type=EvidenceSourceType.EXTERNAL_API,
                        id=source_id,
                        name="Open Prices",
                    ),
                    observed_at=observed_at,
                ),
                Evidence(
                    evidence_id=f"ev_inv_{record_id}",
                    tenant_id=tenant_id,
                    resource_id=variant_id,
                    field_name="inventory",
                    value=str(stock_level),
                    evidence_type=EvidenceType.INVENTORY,
                    source=EvidenceSource(
                        type=(
                            EvidenceSourceType.EXTERNAL_API
                            if has_explicit_stock
                            else EvidenceSourceType.SYSTEM
                        ),
                        id=source_id if has_explicit_stock else "system:default_stock",
                        name="Open Prices" if has_explicit_stock else "System Default",
                    ),
                    observed_at=observed_at,
                ),
                Evidence(
                    evidence_id=f"ev_name_{record_id}",
                    tenant_id=tenant_id,
                    resource_id=product_id,
                    field_name="name",
                    value=product_name,
                    evidence_type=EvidenceType.SPECIFICATION,
                    source=EvidenceSource(
                        type=EvidenceSourceType.EXTERNAL_API,
                        id=source_id,
                        name="Open Prices",
                    ),
                    observed_at=observed_at,
                ),
                Evidence(
                    evidence_id=f"ev_desc_{record_id}",
                    tenant_id=tenant_id,
                    resource_id=product_id,
                    field_name="description",
                    value=description,
                    evidence_type=EvidenceType.SPECIFICATION,
                    source=EvidenceSource(
                        type=EvidenceSourceType.EXTERNAL_API,
                        id=source_id,
                        name="Open Prices",
                    ),
                    observed_at=observed_at,
                ),
                Evidence(
                    evidence_id=f"ev_cat_{record_id}",
                    tenant_id=tenant_id,
                    resource_id=product_id,
                    field_name="category",
                    value=category,
                    evidence_type=EvidenceType.SPECIFICATION,
                    source=EvidenceSource(
                        type=EvidenceSourceType.EXTERNAL_API,
                        id=source_id,
                        name="Open Prices",
                    ),
                    observed_at=observed_at,
                ),
            ]

            # 7. Persist to repositories if configured
            if self._product_repo is not None:
                self._product_repo.save(tenant_id, product)
            if self._variant_repo is not None:
                self._variant_repo.save(tenant_id, variant)
            if self._inventory_repo is not None:
                self._inventory_repo.save(tenant_id, inventory)
            if self._evidence_repo is not None:
                for ev in evidence_items:
                    self._evidence_repo.save(tenant_id, ev)

            imported.append(
                ImportedRecord(
                    product=product,
                    variant=variant,
                    inventory=inventory,
                    evidence=evidence_items,
                )
            )

        return CatalogImportResult(imported=imported, skipped=skipped)
