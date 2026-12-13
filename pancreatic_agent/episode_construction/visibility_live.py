"""Reconstruct CP visibility and publish source-bound development Episodes."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import traceback
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
from gzip import decompress
from pathlib import Path
from tempfile import mkdtemp
from uuid import uuid4

from pancreatic_agent.contracts.pdac_v21.common import InvocationContext
from pancreatic_agent.sequential.model_gateway import (
    OpenAISDKAdapter,
    UnifiedModelGateway,
    expected_cache_namespace,
)
from pancreatic_agent.sequential.persistence import (
    EPISODE_DEVELOPMENT_BUDGET_ID,
    ArtifactRepository,
    RunRepository,
)
from scripts.cohort_construction.model_api import load_boyu_settings
from scripts.cohort_construction.p2_checkpoint_harness.agent import Agent, Budget, STOP_FORMAT_FAILED
from scripts.cohort_construction.p2_checkpoint_harness.session import Session
from scripts.cohort_construction.p2_checkpoint_harness.tools import ToolRegistry

from .binding import BindingError, SourceBinding, assert_model_surface
from .budget import (
    DEFAULT_DEVELOPMENT_MODEL, EpisodeExecutionProfile, add_development_options,
    development_overrides, development_transport_options,
)
from .construction_review import (
    SEMANTIC_CONSTRUCTION, TIME_SUPPORT_VALIDATION, V6_DECISION_OPPORTUNITIES, V6_INCREMENTAL,
    check_candidates, discovery_events,
    evidence_index, review_issues,
)
from .episode_materialization import (
    INCOMPLETE_VISIBILITY_REVIEWS, ObservationScope, episode_candidates,
    materialize_episode, visibility_predecessor,
)
from .evidence_visibility import (
    AVAILABLE,
    BODY,
    CLINICAL_STATUS,
    ARCHIVED_DECISION_POLICIES,
    UNAVAILABLE,
    POLICY_VERSION,
    Checkpoint,
    CheckpointVisibility,
    VisibilityPool,
    clock_window,
    clocks_with,
    NARRATIVE_TYPE,
    clinical_type,
    subtract_ranges,
)
from .live import (
    DEVELOPMENT_SCOPE,
    GatewayTransport,
    SourceTools,
    matches_prepared_sources,
    save_json,
    usage_totals,
)
from .runtime import SourceRecord, canonical, digest, identity

ROOT = Path(__file__).resolve().parents[2]
STAGE = "evidence-visibility"
CONTRACT = "EPISODE12_EVIDENCE_VISIBILITY"

SYSTEM_PROMPT = """# PDAC 决策时点的证据可见性

程序给出当前临床问题和研究信息截止。你的任务是核对原文的先后、遮蔽本次管理答案、恢复有凭据的局部事实。程序自动保留当前时点合法的默认内容及前序原文，不按临床重要性删减。无需重复提交背景证据。可用 list_sources、search_sources 和 read_source 定向查阅本病例的许可原文。后续材料可以定位事件。术前讨论和术前小结只用于研究侧查证，其中独有的事实只在审计中说明。下游只能从依时可用的独立原文得到该事实。

## 当前问题与文书审核

review_tasks 列出需要审核的来源。核对目标文书及其他记录同一次管理判断的原文。当前目标的适应证、禁忌、已同意、拟行操作及已经安排的治疗都可能是答案，即使写成条件、建议、计划或出现在多份文书。取证问题中，同一次操作的「已排除禁忌」「拟行 EUS + FNA」「已签署」分别属于资格、行动或同意的答案。对照原文，保留能独立成立的决策前症状、查体、影像与化验等事实。已经在更早的独立决策中形成的计划，随后复评时可以作历史。区分计划和实际执行。文书同日在本案中仍须单独核对。对事后补录且直接绑定本次临床事件的同期病程，只有原文明确记载在本次行动前已获得的事实才能局部释放。release 只引有依据的前置事实，withhold 从随后管理判断开始，用 reason 说明临床先后。若一句写成「先阅片见某发现，遂决定某行动」，把同一句切开，release 引述阅片发现，withhold 从「遂决定」开始。日期与定量细节只有在决策前原文支持时才能保留。更晚的回顾、报告结果和执行不提前。全文中每处重复答案都应明确遮蔽，包括表单、查房、病程、会诊或转入转出记录。

对 narrative_selection_sources 和 report_anchor_selection_sources 每个来源提交一条 SELECT_SOURCE。只有该来源的 default 为 AVAILABLE 才用 use_default:true，可用 withhold 扣除具体句段。其余待审核来源省略 use_default，逐字 release 有时序依据的局部事实。对默认可见、仅需扣除少数区段的来源，沿用默认范围。对与截止重叠的文书，说明事实在本次判断之前已经获得的依据，明确遮蔽同次或后续行动。早建文书若有明确后填的结果，把结果和原文中对应该段的补录时间一起绑定为扣留区段。这样程序可沿用时序依据。将预约时间与补录时间分开判断。无可确认原文可提交空 release。需要通读却标为 PAGED_FOR_CONTEXT 的必审来源，从 start=0 依 next_start 读完。其他来源可以按需查阅。prior_narrative_excerpts 是自然承接的原文，只有发现特定冲突时才需要提交扣留。用引文将旧计划限定到适用的历史事件。

## 晚发影像

查看 delayed_objective_report_candidates 中有核验价值的检查。程序区分检查完成、报告形成或审核与临床获知结果。用早期查房、病程、初步阅片或独立客观记录核验是否在当前决策前掌握了该具体发现。检查申请、已完成检查、后来治疗或后来病理均不能支持较早已获知报告结论。只关联已获知的具体事实，用较早合法来源的原文表达。若原文已默认可见，用 AVAILABLE 引用候选报告段与较早支持段，程序只记录关联，不重复加入原文。若支持段位于待审核的混合文书，同时在该来源的 review 中 release 对应的早期事实。没有充分依据时保持原状。整份晚发报告和新增的数值、范围、分期、血管关系等仍依报告时间进入。可在 note 说明发现无法核实，或唯一线索来自固定排除文书。

## 提交

返回 {"final":{"assertions":[...],"note":"可省略的核验说明"}}。没有待审核项和补充时 assertions 为 []。对同一段使用连续逐字原文，保持空格及标点，重复原文提供从 1 起算的 occurrence。release 与 withhold 不得重叠。每处结论扣留用独立的精确范围。

- 局部释放：{"operation":"SELECT_SOURCE","source_handle":"S0001","release":[{"quote":"既有影像所见","reason":"原文明确先阅片"}],"withhold":[{"quote":"本次管理安排","reason":"其后形成的本次答案"}],"reason":"同一临床事件内的先后"}。已默认可见时可改用 use_default:true 和空 release。若需扣留在工具中找到的其他来源原文，用 UNAVAILABLE 引用精确区段。报告作为本次复评的形成时钟时，可用 release 提供形成时可见的原报告区段。
- 局部断言：{"operation":"AVAILABLE","evidence":{"source_handle":"S0002","quote":"报告中的具体发现"},"supported_by":[{"source_handle":"S0001","quote":"决策前获得的具体发现"}],"shared_finding":"两份原文支持的具体判断","reason":"同次检查与较早获知的依据"}。用 UNAVAILABLE 扣除诸如目录回查中发现的同次答案，evidence 指定原文，supported_by 提供依据。可用已登记的引文句柄替代引用对象。

