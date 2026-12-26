"""Optional HBase 2.6.6 Thrift point-query repository with MySQL fallback (Shared Base)."""

from __future__ import annotations

from typing import Any


class HBaseRepository:
    """Prefix-scan `cpw:street_15min` and single-point `cpw:grid_latest`, degrading to MySQL when disabled."""

    def __init__(self, enabled: bool = False) -> None:
        self.enabled = enabled

    def scan_street_15min(self, district_code: str, street_name: str, data_date: str) -> list[dict[str, Any]]:
        raise NotImplementedError(
            "HBaseRepository.scan_street_15min will be implemented in Phase 2 with automatic MySQL fallback."
        )
