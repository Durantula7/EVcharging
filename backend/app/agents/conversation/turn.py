"""The main agent observes actual outcomes between decisions. Concurrency is per decision."""
from __future__ import annotations

import asyncio
import json
import logging
import re
import time

from pydantic import ValidationError

from app.agents.business import BUSINESS_GUIDE, run_business
from app.agents.business.contracts import MODELS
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
from app.agents.evidence.verify import _CURVE_CLAIM, checked_reply_detail, has_empirical_claim
from app.agents.evidence.report import verify_and_build_output
from app.agents.llm import FALLBACK_NOTICE
from app.agents.lexicon import VALID_DATE_MAX, VALID_DATE_MIN, extract_slots, normalize_calendar_day
from app.agents.query.conditions import OutsideCoverage, parse_source_policy
from app.agents.runtime.execution import AuthorizedPorts, DataRequest, SourceConstraint, new_id
from app.agents.semantic.metrics import METRIC_REGISTRY
from app.agents.tools import build_default_tool_registry
from app.schemas.chat import ChatTurnData, ChatOutput, Progress

logger = logging.getLogger(__name__)
TITLES = {"query_data":"查询业务数据", "compare_realtime_load":"对比负荷与同期",
          "analyze_forecast_risk":"核对预测风险", "diagnose_fault_window":"核对故障与缺测",
          "analyze_supply_gap":"评估供需", "analyze_curve":"分析已有曲线"}
NO_READ = re.compile(r"(?:先别|不要|不用|无需|禁止|别|停止|不再|不)(?:再|重|重新|去|另|新|额外|继续|访问数据库|新增)*(?:查(?:询)?(?!看)|读|取数|调库|访问数据)|只(?:根据|基于|用)(?:刚才|上次|已有|现有|上述)|为什么不用\s*(?:hbase|mysql|hive)", re.I)


