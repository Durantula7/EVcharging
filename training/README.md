# Role B — 模型训练与负荷预测管线 (`training/`)

> **归属角色**：成员 B（同时负责 `backend/app/services/forecast/` 与 `backend/app/api/v1/forecast.py`）  
> **数据输入**：`01-数据/` 及公共底座加工后的 `dws_panel`（5,000 有桩网格 × 96 时段 × 7 天）  
> **服务输出**：MySQL `cpw_app` 中 `ads_forecast`（479,872 行）、`ads_forecast_series`（96 行）、`ads_forecast_metrics`

## 模块清单

| 文件 | 职责 |
|---|---|
| `baseline.py` | 复算 `grid_slot_mean`、`lag96`、`global_mean` 三条基线与 WAPE / MAE / RMSE |
| `swin_moe_model.py` | 82 通道（网 3 + 桩 49 + 车 30）`FeatureFusionSwinMoEForecast` 网络结构与训练/推理入口 |
| `generate_placeholder.py` | 本地无 `fusion.zip` 权重时按契约生成规范占位预测（显式标注 `meta.placeholder=true`） |
| `warning_engine.py` | 基于验证残差计算 `±1.96σ` / 分位数误差带，以及未来 4 时段过载/排队预警规则判定 |

## 时间切分红线（严禁随机打乱）
- 历史滞后窗口：`2026-09-01`（提供 `lag96`）
- 训练集：`2026-09-02 ~ 2026-09-04`（工作日）
- 验证集：`2026-09-05 ~ 2026-09-06`（早停调参 + 误差带残差估计）
- 测试集：`2026-09-07`（含 `slot 69–80` 故障窗口，仅最终评测一次）

## 权重与产物隔离
- 训练检查点与导出权重默认保存在 `training/checkpoints/`（已纳入 `.gitignore`，严禁提交至 Git）。
