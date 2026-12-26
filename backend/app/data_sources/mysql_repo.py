"""MySQL cpw_app repository adapter (Shared Base).

Separates business read-write queries (`cpw_rw`) from Role C NL2SQL SELECT-only queries (`cpw_ro`).
"""

from __future__ import annotations

from typing import Any


class MySQLRepository:
    """Placeholder repository interface; concrete PyMySQL queries land in Phase 1/2."""

    def fetch_all(self, sql: str, params: tuple[Any, ...] = (), *, readonly: bool = True) -> list[dict[str, Any]]:
        raise NotImplementedError(
            "MySQLRepository.fetch_all will be wired to cpw_rw/cpw_ro pools in Phase 2."
        )
