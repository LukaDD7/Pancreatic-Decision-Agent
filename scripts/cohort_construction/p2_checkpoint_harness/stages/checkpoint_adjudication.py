"""Adjudicate management candidate Checkpoints against prior evidence states.

The case-level agent reviews the complete provisional CP projection. Its output
remains a candidate audit: it neither confirms clinical decisions nor creates a
clinical Reference. Exact citations, clock direction and coverage are checked by
program code rather than delegated to the model's rationale.
"""
from __future__ import annotations

from collections import Counter
from copy import deepcopy
import json
import re

from ..tools import Tool, ToolError
from ..tools.proposals import ProposalStore
from ..tools.sources import SourceIndex
from .ordering import compare
from .actions import (
    action_ids_for_phase, get_action, reference_action, PHASES,
)


ADJUDICATION_FORMAT = "p2-checkpoint-adjudication-0.4.0"
MANAGEMENT_KIND = "MANAGEMENT_REASSESSMENT"
RETAIN = "RETAIN_CP"
SUPPORT = "SUPPORT_ONLY"
CONTEXT = "CONTEXT_ONLY"
REVIEW = "REVIEW_REQUIRED"
DISPOSITIONS = {RETAIN, SUPPORT, CONTEXT, REVIEW}
EVOLUTIONS = {
    "FIRST_VISIBLE", "NEW_EVIDENCE_ROUND", "SAME_ROUND_SUPPORT",
    "REPEATED_PLAN", "EXECUTION", "DIFFERENT_TASK", "UNCERTAIN",
}
SUPPORT_EVOLUTIONS = {"SAME_ROUND_SUPPORT", "REPEATED_PLAN", "EXECUTION"}
EVIDENCE_SOURCE_STATUSES = {
    "NOT_APPLICABLE", "ORIGINAL_OR_LOCAL_SOURCE",
    "EXTERNAL_RESTATEMENT", "UNATTRIBUTED_RESTATEMENT",
}
REVIEW_TAGS = {
    "EXTERNAL_EVIDENCE_ORIGINAL_NOT_VERIFIED",
    "UNATTRIBUTED_EVIDENCE_ORIGINAL_NOT_VERIFIED",
    "EVIDENCE_TIME_NOT_VERIFIED", "COMPARATOR_ORDER_UNRESOLVED",
    "EVIDENCE_RELATION_UNRESOLVED", "CURRENT_SOURCE_TIME_CONFLICT",
}
SECONDHAND_REVIEW_TAGS = {
    "EXTERNAL_RESTATEMENT": "EXTERNAL_EVIDENCE_ORIGINAL_NOT_VERIFIED",
    "UNATTRIBUTED_RESTATEMENT": "UNATTRIBUTED_EVIDENCE_ORIGINAL_NOT_VERIFIED",
}
INTERVAL_STATUSES = {
    "READ_AND_USED", "READ_NOT_NEW", "SKIPPED_FROM_INDEX", "UNCERTAIN",
}
INTERVAL_READ_STATUSES = {"READ_AND_USED", "READ_NOT_NEW"}
ACTOR = "case_level_adjudication_llm"
ACTION_REVIEW_ACTOR = "case_level_action_review_llm"
ACTION_REVIEW_FLAG = "ACTION_TASK_MISMATCH_REVIEW_REQUIRED"
REMOVE_ACTION_CP = "REMOVE_INDEPENDENT_CP"
RETAIN_ACTION_CP = "RETAIN_CP_WITH_ACTION"
ACTION_DISPOSITIONS = {REMOVE_ACTION_CP, RETAIN_ACTION_CP}

ADJUDICATION_SYSTEM_PROMPT = """你在完整Discovery和离线候选投影之后，先复审程序标记的检查执行—报告时间代理—手术边界及候选任务冲突，再审核一个病例的全部候选Checkpoint（CP）是否体现患者证据演化。
这些CP、动作和裁决都只是研究候选，不是临床真值、专家Reference或已确认的独立临床决策点。不要重新发现候选，不要修改CP或原文。

先加载checkpoint-adjudication技能，并按其中的最小必要读取流程工作。先用list_candidate_checkpoints逐页查看全部candidate_checkpoints及其review_flags。凡review_flags含ACTION_TASK_MISMATCH_REVIEW_REQUIRED的CP，先read_checkpoint_action_review_context，read_source从start=0完整读取至少一份当前来源及至少一份手术记录原文；若结果被spill为头尾预览，必须用read_spilled分页读完handle，再调用一次review_checkpoint_action。复审只能REMOVE_INDEPENDENT_CP撤销无独立评价任务的诊断CP，或RETAIN_CP_WITH_ACTION保留CP；后者可留空动作，也可自由描述字典外动作，动作不是必答题。管理CP不能由本工具删除。已撤销诊断CP立即退出后续comparator，程序自动重接最近保留状态。
动作复审全部完成后，每个MANAGEMENT_REASSESSMENT必须恰好调用一次adjudicate_checkpoint，其他诊断CP不需要证据演化裁决，全部完成后finish。

程序自动确定唯一最近保留、证据上下文或待核comparator，不允许Agent自行选择。每个管理CP先read_checkpoint_adjudication_context，再用read_source从start=0完整读取至少一份当前来源原文（end省略），不得以局部片段代替全文判断。管理comparator也必须至少完整读取一份原文，横向判断不能只看候选详情。same_time_candidate_states列出全部同刻候选及其来源；同刻不能决定先后，但不阻止语义归并，可横向比较后判SUPPORT_ONLY，或由新证据支持独立CP/证据上下文，只有语义关系也不明时才REVIEW。上下文的required_reports直接交付本次可读的必需报告。逐组核对timed_interval_report_groups；仅对未完整交付的代表项调用read_source，若上下文被分页则用handle读全或直接读取相应报告，核对程序已确定落在当前区间的原始报告；区间内检验已合并为一个批次，只需读取一个最新异常代表项，不代表已阅读所有检验项目，不得声称未看到新报告。SUPPORT_ONLY不需要证据引文，也不强制读取诊断comparator报告正文。只有准备声明NEW_EVIDENCE_ROUND或证据关系不清时，才用search_checkpoint_sources限定范围检索并按需读取原始证据；RETAIN或CONTEXT_ONLY的NEW_EVIDENCE_ROUND均须在当前上下文中读取诊断comparator目标报告，REVIEW无需为此补读诊断报告。

证据演化与独立管理CP是两个门槛。RETAIN_CP或CONTEXT_ONLY的NEW_EVIDENCE_ROUND都要求当前CP相对comparator出现新的或发生变化的患者信息，且承载该信息的当前来源不晚于当前CP。证据演化的底线是新增，不要求异常、阳性、具有专科特异性或实际改变管理方向。常规检验、术前监测、阴性结果和正常结果只要是在comparator之后新回报，仍构成证据演化，不得据此判无新增的SUPPORT_ONLY。证据演化与原始来源是否交付是两个维度：可以来自本院原始报告、外院证据，或当前文书对新增检查的复述。当前文书明确记载comparator之后的新检查、治疗经过或疗效变化时，即使原报告未交付，也可引用该复述并设置evidence_source_status=EXTERNAL_RESTATEMENT或UNATTRIBUTED_RESTATEMENT；程序自动生成来源及时间待核标签，不因原报告缺失否定证据演化。

同一未决管理问题下，证据可以连续积累，但只保留最能体现“新证据后的实质再评价”的代表CP；动作是否相似不是判断标准。准备保留时必须能从原文说明：新增证据推进了哪个具体未决问题，以及当前文书如何围绕该变化进行实质再评价。动作不变仍可保留，例如关键影像回答了此前可切除性不确定；动作不同也不能替代新增证据。若报告确实新增，但当前文书只是复述结果、重复既定计划或写下执行安排，没有推进未决问题的实质再评价，用CONTEXT_ONLY+NEW_EVIDENCE_ROUND并引用新增证据。该状态不形成独立评价CP，但推进后续comparator的证据时间线，避免下一CP重复利用同一证据；原文仍按原时钟保留，不回填为较早CP的当时可见信息。

新动作、新计划、转科和执行本身不是证据演化；comparator已有报告及其副本、后续文书对同一旧报告的复述和未来报告也不能作为新增证据。若原始报告可找到，仍须核对并引用原始报告，不能用后一份文书给旧证据重新定时。同刻不是必须REVIEW的理由，可依据原文判断同轮支持。只有证据是否新增、是否形成实质再评价或语义关系确实无法判断时才用REVIEW_REQUIRED+UNCERTAIN；该状态保留独立候选CP，并进入后续comparator全景，不等于已确认临床决策。

evidence_supports只提供source_id和逐字连续quote，不提供start/end。程序核验比较状态、来源时钟、报告身份、引文和span重叠；未来检查计划等与当前目标管理动作重叠的引文必须拒绝，不能靠关键词改判临床真值。逐项提交后立即继续，不要反复重新列出全部CP。
若返回SECONDARY_RESTATEMENT_REQUIRES_ORIGINAL_SOURCE，下一步必须read_source错误中列出的匹配候选，核对后用原始报告source_id和原文quote替换复述引文；不得原样重复提交。若返回EVIDENCE_ORIGINAL_REPORT_AFTER_CHECKPOINT，删除对应未来检验引文，不得标为来源未明；仅可另引当前时点已发生的新生理状态或治疗经过，否则改SUPPORT_ONLY，关系确实不明时改REVIEW_REQUIRED+UNCERTAIN。原报告不能证明严格晚于comparator或无法支持证据演化时，同样改判，不得继续用旧复述重试。若收到CONTEXT_EVIDENCE_ALREADY_CONSUMED，停止替换已消费引文；它证明该证据已消费，不等于关系不明，不得仅据此改REVIEW。若收到EVIDENCE_NOT_NEW_AFTER_COMPARATOR，按错误中的实际关系处理：明确早于comparator时不得改REVIEW；同刻或时间未知只表示不能证明严格晚于，可阅读后判同轮SUPPORT，确实因此无法判断新增关系时才REVIEW_REQUIRED+UNCERTAIN。有pending且当前形成实质再评价时，用pending原source_id提交RETAIN_CP；没有pending或其他真正新增证据且关系明确时，即使出现新动作、手术或转科计划，也改SUPPORT_ONLY，然后继续后续CP。"""


def _event_id(candidate, index):
    return candidate.get("event_id") or candidate.get("record_id") or (
        "candidate-%d" % index)


def _clock_value(item):
    return (item.get("clock") or {}).get("value")


