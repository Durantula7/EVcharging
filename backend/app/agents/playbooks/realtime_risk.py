"""Playbook 4: Realtime-vs-offline window comparison & next-4-slot risk forecast (v1.2 §8.2 turn 2)."""

from __future__ import annotations

from datetime import date as dt_date
from datetime import timedelta
from typing import Any

from app.agents.chart import build_table_and_spec, sanitize_rows, slot_to_time_label
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN, ExtractedSlots
from app.agents.playbooks.base import (
    BasePlaybook,
    PlaybookResult,
    build_unavailable_playbook_result,
    make_source_item,
    resolve_tools,
    safe_float,
    safe_int,
)
from app.agents.tools import BaseAgentTool
from app.data_sources.ports import DataSourcePorts

OFFLINE_CITY_SLOT_SQL = (
    "SELECT "
    "date, slot, "
    "SUM(charge_load_kw) AS charge_load_kw, "
    "SUM(veh_count) AS veh_count, "
    "SUM(charging_veh_count) AS charging_veh_count, "
    "COUNT(DISTINCT grid_id) AS grid_count "
    "FROM dws_panel "
    "WHERE date = :p1 AND slot = :p2 "
    "GROUP BY date, slot "
    "LIMIT 1"
)

OFFLINE_DISTRICT_SLOT_SQL = (
    "SELECT "
    "p.date AS date, p.slot AS slot, "
    "SUM(p.charge_load_kw) AS charge_load_kw, "
    "SUM(p.veh_count) AS veh_count, "
    "SUM(p.charging_veh_count) AS charging_veh_count, "
    "COUNT(DISTINCT p.grid_id) AS grid_count "
    "FROM dws_panel AS p "
    "JOIN dim_grid AS g ON p.grid_id = g.grid_id "
    "WHERE p.date = :p1 AND p.slot = :p2 AND g.district = :p3 "
    "GROUP BY p.date, p.slot "
    "LIMIT 1"
)

OFFLINE_GRID_SLOT_SQL = (
    "SELECT "
    "date, slot, grid_id, charge_load_kw, veh_count, charging_veh_count "
    "FROM dws_panel "
    "WHERE date = :p1 AND slot = :p2 AND grid_id = :p3 "
    "LIMIT 1"
)


def compute_next_windows(
    base_date: str,
    base_slot: int,
    horizon: int = 4,
    *,
    min_date: str = VALID_DATE_MIN,
    max_date: str = VALID_DATE_MAX,
) -> tuple[list[tuple[str, int]], list[tuple[str, int]]]:
    """Compute next `horizon` 15-min `(date, slot)` windows crossing midnight and truncating out-of-range dates without wrapping."""
    try:
        start_dt = dt_date.fromisoformat(base_date)
    except ValueError:
        start_dt = dt_date.fromisoformat(max_date)

    valid_windows: list[tuple[str, int]] = []
    truncated_windows: list[tuple[str, int]] = []
    eff_horizon = max(1, min(4, int(horizon)))

    for step in range(1, eff_horizon + 1):
        total = int(base_slot) + step
        day_offset = (total - 1) // 96
        target_slot = ((total - 1) % 96) + 1
        target_date = (start_dt + timedelta(days=day_offset)).isoformat()
        if min_date <= target_date <= max_date:
            valid_windows.append((target_date, target_slot))
        else:
            truncated_windows.append((target_date, target_slot))

    return valid_windows, truncated_windows


def _group_windows_by_date(windows: list[tuple[str, int]]) -> list[tuple[str, list[int]]]:
    grouped: dict[str, list[int]] = {}
    order: list[str] = []
    for d, s in windows:
        if d not in grouped:
            grouped[d] = []
            order.append(d)
        grouped[d].append(s)
    return [(d, grouped[d]) for d in order]


