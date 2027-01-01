"""The main agent observes actual outcomes between decisions. Concurrency is per decision."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time

from pydantic import ValidationError

from app.agents.formatting import display_decimal
from app.agents.business import BUSINESS_GUIDE, run_business
from app.agents.business.contracts import MODELS
from app.agents.conversation.binding import TurnBounds, historical_point
from app.agents.conversation.delivery import Output, audit, complete_reply, explicit_outputs, metrics
from app.agents.conversation.forecast_comparison import compare_forecast_errors, forecast_mode_edit, requested_point_comparison
from app.agents.conversation.history import History
from app.agents.conversation.model import Answer, Clarify, DECISION, Decisions, Invocation, MAIN
from app.agents.conversation.offline import question_for_user, shortcut
from app.agents.conversation.pending_offer import (
    build_common_grid_offer,
    is_short_affirm,
    is_short_reject,
    valid_offer,
)
from app.agents.data_agent import run_data, local_conditions
from app.agents.chart import slot_to_time_label
from app.agents.evidence.verify import _CURVE_CLAIM, _SUPERLATIVE_RE, checked_reply_detail, has_empirical_claim
from app.agents.evidence.report import _format_value, verify_and_build_output
from app.agents.llm import FALLBACK_NOTICE
from app.agents.lexicon import (
    VALID_DATE_MAX, VALID_DATE_MIN, extract_slots, is_city_scope, normalize_calendar_day,
)
from app.agents.query.sql import static_dimensions
from app.agents.query.conditions import (
    OutsideCoverage, UnsupportedGoal, default_observation_day, repair_observation_day, realtime_point, requested_partition,
)
from app.agents.runtime.execution import AuthorizedPorts, SourceConstraint, new_id
from app.agents.runtime.observability import (
    clean_thought, public_arguments, summarize_arguments, summarize_main_decision, tool_label, turn_parent, turn_subtask,
)
from app.agents.semantic.metrics import METRIC_REGISTRY
from app.agents.semantic.dsl import describe_bounds
from app.agents.tools import build_default_tool_registry
from app.schemas.chat import ChatTurnData, ChatOutput, ClarifyPayload, Progress

logger = logging.getLogger(__name__)
INTERPRETATION = re.compile(r"分析|解释|建议|为什么|原因|解读")
PUBLISHED = {"ok", "empty", "partial"}
TITLES = {"query_data":"查询业务数据", "compare_realtime_load":"对比负荷与同期",
          "analyze_forecast_risk":"核对预测风险", "diagnose_fault_window":"核对故障与缺测",
          "analyze_supply_gap":"评估供需", "analyze_curve":"分析已有曲线"}


_TRANSIENT_PRE_EXEC_CODES = frozenset({
    "INVALID_TASK", "MISSING_SCOPE", "EMPTY_SQL", "AST_REJECTED", "BIND_REJECTED",
})
_DANGLING_LEAD_RE = re.compile(r"^(?:需要说明|补充说明|需要注意的是|注意|该值|这一数值|以上|其中|另外|此外|注[：:])")


_FOLLOWUP_MARKERS = re.compile(
    r"呢|该[区市县镇街个]|这个|这次|这里|这些|这[些个]?|那[个次里天些]?|上面|上述|前面|刚才|上次|之前|先前|"
    r"同样|照旧|继续|再[看查问画做]?|换成|改为|改成|换|它们|其中|还有|另外|同一|同上|对比|相比|比上|接着|根据这"
)


def _is_self_contained(question: str, bounds: TurnBounds) -> bool:
    """A new independent question names its own metric and anchor (date/scope) without anaphora.
    Such a turn must not inherit the previous turn's active conditions, statistics or results."""
    if not metrics(question):
        return False
    slots = bounds.slots
    anchored = bool(
        slots.data_date or slots.date_range or slots.slot or slots.slot_window
        or slots.district or slots.street or slots.grid_id
        or "全市" in question or "上海市" in question or "上海" in question
    )
    if not anchored:
        return False
    return not _FOLLOWUP_MARKERS.search(question)


def _parens_balanced(text: str) -> bool:
    pairs = {"(": ")", "（": "）", "[": "]", "【": "】"}
    closers = set(pairs.values())
    stack: list[str] = []
    for ch in text:
        if ch in pairs:
            stack.append(pairs[ch])
        elif ch in closers:
            if not stack or stack.pop() != ch:
                return False
    return not stack


def _partial_reply_acceptable(
    kept_text: str,
    original_text: str,
    refs: list[dict],
    matched_ref_ids: set[str],
) -> bool:
    if not kept_text or not (has_empirical_claim(kept_text) or _CURVE_CLAIM.search(kept_text)):
        return False
    if not _parens_balanced(kept_text):
        return False
    # If the original opening sentence was dropped, never keep an orphaned anaphoric continuation.
    orig_first = re.split(r"[。！？\n]", original_text.strip(), maxsplit=1)[0].strip()
    if orig_first and orig_first not in kept_text and _DANGLING_LEAD_RE.match(kept_text.lstrip()):
        return False
    # Every ok/partial ref (and focus) must have at least one matched claim in kept_text.
    required_refs = [r for r in refs if r.get("status", "ok") in ("ok", "partial")]
    for r in required_refs:
        r_ids = {str(x) for x in (r.get("result_id"), *(r.get("evidence_ids") or [])) if x}
        if r_ids and not (r_ids & matched_ref_ids):
            return False
    # For ranking cards, require 100% of ranked row entities to survive (prevents B3/T04 truncated rankings).
    for r in required_refs:
        facts = r.get("facts") or {}
        if facts.get("fault_window") or "current_value" in facts:
            # A clipped measurement can retain only coverage notes and lose the reading.
            return False
        if facts.get("forecast_context"):
            # Coverage counts alone cannot substitute for the prediction and error.
            return False
        spec = r.get("query_spec") or (r.get("semantic") or {}).get("query_spec") or {}
        rows = (r.get("table") or {}).get("rows") or r.get("rows") or []
        if spec.get("intent") == "ranking" and rows:
            for row in rows:
                name = row.get("street") or row.get("district") or row.get("grid_id")
                if name and str(name) not in kept_text:
                    return False
    return True


def _verified_summaries(refs: list[dict]) -> str:
    """Keep distinct readings in one sentence only for the same certified point."""
    summaries = [r["answer"] for r in refs if r.get("answer")]
    first = refs[0]
    if (len(summaries) == len(refs) > 1 and first.get("window", {}).get("slot")
            and first["window"].get("date") and all(
                r["status"] == "ok" and r["facts"].get("single_value") is not None
                and (r.get("semantic") or {}).get("certified")
                and r.get("window") == first["window"] and r.get("sources") == first.get("sources")
                and r["semantic"].get("filters") == (first.get("semantic") or {}).get("filters")
                and r["answer"].count("。") == 1 and r["answer"].endswith("。") for r in refs)):
        head, _, _ = summaries[0].rpartition("的")
        if head and all(s.startswith(head + "的") for s in summaries):
            return head + "的" + "，".join(s[len(head)+1:-1] for s in summaries) + "。"
    return "\n".join(summaries)


def _commentary(draft: str, verified: str) -> str:
    """An explanation loses its meaning if an assumption or qualification is dropped."""
    text = draft.strip()
    if (not text or text != verified.strip() or _SUPERLATIVE_RE.search(text)
            or not _parens_balanced(text) or re.search(r"\d", text)):
        return ""
    return text


def _disclose_measurement_basis(answer: str, cards: list[dict]) -> str:
    """Keep sample definitions and replay limits visible even in a short summary."""
    additions = []
    for card in cards:
        facts = card["facts"]
        spec = (card.get("semantic") or {}).get("query_spec") or {}
        if (note := facts.get("population_note")) and note not in answer:
            additions.append(note + "。")
        dimension = facts.get("tie_dimension")
        if dimension and facts.get("tie_count", 0) > 1:
            rows = (card.get("table") or {}).get("rows") or []
            if "并列" not in answer or not all(str(r.get(dimension)) in answer for r in rows):
                additions.append(card["answer"])
        bounds = spec.get("date_range")
        if (len(cards) == 1 and bounds and spec.get("intent") == "ranking"
                and "slot" in spec.get("group_by", []) and spec.get("top_n", 1) > 1):
            interval = " 至 ".join(bounds)
            if not answer.startswith(interval):
                answer = interval + "\n" + answer
        if facts.get("curve") and facts.get("partial_slot_count") is None:
            additions.extend(n for n in card["limitations"] if "逐网格" in n and n not in answer)
        if "common_only" in facts:
            if facts["common_only"]:
                if ("observed_current_value" in facts and "observed_baseline_value" in facts
                        and len(cards) == 1):
                    now, base = (_format_value(facts[k], facts["unit"]) for k in
                                 ("observed_current_value", "observed_baseline_value"))
                    if not all(x.replace(",", "") in answer.replace(",", "") for x in (now,base)):
                        pct = facts.get("observed_change_pct")
                        change = f"，变化 {display_decimal(pct):+.2f}%" if pct is not None else ""
                        additions.append(f"按各日有记录的网格合计，观测值 {now}，同期均值 {base}{change}。")
            elif "按各日有记录的网格合计" not in answer:
                additions.append("统计口径为按各日有记录的网格合计。")
            if facts.get("same_keys") is False and "缺测" not in answer:
                additions.append("各日有效网格不同，缺测可能影响对比。")
        if (facts.get("data_freshness") or {}).get("channel") == "realtime" and "回放" not in answer:
            additions.extend(note for note in card["limitations"] if "回放" in note)
    return "\n".join(dict.fromkeys([answer, *additions]))