class AdjudicationCheckpointIndex:
    """Read-only CP and member-candidate view for one provisional projection."""

    def __init__(self, checkpoints, candidates):
        self.checkpoints = list(checkpoints)
        self.by_id = {}
        self.returned_checkpoint_ids = set()
        self.read_checkpoint_ids = set()
        self.limitations = []
        self.member_spans = {}
        self.management_member_spans = {}
        self.member_span_problems = {}
        candidates_by_id = {}
        for position, candidate in enumerate(candidates):
            event_id = _event_id(candidate, position)
            if event_id in candidates_by_id:
                raise ValueError("DUPLICATE_CANDIDATE_EVENT_ID:" + event_id)
            candidates_by_id[event_id] = candidate
        self.candidates_by_id = candidates_by_id
        for checkpoint in self.checkpoints:
            checkpoint_id = checkpoint.get("checkpoint_id")
            if not isinstance(checkpoint_id, str) or not checkpoint_id:
                raise ValueError("CANDIDATE_CHECKPOINT_ID_REQUIRED")
            if checkpoint_id in self.by_id:
                raise ValueError("DUPLICATE_CANDIDATE_CHECKPOINT_ID:" + checkpoint_id)
            self.by_id[checkpoint_id] = checkpoint
            self._index_member_spans(checkpoint)

    @property
    def management_ids(self):
        return [checkpoint["checkpoint_id"] for checkpoint in self.checkpoints
                if checkpoint.get("kind") == MANAGEMENT_KIND]

    @property
    def action_review_ids(self):
        return [checkpoint["checkpoint_id"] for checkpoint in self.checkpoints
                if ACTION_REVIEW_FLAG in (checkpoint.get("review_flags") or [])]

    def require(self, checkpoint_id):
        checkpoint = self.by_id.get(checkpoint_id)
        if checkpoint is None:
            raise ToolError("UNKNOWN_CHECKPOINT_ID:" + str(checkpoint_id))
        return checkpoint

    def _limitation(self, checkpoint_id, event_id, code):
        problem = dict(checkpoint_id=checkpoint_id, member_event_id=event_id,
                       code=code)
        self.limitations.append(problem)
        self.member_span_problems.setdefault(checkpoint_id, []).append(problem)

    def _index_member_spans(self, checkpoint):
        checkpoint_id = checkpoint["checkpoint_id"]
        spans = []
        member_event_ids = list(checkpoint.get("member_event_ids") or ())
        event_ids = member_event_ids + [
            event_id for event_id in checkpoint.get("supporting_event_ids") or ()
            if event_id not in member_event_ids]
        for event_id in event_ids:
            candidate = self.candidates_by_id.get(event_id)
            if candidate is None:
                self._limitation(checkpoint_id, event_id,
                                 "MEMBER_CANDIDATE_NOT_SUPPLIED")
                continue
            action = candidate.get("candidate_action") or {}
            if not action.get("action_type") and not action.get("target"):
                continue
            span = deepcopy(candidate.get("span") or {})
            source_id = span.get("source_id")
            start, end, quote = span.get("start"), span.get("end"), span.get("quote")
            valid = (isinstance(source_id, str) and source_id
                     and isinstance(quote, str) and quote
                     and type(start) is int and type(end) is int
                     and 0 <= start < end and end == start + len(quote))
            if not valid:
                self._limitation(checkpoint_id, event_id,
                                 "MEMBER_CANDIDATE_SPAN_INVALID")
                continue
            spans.append(span)
        self.member_spans[checkpoint_id] = spans
        if checkpoint.get("kind") == MANAGEMENT_KIND:
            self.management_member_spans[checkpoint_id] = spans

    def diagnostic_target_source_ids(self, checkpoint):
        return list(checkpoint.get("source_ids") or ())

    def _member_candidate(self, event_id):
        candidate = self.candidates_by_id[event_id]
        return dict(
            event_id=event_id, record_function=candidate.get("record_function"),
            clock=deepcopy(candidate.get("clock") or {}),
            candidate_action=deepcopy(candidate.get("candidate_action") or {}),
            span=deepcopy(candidate.get("span") or {}))

    def _summary(self, checkpoint):
        result = dict(
            checkpoint_id=checkpoint["checkpoint_id"], kind=checkpoint.get("kind"),
            clock=deepcopy(checkpoint.get("clock") or {}),
            clock_basis=checkpoint.get("clock_basis"),
            time_basis=checkpoint.get("time_basis"),
            source_ids=list(checkpoint.get("source_ids") or ()),
            member_event_ids=list(checkpoint.get("member_event_ids") or ()),
            diagnostic_event_ids=list(checkpoint.get("diagnostic_event_ids") or ()),
            review_flags=list(checkpoint.get("review_flags") or []))
        if checkpoint.get("kind") != MANAGEMENT_KIND:
            result.update(
                candidate_actions=deepcopy(checkpoint.get("candidate_actions") or []),
                diagnostic_target_source_ids=self.diagnostic_target_source_ids(checkpoint))
        return result

    def detail(self, checkpoint_id):
        checkpoint = self.require(checkpoint_id)
        result = self._summary(checkpoint)
        result.update(
            support_source_ids=list(checkpoint.get("support_source_ids") or ()),
            supporting_event_ids=list(checkpoint.get("supporting_event_ids") or ()),
            candidate_actions=deepcopy(checkpoint.get("candidate_actions") or []),
            masked_spans=deepcopy(checkpoint.get("masked_spans") or []),
            review_status=checkpoint.get("review_status"),
            review_flags=list(checkpoint.get("review_flags") or []),
            candidate_status=checkpoint.get("candidate_status"),
            management_question=checkpoint.get("management_question"),
            member_candidates=[
                self._member_candidate(event_id)
                for event_id in checkpoint.get("member_event_ids") or ()
                if event_id in self.candidates_by_id],
            member_span_limitations=deepcopy(
                self.member_span_problems.get(checkpoint_id, [])))
        return result

    def tools(self):
        def list_candidate_checkpoints(kind=None, source_id=None, offset=0, limit=100):
            rows = [checkpoint for checkpoint in self.checkpoints
                    if (kind is None or checkpoint.get("kind") == kind)
                    and (source_id is None
                         or source_id in (checkpoint.get("source_ids") or ()))]
            rows.sort(key=lambda item: (_clock_value(item) or "9999",
                                        item["checkpoint_id"]))
            offset = max(0, int(offset))
            limit = max(1, min(200, int(limit)))
            page = rows[offset:offset + limit]
            self.returned_checkpoint_ids.update(item["checkpoint_id"] for item in page)
            return dict(total=len(rows), offset=offset, returned=len(page),
                        truncated=offset + len(page) < len(rows),
                        checkpoints=[self._summary(item) for item in page],
                        note=("候选CP及其Discovery动作均待审核；带ACTION_TASK_MISMATCH_REVIEW_REQUIRED"
                              "的CP先做动作复审，管理CP必须逐项做证据演化裁决。"))

        def read_candidate_checkpoint(checkpoint_id):
            detail = self.detail(checkpoint_id)
            self.read_checkpoint_ids.add(checkpoint_id)
            return detail

        def compare_checkpoint_clocks(left_checkpoint_id, right_checkpoint_id):
            return compare(self.require(left_checkpoint_id),
                           self.require(right_checkpoint_id))

        return [
            Tool(name="list_candidate_checkpoints",
                 description=("逐页列出全部候选CP的ID、kind、clock、member_event_ids和source_ids；"
                              "动作及span只在read_candidate_checkpoint按需读取。"),
                 input_schema=dict(type="object", additionalProperties=False,
                                   properties=dict(
                                       kind=dict(type="string"),
                                       source_id=dict(type="string"),
                                       offset=dict(type="integer", minimum=0),
                                       limit=dict(type="integer", minimum=1, maximum=200))),
                 run=list_candidate_checkpoints),
            Tool(name="read_candidate_checkpoint",
                 description="读取一个CP及其member candidate的原始span、动作和时钟。",
                 input_schema=dict(type="object", additionalProperties=False,
                                   required=["checkpoint_id"],
                                   properties=dict(checkpoint_id=dict(type="string"))),
                 run=read_candidate_checkpoint),
            Tool(name="compare_checkpoint_clocks",
                 description="比较两个CP的检索时钟；未知或同刻未决不能冒充严格更早。",
                 input_schema=dict(type="object", additionalProperties=False,
                                   required=["left_checkpoint_id", "right_checkpoint_id"],
                                   properties=dict(left_checkpoint_id=dict(type="string"),
                                                   right_checkpoint_id=dict(type="string"))),
                 run=compare_checkpoint_clocks),
        ]