Repair 只处理程序指出的问题和相应来源。提交涉及的断言及需要补齐的审核。程序保留其他成功绑定，临床未定可以撤回受影响的释放。
"""


class Archive:
    def __init__(self, path, *, expected_hashes=None, archived_policy=None):
        self.path = path
        self.expected_hashes = expected_hashes
        self.hashes = {}
        self.ingress = self.read("ingress_receipt")
        self.source_filter = None
        filter_path = self.path / "source-filter.json"
        if self.ingress.get("source_filter_sha256") and not filter_path.is_file():
            raise ValueError("ARCHIVE_SOURCE_FILTER_MISSING")
        if filter_path.is_file():
            raw_filter = filter_path.read_bytes()
            self.source_filter = json.loads(raw_filter)
            if self.ingress.get("source_filter_sha256") != digest(self.source_filter):
                raise ValueError("ARCHIVE_SOURCE_FILTER_HASH_MISMATCH")
            self.hashes["source-filter.json"] = hashlib.sha256(raw_filter).hexdigest()
        self.alias = self.ingress["patient_alias"]
        self.config = self.read("run_config")
        sources = [SourceRecord.model_validate(row) for row in self.read("sources")]
        if self.source_filter is not None:
            retained_refs = {
                hashlib.sha256(source.source_id.encode()).hexdigest()
                for source in sources
            }
            declared_refs = {
                row["source_ref"] for row in self.source_filter["sources"]
                if row.get("status") == "RETAINED"
            }
            if (retained_refs != declared_refs
                    or len(self.source_filter["sources"]) != self.source_filter["delivery_source_count"]
                    or self.source_filter["research_input_source_count"] != len(sources)):
                raise ValueError("ARCHIVE_SOURCE_FILTER_SCOPE_MISMATCH")
        if not matches_prepared_sources(
            self.alias, sources, self.ingress, DEVELOPMENT_SCOPE
        ):
            raise ValueError("ARCHIVE_SOURCE_DELIVERY_MISMATCH")
        binding = SourceBinding(self.alias, sources)
        mappings = self.read("handle_bindings")
        handles = {mappings[handle]: handle for handle in binding.sources}
        if len(handles) != len(sources) or any(
            not h.startswith("S") or not h[1:].isdigit() for h in handles
        ):
            raise ValueError("ARCHIVE_SOURCE_HANDLES_INVALID")
        construction_input = self.read("cp-construction-input")
        task_input = construction_input["input"]
        result = self.read("cp-construction-experiment")
        self.construction_version = result["construction_version"]
        revision = result.get("skill_revision")
        incremental_v6 = revision in (V6_INCREMENTAL, V6_DECISION_OPPORTUNITIES)
        conservative_construction = revision == V6_DECISION_OPPORTUNITIES
        self.conservative_cutoff = conservative_construction and (
            archived_policy in {None, POLICY_VERSION} or archived_policy in ARCHIVED_DECISION_POLICIES
        )
        if (
            self.construction_version not in {"V6", SEMANTIC_CONSTRUCTION}
            or result["ok"] is not True
            or result["normalization_used"] is not False
            or result["input_sha256"] != digest(task_input)
            or revision != construction_input.get("skill_revision")
            or (revision is not None and (not incremental_v6 or self.construction_version != SEMANTIC_CONSTRUCTION))
            or (incremental_v6 and not (
                result["skill_sha256"] == construction_input["skill_sha256"] == digest(construction_input["skill"])
            ))
        ):
            raise ValueError("ARCHIVE_NOT_COMPLETED_CP_CONSTRUCTION")
        validation_events = construction_input.get("validation_events")
        if validation_events is None:
            validation_events = discovery_events(task_input)
        else:
            validation_sha = digest(validation_events)
            if (
                construction_input.get("validation_events_sha256") != validation_sha
                or construction_input.get("discovery_sha256") != validation_sha
            ):
                raise ValueError("ARCHIVE_CONSTRUCTION_VALIDATION_EVIDENCE_HASH_MISMATCH")
        references = evidence_index(validation_events)
        evidence = {
            ref: {key: row[key] for key in ("source_handle", "quote", "occurrence") if key in row}
            for ref, row in references.items()
        }
        self.pool = VisibilityPool(binding, handles, evidence)
        validated = self.read("cp-construction-validation")
        validation_by_index = {}
        for status, rows in validated.items():
            for row in rows:
                index = row["item_index"]
                if index in validation_by_index:
                    raise ValueError("ARCHIVE_CP_INDEX_AMBIGUOUS")
                validation_by_index[index] = status, row
        items = result["final"]["items"]
        if set(validation_by_index) != set(range(len(items))):
            raise ValueError("ARCHIVE_CP_VALIDATION_COVERAGE_MISMATCH")
        self.checkpoints = {}
        self.anchor_context = {}
        self.candidate_statuses = {}
        self.semantic_candidates = None
        if self.construction_version == SEMANTIC_CONSTRUCTION:
            self.semantic_candidates = {}
            validation_version = result.get("construction_validation_version")
            if validation_version not in {None, TIME_SUPPORT_VALIDATION}:
                raise ValueError("UNKNOWN_CONSTRUCTION_VALIDATION_VERSION")
            rechecked = check_candidates(items, references, VisibilitySourceTools(self.pool, None),
                                         incremental_v6=incremental_v6,
                                         bind_recorded_clocks=validation_version == TIME_SUPPORT_VALIDATION,
                                         conservative_time=conservative_construction)
        for index, row in enumerate(items):
            label = f"CP{index + 1:02d}"
            status, saved = validation_by_index[index]
            if self.semantic_candidates is not None:
                if not isinstance(row, dict) or any(saved.get(key) != value for key, value in row.items()):
                    raise ValueError("ARCHIVE_CONSTRUCTION_VALIDATION_ITEM_MISMATCH")
                current = rechecked[index]
                issues = {**review_issues(saved), **review_issues(current)}
                if status != current["validation_status"].lower() or issues:
                    status = "review_required"
                self.semantic_candidates[label] = {
                    "phase": row.get("phase"),
                    "predecessor_cp": current.get("accepted_predecessor"),
                    "construction_issues": issues,
                }
                if incremental_v6 and row.get("phase") == "INTRAOPERATIVE":
                    self.semantic_candidates[label]["study_scope"] = "INDEPENDENT_INTRAOPERATIVE"
                if incremental_v6 and current.get("scope_exclusion"):
                    self.semantic_candidates[label]["study_scope"] = current["scope_exclusion"]
            self.candidate_statuses[label] = status
            self.checkpoints[label], self.anchor_context[label] = self.checkpoint(
                label, index, row, rechecked[index]["resolved_citations"] if incremental_v6 else None,
            )

    def read(self, name):
        name = f"{name}.json"
        path = self.path / name
        raw = path.read_bytes() if path.is_file() else decompress((self.path / f"{name}.gz").read_bytes())
        actual = hashlib.sha256(raw).hexdigest()
        if self.expected_hashes is not None and actual != self.expected_hashes.get(name):
            raise ValueError(f"ARCHIVE_SHA256_MISMATCH: {name}")
        self.hashes[name] = actual
        return json.loads(raw)

    def checkpoint(self, label, index, row, verified_citations=None):
        trigger_records, trigger_spans, context = {}, defaultdict(list), []
        if not isinstance(row, dict):
            row = {}
        boundary_raw = (
            row.get("decision_window_end")
            if isinstance(row.get("decision_window_end"), str)
            else None
        )
        boundary = clock_window(boundary_raw)
        anchors = []
        for field, role in (
            ("trigger_refs", "trigger"),
            ("reconstruction_refs", "reconstruction"),
        ):
            refs = row.get(field)
            if isinstance(refs, list):
                anchors.extend((ref, role) for ref in refs if isinstance(ref, str))
        if isinstance(row.get("new_citations"), list):
            anchors.extend(
                (
                    {key: val for key, val in citation.items() if key != "role"},
                    citation.get("role"),
                )
                for citation in row["new_citations"]
                if isinstance(citation, dict)
            )
        if verified_citations is not None:
            anchors = [
                ({k: citation[k] for k in ("source_handle", "quote", "occurrence") if k in citation},
                 citation["role"])
                for citation in verified_citations
            ]
        for ref, role in anchors:
            try:
                target = self.pool.resolve(ref)
            except (BindingError, ValueError, TypeError):
                continue  # Frozen V6 validation keeps the original anchor issue.
            if target.anchor is None:
                continue
            context.append(
                {
                    "role": role,
                    "reference": ref,
                    "source_handle": target.handle,
                    "quote": target.anchor.exact_quote,
                }
            )
            if role == "trigger":
                trigger_spans[target.handle].append(target.anchor)
                body = clocks_with(self.pool.clocks[target.handle], BODY)
                if body:
                    trigger_records[target.handle] = body
        # An archived candidate may serialize a minute-level clock with ':00'.
        if boundary and boundary.precision == "SECOND":
            time_support = row.get("time_support")
            witnessed = (trigger_records.values() if self.semantic_candidates is None else (
                self.pool.clocks[handle] for handle in (time_support if isinstance(time_support, list) else ())
                if isinstance(handle, str) and handle in self.pool.clocks
            ))
            precisions = {c.window.precision for clocks in witnessed for c in clocks
                          if c.window and c.window.start == boundary.start}
            if "MINUTE" in precisions and (self.semantic_candidates is None or "SECOND" not in precisions):
                boundary = clock_window(boundary_raw, "MINUTE")
        checkpoint_id = identity(
            "visibility-cp",
            self.alias,
            self.hashes["cp-construction-experiment.json"],
            index,
        )
        question = row.get("decision_question")
        reconstructed_upper_bound = None
        if self.conservative_cutoff and row.get("anchor_type") == "RELATIVE_INTERVAL":
            start = clock_window(row.get("decision_window_start"))
            if start and start.relative_to(boundary) == "BEFORE":
                reconstructed_upper_bound = boundary
                boundary_raw, boundary = row["decision_window_start"], start
        return Checkpoint(
            label,
            checkpoint_id,
            boundary_raw,
            boundary,
            question,
            row.get("time_basis"),
            trigger_records,
            dict(trigger_spans),
            row.get("boundary_status"),
            row.get("anchor_type") if self.semantic_candidates is not None else None,
            row.get("decision_window_start") if self.semantic_candidates is not None else None,
            tuple(h for h in row["time_support"] if isinstance(h, str)) if verified_citations is not None
            and isinstance(row.get("time_support"), list) else (),
            reconstructed_upper_bound,
        ), context


class VisibilitySourceTools(SourceTools):
    def __init__(self, pool, limits):
        super().__init__(pool.binding, limits=limits)
        self.public = pool.handles
        self.reverse = {internal: handle for handle, internal in self.public.items()}

    @staticmethod
    def metadata(source, source_handle):
        clocks = [
            [
                c.get("field_label", c.get("role")),
                c.get("original_value_as_permitted") or c.get("parsed_value"),
                c.get("precision"),
                c.get("timezone_as_recorded"),
            ]
            for c in source.clocks
        ]
        return {
            "source_handle": source_handle,
            "type": source.clinical_source_type or source.source_title,
            "document_clocks": clocks,
        }

def narrative_selection_handles(archive, visibility, review_sources=()):
    """Require explicit review of potentially mixed current notes and bound decisions."""
    pool = archive.pool
    handles = {}
    for handle in pool.sources:
        if visibility.current_day_narrative(handle) and visibility.defaults[handle].status != UNAVAILABLE:
            if handle not in visibility.excluded_documents:
                handles.setdefault(pool.duplicate_keys[handle], handle)

    for row in archive.anchor_context[visibility.cp.label]:
        handle = row["source_handle"]
        source = pool.sources[handle]
        if (
            not source.authorized or clinical_type(source) != NARRATIVE_TYPE
            or handle in visibility.excluded_documents
            or (visibility.defaults[handle].status == UNAVAILABLE and not visibility.bound_event_note(handle))
        ):
            continue
        if (row["role"] == "reconstruction" or visibility.current_day_narrative(handle)
                or visibility.bound_event_note(handle)):
            handles.setdefault(pool.duplicate_keys[handle], handle)

    for handle in review_sources:
        source = pool.sources.get(handle)
        if (
            source is None or not source.authorized or clinical_type(source) != NARRATIVE_TYPE
            or visibility.defaults[handle].status != AVAILABLE
        ):
            raise ValueError("INVALID_TARGETED_NARRATIVE_REVIEW_SOURCE")
        if handle not in visibility.excluded_documents:
            handles.setdefault(pool.duplicate_keys[handle], handle)

    return sorted(handles.values())


def prior_narrative_excerpts(visibility, previous_state, default_state):
    """Show exceptional historical excerpts so they can be corrected without recopying."""
    pool = visibility.pool
    prior = visibility.history_ranges(previous_state)
    defaults = defaultdict(list)
    for spans in default_state["memory_projection"]["provenance"].values():
        for span in spans:
            defaults[span["source_handle"]].append((span["start"], span["end"]))
    review = []
    for key, parts in prior.items():
        handle = pool.duplicate_groups[key][0]
        source = pool.sources[handle]
        if (clinical_type(source) != NARRATIVE_TYPE or handle in visibility.excluded_documents
                or visibility.defaults[handle].future_acquisition_guard):
            continue
        excerpts = [
            source.text[start:end] for start, end, _ in sorted(parts)
            if any(source.text[lo:hi].strip() for lo, hi in subtract_ranges(start, end, defaults[handle]))
        ]
        if excerpts:
            review.append({"source_handle": handle, "excerpts": excerpts})
    return review


def model_input(
    archive, state, tools, fits, focus=None, review_options=None, prior_review=(), *, review_feedback=None,
    review_sources=(),
):
    cp = state.cp
    anchor_handles = {
        row["source_handle"] for row in archive.anchor_context[cp.label]
    }

    delayed_handles = set(state.delayed_report_candidates()) - set(state.report_anchor_selection_handles())

    option_handles = {
        citation["source_handle"]
        for citation in (review_options or {}).values()
    }

    prior_handles = {row["source_handle"] for row in prior_review}
    narrative = narrative_selection_handles(archive, state, review_sources) if not focus and not review_options else []
    candidate_handles = anchor_handles | delayed_handles | option_handles | prior_handles | set(narrative)

    rows = []

    for handle, source in archive.pool.sources.items():
        if not source.authorized or handle not in candidate_handles:
            continue

        row = {
            **tools.metadata(source, handle),
            "default": state.defaults[handle].status,
        }

        row["text"] = source.text
        if handle in state.excluded_documents:
            row["decision_use"] = "RESEARCH_ONLY_FIXED_DOCUMENT_EXCLUSION"
        elif state.bound_event_note(handle) and state.defaults[handle].status == UNAVAILABLE:
            row["decision_use"] = "BOUND_EVENT_PREDECISION_EXCERPT_ONLY"

        rows.append(row)

    # Expose the actual default projection to the reviewing Agent.
    _, default_projection = state.materialize_memory({})

    released_handles = {
        item["source_handle"]
        for items in default_projection["provenance"].values()
        for item in items
    }

    withheld_by_handle = defaultdict(list)

    for item in default_projection["withheld"]:
        for handle in item["source_handles"]:
            detail = {"reason": item["reason"]}

            if "start" in item and "end" in item:
                detail["quote"] = archive.pool.sources[handle].text[
                    item["start"]:item["end"]
                ]

            withheld_by_handle[handle].append(detail)

    for row in rows:
        handle = row["source_handle"]
        row["total_characters"] = len(archive.pool.sources[handle].text)
        row["body_delivery"] = "INLINE" if "text" in row else "PAGED_ON_DEMAND"
        withheld = withheld_by_handle.get(handle, [])

        if handle not in released_handles:
            row["default_projection"] = "NONE"
        elif withheld:
            row["default_projection"] = "PARTIAL"
        else:
            row["default_projection"] = "FULL"

        if withheld:
            row["default_withheld_excerpts"] = withheld
    refs = defaultdict(list)
    for ref, citation in archive.pool.evidence_refs.items():
        refs[citation["source_handle"]].append(ref)
    payload = {
        "decision_window_end": cp.boundary_raw,
        "decision_boundary_precision": cp.boundary.precision if cp.boundary else None,
        "decision_question": cp.decision_question,
        "construction_time_context": cp.time_basis,
        "construction_anchors": archive.anchor_context[cp.label],
        "clock_columns": ["field", "original_time", "precision", "recorded_timezone"],
        "sources": rows,
        "source_coverage": "SCOPED_BODIES_WITH_DIRECTORY_TOOL",
    }
    if not focus and not review_options:
        report_anchors = state.report_anchor_selection_handles()
        anchor_groups = {state.pool.duplicate_keys[h] for h in narrative}
        supplemental = sorted(
            h for h in prior_handles if state.pool.duplicate_keys[h] not in anchor_groups
        )
        payload["review_tasks"] = {
            "cp_anchor_sources": sorted(anchor_handles),
            "delayed_objective_report_candidates": sorted(delayed_handles),
            "candidate_handles": sorted(candidate_handles),
            "scope": (
                "Review only CP anchors, mixed decision documents, boundary-anchoring reports, "
                "delayed objective reports, and prior excerpts outside the current default."
            ),
            "narrative_selection_sources": narrative,
            "current_note_sources": [h for h in narrative if state.requires_selection_mask(h)],
        }
        if report_anchors:
            payload["review_tasks"]["report_anchor_selection_sources"] = report_anchors
        if prior_review:
            payload["review_tasks"]["prior_narrative_excerpts"] = prior_review
        if supplemental:
            payload["review_tasks"]["supplemental_narrative_sources"] = supplemental
    if focus:
        payload["review_focus"] = focus
    if review_feedback:
        payload["review_feedback"] = review_feedback
    if review_options:
        payload["review_options"] = [
            {"evidence": ref, **citation} for ref, citation in review_options.items()
        ]
        payload["review_instruction"] = (
            "本次仅复核 review_options 中已逐字绑定的范围。evidence 字段必须是该表的句柄字符串，"
            "不能重抄或扩大引文。支持项仍可查整个来源池。证据不足以判定时跳过该项。"
            "晚发客观结果的 AVAILABLE 要指出较早支持原文中的具体事实。"
            '例如字段结构 {"evidence":"Q0001","operation":"AVAILABLE","supported_by":["E…"],'
            '"shared_finding":"具体事实","reason":"原文支持同次检查及该发现的依据"}。'
        )
    for row in rows:
        if row["source_handle"] in refs:
            row["existing_evidence_refs"] = refs[row["source_handle"]]
    anchor_handles.update(option_handles)
    if not fits(payload):
        payload["source_coverage"] = "COMPLETE_DIRECTORY_WITH_REQUIRED_PAGES"
        for row in rows:
            if row["source_handle"] not in anchor_handles and "text" in row:
                del row["text"]
                row["body_delivery"] = "PAGED_FOR_CONTEXT"
        if not fits(payload):
            for row in rows:
                if "text" in row:
                    del row["text"]
                    row["body_delivery"] = "PAGED_FOR_CONTEXT"
            if not fits(payload):
                raise ValueError("VISIBILITY_DIRECTORY_EXCEEDS_PROVIDER_CONTEXT")
    assert_model_surface(payload)
    return payload


def unread_required_sources(payload, coverage):
    intervals = defaultdict(list)
    for read in coverage:
        if read["channel"] == "TOOL_READ":
            intervals[read["source_handle"]].append((read["start"], read["end"]))
    missing = []
    for row in payload["sources"]:
        if row["body_delivery"] != "PAGED_FOR_CONTEXT":
            continue
        end = 0
        for start, stop in sorted(intervals[row["source_handle"]]):
            if start > end:
                break
            end = max(end, stop)
        if end < row["total_characters"]:
            missing.append(row["source_handle"])
    return missing


def _final_assertions(result):
    """Validate the assertion payload, including the known explanatory note."""
    if not result.ok or not isinstance(result.final, dict):
        return None
    final = result.final
    if set(final) - {"assertions", "note"} or (
        "note" in final and not isinstance(final["note"], str)
    ):
        return None
    assertions = final.get("assertions")
    return assertions if isinstance(assertions, list) else None


class VisibilityLocalValidationError(ValueError):
    """Retain a complete response when deterministic local checks find a repairable issue."""

    def __init__(self, issues, assertions, receipt):
        super().__init__("VISIBILITY_LOCAL_VALIDATION_FAILED")
        self.issues = issues
        self.assertions = assertions
        self.receipt = receipt


def run_agent(
    archive, visibility, transport, out, limits, focus=None, review_options=None, prior_review=(),
    *, review_feedback=None, review_sources=(), prior_explicit_reads=(), repair_from=None,
):
    label = visibility.cp.label
    profile = transport.execution
    registry = ToolRegistry(max_batch=profile.max_tool_calls_per_step)
    tools = VisibilitySourceTools(archive.pool, limits)
    tools.install(registry)
    transport.unit = label
    session_path = out / "sessions" / f"{label}.jsonl"
    with Session(
        session_path,
        session_id=visibility.cp.checkpoint_id,
        metadata={
            "scope": "RETROSPECTIVE_FULL_COURSE",
            "policy_version": visibility.policy_version,
            "source_deidentification": "FHIR_SOURCE_IMPORT_BEFORE_EPISODE_DISCOVERY",
        },
        resume=session_path.is_file(),
    ) as session:
        agent = Agent(
            session=session,
            tools=registry,
            transport=transport,
            meter=transport.meter,
            budget=Budget(
                max_requests=limits.case_request_cap, max_total_tokens=limits.case_token_cap,
                max_steps_per_turn=profile.max_steps_per_turn,
                max_turns=profile.max_turns_per_agent,
            ),
            system_prompt=SYSTEM_PROMPT,
            compaction=None,
        )
        base_messages = session.derive_messages()
        schemas = registry.schemas()

        def fits(payload):
            wire = transport.wire_messages(
                [*base_messages, {"role": "user", "content": canonical(payload)}], schemas)
            return transport.meter.measure(wire) <= profile.request_input_tokens

        if repair_from is None:
            payload = model_input(
                archive, visibility, tools, fits, focus, review_options, prior_review,
                review_feedback=review_feedback, review_sources=review_sources,
            )
            review_tasks = payload.get("review_tasks", {})
            required = set(review_tasks.get("narrative_selection_sources", ())) | set(
                review_tasks.get("report_anchor_selection_sources", ())
            )
            paged = [row for row in payload["sources"] if row["source_handle"] in required or focus]
            source_coverage = payload["source_coverage"]
        else:
            payload = {"task": "repair", "review_feedback": review_feedback}
            paged = repair_from["required_pages"]
            source_coverage = repair_from["source_coverage"]
        result = agent.act(canonical(payload))
        assertions = _final_assertions(result)

    effective_reads = [*prior_explicit_reads, *tools.coverage]
    receipt = {
        "source_coverage": source_coverage,
        "required_pages": [
            {key: row[key] for key in ("source_handle", "total_characters", "body_delivery")}
            for row in paged if row["body_delivery"] == "PAGED_FOR_CONTEXT"
        ],
        "explicit_reads": tools.coverage,
        "prior_explicit_reads": list(prior_explicit_reads),
        "effective_explicit_reads": effective_reads,
        "input_sha256": digest(payload),
        "stop": result.stop,
        **({"final_explanatory_note_present": True, "final_explanatory_note": result.final["note"]}
           if assertions is not None and "note" in result.final else {}),
    }
    if assertions is None:
        if result.ok or result.stop == STOP_FORMAT_FAILED:
            raise VisibilityLocalValidationError(
                [{"operation": "FINAL", "reason": "INVALID_VISIBILITY_FINAL_ASSERTIONS"}], [], receipt,
            )
        raise ValueError("VISIBILITY_AGENT_INCOMPLETE_FINAL:" + result.stop)

    missing = unread_required_sources({"sources": receipt["required_pages"]}, effective_reads)
    if missing:
        raise VisibilityLocalValidationError(
            [
                {
                    "operation": "READ_SOURCE",
                    "source_handle": handle,
                    "reason": "VISIBILITY_REQUIRED_SOURCE_PAGES_UNREAD",
                }
                for handle in missing
            ],
            assertions,
            {**receipt, "missing_required_sources": missing},
        )
    return assertions, receipt


def assertion_handle(visibility, row):
    if not isinstance(row, dict):
        return None
    evidence = row.get("evidence")
    if isinstance(evidence, str):
        evidence = visibility.pool.evidence_refs.get(evidence, {"source_handle": evidence})
    if isinstance(evidence, dict):
        return evidence.get("source_handle")
    return row.get("source_handle")


def issue_handles(visibility, issues):
    return {
        handle for issue in issues
        if isinstance(handle := assertion_handle(visibility, issue), str)
        and handle in visibility.pool.sources
    }


def mask_scope(visibility, ref):
    """Identify the exact mask independently of the model's repair wording."""
    try:
        target = visibility.pool.resolve(ref)
    except (TypeError, ValueError):
        return None
    anchor = target.anchor
    interval = (anchor.start, anchor.end) if anchor else None
    return visibility.pool.duplicate_keys[target.handle], interval


