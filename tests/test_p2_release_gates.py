"""The release ledger is a checklist, not a substitute for signed evidence."""
import csv
from collections import Counter
from pathlib import Path
import runpy

import pytest


DOCS = Path(__file__).resolve().parents[1] / "docs" / "p2-redesign"
GATES = runpy.run_path(str(DOCS / "experiments" / "gates.py"))


def test_two_independent_release_gates():
    with (DOCS / "分阶段复验清单.csv").open(encoding="utf-8-sig", newline="") as stream:
        records = list(csv.DictReader(stream))
    check = GATES["check"]
    assert Counter(row["gate"] for row in records) == {"M1": 134, "M2": 9}
    assert len([row for row in records if row["id"].startswith("REG-")]) == 62
    assert "待填" not in {row["id"] for row in records}
    # Simulate reviews in memory, never write dummy signatures to the ledger.
    reviewed = [dict(row, status="pass", environment="test", evidence="test", reviewer="test")
                for row in records if row["gate"] == "M1"]
    assert not check(reviewed, "M1")
    assert len(check(reviewed, "M2")) == 9
    reviewed[0]["reviewer"] = " "
    assert check(reviewed, "M1") == [reviewed[0]["id"]]
    with pytest.raises(ValueError, match="duplicate"):
        check([*reviewed, reviewed[0]], "M1")
    reviewed[0]["criteria"] = "weakened"
    with pytest.raises(ValueError, match="criteria"):
        check(reviewed, "M1")
