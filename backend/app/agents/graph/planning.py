"""The supervisor owns scope, permissions, budget and dependencies. Plans never contain SQL."""
from __future__ import annotations

import re
import time
from graphlib import CycleError, TopologicalSorter
from typing import Any, Literal

from langchain_core.runnables import RunnableConfig
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.agents.graph.events import emit_plan, emit_step, upsert_step
from app.agents.graph.outputs import SCOPE
from app.agents.graph.state import TurnState
from app.agents.semantic.dimensions import STATIC_STREET_TO_DISTRICT

# goal -> registered tool, required upstream goals, public title, output identifier
GOALS = {
    "latest": ("realtime_stats", (), "确认已完成窗口", None),
    "history": ("hive_query", ("latest",), "查询目标日与历史同期", None),
    "forecast": ("forecast_lookup", ("latest",), "读取目标时段的预测批次", None),
    "compare": ("analysis", ("latest", "history"), "同期对比", "comparison"),
    "common": ("analysis", ("latest", "history"), "共同网格对比", "comparison"),
    "risk": ("analysis", ("forecast",), "预测风险", "risk"),
    "current": ("analysis", ("latest",), "已完成窗口", "current"),
    "curve": ("hbase_lookup", (), "街道全天负荷", "curve"),
    "details": ("hive_query", ("latest",), "补查各日网格明细", None),
}
PLAN_PROMPT = (
    "\n复杂的实时负荷、历史同期对比、未来过载、街道日曲线组合可返回 route=plan 和 tasks 列表。"
    '每项格式 {"task_id":"A","goal":"latest","depends_on":[]}。'
    "任务的地区和时间由系统绑定，不返回 SQL、工具参数或推理过程。"
    "latest 读取已完成窗口，history、forecast、current 各依赖 latest，compare 或 common 依赖 latest 和 history，"
    "risk 仅依赖 forecast，curve 无依赖。current、compare、common、risk、curve 才是展示结果。"
    "只安排用户要求的结果。排除网格缺测或共同样本使用 common。"
    "可给出 days (前1至6天)、horizon (未来1至4段)、context_action "
    "(inherit/clear/replace/new/entities) 和 reference (comparison/risk)。新话题清空，明确引用一组实体用 entities。"
)


