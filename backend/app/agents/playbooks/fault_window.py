"""Playbook 1: Load anomaly & fault window diagnosis (9月7日傍晚负荷为何异常)."""

from __future__ import annotations

from typing import Any

from app.agents.chart import build_table_and_spec, sanitize_rows, slot_to_time_label
from app.agents.lexicon import ExtractedSlots
from app.agents.playbooks.base import (
    BasePlaybook,
    PlaybookResult,
    build_unavailable_playbook_result,
    make_source_item,
    resolve_tools,
    safe_float,
    safe_int,
)
from app.agents.semantic.compiler import compile_queryspec
from app.agents.semantic.dsl import OrderSpec, QuerySpec
from app.agents.tools import BaseAgentTool
from app.data_sources.ports import DataSourcePorts

BASELINE_START_DATE = "2026-09-02"
BASELINE_END_DATE = "2026-09-06"
FAULT_SLOT_FROM = 69
FAULT_SLOT_TO = 80

BASELINE_CURVE_SQL = (
    "SELECT "
    "sub.slot AS slot, "
    "AVG(sub.slot_load_kw) AS baseline_load_kw "
    "FROM ("
    "  SELECT p.date AS date, p.slot AS slot, SUM(p.charge_load_kw) AS slot_load_kw "
    "  FROM dws_panel AS p "
    "  WHERE p.date BETWEEN :p1 AND :p2 "
    "  GROUP BY p.date, p.slot"
    ") AS sub "
    "GROUP BY sub.slot "
    "ORDER BY sub.slot ASC "
    "LIMIT 96"
)

WINDOW_MISSING_SQL = (
    "SELECT "
    "slot, "
    "SUM(missing_power) AS missing_power_count, "
    "COUNT(*) AS total_grid_slots "
    "FROM dws_panel "
    "WHERE date = :p1 AND slot BETWEEN :p2 AND :p3 "
    "GROUP BY slot "
    "ORDER BY slot ASC "
    "LIMIT 96"
)

DISTRICT_DEVIATION_SQL = (
    "SELECT "
    "g.district AS district, "
    "SUM(CASE WHEN p.date = :p1 THEN p.charge_load_kw ELSE 0 END) AS actual_window_load_kw, "
    "SUM(CASE WHEN p.date BETWEEN :p2 AND :p3 THEN p.charge_load_kw ELSE 0 END) / 5.0 AS baseline_window_load_kw, "
    "SUM(CASE WHEN p.date = :p1 THEN p.missing_power ELSE 0 END) AS missing_power_count "
    "FROM dws_panel AS p "
    "JOIN dim_grid AS g ON p.grid_id = g.grid_id "
    "WHERE p.date BETWEEN :p2 AND :p1 AND p.slot BETWEEN :p4 AND :p5 "
    "GROUP BY g.district "
    "ORDER BY missing_power_count DESC "
    "LIMIT 16"
)