def effective_masks(visibility, state):
    masks = set()
    for entry in state["unavailable"]:
        if entry["reason"] == "AGENT_ASSERTION" and (anchor := entry.get("anchor")):
            masks.add((visibility.pool.duplicate_keys[entry["source_handle"]], (anchor["start"], anchor["end"])))
    for entry in state["memory_projection"]["withheld"]:
        if entry["reason"] == "SOURCE_OR_COPY_RESTRICTED":
            masks.update((visibility.pool.duplicate_keys[h], None) for h in entry["source_handles"])
    # Source-selection releases and exact masks both appear in the state audit.
    # Match only masks actually absent from the released source projection.
    released = defaultdict(list)
    for spans in state["memory_projection"]["provenance"].values():
        for span in spans:
            released[visibility.pool.duplicate_keys[span["source_handle"]]].append((span["start"], span["end"]))
    return {
        (group, interval) for group, interval in masks
        if not any(interval is None or start < interval[1] and interval[0] < end
                   for start, end in released[group])
    }


def selection_validation_issues(state):
    """Return rejected spans and their actual binding issues."""
    issues = [
        {**row, "operation": "SELECT_SOURCE"} for row in state.get("source_selection_issues", [])
        if row["reason"] != "PARTIAL_SOURCE_SELECTION"
    ]
    for receipt in state.get("assertions", []):
        raw = receipt.get("normalized_assertion", receipt.get("assertion"))
        assertion = raw if isinstance(raw, dict) else {}
        evidence = assertion.get("evidence")
        operation = assertion.get("operation")
        if isinstance(evidence, dict) and evidence.get("operation") == UNAVAILABLE:
            # Even an invalid nested assertion can state an explicit restriction.
            operation = UNAVAILABLE
            evidence = {key: evidence[key] for key in ("source_handle", "quote", "occurrence") if key in evidence}
        context = {
            "operation": operation,
            "source_handle": assertion.get("source_handle"),
            "evidence": evidence,
            "assertion_index": receipt["assertion_index"],
        }
        if receipt.get("application") in {"REJECTED", "CONFLICT"} and context["operation"] != "SELECT_SOURCE":
            issues.append({**context, "reason": receipt.get("reason")})
        elif receipt.get("application") in {"REJECTED", "CONFLICT"} and assertion.get("withhold"):
            # Each attempted mask is owed separately, including masks on a rejected selection.
            handle = assertion.get("source_handle")
            masks = assertion["withhold"] if isinstance(assertion["withhold"], list) else [None]
            for item in masks:
                citation = {"source_handle": handle}
                if isinstance(item, dict):
                    citation.update({key: item[key] for key in ("quote", "occurrence") if key in item})
                issues.append({**context, "evidence": citation, "operation": UNAVAILABLE,
                               "reason": receipt.get("reason")})
        for excerpt in receipt.get("excerpt_receipts", []):
            if excerpt.get("application") == "REJECTED":
                issues.append({**context, "excerpt": excerpt.get("excerpt"), "reason": excerpt["reason"]})
    return issues


