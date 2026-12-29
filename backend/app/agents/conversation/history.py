"""Keep dialogue, query conditions, focus and evidence independently."""
from __future__ import annotations

import math
import time
from copy import deepcopy

from app.agents.chart import slot_to_time_label
from app.agents.conversation.pending_offer import valid_offer
from app.agents.storage import get_chat_history_store
from app.agents.runtime.execution import Reference


def _round_compact(value):
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return round(value, 4) if 0 < abs(value) < 1 else round(value, 2)
    if isinstance(value, dict):
        return {k: _round_compact(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_round_compact(item) for item in value]
    return value


def compact(card):
    out = {k: card.get(k) for k in ("result_id", "status", "title", "answer", "facts", "window", "limitations")}
    if isinstance(out.get("facts"), dict):
        out["facts"] = _round_compact(out["facts"])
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
        self.sid = request.session_id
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
        self.pending = {}
        self.cards = {}
        self.question = request.message
        self.rounds = 0
        if request.resume:
            options = self.pause["clarify"].get("options", [])
            reply = request.resume.text or next(x["label"] for x in options if x["id"] == request.resume.choice_id)
            self.question = self.pause["original_message"] + "。补充：" + reply
            self.rounds = self.pause.get("clarify_count", 0) + 1
            self.focus = self.pause.get("focus")
        raw_ctx = request.context.model_dump(exclude_none=True) if request.context else {}
        if not self.messages:
            # Never let a dashboard playback slot silently hijack a brand-new question.
            raw_ctx.pop("slot", None)
            self.context = raw_ctx
        else:
            # Follow-up turns resolve dates from conversation memory / user text, never an implicit header picker.
            self.context = {}
        if request.resume:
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
            if not set(self.index[ref.result_id]["sources"]) <= allowed:
                raise PermissionError("原结果来源与本次范围不符。")
            for eid in card["evidence_ids"]:
                ev = self.pending.get(eid) or self.store.get_evidence(self.sid, eid)
                if not ev or ev.get("status") != "ok" or ev.get("truncated") or (ev.get("coverage") or {}).get("truncated"):
                    raise ValueError("原始证据不完整，无法安全复算。")
                evidence.append(dict(deepcopy(ev), result_id=ref.result_id, use=ref.use))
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

    def select_event(self, ref, text, fact=None):
        """Only verified, adjacent measurements can become the focus of a handover."""
        if not self.visible(ref):
            return
        card = self.card(ref)
        facts = card.get("facts") or {}
        if not fact:
            changes = [k for k in ("drop", "rise")
                       if facts.get(k+"_kw") and f"{abs(facts[k+'_kw']):.2f}" in text.replace(",","")]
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
                          summary=f"{label}在 {start} 至 {end}，变化量为 {delta:+,.2f} kW。",
                          limitations=card["limitations"])

    def payload(self):
        recent = [m if not m.get("result_id") or self.visible(m["result_id"]) else
                  {"question":m["question"], "answer":"原证据不可用，请重新查询。"} for m in self.messages]
        event = self.event if self.visible(self.focus) and self.event.get("result_id")==self.focus else None
        offer = valid_offer(self.pending_offer)
        out = dict(question=self.question, recent=recent, summary=self.summary, focus_event=event,
                   conditions=self.conditions, page_defaults=self.context,
                   focus=compact(self.card(self.focus)) if self.visible(self.focus) else None,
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
            pause = dict(turn_id=data.turn_id, original_message=self.question, focus=self.focus,
                         clarify_count=self.rounds, clarify=data.clarify.model_dump(), context=self.context,
                         expires=time.time()+settings.chat_evidence_ttl_sec)
        if self.request.resume and self.messages:
            self.messages.pop()
        self.messages.append(dict(question=self.question, answer=data.answer[:800],
                                  unmet=[str(u)[:80] for u in (data.unmet or [])[:3]],
                                  result_id=data.primary_result_id or self.focus))
        while len(self.messages)>settings.chat_memory_window:
            old = self.messages.pop(0)
            self.summary = (self.summary + "\n" + old["question"] + " " + ("曾查询数据" if old.get("result_id") else old["answer"][:120]))[-1400:]
        keys = list(self.index)[-settings.chat_evidence_index_limit:]
        index = {k:self.index[k] for k in keys if self.valid(k)}
        saved_offer = self.pending_offer if valid_offer(self.pending_offer) else None
        with self.store.transaction():
            self.store.save_turn(self.sid, data.turn_id, self.question, self.conditions.get("date") or "",
                                 data.model_dump(mode="json"))
            for eid, ev in self.pending.items():
                self.store.save_evidence(self.sid, data.turn_id, ev["task_id"], eid, ev)
            self.store.upsert_session_memory(self.sid, summary=self.summary, messages=self.messages, pause=pause,
                                             active_state=dict(index=index, focus=self.focus, conditions=self.conditions,
                                                               event=self.event if self.event.get("result_id")==self.focus else {},
                                                               pending_offer=saved_offer))
