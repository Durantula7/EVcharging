"""Keep dialogue, query conditions, focus and evidence independently."""
from __future__ import annotations

import json
import math
import re
import time
import unicodedata
from copy import deepcopy

from app.agents.formatting import display_decimal
from app.agents.chart import slot_to_time_label
from app.agents.conversation.pending_offer import valid_offer
from app.agents.storage import get_chat_history_store
from app.agents.semantic.synonyms import FILTER_OP_SYNONYMS
from app.agents.runtime.execution import Reference


def _comparison_key(text):
    # Nothing else changes: scope, threshold, wording and source all stay bound.
    for term, symbol in FILTER_OP_SYNONYMS:
        if term in text:
            return text.replace(term, symbol, 1)
    return text


def _canonical_question(text: str) -> str:
    """Whitespace/punctuation-insensitive question identity (never drops words)."""
    normalized = unicodedata.normalize("NFKC", str(text or "")).casefold()
    normalized = re.sub(r"\s+", "", normalized)
    return normalized.strip("。.!！?？;；,，")


_CITY_REUSE_ALIASES = ("上海全市", "全上海市", "全上海", "上海市", "全市", "上海")
_REUSE_PUNCT_RE = re.compile(r"[，,；;：:！!？?、]")
_REUSE_POLITE_RE = re.compile(r"^(?:请问一下|请问|麻烦|请)")
_REUSE_HELP_RE = re.compile(r"^帮我")
_REUSE_VERB_RE = re.compile(r"^(?:查询统计|查询一下|查一下|查询|统计|查)")
_REUSE_SUFFIX_RE = re.compile(r"(?:是多少呢|是多少|为多少|呢|吗)$")


def _normalize_reuse_text(text: str, slots=None) -> str:
    """Canonical wording for same-question reuse; keeps every unparsed semantic word.

    Only proven-equivalent surface forms are rewritten (whole-city aliases,
    recognized date/time spans, statistic synonyms, leading/trailing filler).
    Dates and metrics are compared through the structured fingerprint, while
    any remaining word (排序、每个街道、最高时段 etc.) still blocks reuse.
    """
    from app.agents.conversation.delivery import TERMS
    from app.agents.lexicon import extract_slots, is_city_scope, mask_time_expressions

    slots = slots or extract_slots(str(text or ""))
    value = unicodedata.normalize("NFKC", str(text or "")).casefold()
    value = mask_time_expressions(value)
    value = re.sub(r"\s+", "", value)
    value = _REUSE_PUNCT_RE.sub("", value).strip("。.")
    no_local = not (slots.district or slots.street or slots.grid_id or slots.street_candidates)
    if no_local and is_city_scope(text, slots):
        for alias in _CITY_REUSE_ALIASES:
            value = value.replace(alias, "全市")
    for op, canonical in (("sum", "总和"), ("argmax", "最高"), ("argmin", "最低")):
        for term in sorted(TERMS[op], key=len, reverse=True):
            value = value.replace(term, canonical)
    value = value.replace("的", "")
    value = _REUSE_POLITE_RE.sub("", value)
    value = _REUSE_HELP_RE.sub("", value)
    value = _REUSE_VERB_RE.sub("", value)
    return _REUSE_SUFFIX_RE.sub("", value)