class Proposal(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    task_id: str = Field(pattern=r"^[A-Za-z][A-Za-z0-9_-]{0,30}$")
    goal: str
    depends_on: list[str] = Field(default_factory=list, max_length=4)
    role: Literal["query", "analysis"] | None = None
    tool: str | None = None


def scope_of(slots):
    return {key: slots[key] for key in SCOPE if slots.get(key)}


def _number(text, pattern, default):
    match = re.search(pattern, text)
    if not match:
        return default
    value = match.group(1)
    return int(value) if value.isdecimal() else "零一二三四五六七八九十".index(value.replace("两", "二"))


def propose(state, explicit, slots, decision):
    """Bind explicit temporal terms before consulting a structured model suggestion."""
    message = re.sub(r"\s", "", state["message"])
    parent = state.get("parent_output") or {}
    snap = state.get("parent_snapshot") or {}
    cached = snap.get("window_evidence", {})
    selected = parent.get("output_id")
    prior = snap.get("window_request") or {}
    model = decision.proposal if decision.route == "plan" else {}
    if decision.route == "plan" and not isinstance(model.get("tasks"), list):
        return {"error": "模型未提供可校验的任务清单，请分别说明要对比的窗口或预测时段。"}
    if model.get("reference") and model["reference"] not in ("comparison", "risk", "current", "curve", "main"):
        return {"error": "计划引用了无法识别的结果，请重新选择追问目标。"}
    if model.get("reference") and selected and model["reference"] != selected:
        return {"error": "计划引用与选中的结果不一致，请重新选择追问目标。"}
    common = bool(re.search("共同网格|共同样本|同一批网格|相同网格|交集|都有(有效)?(记录|数据)|排除.*缺测|剔除.*缺测|排除.*缺失|可比网格|固定样本", message))
    recent = bool(re.search("最新|刚刚|当前|实时|最近.*(窗口|一段)|刚结束|已完成|刚过去", message))
    same = bool(re.search("同期|同一?时段|同一?时间|历史.*(差|变化|相比|偏差)|过去.*天|前[0-9一二两三四五六七八九十]+天|前几天", message))
    future = bool(re.search("下个|下一|未来|接下来|下[一1]?段|后[一二两三四1-4]", message))
    risk = bool(re.search("风险|预警|过载|超载|超容|超标|超限", message))
    fixed = bool(re.search("原窗口|这个窗口|该窗口|原时段|不更新|这次对比|刚才的|刚才那|同一窗口", message))
    refer = bool(re.search("这里|该街道|这个街道|这片|该区|这个区|那里|同一地点|该网格", message))
    historical = bool(same and explicit.get("slot") and not recent and not future)
    comparison = common or (same and (recent or fixed or future or bool(prior) or historical))
    want_risk = risk and (recent or future or fixed or bool(prior))
    want_current = recent and not (comparison or want_risk) and (
        "窗口" in message or "负荷" in message and "最新" in message
        and not any(k in message.lower() for k in ("快照", "hbase", "全天", "曲线", "预测", "告警")))
    want_curve = "全天" in message and ("曲线" in message or "负荷" in message)
    replace_scope = bool(prior and re.search("换成|换到|改成|改看|换个区|全市呢", message)
                         and (scope_of(explicit) or "全市" in message) and
                         explicit.get("metric") in (None, "charge_load_kw"))
    if replace_scope:
        comparison |= selected == "comparison"
        want_risk |= selected == "risk"
        want_current |= selected == "current"
        if parent.get("ambiguous"):
            return {"choose": True, "replace": True, "date": explicit.get("data_date")}
    if not (comparison or want_risk or want_current or model or
            (parent.get("ambiguous") and re.search("这(项|个|份)|刚才|继续|它|上一项", message))):
        return {}
    if not model and want_risk and not (recent or comparison or prior or fixed or re.search("下个|下一|下段", message)):
        # Keep existing explicitly dated forecast-only queries independent of realtime.
        return {}
    if not model and not common and any(k in message for k in ("排队", "流量", "车辆数", "缺口")):
        return {}
    goals = {item.get("goal") for item in model.get("tasks", []) if isinstance(item, dict) and isinstance(item.get("goal"), str)}
    if comparison and re.search("工作日|周末|节假日", message):
        return {"error": "当前同期对比按连续自然日计算，无法按工作日或节假日筛选。"}
    if len(explicit.get("compare_districts") or []) > 1:
        return {"error": "跨源窗口对比每次只支持一个地区，请选定地区后再查询。"}
    if "街道" in message and not explicit.get("street") and not re.search("该街道|这个街道|原街道|同一街道", message):
        return {"missing_scope": True, "error": "请确认街道名称及所属行政区。"}
    if explicit.get("metric") not in (None, "charge_load_kw") and not (
        common and explicit["metric"] == "missing_rate" or want_risk and explicit["metric"] == "grid_count"
    ):
        return {"error": "当前窗口分析支持充电负荷和过载风险，请单独查询所需指标。"}
    requested = message.lower()
    if ("hbase" in requested and not (want_curve or "curve" in goals)
            or "hive" in requested and not (comparison or "history" in goals)
            or "mysql" in requested):
        return {"error": "指定的数据源不支持该窗口查询。请用 HBase 查询街道日曲线，或用 Hive 查询历史同期。"}
    if explicit.get("slot_window") and not want_curve:
        return {"error": "已指定时间范围，不能用单个最新窗口替代。请按一个时段查询。"}
    if "common" in goals and not common and not re.search("样本|缺测|完整记录|可比|缺失|剔除|齐全|无遗漏|都有值", message):
        return {"error": "未要求改用共同样本，已停止额外的明细查询。"}
    common |= "common" in goals
    if common:
        comparison = True
    if (common or fixed or refer or decision.inherit_context or prior and not recent) and not scope_of(explicit) and not (
            decision.proposal.get("context_action") in ("new", "clear") and not (common or fixed or refer)):
        if "全市" not in message and not re.search("不限定|清空范围", message):
            slots.update(scope_of(state.get("inherited") or {}))
    if "全市" in message:
        slots.update(district=None, street=None, grid_id=None)
    elif explicit.get("district"):
        slots.update({k: explicit.get(k) for k in SCOPE})
    if explicit.get("slot") and not historical and not recent and not fixed and not common and not prior:
        return {} if not model else {"error": "已指定固定时段，请按该时段查询，不能替换为最新窗口。"}
    days = _number(message, r"(?:前|近|过去|往前)([0-9]+|[一二两三四五六七八九十])天", model.get("days", prior.get("days", 5)))
    if re.search("昨天|昨日|前一天", message) and same:
        days = 1
    horizon = _number(message, r"(?:未来|接下来|后|下)([0-9]+|[一二两三四五六七八九十])个?(?:时段|窗|段)",
                      model.get("horizon", prior.get("horizon", 1) if replace_scope else 1))
    if re.search(r"下(个|一|段|1)", message):
        horizon = 1
    if "一小时" in message or "1小时" in message:
        horizon = 4
    if type(days) is not int or type(horizon) is not int:
        return {"error": "请明确历史天数和预测步长。"}
    if common:
        count = _number(message, r"([0-9]+|[一二两三四五六七八九十])天都", days + 1)
        if count != days + 1:
            return {"error": f"原窗口包含 {days + 1} 天，不能直接按 {count} 天共同样本复算。请先指定新的对比天数。"}
    # A fully specified historical comparison needs no live clock. Reuse its
    # verified window on follow-up without claiming a real-time measurement.
    if comparison and not (recent or want_risk) and not explicit.get("slot") and prior.get("historical"):
        historical = True
    anchor = cached.get("history" if historical else "latest", {})
    reuse = bool(anchor.get("status") == "ok") and (fixed or not recent) and not re.search(
        "刷新|重新取|更新到|再看最新", message)
    if reuse and (scope_of(slots) != anchor["scope"] or
                  explicit.get("data_date") and explicit["data_date"] != anchor["window"]["date"] or
                  explicit.get("slot") and explicit["slot"] != anchor["window"]["slot"]):
        reuse = False
    need_choice = bool(parent.get("ambiguous")) and not recent and not scope_of(explicit)
    if common and selected and selected != "comparison" and not recent:
        need_choice = True
    if not reuse and (common or fixed) and not recent and not need_choice and not historical:
        return {"error": "没有可复用的同范围同期对比窗口，请先查询最新完整窗口与历史同期。"}
    if want_risk and not comparison and selected == "comparison" and not (future or recent):
        need_choice = True
    if need_choice and not parent.get("choices"):
        return {"error": "原轮没有与该追问匹配的结果，请先查询需要对比的窗口或预测风险。"}
    if need_choice and not common and not comparison and not want_risk:
        return {"choose": True, "error": "请明确要对所选结果执行的操作。"}
    if refer and not scope_of(slots):
        return {"missing_scope": True, "error": "未找到可引用的地区，请指定街道、网格或行政区。"}
    target = anchor.get("window", {}) if reuse else {}
    slots.update(metric="charge_load_kw", metric_ambiguous=False, top_n=None,
                 slot=target.get("slot") or (explicit.get("slot") or slots.get("slot") if historical else None))
    if reuse:
        slots["data_date"] = target["date"]
    if historical:
        if not slots.get("slot") or not slots.get("data_date") or want_curve or want_risk:
            return {"error": "历史同期对比需要明确日期与单个时段，请将预测和日曲线分开查询。"}
        method = "common" if common else "compare"
        return dict(tasks=[dict(task_id="B", goal="history"), dict(task_id="D", goal=method, depends_on=["B"])],
                    days=days, horizon=1, reuse=reuse, choose=need_choice, required=[method], source="template",
                    historical=True, date=slots["data_date"], slot=slots["slot"], selected=selected)
    tasks = model.get("tasks") if model else []
    if not model:
        tasks.append(dict(task_id="A", goal="latest", depends_on=[]))
        if comparison:
            tasks.append(dict(task_id="B", goal="history", depends_on=["A"]))
        if want_risk:
            tasks.append(dict(task_id="C", goal="forecast", depends_on=["A"]))
        if comparison:
            tasks.append(dict(task_id="D", goal="common" if common else "compare", depends_on=["A", "B"]))
        if want_risk:
            tasks.append(dict(task_id="E", goal="risk", depends_on=["C"]))
        if want_current:
            tasks.append(dict(task_id="W", goal="current", depends_on=["A"]))
        if want_curve:
            tasks.append(dict(task_id="S", goal="curve", depends_on=[]))
    # Explicitly selected sample refinement cannot add a new forecast or advance the clock.
    if reuse and common and not want_risk and not model:
        tasks = [t for t in tasks if t["goal"] in ("latest", "history", "common")]
    required = []
    if comparison:
        required.append("common" if common else "compare")
    if want_risk:
        required.append("risk")
    if want_current and not model:
        required.append("current")
    if want_curve:
        required.append("curve")
    return dict(tasks=tasks, days=days, horizon=horizon, reuse=reuse, choose=need_choice,
                required=required, source="llm" if model else "template",
                date=explicit.get("data_date"), slot=explicit.get("slot"), selected=selected)


def validate_plan(request, slots, mode, available, remaining):
    if request.get("error"):
        raise ValueError(request["error"])
    if remaining <= 0 or not 1 <= len(request.get("tasks") or []) <= 8:
        raise ValueError("执行时间不足或任务数超出上限。")
    if not (1 <= request["days"] <= 6 and 1 <= request["horizon"] <= 4):
        raise ValueError("历史同期支持前 1 至 6 天，未来预测支持 1 至 4 段。")
    if mode not in ("strict", "auto"):
        raise ValueError("未知查询模式。")
    if slots.get("missing_level"):
        raise ValueError("尚未确定唯一查询范围，请明确行政区或街道后再查询。")
    scope = scope_of(slots)
    if scope.get("street") and (not scope.get("district") or STATIC_STREET_TO_DISTRICT.get(
            scope["street"], scope["district"]) != scope["district"]):
        raise ValueError("街道与行政区不匹配，请重新确认。")
    try:
        items = [Proposal.model_validate(item) for item in request["tasks"]]
    except ValidationError as exc:
        raise ValueError("任务结构或输入不符合约定，已停止执行。") from exc
    index = {t.task_id: t.goal for t in items}
    goals = set(index.values())
    historical = request.get("historical", False)
    if historical and (goals not in ({"history", "compare"}, {"history", "common"}) or
                       request["date"] != slots.get("data_date") or request["slot"] != slots.get("slot")):
        raise ValueError("历史对比计划与指定的业务窗口不一致。")
    if len(index) != len(items) or len(goals) != len(items) or "details" in goals:
        raise ValueError("任务重复，或计划试图绕过补查审批。")
    if "compare" in goals and "common" in goals:
        raise ValueError("同一对比结果只能选择一种统计方法。")
    if not set(request["required"]) <= goals or (not historical and request["reuse"] and "common" in request["required"] and
                                                "risk" not in request["required"] and goals != {"latest", "history", "common"}):
        raise ValueError("计划与用户明确指定的结果范围不一致。")
    if "curve" in goals and not scope.get("street"):
        raise ValueError("街道日曲线需要具体街道。")
    try:
        list(TopologicalSorter({t.task_id: t.depends_on for t in items}).static_order())
    except CycleError as exc:
        raise ValueError("任务依赖存在循环，已停止执行。") from exc
    referenced = {dep for task in items for dep in task.depends_on}
    tasks = []
    for i, item in enumerate(items, 1):
        if item.goal not in GOALS:
            raise ValueError("计划包含未授权的任务。")
        tool, needs, title, out = GOALS[item.goal]
        if historical:
            needs = tuple(g for g in needs if g != "latest")
        role = "analysis" if tool == "analysis" else "query"
        if (role == "query" and tool not in available or item.tool and item.tool != tool
                or item.role and item.role != role):
            raise ValueError("任务角色或工具未获授权。")
        if sorted(index.get(k, "") for k in item.depends_on) != sorted(needs):
            raise ValueError("任务依赖缺失或引用错误。")
        if not out and item.task_id not in referenced:
            raise ValueError("计划包含未被任何结果使用的数据读取。")
        inputs: dict[str, Any] = dict(scope=scope, metric="charge_load_kw")
        if item.goal in ("history", "compare", "common"):
            inputs["days"] = request["days"]
            if historical:
                inputs["window"] = dict(date=request["date"], slot=request["slot"], timezone="Asia/Shanghai")
        if item.goal in ("forecast", "risk"):
            inputs["horizon"] = request["horizon"]
        if item.goal in ("curve", "latest"):
            inputs["date"] = request["date"] or (slots.get("data_date") if item.goal == "curve" else None)
        if item.goal == "latest" and request.get("slot"):
            inputs["slot"] = request["slot"]
        tasks.append(dict(task_id=item.task_id, role=role, goal=item.goal, step=i, tool=tool, summary=title,
                          output_id=out, attempt=1, inputs=inputs, depends_on=item.depends_on, status="pending"))
    return tasks


def plan_node(state: TurnState, config: RunnableConfig):
    request = state.get("window_request")
    if not request:
        return {}
    cfg = config["configurable"]
    try:
        if cfg["settings"].chat_rollout == "single":
            raise ValueError("当前环境仅开放单项查询，跨源窗口分析暂未启用。")
        tasks = validate_plan(request, state["slots"], state["mode"], cfg["tools"], cfg["deadline"] - time.monotonic())
    except ValueError as exc:
        step = emit_step("plan", "failed", title="校验任务计划", detail=str(exc))
        return dict(route="boundary", intent="boundary", boundary_reason=str(exc), tasks=[],
                    steps=upsert_step(state.get("steps"), step))
    step = emit_step("plan", "ok", title="校验任务计划", detail=f"已核对 {len(tasks)} 项任务的输入、权限和依赖。",
                     tags=["模型规划" if request["source"] == "llm" else "预设计划", state["mode"]])
    emit_plan(tasks)
    return dict(route="dispatch", tasks=tasks, plan=tasks, steps=upsert_step(state.get("steps"), step))


def after_plan(state: TurnState):
    return state.get("route") or "query_agent"