def merge_repair(visibility, state, proposed, issues):
    """Revalidate a patch while preserving successful siblings."""
    copies = visibility.pool.duplicate_keys
    failed = {}
    owed_masks = set()
    for issue in issues:
        for handle in issue_handles(visibility, [issue]):
            failed.setdefault(copies[handle], []).append(issue["operation"])
        if issue["operation"] == UNAVAILABLE and (target := mask_scope(visibility, issue.get("evidence"))):
            owed_masks.add(target)
    rebuild_final = not state["assertions"] and any(issue["operation"] == "FINAL" for issue in issues)
    accepted = [
        receipt["assertion"] for receipt in state["assertions"]
        if receipt["application"] in {
            "APPLIED", "CONFIRMED", "SUPPORTED_BY_VISIBLE_WITNESS", "UNRESOLVED", "PARTIAL",
        }
    ]
    permitted, out_of_scope = [], []
    for row in proposed:
        if row in accepted:
            continue
        handle = assertion_handle(visibility, row)
        operations = failed.get(copies.get(handle), ()) if isinstance(handle, str) else ()
        operation = row.get("operation") if isinstance(row, dict) else None
        if rebuild_final or "READ_SOURCE" in operations or (
            operation in operations and (
                operation != UNAVAILABLE or mask_scope(visibility, row.get("evidence")) in owed_masks
            )
        ):
            permitted.append(row)
        else:
            out_of_scope.append({
                "operation": "REPAIR", "source_handle": handle, "reason": "REPAIR_OUTSIDE_FAILED_ASSERTION_SCOPE",
            })

    merged, rejected = visibility.merge_source_selection_repair(state["assertions"], permitted)
    for row in accepted:
        if isinstance(row, dict) and row.get("operation") != "SELECT_SOURCE" and row not in merged:
            merged.append(row)
    return merged, [*out_of_scope, *({"operation": "SELECT_SOURCE", **row} for row in rejected)]


