"""Validate proposed actions against the user's explicit constraints, before dispatch."""
from __future__ import annotations

from dataclasses import dataclass, replace
import re

from app.agents.business.contracts import MODELS, LoadComparison
from app.agents.conversation.pending_offer import is_short_affirm
from app.agents.conversation.delivery import delivered, triggered
from app.agents.lexicon import (
    ExtractedSlots, coordinated_grid_ids, extract_slots, is_city_scope, negation_context, point_slots,
)
from app.agents.query.conditions import (
    CITY_NAMES, READ_DENIAL, UnsupportedGoal, check_partition, clauses, coordinates, parse_source_policy, realtime_point,
    scoped_sections, subject,
)
from app.agents.runtime.execution import DataRequest, Scope, SourceConstraint
from app.agents.semantic.dimensions import normalize_district
from app.agents.semantic.metrics import ALL_GRID_TRAFFIC_UNAVAILABLE, TRAFFIC_METRICS, requires_all_grid_traffic
from app.agents.semantic.synonyms import mentioned_metrics


_REGION = ("district", "street", "grid_id")
_EVIDENCE_ONLY = re.compile(
    r"(?:仅|只)(?:根据|基于|用|看|引用)(?:刚才|上次|已有|现有|上述|这张卡|历史结果)|为什么不用\s*(?:hbase|mysql|hive)", re.I)
_IF = re.compile(r"(?:如果|若|假如)([^，,。；;？?]{1,40}?)(?:[，,]|则|才|再)|(?:有差异|不一致)时")
_RECONCILE_EXPLICIT = re.compile(
    r"对\s*[账帐撞]|交叉验证|核验两库|"
    r"(?:双库|两库|双引擎|双数据源|两个?数据源|两个?数据库)(?:的)?(?:核验|核对|比对|对比|对照|验证|校验|检查)"
)
_RECONCILE_CONSISTENCY = re.compile(r"核对|是否一致|是否相同|一致性|核验|比对|对比|对照|验证|校验")
_RECONCILE_CANCEL = re.compile(
    r"(?:不要|不用|无需|无须|不需要|别|取消|不做|停止|先别)\s*(?:再|做|进行|跑|用)?\s*"
    r"(?:双库|两库|双引擎)?\s*(?:对\s*[账帐撞]|核对|交叉验证|核验两库|比对|对比)"
)


@dataclass(frozen=True)
class BoundGoal:
    name: str
    request: DataRequest
    question: str
    slots: ExtractedSlots
    source: SourceConstraint


@dataclass(frozen=True)
class _Target:
    name: str
    text: str
    slots: ExtractedSlots