def _request_fingerprint(text: str) -> str:
    """Structured request semantics; any added metric/stat/order/scope invalidates reuse."""
    from app.agents.conversation.delivery import explicit_outputs, metrics, operations
    from app.agents.lexicon import extract_slots, is_city_scope
    from app.agents.query.conditions import parse_source_policy, scoped_sections

    slots = extract_slots(text)
    sections = scoped_sections(text)
    try:
        source_policy = parse_source_policy(text)
    except Exception:
        source_policy = {}
    goals = explicit_outputs(text, sections)
    slot_info = {
        key: getattr(slots, key)
        for key in (
            "district", "street", "grid_id", "data_date", "date_range", "slot", "slot_window",
            "compare_districts", "top_n", "threshold", "count_of", "op", "time_explicit",
            "metric_ambiguous", "street_candidates", "date_out_of_range",
        )
    }
    payload = {
        "metrics": sorted(metrics(text)),
        "ops": sorted(operations(text)),
        "city": is_city_scope(text, slots),
        "slots": slot_info,
        "goals": [
            [goal.metric, goal.op, sorted((list(k), v) for k, v in goal.scope),
             sorted((list(k), v) for k, v in goal.predicates)]
            for goal in goals
        ],
        "sections": [
            [_normalize_reuse_text(section_text, section_slots), section_slots.metric, section_slots.data_date,
             list(section_slots.date_range or ()), section_slots.district, section_slots.street,
             section_slots.grid_id, section_slots.slot, list(section_slots.slot_window or ()),
             section_slots.top_n, section_slots.threshold, section_slots.op,
             is_city_scope(section_text, section_slots)]
            for section_text, section_slots in sections
        ],
        "source": source_policy,
    }
    return json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)


def _round_compact(value):
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return float(display_decimal(value, 4 if 0 < abs(value) < 1 else 2))
    if isinstance(value, dict):
        return {k: _round_compact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_round_compact(item) for item in value]
    return value


def compact(card):
    out = {k: card.get(k) for k in ("result_id", "status", "title", "answer", "facts", "window", "limitations")}
    if isinstance(out.get("facts"), dict):
        out["facts"] = _round_compact(out["facts"])
        # A scalar or a top-N result has no time-series coverage assertion.
        # Keep the v2 wire format, but do not present its defaults as evidence.
        if not out["facts"].get("curve") and not (
                card.get("chart_type") == "line" and out["facts"].get("slot_count")):
            out["facts"].pop("complete_day", None)
            out["facts"].pop("slot_count", None)
    if isinstance(out.get("window"), dict):
        out["window"] = _round_compact(out["window"])
    return out