class CheckpointAdjudicationStore:
    """Validated adjudications, keyed once per management candidate CP."""

    def __init__(self, *, checkpoint_index, source_index, task_time_bounds=None):
        self.checkpoints = checkpoint_index
        self.source_index = source_index
        self.task_time_bounds = deepcopy(task_time_bounds or {})
        self.proposals = ProposalStore(source_index=source_index)
        self.items = {}
        self.action_reviews = {}
        self.action_review_context_ids = set()
        self.retained_checkpoint_ids = {
            checkpoint_id for checkpoint_id, checkpoint in self.checkpoints.by_id.items()
            if checkpoint.get("kind") != MANAGEMENT_KIND}
        self.attempt_problems = []
        self.interval_listed = {}
        self.interval_reviews = {}
        self.interval_review_revisions = 0
        self.finished = False

    def _remember_problem(self, code, checkpoint_id):
        self.attempt_problems.append(dict(code=code, checkpoint_id=checkpoint_id))

    @staticmethod
    def _same_explicit_episode(left, right):
        left_episode = left.get("episode_id")
        right_episode = right.get("episode_id")
        return not left_episode or not right_episode or left_episode == right_episode

    def _latest_retained(self, checkpoint):
        earlier = []
        for checkpoint_id in self.retained_checkpoint_ids:
            candidate = self.checkpoints.by_id[checkpoint_id]
            if self._same_explicit_episode(candidate, checkpoint) \
                    and compare(candidate, checkpoint)["relation"] == "before":
                earlier.append(candidate)
        latest = []
        for candidate in earlier:
            if not any(other["checkpoint_id"] != candidate["checkpoint_id"]
                       and compare(candidate, other)["relation"] == "before"
                       for other in earlier):
                latest.append(candidate)
        return {candidate["checkpoint_id"] for candidate in latest}

    def _same_time_retained(self, checkpoint):
        return {candidate["checkpoint_id"]
                for candidate in self.checkpoints.checkpoints
                if candidate["checkpoint_id"] in self.retained_checkpoint_ids
                and candidate["checkpoint_id"] != checkpoint["checkpoint_id"]
                and self._same_explicit_episode(candidate, checkpoint)
                and compare(candidate, checkpoint)["relation"] == "same_time_unresolved"}

    def _context_chain(self, checkpoint_id):
        chain = []
        seen = set()
        while checkpoint_id and checkpoint_id not in seen:
            seen.add(checkpoint_id)
            item = self.items.get(checkpoint_id)
            if not item or item.get("disposition") != CONTEXT:
                break
            chain.append(checkpoint_id)
            checkpoint_id = item.get("comparator_checkpoint_id")
        return chain, checkpoint_id

    def _pending_context_evidence(self, checkpoint, *, latest, same_time):
        context_ids = []
        for checkpoint_id in sorted(latest | same_time):
            chain, _ = self._context_chain(checkpoint_id)
            context_ids.extend(chain)
        evidence = []
        for context_id in dict.fromkeys(context_ids):
            for citation in (self.items.get(context_id) or {}).get("evidence_supports", []):
                item = self.items[context_id]
                evidence.append(dict(
                    context_checkpoint_id=context_id, citation=deepcopy(citation),
                    evidence_source_status=item.get("evidence_source_status"),
                    review_tags=deepcopy(item.get("review_tags") or [])))
        return evidence

    def _consumed_state_evidence(self, *, latest, same_time):
        consumed = []
        pending = list(latest | same_time)
        seen = set()
        while pending:
            checkpoint_id = pending.pop()
            if checkpoint_id in seen:
                continue
            seen.add(checkpoint_id)
            item = self.items.get(checkpoint_id)
            if not item:
                continue
            consumed.extend(deepcopy(citation)
                            for citation in item.get("evidence_supports") or [])
            comparator_id = item.get("comparator_checkpoint_id")
            if comparator_id:
                pending.append(comparator_id)
        return consumed

    def _same_time_candidates(self, checkpoint):
        return [dict(self.checkpoints._summary(candidate),
                     adjudication_disposition=(
                         (self.items.get(candidate["checkpoint_id"]) or {}).get("disposition")))
                for candidate in self.checkpoints.checkpoints
                if candidate["checkpoint_id"] != checkpoint["checkpoint_id"]
                and compare(candidate, checkpoint)["relation"] == "same_time_unresolved"]

    def _unordered_states(self, checkpoint):
        problems = []
        for candidate in self.checkpoints.checkpoints:
            if candidate["checkpoint_id"] == checkpoint["checkpoint_id"]:
                continue
            relation = compare(candidate, checkpoint)["relation"]
            if relation == "unknown":
                problems.append(dict(checkpoint_id=candidate["checkpoint_id"],
                                     relation=relation,
                                     retained=candidate["checkpoint_id"]
                                     in self.retained_checkpoint_ids))
        return problems

    def _require_prior_adjudications(self, checkpoint):
        pending = [candidate["checkpoint_id"] for candidate in self.checkpoints.checkpoints
                   if candidate.get("kind") == MANAGEMENT_KIND
                   and candidate["checkpoint_id"] not in self.items
                   and candidate["checkpoint_id"] != checkpoint["checkpoint_id"]
                   and compare(candidate, checkpoint)["relation"] == "before"]
        if pending:
            raise ToolError("PRIOR_MANAGEMENT_ADJUDICATION_REQUIRED:" + ",".join(pending))

    @staticmethod
    def _normalize_evidence_date(value):
        match = re.match(
            r"^(\d{4})[-年](\d{1,2})[-月](\d{1,2})(?:日)?"
            r"(?:[ T](\d{1,2}):(\d{2})(?::(\d{2}))?)?", value or "")
        if not match:
            return None
        date = "%04d-%02d-%02d" % tuple(int(part) for part in match.groups()[:3])
        if match.group(4) is None:
            return date
        result = date + " %02d:%02d" % (int(match.group(4)), int(match.group(5)))
        if match.group(6) is not None:
            result += ":%02d" % int(match.group(6))
        return result

    @classmethod
    def _source_exam_dates(cls, source):
        value = ((source.get("clocks") or {}).get("exam_time") or {}).get("value")
        date = cls._normalize_evidence_date(value)
        return {date} if date else set()

    @staticmethod
    def _source_exam_number(source):
        value = (source.get("provenance") or {}).get("exam_no_raw")
        if value is None:
            value = (source.get("original_fields") or {}).get("检查号")
        if value is None or str(value).strip().lower() in {"", "nan", "none", "null"}:
            return None
        return str(value).strip()

    @staticmethod
    def _normalized_report_text(text):
        return re.sub(r"[\s，,。；;：:、（）()\[\]【】<>≤≥]+", "", text or "")

    @classmethod
    def _report_fragments(cls, payload):
        fragments = {cls._normalized_report_text(item)
                     for item in re.split(r"[\n。；;，,]", payload)}
        return {item for item in fragments if len(item) >= 4}

    @classmethod
    def _report_content_matches(cls, original, payload):
        if original.get("kind") == "lab":
            fields = original.get("original_fields") or {}
            name = cls._normalized_report_text(str(fields.get("检验项目名称") or ""))
            value = cls._normalized_report_text(str(fields.get("检验结果值") or ""))
            payload_text = cls._normalized_report_text(payload)
            if not name or not value or name not in payload_text:
                return False
            if re.fullmatch(r"[-+]?\d+(?:\.\d+)?", value):
                return re.search(r"(?<![\d.])" + re.escape(value) + r"(?![\d.])",
                                 payload_text) is not None
            return value in payload_text
        original_text = cls._normalized_report_text(original.get("text"))
        payload_text = cls._normalized_report_text(payload)
        original_fragments = cls._report_fragments(original.get("text"))
        payload_fragments = cls._report_fragments(payload)
        if any(len(fragment) >= 10 and fragment in payload_text
               for fragment in original_fragments):
            return True
        if any(len(fragment) >= 10 and fragment in original_text
               for fragment in payload_fragments):
            return True
        short_matches = {fragment for fragment in original_fragments
                         if fragment in payload_text}
        return len(short_matches) >= 2

    def _require_original_for_report_restatement(self, checkpoint, source, quote):
        if source.get("kind") != "document":
            return
        matched_original_ids = []
        future_originals = []
        current_clock = _clock_value(checkpoint)
        for original in self.source_index.sources:
            visibility = (((original.get("clocks") or {}).get("report_time") or {}).get("value")
                          or _clock_value(original))
            if original["source_id"] == source["source_id"] \
                    or original.get("kind") == "document" or not visibility:
                continue
            if not self._report_content_matches(original, quote):
                continue
            if current_clock and visibility > current_clock:
                if original.get("kind") == "lab":
                    future_originals.append((original["source_id"], visibility))
            elif current_clock:
                matched_original_ids.append(original["source_id"])
        if future_originals:
            raise ToolError(
                "EVIDENCE_ORIGINAL_REPORT_AFTER_CHECKPOINT: 当前文书复述的检验与下列同项目、"
                "同结果值原报告匹配，但原报告时钟晚于当前CP，属于未来信息，不能作为当前证据，"
                "也不得标为来源未明。删除对应检验引文；仅可另引当前时点已发生的新生理状态或"
                "治疗经过，否则改SUPPORT_ONLY，关系不清时改REVIEW_REQUIRED+UNCERTAIN。"
                "未来原报告及报告时钟：" + ",".join(
                    source_id + "@" + visibility
                    for source_id, visibility in future_originals[:5]))
        if matched_original_ids:
            raise ToolError(
                "SECONDARY_RESTATEMENT_REQUIRES_ORIGINAL_SOURCE: 引文与当前时点已可见的"
                "原始报告内容匹配，不能用后一份文书重新定时。下一步必须read_source下列匹配候选，"
                "核对后用原始报告source_id和原文quote替换复述引文，不得原样重复提交；"
                "原报告仍需严格晚于comparator，否则改SUPPORT_ONLY，来源或关系不明时改"
                "REVIEW_REQUIRED+UNCERTAIN。匹配候选："
                + ",".join(matched_original_ids[:5]))

    def _evidence(self, checkpoint, citations, *, disposition, evolution, comparator=None,
                  pending_evidence=(), consumed_evidence=()):
        if citations is None:
            citations = []
        if not isinstance(citations, list):
            raise ToolError("EVIDENCE_SUPPORTS_MUST_BE_LIST")
        if citations and self.checkpoints.member_span_problems.get(
                checkpoint["checkpoint_id"]):
            raise ToolError(
                "MEMBER_SPANS_NOT_VERIFIABLE: 当前CP有成员候选缺失或span无效，"
                "不能确认引文不重叠；请改用REVIEW_REQUIRED+UNCERTAIN且不提供该引文。")
        normalized = []
        for citation in citations:
            if not isinstance(citation, dict):
                raise ToolError("EVIDENCE_CITATION_NOT_OBJECT")
            verdict, span = self.proposals._span_verdict(
                citation.get("source_id"), citation.get("quote"),
                citation.get("start"), citation.get("end"))
            if not verdict.get("ok"):
                occurrences = verdict.get("occurrences") or []
                guidance = ("不要手填或修补start/end；证据接口只提交source_id和quote。"
                            "用search_checkpoint_sources或read_source核对原文，扩大quote，"
                            "加入相邻的独特上下文使其在来源中只出现一次，再重新提交。")
                if occurrences:
                    guidance += "该quote出现位置：" + ",".join(
                        "%d-%d" % tuple(span) for span in occurrences[:10])
                raise ToolError("EVIDENCE_SPAN_NOT_VERIFIED:"
                                + str(verdict.get("reason")) + "；" + guidance)
            for member in self.checkpoints.member_spans.get(
                    checkpoint["checkpoint_id"], ()):
                if span["source_id"] == member["source_id"] and max(
                        span["start"], member["start"]) < min(span["end"], member["end"]):
                    raise ToolError(
                        "EVIDENCE_OVERLAPS_CURRENT_MEMBER: 当前目标管理动作span（包括未来检查计划）"
                        "不能作为新增患者证据；请移除该引文，关系不清时改REVIEW_REQUIRED+UNCERTAIN。")
            if evolution in {"FIRST_VISIBLE", "NEW_EVIDENCE_ROUND"}:
                for member_checkpoint_id, members in self.checkpoints.management_member_spans.items():
                    if member_checkpoint_id == checkpoint["checkpoint_id"]:
                        continue
                    for member in members:
                        if span["source_id"] == member["source_id"] and max(
                                span["start"], member["start"]) < min(span["end"], member["end"]):
                            raise ToolError(
                                "EVIDENCE_OVERLAPS_MANAGEMENT_CANDIDATE: 其他CP或其他文书中的"
                                "管理动作句也不能作为新增患者证据。")
            source = self.source_index.require(span["source_id"])
            inherited = False
            if evolution == "NEW_EVIDENCE_ROUND" \
                    and self._is_consumed_evidence(source, consumed_evidence):
                exact_pending = any(
                    span["source_id"] == pending["citation"]["source_id"]
                    for pending in pending_evidence)
                if disposition != RETAIN or not exact_pending:
                    raise ToolError(
                        "CONTEXT_EVIDENCE_ALREADY_CONSUMED: 同一证据或其报告副本已被比较状态消费；"
                        "只有后续RETAIN_CP可用pending中的原source_id携带该证据形成代表CP，"
                        "CONTEXT_ONLY不能重复消费，换source_id也不能绕过报告身份核验。"
                        "这些拒绝证明所提交证据不新，不等于关系不明，不得仅据此改REVIEW。"
                        "有pending且当前形成实质再评价时，用pending原source_id提交RETAIN_CP；"
                        "没有pending或其他真正新增证据时，即使出现新动作、手术或转科计划，也改SUPPORT_ONLY。")
                inherited = True
            if evolution == "NEW_EVIDENCE_ROUND" and comparator is not None \
                    and self._is_diagnostic_comparator_target(source, comparator):
                raise ToolError(
                    "COMPARATOR_TARGET_CANNOT_BE_NEW_EVIDENCE: comparator已包含该目标报告"
                    "或相同source_sha256的报告副本，同一报告不能再次形成证据演化轮次："
                    + span["source_id"])
            if evolution in {"FIRST_VISIBLE", "NEW_EVIDENCE_ROUND"}:
                self._require_original_for_report_restatement(
                    checkpoint, source, span["quote"])
            relation = compare(source, checkpoint)["relation"]
            if relation == "after":
                raise ToolError(
                    "EVIDENCE_CLOCK_AFTER_CHECKPOINT: 证据来源可见clock晚于当前CP。")
            if relation == "unknown" and not (
                    disposition == REVIEW and evolution == "UNCERTAIN"):
                raise ToolError(
                    "EVIDENCE_CLOCK_UNKNOWN_REQUIRES_REVIEW: 来源或CP可见clock未知，"
                    "请改用REVIEW_REQUIRED+UNCERTAIN。")
            if evolution == "NEW_EVIDENCE_ROUND" and comparator is not None \
                    and not inherited:
                comparator_relation = compare(comparator, source)["relation"]
                if comparator_relation != "before":
                    if comparator_relation == "after":
                        recovery = ("该证据明确早于comparator，不是关系不明，不得改REVIEW；"
                                    "没有其他真正新增证据时，即使出现新动作、手术或转科计划，"
                                    "也改SUPPORT_ONLY。")
                    else:
                        recovery = ("同刻或时间未知只表示不能证明严格晚于，不等于已经证明是旧证据；"
                                    "阅读原文后可判同轮SUPPORT_ONLY，确实因此无法判断新增关系时才可"
                                    "REVIEW_REQUIRED+UNCERTAIN且不提供引文，不要继续替换引文重试。")
                    raise ToolError(
                        "EVIDENCE_NOT_NEW_AFTER_COMPARATOR: 新增证据必须严格晚于最近保留的比较CP；"
                        "比较CP已有、同刻或时间未知的证据不能构成证据演化。"
                        "有pending且当前形成实质再评价时，用pending原source_id提交RETAIN_CP。"
                        + recovery)
            normalized.append(span)
        return normalized

    def read_adjudication_context(self, checkpoint_id):
        checkpoint = self.checkpoints.require(checkpoint_id)
        if checkpoint.get("kind") != MANAGEMENT_KIND:
            raise ToolError("ADJUDICATION_CONTEXT_REQUIRES_MANAGEMENT_CHECKPOINT")
        latest = sorted(self._latest_retained(checkpoint))
        same_time = sorted(self._same_time_retained(checkpoint))
        same_time_comparator_id = same_time[0] if len(same_time) == 1 else None
        comparator_id = latest[0] if len(latest) == 1 else None
        review_comparator_id = comparator_id or same_time_comparator_id
        if review_comparator_id is None and not latest:
            unresolved = [
                candidate for candidate in self.checkpoints.checkpoints
                if candidate["checkpoint_id"] != checkpoint_id
                and candidate.get("kind") != MANAGEMENT_KIND
                and compare(candidate, checkpoint)["relation"] in {
                    "same_time_unresolved", "unknown"}]
            if len(unresolved) == 1:
                review_comparator_id = unresolved[0]["checkpoint_id"]
        active_comparator = self.checkpoints.by_id.get(
            comparator_id or review_comparator_id)
        same_time_evidence_source_ids = sorted({
            citation["source_id"]
            for citation in (self.items.get(same_time_comparator_id) or {}).get(
                "evidence_supports", [])})
        pending_evidence = self._pending_context_evidence(
            checkpoint, latest=set(latest), same_time=set(same_time))
        consumed_evidence = self._consumed_state_evidence(
            latest=set(latest), same_time=set(same_time))
        self.source_index.set_adjudication_context(checkpoint, active_comparator)
        return dict(
            checkpoint_id=checkpoint_id,
            current=self.checkpoints.detail(checkpoint_id),
            comparator_checkpoint_id=comparator_id,
            comparator=(self.checkpoints.detail(comparator_id)
                        if comparator_id else None),
            parallel_latest_checkpoint_ids=latest if len(latest) > 1 else [],
            same_time_candidate_states=self._same_time_candidates(checkpoint),
            same_time_comparator_checkpoint_id=same_time_comparator_id,
            same_time_comparator=(self.checkpoints.detail(same_time_comparator_id)
                                  if same_time_comparator_id else None),
            same_time_comparator_evidence_source_ids=same_time_evidence_source_ids,
            pending_context_evidence=deepcopy(pending_evidence),
            parallel_same_time_checkpoint_ids=same_time if len(same_time) > 1 else [],
            review_comparator_checkpoint_id=review_comparator_id,
            review_comparator=(self.checkpoints.detail(review_comparator_id)
                               if review_comparator_id and review_comparator_id != comparator_id
                               else None),
            interval_review_required=False,
            timed_interval_report_groups=(self._timed_interval_report_groups(
                checkpoint, self.checkpoints.require(comparator_id),
                exclude_comparators=([self.checkpoints.require(same_time_comparator_id)]
                                     if same_time_comparator_id else []),
                exclude_source_ids=same_time_evidence_source_ids,
                pending_evidence=consumed_evidence)
                if comparator_id else []),
            evidence_policy=dict(
                comparator_targets_reusable_as_new_evidence=False,
                matched_old_restatement_requires_original_source=True,
                secondary_evolution_with_unverified_original_allowed=True,
                review_required_retains_independent_checkpoint=True,
                future_comparator_report_read_role="COMPARATOR_IDENTITY_ONLY"),
            note=("comparator由程序按唯一最近保留或待核状态自动计算，不由Agent选择。"
                  "同刻候选可用于SUPPORT_ONLY同轮归并；same_time_candidate_states给出横向索引，"
                  "管理comparator至少一份原文必须完整读取。证据演化和来源核验分开：外院或未明来源的新证据复述可支持独立CP，"
                  "但必须标注来源属性，原报告及底层证据时间保持待核。"
                  "comparator已有的目标报告及其旧复述不得重新定时；原报告可找到时仍须核对。"
                  "REVIEW_REQUIRED保留独立候选CP，不自动归并。一般区间资料索引仅在有疑问时可选查看；"
                  "timed_interval_report_groups中的时间明确原始报告必须按组读取代表项。"))

    def adjudication_context_tool(self):
        def run(checkpoint_id):
            context = self.read_adjudication_context(checkpoint_id)
            self.checkpoints.read_checkpoint_ids.add(checkpoint_id)
            for key in ("comparator", "same_time_comparator", "review_comparator"):
                comparator = context.get(key)
                if comparator:
                    self.checkpoints.read_checkpoint_ids.add(
                        comparator["checkpoint_id"])
            required = [group["representative_source_id"] for group in context["timed_interval_report_groups"]]
            comparator = context["comparator"] or context.get("review_comparator") or context.get("same_time_comparator")
            if comparator:
                targets = comparator.get("diagnostic_target_source_ids") or []
                if len(targets) == 1 and comparator["kind"] != "BEFORE_ACQUISITION":
                    required.append(targets[0])
            reports = []
            for sid in dict.fromkeys(required):
                source = self.source_index.require(sid)
                visibility = self.source_index._adjudication_source_status(source)
                if (not source.get("text") or visibility["report_time_relation_to_current"] != "before"
                        or visibility["source_clock_relation_to_current"] == "after"):
                    continue
                reports.append(dict(source_id=sid, source_sha256=source.get("source_sha256"),
                                    adjudication_visibility=visibility, text=source["text"]))
            context["required_reports"] = reports
            return context

        return Tool(
            name="read_checkpoint_adjudication_context",
            description=("一次读取当前CP和程序自动确定的最近保留comparator；"
                         "返回诊断目标source_ids及必须按组核对的时间明确区间报告。"),
            input_schema=dict(type="object", additionalProperties=False,
                              required=["checkpoint_id"],
                              properties=dict(checkpoint_id=dict(type="string", minLength=1))),
            run=run)

    def _automatic_pair(self, checkpoint_id):
        context = self.read_adjudication_context(checkpoint_id)
        comparator_id = (context["comparator_checkpoint_id"]
                         or context["review_comparator_checkpoint_id"])
        if comparator_id is None:
            raise ToolError("SCOPED_SEARCH_REQUIRES_COMPARATOR")
        return (self.checkpoints.require(checkpoint_id),
                self.checkpoints.require(comparator_id))

    @staticmethod
    def _scoped_source_summary(source, scope):
        return dict(
            source_id=source["source_id"], kind=source.get("kind"),
            title=source.get("title"), clock=deepcopy(source.get("clock") or {}),
            report_time=deepcopy((source.get("clocks") or {}).get("report_time") or {}),
            source_sha256=source.get("source_sha256"),
            characters=len(source.get("text") or ""), scope=scope)

    def search_scoped_sources(self, checkpoint_id, query="", scope="INTERVAL",
                              context_chars=120, limit=20):
        checkpoint = self.checkpoints.require(checkpoint_id)
        context = self.read_adjudication_context(checkpoint_id)
        if scope not in {"CURRENT", "COMPARATOR", "INTERVAL"}:
            raise ToolError("CHECKPOINT_SEARCH_SCOPE_INVALID:" + str(scope))
        comparator_id = (context["comparator_checkpoint_id"]
                         or context["review_comparator_checkpoint_id"])
        comparator = self.checkpoints.by_id.get(comparator_id)
        if scope == "CURRENT":
            sources = [self.source_index.require(source_id)
                       for source_id in checkpoint.get("source_ids") or ()]
        elif scope == "COMPARATOR":
            if comparator is None:
                raise ToolError("SCOPED_SEARCH_REQUIRES_COMPARATOR")
            sources = [self.source_index.require(source_id)
                       for source_id in comparator.get("source_ids") or ()]
        else:
            if comparator is None:
                raise ToolError("SCOPED_SEARCH_REQUIRES_COMPARATOR")
            rows = self._interval_rows(checkpoint, comparator)
            sources = [self.source_index.require(row["source_id"]) for row in rows]
        summaries = [self._scoped_source_summary(source, scope) for source in sources]
        if not isinstance(query, str):
            raise ToolError("CHECKPOINT_SEARCH_QUERY_MUST_BE_STRING")
        query = query.strip()
        limit = max(1, min(50, int(limit)))
        context_chars = max(20, min(400, int(context_chars)))
        result = dict(
            checkpoint_id=checkpoint_id,
            comparator_checkpoint_id=comparator_id,
            scope=scope, query=query, total_sources=len(summaries),
            recommended_queries=list(dict.fromkeys(
                row["title"] for row in summaries if row.get("title")))[:10],
            sources=summaries,
            note=("仅检索程序确定的当前CP/comparator范围；索引不展开正文。"
                  "命中后用read_source精读，检查名称本身不等于证据演化。"))
        if not query:
            result.update(hits=[], returned=0, truncated=False)
            return result
        hits = []
        for source in sources:
            text = source.get("text") or ""
            start = 0
            while True:
                index = text.find(query, start)
                if index < 0:
                    break
                end = index + len(query)
                hit = self._scoped_source_summary(source, scope)
                hit.update(start=max(0, index - context_chars),
                           end=min(len(text), end + context_chars),
                           text=text[max(0, index - context_chars):
                                     min(len(text), end + context_chars)])
                hits.append(hit)
                if len(hits) > limit:
                    break
                start = end
            if len(hits) > limit:
                break
        result.update(hits=hits[:limit], returned=min(len(hits), limit),
                      truncated=len(hits) > limit)
        return result

    def scoped_search_tool(self):
        return Tool(
            name="search_checkpoint_sources",
            description=("CP专用渐进检索：默认仅列当前CP与自动comparator之间的资料索引；"
                         "加query返回局部命中，再用read_source精读。scope=CURRENT/COMPARATOR/INTERVAL。"),
            input_schema=dict(
                type="object", additionalProperties=False,
                required=["checkpoint_id"],
                properties=dict(
                    checkpoint_id=dict(type="string", minLength=1),
                    query=dict(type="string"),
                    scope=dict(type="string", enum=["CURRENT", "COMPARATOR", "INTERVAL"]),
                    context_chars=dict(type="integer", minimum=20, maximum=400),
                    limit=dict(type="integer", minimum=1, maximum=50))),
            run=self.search_scoped_sources)

    @staticmethod
    def _pair_key(checkpoint_id, comparator_checkpoint_id):
        return checkpoint_id, comparator_checkpoint_id

    def _interval_pair(self, checkpoint_id, comparator_checkpoint_id):
        checkpoint = self.checkpoints.require(checkpoint_id)
        comparator = self.checkpoints.require(comparator_checkpoint_id)
        if checkpoint.get("kind") != MANAGEMENT_KIND:
            raise ToolError("INTERVAL_REQUIRES_MANAGEMENT_CHECKPOINT")
        if comparator_checkpoint_id == checkpoint_id:
            raise ToolError("COMPARATOR_MUST_DIFFER_FROM_CHECKPOINT")
        if compare(comparator, checkpoint)["relation"] != "before":
            raise ToolError("INTERVAL_REQUIRES_STRICTLY_EARLIER_COMPARATOR")
        return checkpoint, comparator

    @staticmethod
    def _interval_original_read_required(source):
        title = source.get("title") or ""
        high_risk_title = any(term in title for term in (
            "EUS", "超声内镜", "腹腔镜", "穿刺", "活检"))
        return source.get("kind") in {
            "imaging", "pathology", "procedure", "operation"
        } or high_risk_title

    def _interval_rows(self, checkpoint, comparator, *, include_current=False):
        current_source_ids = set(checkpoint.get("source_ids") or ())
        rows = []
        for source in self.source_index.sources:
            source_id = source["source_id"]
            if not include_current and source_id in current_source_ids:
                continue
            clock = source.get("clock") or {}
            if not clock.get("value"):
                interval_relation = "UNRESOLVED_CLOCK"
            elif compare(comparator, source)["relation"] == "before" \
                    and compare(source, checkpoint)["relation"] != "after":
                interval_relation = "IN_INTERVAL"
            else:
                continue
            rows.append(dict(
                source_id=source_id, kind=source.get("kind"),
                title=source.get("title"), clock=deepcopy(clock),
                clock_basis=source.get("clock_basis"),
                characters=len(source.get("text") or ""),
                interval_relation=interval_relation,
                original_read_required=self._interval_original_read_required(source)))
        rows.sort(key=lambda row: (
            row["interval_relation"] == "UNRESOLVED_CLOCK",
            (row["clock"] or {}).get("value") or "9999", row["source_id"]))
        return rows

    def _same_report_identity(self, source, target):
        if source["source_id"] == target["source_id"]:
            return True
        if source.get("source_sha256") is None \
                or target.get("source_sha256") != source.get("source_sha256"):
            return False
        source_exam_number = self._source_exam_number(source)
        target_exam_number = self._source_exam_number(target)
        if source_exam_number and target_exam_number \
                and source_exam_number != target_exam_number:
            return False
        source_dates = self._source_exam_dates(source)
        target_dates = self._source_exam_dates(target)
        same_precision = source_dates and target_dates and {
            len(value) for value in source_dates
        } == {len(value) for value in target_dates}
        return not (same_precision and source_dates.isdisjoint(target_dates))

    def _is_diagnostic_comparator_target(self, source, comparator):
        if comparator.get("kind") == MANAGEMENT_KIND:
            return False
        target_ids = set(self.checkpoints.diagnostic_target_source_ids(comparator))
        return any(self._same_report_identity(source, self.source_index.require(target_id))
                   for target_id in target_ids)

    def _is_consumed_evidence(self, source, citations):
        return any(self._same_report_identity(
            source, self.source_index.require(citation["source_id"]))
            for citation in citations)

    def _is_pending_context_evidence(self, source, pending_evidence):
        return self._is_consumed_evidence(
            source, [pending["citation"] for pending in pending_evidence])

    def _timed_interval_report_groups(self, checkpoint, comparator, *,
                                      exclude_comparators=(), exclude_source_ids=(),
                                      pending_evidence=()):
        groups = {}
        for row in self._interval_rows(checkpoint, comparator, include_current=True):
            if row["interval_relation"] != "IN_INTERVAL":
                continue
            source = self.source_index.require(row["source_id"])
            if self._is_diagnostic_comparator_target(source, comparator) or any(
                    self._is_diagnostic_comparator_target(source, excluded)
                    for excluded in exclude_comparators) \
                    or (source.get("kind") != "lab"
                        and self._is_consumed_evidence(source, pending_evidence)):
                continue
            kind = source.get("kind")
            if kind == "lab":
                group_key = ("lab_batch",)
            elif self._interval_original_read_required(source):
                group_key = ("source", row["source_id"])
            else:
                continue
            group = groups.setdefault(group_key, dict(
                kind="LAB_REPORT_BATCH" if kind == "lab" else "ORIGINAL_REPORT",
                clock=deepcopy(row["clock"]), latest_clock=deepcopy(row["clock"]),
                source_ids=[], items=[]))
            group["latest_clock"] = deepcopy(row["clock"])
            group["source_ids"].append(row["source_id"])
            fields = source.get("original_fields") or {}
            group["items"].append(dict(
                source_id=row["source_id"], title=source.get("title"),
                clock=deepcopy(row["clock"]),
                result=fields.get("检验结果值"), unit=fields.get("检验结果单位"),
                abnormal_flag=fields.get("结果正常标志")))
        results = []
        excluded_source_ids = set(exclude_source_ids) | {
            citation["source_id"] for citation in pending_evidence}
        for group in groups.values():
            if excluded_source_ids.intersection(group["source_ids"]):
                if group["kind"] != "LAB_REPORT_BATCH":
                    continue
                excluded_clocks = {
                    _clock_value(self.source_index.require(source_id))
                    for source_id in excluded_source_ids}
                group["source_ids"] = [
                    source_id for source_id in group["source_ids"]
                    if _clock_value(self.source_index.require(source_id)) not in excluded_clocks]
                group["items"] = [
                    item for item in group["items"]
                    if _clock_value(item) not in excluded_clocks]
                if not group["source_ids"]:
                    continue
            group["items"].sort(key=lambda item: (
                (item["clock"] or {}).get("value") or "", item["source_id"]))
            abnormal = [item for item in group["items"]
                        if str(item.get("abnormal_flag") or "").strip().upper()
                        in {"H", "L", "HH", "LL", "A", "ABNORMAL", "阳性", "↑", "↓"}]
            group["representative_source_id"] = (
                abnormal[-1] if abnormal else group["items"][-1])["source_id"]
            group["source_count"] = len(group["source_ids"])
            if group["kind"] == "LAB_REPORT_BATCH":
                displayed = abnormal[-30:] if abnormal else group["items"][-10:]
                group["items"] = displayed
                group["displayed_item_count"] = len(displayed)
                group["items_truncated"] = len(displayed) < group["source_count"]
                group.pop("source_ids")
                group["note"] = ("区间内检验合并为一个新证据批次；只读一个最新异常代表项，"
                                 "不等于逐项阅读。引用其他具体结果时可再读对应项目。")
            else:
                group["source_ids"].sort()
                group["note"] = "读取代表原文，核对该报告是否提供新的患者证据。"
            results.append(group)
        results.sort(key=lambda group: (
            group["clock"].get("value") or "", group["representative_source_id"]))
        return results

    def list_interval_sources(self, checkpoint_id, comparator_checkpoint_id=None,
                              offset=0, limit=200):
        checkpoint, comparator = self._automatic_pair(checkpoint_id)
        if comparator_checkpoint_id is not None \
                and comparator_checkpoint_id != comparator["checkpoint_id"]:
            raise ToolError("INTERVAL_COMPARATOR_IS_AUTOMATIC:"
                            + comparator["checkpoint_id"])
        comparator_checkpoint_id = comparator["checkpoint_id"]
        rows = self._interval_rows(checkpoint, comparator)
        offset = max(0, int(offset))
        limit = max(1, min(200, int(limit)))
        page = rows[offset:offset + limit]
        key = self._pair_key(checkpoint_id, comparator_checkpoint_id)
        self.interval_listed.setdefault(key, set()).update(
            row["source_id"] for row in page)
        return dict(
            checkpoint_id=checkpoint_id,
            comparator_checkpoint_id=comparator_checkpoint_id,
            total=len(rows), offset=offset, returned=len(page),
            truncated=offset + len(page) < len(rows),
            in_interval_count=sum(
                row["interval_relation"] == "IN_INTERVAL" for row in rows),
            unresolved_clock_count=sum(
                row["interval_relation"] == "UNRESOLVED_CLOCK" for row in rows),
            original_read_required_count=sum(
                row["original_read_required"] for row in rows),
            sources=page,
            note=("可选诊断索引，不返回正文，不要求逐项处置；"
                  "当前CP自身来源不列为区间新增资料，时间未知资料单独列出。"))

    def review_interval_sources(self, checkpoint_id, comparator_checkpoint_id, reviews):
        checkpoint, comparator = self._interval_pair(
            checkpoint_id, comparator_checkpoint_id)
        if not isinstance(reviews, list) or not reviews:
            raise ToolError("INTERVAL_REVIEWS_REQUIRED")
        expected = {row["source_id"]: row
                    for row in self._interval_rows(checkpoint, comparator)}
        key = self._pair_key(checkpoint_id, comparator_checkpoint_id)
        listed = self.interval_listed.get(key, set())
        stored = self.interval_reviews.setdefault(key, {})
        expanded = []
        for review in reviews:
            if not isinstance(review, dict):
                raise ToolError("INTERVAL_REVIEW_NOT_OBJECT")
            source_id = review.get("source_id")
            source_ids = review.get("source_ids")
            if (source_id is None) == (source_ids is None):
                raise ToolError("INTERVAL_REVIEW_REQUIRES_SOURCE_ID_OR_SOURCE_IDS")
            if source_ids is not None:
                if not isinstance(source_ids, list) or not source_ids \
                        or not all(isinstance(item, str) and item for item in source_ids):
                    raise ToolError("INTERVAL_REVIEW_SOURCE_IDS_INVALID")
                if len(set(source_ids)) != len(source_ids):
                    raise ToolError("INTERVAL_REVIEW_SOURCE_IDS_DUPLICATE")
            else:
                source_ids = [source_id]
            for item in source_ids:
                expanded.append(dict(source_id=item, status=review.get("status"),
                                     reason=review.get("reason")))
        batch_source_ids = [review["source_id"] for review in expanded]
        if len(set(batch_source_ids)) != len(batch_source_ids):
            raise ToolError("INTERVAL_REVIEW_BATCH_SOURCE_DUPLICATE")
        for review in expanded:
            source_id = review["source_id"]
            status = review.get("status")
            reason = review.get("reason")
            if source_id not in expected:
                raise ToolError("INTERVAL_SOURCE_NOT_IN_PAIR:" + str(source_id))
            if source_id not in listed:
                raise ToolError("INTERVAL_SOURCE_NOT_LISTED:" + source_id)
            if status not in INTERVAL_STATUSES:
                raise ToolError("INTERVAL_REVIEW_STATUS_INVALID:" + str(status))
            if not isinstance(reason, str) or not reason.strip():
                raise ToolError("INTERVAL_REVIEW_REASON_REQUIRED:" + source_id)
            if status in INTERVAL_READ_STATUSES \
                    and source_id not in self.source_index.read_source_ids:
                raise ToolError("INTERVAL_SOURCE_NOT_READ:" + source_id)
            if status == "SKIPPED_FROM_INDEX" \
                    and expected[source_id]["original_read_required"]:
                raise ToolError("INTERVAL_HIGH_RISK_SOURCE_REQUIRES_READ:" + source_id)
            previous = stored.get(source_id)
            revision = (previous or {}).get("revision", 0) + 1
            if previous and revision > 1:
                self.interval_review_revisions += 1
            stored[source_id] = dict(
                source_id=source_id, status=status, reason=reason.strip(),
                interval_relation=expected[source_id]["interval_relation"],
                revision=revision)
        missing = sorted(set(expected) - set(stored))
        return dict(recorded=len(reviews), total=len(expected),
                    reviewed=len(stored), complete=not missing,
                    missing_source_count=len(missing),
                    missing_source_ids=missing[:20],
                    missing_source_ids_truncated=len(missing) > 20,
                    revision_count=self.interval_review_revisions)

    def interval_tools(self):
        review_schema = dict(
            type="object", additionalProperties=False,
            required=["status", "reason"],
            properties=dict(
                source_id=dict(type="string", minLength=1),
                source_ids=dict(type="array", minItems=1,
                                items=dict(type="string", minLength=1)),
                status=dict(type="string", enum=sorted(INTERVAL_STATUSES)),
                reason=dict(type="string", minLength=1)))
        pair_properties = dict(
            checkpoint_id=dict(type="string", minLength=1),
            comparator_checkpoint_id=dict(type="string", minLength=1))
        return [
            Tool(name="list_checkpoint_interval_sources",
                 description=("可选：列出当前CP与自动comparator之间及时间未知的资料索引；不返回正文。"
                              "仅证据关系不清时使用，按需read_source，不要求逐项处置。"),
                 input_schema=dict(
                     type="object", additionalProperties=False,
                     required=["checkpoint_id"],
                     properties=dict(
                         checkpoint_id=dict(type="string", minLength=1),
                         offset=dict(type="integer", minimum=0),
                         limit=dict(type="integer", minimum=1, maximum=200))),
                 run=self.list_interval_sources),
            Tool(name="review_checkpoint_interval_sources",
                 description=("批量记录或修订区间资料处置；同一来源重复提交会更新最终状态并记录revision。"
                              "同一状态和理由的多条资料用source_ids合组，不要重复理由。READ状态须先读原文；"
                              "高风险检查不得仅凭索引跳过；SUPPORT前不得保留USED或UNCERTAIN项。"),
                 input_schema=dict(
                     type="object", additionalProperties=False,
                     required=["checkpoint_id", "comparator_checkpoint_id", "reviews"],
                     properties=dict(**pair_properties, reviews=dict(
                         type="array", minItems=1, items=review_schema))),
                 run=self.review_interval_sources, writes=True),
        ]

    def _require_current_source_read(self, checkpoint):
        checkpoint_id = checkpoint["checkpoint_id"]
        if checkpoint_id not in self.checkpoints.read_checkpoint_ids:
            raise ToolError(
                "CURRENT_CHECKPOINT_NOT_READ: 提交前必须读取当前CP详情：" + checkpoint_id)
        source_ids = set(checkpoint.get("source_ids") or ())
        if not source_ids or not self.source_index.read_source_ids.intersection(source_ids):
            raise ToolError(
                "CURRENT_CHECKPOINT_SOURCE_NOT_READ: 提交前必须read_source读取当前CP的"
                "至少一份来源原文：" + ",".join(sorted(source_ids)))
        fully_read = {source_id for source_id in source_ids
                      if self.source_index.source_fully_delivered(source_id)}
        if not fully_read:
            raise ToolError(
                "CURRENT_CHECKPOINT_SOURCE_NOT_FULLY_READ: 至少一份当前CP来源必须实际完整返回给模型；"
                "若read_source结果spilled，必须用read_spilled分页读完该handle全部内容，"
                "不能只请求全文或阅读头尾预览：" + ",".join(sorted(source_ids)))

    def _require_interval_review(self, checkpoint, comparator, disposition,
                                 evolution, evidence_supports):
        if disposition not in {RETAIN, SUPPORT}:
            return
        key = self._pair_key(checkpoint["checkpoint_id"],
                             comparator["checkpoint_id"])
        expected = {row["source_id"] for row in self._interval_rows(checkpoint, comparator)}
        listed = self.interval_listed.get(key, set())
        if not expected <= listed:
            raise ToolError(
                "INTERVAL_INDEX_NOT_LISTED: 必须逐页查看两个CP之间的全部资料索引，"
                "缺失%d项（最多显示20项）：" % len(expected - listed)
                + ",".join(sorted(expected - listed)[:20]))
        reviews = self.interval_reviews.get(key, {})
        missing = sorted(expected - set(reviews))
        if missing:
            raise ToolError(
                "INTERVAL_REVIEW_INCOMPLETE: 区间资料尚未逐项处置，缺失%d项"
                "（最多显示20项）：" % len(missing) + ",".join(missing[:20]))
        uncertain = sorted(source_id for source_id, review in reviews.items()
                           if review["status"] == "UNCERTAIN")
        if uncertain:
            raise ToolError(
                "INTERVAL_UNCERTAIN_REQUIRES_REVIEW: 区间资料关系不确定时不能提交"
                "RETAIN或SUPPORT：" + ",".join(uncertain))
        used = sorted(source_id for source_id, review in reviews.items()
                      if review["status"] == "READ_AND_USED")
        if disposition == SUPPORT and used:
            raise ToolError(
                "INTERVAL_NEW_EVIDENCE_REQUIRES_RETAIN_CONTEXT_OR_REVIEW: 已标记新增证据，"
                "不能再声称无新增证据并SUPPORT_ONLY；无实质再评价时用CONTEXT_ONLY："
                + ",".join(used))
        cited = {citation.get("source_id") for citation in evidence_supports or ()}
        if disposition == RETAIN and evolution == "NEW_EVIDENCE_ROUND":
            not_cited = sorted(set(used) - cited)
            if not_cited:
                raise ToolError(
                    "INTERVAL_USED_EVIDENCE_NOT_CITED: 标记为使用的证据必须进入"
                    "evidence_supports：" + ",".join(not_cited))
            not_used = sorted(source_id for source_id in cited
                              if source_id in expected and source_id not in used)
            if not_used:
                raise ToolError(
                    "INTERVAL_EVIDENCE_NOT_MARKED_USED: 作为新增证据引用的区间资料"
                    "必须标记READ_AND_USED：" + ",".join(not_used))

    def _require_timed_interval_reports(self, checkpoint, comparator, *,
                                        exclude_comparators=(), exclude_source_ids=(),
                                        pending_evidence=()):
        groups = self._timed_interval_report_groups(
            checkpoint, comparator, exclude_comparators=exclude_comparators,
            exclude_source_ids=exclude_source_ids, pending_evidence=pending_evidence)
        missing = [group["representative_source_id"] for group in groups
                   if not self.source_index.context_fully_delivered(checkpoint["checkpoint_id"],
                       comparator["checkpoint_id"], group["representative_source_id"])]
        if missing:
            raise ToolError(
                "TIMED_INTERVAL_REPORT_NOT_READ: 程序发现时间明确落在当前区间的原始报告；"
                "检验已合为一个批次，必须逐组read_source代表项后再裁决："
                + ",".join(missing))

    def _require_support_has_no_new_interval_reports(self, checkpoint, comparator, *,
                                                     exclude_comparators=(), exclude_source_ids=(),
                                                     pending_evidence=()):
        groups = self._timed_interval_report_groups(
            checkpoint, comparator, exclude_comparators=exclude_comparators,
            exclude_source_ids=exclude_source_ids, pending_evidence=pending_evidence)
        if groups:
            raise ToolError(
                "NEW_INTERVAL_REPORT_REQUIRES_RETAIN_CONTEXT_OR_REVIEW: 程序已确认comparator之后、"
                "当前CP之前存在新原始报告，新增即构成证据演化；常规、阴性、正常、术前监测或"
                "未改变管理方向均不能作为SUPPORT_ONLY理由。请引用新报告改"
                "RETAIN_CP+NEW_EVIDENCE_ROUND；若当前文书没有实质再评价，改"
                "CONTEXT_ONLY+NEW_EVIDENCE_ROUND；仅时间或来源关系确实不明时改"
                "REVIEW_REQUIRED+UNCERTAIN。")

    def _require_comparator_read(self, checkpoint, comparator, *,
                                 require_diagnostic_target):
        checkpoint_id = comparator["checkpoint_id"]
        if checkpoint_id not in self.checkpoints.read_checkpoint_ids:
            raise ToolError(
                "COMPARATOR_NOT_READ: 提交前必须read_candidate_checkpoint读取比较对象：" + checkpoint_id)
        if comparator.get("kind") == MANAGEMENT_KIND:
            source_ids = set(comparator.get("source_ids") or ())
            fully_read = {source_id for source_id in source_ids
                          if self.source_index.source_fully_delivered(source_id)}
            if not fully_read:
                raise ToolError(
                    "COMPARATOR_SOURCE_NOT_FULLY_READ: 横向裁决前必须read_source完整读取"
                    "至少一份管理comparator原文，不能只读候选详情或当前文书："
                    + ",".join(sorted(source_ids)))
            return
        if not require_diagnostic_target:
            return
        target_ids = self.checkpoints.diagnostic_target_source_ids(comparator)
        if not target_ids:
            raise ToolError(
                "DIAGNOSTIC_COMPARATOR_TARGET_UNAVAILABLE: 诊断比较对象没有可核验的目标报告来源。")
        if not any(self.source_index.context_fully_delivered(
                checkpoint["checkpoint_id"], checkpoint_id, sid) for sid in target_ids):
            raise ToolError(
                "COMPARATOR_DIAGNOSTIC_SOURCE_NOT_READ_IN_CURRENT_CONTEXT: 必须先调用"
                "read_checkpoint_adjudication_context建立当前CP/comparator上下文，再read_source"
                "读取比较诊断CP的目标报告；此前全局或其他CP的读取不能替代当前上下文读取："
                + ",".join(target_ids))

    def adjudicate(self, checkpoint_id, disposition, evolution,
                   comparator_checkpoint_id=None, evidence_supports=None,
                   rationale="", evidence_source_status=None, review_tags=None):
        if evidence_source_status is not None \
                and evidence_source_status not in EVIDENCE_SOURCE_STATUSES:
            raise ToolError("EVIDENCE_SOURCE_STATUS_INVALID:" + str(evidence_source_status))
        if review_tags is None:
            review_tags = []
        if not isinstance(review_tags, list) or not all(
                isinstance(tag, str) for tag in review_tags):
            raise ToolError("REVIEW_TAGS_MUST_BE_STRING_LIST")
        if len(set(review_tags)) != len(review_tags):
            raise ToolError("REVIEW_TAGS_DUPLICATE")
        unknown_tags = set(review_tags) - REVIEW_TAGS
        if unknown_tags:
            raise ToolError("REVIEW_TAGS_INVALID:" + ",".join(sorted(unknown_tags)))
        review_tags = list(review_tags)
        checkpoint = self.checkpoints.by_id.get(checkpoint_id)
        if checkpoint is None:
            self._remember_problem("UNKNOWN_CHECKPOINT_ID", checkpoint_id)
            raise ToolError("UNKNOWN_CHECKPOINT_ID:" + str(checkpoint_id))
        if checkpoint.get("kind") != MANAGEMENT_KIND:
            self._remember_problem("DIAGNOSTIC_CHECKPOINT_NOT_ADJUDICATED", checkpoint_id)
            raise ToolError("DIAGNOSTIC_CHECKPOINT_NOT_ADJUDICATED:" + checkpoint_id)
        missing_action_reviews = [item for item in self.checkpoints.action_review_ids
                                  if item not in self.action_reviews]
        if missing_action_reviews:
            raise ToolError("ACTION_REVIEWS_REQUIRED_BEFORE_MANAGEMENT_ADJUDICATION:"
                            + ",".join(missing_action_reviews))
        if checkpoint_id in self.items:
            self._remember_problem("DUPLICATE_CHECKPOINT_ADJUDICATION", checkpoint_id)
            raise ToolError("DUPLICATE_CHECKPOINT_ADJUDICATION:" + checkpoint_id)
        if disposition not in DISPOSITIONS:
            raise ToolError("ADJUDICATION_DISPOSITION_INVALID:" + str(disposition))
        if evolution not in EVOLUTIONS:
            raise ToolError("ADJUDICATION_EVOLUTION_INVALID:" + str(evolution))
        if not isinstance(rationale, str) or not rationale.strip():
            raise ToolError("ADJUDICATION_RATIONALE_REQUIRED")
        if evolution == "UNCERTAIN" and disposition != REVIEW:
            raise ToolError("UNCERTAIN_EVOLUTION_REQUIRES_REVIEW_REQUIRED")
        if not _clock_value(checkpoint) and not (
                disposition == REVIEW and evolution == "UNCERTAIN"):
            raise ToolError("CHECKPOINT_CLOCK_UNKNOWN_REQUIRES_REVIEW")
        unordered_states = self._unordered_states(checkpoint)
        if unordered_states and not (disposition == REVIEW and evolution == "UNCERTAIN"):
            raise ToolError(
                "UNORDERED_CANDIDATE_STATE_REQUIRES_REVIEW: 时间未知候选状态不能忽略；"
                "请用REVIEW_REQUIRED+UNCERTAIN。同刻候选可阅读全文后判断同轮支持或新证据。")
        if disposition != REVIEW:
            self._require_prior_adjudications(checkpoint)
        latest_retained = self._latest_retained(checkpoint)
        same_time_retained = self._same_time_retained(checkpoint)
        pending_evidence = self._pending_context_evidence(
            checkpoint, latest=latest_retained, same_time=same_time_retained)
        consumed_evidence = self._consumed_state_evidence(
            latest=latest_retained, same_time=same_time_retained)
        cited_source_ids = {citation.get("source_id") for citation in evidence_supports or []
                            if isinstance(citation, dict)}
        inherited = [pending for pending in pending_evidence
                     if pending["citation"]["source_id"] in cited_source_ids]
        inherited_statuses = {pending.get("evidence_source_status") for pending in inherited}
        inherited_status = ("UNATTRIBUTED_RESTATEMENT"
                            if "UNATTRIBUTED_RESTATEMENT" in inherited_statuses
                            else "EXTERNAL_RESTATEMENT"
                            if "EXTERNAL_RESTATEMENT" in inherited_statuses else None)
        if evidence_source_status is not None and inherited_status \
                and evidence_source_status != inherited_status:
            raise ToolError(
                "INHERITED_EVIDENCE_SOURCE_STATUS_MISMATCH: 携带上下文证据时必须保留其外院/"
                "未明来源属性，不能改标为原始或本院证据。")
        if evidence_source_status is None:
            evidence_source_status = (inherited_status or "ORIGINAL_OR_LOCAL_SOURCE"
                                      if evidence_supports else "NOT_APPLICABLE")
        for pending in inherited:
            for tag in pending.get("review_tags") or []:
                if tag not in review_tags:
                    review_tags.append(tag)
        source_review_tag = SECONDHAND_REVIEW_TAGS.get(evidence_source_status)
        if source_review_tag:
            secondhand_evolution_allowed = (
                disposition == RETAIN and evolution in {"FIRST_VISIBLE", "NEW_EVIDENCE_ROUND"}
            ) or (disposition == CONTEXT and evolution == "NEW_EVIDENCE_ROUND")
            if not secondhand_evolution_allowed:
                raise ToolError("SECONDHAND_STATUS_REQUIRES_RETAIN_OR_CONTEXT_NEW_EVIDENCE_ROUND")
            if not evidence_supports:
                raise ToolError("SECONDHAND_STATUS_REQUIRES_EVIDENCE_SUPPORT")
            for tag in (source_review_tag, "EVIDENCE_TIME_NOT_VERIFIED"):
                if tag not in review_tags:
                    review_tags.append(tag)
        if (len(latest_retained) > 1 or len(same_time_retained) > 1) \
                and not (disposition == REVIEW and evolution == "UNCERTAIN"):
            raise ToolError(
                "PARALLEL_LATEST_STATES_REQUIRE_REVIEW: 并列最近保留状态不可任选一个比较；"
                "请用REVIEW_REQUIRED+UNCERTAIN。")

        comparator = None
        if disposition == RETAIN and evolution == "FIRST_VISIBLE":
            if same_time_retained:
                raise ToolError(
                    "FIRST_VISIBLE_REQUIRES_NO_SAME_TIME_RETAINED_STATE: 已有同刻保留或待核CP；"
                    "请横向比较后判SUPPORT_ONLY或NEW_EVIDENCE_ROUND，不能重复声明首见。")
            comparator_checkpoint_id = None
        else:
            comparator_pool = (same_time_retained
                               if disposition == SUPPORT and same_time_retained
                               else latest_retained)
            comparator_checkpoint_id = (next(iter(comparator_pool))
                                        if len(comparator_pool) == 1 else None)
            if comparator_checkpoint_id is None and disposition == REVIEW \
                    and evolution == "UNCERTAIN":
                comparator_checkpoint_id = self.read_adjudication_context(
                    checkpoint_id)["review_comparator_checkpoint_id"]
        if comparator_checkpoint_id is not None:
            comparator = self.checkpoints.require(comparator_checkpoint_id)
        if disposition in {SUPPORT, CONTEXT}:
            if comparator is None:
                raise ToolError(disposition + "_REQUIRES_COMPARATOR")
            if disposition == SUPPORT and evolution not in SUPPORT_EVOLUTIONS:
                raise ToolError("SUPPORT_ONLY_EVOLUTION_INVALID:" + evolution)
            if disposition == CONTEXT and evolution != "NEW_EVIDENCE_ROUND":
                raise ToolError("CONTEXT_ONLY_REQUIRES_NEW_EVIDENCE_ROUND")
            valid_comparators = (latest_retained | same_time_retained
                                 if disposition == SUPPORT else latest_retained)
            if comparator_checkpoint_id not in valid_comparators:
                raise ToolError(
                    "COMPARATOR_NOT_LATEST_RETAINED_STATE: 必须挂到程序确定的最近比较状态，"
                    "不能跳过中间CP、同刻状态或已有诊断CP。当前唯一可选comparator："
                    + ",".join(sorted(valid_comparators)))
            if disposition == CONTEXT and not evidence_supports:
                raise ToolError(
                    "CONTEXT_ONLY_REQUIRES_EVIDENCE_SUPPORT: 新证据上下文必须引用实际新增患者证据；"
                    "没有新增证据时使用SUPPORT_ONLY。")
        elif disposition == RETAIN:
            if comparator is not None:
                if evolution != "NEW_EVIDENCE_ROUND":
                    raise ToolError(
                        "RETAIN_WITH_COMPARATOR_REQUIRES_NEW_EVIDENCE_ROUND")
                if comparator_checkpoint_id not in latest_retained:
                    raise ToolError(
                        "COMPARATOR_NOT_LATEST_RETAINED_STATE: 只能相对最近保留或待核状态判定新增证据，"
                        "不能跳过中间CP、选择未保留CP或无视已有诊断CP。当前唯一可选comparator："
                        + ",".join(sorted(latest_retained)))
                if not evidence_supports:
                    raise ToolError(
                        "NEW_EVIDENCE_ROUND_REQUIRES_EVIDENCE_SUPPORT: "
                        "不同动作、复述或更具体计划本身不能替代新增患者证据。")
            elif evolution != "FIRST_VISIBLE":
                raise ToolError("RETAIN_WITHOUT_COMPARATOR_REQUIRES_FIRST_VISIBLE")
            elif any(compare(candidate, checkpoint)["relation"] == "before"
                     for candidate in self.checkpoints.checkpoints
                     if candidate["checkpoint_id"] != checkpoint_id):
                raise ToolError(
                    "FIRST_VISIBLE_REQUIRES_NO_PRIOR_RETAINED_STATE: 已有更早可见候选状态时，"
                    "无论其保留或待核，都不能重新声明首见锚点。")

        self._require_current_source_read(checkpoint)
        evidence_comparators = [comparator] if comparator is not None else []
        if comparator_checkpoint_id in same_time_retained and len(latest_retained) == 1:
            evidence_comparators.append(self.checkpoints.require(next(iter(latest_retained))))
        for evidence_comparator in evidence_comparators:
            excluded = ([comparator] if comparator is not None
                        and evidence_comparator["checkpoint_id"] != comparator_checkpoint_id
                        else [])
            same_time_evidence_ids = {
                citation["source_id"]
                for citation in (self.items.get(comparator_checkpoint_id) or {}).get(
                    "evidence_supports", [])} if excluded else set()
            if disposition in {RETAIN, SUPPORT, CONTEXT}:
                self._require_timed_interval_reports(
                    checkpoint, evidence_comparator, exclude_comparators=excluded,
                    exclude_source_ids=same_time_evidence_ids,
                    pending_evidence=consumed_evidence)
            if disposition == SUPPORT:
                self._require_support_has_no_new_interval_reports(
                    checkpoint, evidence_comparator, exclude_comparators=excluded,
                    exclude_source_ids=same_time_evidence_ids,
                    pending_evidence=consumed_evidence)
        if comparator is not None:
            self._require_comparator_read(
                checkpoint, comparator,
                require_diagnostic_target=(
                    disposition in {RETAIN, CONTEXT} and evolution == "NEW_EVIDENCE_ROUND"))
        evidence = self._evidence(
            checkpoint, evidence_supports, disposition=disposition, evolution=evolution,
            comparator=comparator, pending_evidence=pending_evidence,
            consumed_evidence=consumed_evidence)
        item = dict(
            checkpoint_id=checkpoint_id, disposition=disposition, evolution=evolution,
            comparator_checkpoint_id=comparator_checkpoint_id,
            evidence_supports=evidence, evidence_source_status=evidence_source_status,
            review_tags=review_tags,
            rationale=rationale.strip(), actor=ACTOR,
            review_status=("REVIEW_REQUIRED" if disposition == REVIEW or review_tags
                           else "CANDIDATE_ADJUDICATED"))
        self.items[checkpoint_id] = item
        if disposition in {RETAIN, CONTEXT, REVIEW}:
            self.retained_checkpoint_ids.add(checkpoint_id)
        return dict(recorded=True, item=deepcopy(item),
                    note=("程序仅核验结构、原文定位、span不重叠、最近保留状态和检索时钟；"
                          "这不构成临床关系或独立CP的专家确认。"))

    def _action_review_phase(self, checkpoint):
        if checkpoint.get("primary_evaluation_eligible") is False:
            return "POSTOPERATIVE_TRAJECTORY"
        explicit = [action.get("phase") for action in checkpoint.get("candidate_actions") or []
                    if action.get("phase") in PHASES]
        return explicit[0] if explicit else checkpoint.get("phase") or "INITIAL_RESECTABILITY_ASSESSMENT"

    def _operation_source_ids(self):
        return sorted({item["source_id"] for item in self.task_time_bounds.get("evidence") or []
                       if isinstance(item.get("source_id"), str) and item["source_id"]})

    def read_action_review_context(self, checkpoint_id):
        checkpoint = self.checkpoints.require(checkpoint_id)
        if checkpoint_id not in self.checkpoints.action_review_ids:
            raise ToolError("ACTION_REVIEW_NOT_REQUIRED:" + checkpoint_id)
        phase = self._action_review_phase(checkpoint)
        operation_source_ids = self._operation_source_ids()
        self.checkpoints.read_checkpoint_ids.add(checkpoint_id)
        self.action_review_context_ids.add(checkpoint_id)
        return dict(
            checkpoint_id=checkpoint_id, current=self.checkpoints.detail(checkpoint_id),
            phase=phase, operation_start=deepcopy(self.task_time_bounds.get("operation_start")),
            operation_source_ids=operation_source_ids,
            operation_source_evidence=deepcopy(self.task_time_bounds.get("evidence") or []),
            acquisition_clocks=[dict(
                source_id=source["source_id"],
                exam_time=deepcopy((source.get("clocks") or {}).get("exam_time")),
                specimen_time=deepcopy((source.get("clocks") or {}).get("specimen_time")))
                for source_id in checkpoint.get("source_ids") or []
                for source in [self.source_index.require(source_id)]
                if (source.get("clocks") or {}).get("exam_time")
                or (source.get("clocks") or {}).get("specimen_time")],
            trigger_flags=[flag for flag in checkpoint.get("review_flags") or []
                           if flag == ACTION_REVIEW_FLAG],
            available_actions=[get_action(action_id)
                               for action_id in action_ids_for_phase(phase)],
            dispositions=sorted(ACTION_DISPOSITIONS),
            removal_allowed=checkpoint.get("kind") != MANAGEMENT_KIND,
            note=("这是候选评价任务与检查执行、报告时间代理及已记录手术阶段的冲突复审，不是专家临床确认。"
                  "必须完整读取至少一份当前来源及一份手术记录。"
                  "report time只是文书时间代理，不是医生实际阅片或知晓结果的时刻；医生可能在正式报告前已阅片。"
                  "但手术开始前已完成、报告时间代理落在手术后的CT/MR，不应继续承担独立的术前可切除性再评估CP；"
                  "若不构成独立术后评价任务，撤销独立CP，报告仍保留为上下文。动作参考可留空或自由填写，是否留空不影响本复审。"))

    def action_review_context_tool(self):
        return Tool(
            name="read_checkpoint_action_review_context",
            description=("读取阶段冲突CP、手术边界、手术记录source_ids和当前阶段可用字典动作；"
                         "提交前须完整读取当前来源及手术记录。"),
            input_schema=dict(type="object", additionalProperties=False,
                              required=["checkpoint_id"],
                              properties=dict(checkpoint_id=dict(type="string", minLength=1))),
            run=self.read_action_review_context)

    def _require_operation_record_read(self):
        source_ids = self._operation_source_ids()
        if not source_ids:
            raise ToolError("OPERATION_RECORD_SOURCE_UNAVAILABLE")
        fully_read = {source_id for source_id in source_ids
                      if self.source_index.source_fully_delivered(source_id)}
        if not fully_read:
            raise ToolError(
                "OPERATION_RECORD_NOT_FULLY_READ: 至少一份手术记录必须实际完整返回给模型；"
                "若结果spilled，必须用read_spilled分页读完handle全部内容：" + ",".join(source_ids))

    def review_action(self, checkpoint_id, disposition, rationale, action_id=None,
                      action_type=None, target=None):
        checkpoint = self.checkpoints.by_id.get(checkpoint_id)
        if checkpoint is None:
            self._remember_problem("UNKNOWN_CHECKPOINT_ID", checkpoint_id)
            raise ToolError("UNKNOWN_CHECKPOINT_ID:" + str(checkpoint_id))
        if checkpoint_id not in self.checkpoints.action_review_ids:
            raise ToolError("ACTION_REVIEW_NOT_REQUIRED:" + checkpoint_id)
        if checkpoint_id in self.action_reviews:
            raise ToolError("DUPLICATE_ACTION_REVIEW:" + checkpoint_id)
        if disposition not in ACTION_DISPOSITIONS:
            raise ToolError("ACTION_REVIEW_DISPOSITION_INVALID:" + str(disposition))
        if checkpoint_id not in self.action_review_context_ids:
            raise ToolError("ACTION_REVIEW_CONTEXT_NOT_READ:" + checkpoint_id)
        if not isinstance(rationale, str) or not rationale.strip():
            raise ToolError("ACTION_REVIEW_RATIONALE_REQUIRED")
        if disposition == REMOVE_ACTION_CP and checkpoint.get("kind") == MANAGEMENT_KIND:
            raise ToolError("MANAGEMENT_ACTION_REVIEW_CANNOT_REMOVE_CP")
        self._require_current_source_read(checkpoint)
        self._require_operation_record_read()
        revised_action = None
        if disposition == RETAIN_ACTION_CP:
            revised_action = reference_action(action_id, action_type, target)
        item = dict(
            checkpoint_id=checkpoint_id, disposition=disposition,
            rationale=rationale.strip(), actor=ACTION_REVIEW_ACTOR,
            original_candidate_actions=deepcopy(checkpoint.get("candidate_actions") or []),
            candidate_action=revised_action,
            trigger_flags=[ACTION_REVIEW_FLAG],
            operation_start=deepcopy(self.task_time_bounds.get("operation_start")),
            operation_source_ids=self._operation_source_ids(),
            source_reads_verified=True)
        self.action_reviews[checkpoint_id] = item
        if disposition == REMOVE_ACTION_CP:
            self.retained_checkpoint_ids.discard(checkpoint_id)
        return dict(recorded=True, item=deepcopy(item),
                    retained_checkpoint_ids=sorted(self.retained_checkpoint_ids))

    def action_review_tool(self):
        return Tool(
            name="review_checkpoint_action",
            description=("复审候选任务与手术时间边界；可撤销诊断CP的独立评价任务，或保留CP。"
                         "保留时动作参考可留空，可用字典action_id，也可用OTHER_SPECIFIED自由描述；不做动作阶段或完整性校验。"),
            input_schema=dict(
                type="object", additionalProperties=False,
                required=["checkpoint_id", "disposition", "rationale"],
                properties=dict(
                    checkpoint_id=dict(type="string", minLength=1),
                    disposition=dict(type="string", enum=sorted(ACTION_DISPOSITIONS)),
                    action_id=dict(type="string", description="可选参考动作ID；可留空。"),
                    action_type=dict(type="string", description="可选自由文本动作类型。"),
                    target=dict(type="string", description="可选自由文本动作目标。"),
                    rationale=dict(type="string", minLength=1))),
            run=self.review_action, writes=True, requires_prior_tool_results=True)

    def adjudication_tool(self):
        citation_schema = dict(
            type="object", additionalProperties=False,
            required=["source_id", "quote"],
            properties=dict(source_id=dict(type="string", minLength=1),
                            quote=dict(type="string", minLength=1,
                                       description="逐字且在同一来源中唯一；重复时扩大引用上下文。")))
        return Tool(
            name="adjudicate_checkpoint",
            description=("裁决一个MANAGEMENT_REASSESSMENT候选CP。证据演化与来源核验分开；"
                         "外院或未明来源的新证据复述也可RETAIN并标来源属性。"
                         "REVIEW_REQUIRED保留独立CP；SUPPORT_ONLY归入同轮支持；"
                         "CONTEXT_ONLY只推进证据时间线，不形成独立评价CP。"),
            input_schema=dict(
                type="object", additionalProperties=False,
                required=["checkpoint_id", "disposition", "evolution", "rationale"],
                properties=dict(
                    checkpoint_id=dict(type="string", minLength=1),
                    disposition=dict(type="string", enum=sorted(DISPOSITIONS)),
                    evolution=dict(type="string", enum=sorted(EVOLUTIONS)),
                    evidence_supports=dict(type="array", items=citation_schema),
                    evidence_source_status=dict(
                        type="string", enum=sorted(EVIDENCE_SOURCE_STATUSES),
                        description="原始/本院来源、外院复述、未明来源复述；后两者自动添加来源及时间待核标签。"),
                    review_tags=dict(
                        type="array", uniqueItems=True,
                        items=dict(type="string", enum=sorted(REVIEW_TAGS)),
                        description="具体待核事项；来源待核标签由程序按evidence_source_status自动补充。"),
                    rationale=dict(type="string", minLength=1))),
            run=self.adjudicate, writes=True, requires_prior_tool_results=True)

    def finish_tool(self):
        def run(note=""):
            missing = [item for item in self.checkpoints.management_ids
                       if item not in self.items]
            missing_action_reviews = [item for item in self.checkpoints.action_review_ids
                                      if item not in self.action_reviews]
            if missing or missing_action_reviews or self.attempt_problems:
                problem = dict(
                    missing_checkpoint_ids=missing,
                    missing_action_review_checkpoint_ids=missing_action_reviews,
                    attempt_problems=deepcopy(self.attempt_problems),
                    guidance=("每个阶段冲突CP必须先完成一次动作复审，每个管理CP必须恰好裁决一次；"
                              "其他诊断CP不做证据演化裁决。修正后完成全部必需裁决，再调用finish。"))
                raise ToolError("CHECKPOINT_ADJUDICATION_INCOMPLETE:"
                                + json.dumps(problem, ensure_ascii=False))
            self.finished = True
            return dict(finished=True, note=note,
                        adjudicated_count=len(self.items),
                        action_reviewed_count=len(self.action_reviews),
                        missing_checkpoint_ids=[], missing_action_review_checkpoint_ids=[])
        return Tool(
            name="finish",
            description="完成全病例CP裁决；程序在此检查未知、重复和漏裁决。",
            input_schema=dict(type="object", additionalProperties=False,
                              properties=dict(note=dict(type="string"))),
            run=run, terminal=True)

    def result(self, *, case_id, stop, final=None):
        items = [deepcopy(self.items[checkpoint_id])
                 for checkpoint_id in self.checkpoints.management_ids
                 if checkpoint_id in self.items]
        missing = [item for item in self.checkpoints.management_ids
                   if item not in self.items]
        action_reviews = [deepcopy(self.action_reviews[checkpoint_id])
                          for checkpoint_id in self.checkpoints.action_review_ids
                          if checkpoint_id in self.action_reviews]
        missing_action_reviews = [item for item in self.checkpoints.action_review_ids
                                  if item not in self.action_reviews]
        listed = set(self.checkpoints.returned_checkpoint_ids)
        expected = set(self.checkpoints.by_id)
        complete = (stop == "answered" and self.finished and not missing
                    and not missing_action_reviews and not self.attempt_problems
                    and (not self.checkpoints.management_ids
                         and not self.checkpoints.action_review_ids or expected <= listed))
        summary = dict(
            stop=stop, final=deepcopy(final or {}), complete=complete,
            management_checkpoint_count=len(self.checkpoints.management_ids),
            diagnostic_checkpoint_count=len(expected) - len(self.checkpoints.management_ids),
            adjudicated_count=len(items), missing_checkpoint_ids=missing,
            action_review_required_ids=list(self.checkpoints.action_review_ids),
            action_reviewed_count=len(action_reviews),
            missing_action_review_checkpoint_ids=missing_action_reviews,
            action_review_disposition_counts=dict(sorted(Counter(
                item["disposition"] for item in action_reviews).items())),
            disposition_counts=dict(sorted(Counter(
                item["disposition"] for item in items).items())),
            evolution_counts=dict(sorted(Counter(
                item["evolution"] for item in items).items())),
            interval_evidence_review=dict(required=False, optional_index=True),
            attempt_problems=deepcopy(self.attempt_problems),
            candidate_checkpoint_list_coverage=dict(
                required_checkpoint_count=len(expected),
                listed_checkpoint_count=len(expected & listed),
                unlisted_checkpoint_ids=sorted(expected - listed),
                complete=expected <= listed),
            limitations=deepcopy(self.checkpoints.limitations),
            clinical_reference_created=False,
            candidate_review_only=True,
            note=("裁决结果仍供候选审核；引文和时钟核验不等于临床确认，也不证明引文"
                  "在语义上必然是患者证据。成员候选缺失或span无效会列入limitations，"
                  "且不能据此接受证据引文。"))
        return dict(format=ADJUDICATION_FORMAT, case_id=case_id,
                    items=items, action_reviews=action_reviews, summary=summary)