class TurnBounds:
    def __init__(self, text, street_cache):
        self.text = text
        self.forecast_edit = {}
        self.slots = extract_slots(text, street_cache=street_cache)
        self.no_reads = bool(_EVIDENCE_ONLY.search(text))
        self.denied = set()
        self.parts: dict[str, list[_Target]] = {}
        condition = _IF.search(text)
        self.when = condition.group() if condition else ""
        tail = text[condition.end():].strip("，。？ ") if condition else ""
        self.then = ("common" if "共同" in tail else subject(tail)) if tail else None
        parts = list(clauses(text, street_cache))
        self.sections = scoped_sections(text, parts)
        for part, local in parts:
            denial = READ_DENIAL.search(negation_context(part))
            if denial:
                target = subject(part[denial.end():])
                if target and "库" not in part:
                    self.denied.add(target)
                else:
                    self.no_reads = True
            elif name := subject(part):
                # A metric alone can qualify the preceding request, as in
                # "预测与实际负荷". Only an independently scoped query counts.
                if name == "query_data" and not (local.metric and (
                        "历史" in part or is_city_scope(part, local) or local.district or local.grid_id
                        or local.data_date or local.date_range or local.slot or local.slot_window)):
                    continue
                if (not any(getattr(local, k) for k in _REGION) and not is_city_scope(part, local)
                        and not self.slots.compare_districts):
                    local = replace(local, **{k: getattr(self.slots, k) for k in _REGION})
                self.parts.setdefault(name, []).append(_Target(name, part, local))
        if self.denied and not self.parts:
            self.no_reads = True
        self.local_sources = {}
        named_pair = bool(
            (re.search("mysql", text, re.I) and re.search("hive", text, re.I))
            or re.search(r"双库|两库|双引擎|双数据源|两个?数据源|两个?数据库", text)
        )
        # "对账 / 交叉验证 / 核验两库" are explicit reconciliation requests by
        # themselves. A looser "核对 / 是否一致" still needs a named source pair
        # or "双库/两库" so an ordinary verification request is not forced into
        # a two-engine read.
        requested = bool(
            _RECONCILE_EXPLICIT.search(text)
            or (_RECONCILE_CONSISTENCY.search(text) and named_pair)
        )
        self.pair = bool(not self.no_reads and requested and not _RECONCILE_CANCEL.search(text))

    def missing(self, cards) -> list[str]:
        if self.no_reads:
            return []
        if self.slots.compare_districts and not self.when and set(self.parts) <= {"query_data"}:
            shown = set()
            for card in cards:
                if card.get("status") != "ok" or not card.get("evidence_ids"):
                    continue
                shown.update(e["scope"].get("district") for e in card["evidence"])
                shown.update(row.get("district") for row in (card.get("table") or {}).get("rows", []))
            return [d + "的比较数据" for d in self.slots.compare_districts if d not in shown]
        if self.when:
            if not self.then or not triggered(self.when, cards):
                return []
            if self.then == "common":
                return [] if any(c["status"] == "ok" and c["facts"].get("common_only") for c in cards) else ["固定共同网格复算"]
            targets = self.parts.get(self.then, [])
        else:
            targets = [item for group in self.parts.values() for item in group]
            if len(targets) < 2 or set(self.parts) == {"query_data"} or re.search("如果|若|或|任选", self.text):
                return []
        return [item.text for item in targets if not any(delivered(item, card) for card in cards)]

    def source_policy(self):
        policy = SourceConstraint.model_validate(parse_source_policy(self.text, pair=self.pair))
        # A source explicitly attached to a historical clause cannot also be
        # required of a separately requested live or forecast observation.
        if (policy.required or policy.preferred) and len(self.parts) > 1:
            owners = [name for name, parts in self.parts.items()
                      if any(parse_source_policy(part.text).get("required" if policy.required else "preferred")
                             == (policy.required or policy.preferred) for part in parts)]
            if len(owners) == 1:
                self.local_sources[owners[0]] = policy
                return SourceConstraint(exclude=policy.exclude)
        return policy

    def bind(self, call, history, policy):
        name, args = call.tool, call.arguments
        raw = args.get("scope")
        if (isinstance(raw, dict) and isinstance(raw.get("city"), str)
                and raw["city"].strip().lower() in CITY_NAMES and not raw.get("district")):
            raw = dict(raw)
            raw["district"] = raw.pop("city").strip()
            args = {**args, "scope": raw}
        spec = MODELS.get(name, DataRequest).model_validate(args)
        history.check_selection([r.result_id for r in spec.references])
        if self.no_reads and (name == "query_data" or not spec.references):
            raise PermissionError("按本轮要求未读取新数据，可指定已查询的结果继续分析。")
        if name in self.denied or (name == "query_data" and subject(spec.objective) in self.denied):
            raise PermissionError("按本轮要求，未读取指定排除的业务数据。")
        if self.then and (self.then == name or self.then == getattr(spec, "sample_policy", None)):
            if not triggered(self.when, history.cards.values()):
                raise PermissionError("尚无证据表明后续查询的条件成立。")

        text, slots = self.text, self.slots
        parts = self.parts.get(name, [])
        matched_section = None
        if name == "query_data" and len(self.sections) > 1:
            # A compound question split into independent data queries: hand each
            # delegation only its matching clause so a sub-agent cannot plan or
            # duplicate the sibling clause from the full original question.
            matched_section = self._match_section(spec)
            if matched_section:
                text, slots = matched_section
        if matched_section is None and len(parts) > 1 and name != "query_data":
            # Match each proposed tuple as a whole, never a cross product of
            # all districts and times mentioned anywhere in the question.
            candidates = []
            for part in parts:
                try:
                    scope = _scope(name, spec, part.text, part.slots)
                except ValueError:
                    continue
                candidates.append((scope, part))
            if not candidates or any(s != candidates[0][0] for s, _ in candidates):
                raise ValueError("请逐项对应原问中的地区、日期和时段。")
            parts = [candidates[0][1]]
        if matched_section is None and len(parts) == 1 and (len(self.parts) > 1 or self.denied or len(self.parts[name]) > 1):
            text, slots = parts[0].text, parts[0].slots
        if name == "query_data" and len(parts) <= 1:
            check_partition(text)
        if requires_all_grid_traffic(text) or requires_all_grid_traffic(spec.objective):
            wanted = set(mentioned_metrics(spec.objective))
            other_metrics = set(mentioned_metrics(text)) - TRAFFIC_METRICS
            if not wanted or not wanted <= other_metrics or requires_all_grid_traffic(spec.objective):
                raise UnsupportedGoal(ALL_GRID_TRAFFIC_UNAVAILABLE)
        # Bind the channel once, before tool authorization and dispatch. An
        # observation unambiguously identified as realtime cannot use historical SQL.
        policy = self.local_sources.get(name, policy)
        live = realtime_point(text, slots) if name in ("query_data", "compare_realtime_load") else None
        if live and len(mentioned_metrics(self.text)) == 1:
            if name == "query_data":
                if spec.references or "realtime" not in policy.allowed() or "realtime" in spec.source.exclude:
                    raise PermissionError("该读数要求实时来源，当前授权或引用无法满足。")
                name = "compare_realtime_load"
                spec = LoadComparison(objective=spec.objective, scope=spec.scope,
                                      source=SourceConstraint(exclude=spec.source.exclude), metric=live)
            elif not spec.references:
                spec.metric = live
        if not history.confirmed_city:
            spec.scope = _scope(name, spec, text, slots)
        if name == "compare_realtime_load":
            if (spec.sample_policy == "common" and history.conditions.get("sample_policy") != "common"
                    and not is_short_affirm(self.text) and not re.search("共同|都有记录|交集|固定样本|同一批|复算", self.text)):
                spec.sample_policy, spec.check_coverage = "daily", False
            if not spec.references and not (spec.scope.slot_window or spec.scope.date_range):
                if "最新" in text and not (slots.slot or slots.slot_window):
                    spec.window_mode, spec.scope.date, spec.scope.slot = "latest", slots.data_date, None
                elif slots.slot and "实时" in text and "最新" not in text:
                    spec.window_mode = "fixed"
        if name == "analyze_forecast_risk":
            edit = self.forecast_edit
            if (edit and spec.experiment == edit["experiment"] and not spec.references and spec.method == "series"
                    and spec.slot_role == "target" and not (spec.scope.slot_window or spec.scope.date_range)):
                slot = edit["scope"].get("slot", spec.scope.slot)
                if slot not in edit["points"]:
                    raise ValueError("请为每个指定的预测时点分别提供对应的目标时段。")
                spec.scope = Scope.model_validate({**edit["scope"], "slot": slot})
            elif (history.conditions.get("experiment") and not slots.metric and any(getattr(slots, k) for k in _REGION)
                  and not re.search("滚动|盲测|日前|模式|实验", self.text)):
                spec.experiment = history.conditions["experiment"]
        return BoundGoal(name, spec, text, slots, policy)

    def _match_section(self, spec):
        """Bind one query_data proposal to a unique clause when its metric/scope is unambiguous."""
        from app.agents.conversation.delivery import metrics as _metrics

        objective = str(getattr(spec, "objective", "") or "")
        obj_metrics = set(_metrics(objective))
        scope = getattr(spec, "scope", None)
        metric_matches = []
        for section_text, section_slots in self.sections:
            section_metrics = set(_metrics(section_text))
            if obj_metrics and section_metrics and (obj_metrics & section_metrics):
                metric_matches.append((section_text, section_slots))
        if len(metric_matches) == 1:
            return metric_matches[0]
        if len(metric_matches) > 1:
            return None
        district = getattr(scope, "district", "") if scope is not None else ""
        street = getattr(scope, "street", "") if scope is not None else ""
        grid = getattr(scope, "grid_id", "") if scope is not None else ""
        if district or street or grid:
            scope_matches = [
                (section_text, section_slots) for section_text, section_slots in self.sections
                if (district and section_slots.district == district)
                or (street and section_slots.street == street)
                or (grid and section_slots.grid_id == grid)
            ]
            if len(scope_matches) == 1:
                return scope_matches[0]
        return None