def _short_md(date_str: str) -> str:
    m = re.fullmatch(r"\d{4}-(\d{2})-(\d{2})", str(date_str or "")[:10])
    return f"{int(m.group(1))}/{int(m.group(2))}" if m else str(date_str or "")[:10]


def _concise_query_title(objective: str, ev: dict) -> str:
    """Build a concise (<=24 chars) structured title from verified evidence metadata."""
    sem = ev.get("semantic") if isinstance(ev.get("semantic"), dict) else {}
    qspec = sem.get("query_spec") if isinstance(sem.get("query_spec"), dict) else {}
    metric_key = str(qspec.get("metric") or ev.get("metric") or "")
    mdef = METRIC_REGISTRY.get(metric_key)
    scope = ev.get("scope") if isinstance(ev.get("scope"), dict) else {}
    window = ev.get("window") if isinstance(ev.get("window"), dict) else {}
    if mdef or metric_key in ("predicted_kw", "predicted_charge_load_kw"):
        mlabel = mdef.label if mdef else "预测负荷"
        cmp_districts = qspec.get("compare_districts") or []
        if isinstance(cmp_districts, list) and len(cmp_districts) >= 2:
            place = "/".join(str(d).replace("新区", "").replace("区", "") for d in cmp_districts[:2])
        else:
            place = str(scope.get("grid_id") or scope.get("street") or scope.get("district") or "全市")
        dr = window.get("date_range") or qspec.get("date_range")
        if isinstance(dr, (list, tuple)) and len(dr) == 2:
            when = f"{_short_md(dr[0])}-{_short_md(dr[1])}"
        elif window.get("date"):
            when = _short_md(window["date"])
        else:
            when = ""
        if window.get("slot") is not None:
            try:
                t_lbl = slot_to_time_label(int(window["slot"]))
                when = f"{when} {t_lbl}".strip()
            except (TypeError, ValueError):
                pass
        intent = str(qspec.get("intent") or "")
        suffix = ""
        if intent == "ranking":
            top_n = qspec.get("top_n")
            if by := qspec.get("partition_by"):
                group = "每日" if by == ["date"] else "各区"
                entity = "网格" if "grid_id" in qspec["group_by"] else "街镇" if "street" in qspec["group_by"] else "行政区"
                end = "最低" if qspec.get("direction") == "ASC" else "最高"
                return f"{group}{entity}{mlabel}{end} {top_n} 名"
            elif top_n == 1:
                suffix = "最低" if qspec.get("direction") == "ASC" else "最高"
            elif top_n:
                suffix = f"Top{top_n}"
            else:
                suffix = "排名"
        elif intent == "compare":
            suffix = "对比"
        elif intent == "filter" and qspec.get("count_of") == "grid_id":
            bounds = qspec.get("bounds") or [(qspec.get("op"), qspec.get("threshold"))]
            suffix = describe_bounds(bounds, mdef.unit) if mdef and qspec.get("threshold") is not None else "阈值网格数"
        elif ev.get("kind") == "curve" or qspec.get("group_by") == ["slot"]:
            suffix = "分时曲线"
        elif qspec.get("group_by") == ["date"]:
            suffix = "日走势"
        candidate = f"{place} {when} {mlabel}{suffix}".strip()
        candidate = re.sub(r"\s+", " ", candidate)
        if len(candidate) <= 24:
            return candidate
        # Drop date prefix if slightly long so place + metric + suffix stays intact
        compact = f"{place}{mlabel}{suffix}".strip()
        if len(compact) <= 24:
            return compact
        return compact[:23] + "…"
    text = " ".join((objective or "").split()).strip()
    if len(text) <= 24:
        return text or "数据查询"
    head = re.split(r"[，。；,;]", text, maxsplit=1)[0].strip()
    if 4 <= len(head) <= 24:
        return head
    return text[:23].rstrip("，。；,;、 ") + "…"


def _query_call_signature(spec, source, context: dict, street_cache=None) -> str:
    """Canonical signature for detecting rephrased retries of a timed-out/unavailable query_data call."""
    slots = extract_slots(spec.objective, street_cache=street_cache)
    scope = {k: v for k, v in spec.scope.model_dump(exclude_defaults=True).items() if v not in (None, "", [])}
    merged: dict[str, object] = {
        k: v for k, v in (context or {}).items()
        if k in ("district", "street", "grid_id", "date", "date_range", "slot", "slot_window",
                 "metric", "intent", "group_by", "partition_by", "top_n", "direction", "op", "threshold", "count_of", "compare_districts")
        and v not in (None, "", [])
    }
    for key, val in (
        ("district", slots.district), ("street", slots.street), ("grid_id", slots.grid_id),
        ("date", slots.data_date), ("date_range", list(slots.date_range) if slots.date_range else None),
        ("slot", slots.slot), ("slot_window", list(slots.slot_window) if slots.slot_window else None),
        ("metric", slots.metric), ("top_n", slots.top_n), ("op", slots.op), ("threshold", slots.threshold),
        ("partition_by", requested_partition(spec.objective)),
        ("count_of", slots.count_of), ("compare_districts", list(slots.compare_districts) if slots.compare_districts else None),
    ):
        if val not in (None, "", []):
            merged[key] = val
    merged.update(scope)
    if merged.get("date_range"):
        merged.pop("date", None)
    sig: dict[str, object] = {
        "allowed": sorted(source.allowed()),
        "preferred": source.preferred,
        "refs": [(r.result_id, r.use) for r in spec.references],
        "cond": merged,
    }
    # For open NL2SQL (no standard metric extracted), keep normalized objective/requirements to prevent collisions.
    if not merged.get("metric"):
        sig["objective"] = re.sub(r"\s+", "", spec.objective).lower()
        sig["requirements"] = [re.sub(r"\s+", "", r.text).lower() for r in spec.requirements]
    return json.dumps(sig, sort_keys=True, ensure_ascii=False, default=str)