class RealtimeRiskPlaybook(BasePlaybook):
    playbook_id = "realtime_risk"
    title = "实时偏差与未来四窗风险预判"
    description = "取最新完整实时窗口与同日同时段离线值严格对齐后做差，并基于未来4个时段预测判定过载/排队风险网格。"
    trigger_examples = (
        "这里最新完整窗口和历史同一时段差多少，下一时段哪些网格可能过载",
        "最新完整窗口与历史同时段差多少，未来四窗哪些网格有风险",
        "最新窗口和离线差多少，下一时段过载风险如何",
    )

    def matches(
        self,
        question: str,
        slots: ExtractedSlots | None = None,
        context: dict[str, Any] | None = None,
    ) -> float:
        q = (question or "").strip()
        if not q:
            return 0.0
        has_rt = any(k in q for k in ("最新完整窗口", "最新窗口", "当前窗口", "实时窗口", "实时"))
        has_cmp = any(k in q for k in ("差多少", "差异", "偏差", "对比", "同一时段", "同时段"))
        has_fc = any(k in q for k in ("下一时段", "未来四窗", "未来4", "过载", "排队", "风险", "预测"))
        if has_rt and (has_cmp or has_fc):
            return 0.98
        if "最新完整窗口" in q or ("下一时段" in q and ("过载" in q or "排队" in q or "风险" in q)):
            return 0.92
        return 0.0

    async def arun(
        self,
        question: str,
        slots: ExtractedSlots | None = None,
        context: dict[str, Any] | None = None,
        *,
        ports: DataSourcePorts | None = None,
        tools: dict[str, BaseAgentTool] | None = None,
    ) -> PlaybookResult:
        ctx = context or {}
        district = (slots.district if slots and slots.district else None) or (
            str(ctx["district"]) if ctx.get("district") else (str(ctx["focus"]) if ctx.get("focus") else None)
        )
        street = (slots.street if slots and slots.street else None) or (
            str(ctx["street"]) if ctx.get("street") else None
        )
        grid_id = (slots.grid_id if slots and slots.grid_id else None) or (
            str(ctx["grid_id"]) if ctx.get("grid_id") else (str(ctx["grid"]) if ctx.get("grid") else None)
        )
        fallback_date = (slots.data_date if slots and slots.data_date else None) or str(
            ctx.get("date") or VALID_DATE_MAX
        )
        fallback_slot = (slots.slot if slots and slots.slot is not None else None)
        if fallback_slot is None and ctx.get("slot") is not None:
            ctx_slot = safe_int(ctx.get("slot"))
            if ctx_slot and 1 <= ctx_slot <= 96:
                fallback_slot = ctx_slot

        scope_label = (
            f"{district}{street} {grid_id}" if grid_id and district and street
            else (grid_id or (f"{district}{street}" if district and street else (district or "全市")))
        )

        tool_map = resolve_tools(ports=ports, tools=tools)
        rt_tool = tool_map["realtime_stats"]
        hbase_tool = tool_map["hbase_lookup"]
        hive_tool = tool_map["hive_query"]
        fc_tool = tool_map["forecast_lookup"]

        # Step 1: Realtime latest complete window
        rt_params: dict[str, Any] = {"query": "overview"}
        if district:
            rt_params["district"] = district
        if street:
            rt_params["street"] = street
        if grid_id:
            rt_params["grid_id"] = grid_id

        res_rt = await rt_tool.aexecute(rt_params)
        rt_rows = list(res_rt.get("rows") or [])
        rt_row = rt_rows[0] if rt_rows else {}

        rt_date = str(res_rt.get("date") or rt_row.get("date") or "") or None
        rt_slot = safe_int(res_rt.get("slot") if res_rt.get("slot") is not None else rt_row.get("slot"))
        rt_load_kw = safe_float(rt_row.get("charge_load_kw"))
        rt_provisional = bool(rt_row.get("provisional", False))
        rt_stale = bool(res_rt.get("stale", False))
        rt_connected = bool(res_rt.get("connected", False))
        rt_updated_at = res_rt.get("updated_at")

        # Step 2: Same date + same slot offline query
        off_query_date = rt_date or fallback_date
        off_query_slot = rt_slot if rt_slot is not None else fallback_slot
        use_hbase = bool(district and street and not grid_id)

        off_row: dict[str, Any] = {}
        off_sql: str | None = None
        if use_hbase:
            res_off = await hbase_tool.aexecute(
                {
                    "lookup_type": "street_15min",
                    "district": district,
                    "street": street,
                    "date": off_query_date,
                }
            )
            off_rows = list(res_off.get("rows") or [])
            if off_query_slot is not None:
                for candidate in off_rows:
                    if safe_int(candidate.get("slot")) == off_query_slot:
                        off_row = candidate
                        break
            if not off_row and len(off_rows) == 1:
                off_row = off_rows[0]
        else:
            if off_query_slot is not None:
                if grid_id:
                    off_sql = OFFLINE_GRID_SLOT_SQL
                    off_params: dict[str, Any] = {"p1": off_query_date, "p2": off_query_slot, "p3": grid_id}
                elif district:
                    off_sql = OFFLINE_DISTRICT_SLOT_SQL
                    off_params = {"p1": off_query_date, "p2": off_query_slot, "p3": district}
                else:
                    off_sql = OFFLINE_CITY_SLOT_SQL
                    off_params = {"p1": off_query_date, "p2": off_query_slot}
                res_off = await hive_tool.aexecute({"sql": off_sql, "params": off_params, "limit": 1})
                off_rows = list(res_off.get("rows") or [])
                off_row = off_rows[0] if off_rows else {}
                off_sql = res_off.get("sql")
            else:
                res_off = {
                    "rows": [],
                    "row_count": 0,
                    "source": "cpw_app.dws_panel",
                    "mode": "real",
                    "data_time": None,
                    "elapsed_ms": 0.0,
                    "status": "empty",
                }

        off_date = str(off_row.get("date") or (off_query_date if off_row else "") or "") or None
        off_slot = safe_int(off_row.get("slot")) if off_row else None
        off_load_kw = safe_float(off_row.get("charge_load_kw")) if off_row else None

        # CRITICAL: Validate window alignment BEFORE subtraction
        delta_kw: float | None = None
        delta_pct: float | None = None
        window_aligned = False
        alignment_detail = ""

        if res_rt.get("status") in ("unavailable", "timeout"):
            alignment_detail = f"实时数据源不可用（{res_rt.get('error') or res_rt.get('status')}），无法对齐窗口，拒绝相减"
        elif res_off.get("status") in ("unavailable", "timeout"):
            alignment_detail = f"离线数据源不可用（{res_off.get('error') or res_off.get('status')}），无法对齐窗口，拒绝相减"
        elif not rt_row or rt_date is None or rt_slot is None or rt_load_kw is None:
            alignment_detail = "实时完整窗口数据缺失或尚未产生，无法对齐窗口，拒绝相减"
        elif rt_provisional:
            alignment_detail = f"实时窗口 {rt_date} slot {rt_slot} 尚未结束（provisional），按口径要求不执行相减"
        elif not off_row or off_date is None or off_slot is None or off_load_kw is None:
            alignment_detail = (
                f"离线数据缺少 {rt_date} slot {rt_slot}（{slot_to_time_label(rt_slot)}）同日同时段记录，无法对齐，拒绝相减"
            )
        elif rt_date != off_date or int(rt_slot) != int(off_slot):
            alignment_detail = (
                f"实时窗口（{rt_date} slot {rt_slot}）与离线窗口（{off_date} slot {off_slot}）不一致，拒绝相减"
            )
        else:
            window_aligned = True
            delta_kw = round(rt_load_kw - off_load_kw, 2)
            delta_pct = round(delta_kw / off_load_kw, 4) if off_load_kw != 0 else None
            alignment_detail = f"实时窗口与离线窗口严格对齐：{rt_date} slot {rt_slot}（{slot_to_time_label(rt_slot)}）"

        # Step 3: Next 4 slots forecast (crossing midnight & truncating out-of-range without wrapping)
        base_fc_date = rt_date or fallback_date
        base_fc_slot = rt_slot if rt_slot is not None else (fallback_slot if fallback_slot is not None else 72)
        valid_windows, truncated_windows = compute_next_windows(base_fc_date, base_fc_slot, horizon=4)

        fc_results: list[dict[str, Any]] = []
        fc_rows_all: list[dict[str, Any]] = []
        fc_warnings_all: list[dict[str, Any]] = []
        for d, slot_list in _group_windows_by_date(valid_windows):
            fc_params: dict[str, Any] = {
                "query": "alerts",
                "date": d,
                "from_slot": slot_list[0],
                "horizon": len(slot_list),
            }
            if district:
                fc_params["district"] = district
            if street:
                fc_params["street"] = street
            if grid_id:
                fc_params["grid_id"] = grid_id
            res_fc = await fc_tool.aexecute(fc_params)
            fc_results.append(res_fc)
            fc_rows_all.extend(list(res_fc.get("rows") or []))
            fc_warnings_all.extend(list(res_fc.get("warnings") or []))

        threshold_pairs = dict.fromkeys(
            (r.get("overload_threshold"), r.get("queue_threshold"))
            for r in fc_results if r.get("status") == "ok"
        )
        threshold_detail = " / ".join(
            f"F-OVERLOAD={load}, F-QUEUE={queue}" for load, queue in threshold_pairs
        ) or "暂无可用预测阈值"
        plan = [
            {"step": 1, "tool": "realtime_stats", "status": "ok" if res_rt.get("status") == "ok" else "failed", "summary": f"读取 {scope_label} 最新完整实时窗口"},
            {"step": 2, "tool": "hbase_lookup" if use_hbase else "hive_query", "status": "ok" if res_off.get("status") == "ok" else "failed", "summary": f"查询 {off_query_date} slot {off_query_slot} 离线值并校验窗口对齐"},
            {"step": 3, "tool": "forecast_lookup", "status": "ok" if any(r.get("status") == "ok" for r in fc_results) else ("empty" if valid_windows else "skipped"), "summary": f"预判未来四个时段的过载与排队风险（{threshold_detail}）"},
        ]

        trace: list[dict[str, Any]] = [
            {
                "step": 1,
                "tool": "realtime_stats",
                "strategy": "lookup",
                "status": "ok" if res_rt.get("status") == "ok" else ("empty" if res_rt.get("status") == "empty" else "failed"),
                "elapsed_ms": float(res_rt.get("elapsed_ms") or 0.0),
                "row_count": int(res_rt.get("row_count") or 0),
                "source": str(res_rt.get("source") or "cpw_app.rt_grid_15min"),
                "summary": res_rt.get("error") or (f"窗口 {rt_date} slot {rt_slot}" if rt_date and rt_slot else "无实时窗口"),
                "sql": None,
            },
            {
                "step": 2,
                "tool": "hbase_lookup" if use_hbase else "hive_query",
                "strategy": "lookup" if use_hbase else "template",
                "status": "ok" if res_off.get("status") == "ok" else ("empty" if res_off.get("status") == "empty" else "failed"),
                "elapsed_ms": float(res_off.get("elapsed_ms") or 0.0),
                "row_count": int(res_off.get("row_count") or 0),
                "source": str(res_off.get("source") or "cpw_app.dws_panel"),
                "summary": res_off.get("error") or alignment_detail,
                "sql": off_sql,
            },
            {
                "step": 3,
                "tool": "forecast_lookup",
                "strategy": "lookup",
                "status": (
                    "ok"
                    if any(r.get("status") == "ok" for r in fc_results)
                    else ("empty" if not any(r.get("status") in ("unavailable", "timeout") for r in fc_results) else "failed")
                ),
                "elapsed_ms": round(sum(float(r.get("elapsed_ms") or 0.0) for r in fc_results), 2),
                "row_count": len(fc_rows_all),
                "source": str(fc_results[0].get("source")) if fc_results else "cpw_app.ads_forecast",
                "summary": (
                    fc_results[0].get("error")
                    if fc_results and fc_results[0].get("status") in ("unavailable", "timeout")
                    else f"覆盖未来 {len(valid_windows)} 窗，告警 {len(fc_warnings_all)} 条"
                ),
                "sql": None,
            },
        ]

        model_name = " / ".join(dict.fromkeys(
            str(r["model_name"]) for r in fc_rows_all if r.get("model_name")
        )) or "unknown"
        placeholder = any(bool(r.get("placeholder", False)) for r in fc_results)
        baseline_note = next((str(r.get("baseline_note")) for r in fc_results if r.get("baseline_note")), "")

        semantic = {
            "metrics": [
                {"key": "charge_load_kw", "label": "实时/离线充电负荷", "formula": "SUM(charge_load_kw)", "unit": "kW"},
                {"key": "delta_kw", "label": "实时-离线差值", "formula": "realtime_kw - offline_kw (仅同日同时段对齐后计算)", "unit": "kW"},
                {"key": "predicted_charge_load_kw", "label": "预测充电负荷", "formula": f"model={model_name}", "unit": "kW"},
            ],
            "filters": {
                k: v
                for k, v in (("district", district), ("street", street), ("grid_id", grid_id))
                if v
            },
            "grain": "grid_slot",
            "tables": ["rt_grid_15min", "dws_panel", "ads_forecast"],
            "playbook": self.playbook_id,
            "certified": True,
        }

        sources = [
            make_source_item(
                str(res_rt.get("source") or "cpw_app.rt_grid_15min"),
                source_type="realtime",
                data_time=res_rt.get("data_time"),
                mode=str(res_rt.get("mode") or "real"),
            ),
            make_source_item(
                str(res_off.get("source") or "cpw_app.dws_panel"),
                source_type="hbase" if use_hbase else "mysql",
                data_time=res_off.get("data_time"),
                mode=str(res_off.get("mode") or "real"),
            ),
            make_source_item(
                str(fc_results[0].get("source")) if fc_results else "cpw_app.ads_forecast",
                source_type="forecast",
                data_time=valid_windows[0][0] if valid_windows else base_fc_date,
                mode=str(fc_results[0].get("mode")) if fc_results else "real",
            ),
        ]

        # If no source returned usable data and primary sources are unavailable/timed out, return honest unavailable result
        rt_unavail = res_rt.get("status") in ("unavailable", "timeout")
        off_unavail = res_off.get("status") in ("unavailable", "timeout")
        fc_unavail = bool(fc_results) and all(r.get("status") in ("unavailable", "timeout") for r in fc_results)
        all_unavail = (
            rt_unavail
            and (off_unavail or off_query_slot is None)
            and (fc_unavail or not valid_windows)
        )
        if all_unavail:
            return build_unavailable_playbook_result(
                playbook_id=self.playbook_id,
                title=self.title,
                reason=str(res_rt.get("error") or "实时、离线与预测数据源均不可用"),
                plan=plan,
                trace=trace,
                sources=sources,
                semantic=semantic,
                sql=off_sql,
                status="unavailable",
                follow_up_questions=["9月7日傍晚负荷为何异常？", "哪里最该扩容？"],
            )

        # Rank risky grids (overload > queue > others)
        risk_priority = {"overload": 0, "queue": 1, "normal": 2, "missing": 3}
        fc_rows_sorted = sorted(
            sanitize_rows(fc_rows_all),
            key=lambda r: (
                risk_priority.get(str(r.get("risk") or "missing"), 9),
                safe_int(r.get("target_slot") or r.get("slot")) or 999,
                -(safe_float(r.get("predicted_charge_load_kw") or r.get("charge_load")) or -1.0),
            ),
        )
        risk_only = [r for r in fc_rows_sorted if r.get("risk") in ("overload", "queue")]
        display_fc_rows = risk_only if risk_only else fc_rows_sorted[:20]

        table_rows: list[dict[str, Any]] = []
        for r in display_fc_rows:
            ts = safe_int(r.get("target_slot") or r.get("slot"))
            table_rows.append(
                {
                    "grid_id": r.get("grid_id"),
                    "district": r.get("district"),
                    "street": r.get("street"),
                    "target_date": r.get("target_date") or r.get("date"),
                    "target_slot": ts,
                    "time_label": slot_to_time_label(ts) if ts is not None else "",
                    "risk": r.get("risk") or "missing",
                    "predicted_charge_load_kw": safe_float(
                        r.get("predicted_charge_load_kw") if r.get("predicted_charge_load_kw") is not None else r.get("charge_load")
                    ),
                    "capacity_kw": safe_float(r.get("capacity_kw")),
                    "predicted_charging_veh_count": safe_float(r.get("predicted_charging_veh_count")),
                    "pile_count": safe_int(r.get("pile_count")),
                    "model_name": r.get("model_name") or model_name,
                }
            )

        table, chart_spec = build_table_and_spec(
            table_rows,
            title=f"{scope_label} 未来四窗风险网格预判",
            unit="kW",
            mark_hint="table",
            x_field="grid_id",
            y_field="predicted_charge_load_kw",
            alternatives=["bar_horizontal"] if table_rows else [],
            metric_meta={
                "grid_id": {"label": "网格ID", "unit": "", "role": "dimension"},
                "district": {"label": "行政区", "unit": "", "role": "dimension"},
                "street": {"label": "街道", "unit": "", "role": "dimension"},
                "target_date": {"label": "目标日期", "unit": "", "role": "time"},
                "target_slot": {"label": "目标时段", "unit": "", "role": "time"},
                "time_label": {"label": "时间", "unit": "", "role": "time"},
                "risk": {"label": "风险等级", "unit": "", "role": "dimension"},
                "predicted_charge_load_kw": {"label": "预测负荷", "unit": "kW", "role": "measure"},
                "capacity_kw": {"label": "额定容量", "unit": "kW", "role": "measure"},
                "predicted_charging_veh_count": {"label": "预测充电车", "unit": "辆", "role": "measure"},
                "pile_count": {"label": "桩数", "unit": "根", "role": "measure"},
                "model_name": {"label": "预测模型", "unit": "", "role": "dimension"},
            },
        )

        overload_rows = [r for r in risk_only if r.get("risk") == "overload"]
        queue_rows = [r for r in risk_only if r.get("risk") == "queue"]

        # Build template-driven answer (honest about window alignment & forecast provenance)
        parts = [f"【{scope_label}】实时对账与未来四窗风险分析："]
        if window_aligned and rt_load_kw is not None and off_load_kw is not None and delta_kw is not None:
            pct_str = f"（{delta_pct * 100:+.1f}%）" if delta_pct is not None else ""
            parts.append(
                f"最新完整实时窗口（{rt_date} slot {rt_slot} / {slot_to_time_label(rt_slot)}）负荷 {rt_load_kw:,.1f} kW，"
                f"同日同时段离线基准 {off_load_kw:,.1f} kW，两者差值 {delta_kw:+,.1f} kW{pct_str}。"
            )
            if rt_stale:
                parts.append(f"（注意：实时流当前处于 stale 断流/历史回放状态，最后更新时间 {rt_updated_at or '未知'}）。")
        else:
            parts.append(f"{alignment_detail}。")

        if not valid_windows:
            parts.append("后续时段已超出系统数据日期范围（09-01~09-07），无法继续向后预测（不回绕到当天）。")
        else:
            win_desc = f"{valid_windows[0][0]} slot {valid_windows[0][1]}–{valid_windows[-1][1]}"
            note_parts = [f"模型 {model_name}"]
            if baseline_note:
                note_parts.append(baseline_note)
            if placeholder:
                note_parts.append("占位预测")
            provenance_desc = " / ".join(note_parts)
            if overload_rows or queue_rows:
                top_risk_desc = "、".join(
                    f"{r.get('grid_id')}(slot {r.get('target_slot') or r.get('slot')}, {'过载' if r.get('risk') == 'overload' else '排队'})"
                    for r in risk_only[:5]
                )
                parts.append(
                    f"未来窗口（{win_desc}，{provenance_desc}）检出过载风险 {len(overload_rows)} 格次、排队风险 {len(queue_rows)} 格次，重点网格：{top_risk_desc}。"
                )
            elif fc_rows_sorted:
                parts.append(f"未来窗口（{win_desc}，{provenance_desc}）未触发当前预警规则（{threshold_detail}）。")
            else:
                parts.append(f"未来窗口（{win_desc}）暂无可用预测数据。")
            if truncated_windows:
                parts.append(f"（超出 09-07 的 {len(truncated_windows)} 个跨日时段已截断显示缺失，不回绕到当天）。")

        checks = [
            {"name": "window_alignment", "passed": window_aligned, "detail": alignment_detail},
            {
                "name": "lookahead_no_wrap",
                "passed": True,
                "detail": f"有效预测窗 {len(valid_windows)} 个，截断超范围窗 {len(truncated_windows)} 个",
            },
            {
                "name": "forecast_thresholds_evaluated",
                "passed": bool(threshold_pairs),
                "detail": threshold_detail,
            },
        ]

        facts = {
            "scope": {"district": district, "street": street, "grid_id": grid_id},
            "realtime_window": {
                "date": rt_date,
                "slot": rt_slot,
                "window_start": res_rt.get("window_start"),
                "window_end": res_rt.get("window_end"),
                "charge_load_kw": rt_load_kw,
                "updated_at": rt_updated_at,
                "stale": rt_stale,
                "connected": rt_connected,
                "provisional": rt_provisional,
            },
            "offline_window": {
                "date": off_date,
                "slot": off_slot,
                "charge_load_kw": off_load_kw,
                "source": res_off.get("source"),
            },
            "window_aligned": window_aligned,
            "delta_kw": delta_kw,
            "delta_pct": delta_pct,
            "lookahead_windows": [{"date": d, "slot": s} for d, s in valid_windows],
            "truncated_windows": [{"date": d, "slot": s} for d, s in truncated_windows],
            "overload_count": len(overload_rows),
            "queue_count": len(queue_rows),
            "risk_grids": risk_only[:20],
            "model_name": model_name,
            "placeholder": placeholder,
            "baseline_note": baseline_note,
            "stale": rt_stale,
            "connected": rt_connected,
        }

        first_target_date, first_target_slot = (
            valid_windows[0] if valid_windows else (base_fc_date, base_fc_slot)
        )
        top_risk_grid = str(risk_only[0].get("grid_id")) if risk_only and risk_only[0].get("grid_id") else grid_id
        link = {
            "page": "forecast",
            "date": first_target_date,
            "focus": district,
            "street": street,
            "grid_id": top_risk_grid,
            "slot": first_target_slot,
            "metric": "predicted_charge_load_kw",
        }

        partial_unavail = (
            res_rt.get("status") in ("unavailable", "timeout")
            or res_off.get("status") in ("unavailable", "timeout")
            or any(r.get("status") in ("unavailable", "timeout") for r in fc_results)
        )
        status = "partial" if partial_unavail else "ok"
        mode = "placeholder" if placeholder else str(res_rt.get("mode") or res_off.get("mode") or "real")

        return PlaybookResult(
            playbook_id=self.playbook_id,
            title=self.title,
            answer="".join(parts),
            facts=facts,
            table=table,
            chart_spec=chart_spec,
            semantic=semantic,
            plan=plan,
            trace=trace,
            sources=sources,
            link=link,
            sql=off_sql,
            follow_up_questions=[
                f"只看 {district or '杨浦区'} 过载风险前5的网格" if not grid_id else f"网格 {grid_id} 的实时告警有哪些？",
                "9月7日傍晚负荷为何异常？",
            ],
            checks=checks,
            status=status,
            mode=mode,
        )


__all__ = [
    "OFFLINE_CITY_SLOT_SQL",
    "OFFLINE_DISTRICT_SLOT_SQL",
    "OFFLINE_GRID_SLOT_SQL",
    "RealtimeRiskPlaybook",
    "compute_next_windows",
]
