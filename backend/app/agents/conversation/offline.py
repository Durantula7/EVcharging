"""Small fail-closed set of offline shortcuts. Never used for successful model decisions."""
import re
from datetime import date, timedelta

from app.agents.data_agent import local_conditions
from app.agents.lexicon import VALID_DATE_MAX
from app.agents.runtime.execution import Scope


def question_for_user(text):
    return dict(action="clarify", clarify=dict(question=text, slot="scope", reason="需要补充查询条件", options=[]))


def shortcut(history, no_reads):
    q = history.question
    previous = history.conditions
    if history.request.focus_ref:
        previous = history.index[history.focus]["conditions"]
    focus = history.focus if history.visible(history.focus) else None
    if no_reads and re.search("曲线|回落",q):
        curves = [rid for rid,meta in history.index.items() if history.visible(rid)
                  and meta["tool"] == "query_data" and meta["conditions"].get("metric") == "charge_load_kw"
                  and len((history.card(rid).get("table") or {}).get("rows",[])) >= 2]
        if curves:
            args = dict(objective=q, method="changes" if "回落" in q else "overview",
                        references=[dict(result_id=curves[-1],use="curve")])
            return dict(action="call",calls=[dict(tool="analyze_curve",arguments=args)]), {}
        return dict(action="boundary",answer="没有可复用的负荷曲线，本次未新增读取。")
    if no_reads or re.search("为什么不用|解释.*结果|总结一下|写成|改写|它发生在几点", q):
        if focus:
            c = history.card(focus)
            return dict(action="answer", answer=c["answer"], refs=[focus])
        return dict(action="boundary", answer="当前没有可复用的查询结果，未读取数据。")
    if re.fullmatch(r"(你好|您好|谢谢|嗨|再见|hello|hi)[！!。]*", q, re.I):
        return dict(action="answer", answer="你好，我能查询上海的充电设施、负荷和运行风险。")
    if re.search(r"建成年份|总额定功率|外部数据", q):
        return dict(action="boundary", answer="模型不可用，当前快捷查询无法完整回答该问题，未执行查询。")
    slots = local_conditions(q)
    scope = {k:v for k,v in slots.items() if k in Scope.model_fields}
    if slots.get("compare_districts"):
        scope.pop("district", None)
    if re.search("这里|那里|它们|六天都有|共同网格|原窗口|这条街", q):
        for k in ("district", "street", "grid_id"):
            if previous.get(k):
                scope.setdefault(k, previous[k])
    if ("该区" in q or "这个区" in q) and not scope.get("district"):
        if not previous.get("district"):
            return question_for_user("请明确要查的行政区。")
        scope.setdefault("district", previous["district"])
    if re.search("昨天|昨日|前一天", q) and not scope.get("date"):
        base = previous.get("date") or history.context.get("date") or VALID_DATE_MAX
        scope["date"] = (date.fromisoformat(base)-timedelta(days=1)).isoformat()
    calls = []

    def add(name, **kwargs):
        calls.append(dict(tool=name, arguments=dict(objective=q, scope=scope, **kwargs)))

    exp = "blind" if re.search(r"整日盲测|盲测|日前预测|前一日盲测", q) else "rolling"
    if re.search(r"WAPE|MAE|RMSE|预测精度|预测误差",q,re.I):
        add("analyze_forecast_risk", method="overview", experiment=exp)
        return dict(action="call", calls=calls), {}
    if "预测" in q and re.search("阈值|规则",q):
        scope = {}
        add("analyze_forecast_risk", method="rules")
        return dict(action="call", calls=calls), {}
    if "预测" in q and re.search("实际|实测|序列|曲线|盲测|整日盲测|负荷是多少",q):
        add("analyze_forecast_risk", method="series", experiment=exp)
        return dict(action="call", calls=calls), {}
    fixed = re.search("共同网格|六天都有|共同样本", q)
    if fixed and not focus and not scope.get("slot"):
        return dict(action="boundary", answer="没有可复用的窗口，请先查询指定地区和日期。")
    if fixed or re.search("同期|同一时段|前五天|前5天|最新.*负荷|实时.*负荷|与历史差", q):
        refs = [dict(result_id=focus, use="window")] if focus and fixed else []
        if fixed and re.search("不同|不一致|有差异", q):
            policy = "common_if_different"
        elif fixed:
            policy = "common"
        else:
            policy = "daily" if re.search("同期|同一时段|前五天|前5天|汇总|与历史差", q) else "current"
        add("compare_realtime_load", sample_policy=policy, references=refs,
            window_mode="latest" if "最新" in q else "auto")
    if re.search("风险|预测|会不会过载|可能过载", q):
        add("analyze_forecast_risk", horizon=4 if re.search("未来[四4]个?时段",q) else 1)
    if not calls and re.search("故障窗口|故障时段|为何异常|为什么异常|负荷异常", q):
        add("diagnose_fault_window")
    if not calls and re.search("供需缺口|扩容|闲置", q) and not re.search("街道|街镇|行政区",q):
        add("analyze_supply_gap", method="idle" if "闲置" in q else "gap", top_n=slots.get("top_n") or 10)
    context = {}
    if not calls:
        refs = []
        if previous and (re.match(r"^(?:换成|改成|全市呢|它们|昨天呢|重新排名)", q)):
            context = dict(previous)
            if "昨天" in q:
                scope["date"] = (date.fromisoformat(previous.get("date") or VALID_DATE_MAX)-timedelta(days=1)).isoformat()
            if "全市" in q or "district" in scope:
                if context.get("intent") == "aggregate" and context.get("group_by") == ["district"]:
                    context.pop("group_by")
                for key in ("district","street","grid_id","compare_districts"):
                    context.pop(key, None)
            if "它们" in q and "重新" not in q:
                if not focus:
                    return dict(action="boundary", answer="原名单已失效，无法按原顺序比较。")
                refs.append(dict(result_id=focus, use="ordered_entities"))
                for key in ("group_by","direction","intent","top_n","count_of"):
                    context.pop(key, None)
            context.update(scope)
        elif not slots.get("metric") and not slots.get("grid_id"):
            return question_for_user("请补充要查的指标，例如充电桩数、充电量或负荷。")
        if not context and history.context:
            defaults = history.context
            if not (scope.get("date") or scope.get("date_range") or slots.get("intent")=="ranking"):
                if defaults.get("date"):
                    scope["date"] = defaults["date"]
            if not (scope.keys() & {"district","street","grid_id"} or slots.get("compare_districts")
                    or re.search("全市|上海|排名|最多|最高|几个区", q)):
                scope.update({k:defaults[k] for k in ("district","street","grid_id") if defaults.get(k)})
            if not scope.get("slot") and not scope.get("slot_window") and defaults.get("slot") and not re.search(
                    "全天|全日|曲线|分时|日均|日充电量", q) and slots.get("metric") == "charge_load_kw":
                scope["slot"] = defaults["slot"]
        source = {}
        if scope.get("street") and "全天" in q and not re.search("hbase|mysql|hive",q,re.I):
            source = {"required":"hbase"}
        add("query_data", references=refs, source=source)
    return dict(action="call", calls=calls, return_direct=True), context