class Turn:
    def __init__(self, owner, budget, request, emit):
        self.owner, self.b, self.emit = owner, budget, emit
        self.started = time.monotonic()
        self.history = History(request, budget, owner.ports)
        self.decide = Decisions(owner, budget)
        self.offline = not self.decide.available
        self.bounds = TurnBounds(self.history.question, owner.street_cache)
        self.fresh_topic = _is_self_contained(self.history.question, self.bounds)
        self.no_reads = self.bounds.no_reads
        self.progress = {}
        self.seen = set()
        self.inflight = set()
        self.goals = () if self.no_reads else explicit_outputs(self.history.question, self.bounds.sections)
        self.order = {}
        self.receipts = set()
        self.unavailable = []
        self.failed_query_sigs: set[str] = set()
        self.realtime_mismatch: list[tuple[dict, dict]] = []
        self.guard_notes: list[str] = []
        self.unmet = []
        self.transient_cards = {}
        self.completed_queries = set()
        self.feedback_sent = False
        self.answer = ""
        self.interpretation = ""
        self.clarify = None
        self.boundary = False
        self.context = {}
        self.default_day = None
        self.filter_context = {}
        self.source_fallback = {}
        self.pair_result = None
        self.delegation_question = None
        self.policy = SourceConstraint()
        self.b.progress_hook = self.note
        self.decide.on_thought = self._on_model_thought

    def stage(self, call_id, actor, title, status, detail="", *, kind=None, thought="",
              thought_source="", routes=None, meta=None):
        elapsed = round((time.monotonic() - self.started) * 1000, 1)
        previous = self.progress.get(call_id) or {}
        duration = None
        if previous and previous.get("status") == "running" and status != "running":
            duration = round(elapsed - previous["elapsed_ms"], 1)
        merged_meta = {**(previous.get("meta") or {}), **(meta or {})}
        st = turn_subtask.get()
        if st:
            merged_meta.setdefault("subtask_index", st[0])
            merged_meta.setdefault("subtask_label", st[1])
        item = Progress(
            call_id=call_id, actor=actor, title=title, status=status, detail=detail or "",
            elapsed_ms=elapsed, duration_ms=duration, kind=kind or previous.get("kind") or "stage",
            thought=thought or previous.get("thought") or "",
            thought_source=thought_source or previous.get("thought_source") or "",
            routes=routes if routes is not None else previous.get("routes") or [],
            meta=merged_meta,
        ).model_dump()
        self.progress[call_id] = item
        self.emit("progress", progress=item)

    def note(self, *, actor="data", kind="stage", title="", status="ok", detail="", thought="",
             thought_source="", routes=None, meta=None, duration_ms=None, call_id=None):
        if actor not in ("main", "data", "tool", "runtime"):
            actor = "data"
        if kind not in ("stage", "thought", "plan", "tool", "route", "sql", "observe", "guard"):
            kind = "stage"
        if thought_source not in ("model", "reasoning", "rule", "system", ""):
            thought_source = ""
        if status == "running":
            status = "ok"
        cid = call_id or new_id()
        elapsed = round((time.monotonic() - self.started) * 1000, 1)
        info = dict(meta or {})
        parent = turn_parent.get()
        if parent:
            info.setdefault("parent_call_id", parent[0])
        st = turn_subtask.get()
        if st:
            info.setdefault("subtask_index", st[0])
            info.setdefault("subtask_label", st[1])
        duration = None
        if duration_ms is not None:
            duration = round(max(0.0, min(float(duration_ms), elapsed)), 1)
        item = Progress(
            call_id=cid, actor=actor, title=title or "思维链记录", status=status, detail=detail or "",
            elapsed_ms=elapsed, duration_ms=duration, kind=kind, thought=clean_thought(thought, 4000),
            thought_source=thought_source, routes=list(routes or []), meta=info,
        ).model_dump()
        self.progress[cid] = item
        self.emit("progress", progress=item)
        return cid

    def _on_model_thought(self, purpose, text, source, tool=None):
        native = source == "reasoning"
        prefix = "模型推理" if native else "AI 思考"
        scope_label = {
            "main": "任务规划", "data_plan": "查询规划",
            "sql": "SQL 生成", "sql_repair": "SQL 修复",
        }.get(purpose, "决策分析")
        title = f"{prefix} · {scope_label}"
        if tool:
            title += f" · 选择{tool_label(tool)}" if not native else f" · {tool_label(tool)}"
        self.note(
            actor="main" if purpose == "main" else "data", kind="thought", title=title, status="ok",
            thought=text, thought_source=source,
            meta={"purpose": purpose, **({"tool": tool} if tool else {})},
        )

    def clarify_with(self, text):
        self.clarify = DECISION.validate_python(question_for_user(text)).clarify

    def _feedback(self, message):
        if self.feedback_sent or self.offline or self.b.main_attempts >= self.b.settings.chat_max_decisions:
            return False
        self.feedback_sent = True
        self.guard_notes.append(message)
        return True

    def _source(self, source, policy):
        if policy.required and source.required and policy.required != source.required:
            raise PermissionError("工具选择与指定来源冲突。")
        # A model may narrow the allowed set, never pin an unrequested engine.
        return SourceConstraint(required=policy.required or (source.required if self.offline else None),
                                preferred=policy.preferred,
                                exclude=sorted(set(policy.exclude) | set(source.exclude)))

    def add_result(self, card, evidence, name, conditions, ports=None, references=()):
        self.b.check()
        self.history.remember(card, evidence, name, conditions, ports, references)
        if name == "compare_realtime_load" and card["status"] == "ok":
            offer = build_common_grid_offer(card, conditions, self.owner.settings.chat_evidence_ttl_sec)
            if offer:
                self.history.pending_offer = offer
            elif card["facts"].get("common_only") and self.history.pending_offer:
                offer = valid_offer(self.history.pending_offer)
                prior = (offer.arguments.get("references") or [{}])[0].get("result_id") if offer else None
                previous = self.history.cards.get(prior) or {}
                if (previous.get("window") == card["window"] and
                        set(previous.get("evidence_ids", [])) & set(card.get("evidence_ids", []))):
                    self.history.pending_offer = None
        # Only publish stable cards. A corrected proposal never leaves a stale
        # failure in the stream. Outstanding errors are emitted in finish().
        if card["status"] in PUBLISHED:
            self.emit("result", output=card)
        else:
            self.unmet.append(card["answer"])

    def prior_failure(self, name, spec, refs, source=None) -> str:
        """A failed physical window or timed-out query cannot be retried as a differently worded goal."""
        if name == "query_data":
            if self.realtime_mismatch:
                from app.agents.business.reader import location
                try:
                    q_region = location(spec.scope.model_dump())
                except ValueError:
                    q_region = {k: v for k, v in spec.scope.model_dump().items() if k in ("district", "street", "grid_id") and v}
                q_slots = extract_slots(spec.objective, street_cache=self.owner.street_cache)
                # Only block load/flow metrics matching the failed realtime scope/window; allow static metrics like pile_count.
                if q_slots.metric in (None, "charge_load_kw", "veh_count", "charging_veh_count"):
                    for r_scope, r_win in self.realtime_mismatch:
                        if q_region == r_scope:
                            q_slot = spec.scope.slot or q_slots.slot
                            r_slot = r_win.get("slot")
                            if not r_slot or not q_slot or q_slot == r_slot:
                                return "实时最新窗口不匹配，禁止改查离线表替代实时负荷；请直接说明实际最新窗口时间，静态指标可单独查询。"
            if source is None or not self.failed_query_sigs:
                return ""
            qsig = _query_call_signature(spec, source, self.context, self.owner.street_cache)
            return "该范围的数据源本轮已失败，未重复访问" if qsig in self.failed_query_sigs else ""
        if name not in {"compare_realtime_load","analyze_forecast_risk"}:
            return ""
        from app.agents.business.reader import location
        region = location(spec.scope.model_dump()) or (refs[0].get("scope") if refs else {})
        scope = spec.scope
        requested = (refs[0].get("window") or {}) if refs else {}
        day = scope.date or requested.get("date")
        slot = scope.slot or requested.get("slot")
        for old, area, window, model in self.unavailable:
            if old != name or region != area:
                continue
            if (day and day != window.get("date")) or (slot and slot != window.get("slot")):
                continue
            if name == "compare_realtime_load":
                if spec.metric == model.metric and spec.baseline_days == model.baseline_days:
                    return "该范围的数据源本轮已失败，未重复访问"
            elif spec.method == model.method and spec.horizon == model.horizon:
                return "该范围的数据源本轮已失败，未重复访问"
        return ""

    async def _continue_action(self):
        h = self.history
        choice = h.reply.choice_id
        self.goals = ()
        h.pending_offer = None
        if h.pause.get("version") != h.version:
            self.answer, self.boundary = "原查询环境已变化，请重新发起查询。", True
            return
        if choice in ("stop", "keep_hive"):
            self.answer = "已保留原范围，未读取全市数据。" if choice == "stop" else "已保留 Hive 限制，未改用 MySQL。"
            return
        if choice == "city":
            h.confirmed_city = True
            args = dict(h.pause["pending_city"], objective="经用户确认查全市故障窗口")
            self.policy = SourceConstraint.model_validate(args["source"])
            call = Invocation(tool="diagnose_fault_window", arguments=args)
        else:
            pending = h.pause.get("pending_source_switch", {}).get(choice)
            if not pending or "mysql" not in self.b.policy.sources:
                self.answer, self.boundary = "无法恢复原查询或未获授权，请重新发问。", True
                return
            self.policy = SourceConstraint(required="mysql", exclude=pending["exclude"])
            self.delegation_question = pending["question"]
            self.context = pending["context"]
            call = Invocation(tool="query_data", arguments={**pending["arguments"], "source": self.policy.model_dump()})
            self.bounds = TurnBounds(self.delegation_question, self.owner.street_cache)
            h.question = self.delegation_question + "（已确认改用 MySQL 重试）"
        h.allowed = self.policy.allowed() & self.b.policy.sources
        await self.dispatch([call])

    def _offer_switches(self):
        h = self.history
        choices = {}
        options = []
        if h.pending_city:
            options.append({"id": "city", "label": "全市故障诊断"})
        for index, (_, request) in enumerate(sorted(self.source_fallback.items())):
            key = "switch_mysql" if not index else f"switch_mysql_{index}"
            choices[key] = request
            label = "改用 MySQL 重试"
            if len(self.source_fallback) > 1 or h.pending_city:
                label += " · " + request["arguments"]["objective"][:70]
            options.append({"id": key, "label": label})
        h.pending_source_switch = choices
        reason = "Hive 数据源当前不可用，本轮未改用 MySQL。"
        if len(options) > 1:
            reason += "仅执行选中的一项。"
        options.append({"id": "keep_hive", "label": "不补查"})
        self.clarify = ClarifyPayload(question=reason + "是否改用 MySQL 查询同一范围？",
                                      reason=reason, slot="source_fallback", options=options, allow_free_text=False)

    async def dispatch(self, calls):
        # Bind against the same pre-dispatch history. An invalid sibling has a
        # rejection receipt of its own and never prevents valid siblings running.
        if self.bounds.pair:
            # A second model plan is not a second source. Use a single bound request.
            if any(c.tool != "query_data" and c.tool not in MODELS for c in calls):
                self.answer, self.boundary = "双库对账仅支持业务查询或已登记的业务动作。", True
                return
            if len(calls) > 1:
                scopes = [c.arguments.get("scope", {}) for c in calls]
                if any(scope != scopes[0] for scope in scopes):
                    self.clarify_with("请指定要在两库核对的同一范围。")
                    return
                if any(c.tool != "query_data" for c in calls):
                    self.clarify_with("双库对账一次只核对一个查询或一个业务动作。")
                    return
                calls = calls[:1]
        prepared = []
        for invocation in calls:
            try:
                prepared.append(self.bounds.bind(invocation, self.history, self.policy))
            except (PermissionError, ValueError) as exc:
                prepared.append(exc)
        data_positions = [pos for pos, inv in enumerate(calls) if inv.tool == "query_data"]
        subagent_map = {}
        if len(data_positions) > 1:
            for seq, pos in enumerate(data_positions, 1):
                subagent_map[pos] = {"index": seq, "total": len(data_positions)}
        async with asyncio.TaskGroup() as group:
            for position, (invocation, goal) in enumerate(zip(calls, prepared, strict=True)):
                group.create_task(self.execute(invocation, position, goal, subagent_map.get(position)))

    async def execute(self, invocation, position, goal, subagent=None):
        name = invocation.tool if isinstance(goal, Exception) else goal.name
        args = invocation.arguments
        call_id = new_id()
        title = TITLES.get(name, "工具校验")
        actor = "data" if name == "query_data" and not self.offline else "tool"
        stage_meta = {"tool": name, "arguments": public_arguments(args)}
        if subagent:
            stage_meta.update(subagent_index=subagent["index"], subagent_total=subagent["total"])
        self.stage(call_id, actor, title, "running", kind="tool", meta=stage_meta)
        ctx_token = turn_parent.set((call_id, actor))
        key = None
        owns = False
        repair = None
        try:
            if isinstance(goal, Exception):
                raise goal
            spec, question, q_slots = goal.request, goal.question, goal.slots
            if name != invocation.tool:
                self.stage(new_id(), "runtime", "实时来源约束降级", "ok", "改用实时窗口读取，未访问历史表。")
            self.b.reserve_tool(name)
            source = self._source(spec.source, goal.source)
            if call_id in self.progress:
                self.progress[call_id]["meta"]["arguments"] = public_arguments(args, source)
            if self.bounds.pair:
                if not {"mysql", "hive"} <= source.allowed() & self.b.policy.sources:
                    raise PermissionError("本次授权或委派条件不允许同时读取 MySQL 和 Hive。")
                spec.objective = goal.question
            default_day = None
            if name == "query_data" and self.default_day and not spec.references and not self.offline:
                scope = spec.scope
                day = repair_observation_day(scope.date, scope.date_range, self.default_day)
                if day:
                    spec.scope = scope.model_copy(update={"date": day, "date_range": None})
                if not spec.scope.date_range:
                    default_day = spec.scope.date or self.default_day
            if (name == "query_data" and spec.scope.date_range and not self.history.messages
                    and not self.history.context and not spec.references and not self.goals
                    and not (q_slots.data_date or q_slots.date_range or q_slots.date_out_of_range)
                    and any(not VALID_DATE_MIN <= day <= VALID_DATE_MAX for day in spec.scope.date_range)):
                # Reject an impossible model-supplied observation window before delegating.
                # Never run an unscoped read here. Only a corrected delegation can supersede it.
                without_period = spec.scope.model_copy(update={"date_range": None})
                dimensions = static_dimensions(question)
                if dimensions and dimensions == static_dimensions(spec.objective):
                    repair = ("static_group", dimensions, frozenset(metrics(spec.objective)),
                              without_period.model_dump_json(), source.model_dump_json())
                raise ValueError("委派的观测期超出覆盖范围。若原问只按静态属性分组，请省略观测日期后重试。")
            if name == "diagnose_fault_window" and not self.history.confirmed_city:
                if spec.scope.district or spec.scope.street or spec.scope.grid_id:
                    self.history.pending_city = {k: v for k, v in spec.model_dump(exclude_unset=True).items()
                                                 if k in {"baseline_days", "baseline_start", "baseline_end"}}
                    self.history.pending_city["scope"] = spec.scope.model_dump(
                        include={"date", "slot_window"}, exclude_none=True)
                    self.history.pending_city["source"] = source.model_dump()
                    self.clarify = ClarifyPayload(
                        question="目前故障窗口诊断仅覆盖全市。是否改查全市？",
                        reason="局部范围需要单独授权扩大", slot="fault_scope",
                        options=[{"id":"city","label":"改查全市"},{"id":"stop","label":"不扩大范围"}],
                        allow_free_text=False,
                    )
                    self.stage(call_id, actor, title, "skipped", "等待确认，未扩大范围")
                    return
            if name == "compare_realtime_load":
                if not spec.references and historical_point(self.history.question, q_slots):
                    repair = self._repair_key(spec, source, spec.metric)
                    raise ValueError("原问未涉及实时窗口或同期比较，查询历史钟点请改用 query_data。")
                if (spec.window_mode == "latest" and spec.scope.date and spec.scope.date != VALID_DATE_MAX
                        and not re.search(r"最新|实时|刚完成|当前|现在|此刻", self.history.question)):
                    raise ValueError("指定历史日期的同期比较不能使用 latest 实时锚点，请改用 window_mode='fixed'。")
            # Rephrasing a calculation does not justify re-running it with identical inputs.
            signature = spec.model_dump()
            if name != "query_data":
                signature.pop("objective")
                signature.pop("requirements")
            key = json.dumps([name, signature], sort_keys=True)
            refs = self.history.resolve(spec.references, source.allowed())
            if key in self.seen or key in self.inflight:
                self.stage(call_id, actor, title, "skipped", "沿用相同条件下的已有结果")
                return
            skip_reason = self.prior_failure(name, spec, refs, source)
            if skip_reason:
                self.stage(call_id, actor, title, "skipped", skip_reason)
                if skip_reason not in self.guard_notes:
                    self.guard_notes.append(skip_reason)
                return
            self.inflight.add(key)
            owns = True
            args = spec.model_dump(exclude_unset=True)
            if "scope" in args:
                args["scope"] = {k:v for k,v in args["scope"].items() if v not in (None,"")}
            args.update(source=source.model_dump(), original_question=self.delegation_question or goal.question,
                        resolved_refs=refs, context=self.context)
            ports = AuthorizedPorts(self.owner.ports, self.b, source, call_id, read=not self.no_reads,
                                    independent=self.bounds.pair)
            cfg = dict(budget=self.b, bound_source=source, ports=ports, tools=build_default_tool_registry(ports=ports),
                       settings=self.owner.settings, street_cache=self.owner.street_cache,
                       llm_client=self.owner.llm_client, turn_id=self.b.policy.turn_id, call_id=call_id,
                       sql_budget=self.b.sql, deadline=self.b.deadline, window_cache=self.b.windows,
                       next_id=new_id, allow_reads=not self.no_reads, reconcile_sources=self.bounds.pair,
                       on_progress=self.note)
            if not self.offline:
                cfg["decide"] = self.decide
            conditions = dict(self.context)
            if name == "query_data":
                args.update(task_id=call_id, turn_id=self.b.policy.turn_id)
                if self.filter_context and not refs:
                    args["context"] = {**self.context, **self.filter_context}
                if args["original_question"] == self.bounds.text:
                    cfg["sections"] = self.bounds.sections
                cfg["default_day"] = default_day
                cfg["reconcile_sources"] = self.bounds.pair
                coverage = self.b.coverage if self.bounds.pair else None
                receipts = await run_data(args, cfg)
                if coverage is not None:
                    from app.agents.query.reconcile import reconciliation_report
                    self.pair_result = reconciliation_report(receipts, coverage)
                parts = []
                if self.offline and not conditions:
                    conditions = local_conditions(spec.objective)
                for ev in receipts:
                    if ev.get("status") == "need_clarification":
                        self.clarify_with(ev["question"])
                        continue
                    task = dict(role="query", task_id=ev["task_id"], question=spec.objective,
                                goal=ev.get("kind"), title=_concise_query_title(spec.objective, ev))
                    parts.append(dict(task=task, evidence={ev["evidence_id"]:ev}, finding=None))
            else:
                parts = await run_business(name, args, cfg)
                if self.bounds.pair:
                    self.pair_result = cfg.get("pair_result")
            success = bool(parts)
            for part in parts:
                conditions = dict(self.context)
                evs = part["evidence"]
                first = next(iter(evs.values()), {})
                attempted = first.pop("_attempt", {})
                task = dict(part["task"], result_id=new_id())
                card = verify_and_build_output(task, finding=part["finding"], relevant_evidence=evs,
                                               offline=self.offline)
                if name == "analyze_forecast_risk" and "risk_count" in card["facts"]:
                    for term, key in (("排队", "queue_count"), ("过载", "overload_count")):
                        if term in self.history.question and card["facts"].get(key) is None:
                            card["status"] = "partial"
                            self.unmet.append(f"当前预测批次缺少有效的{term}数据或规则，无法核实{term}风险。")
                if first.get("requirements"):
                    checks = first["requirements"]
                    card["facts"]["requirements"] = checks
                    if card["status"] == "ok" and all(item["state"] == "unmet" for item in checks):
                        card.update(status="unverified", answer="查询结果未覆盖所需指标或维度，无法据此回答。", facts={"requirements": checks},
                                    table=None, chart=None, chart_spec=None, chart_type="none", link=None, map_spec=None)
                for gap in first.get("unmet") or []:
                    if gap not in self.unmet:
                        self.unmet.append(gap)
                if (first.get("data_status") == "partial" and card["status"]=="ok"
                        and (first.get("unmet") or (first.get("coverage") or {}).get("missing_positions"))):
                    card["status"] = "partial"
                if first.get("error_code") in ("QUERY_TIMEOUT", "DATA_SOURCE_TIMEOUT"):
                    card["status"] = "timeout"
                if first.get("status") in {"rejected","timeout","unverified","unsupported"}:
                    card["status"] = first["status"]
                if first.get("error_code") == "LLM_UNAVAILABLE":
                    card["status"] = "unsupported"
                conditions.update({k:v for k,v in {**spec.scope.model_dump(), **(first.get("scope") or {})}.items() if v})
                window = card.get("window") or {}
                if window.get("date"):
                    conditions["date"] = window["date"]
                if first.get("metric"):
                    conditions["metric"] = first["metric"]
                for field in ("metric", "baseline_days", "sample_policy", "window_mode", "experiment", "method"):
                    if hasattr(spec, field):
                        conditions[field] = getattr(spec, field)
                if window.get("experiment"):
                    conditions["experiment"] = window["experiment"]
                query = (card.get("semantic") or {}).get("query_spec") or {}
                conditions.update({k:v for k,v in query.items() if k not in {"source", "street_keys"}})
                conditions["source"] = source.model_dump()
                # Different tool invocations may end up with the same validated result.
                receipt = json.dumps([name,card["status"],card["answer"],card["window"],
                                      card["sources"],card["facts"],card["table"]],sort_keys=True,default=str)
                if receipt in self.receipts:
                    continue
                self.receipts.add(receipt)
                if (name == "query_data" and goal.source.required == "hive" and not self.no_reads
                        and first.get("expected_source") == "hive" and first.get("status") in ("unavailable", "timeout")
                        and card["status"] in ("unavailable", "timeout")):
                    if ("mysql" in self.b.policy.sources and "mysql" not in source.exclude
                            and not spec.references):
                        self.source_fallback[(position, call_id)] = dict(
                            question=goal.question, arguments=spec.model_dump(exclude_unset=True),
                            exclude=sorted(set(source.exclude) | {"hive"}), context=args.get("context") or {},
                        )
                if card["status"] in ("timeout","unavailable") and first:
                    self.unavailable.append((name, first.get("scope") or {}, first.get("window") or {}, spec))
                    if name == "query_data":
                        self.failed_query_sigs.add(_query_call_signature(spec, source, self.context, self.owner.street_cache))
                if name == "compare_realtime_load" and card["status"] in ("out_of_range", "insufficient", "unavailable", "rejected"):
                    err_txt = str(card.get("answer") or first.get("error") or "")
                    if ("实时" in err_txt or "最新已完成窗口" in err_txt) and "不符" in err_txt:
                        self.realtime_mismatch.append((
                            first.get("scope") or {k: v for k, v in spec.scope.model_dump().items() if k in ("district", "street", "grid_id") and v},
                            {"date": spec.scope.date, "slot": spec.scope.slot},
                        ))
                self.order[card["result_id"]] = position
                self.add_result(card, evs, name, dict(conditions), ports, spec.references)
                if name == "query_data":
                    # A certified missing measurement is a complete observation,
                    # but an ordinary empty table does not repair a failed read.
                    missing_point = card["status"] == "empty" and bool(audit(self.goals, [card])[0])
                    if card["status"] == "ok" or missing_point:
                        self.completed_queries.add(self._repair_key(spec, source, first.get("metric"), query))
                        semantic = first.get("semantic") or {}
                        if (not spec.scope.date_range and not spec.scope.date and len(parts) == 1
                                and semantic.get("group_by") and semantic.get("aggregates")
                                and semantic.get("tables") and all(t.startswith("dim_") for t in semantic["tables"])):
                            self.completed_queries.add(("static_group", frozenset(semantic["group_by"]),
                                                        frozenset(metrics(spec.objective)), spec.scope.model_dump_json(),
                                                        source.model_dump_json()))
                    elif (card["status"] == "insufficient"
                          and first.get("error_code") in _TRANSIENT_PRE_EXEC_CODES
                          and first.get("actual_source") in ("", "未执行")
                          and not card.get("sources")):
                        # Remember pre-execution delegation-planning errors so a later successful
                        # retry in the same turn does not keep obsolete error lines in the reply.
                        gaps = list(first.get("unmet") or [])
                        if card["answer"] not in gaps:
                            gaps.append(card["answer"])
                        self.transient_cards[card["result_id"]] = (
                            self._repair_key(spec, source, first.get("metric"), attempted), gaps)
                success &= card["status"] == "ok"
            if success or any(ev.get("actual_source") not in (None, "", "未执行")
                              for part in parts for ev in part["evidence"].values()):
                self.seen.add(key)
            outcomes = []
            for part in parts:
                for ev in (part.get("evidence") or {}).values():
                    if isinstance(ev, dict):
                        outcomes.append({
                            "engine": ev.get("engine") or ev.get("expected_source"),
                            "source": ev.get("actual_source"),
                            "status": ev.get("status") or "ok",
                            "rows": len(ev.get("rows") or []),
                        })
            engines_used = list(dict.fromkeys(str(o.get("engine")) for o in outcomes if o.get("engine")))
            extra = f"（{' / '.join(engines_used)}）" if engines_used else ""
            self.stage(call_id, actor, title, "ok" if success else "failed", f"返回 {len(parts)} 项{extra}",
                       meta={"outcomes": outcomes[:12]})
            return
        except (PermissionError, ValueError) as exc:
            if isinstance(exc, ValidationError):
                # Report the offending schema paths, never raw arguments or credentials.
                fields = [".".join(map(str, item["loc"])) for item in exc.errors(include_input=False)[:3]]
                names = [field for field in fields if field and all(part.isidentifier() or part.isdigit()
                         for part in field.split("."))]
                message = "工具参数不符合约定，已停止本次调用。"
                if names:
                    message += "请修正字段 " + "、".join(names)[:100]
            else:
                message = str(exc)[:240]
            if isinstance(exc, UnsupportedGoal):
                if message in self.unmet:
                    self.stage(call_id, actor, title, "skipped", message)
                    return
                self.boundary = True
                status = "unsupported"
            else:
                status = "rejected"
            if name == "compare_realtime_load" and "实时" in message and "不符" in message:
                raw_scope = args.get("scope") if isinstance(args, dict) and isinstance(args.get("scope"), dict) else {}
                self.realtime_mismatch.append((
                    {k: v for k, v in raw_scope.items() if k in ("district", "street", "grid_id") and v},
                    {"date": raw_scope.get("date"), "slot": raw_scope.get("slot")},
                ))
        except TimeoutError:
            status, message = "timeout", title+"超时。"
        except Exception:
            logger.exception("p2 action failed call=%s", call_id)
            status, message = "unavailable", title+"暂时无法完成。"
        finally:
            turn_parent.reset(ctx_token)
            if owns:
                self.inflight.discard(key)
        self.stage(call_id, actor, title, "failed", message)
        card = ChatOutput(result_id=new_id(), title=title, status=status, answer=message, query_method="unknown")
        self.add_result(card.model_dump(), {}, name, {})
        if repair:
            self.transient_cards[card.result_id] = (repair, [message])

    def _repair_key(self, spec, source, actual_metric=None, query=None):
        # Share a repair only with the same business item, never an unrelated success.
        # A grid count and its input measure are different names for the same
        # threshold operation. Bind by the requested measure, never by the count alias.
        names = tuple(k for k in metrics(spec.objective) if k != "grid_count")
        metric = names[0] if len(names) == 1 else (actual_metric or spec.objective)
        original = tuple(k for k in metrics(self.history.question) if k != "grid_count")
        if self.goals and actual_metric and all(g.op == "value" for g in self.goals):
            metric = actual_metric
        if len(original) == 1 and not self.goals:
            metric = original[0]
        if query and query.get("op"):
            # Retain the attempted predicate even when validation stopped before SQL.
            # Child calls may further specialize an identical parent scope.
            scope = {**spec.scope.model_dump(exclude_defaults=True), **query}
            metric = json.dumps({k:scope[k] for k in ("metric", "op", "threshold", "count_of", "group_by",
                                "date", "date_range", "slot", "slot_window", "district", "street", "grid_id")
                                 if k in scope and scope[k] not in (None, "", [])}, sort_keys=True)
        scope = spec.scope.model_dump(exclude_defaults=True)
        if not scope.get("date_range") and not self.bounds.slots.data_date and self.default_day:
            scope.setdefault("date", self.default_day)
        return (metric, json.dumps(scope, sort_keys=True), source.model_dump_json(),
                tuple((r.result_id, r.use) for r in spec.references))

    async def run(self):
        h = self.history
        if h.reply and ("pending_source_switch" in h.pause or "pending_city" in h.pause):
            await self._continue_action()
            return
        try:
            self.policy = self.bounds.source_policy()
            # Requiring the same source is an explicit user decision. A simple
            # date follow-up may retain exclusions but never pins a prior engine.
            if (self.policy == SourceConstraint() and h.focus and h.visible(h.focus)
                    and re.search(r"(?:数据源|来源)(?:[、和与及](?:日期|时间|地点|范围|地区))*(?:照旧|不变|同上)", h.question)):
                self.policy = SourceConstraint.model_validate(h.conditions.get("source") or {})
            elif self.policy == SourceConstraint() and re.match(
                r"^(?:换成|改成|全市呢|它们|昨天呢|前一天呢|重新排名|那.{1,12}呢)", h.question
            ):
                prev_exclude = (h.conditions.get("source") or {}).get("exclude") or []
                if prev_exclude:
                    self.policy = SourceConstraint(exclude=list(prev_exclude))
        except ValueError:
            if not self.no_reads:
                self.clarify_with("请确认本次允许使用的数据来源。")
                return
        h.allowed = self.policy.allowed() & self.b.policy.sources
        if h.request.focus_ref and not h.visible(h.request.focus_ref.result_id):
            self.answer, self.boundary = "所选结果已失效或与本次来源限制不符，请重新选择。", True
            return

        active_offer = valid_offer(h.pending_offer)
        h.pending_offer = None
        if is_short_reject(h.question) and active_offer:
            self.answer = "好的，暂不按共同网格复算。"
            return
        if is_short_affirm(h.question):
            if h.pause and active_offer:
                self.answer, self.boundary = "有多个待确认操作，请明确要重算的范围与来源。", True
                return
            if active_offer:
                self.policy = SourceConstraint.model_validate(active_offer.arguments.get("source") or {})
                h.allowed = self.policy.allowed() & self.b.policy.sources
                offer_refs = active_offer.arguments.get("references") or []
                if all(h.visible(r.get("result_id")) for r in offer_refs if isinstance(r, dict)):
                    await self.dispatch([Invocation(tool=active_offer.tool, arguments=dict(active_offer.arguments))])
                    return
                self.answer, self.boundary = "原比对窗口已失效或与当前来源限制不符，请重新查询。", True
                return
            self.answer = "请说明您想查询的具体区域、日期和指标，例如「浦东新区 9 月 7 日充电量前 5 街道」。"
            return

        slots = self.bounds.slots
        if (slots.data_date or slots.date_range) and not self.no_reads and not self.bounds.pair and not any(
                t in h.question for t in ("最新", "实时", "重新", "刷新", "预测")):
            reused = h.reuse_fixed_history(self.goals)
            if reused:
                items = reused["items"]
                prior_ids = [card.get("result_id") for card, _, _ in items]
                primary_index = next(
                    (i for i, rid in enumerate(prior_ids) if rid == reused.get("primary")), 0,
                )
                new_ids = []
                source_names = set()
                for index, (card, meta, reference) in enumerate(items):
                    prior_rid = prior_ids[index]
                    card["result_id"] = new_id()
                    card["trace"] = []
                    facts = dict(card.get("facts") or {})
                    facts["reused_from"] = dict(result_id=prior_rid, turn_id=reused["turn_id"])
                    card["facts"] = facts
                    card["answer"] = "复用上次核验结果 · " + str(card.get("answer") or "").removeprefix("复用上次核验结果 · ")
                    self.add_result(card, {}, meta.get("tool") or "query_data",
                                    dict(meta.get("conditions") or {}), references=[reference])
                    self.order[card["result_id"]] = index
                    new_ids.append(card["result_id"])
                    source_names.update(meta.get("sources") or [])
                if new_ids:
                    h.focus = new_ids[min(primary_index, len(new_ids) - 1)]
                    focus_entry = h.index.get(h.focus) or {}
                    if focus_entry.get("tool", "query_data") != "analyze_curve":
                        h.conditions = dict(focus_entry.get("conditions") or {})
                engines = "、".join(sorted(source_names)) or "历史结果"
                detail = f"来源 {engines}，无需重新读取"
                if len(items) > 1:
                    detail = f"来源 {engines}，复用 {len(items)} 项核验结果，无需重新读取"
                if reused.get("match") == "semantic":
                    detail += "（语义等价匹配）"
                self.stage(new_id(), "runtime", "复用上次历史结果", "skipped", detail)
                prior_answer = str(reused.get("answer") or "").removeprefix("复用上次核验结果 · ")
                if prior_answer:
                    self.answer = "复用上次核验结果 · " + prior_answer
                return
        # Guard 1: Out-of-range date pre-check (0 LLM, 0 SQL)
        if (
            slots.date_out_of_range
            and not self.no_reads
            and not re.fullmatch(r"(你好|您好|谢谢|嗨|再见|hello|hi)[！!。]*", h.question, re.I)
            and not re.search(r"什么意思|什么是|怎么定义|口径是什么|公式", h.question)
        ):
            self.answer = (
                f"日期 {slots.date_out_of_range} 超出系统历史数据覆盖范围"
                f"（{VALID_DATE_MIN} 至 {VALID_DATE_MAX}），无法提供该日数据。"
            )
            self.boundary = True
            return
        self.bounds.forecast_edit = forecast_mode_edit(h, slots) if not self.no_reads else {}
        if len(self.bounds.forecast_edit.get("points", ())) > 1:
            # Use the same missing-output feedback and final proof check as other compound requests.
            scope = dict(self.bounds.forecast_edit["scope"], experiment=self.bounds.forecast_edit["experiment"])
            self.goals += tuple(Output("predicted_kw", "forecast", tuple(dict(scope, slot=t).items()))
                                for t in self.bounds.forecast_edit["points"])
        # A threshold-only edit retains the measured quantity, not the COUNT output column.
        prior = h.conditions
        if (h.visible(h.focus) and prior.get("intent") == "filter" and prior.get("count_of") == "grid_id"
                and slots.op and (slots.threshold is not None or prior.get("threshold") is not None)
                and slots.metric in (None, "grid_count")
                and not (slots.district or slots.street or slots.grid_id or slots.data_date or slots.date_range
                         or slots.slot or slots.slot_window or is_city_scope(h.question, slots))):
            self.filter_context = {k:prior[k] for k in ("metric","count_of","date","date_range","slot","slot_window",
                                                      "district","street","grid_id") if k in prior}
            self.filter_context.update(op=slots.op, threshold=slots.threshold if slots.threshold is not None else prior["threshold"])
        if not (h.messages or h.focus or h.conditions or h.rounds):
            self.default_day = default_observation_day(h.question, slots, h.context.get("date"))
        hints = {k:v for k,v in {
            "date":slots.data_date, "date_range":slots.date_range, "slot":slots.slot,
            "slot_window":slots.slot_window, "district":slots.district, "street":slots.street,
            "grid_id":slots.grid_id, "compare_districts":slots.compare_districts, "top_n":slots.top_n,
            "ambiguous_street":slots.street_candidates, "outside_history":slots.date_out_of_range,
        }.items() if v}
        if self.bounds.forecast_edit:
            hints.pop("slot", None)
            hints.update(self.bounds.forecast_edit["scope"], experiment=self.bounds.forecast_edit["experiment"])
        explain = INTERPRETATION.search(h.question)
        final_only = False
        for _ in range(self.b.settings.chat_max_decisions):
            self.b.check()
            raw = None
            if not self.offline:
                cid = new_id()
                self.stage(cid,"main","核对问题和证据","running")
                payload = dict(h.payload(include_history=not self.fresh_topic), question=normalize_calendar_day(h.question),
                               no_reads=self.no_reads, scope_hints=hints,
                               history_calendar=dict(coverage=[VALID_DATE_MIN, VALID_DATE_MAX],
                                                     default_day=self.default_day),
                               remaining_reads=self.owner.settings.chat_max_reads-self.b.usage["reads"])
                if self.bounds.pair:
                    payload["source_comparison"] = (
                        "只委派一次 query_data 或对应业务工具，不指定单一来源。系统在 MySQL 和 Hive 上分别执行同一逻辑查询/业务动作；"
                        "支持标准统计（可多项）、自定义只读 SQL 以及已登记业务动作，不允许回退到单库或重复生成两份 SQL。"
                    )
                if final_only:
                    payload.update(no_reads=True, remaining_reads=0, answer_only=True)
                if self.guard_notes:
                    payload["notes"] = list(self.guard_notes)
                if self.goals and h.cards:
                    proofs, missing = audit(self.goals, h.cards.values())
                    payload["missing_outputs"] = missing
                    has_empty = any(c["status"] == "empty" for c in h.cards.values())
                    if has_empty and proofs and not missing and not self.unmet and all(
                        g.op == "value" and dict(g.scope).get("grid_id") and dict(g.scope).get("slot")
                        for g in self.goals
                    ):
                        # A verified NULL already answers a point lookup. A repeat
                        # cannot turn it into a measurement or establish a cause.
                        self.answer = complete_reply("", proofs)
                        self.stage(cid, "main", "核对问题和证据", "ok", "已逐格核对观测及缺失状态")
                        return
                if explain and h.cards:
                    payload["presentation"] = ("用 refs 选全结果。读数只放 answer。interpretation 只写一个待验证的假设，"
                                               "verification 写验证建议。后两项只用定性语言，不写时间、数值或排名，不对未观测的指标下结论。")
                ctx_token = turn_parent.set((cid, "main"))
                try:
                    raw = await self.decide(MAIN + BUSINESS_GUIDE, payload, "main")
                finally:
                    turn_parent.reset(ctx_token)
                summary = summarize_main_decision(raw)
                self.stage(cid, "main", "核对问题和证据", "ok" if raw else "failed", summary,
                           meta={"decision_summary": summary} if summary else {})
                if not raw and h.cards:
                    self.unmet.append("主模型未能继续核对，以下为已核实的分项。")
                    return
            if raw is None:
                self.offline = True
                kind = self.decide.failure or "budget"
                label = {"payment_required":"模型服务要求付费（402）", "disabled":"未启用模型", "timeout":"模型超时", "unavailable":"模型连接失败",
                         "rate_limit":"模型限流", "parse":"模型解析失败", "budget":"模型额度已用完"}[kind]
                self.stage(new_id(), "runtime", label + "，本地快捷查询", "ok", f"模型失败：{kind}")
                digest = summarize_arguments({"scope": hints, "metric": slots.metric, "top_n": slots.top_n})
                self.note(actor="runtime", kind="thought", thought_source="rule",
                          title="规则解析（非模型思考）",
                          thought=f"本轮未使用大模型推理（{label}）。本地规则识别条件：{digest or '按问题文本匹配预设查询'}。")
                try:
                    raw = shortcut(h, self.no_reads)
                except OutsideCoverage as exc:
                    self.answer, self.boundary = str(exc), True
                    return
                except ValueError as exc:
                    self.clarify_with(str(exc))
                    return
                if isinstance(raw, tuple):
                    raw, self.context = raw
            if (explain and h.cards and isinstance(raw, dict) and raw.get("action") == "answer"
                    and "interpretation" in raw):
                # The summaries come from the cited cards. Validate the public interpretation on its own.
                raw = {**raw, "answer": raw["interpretation"]}
                del raw["interpretation"]
            try:
                action = DECISION.validate_python(raw)
            except ValidationError:
                self.unmet.append("未取得可核验的分析。" if final_only else "未获得有效的工具决策。")
                return
            if final_only and (not isinstance(action, Answer) or not action.refs or action.action != "answer"):
                self.unmet.append("未取得可核验的分析。")
                return
            if isinstance(action, Clarify):
                self.clarify = action.clarify
                return
            if isinstance(action, Answer):
                if h.cards and not (self.no_reads or self.offline or self.feedback_sent or self.unmet):
                    gaps = self.bounds.missing(h.cards.values()) + audit(self.goals, h.cards.values())[1]
                    if gaps and self._feedback("尚缺证据：" + "、".join(gaps) + "。只补明确要求的缺项，不重试失败来源。"):
                        continue
                # Guard 4: 1-step ReAct self-heal when model falsely refuses a registered metric
                # or echoes a stale historical curve for a "最新 + 同期" question without reading.
                if not self.offline and not self.no_reads and not h.cards and not self.feedback_sent:
                    if (
                        slots.metric
                        and slots.metric in METRIC_REGISTRY
                        and re.search(
                            r"(?:没有|暂无|不包含|不支持|查不到|无法查询|缺少)[^。！？\n]{0,14}"
                            r"(?:车流量|车辆数|充电车|负荷|充电量|负载率|缺测率|桩数|充电桩|网格)",
                            action.answer,
                        )
                    ):
                        mdef = METRIC_REGISTRY[slots.metric]
                        if self._feedback(f"目录支持 {mdef.key}（{mdef.label}），请核对原问并查询。"):
                            self.stage(new_id(), "runtime", "指标误拒纠正", "ok", "指标目录已确认可查，重新核实。")
                            continue
                # A tool name does not certify freshness. Even a prior call to
                # compare_realtime_load may have been a fixed historical comparison.
                if (not self.no_reads and not h.cards and action.action == "answer"
                        and (action.refs or has_empirical_claim(action.answer))
                        and re.search(r"最新|实时|刚完成", h.question)
                        and (realtime_point(h.question, slots) or "同期" in h.question)):
                    if self._feedback("当前没有本轮实时窗口证据，旧结果不能证明最新读数。请先读取实时窗口。"):
                        continue
                    self.unmet.append("本轮未取得实时窗口，无法用旧结果确认当前读数。")
                    return
                self.boundary = action.action == "boundary"
                self.unmet.extend(action.unmet)
                try:
                    # Failed current actions can be mentioned as gaps, never as factual evidence.
                    usable = [k for k in action.refs if k not in h.cards or h.valid(k)]
                    h.check_selection(usable)
                    refs = [h.card(k) for k in usable]
                    if any(not set(h.index[k]["sources"]) <= self.policy.allowed() for k in usable):
                        raise ValueError("引用与指定来源不符")
                except ValueError:
                    self.unmet.append("无法核验所引用的结果。")
                    return
                if refs and (len(refs)==1 or h.focus not in usable):
                    h.focus = usable[0]
                if not self.boundary and requested_point_comparison(h.question, refs):
                    # A derived error gap is absent from either card. Verify the pair together
                    # instead of accepting free-text claims or losing the verdict on fallback.
                    try:
                        evidence = h.resolve([{"result_id": k} for k in usable], h.allowed)
                        comparison = compare_forecast_errors(evidence)
                    except (ValueError, PermissionError):
                        comparison = None
                    if not comparison:
                        self.unmet.append("缺少同一时点、同一范围且完整配对的两种预测，无法核实精度差异。")
                    self.answer = "\n".join(filter(None, [comparison, *(r["answer"] for r in refs)]))
                elif self.offline and refs:
                    self.answer = refs[-1]["answer"]
                else:
                    text, rejected, matched_ids = checked_reply_detail(
                        action.answer, refs, action.refs,
                        user_messages=[m["question"] for m in h.messages] + [h.question],
                    )
                    if rejected and refs:
                        self.stage(new_id(), "runtime", "核验正文", "ok", "已剔除未核实内容，保留核验结果")
                    if explain and refs and h.cards and not (self.boundary or self.offline):
                        self.answer = _verified_summaries(refs)
                        self.interpretation = _commentary(action.answer, text)
                        if self.interpretation and action.verification:
                            advice, _, _ = checked_reply_detail(action.verification, refs, action.refs)
                            advice = _commentary(action.verification, advice)
                            self.interpretation = self.interpretation + advice if advice or "建议" not in h.question else ""
                        if not self.interpretation:
                            if not self.unmet and self._feedback("原答有无法核验的断言。只用已有结果给出有条件的解释和验证办法。"):
                                final_only = True
                                continue
                            self.unmet.append("未取得可核验的分析。")
                    elif not rejected:
                        self.answer = text
                    elif self.boundary and not refs and action.answer.strip() and not has_empirical_claim(action.answer):
                        self.answer = action.answer.strip()
                    elif _partial_reply_acceptable(text, action.answer, refs, matched_ids):
                        self.answer = text
                    elif refs:
                        # Fall back to verified referenced card summaries rather than publishing a headless
                        # or half-truncated answer.
                        notes = list(dict.fromkeys(
                            n for o in refs for n in (o.get("limitations") or [])
                            if "缺测" in n or "覆盖" in n
                        ))
                        if h.event and h.event.get("result_id") in action.refs and not h.cards:
                            verified = h.event["summary"] + " ".join(h.event["limitations"][:1])
                        else:
                            verified = _verified_summaries(refs)
                        self.answer = "\n".join([verified, *[n for n in notes if n not in verified]]).strip()
                    elif not h.cards:
                        if h.event and h.event.get("result_id") in action.refs:
                            self.answer = h.event["summary"] + " ".join(h.event["limitations"][:1])
                        if not self.answer:
                            self.unmet.append("缺少支持该结论的可核验结果。")
                self.answer = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", self.answer)
                # Follow-up actions only originate from host-verified evidence.
                if h.focus in action.refs:
                    h.select_event(h.focus, self.answer, action.focus_fact)
                return
            before = len(h.cards)
            await self.dispatch(action.calls)
            # Preserve completion order for streaming, choose focus by request order.
            # Never let an empty result overwrite an existing valid focus or conditions.
            accepted = [k for k in list(h.cards)[before:] if h.valid(k)]
            non_empty = [k for k in accepted if h.cards[k]["status"] != "empty"]
            if non_empty:
                h.focus = min(non_empty, key=lambda k:(h.cards[k]["status"] != "ok",self.order[k]))
                if h.index[h.focus]["tool"] != "analyze_curve":
                    h.conditions = h.index[h.focus]["conditions"]
            elif accepted and not h.focus:
                h.focus = min(accepted, key=lambda k: self.order[k])
            if self.pair_result or self.source_fallback or self.boundary or self.clarify or self.offline or len(h.cards) == before:
                return
            # Only a self-contained scalar or explicitly requested, complete list may stand alone.
            if ((action.return_direct or not self.owner.decide) and len(action.calls) == len(h.cards) == 1
                    and len(metrics(h.question)) <= 1
                    and not (explain or self.goals or self.bounds.when or self.unmet or self.transient_cards
                             or self.bounds.missing(h.cards.values()))):
                op, card = action.calls[0], next(iter(h.cards.values()))
                query = (card.get("semantic") or {}).get("query_spec") or {}
                table = card.get("table") or {}
                full_list = (query.get("intent") == "ranking" and not table.get("truncated")
                             and (query.get("partition_by") or (
                                 action.return_direct and len(table.get("rows", [])) == query.get("top_n"))))
                if (op.tool == "query_data" and not op.arguments.get("requirements") and not slots.compare_districts
                        and card["status"] == "ok" and not set(card.get("limitations", ())).difference({
                            "本项使用本地样例数据。", "模型未参与本项解读，使用已校验的规则/算子模板。"})
                        and (card["facts"].get("single_value") is not None or full_list)
                        and card["query_method"] in ("semantic", "template", "tool_lookup")):
                    return
        self.unmet.append("本轮决策额度已用完。")

    def finish(self, stop=None):
        h = self.history
        # Preserve failed attempts on the timeline; only unresolved failures belong in final cards.
        stable_cards = [c for c in h.cards.values() if c["status"] in ("ok", "partial")]
        goals_satisfied = bool(self.goals) and not audit(self.goals, stable_cards)[1]
        resolved = set()
        for rid, (key, _) in self.transient_cards.items():
            card = h.cards.get(rid) or {}
            # A pre-execution validation miss (no source read) is only a failed attempt once every
            # explicitly requested output is proven by real cards; its retry is covered by goals.
            pre_exec = (
                (card.get("facts") or {}).get("error_code") in _TRANSIENT_PRE_EXEC_CODES
                and not card.get("sources")
            )
            if key in self.completed_queries or (goals_satisfied and pre_exec):
                resolved.add(rid)
        unresolved = {m for rid, (_, gaps) in self.transient_cards.items() if rid not in resolved for m in gaps}
        stale = {m for rid in resolved for m in self.transient_cards[rid][1]} - unresolved
        self.unmet = [x for x in self.unmet if x not in stale]
        cards = [c for rid, c in h.cards.items() if rid not in resolved]
        valid = [c for c in cards if c["status"] in ("ok","partial")]
        cards.sort(key=lambda c: c["status"] not in PUBLISHED)
        for card in cards:
            if card["status"] not in PUBLISHED:
                self.emit("result", output=card)
        if valid and not (h.reply or self.no_reads or self.clarify):
            self.unmet.extend("尚未核实" + label for label in self.bounds.missing(cards))
        if self.goals and (cards or (self.answer and not self.clarify and not self.boundary)):
            facts, missing = audit(self.goals, cards)
            self.unmet.extend(f"尚未核实{label}" for label in missing)
            if facts:
                self.answer = complete_reply("" if self.interpretation and not missing else self.answer, facts)
        if any(c["facts"].get("partition_by") for c in valid):
            # A group-local position is not a global ordinal. Keep the verified groups intact.
            self.answer = _verified_summaries(valid)
            for card in valid:
                if card["status"] == "partial" and card["facts"].get("partition_by"):
                    self.unmet.extend(card["limitations"])
        if self.pair_result:
            verdict = str(self.pair_result.get("message") or "")
            comparable = bool(self.pair_result.get("comparable"))
            note = str(self.pair_result.get("scope_note") or "")
            if note:
                verdict = verdict + "\n" + note
            self.answer = "\n".join([*(f"{c['evidence'][0]['expected_source']} · {c['answer']}" for c in valid), verdict])
            if not comparable:
                self.unmet.append(verdict)
        elif self.bounds.pair and not self.clarify:
            self.unmet.append("未取得可对账的双库执行结果。")
        for c in valid:
            if c["facts"].get("shortfall") and self.answer and "不足" not in self.answer:
                n = (c.get("table") or {}).get("row_count", 0)
                self.answer += f"\n该范围只有 {n} 项符合条件，不足 {n + c['facts']['shortfall']} 项。"
        if not valid and any(c["status"] == "out_of_range" for c in cards):
            self.answer = ""
        # A host-owned permission question remains resumable even after another
        # independent lookup has produced a valid observation.
        if self.clarify and (h.rounds >= 2 or (cards and h.pending_city is None)):
            self.unmet.append(self.clarify.question)
            self.clarify = None
        if self.source_fallback and not stop and h.rounds < 2:
            self._offer_switches()
        if stop:
            for item in self.progress.values():
                if item["status"] == "running":
                    item.update(status="skipped", detail=stop)
            self.clarify = None
            self.unmet.append(stop)
        if stop == "已取消。":
            status = "partial" if valid else "cancelled"
        elif self.clarify and valid and h.pending_source_switch:
            status = "partial"
        elif self.clarify:
            status = "clarify"
            self.answer = self.clarify.question
        elif valid:
            status = "partial" if self.unmet or self.boundary or any(c["status"]=="partial" for c in cards) else "answered"
        elif stop or any(c["status"] in ("timeout","unavailable","unverified") for c in cards):
            status = "failed"
        elif cards and all(c["status"] == "empty" for c in cards) and not self.boundary and not self.unmet:
            status = "answered"
        elif cards or self.unmet or self.boundary or not self.answer:
            status = "boundary"
        else:
            status = "answered"
        lines = [self.answer] if self.answer else [c["answer"] for c in (valid or cards)]
        lines.extend(x for x in self.unmet if x not in lines and not (self.answer and x in self.answer))
        answer = "\n".join(dict.fromkeys(filter(None, lines))) or "当前无法核实该问题。"
        if valid:
            if len(valid) == 1 and valid[0]["facts"].get("single_value") is not None and self.answer:
                if not has_empirical_claim(self.answer):
                    answer = answer.replace(self.answer, valid[0]["answer"], 1)
            answer = _disclose_measurement_basis(answer, valid)
        if self.interpretation:
            answer += "\n\n" + re.sub(r"\*\*([^*\n]+)\*\*", r"\1", self.interpretation)
        if self.offline:
            answer += "\n" + FALLBACK_NOTICE
        primary = (valid or cards or [{}])[0].get("result_id")
        if h.focus in h.cards:
            primary = h.focus
        data = ChatTurnData(session_id=h.sid, turn_id=self.b.policy.turn_id, status=status, answer=answer,
                            outputs=cards, primary_result_id=primary, unmet=list(dict.fromkeys(self.unmet)),
                            progress=list(self.progress.values()), usage=self.b.usage, read_log=self.b.read_log, clarify=self.clarify,
                            reconciliation=(self.pair_result or None) if self.bounds.pair else None,
                            reconciliation_requested=bool(self.bounds.pair),
                            elapsed_ms=round(1000*(time.monotonic()-self.started),1))
        h.save(data)
        return data
