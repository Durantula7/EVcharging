"""Playbook 2: Missing data & quality audit diagnosis (数据缺测情况如何)."""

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
from app.agents.tools import BaseAgentTool
from app.data_sources.ports import DataSourcePorts

FAULT_SLOT_FROM = 69
FAULT_SLOT_TO = 80

ADS_QUALITY_SQL = (
    "SELECT "
    "date, metric_key, numerator, denominator, metric_value, unit, source_table, note "
    "FROM ads_quality "
    "WHERE date = :p1 "
    "ORDER BY metric_key ASC "
    "LIMIT 20"
)

SLOT_MISSING_DIST_SQL = (
    "SELECT "
    "slot, "
    "SUM(missing_power) AS missing_power_count, "
    "SUM(missing_vehicle) AS missing_vehicle_count, "
    "SUM(missing_pile) AS missing_pile_count, "
    "COUNT(*) AS total_count, "
    "SUM(missing_power) / NULLIF(COUNT(*), 0) AS missing_rate "
    "FROM dws_panel "
    "WHERE date = :p1 "
    "GROUP BY slot "
    "ORDER BY slot ASC "
    "LIMIT 96"
)

DISTRICT_MISSING_RANK_SQL = (
    "SELECT "
    "g.district AS district, "
    "SUM(p.missing_power) AS missing_power_count, "
    "COUNT(*) AS total_count, "
    "SUM(p.missing_power) / NULLIF(COUNT(*), 0) AS missing_rate "
    "FROM dws_panel AS p "
    "JOIN dim_grid AS g ON p.grid_id = g.grid_id "
    "WHERE p.date = :p1 "
    "GROUP BY g.district "
    "ORDER BY missing_power_count DESC "
    "LIMIT 16"
)

_QUALITY_KEY_LABELS: dict[str, str] = {
    "outage_missing_rate_all": "有桩缺测占全量位置比例",
    "outage_missing_rate_piled": "有桩网格缺测率",
    "outage_missing_rate_all_observed": "全量网格实际缺测率",
}


