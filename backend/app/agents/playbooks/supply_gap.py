"""Playbook 3: Supply-demand gap & expansion site selection (哪里最该扩容)."""

from __future__ import annotations

from typing import Any

from app.agents.chart import build_table_and_spec, sanitize_rows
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

HIGH_GAP_THRESHOLD = 60.0

TOP_GAP_GRIDS_SQL = (
    "SELECT "
    "gap.grid_id AS grid_id, "
    "g.district AS district, "
    "g.street AS street, "
    "g.lng AS lng, "
    "g.lat AS lat, "
    "gap.gap_score AS gap_score, "
    "gap.idle_score AS idle_score, "
    "gap.demand_score AS demand_score, "
    "gap.supply_score AS supply_score, "
    "gap.pressure_score AS pressure_score "
    "FROM ads_grid_gap AS gap "
    "JOIN dim_grid AS g ON gap.grid_id = g.grid_id "
    "WHERE gap.date = :p1 "
    "ORDER BY gap.gap_score DESC, gap.grid_id ASC "
    "LIMIT {limit}"
)

TOP_GAP_GRIDS_DISTRICT_SQL = (
    "SELECT "
    "gap.grid_id AS grid_id, "
    "g.district AS district, "
    "g.street AS street, "
    "g.lng AS lng, "
    "g.lat AS lat, "
    "gap.gap_score AS gap_score, "
    "gap.idle_score AS idle_score, "
    "gap.demand_score AS demand_score, "
    "gap.supply_score AS supply_score, "
    "gap.pressure_score AS pressure_score "
    "FROM ads_grid_gap AS gap "
    "JOIN dim_grid AS g ON gap.grid_id = g.grid_id "
    "WHERE gap.date = :p1 AND g.district = :p2 "
    "ORDER BY gap.gap_score DESC, gap.grid_id ASC "
    "LIMIT {limit}"
)

DISTRICT_HIGH_GAP_SQL = (
    "SELECT "
    "g.district AS district, "
    "COUNT(*) AS high_gap_grid_count, "
    "AVG(gap.gap_score) AS avg_gap_score "
    "FROM ads_grid_gap AS gap "
    "JOIN dim_grid AS g ON gap.grid_id = g.grid_id "
    "WHERE gap.date = :p1 AND gap.gap_score >= :p2 "
    "GROUP BY g.district "
    "ORDER BY high_gap_grid_count DESC, avg_gap_score DESC "
    "LIMIT 16"
)

PILED_IDLE_CANDIDATES_SQL = (
    "SELECT "
    "gap.grid_id AS grid_id, "
    "g.district AS district, "
    "g.street AS street, "
    "gap.idle_score AS idle_score, "
    "h.pile_count AS pile_count, "
    "h.load_ratio AS load_ratio "
    "FROM ads_grid_gap AS gap "
    "JOIN dim_grid AS g ON gap.grid_id = g.grid_id "
    "JOIN ads_grid_heatmap AS h ON gap.grid_id = h.grid_id AND gap.date = h.date "
    "WHERE gap.date = :p1 AND h.pile_count > :p2 AND h.load_ratio IS NOT NULL "
    "ORDER BY gap.idle_score DESC, h.pile_count DESC, gap.grid_id ASC "
    "LIMIT 10"
)