class History:
    def __init__(self, request, budget, ports):
        self.version = [type(ports).__name__, str(getattr(ports, "version", "")),
                        sorted(getattr(ports, "sources", []) or []), str(getattr(ports, "mode", "")),
                        str(getattr(ports, "scenario", "")), budget.settings.chat_sample_scenario]
        self.allowed = budget.policy.sources
        self.store = get_chat_history_store()
        self.request, self.budget = request, budget
        self.reply = request.resume or request.followup
        self.sid = request.session_id
        self.owner: str | None = None
        saved = self.store.get_session_memory(self.sid) or {}
        self.pause = saved.get("pause") or {}
        self.messages = saved.get("messages") or []
        self.summary = saved.get("summary") or ""
        self.state = saved.get("active_state") or {}
        self.index = self.state.get("index", {})
        self.focus = request.focus_ref.result_id if request.focus_ref else self.state.get("focus")
        self.conditions = self.state.get("conditions") or {}
        if self.focus and not self.valid(self.focus):
            self.conditions = {}
            self.focus = None
        if request.focus_ref and self.focus:
            self.conditions = self.index[self.focus]["conditions"]
        self.event = self.state.get("event") or {}
        if self.focus != self.event.get("result_id"):
            self.event = {}
        self.pending_offer = self.state.get("pending_offer") or None
        self.pending_city = None
        self.pending_source_switch = None
        self.confirmed_city = False
        self.pending = {}
        self.cards = {}
        self.question = request.message
        self.rounds = 0
        if self.reply:
            options = self.pause["clarify"].get("options", [])
            reply = self.reply.text or next(x["label"] for x in options if x["id"] == self.reply.choice_id)
            self.question = self.pause["original_message"] + "。补充：" + reply
            self.rounds = self.pause.get("clarify_count", 0) + 1 if request.resume else 0
            self.focus = self.pause.get("focus")
        raw_ctx = request.context.model_dump(exclude_none=True) if request.context else {}
        if not self.messages:
            # Never let a dashboard playback slot silently hijack a brand-new question.
            raw_ctx.pop("slot", None)
            self.context = raw_ctx
        else:
            # Follow-up turns resolve dates from conversation memory / user text, never an implicit header picker.
            self.context = {}
        if self.reply:
            self.context = self.pause.get("context") or {}

    def valid(self, result_id):
        item = self.index.get(result_id)
        return bool(item and item.get("expires", 0) > time.time()
                    and set(item["sources"]) <= self.budget.policy.sources
                    and item.get("version") == self.version
                    and set(item.get("tools", [item["tool"]])) <= self.budget.policy.tools
                    and set(item.get("tables", [])) <= self.budget.policy.tables)

    def visible(self, result_id):
        return self.valid(result_id) and set(self.index[result_id]["sources"]) <= self.allowed

    def check_selection(self, result_ids):
        selected = self.request.focus_ref
        prior = set(result_ids) - self.cards.keys()
        if selected and prior and selected.result_id not in prior:
            raise ValueError("引用的历史结果与所选卡片不一致，请核实引用。")

    def card(self, result_id):
        if not self.valid(result_id):
            raise ValueError("引用不存在、已过期或无权访问。")
        if result_id in self.cards:
            return self.cards[result_id]
        turn = self.store.get_turn(self.sid, self.index[result_id]["turn_id"])
        for card in (turn or {}).get("result", {}).get("outputs", []):
            if card["result_id"] == result_id:
                return card
        raise ValueError("未找到引用的结果。")

    def resolve(self, references, allowed):
        evidence = []
        for ref in references:
            ref = Reference.model_validate(ref)
            card = self.card(ref.result_id)
            if card["status"] not in ("ok", "partial"):
                raise ValueError("这份结果没有可复用的有效数据。")
            if ref.use == "ordered_entities" and (card.get("facts") or {}).get("partition_by"):
                raise ValueError("分组榜没有统一的全局名次，请明确要沿用哪一组的名单。")
            if not set(self.index[ref.result_id]["sources"]) <= allowed:
                raise PermissionError("原结果来源与本次范围不符。")
            for eid in card["evidence_ids"]:
                ev = self.pending.get(eid) or self.store.get_evidence(self.sid, eid)
                if not ev or ev.get("status") != "ok" or ev.get("truncated") or (ev.get("coverage") or {}).get("truncated"):
                    raise ValueError("原始证据不完整，无法安全复算。")
                reused = dict(deepcopy(ev), result_id=ref.result_id, use=ref.use)
                for trace in reused.get("traces") or [reused.get("trace")]:
                    if trace:
                        trace.update(status="skipped", elapsed_ms=0,
                                     summary="复用已核实证据 · " + trace["summary"].removeprefix("复用已核实证据 · "))
                evidence.append(reused)
            if not any(e["result_id"] == ref.result_id for e in evidence):
                raise ValueError("缺少完整原始证据。")
        return evidence

    def remember(self, card, evidence, name, conditions, ports=None, references=()):
        rid = card["result_id"]
        self.cards[rid] = card
        for ev in evidence.values():
            eid = ev["evidence_id"]
            if eid not in self.pending and not self.store.get_evidence(self.sid, eid):
                self.pending[eid] = ev
        if card["status"] not in {"ok", "empty", "partial"}:
            return
        sources = {s["source_type"] for s in card["sources"]} | getattr(ports,"sources_read",set())
        tools = {name}
        tables = set(getattr(ports,"tables_read",set()))
        expires = time.time()+self.budget.settings.chat_evidence_ttl_sec
        for ref in references:
            original = self.index[ref.result_id]
            expires = min(expires, original["expires"])
            sources.update(original["sources"])
            tools.update(original.get("tools",[original["tool"]]))
            tables.update(original.get("tables", []))
        self.index[rid] = dict(version=self.version, turn_id=self.budget.policy.turn_id, tool=name,
                               sources=sorted(sources), tools=sorted(tools), tables=sorted(tables), expires=expires,
                               depends_on=[r.result_id for r in references],
                               conditions=conditions, title=card["title"], status=card["status"],
                               window=card["window"])
        # Never let an empty result overwrite an existing valid focus or active conditions.
        if card["status"] != "empty" or not self.focus:
            self.focus = rid
            if card["status"] != "empty" and name != "analyze_curve":
                self.conditions = conditions

    def _reusable_turn(self, turn_id: str, result: dict, goals=()):
        """Validate a prior stored turn as a complete, stable historical receipt set."""
        if not isinstance(result, dict) or result.get("archived"):
            return None
        if result.get("status") != "answered" or result.get("unmet") or result.get("clarify"):
            return None
        # Reconciliation explicitly asks for fresh independent proof; never replay it silently.
        if result.get("reconciliation_requested") or result.get("reconciliation"):
            return None
        outputs = result.get("outputs") or []
        if not outputs:
            return None
        items = []
        for out in outputs:
            if not isinstance(out, dict) or out.get("status") != "ok":
                return None
            rid = out.get("result_id")
            if not rid:
                return None
            meta = self.index.get(rid)
            if not meta or not self.visible(rid):
                return None
            if meta.get("tool") not in ("query_data", "compare_realtime_load"):
                return None
            if not meta.get("sources") or not set(meta["sources"]) <= {"mysql", "hive", "hbase"}:
                return None
            if (out.get("facts") or {}).get("data_freshness", {}).get("channel") != "history":
                return None
            if (out.get("table") or {}).get("truncated"):
                return None
            reference = Reference(result_id=rid, use="facts")
            try:
                self.resolve([reference], self.allowed)
            except (ValueError, PermissionError):
                return None
            items.append((deepcopy(out), meta, reference))
        if goals:
            from app.agents.conversation.delivery import audit
            _, missing = audit(goals, [out for out, _, _ in items])
            if missing:
                return None
        return {"turn_id": turn_id, "items": items, "primary": result.get("primary_result_id"),
                "answer": str(result.get("answer") or "")}

    def reuse_fixed_history(self, goals=()):
        """Reuse a complete identical fixed-history turn from this session.

        Supports single or multi-output turns. Reuse requires the same canonical
        question and structured request fingerprint; appending stats such as
        “最高/排序” changes both and therefore forces a new execution.
        """
        if self.request.resume or self.request.followup or self.request.focus_ref or not self.messages:
            return None
        current_fp = _request_fingerprint(self.question)
        current_text = _normalize_reuse_text(self.question)
        current_canonical = _canonical_question(self.question)
        for message in reversed(self.messages):
            if not isinstance(message, dict) or message.get("unmet") or not message.get("result_id"):
                continue
            prior_question = str(message.get("question") or "")
            if not prior_question:
                continue
            exact_question = _canonical_question(prior_question) == current_canonical
            semantic_question = _normalize_reuse_text(prior_question) == current_text
            legacy_threshold = (
                self.conditions.get("threshold") is not None
                and _comparison_key(prior_question) == _comparison_key(self.question)
            )
            if not (exact_question or semantic_question or legacy_threshold):
                continue
            if _request_fingerprint(prior_question) != current_fp:
                continue
            turn_id = message.get("turn_id") or (self.index.get(message["result_id"]) or {}).get("turn_id")
            if not turn_id:
                continue
            row = self.store.get_turn(self.sid, str(turn_id))
            result = (row or {}).get("result") or {}
            candidate = self._reusable_turn(str(turn_id), result, goals=goals)
            if candidate:
                candidate["match"] = "exact" if exact_question else "semantic"
                return candidate
        return None

    def select_event(self, ref, text, fact=None):
        """Only verified, adjacent measurements can become the focus of a handover."""
        if not self.visible(ref):
            return
        card = self.card(ref)
        facts = card.get("facts") or {}
        if not fact:
            changes = [k for k in ("drop", "rise")
                       if facts.get(k+"_kw") and f"{display_decimal(abs(facts[k+'_kw'])):.2f}" in text.replace(",","")]
            if len(changes)==1:
                fact = changes[0]
        if fact not in ("drop", "rise") or not facts.get(fact+"_slot"):
            return
        slot = int(facts[fact+"_slot"])
        start, end = slot_to_time_label(slot-1), slot_to_time_label(slot)
        if start not in text or end not in text:
            return
        delta = facts.get(fact+"_kw")
        if delta is None:
            return
        label = "最大回落" if fact == "drop" else "最大上升"
        self.event = dict(result_id=ref, kind=fact, date=facts.get("date"), start=start, end=end,
                          summary=f"{label}在 {start} 至 {end}，变化量为 {display_decimal(delta):+,.2f} kW。",
                          limitations=card["limitations"])

    def payload(self, *, include_history: bool = True):
        if not include_history:
            # A self-contained new question must not inherit the previous turn's
            # active conditions/focus/results as if they were current constraints.
            return dict(question=self.question, recent=[], summary="", focus_event=None,
                        conditions={}, page_defaults=self.context, focus=None, results={},
                        observations=[compact(c) for c in self.cards.values()], new_topic=True)
        recent = [m if not m.get("result_id") or self.visible(m["result_id"]) else
                  {"question":m["question"], "answer":"原证据不可用，请重新查询。"} for m in self.messages]
        event = self.event if self.visible(self.focus) and self.event.get("result_id")==self.focus else None
        offer = valid_offer(self.pending_offer)
        out = dict(question=self.question, recent=recent, summary=self.summary, focus_event=event,
                   conditions=self.conditions, page_defaults=self.context,
                   focus=({"result_id": self.focus} if self.focus in self.cards else compact(self.card(self.focus)))
                   if self.visible(self.focus) else None,
                   results={k:{field:v[field] for field in ("tool","title","status","window","conditions")}
                            for k,v in self.index.items() if self.visible(k)},
                   observations=[compact(c) for c in self.cards.values()])
        if offer:
            out["pending_offer"] = {"kind": offer.kind, "prompt": offer.prompt}
        return out

    def save(self, data):
        settings = self.budget.settings
        pause = {}
        if data.clarify:
            pause = dict(turn_id=data.turn_id, partial=data.status == "partial", version=self.version,
                         original_message=self.question, focus=self.focus,
                         clarify_count=self.rounds, clarify=data.clarify.model_dump(), context=self.context,
                         expires=time.time()+settings.chat_evidence_ttl_sec)
            if self.pending_city is not None:
                pause["pending_city"] = self.pending_city
            if self.pending_source_switch:
                pause["pending_source_switch"] = self.pending_source_switch
        if self.request.resume and self.messages:
            self.messages.pop()
        self.messages.append(dict(question=self.question, answer=data.answer[:800],
                                  unmet=[str(u)[:80] for u in (data.unmet or [])[:3]],
                                  result_id=data.primary_result_id or self.focus,
                                  turn_id=self.budget.policy.turn_id))
        while len(self.messages)>settings.chat_memory_window:
            old = self.messages.pop(0)
            self.summary = (self.summary + "\n" + old["question"] + " " + ("曾查询数据" if old.get("result_id") else old["answer"][:120]))[-1400:]
        keys = list(self.index)[-settings.chat_evidence_index_limit:]
        index = {k:self.index[k] for k in keys if self.valid(k)}
        saved_offer = self.pending_offer if valid_offer(self.pending_offer) else None
        with self.store.transaction():
            if self.owner:
                self.store.check_session(self.sid, self.owner)
            self.store.save_turn(self.sid, data.turn_id, self.question, self.conditions.get("date") or "",
                                 data.model_dump(mode="json"))
            self.store.register_request(self.request, data.turn_id)
            for eid, ev in self.pending.items():
                self.store.save_evidence(self.sid, data.turn_id, ev["task_id"], eid, ev)
            self.store.upsert_session_memory(self.sid, summary=self.summary, messages=self.messages, pause=pause,
                                             active_state=dict(index=index, focus=self.focus, conditions=self.conditions,
                                                               event=self.event if self.event.get("result_id")==self.focus else {},
                                                               pending_offer=saved_offer))