_TRANSIENT_PRE_EXEC_CODES = frozenset({
    "INVALID_TASK", "MISSING_SCOPE", "EMPTY_SQL", "AST_REJECTED", "BIND_REJECTED",
})
_DANGLING_LEAD_RE = re.compile(r"^(?:需要说明|补充说明|需要注意的是|注意|该值|这一数值|以上|其中|另外|此外|注[：:])")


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
    focus_id: str | None,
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
    if focus_id and any(r.get("result_id") == focus_id for r in required_refs):
        f_card = next(r for r in required_refs if r.get("result_id") == focus_id)
        f_ids = {str(x) for x in (f_card.get("result_id"), *(f_card.get("evidence_ids") or [])) if x}
        if f_ids and not (f_ids & matched_ref_ids):
            return False
    # For ranking cards, require 100% of ranked row entities to survive (prevents B3/T04 truncated rankings).
    for r in required_refs:
        spec = r.get("query_spec") or (r.get("semantic") or {}).get("query_spec") or {}
        rows = (r.get("table") or {}).get("rows") or r.get("rows") or []
        if spec.get("intent") == "ranking" and rows:
            for row in rows:
                name = row.get("street") or row.get("district") or row.get("grid_id")
                if name and str(name) not in kept_text:
                    return False
    return True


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
            if top_n == 1:
                suffix = "最低" if qspec.get("direction") == "ASC" else "最高"
            elif top_n:
                suffix = f"Top{top_n}"
            else:
                suffix = "排名"
        elif intent == "compare":
            suffix = "对比"
        elif intent == "filter" and qspec.get("count_of") == "grid_id":
            suffix = "阈值网格数"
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
                 "metric", "intent", "group_by", "top_n", "direction", "op", "threshold", "count_of", "compare_districts")
        and v not in (None, "", [])
    }
    for key, val in (
        ("district", slots.district), ("street", slots.street), ("grid_id", slots.grid_id),
        ("date", slots.data_date), ("date_range", list(slots.date_range) if slots.date_range else None),
        ("slot", slots.slot), ("slot_window", list(slots.slot_window) if slots.slot_window else None),
        ("metric", slots.metric), ("top_n", slots.top_n), ("op", slots.op), ("threshold", slots.threshold),
        ("count_of", slots.count_of), ("compare_districts", list(slots.compare_districts) if slots.compare_districts else None),
    ):
        if val not in (None, "", []):
            merged[key] = val
    merged.update(scope)
    if merged.get("date_range"):
        merged.pop("date", None)
    sig: dict[str, object] = {
        "allowed": sorted(source.allowed()),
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
        restrictions = re.sub(r"(?:不要|别|不用|不|禁止|无需)(?:查询?|读取?)\s*(?:hbase|mysql|hive)",
                              "", self.history.question, flags=re.I)
        self.no_reads = bool(NO_READ.search(restrictions))
        self.progress = {}
        self.seen = set()
        self.order = {}
        self.receipts = set()
        self.unavailable = []
        self.failed_query_sigs: set[str] = set()
        self.realtime_mismatch: list[tuple[dict, dict]] = []
        self.guard_notes: list[str] = []
        self._self_heal_used = False
        self.unmet = []
        self.transient_cards = {}
        self.query_succeeded = False
        self.model_answered_clean = False
        self.answer = ""
        self.clarify = None
        self.boundary = False
        self.context = {}
        self.policy = SourceConstraint()

    def stage(self, call_id, actor, title, status, detail=""):
        item = Progress(call_id=call_id, actor=actor, title=title, status=status, detail=detail,
                        elapsed_ms=round((time.monotonic()-self.started)*1000, 1)).model_dump()
        self.progress[call_id] = item
        self.emit("progress", progress=item)

    def clarify_with(self, text):
        self.clarify = DECISION.validate_python(question_for_user(text)).clarify

    def _source(self, source, *, name: str = "", spec=None):
        if self.policy.required and source.required and self.policy.required != source.required:
            raise PermissionError("工具选择与指定来源冲突。")
        req = self.policy.required or source.required
        # Strip model-invented required=hive/hbase when the user did not request them
        # (preserve HBase only for street/grid point lookups, and never touch exclude).
        if not self.policy.required and req in ("hive", "hbase"):
            allow_hbase_point = (
                name == "query_data"
                and req == "hbase"
                and spec is not None
                and bool(getattr(spec.scope, "street", "") or getattr(spec.scope, "grid_id", ""))
            )
            if not allow_hbase_point:
                req = None
        return SourceConstraint(required=req,
                                exclude=sorted(set(self.policy.exclude) | set(source.exclude)))

    def add_result(self, card, evidence, name, conditions, ports=None, references=()):
        self.b.check()
        self.history.remember(card, evidence, name, conditions, ports, references)
        if name == "compare_realtime_load" and card["status"] == "ok":
            offer = build_common_grid_offer(card, conditions, self.owner.settings.chat_evidence_ttl_sec)
            if offer:
                self.history.pending_offer = offer
        self.emit("result", output=card)
        if card["status"] not in {"ok", "empty", "partial"}:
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

    async def execute(self, invocation, position):
        name, args = invocation.tool, invocation.arguments
        call_id = new_id()
        title = TITLES.get(name, "工具校验")
        actor = "data" if name == "query_data" and not self.offline else "tool"
        self.stage(call_id, actor, title, "running")
        try:
            self.b.reserve_tool(name)
            spec = MODELS.get(name, DataRequest).model_validate(args)
            source = self._source(spec.source, name=name, spec=spec)
            if self.no_reads and (name == "query_data" or not spec.references):
                raise PermissionError("按本轮要求未读取新数据，可指定已查询的结果继续分析。")
            # Guard 2: Citywide explicit question must not leak a local district/street/grid filter.
            q_slots = extract_slots(self.history.question, street_cache=self.owner.street_cache)
            if (
                re.search(r"全市|全上海", self.history.question)
                and not (q_slots.district or q_slots.street or q_slots.grid_id)
                and (spec.scope.district or spec.scope.street or spec.scope.grid_id)
            ):
                raise ValueError("原问明确查询全市范围，不能附带局部行政区、街镇或网格筛选。")
            # Guard 3: Clock-only historical question without realtime/comparison cues must not call
            # compare_realtime_load; fixed historical date comparisons must not use window_mode='latest'.
            if name == "compare_realtime_load":
                is_clock_only = bool(
                    q_slots.slot is not None
                    or re.search(r"\d{1,2}\s*[:：点时]|第\s*\d+\s*段", self.history.question)
                )
                if (
                    is_clock_only
                    and not spec.references
                    and not re.search(
                        r"实时|最新|当前|刚完成|现在|此刻|同期|同一时段|前[一二三四五六七1-7][天日]|往常|过去|共同网格|共同样本|六天都有|对比|比较|各日|有效网格",
                        self.history.question,
                    )
                ):
                    raise ValueError("原问未涉及实时窗口或同期比较，查询历史钟点请改用 query_data。")
                if (
                    spec.window_mode == "latest"
                    and spec.scope.date
                    and spec.scope.date != VALID_DATE_MAX
                    and not re.search(r"最新|实时|刚完成|当前|现在|此刻", self.history.question)
                ):
                    raise ValueError("指定历史日期的同期比较不能使用 latest 实时锚点，请改用 window_mode='fixed'。")
            # Rephrasing a calculation does not justify re-running it with identical inputs.
            signature = spec.model_dump()
            if name != "query_data":
                signature.pop("objective")
                signature.pop("requirements")
            key = json.dumps([name, signature], sort_keys=True)
            if key in self.seen:
                self.stage(call_id, actor, title, "skipped", "沿用相同条件下的已有结果")
                return
            self.seen.add(key)
            refs = self.history.resolve(spec.references, source.allowed())
            skip_reason = self.prior_failure(name, spec, refs, source)
            if skip_reason:
                self.stage(call_id, actor, title, "skipped", skip_reason)
                if skip_reason not in self.guard_notes:
                    self.guard_notes.append(skip_reason)
                return
            args = spec.model_dump(exclude_unset=True)
            if "scope" in args:
                args["scope"] = {k:v for k,v in args["scope"].items() if v not in (None,"")}
            args.update(source=source.model_dump(), original_question=self.history.question,
                        resolved_refs=refs, context=self.context)
            ports = AuthorizedPorts(self.owner.ports, self.b, source, call_id, read=not self.no_reads)
            cfg = dict(budget=self.b, ports=ports, tools=build_default_tool_registry(ports=ports),
                       settings=self.owner.settings, street_cache=self.owner.street_cache,
                       llm_client=self.owner.llm_client, turn_id=self.b.policy.turn_id, call_id=call_id,
                       sql_budget=self.b.sql, deadline=self.b.deadline, window_cache=self.b.windows,
                       next_id=new_id, allow_reads=not self.no_reads)
            if not self.offline:
                cfg["decide"] = self.decide
            conditions = dict(self.context)
            if name == "query_data":
                args.update(task_id=call_id, turn_id=self.b.policy.turn_id)
                receipts = await run_data(args, cfg)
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
            success = bool(parts)
            for part in parts:
                evs = part["evidence"]
                first = next(iter(evs.values()), {})
                task = dict(part["task"], result_id=new_id())
                card = verify_and_build_output(task, finding=part["finding"], relevant_evidence=evs,
                                               offline=self.offline)
                if first.get("requirements"):
                    checks = first["requirements"]
                    card["facts"]["requirements"] = checks
                    if card["status"] == "ok" and all(item["state"] == "unmet" for item in checks):
                        card.update(status="unverified", answer="查询结果未覆盖所需指标或维度，无法据此回答。", facts={"requirements": checks},
                                    table=None, chart=None, chart_spec=None, chart_type="none", link=None, map_spec=None)
                for gap in first.get("unmet") or []:
                    if gap not in self.unmet:
                        self.unmet.append(gap)
                if first.get("data_status") == "partial" and card["status"]=="ok":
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
                query = (card.get("semantic") or {}).get("query_spec") or {}
                conditions.update({k:v for k,v in query.items() if k not in {"source", "street_keys"}})
                conditions["source"] = source.model_dump()
                # Different tool invocations may end up with the same validated result.
                receipt = json.dumps([name,card["status"],card["answer"],card["window"],
                                      card["sources"],card["facts"],card["table"]],sort_keys=True,default=str)
                if receipt in self.receipts:
                    continue
                self.receipts.add(receipt)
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
                    if card["status"] in ("ok", "partial"):
                        self.query_succeeded = True
                    elif (card["status"] == "insufficient"
                          and first.get("error_code") in _TRANSIENT_PRE_EXEC_CODES
                          and first.get("actual_source") in ("", "未执行")
                          and not card.get("sources")):
                        # Remember pre-execution delegation-planning errors so a later successful
                        # retry in the same turn does not keep obsolete error lines in the reply.
                        gaps = list(first.get("unmet") or [])
                        if card["answer"] not in gaps:
                            gaps.append(card["answer"])
                        self.transient_cards[card["result_id"]] = gaps
                success &= card["status"] == "ok"
            self.stage(call_id, actor, title, "ok" if success else "failed", f"返回 {len(parts)} 项")
            return
        except (PermissionError, ValueError) as exc:
            message = "工具参数不符合约定，已停止本次调用。" if isinstance(exc, ValidationError) else str(exc)[:240]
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
        self.stage(call_id, actor, title, "failed", message)
        card = ChatOutput(result_id=new_id(), title=title, status=status, answer=message, query_method="unknown")
        self.add_result(card.model_dump(), {}, name, {})

    async def run(self):
        h = self.history
        try:
            self.policy = SourceConstraint.model_validate(parse_source_policy(h.question))
            # Semantic-split source inheritance: NEVER inherit `required`; ONLY inherit explicit
            # `exclude` constraints on immediate follow-ups.
            if self.policy == SourceConstraint() and re.match(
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

        # Minimal server-side PendingOffer short-reply handler (0 LLM)
        active_offer = valid_offer(h.pending_offer)
        h.pending_offer = None
        if is_short_reject(h.question) and active_offer:
            self.answer = "好的，暂不按共同网格复算。"
            return
        if is_short_affirm(h.question):
            if active_offer:
                offer_refs = active_offer.arguments.get("references") or []
                if all(h.visible(r.get("result_id")) for r in offer_refs if isinstance(r, dict)):
                    await self.execute(Invocation(tool=active_offer.tool, arguments=dict(active_offer.arguments)), 0)
                    return
                self.answer, self.boundary = "原比对窗口已失效或与当前来源限制不符，请重新查询。", True
                return
            self.answer = "请说明您想查询的具体区域、日期和指标，例如「浦东新区 9 月 7 日充电量前 5 街道」。"
            return

        slots = extract_slots(h.question,street_cache=self.owner.street_cache)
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
        hints = {k:v for k,v in {
            "date":slots.data_date, "date_range":slots.date_range, "slot":slots.slot,
            "slot_window":slots.slot_window, "district":slots.district, "street":slots.street,
            "grid_id":slots.grid_id, "compare_districts":slots.compare_districts,
            "ambiguous_street":slots.street_candidates, "outside_history":slots.date_out_of_range,
        }.items() if v}
        for _ in range(self.b.settings.chat_max_decisions):
            self.b.check()
            raw = None
            if not self.offline:
                cid = new_id()
                self.stage(cid,"main","核对问题和证据","running")
                payload = dict(h.payload(), question=normalize_calendar_day(h.question),
                               no_reads=self.no_reads, scope_hints=hints,
                               remaining_reads=self.owner.settings.chat_max_reads-self.b.usage["reads"])
                if self.guard_notes:
                    payload["notes"] = list(self.guard_notes)
                raw = await self.decide(MAIN + BUSINESS_GUIDE, payload, "main")
                self.stage(cid,"main","核对问题和证据","ok" if raw else "failed")
                if not raw and h.cards:
                    self.unmet.append("主模型未能继续核对，以下为已核实的分项。")
                    return
            if raw is None:
                self.offline = True
                self.stage(new_id(), "runtime", "本地快捷查询", "ok", FALLBACK_NOTICE)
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
            try:
                action = DECISION.validate_python(raw)
            except ValidationError:
                if h.cards:
                    return
                self.unmet.append("未获得有效的工具决策。")
                return
            if isinstance(action, Clarify):
                self.clarify = action.clarify
                return
            if isinstance(action, Answer):
                # Guard 4: 1-step ReAct self-heal when model falsely refuses a registered metric
                # or echoes a stale historical curve for a "最新 + 同期" question without reading.
                if not self.offline and not self.no_reads and not h.cards and not self._self_heal_used:
                    if (
                        slots.metric
                        and slots.metric in METRIC_REGISTRY
                        and re.search(
                            r"(?:没有|暂无|不包含|不支持|查不到|无法查询|缺少)[^。！？\n]{0,14}"
                            r"(?:车流量|车辆数|充电车|负荷|充电量|负载率|缺测率|桩数|充电桩|网格)",
                            action.answer,
                        )
                    ):
                        self._self_heal_used = True
                        mdef = METRIC_REGISTRY[slots.metric]
                        self.guard_notes.append(
                            f"系统指标目录已完整支持 {mdef.key}（{mdef.label}），请直接调用 query_data 查询，不要误拒答。"
                        )
                        continue
                    if (
                        re.search(r"最新|实时|刚完成", h.question)
                        and re.search(r"同期|前[一二三四五1-5][天日]|同一时段", h.question)
                        and action.refs
                        and all((h.index.get(r) or {}).get("tool") != "compare_realtime_load" for r in action.refs)
                    ):
                        self._self_heal_used = True
                        self.guard_notes.append(
                            "用户请求最新实时窗口与同期对比，不能仅复述旧历史曲线卡片，请调用 compare_realtime_load。"
                        )
                        continue
                self.boundary = action.action == "boundary"
                self.unmet.extend(action.unmet)
                if action.action == "answer" and not action.unmet:
                    self.model_answered_clean = True
                try:
                    # Failed current actions can be mentioned as gaps, never as factual evidence.
                    usable = [k for k in action.refs if k not in h.cards or h.valid(k)]
                    refs = [h.card(k) for k in usable]
                    if any(not set(h.index[k]["sources"]) <= self.policy.allowed() for k in usable):
                        raise ValueError("引用与指定来源不符")
                except ValueError:
                    self.unmet.append("无法核验所引用的结果。")
                    return
                if refs and (len(refs)==1 or h.focus not in usable):
                    h.focus = usable[0]
                if self.offline and refs:
                    self.answer = refs[-1]["answer"]
                else:
                    text, rejected, matched_ids = checked_reply_detail(
                        action.answer, refs, action.refs,
                        user_messages=[m["question"] for m in h.messages] + [h.question],
                    )
                    if not rejected:
                        self.answer = text
                    elif self.boundary and not refs and action.answer.strip() and not has_empirical_claim(action.answer):
                        self.answer = action.answer.strip()
                    elif _partial_reply_acceptable(text, action.answer, refs, matched_ids, h.focus):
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
                            verified = "\n".join(o["answer"] for o in refs if o.get("answer"))
                        self.answer = "\n".join([verified, *[n for n in notes if n not in verified]]).strip()
                    elif not h.cards:
                        if h.event and h.event.get("result_id") in action.refs:
                            self.answer = h.event["summary"] + " ".join(h.event["limitations"][:1])
                        if not self.answer:
                            self.unmet.append("缺少支持该结论的可核验结果。")
                self.answer = re.sub(r"\*\*([^*\n]+)\*\*", r"\1", self.answer)
                if action.pending_offer and valid_offer(action.pending_offer.model_dump()):
                    h.pending_offer = action.pending_offer.model_dump()
                if h.focus in action.refs:
                    h.select_event(h.focus, self.answer, action.focus_fact)
                return
            before = len(h.cards)
            async with asyncio.TaskGroup() as group:
                for position, invocation in enumerate(action.calls):
                    group.create_task(self.execute(invocation,position))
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
            if self.clarify or self.offline or len(h.cards) == before:
                return
            if action.return_direct and len(action.calls) == 1 and len(h.cards) == 1 and not self.unmet and not self.transient_cards:
                op = action.calls[0]
                only_card = next(iter(h.cards.values()))
                benign_limits = {
                    "本项使用本地样例数据。",
                    "模型未参与本项解读，使用已校验的规则/算子模板。",
                }
                real_limits = [x for x in (only_card.get("limitations") or []) if x not in benign_limits]
                if (
                    op.tool == "query_data"
                    and len(op.arguments.get("requirements", [])) <= 1
                    and only_card.get("status") == "ok"
                    and only_card.get("query_method") in ("semantic", "template", "tool_lookup")
                    and not real_limits
                    and not re.search(r"如果|若|不一致|有差异|再按|否则|并且.*复算", h.question)
                ):
                    return
        self.unmet.append("本轮决策额度已用完。")

    def finish(self, stop=None):
        h = self.history
        # If an early pre-execution INVALID_TASK retry was later resolved in the same turn,
        # drop its stale unmet strings (keep outputs immutable to match streamed result events).
        if self.query_succeeded and self.model_answered_clean and self.transient_cards:
            stale = {msg for msgs in self.transient_cards.values() for msg in msgs}
            self.unmet = [x for x in self.unmet if x not in stale]
        cards = list(h.cards.values())
        valid = [c for c in cards if c["status"] in ("ok","partial")]
        if self.clarify and (h.rounds >= 2 or cards):
            self.unmet.append(self.clarify.question)
            self.clarify = None
        if stop:
            for item in self.progress.values():
                if item["status"] == "running":
                    item.update(status="skipped", detail=stop)
            self.clarify = None
            self.unmet.append(stop)
        if stop == "已取消。":
            status = "partial" if valid else "cancelled"
        elif self.clarify:
            status = "clarify"
            self.answer = self.clarify.question
        elif valid:
            status = "partial" if self.unmet or self.boundary or any(c["status"]=="partial" for c in cards) else "answered"
        elif stop or any(c["status"] in ("timeout","unavailable","unverified") for c in cards):
            status = "failed"
        elif cards and all(c["status"] == "empty" for c in cards) and not self.boundary:
            status = "answered"
        elif cards or self.unmet or self.boundary or not self.answer:
            status = "boundary"
        else:
            status = "answered"
        lines = [self.answer] if self.answer else [c["answer"] for c in (valid or cards)]
        lines.extend(x for x in self.unmet if x not in lines and not (self.answer and x in self.answer))
        answer = "\n".join(dict.fromkeys(filter(None, lines))) or "当前无法核实该问题。"
        if self.offline:
            answer += "\n" + FALLBACK_NOTICE
        primary = (valid or cards or [{}])[0].get("result_id")
        if h.focus in h.cards:
            primary = h.focus
        data = ChatTurnData(session_id=h.sid, turn_id=self.b.policy.turn_id, status=status, answer=answer,
                            outputs=cards, primary_result_id=primary, unmet=list(dict.fromkeys(self.unmet)),
                            progress=list(self.progress.values()), usage=self.b.usage, clarify=self.clarify,
                            elapsed_ms=round(1000*(time.monotonic()-self.started),1))
        h.save(data)
        return data