def historical_point(text, slots):
    return (bool(slots.slot or re.search(r"\d{1,2}\s*[:：点时]|第\s*\d+\s*段", text))
            and not re.search(r"实时|最新|当前|刚完成|现在|此刻|同期|同一时段|前[一二三四五六七1-7][天日]|往常|过去|共同网格|共同样本|六天都有|对比|比较|各日|有效网格", text))


def _scope(name, spec, text, slots):
    scope = spec.scope
    local = any(getattr(slots, k) for k in _REGION)
    if scope.district.lower() in CITY_NAMES:
        if local or scope.street or scope.grid_id:
            raise ValueError("全市请求与局部查询范围冲突，请核实地区。")
        scope.district = ""
    if not local and is_city_scope(text, slots) and any(getattr(scope, k) for k in _REGION):
        raise ValueError("原问明确查询全市范围，不能附带局部行政区、街镇或网格筛选。")
    # General queries already reconcile their metric, predicates and optional
    # district lists with the original question in the semantic compiler.
    if name == "query_data":
        return scope
    values = scope.model_dump(exclude_unset=True)
    expected = {k: v for k, v in coordinates(slots).items() if k in _REGION or k == "date"}
    if scope.district:
        values["district"] = normalize_district(scope.district) or scope.district
    if slots.compare_districts:
        if values.get("district") not in slots.compare_districts:
            raise ValueError("请将各业务目标分别对应到明确的行政区。")
        expected["district"] = values["district"]
    grids = coordinated_grid_ids(text)
    if grids:
        if scope.grid_id not in grids:
            raise ValueError("请将各业务目标分别对应到明确的网格。")
        expected["grid_id"] = scope.grid_id
    if (name == "diagnose_fault_window" and slots.slot_window
            and (not scope.slot_window or extract_slots(text.replace("故障窗口", "")).slot_window)):
        # An unqualified named fault window is a default, not an explicit range.
        expected["slot_window"] = list(slots.slot_window)
    if slots.slot and not spec.references and (
            name == "analyze_forecast_risk" or name == "compare_realtime_load" and "实时" in text):
        points = point_slots(text)
        if points and len(points) > 1:
            if scope.slot not in points:
                raise ValueError("请为每个指定的预测时点分别提供对应的目标时段。")
        else:
            expected["slot"] = slots.slot
    for key, value in expected.items():
        if not value:
            continue
        if values.get(key) and values[key] != value:
            raise ValueError("查询范围与原问明确的地区、日期或时段不一致。")
        values[key] = value
    return Scope.model_validate(values)
