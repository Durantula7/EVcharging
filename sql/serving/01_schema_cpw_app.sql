-- ============================================================================
-- cpw_app serving schema — B owns 01~15 (v1.2 §7.1)
-- 01-04 DIM | 05 DWS | 06-12 ADS | 13-15 RT
-- C owns 16-18 forecast tables (separate migration in sql/forecast)
-- ============================================================================
SET NAMES utf8mb4;

-- 01 dim_grid
CREATE TABLE IF NOT EXISTS dim_grid (
  grid_id      VARCHAR(16)  NOT NULL,
  district     VARCHAR(32)  NOT NULL,
  street       VARCHAR(64)  NOT NULL,
  lng          DOUBLE       NOT NULL,
  lat          DOUBLE       NOT NULL,
  big_grid_id  VARCHAR(16)  NULL,
  PRIMARY KEY (grid_id),
  KEY idx_dim_grid_district (district),
  KEY idx_dim_grid_street (district, street)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 02 dim_pile_info
CREATE TABLE IF NOT EXISTS dim_pile_info (
  pile_id         VARCHAR(32)  NOT NULL,
  station_id      VARCHAR(32)  NOT NULL,
  grid_id         VARCHAR(16)  NOT NULL,
  pile_type       VARCHAR(16)  NOT NULL,
  rated_power_kw  DOUBLE       NOT NULL DEFAULT 0,
  status          VARCHAR(16)  NOT NULL,
  operator        VARCHAR(64)  NULL,
  build_year      INT          NULL,
  PRIMARY KEY (pile_id),
  KEY idx_pile_grid (grid_id),
  KEY idx_pile_station (station_id),
  KEY idx_pile_type (pile_type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 03 dim_station_info
CREATE TABLE IF NOT EXISTS dim_station_info (
  station_id       VARCHAR(32)  NOT NULL,
  grid_id          VARCHAR(16)  NOT NULL,
  operator         VARCHAR(64)  NULL,
  v2g_capable      TINYINT      NOT NULL DEFAULT 0,
  pile_count       INT          NOT NULL DEFAULT 0,
  total_power_kw   DOUBLE       NOT NULL DEFAULT 0,
  PRIMARY KEY (station_id),
  KEY idx_station_grid (grid_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 04 dim_grid_pile_profile
CREATE TABLE IF NOT EXISTS dim_grid_pile_profile (
  grid_id       VARCHAR(16) NOT NULL,
  pile_type     VARCHAR(16) NOT NULL,
  pile_count    INT         NOT NULL DEFAULT 0,
  swap_station  TINYINT     NOT NULL DEFAULT 0,
  PRIMARY KEY (grid_id, pile_type),
  KEY idx_profile_type (pile_type)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 05 dws_panel: 5,000 piled grids x 96 slots x date skeleton
CREATE TABLE IF NOT EXISTS dws_panel (
  date                DATE         NOT NULL,
  slot                TINYINT      NOT NULL,
  grid_id             VARCHAR(16)  NOT NULL,
  charge_load_kw      DOUBLE       NULL,
  station_load_kw     DOUBLE       NULL,
  pv_gen_kw           DOUBLE       NULL,
  veh_count           DOUBLE       NULL,
  charging_veh_count  DOUBLE       NULL,
  pile_occupied       DOUBLE       NULL,
  capacity_kw         DOUBLE       NULL,
  missing_power       TINYINT      NOT NULL DEFAULT 0,
  missing_vehicle     TINYINT      NOT NULL DEFAULT 0,
  missing_pile        TINYINT      NOT NULL DEFAULT 0,
  dirty               TINYINT      NOT NULL DEFAULT 0,
  PRIMARY KEY (date, slot, grid_id),
  KEY idx_dws_grid_date (grid_id, date),
  KEY idx_dws_date_slot (date, slot)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 06 ads_kpi
CREATE TABLE IF NOT EXISTS ads_kpi (
  date                              DATE         NOT NULL,
  energy_kwh                        DOUBLE       NULL,
  peak_load_kw                      DOUBLE       NULL,
  peak_slot                         TINYINT      NULL,
  load_ratio                        DOUBLE       NULL,
  avg_charge_load_kw                DOUBLE       NULL,
  capacity_kw                       DOUBLE       NULL,
  normal_capacity_kw                DOUBLE       NULL,
  pile_count                        INT          NULL,
  normal_pile_count                 INT          NULL,
  grid_count                        INT          NULL,
  grid_with_pile_count              INT          NULL,
  district_count                    INT          NULL,
  street_count                      INT          NULL,
  outage_missing_rate_all           DOUBLE       NULL,
  outage_missing_rate_piled         DOUBLE       NULL,
  outage_missing_rate_all_observed  DOUBLE       NULL,
  PRIMARY KEY (date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 07 ads_district_supply
CREATE TABLE IF NOT EXISTS ads_district_supply (
  date         DATE         NOT NULL,
  district     VARCHAR(32)  NOT NULL,
  energy_kwh   DOUBLE       NULL,
  pile_count   INT          NULL,
  capacity_kw  DOUBLE       NULL,
  load_ratio   DOUBLE       NULL,
  PRIMARY KEY (date, district),
  KEY idx_district_energy (date, energy_kwh)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 08 ads_street_daily
CREATE TABLE IF NOT EXISTS ads_street_daily (
  date         DATE         NOT NULL,
  district     VARCHAR(32)  NOT NULL,
  street       VARCHAR(64)  NOT NULL,
  energy_kwh   DOUBLE       NULL,
  pile_count   INT          NULL,
  capacity_kw  DOUBLE       NULL,
  load_ratio   DOUBLE       NULL,
  PRIMARY KEY (date, district, street),
  KEY idx_street_energy (date, energy_kwh),
  KEY idx_street_district (date, district)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 09 ads_grid_heatmap (daily snapshot per grid)
CREATE TABLE IF NOT EXISTS ads_grid_heatmap (
  date                     DATE         NOT NULL,
  grid_id                  VARCHAR(16)  NOT NULL,
  energy_kwh               DOUBLE       NULL,
  avg_charge_load_kw       DOUBLE       NULL,
  load_ratio               DOUBLE       NULL,
  avg_veh_count            DOUBLE       NULL,
  avg_charging_veh_count   DOUBLE       NULL,
  pile_count               INT          NULL,
  capacity_kw              DOUBLE       NULL,
  valid_slots              TINYINT      NULL,
  PRIMARY KEY (date, grid_id),
  KEY idx_heatmap_energy (date, energy_kwh),
  KEY idx_heatmap_grid (grid_id, date)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 10 ads_grid_gap (all grids; idle only meaningful for piled grids)
CREATE TABLE IF NOT EXISTS ads_grid_gap (
  date            DATE         NOT NULL,
  grid_id         VARCHAR(16)  NOT NULL,
  gap_score       DOUBLE       NULL,
  idle_score      DOUBLE       NULL,
  demand_score    DOUBLE       NULL,
  supply_score    DOUBLE       NULL,
  pressure_score  DOUBLE       NULL,
  PRIMARY KEY (date, grid_id),
  KEY idx_gap_score (date, gap_score),
  KEY idx_idle_score (date, idle_score)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 11 ads_pile_structure
CREATE TABLE IF NOT EXISTS ads_pile_structure (
  date            DATE         NOT NULL,
  group_key       VARCHAR(16)  NOT NULL,
  pile_count      INT          NOT NULL,
  capacity_kw     DOUBLE       NOT NULL,
  count_share     DOUBLE       NOT NULL,
  capacity_share  DOUBLE       NOT NULL,
  PRIMARY KEY (date, group_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 12 ads_quality (B audit metrics, numerator/denominator traceable)
CREATE TABLE IF NOT EXISTS ads_quality (
  date          DATE          NOT NULL,
  metric_key    VARCHAR(64)   NOT NULL,
  numerator     DOUBLE        NULL,
  denominator   DOUBLE        NULL,
  metric_value  DOUBLE        NULL,
  unit          VARCHAR(16)   NULL,
  source_table  VARCHAR(128)  NULL,
  note          VARCHAR(255)  NULL,
  PRIMARY KEY (date, metric_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 13 rt_grid_15min (written by realtime consumer)
CREATE TABLE IF NOT EXISTS rt_grid_15min (
  grid_id              VARCHAR(16)  NOT NULL,
  window_start         DATETIME     NOT NULL,
  window_end           DATETIME     NULL,
  charge_load_kw       DOUBLE       NULL,
  veh_count            DOUBLE       NULL,
  charging_veh_count   DOUBLE       NULL,
  online_pile_count    INT          NULL,
  missing_power        TINYINT      NOT NULL DEFAULT 0,
  missing_vehicle      TINYINT      NOT NULL DEFAULT 0,
  updated_at           DATETIME     NULL,
  PRIMARY KEY (grid_id, window_start),
  KEY idx_rt_window (window_start)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 13b internal provisional snapshot (NOT in 18 whitelist; current open 15-min window partial)
CREATE TABLE IF NOT EXISTS rt_grid_15min_partial (
  grid_id              VARCHAR(16)  NOT NULL,
  window_start         DATETIME     NOT NULL,
  window_end           DATETIME     NULL,
  charge_load_kw       DOUBLE       NULL,
  veh_count            DOUBLE       NULL,
  charging_veh_count   DOUBLE       NULL,
  online_pile_count    INT          NULL,
  updated_at           DATETIME     NULL,
  PRIMARY KEY (grid_id, window_start),
  KEY idx_rt_partial_window (window_start)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 14 rt_alert
CREATE TABLE IF NOT EXISTS rt_alert (
  alert_id          VARCHAR(64)   NOT NULL,
  rule_id           VARCHAR(32)   NOT NULL,
  window_start      DATETIME      NULL,
  window_end        DATETIME      NULL,
  grid_id           VARCHAR(16)   NULL,
  district          VARCHAR(32)   NULL,
  street            VARCHAR(64)   NULL,
  level             VARCHAR(8)    NOT NULL,
  title             VARCHAR(128)  NULL,
  message           VARCHAR(255)  NULL,
  value             DOUBLE        NULL,
  threshold         DOUBLE        NULL,
  unit              VARCHAR(16)   NULL,
  state             VARCHAR(16)   NOT NULL DEFAULT 'open',
  created_at        DATETIME      NULL,
  acknowledged_by   VARCHAR(64)   NULL,
  acknowledged_at   DATETIME      NULL,
  PRIMARY KEY (alert_id),
  KEY idx_alert_state (state, created_at),
  KEY idx_alert_window (window_start, rule_id),
  KEY idx_alert_rule_window_grid (rule_id, window_start, grid_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- 15 rt_rule_config
CREATE TABLE IF NOT EXISTS rt_rule_config (
  rule_id      VARCHAR(32)   NOT NULL,
  threshold    DOUBLE        NOT NULL,
  unit         VARCHAR(16)   NOT NULL DEFAULT 'ratio',
  level        VARCHAR(8)    NOT NULL,
  enabled      TINYINT       NOT NULL DEFAULT 1,
  adjustable   TINYINT       NOT NULL DEFAULT 1,
  description  VARCHAR(255)  NULL,
  comparison   VARCHAR(8)    NOT NULL DEFAULT '>',
  updated_at   DATETIME      NULL,
  PRIMARY KEY (rule_id)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Internal realtime heartbeat/stream state (NOT in 18 whitelist; used by B consumer/API)
CREATE TABLE IF NOT EXISTS rt_stream_state (
  state_key    VARCHAR(64)   NOT NULL,
  state_value  VARCHAR(255)  NULL,
  last_update  DATETIME      NULL,
  detail       VARCHAR(255)  NULL,
  PRIMARY KEY (state_key)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;

-- Internal pile-side online count per window (NOT in 18 whitelist; from cpw-pile messages)
CREATE TABLE IF NOT EXISTS rt_pile_15min (
  grid_id      VARCHAR(16)  NOT NULL,
  window_start DATETIME     NOT NULL,
  window_end   DATETIME     NULL,
  pile_total   INT          NOT NULL DEFAULT 0,
  updated_at   DATETIME     NULL,
  PRIMARY KEY (grid_id, window_start),
  KEY idx_pile_window (window_start)
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