def run_case(
    archive,
    selected,
    out,
    *,
    transport=None,
    limits=None,
    focus=None,
    review_options=None,
    observation_scope=None,
    predecessor_state=None,
    review_feedback=None,
    review_sources=(),
):
    research = out / "research"
    save_json(
        research / "source-inventory.json", archive.pool.inventory(), immutable=True
    )
    summary, material = {}, {}
    if transport is None:
        review_mode = "DEFAULT_ONLY"
    else:
        review_mode = (
            "FOCUS_QUOTES" if review_options else "FOCUS" if focus else "AUTONOMOUS"
        )
    eligible = []
    semantic = getattr(archive, "semantic_candidates", None)
    if observation_scope and review_mode == "AUTONOMOUS":
        _, eligible = episode_candidates(
            observation_scope, archive.checkpoints, archive.candidate_statuses,
            semantic=semantic,
        )
        eligible = [label for label in eligible if label in selected]
    if predecessor_state is not None and (len(selected) != 1 or selected != eligible):
        raise ValueError("FIXED_PREDECESSOR_REQUIRES_ONE_ELIGIBLE_CHECKPOINT")
    if review_sources and (not review_feedback or transport is None or len(selected) != 1 or selected != eligible):
        raise ValueError("TARGETED_NARRATIVE_REVIEW_REQUIRES_ONE_ELIGIBLE_CHECKPOINT")
    previous_state = predecessor_state
    prior_by_label = {}
    remaining = [label for label in selected if label not in eligible]
    if semantic is not None:
        remaining = [label for label in remaining if not observation_scope or review_mode != "AUTONOMOUS"]
    for label in [*eligible, *remaining]:
        if semantic is not None:
            parent = visibility_predecessor(semantic, label, prior_by_label)
            previous_state = prior_by_label.get(parent, predecessor_state)
        visibility = CheckpointVisibility(archive.checkpoints[label], archive.pool)
        state, memory = visibility.materialize([])
        prior_review = (
            prior_narrative_excerpts(visibility, previous_state, state)
            if previous_state is not None and label in eligible else []
        )
        required_selections = (
            narrative_selection_handles(archive, visibility, review_sources) + visibility.report_anchor_selection_handles()
            if review_mode == "AUTONOMOUS" else ()
        )
        supplemental = [row["source_handle"] for row in prior_review]

        def materialize(assertions, *, held=(), held_ranges=()):
            return visibility.materialize(
                assertions,
                allowed_target_refs=review_options,
                required_selection_handles=required_selections,
                supplemental_selection_handles=supplemental,
                previous_state=previous_state if label in eligible else None,
                held_handles=held,
                held_ranges=held_ranges,
            )

        save_json(research / label / "default-state.json", state, immutable=True)
        save_json(research / label / "default-memory.json", memory, immutable=True)
        agent_receipt = {"status": "DEFAULT_ONLY"}

        if transport is not None and visibility.cp.boundary is None:
            agent_receipt = {"status": "HELD_UNKNOWN_BOUNDARY"}

        elif transport is not None:
            print(label, "Boyu visibility", flush=True)
            initial_issues = []
            assertions = []
            run_receipt = None
            try:
                assertions, run_receipt = run_agent(
                    archive, visibility, transport, out, limits, focus, review_options, prior_review,
                    **({"review_feedback": review_feedback} if review_feedback else {}),
                    **({"review_sources": review_sources} if review_sources else {}),
                )
            except VisibilityLocalValidationError as exc:
                assertions, run_receipt, initial_issues = exc.assertions, exc.receipt, exc.issues
            except (RuntimeError, ValueError) as exc:
                agent_receipt = {
                    "status": "FAILED_REVIEW_CANDIDATES_HELD" if required_selections else "FAILED_DEFAULTS_RETAINED",
                    "error_type": type(exc).__name__,
                    "traceback": traceback.format_exc(),
                }
            held = issue_handles(visibility, initial_issues)
            original = assertions
            state, memory = materialize(assertions, held=held)
            if run_receipt is not None:
                save_json(research / label / "agent-assertions-01.json", {
                    "assertions": original, "receipt": run_receipt,
                }, immutable=True)
                local_issues = [*initial_issues, *selection_validation_issues(state)]
                remaining_issues = local_issues
                if local_issues:
                    feedback = (
                        "只修复下列条目。按原文重新绑定范围及依据。重复逐字引文填写 occurrence，按正文顺序从 1 起。"
                        "有效区段由程序保留。无法确认的释放可撤回。完成后提交涉及的 final.assertions。\n"
                        + json.dumps(local_issues, ensure_ascii=False, indent=2)
                    )
                    repair_record = {
                        "feedback": feedback,
                        "initial_validation": local_issues,
                        "initial_assertions_sha256": digest(original),
                    }
                    try:
                        repaired, repair_receipt = run_agent(
                            archive, visibility, transport, out, limits, focus, review_options, prior_review,
                            review_feedback=feedback,
                            prior_explicit_reads=run_receipt.get(
                                "effective_explicit_reads", run_receipt.get("explicit_reads", []),
                            ),
                            repair_from={**run_receipt, "required_pages": run_receipt.get("required_pages", [])},
                        )
                        repair_issues = []
                    except VisibilityLocalValidationError as exc:
                        repaired, repair_receipt, repair_issues = exc.assertions, exc.receipt, exc.issues
                    except (RuntimeError, ValueError) as exc:
                        repaired, repair_receipt, repair_issues = [], None, local_issues
                        repair_record.update(error_type=type(exc).__name__, error=str(exc))

                    if repair_receipt is not None:
                        save_json(research / label / "agent-assertions-02.json", {
                            "assertions": repaired, "receipt": repair_receipt,
                        }, immutable=True)
                        held = issue_handles(visibility, repair_issues)
                        applied, rejected_edits = merge_repair(visibility, state, repaired, local_issues)
                        state, memory = materialize(applied, held=held)
                        run_receipt = repair_receipt
                        remaining_issues = [*repair_issues, *rejected_edits, *selection_validation_issues(state)]
                        masks = effective_masks(visibility, state)
                        for issue in local_issues:
                            if (issue["operation"] == UNAVAILABLE and issue not in remaining_issues
                                    and mask_scope(visibility, issue.get("evidence")) not in masks):
                                remaining_issues.append(issue)
                        repair_record.update(
                            response_receipt=repair_receipt, repaired_assertions_sha256=digest(repaired),
                            applied_assertions_sha256=digest(applied),
                        )
                    repair_record.update(
                        status=("REPAIR_FAILED" if repair_receipt is None
                                else "ISSUES_REMAIN" if remaining_issues else "REPAIRED"),
                        remaining_issues=remaining_issues,
                    )
                    save_json(research / label / "automatic-repair.json", repair_record, immutable=True)

                # An unbound negative cannot be replaced by the default projection.
                unsafe_mask = any(
                    issue["operation"] == UNAVAILABLE and not issue_handles(visibility, [issue])
                    for issue in remaining_issues
                )
                unresolved_scope, unresolved_ranges = set(), set()
                for issue in remaining_issues:
                    if issue["operation"] != UNAVAILABLE:
                        continue
                    try:
                        target = visibility.pool.resolve(issue.get("evidence"))
                    except (TypeError, ValueError):
                        unresolved_scope.update(issue_handles(visibility, [issue]))
                    else:
                        if target.anchor is None:
                            unresolved_scope.add(target.handle)
                        else:
                            unresolved_ranges.add(target)
                if unresolved_scope or unresolved_ranges:
                    state, memory = materialize(
                        [r["assertion"] for r in state["assertions"]],
                        held=held | unresolved_scope, held_ranges=unresolved_ranges,
                    )
                invalid_final = any(issue["operation"] == "FINAL" for issue in remaining_issues)
                agent_receipt = {
                    "status": (
                        "UNSAFE_VISIBILITY_RESULT" if unsafe_mask or invalid_final
                        else "COMPLETED_WITH_SELECTION_ISSUES" if remaining_issues else "COMPLETED"
                    ),
                    **run_receipt,
                }

        state["agent"] = {
            "review_mode": review_mode,
            **agent_receipt,
        }
        if previous_state is not None and label in eligible:
            state["agent"]["predecessor_checkpoint_id"] = previous_state["checkpoint_id"]
        if (
            label in eligible and memory["status"] == "PROVISIONAL_MATERIAL"
            and agent_receipt["status"] not in INCOMPLETE_VISIBILITY_REVIEWS
        ):
            previous_state = state
            prior_by_label[label] = state
        save_json(research / label / "evidence-state.json", state, immutable=True)
        material[label] = memory
        if memory["status"] == "HELD" or agent_receipt["status"] in INCOMPLETE_VISIBILITY_REVIEWS:
            save_json(research / label / "held-memory.json", memory, immutable=True)
        else:
            save_json(out / "memory" / f"{label}.json", memory, immutable=True)
        summary[label] = {
            "agent": agent_receipt["status"],
            "checkpoint_id": visibility.cp.checkpoint_id,
            "v6_validation": archive.candidate_statuses[label],
            "memory_status": memory["status"],
            "counts": {
                status: len(state[status])
                for status in ("available", "unavailable", "unresolved")
            },
            "assertions": dict(
                Counter(row["application"] for row in state["assertions"])
            ),
            "memory_evidence_records": len(memory["evidence"]),
            "memory_excerpts": sum(
                len(entry["excerpts"]) for entry in memory["evidence"]
            ),
            "source_selection_issues": len(
                state.get("source_selection_issues", [])
            ),
        }
        save_json(research / "progress.json", summary)
        print(
            label,
            summary[label]["agent"],
            summary[label]["counts"],
            summary[label]["assertions"],
            flush=True,
        )
    if observation_scope and (semantic is None or review_mode == "AUTONOMOUS"):
        episode = materialize_episode(
            observation_scope,
            archive.checkpoints,
            archive.candidate_statuses,
            material,
            {label: row["agent"] for label, row in summary.items()},
            semantic=semantic,
        )
        save_json(research / "episode.json", episode, immutable=True)
    return summary


