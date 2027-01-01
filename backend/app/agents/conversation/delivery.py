"""Compare explicit business outputs with evidence and *visible* delivery.

This is a closed vocabulary of statistical operations, not a question router.
Unknown, conditional and exploratory requests stay with the conversation agent.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import date
import math
import re

from app.agents.formatting import display_decimal
from app.agents.chart import slot_to_time_label
from app.agents.lexicon import comparison_groups, extract_slots, is_city_scope, negation_context
from app.agents.semantic.dsl import describe_bounds, threshold_scope
from app.agents.query.conditions import scoped_sections
from app.agents.semantic.metrics import METRIC_REGISTRY, TIME_ADDITIVE
from app.agents.semantic.synonyms import mentioned_metrics as metrics

TERMS = {
    "sum": ("总量", "总数", "合计", "总和", "累计", "总共", "总计"),
    "argmax": ("最高", "最大", "最多", "峰值", "峰时"),
    "argmin": ("最低", "最小", "最少", "谷值", "谷时"),
}
DIRECTION = {"argmax": "DESC", "argmin": "ASC"}
LABEL = {"argmax": "最高", "argmin": "最低", "sum": "合计", "value": "数值"}


def triggered(condition, cards):
    """Evaluate only predicates with a direct, host-computed observation."""
    for card in cards:
        facts = card.get("facts") or {}
        if card.get("status") != "ok" or not card.get("evidence_ids") or facts.get("common_only"):
            continue
        if "下降" in condition or "上升" in condition:
            if facts.get("change_pct") is not None:
                return facts["change_pct"] < 0 if "下降" in condition else facts["change_pct"] > 0
        elif "不一致" in condition or "有差异" in condition:
            if facts.get("same_keys") is not None:
                return not facts["same_keys"]
        elif "有风险" in condition and facts.get("risk_count") is not None:
            return facts["risk_count"] > 0
    return None


def delivered(target, card):
    window = card.get("window") or {}
    if card.get("status") != "ok" or window.get("stale"):
        return False
    name, part, slots = target.name, target.text, target.slots
    if slots.data_date and window.get("date") != slots.data_date or slots.slot and window.get("slot") != slots.slot:
        return False
    region = {k: getattr(slots, k) for k in ("district", "street", "grid_id") if getattr(slots, k)}
    if not any(ev.get("certified") and ev.get("evidence_id") in card["evidence_ids"]
               and all(ev["scope"].get(k) == value for k, value in region.items())
               and (not is_city_scope(part, slots) or region or not ev["scope"])
               for ev in card.get("evidence", [])):
        return False
    facts = card.get("facts") or {}
    if name == "analyze_forecast_risk":
        if re.search("风险|过载|排队", part):
            return facts.get("risk_count") is not None
        context = facts.get("forecast_context") or {}
        if "盲测" in part and context.get("experiment") != "blind":
            return False
        return bool(context) and (not slots.metric or "primary_metric" in facts)
    if name == "analyze_supply_gap":
        return "candidate_count" in facts
    if name == "diagnose_fault_window":
        return "fault_window" in facts
    if name == "compare_realtime_load":
        return "current_value" in facts and ("同期" not in part or "change_pct" in facts)
    return facts.get("primary_metric") == slots.metric and bool((card.get("semantic") or {}).get("query_spec"))


def operations(text: str) -> tuple[str, ...]:
    """Extract unambiguous positive operators only. Never invent the other end."""
    if any(x in text for x in ("任选", "任意", "任一", "择一", "选一", "其中一个", "如果", "若", "才查", "假如")):
        return ()
    # A total followed by a pair of opposite extrema requests a statistics
    # summary. Leave alternatives between metrics, scopes or plans untouched.
    if "或" in text and any(term in text for term in TERMS["sum"]):
        high, low = ("|".join(TERMS[k]) for k in ("argmax", "argmin"))
        text = re.sub(rf"({high})\s*或(?:者)?\s*({low})|({low})\s*或(?:者)?\s*({high})",
                      lambda m: m.group().replace("或", "和"), text)
    if "或" in text:
        return ()
    text = negation_context(text)
    text = re.sub(r"峰谷(?=各|分别|时段|时刻|时间|在|点)", "峰值和谷值", text)
    result = []
    for op, terms in TERMS.items():
        for token in terms:
            prefix, found, _ = text.partition(token)
            if found and not prefix.rstrip().endswith(("不", "不看", "别查", "不查", "不要", "不用", "排除", "不含", "无需")):
                result.append(op)
                break
    return tuple(result)


@dataclass(frozen=True)
class Output:
    metric: str
    op: str
    scope: tuple = ()
    predicates: tuple = ()

    @classmethod
    def bound(cls, key, op, text, slots):
        scope = {"date": slots.data_date, "slot": slots.slot, "district": slots.district,
                 "street": slots.street, "grid_id": slots.grid_id,
                 "date_range": tuple(slots.date_range or ()), "slot_window": tuple(slots.slot_window or ())}
        if is_city_scope(text, slots) and not any(scope[k] for k in ("district","street","grid_id")):
            scope["city"] = True
        return cls(key, op, tuple((k,v) for k,v in scope.items() if v))

    @property
    def label(self):
        scope = dict(self.scope)
        area = scope.get("grid_id") or scope.get("street") or scope.get("district") or ""
        when = scope.get("date") or "至".join(scope.get("date_range", ()))
        if self.op == "forecast":
            mode = "盲测" if scope["experiment"] == "blind" else "滚动"
            return f"{area}{when} {slot_to_time_label(scope['slot'])} 的{mode}预测负荷"
        if scope.get("slot"):
            when += f"第{scope['slot']}段"
        channel = {"realtime":"实时", "history":"历史"}.get(scope.get("channel"), "")
        metric = METRIC_REGISTRY[self.metric]
        suffix = describe_bounds(self.predicates, metric.unit) + "的网格数" if self.predicates else LABEL[self.op]
        return f"{area}{when}{channel}{metric.label}{suffix}"


def explicit_outputs(question: str, sections=None) -> tuple[Output, ...]:
    """Only *independently* recognizable co-requests are hard obligations."""
    keys, ops = metrics(question), operations(question)
    if keys and not any(t in question for t in ("预测","最新","同期")):
        if sections is None:
            sections = scoped_sections(question)
        # Multiple boundaries can ask for separate counts or a single intersection.
        # Bind them to the user scope, independently of how many calls are proposed.
        groups = comparison_groups(question)
        if groups and not any(t in question for t in ("如果", "若", "任选", "无需", "不查")):
            counts = []
            parts = sections if len(sections) > 1 else [(question, extract_slots(question))]
            for text, slots in parts:
                measures = [k for k in metrics(text) if k != "grid_count"]
                if (len(measures) != 1 or slots.count_of != "grid_id" or not comparison_groups(text)
                        or slots.compare_districts):
                    break
                base = Output.bound(measures[0], "count", text, slots)
                for group in comparison_groups(text):
                    counts.append(Output(base.metric, "count",
                                         (*base.scope, ("threshold_scope", threshold_scope(text))), group))
            else:
                if len(counts) > 1 or any(len(c.predicates) > 1 for c in counts):
                    return tuple(dict.fromkeys(counts))
        if len(sections) > 1 and all(s.metric in METRIC_REGISTRY and (s.data_date or s.date_range)
                                     for _, s in sections):
            # Bind each independent predicate before combining operations. A high
            # and a low for different days must not become one stats request.
            goals = []
            for text, s in sections:
                for op in operations(text) or ("value",):
                    goal = Output.bound(s.metric, op, text, s)
                    if "实时" in question:
                        # A historical aggregate cannot discharge a realtime
                        # observation, even when the date and clock are equal.
                        if "实时" not in text and "历史" not in text or not s.slot:
                            return ()
                        channel = "realtime" if "实时" in text else "history"
                        goal = Output(goal.metric, goal.op, (*goal.scope, ("channel", channel)))
                    goals.append(goal)
            return tuple(dict.fromkeys(goals))
    if len(keys) == 1 and len(ops) > 1:
        slots = extract_slots(question)
        return tuple(Output.bound(keys[0], op, question, slots) for op in ops)
    guards = negation_context(question)
    if len(keys) > 1 and not ops and not any(x in guards for x in
            ("如果", "若", "或", "不要", "不查", "不用", "不看", "别看", "别查", "无需",
             "预测", "规则", "原因", "异常", "阈值", "超过", "低于")):
        if (any(x in question for x in ("和", "与", "及", "、", "分别", "同时"))
                or any(sep in question.rstrip("？?") for sep in ("？", "；", "?"))):
            slots = extract_slots(question)
            return tuple(Output.bound(k, "value", question, slots) for k in keys)
    return ()


def _complete(rows, window):
    bounds = window.get("date_range")
    if window.get("slot_window") or window.get("slot"):
        return False
    try:
        start, end = (date.fromisoformat(d) for d in (bounds or (window.get("date"),) * 2))
    except (TypeError, ValueError):
        return False
    if len(rows) != ((end - start).days + 1) * 96:
        return False
    seen = set()
    for row in rows:
        day = row.get("date", window.get("date") if not bounds else None)
        slot = row.get("slot")
        try:
            day = date.fromisoformat(day)
        except (TypeError, ValueError):
            return False
        if not (start <= day <= end and type(slot) is int and 1 <= slot <= 96) or (day, slot) in seen:
            return False
        seen.add((day, slot))
    return True


def prove(goal: Output, card: dict) -> str | None:
    """Return a reproducible fact sentence, never a model-authored check or claim."""
    table, facts = card.get("table") or {}, card.get("facts") or {}
    rows = table.get("rows") or []
    spec = (card.get("semantic") or {}).get("query_spec") or {}
    window = card.get("window") or {}
    if table.get("truncated") or not card.get("evidence_ids") or window.get("stale"):
        return None
    required = dict(goal.scope)
    if goal.op == "forecast":
        context = facts.get("forecast_context") or {}
        target = {k: required[k] for k in ("date", "slot", "experiment")}
        area = {k: v for k, v in required.items() if k not in target}
        if (card.get("status") != "ok" or facts.get("primary_metric") != goal.metric
                or context.get("target_slots") != [target["slot"]]
                or any(context.get(k) != v or window.get(k) != v for k, v in target.items())):
            return None
        for ev in card.get("evidence", []):
            if (ev.get("evidence_id") in card["evidence_ids"] and ev.get("certified")
                    and ev.get("metric") == goal.metric and ev.get("scope") == area and ev.get("window") == window):
                return card["answer"]
        return None
    channel = (facts.get("data_freshness") or {}).get("channel")
    if required.get("channel") and channel != required["channel"]:
        return None
    if channel == "realtime":
        if required.get("channel") != "realtime" or not window.get("completed") or facts.get("mode") != "current":
            return None
        spec = {**((card.get("semantic") or {}).get("filters") or {}), **spec, "metric": facts.get("metric")}
    if required.get("district") and any(spec.get(k) and not required.get(k) for k in ("street","grid_id")):
        return None
    for name, expected in goal.scope:
        if name == "channel":
            continue
        if name == "city":
            if any(spec.get(k) for k in ("district","street","grid_id","compare_districts")):
                return None
        else:
            actual = spec.get(name, window.get(name))
            if isinstance(actual, list):
                actual = tuple(actual)
            if actual != expected:
                return None
    if goal.predicates:
        tests = spec.get("bounds") or [(spec.get("op"), spec.get("threshold"))]
        if (card.get("status") == "ok" and spec.get("metric") == goal.metric
                and spec.get("count_of") == "grid_id" and not spec.get("group_by")
                and tuple(map(tuple, tests)) == goal.predicates and len(rows) == 1
                and isinstance(rows[0].get("grid_count"), (int, float))):
            return card["answer"]
        return None
    key = goal.metric
    if key != (facts.get("primary_metric") or spec.get("metric")):
        return None
    if card.get("status") == "empty" and not rows and goal.op == "value":
        # A certified single-point NULL proves only the absence of a reading.
        # An empty query, a failed read or another grid's NULL proves nothing.
        grid = required.get("grid_id")
        if (grid and required.get("date") and required.get("slot") and spec.get("intent") == "aggregate"
                and not spec.get("group_by") and any(
                    ev.get("evidence_id") in card["evidence_ids"] and ev.get("certified")
                    and ev.get("metric") == key and ev.get("scope", {}).get("grid_id") == grid
                    and all(ev.get("window", {}).get(k) == required[k] for k in ("date", "slot"))
                    and ev.get("coverage", {}).get("missing_point") is True for ev in card.get("evidence", [])
                )):
            return (f"{grid} {required['date']} 第 {required['slot']} 段的{METRIC_REGISTRY[key].label}"
                    "实测值缺失，无法判断是否为零。")
    if card.get("status") not in ("ok", "partial") or not rows:
        return None
    if not all(isinstance(r.get(key), (int, float)) and not isinstance(r[key], bool)
               and math.isfinite(r[key]) for r in rows):
        return None
    if goal.op == "value":
        return card["answer"]
    if goal.op == "sum" and len(rows) == 1 and not spec.get("group_by") and not spec.get("direction"):
        if spec.get("intent") in (None, "aggregate") and not window.get("slot"):
            return card["answer"]
    if goal.op in DIRECTION and spec.get("intent") == "ranking":
        if spec.get("direction") != DIRECTION[goal.op] or not rows[0].get("slot"):
            return None
        if window.get("date_range") and not rows[0].get("date"):
            return None
        return card["answer"]
    if not _complete(rows, window):
        return None
    definition = METRIC_REGISTRY[key]
    if goal.op == "sum":
        if key not in TIME_ADDITIVE:
            return None
        return f"{goal.label} {display_decimal(math.fsum(r[key] for r in rows)):,.2f} {definition.unit}。"
    choose = max if goal.op == "argmax" else min
    best = choose(rows, key=lambda r: r[key])
    count = sum(r[key] == best[key] for r in rows)
    note = f"（并列 {count} 个时段，列出一个）" if count > 1 else ""
    minutes = (best["slot"] - 1) * 15
    day = best.get("date") or window.get("date") or ""
    return (f"{goal.label}时段为 {day} {minutes//60:02d}:{minutes%60:02d}（第 {best['slot']} 段），"
            f"{best[key]:,} {definition.unit}{note}。")


def audit(goals, cards):
    facts, missing = {}, []
    for goal in goals:
        proof = next((s for card in cards if (s := prove(goal, card))), None)
        if proof:
            facts[goal] = proof
        else:
            missing.append(goal.label)
    return facts, missing


def _stat_line(goal, statement, answer) -> int | None:
    """A summary may put the date and metric in its heading. Require the
    operator, value and, for extrema, the exact window together in the item."""
    metric = METRIC_REGISTRY[goal.metric]
    if not metric.unit or metric.label not in answer:
        return None
    body = re.sub(r"(\d{4})年(\d{1,2})月(\d{1,2})日",
                  lambda m: f"{m[1]}-{m[2]:0>2}-{m[3]:0>2}", answer.replace(",", ""))
    dates = re.findall(r"\d{4}-\d\d-\d\d", statement)
    if any(day not in body for day in dates):
        return None
    quantities = re.findall(r"(?<![\d.])[\d.]+\s*" + re.escape(metric.unit), statement.replace(",", ""))
    if len(quantities) != 1:
        return None
    fields = re.findall(r"\d\d:\d\d|第\s*\d+\s*段", statement)
    if goal.op in DIRECTION and len(fields) != 2:
        return None
    for index, line in enumerate(body.split("\n")):
        for item in re.split(r"[。；]", line):
            if not any(term in item for term in TERMS[goal.op]):
                continue
            if goal.op in DIRECTION and len(dates) > 1 and dates[-1] not in item:
                continue
            compact = re.sub(r"\s+", "", item)
            value = re.escape(re.sub(r"\s+", "", quantities[0]))
            if re.search(r"(?<![\d.])" + value, compact) and all(re.sub(r"\s+", "", f) in compact for f in fields):
                return index
    return None


def _complete_stats(answer, facts):
    parts, extra = answer.split("\n"), []
    for goal, statement in facts.items():
        index = _stat_line(goal, statement, answer)
        if index is not None:
            if "并列" in statement and "并列" not in parts[index]:
                note = re.search(r"共\s*[\d,]+\s*个时段并列[^。]*。|（并列[^）]*）", statement)
                if note:
                    parts[index] = parts[index].rstrip("。") + "。" + note.group()
                else:
                    extra.append(statement)
            continue
        # An unverified date/slot must not survive alongside its correction.
        # Replace a standalone statistic, retaining other sentences and analysis.
        metric = METRIC_REGISTRY[goal.metric]
        measured = re.compile(r"\d\s*" + re.escape(metric.unit) + r"(?![a-zA-Z])") if metric.unit else None
        target = next((i for i, line in enumerate(parts) if measured
                       and operations(first := line.partition("。")[0]) == (goal.op,)
                       and len(measured.findall(first)) == 1), None)
        if target is not None:
            parts[target] = statement + parts[target].partition("。")[2]
            continue
        # A rejected numerical sentence can leave its heading alone. Fill
        # that gap in place, without replacing surrounding analysis.
        if goal.op == "sum":
            heading = next((i for i, line in enumerate(parts) if metric.label in line
                            and operations(line) == ("sum",) and metric.unit not in line
                            and not re.search(r"[。！？]", line)), None)
            if heading is not None:
                parts[heading] += "\n" + statement
                continue
        extra.append(statement)
    return re.sub(r"\n{3,}", "\n\n", "\n".join(parts)), extra


_GROUP_STATEMENT_PAIR = re.compile(
    r"([\u4e00-\u9fa5]{2,}(?:区|县|市))?([\u4e00-\u9fa5]{2,}(?:镇|街道|乡|园区|新区|开发区))"
    r"（([\d,]+(?:\.\d+)?)\s*[^（）]*）"
)


def _group_statement_covered(statement: str, answer: str) -> bool:
    """A grouped list already rendered as a table/list in the model reply must not be
    appended again as one long prose sentence by complete_reply."""
    pairs = _GROUP_STATEMENT_PAIR.findall(statement or "")
    if len(pairs) < 2:
        return False
    body = re.sub(r"\s+", "", (answer or "").replace(",", ""))
    if not body:
        return False
    for _district, short_name, number in pairs:
        compact_num = number.replace(",", "")
        if compact_num not in body:
            return False
        if short_name and short_name not in body:
            return False
    return True


def complete_reply(answer, facts):
    # Normalized evidence text is sufficient. Preserve the model's analysis;
    # never assume that citing a card means that its requested value is visible.
    lines = list(dict.fromkeys(facts.values()))
    if facts and all(g.op == "forecast" for g in facts):
        # Publish one paired/full breakdown per requested point, in request
        # order. A second phrasing of the measurements can mix denominators.
        commentary = [part for part in answer.split("\n\n") if part.strip()
                      and not part.rstrip().endswith((":", "："))
                      and not re.search(r"kW|\d{1,2}[:：]\d{2}", part, re.I)]
        return "\n".join([*lines, *commentary])
    if facts and all(g.predicates for g in facts):
        # Equal counts do not make different comparisons interchangeable.
        return "\n".join(lines)
    if facts and all(g.op == "value" and dict(g.scope).get("grid_id") and dict(g.scope).get("slot") for g in facts):
        # A collective assertion cannot be verified against one grid at a time.
        return "\n".join(lines)
    if answer and facts and all(g.op in TERMS for g in facts) and len({(g.metric, g.scope) for g in facts}) == 1:
        # complete_day describes the returned curve, not coverage of the
        # underlying observations. Do not publish a conclusion based on it.
        if "complete_day" in answer or re.search("非完整全天|未覆盖全天|不足全天", answer):
            answer = ""
        answer, lines = _complete_stats(answer, facts)
    if answer and all(g.op == "value" for g in facts):
        body = answer.replace(",", "")
        missing = []
        for goal, statement in facts.items():
            if _group_statement_covered(statement, answer):
                continue
            label = METRIC_REGISTRY[goal.metric].label
            value = statement.rstrip("。").partition("为 ")[-1].replace(",", "")
            if (not value or not any(label in line and value in line for line in body.splitlines())
                    or sum(other.metric == goal.metric for other in facts) > 1):
                missing.append(statement)
        lines = missing
    return "\n".join([s for s in (answer, *(v for v in lines if v not in answer)) if s])
