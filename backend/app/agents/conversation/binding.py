"""Validate proposed actions against the user's explicit constraints, before dispatch."""
from __future__ import annotations

from dataclasses import dataclass
import re

from app.agents.business.contracts import MODELS
from app.agents.lexicon import ExtractedSlots, coordinated_grid_ids, extract_slots, negation_context, point_slots
from app.agents.query.conditions import CITY_NAMES, parse_source_policy
from app.agents.runtime.execution import DataRequest, Scope, SourceConstraint
from app.agents.semantic.dimensions import normalize_district
from app.agents.semantic.metrics import ALL_GRID_TRAFFIC_UNAVAILABLE, TRAFFIC_METRICS, requires_all_grid_traffic
from app.agents.semantic.synonyms import mentioned_metrics


# These labels only associate explicit conditions with a proposed action. They
# never select a tool, make a read, or decide whether a model should be used.
_SUBJECTS = {
    "analyze_forecast_risk": re.compile(r"预测|盲测|风险|过载|排队"),
    "analyze_supply_gap": re.compile(r"供需|缺口|扩容|闲置"),
    "diagnose_fault_window": re.compile(r"故障|异常"),
    "compare_realtime_load": re.compile(r"实时|最新|同期"),
}
_REGION = ("district", "street", "grid_id")
_READ_DENIAL = re.compile(
    r"(?:先别|不要|不用|无需|禁止|别|停止|不再|不)\s*(?:再|重新?|去|另|新|额外|继续)*"
    r"(?:从\s*(?:数据库|库里?)\s*)?(?:查询|查(?!看|询)|读取|读(?!取)|取数|调库|访问数据|连(?:接)?(?:数据库|库))"
    r"(?!\s*(?:hbase|mysql|hive))", re.I)
_EVIDENCE_ONLY = re.compile(
    r"(?:仅|只)(?:根据|基于|用|看|引用)(?:刚才|上次|已有|现有|上述|这张卡|历史结果)|为什么不用\s*(?:hbase|mysql|hive)", re.I)


def _subject(text):
    names = [name for name, pattern in _SUBJECTS.items() if pattern.search(text)]
    if "analyze_forecast_risk" in names and "compare_realtime_load" in names and "实时" not in text:
        names.remove("compare_realtime_load")  # A latest forecast still refers to the forecast channel.
    if len(names) == 1:
        return names[0]
    if not names and ("历史" in text or mentioned_metrics(text)):
        return "query_data"
    return None


def _parts(text):
    for part in re.split(r"[，,。；;？?！!+＋\n]|以及|同时", text):
        # Split conjunctions only between independently named business objects.
        # A street name, a list of districts, or a list of hours stays intact.
        start = 0
        for sep in re.finditer(r"[和与及、]", part):
            left = part[start:sep.start()]
            a, b = _subject(left), _subject(part[sep.end():])
            if a and b and a != b:
                yield left
                start = sep.end()
        if part[start:].strip():
            yield part[start:]


class UnsupportedGoal(ValueError):
    """Permanent capability boundary. A different tool cannot supply this population."""


@dataclass(frozen=True)
class BoundGoal:
    request: DataRequest
    question: str
    slots: ExtractedSlots
    source: SourceConstraint


class TurnBounds:
    def __init__(self, text, street_cache):
        self.text = text
        self.street_cache = street_cache
        self.slots = extract_slots(text, street_cache=street_cache)
        self.no_reads = bool(_EVIDENCE_ONLY.search(text))
        self.denied = set()
        self.parts = {}
        for part in _parts(text):
            denial = _READ_DENIAL.search(negation_context(part))
            if denial:
                target = _subject(part[denial.end():])
                if target and "库" not in part:
                    self.denied.add(target)
                else:
                    self.no_reads = True
            elif subject := _subject(part):
                self.parts.setdefault(subject, []).append(part)
        if self.denied and not self.parts:
            self.no_reads = True
        self.local_sources = {}

    def source_policy(self):
        policy = SourceConstraint.model_validate(parse_source_policy(self.text))
        # A source explicitly attached to a historical clause cannot also be
        # required of a separately requested live or forecast observation.
        if policy.required and len(self.parts) > 1:
            owners = [name for name, parts in self.parts.items()
                      if any(policy.required in part.lower() for part in parts)]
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
        if name in self.denied or (name == "query_data" and _subject(spec.objective) in self.denied):
            raise PermissionError("按本轮要求，未读取指定排除的业务数据。")

        text, slots = self.text, self.slots
        if len(self.parts) > 1 or self.denied:
            parts = self.parts.get(name, [])
            if len(parts) == 1:
                part = parts[0]
                local = extract_slots(part, street_cache=self.street_cache)
                # A shared prefix can name the location once for several goals.
                if any(getattr(local, k) for k in _REGION) or "全市" in part or not slots.district:
                    text, slots = part, local
        if requires_all_grid_traffic(text) or requires_all_grid_traffic(spec.objective):
            wanted = set(mentioned_metrics(spec.objective))
            other_metrics = set(mentioned_metrics(text)) - TRAFFIC_METRICS
            if not wanted or not wanted <= other_metrics or requires_all_grid_traffic(spec.objective):
                raise UnsupportedGoal(ALL_GRID_TRAFFIC_UNAVAILABLE)
        if not history.confirmed_city:
            spec.scope = _scope(name, spec, text, slots)
        return BoundGoal(spec, text, slots, self.local_sources.get(name, policy))


def _scope(name, spec, text, slots):
    scope = spec.scope
    local = any(getattr(slots, k) for k in _REGION)
    if scope.district.lower() in CITY_NAMES:
        if local or scope.street or scope.grid_id:
            raise ValueError("全市请求与局部查询范围冲突，请核实地区。")
        scope.district = ""
    if not local and re.search("全市|全上海", text) and any(getattr(scope, k) for k in _REGION):
        raise ValueError("原问明确查询全市范围，不能附带局部行政区、街镇或网格筛选。")
    # General queries already reconcile their metric, predicates and optional
    # district lists with the original question in the semantic compiler.
    if name == "query_data":
        return scope
    values = scope.model_dump(exclude_unset=True)
    expected = {k: getattr(slots, k) for k in _REGION}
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
    if slots.data_date:
        expected["date"] = slots.data_date
    if (name == "diagnose_fault_window" and slots.slot_window
            and (not scope.slot_window or extract_slots(text.replace("故障窗口", "")).slot_window)):
        # An unqualified named fault window is a default, not an explicit range.
        expected["slot_window"] = list(slots.slot_window)
    if name == "analyze_forecast_risk" and slots.slot and not spec.references:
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