def checkpoint_adjudication_tools(registry, *, checkpoint_index, source_index,
                                  task_time_bounds=None):
    store = CheckpointAdjudicationStore(
        checkpoint_index=checkpoint_index, source_index=source_index,
        task_time_bounds=task_time_bounds)
    registry.register(store.interval_tools()[0])
    registry.register(store.scoped_search_tool())
    registry.register(store.adjudication_context_tool())
    registry.register(store.action_review_context_tool())
    registry.register(store.action_review_tool())
    registry.register(store.adjudication_tool())
    registry.register(store.finish_tool())
    return store


def build_prompt(checkpoints, *, case_id):
    management_count = sum(item.get("kind") == MANAGEMENT_KIND for item in checkpoints)
    action_review_count = sum(ACTION_REVIEW_FLAG in (item.get("review_flags") or [])
                              for item in checkpoints)
    return """## 病例 %s 的全病例候选CP动作复审与证据演化裁决

候选CP共 %d 个，其中MANAGEMENT_REASSESSMENT共 %d 个，阶段冲突动作复审共 %d 个。先逐页list_candidate_checkpoints查看全部CP。
凡带ACTION_TASK_MISMATCH_REVIEW_REQUIRED的CP，先read_checkpoint_action_review_context，完整读取至少一份当前来源和一份手术记录后，用review_checkpoint_action提交一次。REMOVE_INDEPENDENT_CP只用于无独立评价任务的诊断CP；保留时只能用RETAIN_CP_WITH_ACTION和字典action_id，OTHER_SPECIFIED才另填具体target。不要仅凭程序标签裁决，必须阅读手术记录。撤销后程序立即重接最近保留comparator。
动作复审完成后，按clock从早到晚，每个管理CP先read_checkpoint_adjudication_context，由程序返回当前CP、唯一最近保留、证据上下文或待核comparator及同刻候选索引，不得自行选择比较对象。未撤销诊断CP、证据上下文和待核管理CP也属于后续比较全景。每个管理CP恰好adjudicate_checkpoint一次。当前和管理comparator均须完整阅读至少一份原文。同刻不妨碍语义归并；动作更具体、新计划、转科、复述或执行不等于证据演化；CT后既有EUS+FNA动作时，后续转入记录中的EUS+FNA/择期手术应归并为SUPPORT_ONLY。
每次裁决前读取当前来源原文。SUPPORT_ONLY不强制读取诊断comparator报告；仅NEW_EVIDENCE_ROUND或关系不清时用search_checkpoint_sources按需检索，RETAIN或CONTEXT_ONLY的NEW_EVIDENCE_ROUND须在当前CP/comparator上下文中读取诊断comparator目标报告。区间索引不要求逐项处置。
证据演化的底线是新增，不要求异常、阳性、专科特异性或改变管理。comparator后新回报的常规检验、术前监测及正常/阴性结果同样构成证据演化；程序已确认的timed_interval_report_groups存在时不得无新增的SUPPORT_ONLY。独立管理CP还需实质再评价：同一未决管理问题下，证据可以连续积累，但只保留最能体现新证据后的实质再评价的代表CP；动作是否相似不是判断标准。有新增证据但当前文书只复述结果、重复既定计划或执行安排时，用CONTEXT_ONLY+NEW_EVIDENCE_ROUND，推进证据时间线但不形成独立评价CP。
RETAIN或CONTEXT_ONLY的NEW_EVIDENCE_ROUND必须附不重叠于当前member candidate span的逐字患者证据，且原始证据严格晚于comparator、不晚于当前CP。若comparator是连续CONTEXT_ONLY链，后续RETAIN可用pending_context_evidence中的原source_id携带已积累证据，形成实质再评价的代表CP；CONTEXT_ONLY不能重复消费，同报告副本不能换source_id绕过。comparator目标报告及其在后续文书中的旧复述均不可用；BEFORE_ACQUISITION comparator的未来目标报告只用于识别比较对象。时间或实质再评价关系不确定用REVIEW_REQUIRED+UNCERTAIN。
逐项提交后立即继续，全部动作复审和管理CP完成后finish。
""" % (case_id, len(checkpoints), management_count, action_review_count)