class SupplyGapPlaybook(BasePlaybook):
    playbook_id = "supply_gap"
    title = "供需缺口与扩容选址"
    description = "识别供需缺口得分 Top N 网格、各区高缺口网格分布及可调配的有桩闲置候选。"
    trigger_examples = (
        "哪里最该扩容",
        "哪些网格最缺充电桩需要扩容",
        "供需缺口和闲置候选有哪些",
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
        if "最该扩容" in q or "扩容选址" in q or "哪里扩容" in q:
            return 0.98
        if "扩容" in q or "建桩" in q:
            return 0.92
        if "供需缺口" in q and any(k in q for k in ("哪里", "选址", "分析", "诊断", "闲置", "推荐")):
            return 0.90
        if "缺口" in q and ("哪里" in q or "最缺" in q or "闲置" in q):
            return 0.88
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
        district_filter = (slots.district if slots and slots.district else None) or (
            str(ctx["district"]) if ctx.get("district") else None
        )
        top_n = max(1, min(20, int(slots.top_n if slots and slots.top_n else 10)))

        tool_map = resolve_tools(ports=ports, tools=tools)
        hive_tool = tool_map["hive_query"]

        if district_filter:
            top_sql = TOP_GAP_GRIDS_DISTRICT_SQL.format(limit=top_n)
            top_params: dict[str, Any] = {"p1": target_date, "p2": district_filter}
        else:
            top_sql = TOP_GAP_GRIDS_SQL.format(limit=top_n)
            top_params = {"p1": target_date}

        plan = [
            {"step": 1, "tool": "hive_query", "status": "ok", "summary": f"查询 {target_date} 供需缺口 Top {top_n} 网格"},
            {"step": 2, "tool": "hive_query", "status": "ok", "summary": f"统计各行政区高缺口（gap_score ≥ {HIGH_GAP_THRESHOLD:.0f}）网格数量"},
            {"step": 3, "tool": "hive_query", "status": "ok", "summary": "筛选有桩且日负载率较低的闲置候选网格"},
        ]

        res_top = await hive_tool.aexecute({"sql": top_sql, "params": top_params, "limit": top_n})
        res_dist = await hive_tool.aexecute(
            {
                "sql": DISTRICT_HIGH_GAP_SQL,
                "params": {"p1": target_date, "p2": HIGH_GAP_THRESHOLD},
                "limit": 16,
            }
        )
        res_idle = await hive_tool.aexecute(
            {
                "sql": PILED_IDLE_CANDIDATES_SQL,
                "params": {"p1": target_date, "p2": 0},
                "limit": 10,
            }
        )

        step_results = [res_top, res_dist, res_idle]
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
                    "source": str(res.get("source") or "cpw_app.ads_grid_gap"),
                    "summary": res.get("error") or f"返回 {int(res.get('row_count') or 0)} 条记录",
                    "sql": res.get("sql"),
                }
            )

        semantic = {
            "metrics": [
                {
                    "key": "gap_score",
                    "label": "供需缺口得分",
                    "formula": "0.45*D + 0.25*(100-S) + 0.30*P",
                    "unit": "score",
                },
                {
                    "key": "idle_score",
                    "label": "闲置得分",
                    "formula": "100 - P（仅限有桩且日负载率有效网格）",
                    "unit": "score",
                },
            ],
            "filters": {"date": target_date, **({"district": district_filter} if district_filter else {})},
            "grain": "grid",
            "tables": ["ads_grid_gap", "dim_grid", "ads_grid_heatmap"],
            "playbook": self.playbook_id,
            "certified": True,
        }

        sources = [
            make_source_item("cpw_app.ads_grid_gap", data_time=target_date, mode=str(res_top.get("mode") or "real")),
            make_source_item("cpw_app.dim_grid", data_time=target_date, mode=str(res_top.get("mode") or "real")),
            make_source_item("cpw_app.ads_grid_heatmap", data_time=target_date, mode=str(res_idle.get("mode") or "real")),
        ]

        unavail = [r for r in step_results if r.get("status") in ("unavailable", "timeout")]
        if len(unavail) == len(step_results) or res_top.get("status") in ("unavailable", "timeout"):
            reason = str((unavail[0] if unavail else res_top).get("error") or "只读数据库不可用")
            return build_unavailable_playbook_result(
                playbook_id=self.playbook_id,
                title=self.title,
                reason=reason,
                plan=plan,
                trace=trace,
                sources=sources,
                semantic=semantic,
                sql=str(res_top.get("sql") or top_sql),
                status="unavailable" if any(r.get("status") == "unavailable" for r in step_results) else "failed",
                follow_up_questions=["9月7日傍晚负荷为何异常？", "数据缺测情况如何？"],
            )

        top_rows = sanitize_rows(list(res_top.get("rows") or []))
        dist_rows = sanitize_rows(list(res_dist.get("rows") or []))
        idle_rows = sanitize_rows(list(res_idle.get("rows") or []))

        if not top_rows:
            empty_table, empty_spec = build_table_and_spec(
                [], title=f"{target_date} 供需缺口 Top {top_n} 网格", unit="score", mark_hint="bar_horizontal"
            )
            return PlaybookResult(
                playbook_id=self.playbook_id,
                title=self.title,
                answer="没有找到相关数据，无法生成供需缺口与扩容选址建议。",
                facts={"row_count": 0},
                table=empty_table,
                chart_spec=empty_spec,
                semantic=semantic,
                plan=plan,
                trace=trace,
                sources=sources,
                link=None,
                sql=str(res_top.get("sql") or top_sql),
                follow_up_questions=["数据缺测情况如何？"],
                checks=[{"name": "non_empty_result", "passed": False, "detail": "ads_grid_gap 查询为空"}],
                status="empty",
                mode=str(res_top.get("mode") or "real"),
            )

        chart_rows = [
            {
                "grid_id": r.get("grid_id"),
                "district": r.get("district"),
                "street": r.get("street"),
                "gap_score": safe_float(r.get("gap_score")),
                "demand_score": safe_float(r.get("demand_score")),
                "supply_score": safe_float(r.get("supply_score")),
                "pressure_score": safe_float(r.get("pressure_score")),
                "idle_score": safe_float(r.get("idle_score")),
            }
            for r in top_rows
        ]

        table, chart_spec = build_table_and_spec(
            chart_rows,
            title=f"{target_date} 供需缺口 Top {len(chart_rows)} 网格",
            unit="score",
            mark_hint="bar_horizontal",
            x_field="grid_id",
            y_field="gap_score",
            alternatives=["scatter", "bar", "table"],
            sort="desc",
            top_n=top_n,
            metric_meta={
                "grid_id": {"label": "网格ID", "unit": "", "role": "dimension"},
                "district": {"label": "行政区", "unit": "", "role": "dimension"},
                "street": {"label": "街道", "unit": "", "role": "dimension"},
                "gap_score": {"label": "缺口得分", "unit": "score", "role": "measure"},
                "demand_score": {"label": "需求得分", "unit": "score", "role": "measure"},
                "supply_score": {"label": "供给得分", "unit": "score", "role": "measure"},
                "pressure_score": {"label": "压力得分", "unit": "score", "role": "measure"},
                "idle_score": {"label": "闲置得分", "unit": "score", "role": "measure"},
            },
        )

        top1 = top_rows[0]
        top1_grid = str(top1.get("grid_id") or "")
        top1_dist = str(top1.get("district") or "")
        top1_street = str(top1.get("street") or "")
        top1_score = safe_float(top1.get("gap_score"))

        parts = [f"{target_date} 供需缺口与扩容选址分析："]
        if top1_grid and top1_score is not None:
            parts.append(
                f"最优先建议扩容网格为 {top1_dist}{top1_street} 的 {top1_grid}（缺口得分 {top1_score:.2f}）。"
            )
        top_summary = [
            f"{r.get('grid_id')}({r.get('district')}/{r.get('street')}, {safe_float(r.get('gap_score')):.1f}分)"
            for r in top_rows[:3]
            if r.get("grid_id") and safe_float(r.get("gap_score")) is not None
        ]
        if top_summary:
            parts.append(f"排名前三高缺口网格：{'、'.join(top_summary)}。")
        if dist_rows:
            dist_summary = [
                f"{d.get('district')}({safe_int(d.get('high_gap_grid_count')) or 0} 个)"
                for d in dist_rows[:3]
                if d.get("district")
            ]
            if dist_summary:
                parts.append(f"高缺口网格主要集中在：{'、'.join(dist_summary)}。")
        if idle_rows:
            idle_top = idle_rows[0]
            idle_score_v = safe_float(idle_top.get("idle_score"))
            idle_piles = safe_int(idle_top.get("pile_count"))
            if idle_top.get("grid_id") and idle_score_v is not None:
                parts.append(
                    f"可参考有桩闲置候选 {idle_top.get('grid_id')}（{idle_top.get('district')}{idle_top.get('street')}，闲置得分 {idle_score_v:.1f}，{idle_piles or 0} 根桩，仅作相对利用率参考）。"
                )

        facts = {
            "date": target_date,
            "top_grid": top1,
            "top_grids": top_rows,
            "district_high_gap_counts": dist_rows,
            "idle_candidates": idle_rows,
        }

        link = {
            "page": "history",
            "date": target_date,
            "focus": top1_dist or None,
            "street": top1_street or None,
            "grid_id": top1_grid or None,
            "metric": "gap_score",
        }

        checks = [
            {"name": "top_gap_grid_located", "passed": bool(top1_grid), "detail": f"首选网格 {top1_grid}"},
            {
                "name": "scatter_dimensions_present",
                "passed": all("demand_score" in r and "supply_score" in r for r in chart_rows),
                "detail": "包含 demand_score 与 supply_score 可切换散点图",
            },
        ]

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
            sql=str(res_top.get("sql") or top_sql),
            follow_up_questions=[
                f"网格 {top1_grid} 在18点的负荷是多少？" if top1_grid else "杨浦区的日均负载率是多少？",
                "9月7日傍晚负荷为何异常？",
            ],
            checks=checks,
            status="ok",
            mode=str(res_top.get("mode") or "real"),
        )


__all__ = [
    "DISTRICT_HIGH_GAP_SQL",
    "PILED_IDLE_CANDIDATES_SQL",
    "SupplyGapPlaybook",
    "TOP_GAP_GRIDS_DISTRICT_SQL",
    "TOP_GAP_GRIDS_SQL",
]