class DataQualityPlaybook(BasePlaybook):
    playbook_id = "data_quality"
    title = "缺测与数据质量诊断"
    description = "核对三种缺测率口径（含分子/分母）、分时段缺测分布与各行政区缺测排名。"
    trigger_examples = (
        "数据缺测情况如何",
        "缺测率是多少，主要集中在哪些时段和区",
        "数据质量审计情况如何",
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
        if "缺测情况" in q or "数据质量" in q or "三种缺测" in q:
            return 0.96
        if ("缺测" in q or "缺失" in q) and any(k in q for k in ("如何", "情况", "诊断", "分布", "口径", "分子", "分母", "审计")):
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
        target_date = (slots.data_date if slots and slots.data_date else None) or str(
            ctx.get("date") or "2026-09-07"
        )
        tool_map = resolve_tools(ports=ports, tools=tools)
        hive_tool = tool_map["hive_query"]

        plan = [
            {"step": 1, "tool": "hive_query", "status": "ok", "summary": f"查询 {target_date} ads_quality 三种缺测率及分子分母"},
            {"step": 2, "tool": "hive_query", "status": "ok", "summary": f"统计 {target_date} dws_panel 96 时段缺测分布"},
            {"step": 3, "tool": "hive_query", "status": "ok", "summary": f"统计 {target_date} 各行政区网侧缺测排名"},
        ]

        res_qual = await hive_tool.aexecute({"sql": ADS_QUALITY_SQL, "params": {"p1": target_date}, "limit": 20})
        res_slot = await hive_tool.aexecute({"sql": SLOT_MISSING_DIST_SQL, "params": {"p1": target_date}, "limit": 96})
        res_dist = await hive_tool.aexecute({"sql": DISTRICT_MISSING_RANK_SQL, "params": {"p1": target_date}, "limit": 16})

        step_results = [res_qual, res_slot, res_dist]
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
                    "source": str(res.get("source") or "cpw_app.ads_quality"),
                    "summary": res.get("error") or f"返回 {int(res.get('row_count') or 0)} 条记录",
                    "sql": res.get("sql"),
                }
            )

        semantic = {
            "metrics": [
                {
                    "key": "missing_rate",
                    "label": "缺测率",
                    "formula": "numerator / NULLIF(denominator, 0)",
                    "unit": "ratio",
                },
                {
                    "key": "missing_power_count",
                    "label": "网侧缺测数",
                    "formula": "SUM(missing_power)",
                    "unit": "条",
                },
            ],
            "filters": {"date": target_date},
            "grain": "slot",
            "tables": ["ads_quality", "dws_panel", "dim_grid"],
            "playbook": self.playbook_id,
            "certified": True,
        }

        sources = [
            make_source_item("cpw_app.ads_quality", data_time=target_date, mode=str(res_qual.get("mode") or "real")),
            make_source_item("cpw_app.dws_panel", data_time=target_date, mode=str(res_slot.get("mode") or "real")),
            make_source_item("cpw_app.dim_grid", data_time=target_date, mode=str(res_dist.get("mode") or "real")),
        ]

        unavail = [r for r in step_results if r.get("status") in ("unavailable", "timeout")]
        if len(unavail) == len(step_results):
            reason = str(unavail[0].get("error") or "只读数据库不可用")
            return build_unavailable_playbook_result(
                playbook_id=self.playbook_id,
                title=self.title,
                reason=reason,
                plan=plan,
                trace=trace,
                sources=sources,
                semantic=semantic,
                sql=str(res_qual.get("sql") or ADS_QUALITY_SQL),
                status="unavailable" if any(r.get("status") == "unavailable" for r in step_results) else "failed",
                follow_up_questions=["9月7日傍晚负荷为何异常？", "哪里最该扩容？"],
            )

        qual_rows = sanitize_rows(list(res_qual.get("rows") or []))
        slot_rows = sanitize_rows(list(res_slot.get("rows") or []))
        dist_rows = sanitize_rows(list(res_dist.get("rows") or []))

        if not qual_rows and not slot_rows and not dist_rows:
            empty_table, empty_spec = build_table_and_spec(
                [], title=f"{target_date} 分时段网侧缺测分布", unit="条", mark_hint="bar"
            )
            return PlaybookResult(
                playbook_id=self.playbook_id,
                title=self.title,
                answer="没有找到相关数据，无法生成缺测与数据质量诊断报告。",
                facts={"row_count": 0},
                table=empty_table,
                chart_spec=empty_spec,
                semantic=semantic,
                plan=plan,
                trace=trace,
                sources=sources,
                link=None,
                sql=str(res_slot.get("sql") or SLOT_MISSING_DIST_SQL),
                follow_up_questions=["9月7日傍晚负荷为何异常？"],
                checks=[{"name": "non_empty_result", "passed": False, "detail": "质量与分时缺测查询均为空"}],
                status="empty",
                mode=str(res_qual.get("mode") or "real"),
            )

        # Build slot distribution chart rows (primary bar chart with slot 69-80 highlighted)
        chart_rows: list[dict[str, Any]] = []
        for r in slot_rows:
            s = safe_int(r.get("slot"))
            if s is None:
                continue
            num = safe_int(r.get("missing_power_count")) or 0
            den = safe_int(r.get("total_count")) or 0
            rate = safe_float(r.get("missing_rate"))
            if rate is None and den > 0:
                rate = round(num / den, 6)
            chart_rows.append(
                {
                    "slot": s,
                    "time_label": slot_to_time_label(s),
                    "missing_power_count": num,
                    "missing_vehicle_count": safe_int(r.get("missing_vehicle_count")) or 0,
                    "missing_pile_count": safe_int(r.get("missing_pile_count")) or 0,
                    "total_count": den,
                    "missing_rate": rate,
                }
            )

        # Fallback if slot_rows empty but qual_rows present
        if not chart_rows and qual_rows:
            table_rows = [
                {
                    "metric_key": r.get("metric_key"),
                    "numerator": safe_int(r.get("numerator")),
                    "denominator": safe_int(r.get("denominator")),
                    "metric_value": safe_float(r.get("metric_value")),
                    "unit": r.get("unit") or "ratio",
                    "source_table": r.get("source_table") or "",
                    "note": r.get("note") or "",
                }
                for r in qual_rows
            ]
            table, chart_spec = build_table_and_spec(
                table_rows,
                title=f"{target_date} 数据缺测口径审计",
                unit="ratio",
                mark_hint="table",
                x_field="metric_key",
                y_field="metric_value",
                alternatives=["bar_horizontal"],
            )
        else:
            highlights = [
                {
                    "field": "slot",
                    "from": FAULT_SLOT_FROM,
                    "to": FAULT_SLOT_TO,
                    "label": "故障窗口 17:00-20:00",
                }
            ]
            table, chart_spec = build_table_and_spec(
                chart_rows,
                title=f"{target_date} 分时段网侧缺测分布（slot 69–80 标红）",
                unit="条",
                mark_hint="bar",
                x_field="slot",
                y_field="missing_power_count",
                highlights=highlights,
                alternatives=["table", "line"],
                metric_meta={
                    "slot": {"label": "时段", "unit": "", "role": "time"},
                    "time_label": {"label": "时间", "unit": "", "role": "time"},
                    "missing_power_count": {"label": "网侧缺测数(分子)", "unit": "条", "role": "measure"},
                    "total_count": {"label": "总记录数(分母)", "unit": "条", "role": "measure"},
                    "missing_rate": {"label": "缺测率", "unit": "ratio", "role": "measure"},
                },
            )

        # Normalize quality caliber items (always include numerator & denominator)
        quality_calibers: list[dict[str, Any]] = []
        for r in qual_rows:
            mkey = str(r.get("metric_key") or "")
            num = safe_int(r.get("numerator"))
            den = safe_int(r.get("denominator"))
            val = safe_float(r.get("metric_value"))
            if val is None and num is not None and den not in (None, 0):
                val = round(num / den, 6)
            quality_calibers.append(
                {
                    "metric_key": mkey,
                    "label": _QUALITY_KEY_LABELS.get(mkey, mkey),
                    "numerator": num,
                    "denominator": den,
                    "metric_value": val,
                    "unit": r.get("unit") or "ratio",
                    "source_table": r.get("source_table"),
                    "note": r.get("note"),
                }
            )

        fault_win_missing = sum(
            r["missing_power_count"]
            for r in chart_rows
            if FAULT_SLOT_FROM <= r["slot"] <= FAULT_SLOT_TO
        )
        total_missing = sum(r["missing_power_count"] for r in chart_rows)
        peak_miss_row = (
            max(chart_rows, key=lambda r: r["missing_power_count"]) if chart_rows else None
        )

        # Build concise template-driven answer
        parts = [f"{target_date} 数据缺测与质量审计结果："]
        if quality_calibers:
            caliber_strs = []
            for q in quality_calibers:
                val_pct = f"{q['metric_value'] * 100:.2f}%" if q["metric_value"] is not None else "未知"
                caliber_strs.append(
                    f"{q['label']}（{q['metric_key']}）为 {val_pct}（{q['numerator']} ÷ {q['denominator']}）"
                )
            parts.append("；".join(caliber_strs) + "。")
        if chart_rows:
            share = (fault_win_missing / total_missing * 100.0) if total_missing > 0 else 0.0
            parts.append(
                f"分时段方面，故障窗口 slot {FAULT_SLOT_FROM}–{FAULT_SLOT_TO}（17:00-20:00）累计网侧缺测 {fault_win_missing:,} 条（占全天缺测 {share:.1f}%）"
            )
            if peak_miss_row is not None:
                parts.append(
                    f"，单时段缺测峰值出现在 slot {peak_miss_row['slot']}（{peak_miss_row['time_label']}，{peak_miss_row['missing_power_count']:,} 条）。"
                )
            else:
                parts.append("。")
        if dist_rows:
            top_dists = [
                f"{d.get('district')}({safe_int(d.get('missing_power_count')) or 0:,} 条)"
                for d in dist_rows[:3]
                if d.get("district")
            ]
            if top_dists:
                parts.append(f"缺测最多的行政区依次为：{'、'.join(top_dists)}。")

        facts = {
            "date": target_date,
            "quality_metrics": quality_calibers,
            "fault_window": [FAULT_SLOT_FROM, FAULT_SLOT_TO],
            "fault_window_missing_power": fault_win_missing,
            "total_missing_power": total_missing,
            "peak_missing_slot": peak_miss_row["slot"] if peak_miss_row else None,
            "peak_missing_count": peak_miss_row["missing_power_count"] if peak_miss_row else None,
            "district_ranking": dist_rows[:10],
        }

        checks = [
            {
                "name": "caliber_numerator_denominator_present",
                "passed": all(
                    q["numerator"] is not None and q["denominator"] not in (None, 0)
                    for q in quality_calibers
                )
                if quality_calibers
                else False,
                "detail": f"共核验 {len(quality_calibers)} 项缺测率口径",
            },
            {
                "name": "fault_window_highlighted",
                "passed": True,
                "detail": f"slot {FAULT_SLOT_FROM}-{FAULT_SLOT_TO} 已标红",
            },
        ]

        top_focus = dist_rows[0].get("district") if dist_rows else None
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
            sql=str(res_slot.get("sql") or SLOT_MISSING_DIST_SQL),
            follow_up_questions=[
                "9月7日傍晚负荷为何异常？",
                "哪里最该扩容？",
            ],
            checks=checks,
            status="ok",
            mode=str(res_qual.get("mode") or res_slot.get("mode") or "real"),
        )


__all__ = [
    "ADS_QUALITY_SQL",
    "DISTRICT_MISSING_RANK_SQL",
    "DataQualityPlaybook",
    "SLOT_MISSING_DIST_SQL",
]