def run_checkpoint_adjudication(harness, *, case_id, sources, candidates, projection):
    """Run one case-level adjudication turn through the existing harness."""
    checkpoints = list(projection.get("candidate_checkpoints") or ())
    source_index = SourceIndex(sources)
    checkpoint_index = AdjudicationCheckpointIndex(checkpoints, candidates)
    task_time_bounds = (projection.get("summary") or {}).get("task_time_bounds") or {}
    if not checkpoint_index.management_ids and not checkpoint_index.action_review_ids:
        store = CheckpointAdjudicationStore(
            checkpoint_index=checkpoint_index, source_index=source_index,
            task_time_bounds=task_time_bounds)
        store.finished = True
        return store.result(case_id=case_id, stop="answered",
                            final=dict(note="无管理CP或阶段冲突动作需要本阶段裁决。"))

    session = harness.session_for("checkpoint_adjudication")
    registry = harness.new_registry(session=session)
    source_index.register(registry)
    for tool in checkpoint_index.tools():
        registry.register(tool)
    store = checkpoint_adjudication_tools(
        registry, checkpoint_index=checkpoint_index, source_index=source_index,
        task_time_bounds=task_time_bounds)
    agent = harness.agent(registry=registry, session=session,
                          system_prompt=ADJUDICATION_SYSTEM_PROMPT)
    outcome = agent.act(build_prompt(checkpoints, case_id=case_id),
                        final_tool=registry.get("finish"))
    stop = outcome.stop
    final = deepcopy(getattr(outcome, "final", None) or {})
    if stop == "answered" and not store.finished:
        missing = [checkpoint_id for checkpoint_id in checkpoint_index.management_ids
                   if checkpoint_id not in store.items]
        missing_action_reviews = [checkpoint_id for checkpoint_id in checkpoint_index.action_review_ids
                                  if checkpoint_id not in store.action_reviews]
        expected = set(checkpoint_index.by_id)
        listed = set(checkpoint_index.returned_checkpoint_ids)
        if not missing and not missing_action_reviews and not store.attempt_problems \
                and expected <= listed:
            final["program_completion_validation"] = store.finish_tool().run(
                note="Agent已结束且全部动作复审、管理CP裁决、列表覆盖和尝试记录完整；程序补做完成校验。")
        else:
            stop = "not_finished"
    return store.result(case_id=case_id, stop=stop, final=final)


__all__ = [
    "ADJUDICATION_FORMAT", "ADJUDICATION_SYSTEM_PROMPT",
    "AdjudicationCheckpointIndex", "CheckpointAdjudicationStore",
    "build_prompt", "checkpoint_adjudication_tools", "run_checkpoint_adjudication",
]
