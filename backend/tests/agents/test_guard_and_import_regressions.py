"""Adversarial regression tests for reproducible bugs found in Gate 2 empirical probing."""

from __future__ import annotations

import subprocess
import sys
import unittest
from pathlib import Path

BACKEND_DIR = Path(__file__).resolve().parents[2]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.agents.guard import validate_sql_ast  # noqa: E402


class GuardAdversarialRegressionTests(unittest.TestCase):
    def test_join_using_does_not_crash_ast_guard(self) -> None:
        """JOIN ... USING (...) stores a list of Identifiers in sqlglot; guard must not raise AttributeError."""
        res_valid = validate_sql_ast(
            "SELECT a.grid_id FROM dim_grid a JOIN ads_grid_heatmap b USING (grid_id)"
        )
        self.assertTrue(res_valid.allowed, res_valid.reason)

        res_bad_col = validate_sql_ast(
            "SELECT a.grid_id FROM dim_grid a JOIN ads_grid_heatmap b USING (secret_col)"
        )
        self.assertFalse(res_bad_col.allowed)

    def test_exists_and_all_subselects_enforce_column_whitelist_and_no_star_and_no_union(self) -> None:
        """sqlglot parses EXISTS/ALL directly wrapping exp.Select/exp.Union without exp.Subquery."""
        bypass_vectors = (
            "SELECT grid_id FROM dim_grid WHERE EXISTS (SELECT secret_col FROM ads_grid_heatmap)",
            "SELECT grid_id FROM dim_grid WHERE EXISTS (SELECT * FROM dim_grid)",
            "SELECT grid_id FROM dim_grid WHERE grid_id = ALL (SELECT secret_col FROM ads_grid_heatmap)",
            "SELECT grid_id FROM dim_grid WHERE EXISTS (SELECT grid_id FROM dim_grid UNION SELECT grid_id FROM ads_grid_heatmap)",
        )
        for sql in bypass_vectors:
            res = validate_sql_ast(sql)
            self.assertFalse(res.allowed, f"AST guard bypassed by: {sql} | rewritten={res.rewritten_sql}")

    def test_tableless_cte_cannot_bypass_whitelist_table_requirement(self) -> None:
        """A query with only a tableless CTE references zero whitelisted tables and must be rejected like SELECT 1."""
        res = validate_sql_ast("WITH c AS (SELECT 1 AS x) SELECT x FROM c")
        self.assertFalse(res.allowed, f"Tableless CTE bypassed whitelist check: {res.rewritten_sql}")


class DirectModuleImportRegressionTests(unittest.TestCase):
    def test_direct_import_of_tools_and_playbooks_in_fresh_process(self) -> None:
        """Importing app.agents.tools or app.agents.playbooks before mysql_ro must not fail with circular ImportError."""
        for module_name in ("app.agents.tools", "app.agents.playbooks"):
            proc = subprocess.run(
                [sys.executable, "-c", f"import {module_name}"],
                cwd=str(BACKEND_DIR),
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Fresh-process `import {module_name}` failed (rc={proc.returncode}):\n{proc.stderr}",
            )


if __name__ == "__main__":
    unittest.main()
