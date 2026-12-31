"""Partition ranking on isolated SQL fixtures, including controls at the Hive boundary."""
from contextlib import closing
import sqlite3

import pytest
import sqlglot
from pydantic import ValidationError
from sqlglot import exp

from app.agents.guard import validate_sql_ast
from app.agents.hive.warehouse import hive_sql
from app.agents.semantic.compiler import compile_queryspec
from app.agents.semantic.dsl import QuerySpec


def ranking(**changes):
    options = dict(intent="ranking", metrics=["energy_kwh"], partition_by=["date"],
                   group_by=["date", "district", "street"], limit=2, order=dict(field="energy_kwh"),
                   filters=[dict(field="date", op="BETWEEN", value=["2026-09-01", "2026-09-02"])])
    return QuerySpec(**{**options, **changes})


def rows(db, spec):
    compiled = compile_queryspec(spec)
    assert sqlglot.parse_one(compiled.sql, read="mysql").args.get("limit") is None
    assert validate_sql_ast(compiled.sql).allowed and validate_sql_ast(compiled.display_sql).allowed
    hive = hive_sql(compiled.sql, compiled.params, 500)
    root = sqlglot.parse_one(hive, read="hive")
    window, = root.find_all(exp.Window)
    assert isinstance(window.this, exp.RowNumber)
    assert [p.name for p in window.args["partition_by"]] == spec.partition_by
    for statement in (compiled.sql, hive):
        assert "CAST(" in statement and " AS BINARY)" in statement
    assert root.args["limit"].expression.this == "500"
    result = db.execute(compiled.sql, compiled.params).fetchall()
    assert result == db.execute(compiled.display_sql).fetchall()
    return result


def test_daily_top_streets_aggregate_first_resolve_ties_and_retain_district_identity():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE ads_street_daily(date, district, street, energy_kwh);
            INSERT INTO ads_street_daily VALUES
                ('2026-09-01','B','共同街',7), ('2026-09-01','A','共同街',4),
                ('2026-09-01','A','共同街',3), ('2026-09-01','C','南街',6),
                ('2026-09-02','C','南街',9), ('2026-09-02','B','共同街',NULL),
                ('2026-09-02','A','共同街',0), ('2026-09-03','A','共同街',100);
        """)
        assert rows(db, ranking()) == [
            ("2026-09-01", "A", "共同街", 7, 1), ("2026-09-01", "B", "共同街", 7, 2),
            ("2026-09-02", "C", "南街", 9, 1), ("2026-09-02", "A", "共同街", 0, 2),
        ]


def test_each_district_gets_its_own_grid_order_and_only_measured_values():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript("""
            CREATE TABLE dim_grid(grid_id, district);
            CREATE TABLE ads_grid_heatmap(date, grid_id, energy_kwh, valid_slots);
            INSERT INTO dim_grid VALUES ('1','A'),('2','A'),('3','A'),('4','B'),('5','B');
            INSERT INTO ads_grid_heatmap VALUES
                ('2026-09-02','2',0,9), ('2026-09-02','1',0,5), ('2026-09-02','3',3,7),
                ('2026-09-02','4',1,0), ('2026-09-02','5',9,1), ('2026-09-01','4',1,96);
        """)
        spec = ranking(partition_by=["district"], group_by=["district","grid_id"],
                       filters=[], date="2026-09-02", order=dict(field="energy_kwh", direction="ASC"))
        assert rows(db, spec) == [("A", "1", 0, 1), ("A", "2", 0, 2), ("B", "5", 9, 1)]


@pytest.mark.parametrize("change", [
    dict(partition_by="date"), dict(partition_by=["slot"]), dict(partition_by=["district","date"]),
    dict(group_by=["date","street"]), dict(group_by=["date","grid_id","grid_id"]),
    dict(group_by=["district","street"]), dict(order=dict(field="pile_count")),
    dict(limit=True), dict(limit=21), dict(limit=0), dict(intent="aggregate"),
    dict(partition=["date"]), dict(order=dict(field="energy_kwh", raw="limit 1")),
])
def test_inconsistent_or_unrecognized_ranking_parameters_are_rejected(change):
    with pytest.raises(ValidationError):
        ranking(**change)


def test_unbounded_or_oversized_result_cannot_be_silently_truncated():
    with pytest.raises(ValueError, match="日期范围"):
        compile_queryspec(ranking(filters=[]))
    dates = [dict(field="date", op="BETWEEN", value=["2026-09-01", "2026-09-26"])]
    with pytest.raises(ValueError, match="500"):
        compile_queryspec(ranking(limit=20, filters=dates))
