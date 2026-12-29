WITH by_key AS (
  SELECT p.grid_id, p.slot,
    SUM(CASE WHEN p.`date` = :d0 THEN 1 ELSE 0 END) AS n0,
    SUM(CASE WHEN p.`date` = :d1 THEN 1 ELSE 0 END) AS n1,
    MAX(CASE WHEN p.`date` = :d0 AND p.missing_power = 0 THEN p.charge_load_kw END) AS kw0,
    MAX(CASE WHEN p.`date` = :d1 AND p.missing_power = 0 THEN p.charge_load_kw END) AS kw1
  FROM dws_panel AS p
  WHERE p.`date` IN (:d0, :d1) AND p.slot BETWEEN 1 AND 96
  GROUP BY p.grid_id, p.slot
)
SELECT COUNT(k.kw0) AS valid0, COUNT(k.kw1) AS valid1,
  SUM(CASE WHEN k.n0 > 1 OR k.n1 > 1 THEN 1 ELSE 0 END) AS duplicate_keys,
  SUM(CASE WHEN k.kw0 IS NOT NULL AND k.kw1 IS NOT NULL THEN 1 ELSE 0 END) AS pairs,
  SUM(CASE WHEN k.kw1 IS NOT NULL THEN k.kw0 END) * 0.25 AS common0,
  SUM(CASE WHEN k.kw0 IS NOT NULL THEN k.kw1 END) * 0.25 AS common1
FROM by_key AS k

