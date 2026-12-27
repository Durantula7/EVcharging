CREATE TABLE IF NOT EXISTS forecast_grid (
  grid_id VARCHAR(16) PRIMARY KEY, district VARCHAR(64), street VARCHAR(128),
  lng DOUBLE NOT NULL, lat DOUBLE NOT NULL, capacity_kw DOUBLE, pile_count INT
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS ads_forecast (
  grid_id VARCHAR(16) NOT NULL, data_date DATE NOT NULL, slot TINYINT UNSIGNED NOT NULL,
  p96 CHAR(5) NOT NULL, time_idx SMALLINT NOT NULL, horizon TINYINT NOT NULL DEFAULT 1,
  charge_load DOUBLE NOT NULL, pv_gen DOUBLE, station_load DOUBLE,
  predicted_charging_veh_count DOUBLE NOT NULL,
  model_name VARCHAR(40) NOT NULL, issued_at DATETIME NOT NULL, placeholder BOOLEAN NOT NULL DEFAULT FALSE,
  actual_kw DOUBLE, baseline_kw DOUBLE, blind_kw DOUBLE NOT NULL, blind_cars DOUBLE NOT NULL,
  kw2 DOUBLE NOT NULL, cars2 DOUBLE NOT NULL, kw3 DOUBLE NOT NULL, cars3 DOUBLE NOT NULL,
  kw4 DOUBLE NOT NULL, cars4 DOUBLE NOT NULL,
  PRIMARY KEY (grid_id,data_date,slot), KEY by_slot (data_date,slot)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS ads_forecast_series (
  date DATE NOT NULL, slot TINYINT UNSIGNED NOT NULL, model_name VARCHAR(40) NOT NULL,
  actual_kw DOUBLE, predicted_kw DOUBLE, baseline_kw DOUBLE, forecast_total_kw DOUBLE,
  valid_count INT NOT NULL, expected_count INT NOT NULL, lower_kw DOUBLE, upper_kw DOUBLE,
  band_method VARCHAR(128) NOT NULL, placeholder BOOLEAN NOT NULL DEFAULT FALSE,
  PRIMARY KEY (date,slot,model_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS ads_forecast_metrics (
  date DATE NOT NULL, model_name VARCHAR(40) NOT NULL, evaluation_scope VARCHAR(100) NOT NULL,
  wape DOUBLE, mae_kw DOUBLE, rmse_kw DOUBLE, baseline_wape DOUBLE, valid_count INT NOT NULL,
  relative_improvement DOUBLE, no_gap_wape DOUBLE, no_gap_count INT NOT NULL,
  batch_id CHAR(32) NOT NULL, placeholder BOOLEAN NOT NULL DEFAULT FALSE,
  PRIMARY KEY (date,model_name,evaluation_scope)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS forecast_calibration (
  date DATE NOT NULL, model_name VARCHAR(40) NOT NULL, scope VARCHAR(16) NOT NULL, scope_id VARCHAR(80) NOT NULL,
  lo DOUBLE, hi DOUBLE, samples INT NOT NULL, PRIMARY KEY(date, model_name, scope, scope_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS forecast_rules (
  rule_id VARCHAR(16) PRIMARY KEY, threshold DOUBLE NOT NULL, enabled BOOLEAN NOT NULL DEFAULT TRUE
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS forecast_evaluation (
  date DATE NOT NULL, model_name VARCHAR(40) NOT NULL, details JSON NOT NULL,
  PRIMARY KEY (date, model_name)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

CREATE TABLE IF NOT EXISTS forecast_ack (
  alert_id VARCHAR(128) PRIMARY KEY, acknowledged_by VARCHAR(64) NOT NULL, acknowledged_at DATETIME NOT NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
