-- Seed v1.2 §11.5 realtime rules (idempotent; does NOT overwrite already-adjusted p1 thresholds)
SET NAMES utf8mb4;

INSERT INTO rt_rule_config (rule_id, threshold, unit, level, enabled, adjustable, description, comparison, updated_at)
VALUES
  ('R-OVERLOAD', 0.05, 'ratio', 'p0', 1, 0, '单网格窗口充电负荷 ÷ 额定容量 > 阈值（p0 固定不可改不可关）', '>', NOW()),
  ('R-CITY-PEAK', 230000.0, 'kW', 'p1', 1, 1, '全市有桩网格窗口功率之和 > 阈值（p1 可调）', '>', NOW()),
  ('R-MISSING', 0.05, 'ratio', 'p1', 1, 1, '单窗口有桩网格网侧缺测比例 > 阈值（p1 可调）', '>', NOW()),
  ('R-UTIL-LOW', 0.0143, 'ratio', 'p2', 0, 1, '低负载区域提示（可选规则，默认关闭）', '>', NOW())
ON DUPLICATE KEY UPDATE rule_id = rule_id;