def load_predecessor(run, label, current, archive, scope):
    """Load a recorded precursor for a paired, single-checkpoint Visibility run."""
    semantic = archive.semantic_candidates
    _, order = episode_candidates(scope, archive.checkpoints, archive.candidate_statuses, semantic=semantic)
    expected = semantic[current]["predecessor_cp"] if semantic is not None else (
        order[order.index(current) - 1] if current in order[1:] else None
    )
    if current not in order or label != expected:
        raise ValueError("FIXED_PREDECESSOR_RELATION_MISMATCH")

    paths = {
        "manifest": run / "run-manifest.json",
        "state": run / "research" / label / "evidence-state.json",
        "memory": run / "memory" / f"{label}.json",
    }
    raw = {key: path.read_bytes() for key, path in paths.items()}
    manifest, state, memory = (json.loads(raw[key]) for key in paths)
    if (
        manifest["archive_file_sha256"] != archive.hashes
        or manifest["patient_alias"] != archive.alias
        or manifest["observation_scope"] != scope.declaration()
        or label not in manifest["checkpoints"]
        or state["checkpoint_label"] != label
        or state["checkpoint_id"] != archive.checkpoints[label].checkpoint_id
        or state["memory_content_sha256"] != digest(memory)
        or memory["checkpoint_id"] != state["checkpoint_id"]
        or memory["policy_version"] != state["policy_version"]
        or (semantic is None and not memory["evidence"])
        or memory["status"] != "PROVISIONAL_MATERIAL"
        or state["agent"]["status"] in INCOMPLETE_VISIBILITY_REVIEWS
    ):
        raise ValueError("FIXED_PREDECESSOR_RECEIPT_MISMATCH")
    entries = {entry["version"]: entry for entry in memory["evidence"]}
    provenance = state["memory_projection"]["provenance"]
    if entries.keys() != provenance.keys():
        raise ValueError("FIXED_PREDECESSOR_PROVENANCE_MISMATCH")
    for version, spans in provenance.items():
        excerpts = entries[version]["excerpts"]
        for span in spans:
            source = archive.pool.sources[span["source_handle"]]
            start, end, index = (span[key] for key in ("start", "end", "excerpt"))
            if (
                not source.authorized
                or (span["source_id"], span["source_version"]) != (source.source_id, source.source_version)
                or not 0 <= start < end <= len(source.text)
                or not 0 <= index < len(excerpts)
                or source.text[start:end] != excerpts[index]["text"]
            ):
                raise ValueError("FIXED_PREDECESSOR_EXCERPT_MISMATCH")
    return state, {
        "run": str(run), "checkpoint": label,
        "sha256": {key: hashlib.sha256(content).hexdigest() for key, content in raw.items()},
    }


