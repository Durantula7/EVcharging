"""Controlled semantic layer for P2 Intelligent Data Q&A (Owned by Role C)."""

from app.agents.semantic.catalog import (
    TABLE_CATALOG,
    TABLE_COLUMNS,
    WHITELIST_TABLES,
    TableCatalogEntry,
)

__all__ = [
    "TABLE_CATALOG",
    "TABLE_COLUMNS",
    "TableCatalogEntry",
    "WHITELIST_TABLES",
]