class FaultWindowPlaybook(BasePlaybook):
    playbook_id = "fault_window"
    title = "负荷异常与故障窗口诊断"
    description = "对比目标日 96 时段曲线与 09-02~09-06 同时段基线，定位 slot 69–80 网侧缺测与偏差最大的行政区。"
    trigger_examples = (
        "9月7日傍晚负荷为何异常",
        "9月7日傍晚为什么负荷异常",
        "分析故障窗口负荷异常原因",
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
        if "为何异常" in q or "为什么异常" in q or "异常原因" in q:
            return 0.98
        if "故障窗口" in q and any(k in q for k in ("负荷", "异常", "诊断", "原因", "对比", "基线")):
            return 0.94
        if ("傍晚" in q or "晚高峰" in q) and any(k in q for k in ("异常", "骤降", "偏低", "原因", "故障")):
            return 0.90
        if "负荷" in q and "异常" in q:
            return 0.85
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
        target_date = (slots.data_date if slots and slots.data_date else None) or str(
            ctx.get("date") or "2026-09-07"
        )
        tool_map = resolve_tools(ports=ports, tools=tools)
        hive_tool = tool_map["hive_query"]

        # Step 1: Compile 96-slot actual curve QuerySpec -> HiveQueryTool
        actual_spec = QuerySpec(
            intent="time",
            metrics=["charge_load_kw"],
            group_by=["slot"],
            date=target_date,
            order=OrderSpec(field="slot", direction="ASC"),
            limit=96,
        )
        compiled_actual = compile_queryspec(actual_spec, default_date=target_date)

        plan = [
            {"step": 1, "tool": "hive_query", "status": "ok", "summary": f"查询 {target_date} 全市 96 时段实际充电负荷"},
            {"step": 2, "tool": "hive_query", "status": "ok", "summary": f"计算 {BASELINE_START_DATE} 至 {BASELINE_END_DATE} 同时段均值基线（内层求和、外层均值）"},
            {"step": 3, "tool": "hive_query", "status": "ok", "summary": f"统计 slot {FAULT_SLOT_FROM}-{FAULT_SLOT_TO} 网侧缺测数量"},
            {"step": 4, "tool": "hive_query", "status": "ok", "summary": f"分析 slot {FAULT_SLOT_FROM}-{FAULT_SLOT_TO} 各区负荷偏差与缺测贡献"},
        ]

        res_actual = await hive_tool.aexecute(
            {"sql": compiled_actual.sql, "params": compiled_actual.params, "limit": 96}
        )
        res_base = await hive_tool.aexecute(
            {
                "sql": BASELINE_CURVE_SQL,
                "params": {"p1": BASELINE_START_DATE, "p2": BASELINE_END_DATE},
                "limit": 96,
            }
        )
        res_missing = await hive_tool.aexecute(
            {
                "sql": WINDOW_MISSING_SQL,
                "params": {"p1": target_date, "p2": FAULT_SLOT_FROM, "p3": FAULT_SLOT_TO},
                "limit": 96,
            }
        )
        res_dist = await hive_tool.aexecute(
            {
                "sql": DISTRICT_DEVIATION_SQL,
                "params": {
                    "p1": target_date,
                    "p2": BASELINE_START_DATE,
                    "p3": BASELINE_END_DATE,
                    "p4": FAULT_SLOT_FROM,
                    "p5": FAULT_SLOT_TO,
                },
                "limit": 16,
            }
        )

        step_results = [res_actual, res_base, res_missing, res_dist]
        trace: list[dict[str, Any]] = []
        for idx, (pitem, res) in enumerate(zip(plan, step_results), start=1):
            st = str(res.get("status") or "ok")
            mapped_status = "ok" if st == "ok" else ("empty" if st == "empty" else "failed")
            pitem["status"] = mapped_status
            trace.append(
                {
                    "step": idx,
                    "tool": "hive_query",
                    "strategy": "template",
                    "status": mapped_status,
                    "elapsed_ms": float(res.get("elapsed_ms") or 0.0),
                    "row_count": int(res.get("row_count") or 0),
                    "source": str(res.get("source") or "cpw_app.dws_panel"),
                    "summary": res.get("error") or f"返回 {int(res.get('row_count') or 0)} 条记录",
                    "sql": res.get("sql"),
                }
            )

        semantic = {
            "metrics": [
                {
                    "key": "charge_load_kw",
                    "label": "充电负荷",
                    "formula": "SUM(charge_load_kw)",
                    "unit": "kW",
                },
                {
                    "key": "baseline_load_kw",
                    "label": "同时段基线负荷",
                    "formula": "AVG(SUM(charge_load_kw) OVER (date, slot))",
                    "unit": "kW",
                },
            ],
            "filters": {
                "date": target_date,
                "baseline_dates": f"{BASELINE_START_DATE}..{BASELINE_END_DATE}",
                "fault_window": f"slot {FAULT_SLOT_FROM}-{FAULT_SLOT_TO}",
            },
            "grain": "slot",
            "tables": ["dws_panel", "dim_grid"],
            "playbook": self.playbook_id,
            "certified": True,
        }

        sources = [
            make_source_item(
                "cpw_app.dws_panel",
                source_type="mysql",
                data_time=target_date,
                mode=str(res_actual.get("mode") or "real"),
            ),
            make_source_item(
                "cpw_app.dim_grid",
                source_type="mysql",
                data_time=target_date,
                mode=str(res_dist.get("mode") or "real"),
            ),
        ]

        # Check unavailable / timeout on primary queries
        unavail = [r for r in step_results if r.get("status") in ("unavailable", "timeout")]
        if len(unavail) == len(step_results) or res_actual.get("status") in ("unavailable", "timeout"):
            reason = str((unavail[0] if unavail else res_actual).get("error") or "只读数据库不可用")
            return build_unavailable_playbook_result(
                playbook_id=self.playbook_id,
                title=self.title,
                reason=reason,
                plan=plan,
                trace=trace,
                sources=sources,
                semantic=semantic,
                sql=compiled_actual.display_sql,
                status="unavailable" if any(r.get("status") == "unavailable" for r in step_results) else "failed",
                follow_up_questions=["数据缺测情况如何？", "哪里最该扩容？"],
            )

        actual_rows = list(res_actual.get("rows") or [])
        base_rows = list(res_base.get("rows") or [])
        missing_rows = list(res_missing.get("rows") or [])
        dist_rows = list(res_dist.get("rows") or [])

        if not actual_rows and not base_rows:
            empty_table, empty_spec = build_table_and_spec(
                [],
                title=f"{target_date} 实际与基线充电负荷对比",
                unit="kW",
                mark_hint="line",
            )
            return PlaybookResult(
                playbook_id=self.playbook_id,
                title=self.title,
                answer="没有找到相关数据，无法生成负荷异常与故障窗口诊断结论。",
                facts={"row_count": 0},
                table=empty_table,
                chart_spec=empty_spec,
                semantic=semantic,
                plan=plan,
                trace=trace,
                sources=sources,
                link=None,
                sql=compiled_actual.display_sql,
                follow_up_questions=["数据缺测情况如何？"],
                checks=[{"name": "non_empty_result", "passed": False, "detail": "实际曲线与基线查询均为空"}],
                status="empty",
                mode=str(res_actual.get("mode") or "real"),
            )

        actual_by_slot: dict[int, float | None] = {}
        for r in actual_rows:
            s = safe_int(r.get("slot"))
            if s is not None:
                actual_by_slot[s] = safe_float(r.get("charge_load_kw"))

        base_by_slot: dict[int, float | None] = {}
        for r in base_rows:
            s = safe_int(r.get("slot"))
            if s is not None:
                base_by_slot[s] = safe_float(r.get("baseline_load_kw"))

        all_slots = sorted(set(actual_by_slot.keys()) | set(base_by_slot.keys()))
        long_rows: list[dict[str, Any]] = []
        for s in all_slots:
            t_label = slot_to_time_label(s)
            if s in actual_by_slot:
                long_rows.append(
                    {
                        "slot": s,
                        "time_label": t_label,
                        "series": "实际负荷",
                        "charge_load_kw": actual_by_slot[s],
                    }
                )
            if s in base_by_slot:
                long_rows.append(
                    {
                        "slot": s,
                        "time_label": t_label,
                        "series": "基线负荷",
                        "charge_load_kw": base_by_slot[s],
                    }
                )

        highlights = [
            {
                "field": "slot",
                "from": FAULT_SLOT_FROM,
                "to": FAULT_SLOT_TO,
                "label": "故障窗口 17:00-20:00",
            }
        ]
        table, chart_spec = build_table_and_spec(
            long_rows,
            title=f"{target_date} 全市充电负荷 vs 09-02~09-06 基线",
            unit="kW",
            mark_hint="line",
            x_field="slot",
            y_field="charge_load_kw",
            color_field="series",
            highlights=highlights,
            alternatives=["area", "bar", "table"],
            metric_meta={
                "slot": {"label": "时段", "unit": "", "role": "time"},
                "time_label": {"label": "时间", "unit": "", "role": "time"},
                "series": {"label": "曲线序列", "unit": "", "role": "dimension"},
                "charge_load_kw": {"label": "充电负荷", "unit": "kW", "role": "measure"},
            },
        )

        # Verifiable facts computed strictly from returned rows
        win_actual_vals = [
            actual_by_slot[s]
            for s in range(FAULT_SLOT_FROM, FAULT_SLOT_TO + 1)
            if actual_by_slot.get(s) is not None
        ]
        win_base_vals = [
            base_by_slot[s]
            for s in range(FAULT_SLOT_FROM, FAULT_SLOT_TO + 1)
            if base_by_slot.get(s) is not None
        ]
        actual_win_avg = (
            round(sum(win_actual_vals) / len(win_actual_vals), 2) if win_actual_vals else None
        )
        base_win_avg = (
            round(sum(win_base_vals) / len(win_base_vals), 2) if win_base_vals else None
        )
        win_dev_kw = (
            round(actual_win_avg - base_win_avg, 2)
            if actual_win_avg is not None and base_win_avg is not None
            else None
        )
        win_dev_pct = (
            round((actual_win_avg - base_win_avg) / base_win_avg, 4)
            if actual_win_avg is not None and base_win_avg not in (None, 0.0)
            else None
        )

        valid_actual_pairs = [(s, v) for s, v in actual_by_slot.items() if v is not None]
        peak_slot, peak_kw = (
            max(valid_actual_pairs, key=lambda item: item[1]) if valid_actual_pairs else (None, None)
        )

        window_missing_total = sum(
            safe_int(r.get("missing_power_count")) or 0 for r in missing_rows
        )
        window_total_positions = sum(
            safe_int(r.get("total_grid_slots")) or 0 for r in missing_rows
        )
        window_missing_rate = (
            round(window_missing_total / window_total_positions, 4)
            if window_total_positions > 0
            else None
        )

        district_deviations: list[dict[str, Any]] = []
        for r in dist_rows:
            act_v = safe_float(r.get("actual_window_load_kw"))
            base_v = safe_float(r.get("baseline_window_load_kw"))
            miss_v = safe_int(r.get("missing_power_count")) or 0
            dev_v = round(act_v - base_v, 2) if act_v is not None and base_v is not None else None
            district_deviations.append(
                {
                    "district": r.get("district"),
                    "actual_window_load_kw": act_v,
                    "baseline_window_load_kw": base_v,
                    "deviation_kw": dev_v,
                    "missing_power_count": miss_v,
                }
            )
        district_deviations.sort(
            key=lambda item: (
                abs(item["deviation_kw"]) if item["deviation_kw"] is not None else -1.0,
                item["missing_power_count"],
            ),
            reverse=True,
        )
        district_deviations = sanitize_rows(district_deviations)

        top_dist_names = [
            f"{d['district']}({d['deviation_kw']:+,.1f} kW, 缺测 {d['missing_power_count']} 次)"
            for d in district_deviations[:3]
            if d.get("district") and d.get("deviation_kw") is not None
        ]

        parts = [f"{target_date} 故障窗口（17:00-20:00，slot {FAULT_SLOT_FROM}–{FAULT_SLOT_TO}）诊断结果："]
        if actual_win_avg is not None and base_win_avg is not None and win_dev_kw is not None:
            pct_str = f"（{win_dev_pct * 100:+.1f}%）" if win_dev_pct is not None else ""
            parts.append(
                f"窗口内实际平均负荷 {actual_win_avg:,.1f} kW，对比 {BASELINE_START_DATE}~{BASELINE_END_DATE} 同时段基线 {base_win_avg:,.1f} kW，偏差 {win_dev_kw:+,.1f} kW{pct_str}。"
            )
        if missing_rows:
            rate_str = f"（缺测率 {window_missing_rate * 100:.2f}%）" if window_missing_rate is not None else ""
            parts.append(f"窗口内网侧累计缺测 {window_missing_total:,} 条{rate_str}。")
        if peak_slot is not None and peak_kw is not None:
            parts.append(f"当日峰值出现在 slot {peak_slot}（{slot_to_time_label(peak_slot)}），负荷 {peak_kw:,.1f} kW。")
        if top_dist_names:
            parts.append(f"偏差最大的行政区为：{'、'.join(top_dist_names)}。")

        facts = {
            "date": target_date,
            "baseline_range": f"{BASELINE_START_DATE}..{BASELINE_END_DATE}",
            "fault_window": [FAULT_SLOT_FROM, FAULT_SLOT_TO],
            "actual_window_avg_kw": actual_win_avg,
            "baseline_window_avg_kw": base_win_avg,
            "window_deviation_kw": win_dev_kw,
            "window_deviation_pct": win_dev_pct,
            "window_missing_total": window_missing_total,
            "window_total_positions": window_total_positions,
            "window_missing_rate": window_missing_rate,
            "peak_slot": peak_slot,
            "peak_kw": peak_kw,
            "top_deviation_districts": district_deviations[:5],
        }

        checks = [
            {"name": "slot_range_valid", "passed": all(1 <= s <= 96 for s in all_slots), "detail": f"共 {len(all_slots)} 个时段"},
            {"name": "fault_window_highlighted", "passed": True, "detail": f"slot {FAULT_SLOT_FROM}-{FAULT_SLOT_TO} 已标红"},
            {"name": "baseline_inner_sum_outer_avg", "passed": True, "detail": "先按(date, slot)求和再跨日求均值"},
        ]

        top_focus = district_deviations[0]["district"] if district_deviations else None
        link = {
            "page": "history",
            "date": target_date,
            "focus": top_focus,
            "slot": FAULT_SLOT_FROM,
            "metric": "charge_load_kw",
        }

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
            sql=compiled_actual.display_sql,
            follow_up_questions=[
                "数据缺测情况如何？",
                "哪里最该扩容？",
                f"{top_focus or '杨浦区'}在18点的负荷是多少？",
            ],
            checks=checks,
            status="ok",
            mode=str(res_actual.get("mode") or "real"),
        )


__all__ = [
    "BASELINE_CURVE_SQL",
    "DISTRICT_DEVIATION_SQL",
    "FaultWindowPlaybook",
    "WINDOW_MISSING_SQL",
]
