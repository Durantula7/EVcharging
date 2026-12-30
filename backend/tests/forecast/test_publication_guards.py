"""Published P4 API responses must never label a fallback or mixed batch as a forecast."""
from unittest.mock import patch

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1.forecast import router
from app.services.forecast import service

app = FastAPI()
app.include_router(router)


@pytest.mark.parametrize("row", [None, {}, {"model_name": "grid_slot_mean", "placeholder": True},
                                  {"batch_id": "abc", "placeholder": 1, "details": "{}"},
                                  {"batch_id": "abc", "details": "[]"}, {"batch_id": "abc", "details": "{"}])
def test_missing_or_invalid_publication_is_503(row):
    with patch.object(service, "MySQLRepository") as factory:
        factory.return_value.fetch_one.return_value = row
        result = TestClient(app).get("/forecast/overview", params={"date": service.DATE})
        assert result.status_code == 503
        factory.return_value.fetch_all.assert_not_called()


@pytest.mark.parametrize("mutation", ["batch", "placeholder"])
def test_rejects_changes_during_series_read(mutation):
    with patch.object(service, "MySQLRepository") as factory:
        repo = factory.return_value
        repo.fetch_one.side_effect = [
            {"batch_id": "one", "details": "{}"},
            {"lo": 0, "hi": 0, "samples": 10},
            {"batch_id": "two" if mutation == "batch" else "one"},
        ]
        repo.fetch_all.return_value = [dict(slot=73, actual_kw=1., predicted_kw=2., baseline_kw=1.,
            forecast_total_kw=2., valid_count=1, expected_count=1, placeholder=mutation == "placeholder")]
        result = TestClient(app).get("/forecast/series", params={"date": service.DATE, "from_slot": 73, "to_slot": 73})
        assert result.status_code == 503


@pytest.mark.parametrize("row", [{"model_name": service.ROLLING, "placeholder": True},
                                  {"model_name": "another", "placeholder": False}])
def test_malformed_grid_rows_never_enter_immutable_cache(row):
    with patch.object(service, "MySQLRepository") as factory:
        factory.return_value.fetch_all.return_value = [row]
        with pytest.raises(service.HTTPException) as exc:
            service._values("bad-publication", 73, 1)
        assert exc.value.status_code == 503