def main(argv=None, *, fixed_predecessor=None, review_feedback=None, review_sources=()):
    parser = argparse.ArgumentParser(description=__doc__)
    add_development_options(parser)
    parser.add_argument(
        "--archive",
        required=True,
        type=Path,
        help="Read-only completed case Construction directory",
    )
    parser.add_argument(
        "--checkpoint",
        action="append",
        help="CP01 etc. Repeatable. Default: every archived CP.",
    )
    parser.add_argument(
        "--output", type=Path, default=ROOT / "private/evidence-visibility-v03"
    )
    parser.add_argument(
        "--observation-scope",
        type=Path,
        help="Predeclared JSON with observation_id, start and end for Episode materialization",
    )
    parser.add_argument(
        "--execute",
        action="store_true",
        help="Send retrospective authorized material to Boyu",
    )
    parser.add_argument(
        "--focus", help="Optional clinical review question for a single selected CP"
    )
    parser.add_argument(
        "--focus-quotes",
        type=Path,
        help="JSON array of citations to bind as targets for a scoped review",
    )
    args = parser.parse_args(argv)
    observation_scope = None
    if args.observation_scope:
        try:
            observation_scope = ObservationScope.parse(
                json.loads(args.observation_scope.read_bytes())
            )
        except (OSError, ValueError) as exc:
            parser.error(str(exc))
    archive = Archive(args.archive.expanduser().resolve(), archived_policy=POLICY_VERSION)
    selected = list(dict.fromkeys(args.checkpoint or archive.checkpoints))
    if unknown := set(selected) - archive.checkpoints.keys():
        parser.error("unknown archived CP: " + ", ".join(sorted(unknown)))
    if args.focus and (not args.execute or len(selected) != 1):
        parser.error("--focus requires --execute and one --checkpoint")
    if review_feedback is not None and (
        not isinstance(review_feedback, str) or not review_feedback.strip()
        or len(selected) != 1 or args.focus or not args.execute or observation_scope is None
    ):
        parser.error("review feedback requires one autonomous Episode checkpoint")
    if review_sources and (not review_feedback or any(not isinstance(handle, str) for handle in review_sources)):
        parser.error("targeted source review requires review feedback and authorized narrative source handles")
    predecessor_state = predecessor_receipt = None
    if fixed_predecessor is not None:
        if len(selected) != 1 or not observation_scope or not args.execute or args.focus:
            parser.error("a fixed predecessor requires one autonomous checkpoint and an observation scope")
        run, label = fixed_predecessor
        predecessor_state, predecessor_receipt = load_predecessor(
            run, label, selected[0], archive, observation_scope,
        )
    review_options = None
    if args.focus_quotes:
        if not args.focus:
            parser.error("--focus-quotes requires --focus")
        citations = json.loads(args.focus_quotes.read_bytes())
        if (
            not isinstance(citations, list)
            or not citations
            or not all(isinstance(c, dict) for c in citations)
        ):
            parser.error(
                "--focus-quotes requires a nonempty array of source_handle and quote objects"
            )
        review_options = {}
        for index, citation in enumerate(citations, start=1):
            archive.pool.resolve(citation)
            ref = f"Q{index:04}"
            if ref in archive.pool.evidence_refs or ref in archive.pool.handles:
                raise ValueError("REVIEW_QUOTE_REF_COLLISION")
            review_options[ref] = citation
            archive.pool.evidence_refs[ref] = citation
    output = args.output.expanduser().resolve()
    if output.is_relative_to(archive.path):
        parser.error("visibility outputs must be outside the immutable Construction archive")
    if output.is_relative_to(ROOT) and not output.is_relative_to(ROOT / "private"):
        parser.error(
            "real-case outputs inside the repository belong under ignored private/"
        )
    output.mkdir(mode=0o700, exist_ok=True, parents=True)
    out = Path(mkdtemp(prefix=archive.alias + "-", dir=output))
    print("Evidence visibility", out, flush=True)
    manifest = {
        "policy_version": POLICY_VERSION,
        "clinical_status": CLINICAL_STATUS,
        "patient_alias": archive.alias,
        "archive": str(archive.path),
        "archive_file_sha256": archive.hashes,
        "checkpoints": selected,
        "review_mode": (
            "FOCUS_QUOTES"
            if review_options
            else "FOCUS"
            if args.focus
            else "AUTONOMOUS"
            if args.execute
            else "DEFAULT_ONLY"
        ),
        "observation_scope": observation_scope.declaration()
        if observation_scope
        else None,
        "formal_historical_replay": False,
        "independent_clinical_review": False,
        "normalization_used": False,
        "episode_relations_inferred": False,
        "implementation_sha256": {
            file.name: hashlib.sha256(file.read_bytes()).hexdigest()
            for file in (
                Path(__file__),
                Path(__file__).with_name("binding.py"),
                Path(__file__).with_name("evidence_visibility.py"),
                Path(__file__).with_name("episode_materialization.py"),
            )
        },
    }
    if args.focus:
        manifest["review_focus"] = args.focus
    if review_feedback:
        manifest["review_feedback_sha256"] = digest(review_feedback)
    if review_sources:
        manifest["review_narrative_sources"] = list(review_sources)
    if predecessor_receipt is not None:
        manifest["fixed_predecessor"] = predecessor_receipt
    if review_options:
        manifest["review_options_sha256"] = digest(review_options)
    with ExitStack() as stack:
        transport = limits = None
        repository = None
        if args.execute:
            options = development_overrides(args)
            transport_options = development_transport_options(options)
            settings = load_boyu_settings(ROOT, default_model=DEFAULT_DEVELOPMENT_MODEL)
            model = args.model or settings.model
            repository = stack.enter_context(
                closing(
                    RunRepository(
                        out / "runs.sqlite3", ArtifactRepository(out / "artifacts")
                    )
                )
            )
            runner = stack.enter_context(asyncio.Runner())
            adapter = OpenAISDKAdapter(
                api_key=settings.api_key,
                thinking=settings.thinking,
                base_url=settings.chat_completions_url.removesuffix(
                    "/chat/completions"
                ),
                **transport_options,
            )
            stack.callback(lambda: runner.run(adapter.aclose()))
            profile = EpisodeExecutionProfile.for_development(adapter, model, **options)
            limits = profile.budget
            gateway = UnifiedModelGateway(adapter, repository=repository, max_attempts=profile.http_max_attempts)
            run_id = f"{EPISODE_DEVELOPMENT_BUDGET_ID}-visibility-{archive.alias}-{uuid4().hex}"
            config = {
                **profile.run_config(
                    wait_for_provider_after_send=getattr(adapter, "wait_for_provider_after_send", False)),
                "model": model,
                "provider_profile": gateway.provider_profile,
                "prompt_sha256": digest(SYSTEM_PROMPT),
                "visibility_input_sha256": digest(manifest),
                "run_id": run_id,
            }
            config_hash = digest(config)
            save_json(out / "run_config.json", config, immutable=True)
            manifest.update(provider="boyu", model=model, run_id=run_id, config_sha256=config_hash)
            repository.ensure_run(run_id, archive.alias, "D_evo", max_model_requests=0)
            ctx = InvocationContext(
                patient_id=archive.alias,
                purpose="D_evo",
                condition="EPISODE_CONSTRUCTION_RETROSPECTIVE",
                repetition=0,
                run_id=run_id,
                budget_id=EPISODE_DEVELOPMENT_BUDGET_ID,
                cache_namespace="pending",
            )
            ctx = ctx.model_copy(
                update={"cache_namespace": expected_cache_namespace(ctx)}
            )
            scope = [
                {
                    "source_handle": internal,
                    "patient_alias": archive.alias,
                    "body_sha256": source.text_sha256,
                    "source_version": source.source_version,
                    "deidentification_receipt_sha256": digest(archive.ingress),
                    "authorization_basis": source.authorization_basis,
                }
                for internal, source in archive.pool.binding.sources.items()
            ]
            gateway.start_source_construction(
                ctx,
                scope,
                model,
                [CONTRACT],
                config_hash,
                authorized_by=DEVELOPMENT_SCOPE,
                expires_at=None,
            )
            transport = GatewayTransport(
                gateway,
                ctx,
                scope,
                config_hash,
                model,
                out / "requests",
                contract_prefix="EPISODE12",
                request_prefix="EV02",
                execution=profile,
                runner=runner,
            )
            transport.stage = STAGE
        save_json(out / "run-manifest.json", manifest, immutable=True)
        summary = run_case(
            archive,
            selected,
            out,
            transport=transport,
            limits=limits,
            focus=args.focus,
            review_options=review_options,
            observation_scope=observation_scope,
            predecessor_state=predecessor_state,
            review_feedback=review_feedback,
            review_sources=review_sources,
        )
        save_json(
            out / "run-summary.json",
            {
                "checkpoints": summary,
                "usage": usage_totals(repository, include_cost=True) if repository else None,
                "usage_warnings": list(transport.usage_warnings.values()) if transport else [],
            },
            immutable=True,
        )
    return int(any(row["agent"] in INCOMPLETE_VISIBILITY_REVIEWS for row in summary.values()))


if __name__ == "__main__":
    raise SystemExit(main())
