"""Read a frozen V6 archive and run the isolated developmental visibility stage."""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import traceback
from collections import Counter, defaultdict
from contextlib import ExitStack, closing
from dataclasses import asdict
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
from scripts.cohort_construction.p2_checkpoint_harness.agent import Agent, Budget
from scripts.cohort_construction.p2_checkpoint_harness.session import Session
from scripts.cohort_construction.p2_checkpoint_harness.tokens import TokenMeter
from scripts.cohort_construction.p2_checkpoint_harness.tools import ToolRegistry

from .binding import BindingError, SourceBinding, assert_model_surface
from .budget import EpisodeBudget
from .evidence_visibility import (
    BODY,
    CLINICAL_STATUS,
    POLICY_VERSION,
    Checkpoint,
    CheckpointVisibility,
    VisibilityPool,
    clinical_type,
    clock_window,
    clocks_with,
    objective_spans,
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

SYSTEM_PROMPT = """你是回顾性 Evidence Visibility Agent。依据同一患者的许可原文，逐项判断当前 CP 决策前哪些患者信息已经可用。目录包含全部来源与默认时间代理。你可读完整原文，主动查找 Construction 未引用的证据。Construction 的决策问题、时间说明和引用用于定位场景，原文才是事实依据。日期表示整日范围，同日记录不能按日推断先后。使用查房等原文中的时刻线索时，分别说明它和原始 CP 粒度。

对晚发报告，先找到临床团队当时使用该发现的直接引文，再在报告里逐项选择引文明示的最短对应范围。若早期用证引文只写明某条动脉被包绕，晚发报告可以只截到对应的「与某动脉接触」，避免带入角度、尺寸、其他血管和转移判断。每条动脉单独断言。若不能从引用的早期原文指认某个细节，保持该细节未解决。报告和用证记录在同一天时比较各自时刻。影像检查后4–6小时可能已有初步发现是待医院核实的假设，时差本身不足以推定可见。

对晚写文书，查找独立的早报原始检验，逐项对照项目、数值、单位、采样和报告时钟。匹配时以早报的原始检验作 evidence，以记载相同值的晚写引文作 supported_by。已发生的管理决定并非决策前患者信息，所在原文可作审计引文。检查或送检时间不能证明结果已出。采样、检查、治疗若明确晚于决策，应可用其时钟确认 UNAVAILABLE；不要把未解决当作不可见。可确认具有代表性的同期显著异常是否进入默认池，包括未被 Construction 引用的结果。默认充分且无关键复核时，允许空断言。

如需读原文，使用 {"tool_calls":[{"name":"read_source","arguments":{"source_handle":"…"}}]} 或 list_sources / search_sources。完成时输出一个 JSON 对象 {"final":{"assertions":[...]}}。每项仅有 evidence、operation、supported_by、reason，operation 只能是 AVAILABLE 或 UNAVAILABLE。evidence 是目录内的来源句柄、已列出的 evidence_ref，或 {"source_handle":"…","quote":"一段连续原文"}。逐字引文重复时用足够长的引文，或附 1 起始的 occurrence。supported_by 是非空的同类引用数组。对于默认未判为 AVAILABLE 的证据，需要原文范围；报告尚未形成或临床文书晚写时，支持项须包含另一来源的临床使用原文或更早客观报告引文，不要只写来源句柄。reason 说明临床和时间依据。断言仅作用于这里的 CP，由程序绑定。"""


class Archive:
    def __init__(self, path):
        self.path = path
        self.hashes = {}
        self.ingress = self.read("ingress_receipt")
        self.alias = self.ingress["patient_alias"]
        self.config = self.read("run_config")
        sources = [SourceRecord.model_validate(row) for row in self.read("sources")]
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
        task_input = self.read("cp-construction-input")["input"]
        result = self.read("cp-construction-experiment")
        if (
            result["construction_version"] != "V6"
            or result["ok"] is not True
            or result["normalization_used"] is not False
            or result["input_sha256"] != digest(task_input)
        ):
            raise ValueError("ARCHIVE_NOT_COMPLETED_CP_CONSTRUCTION_V6")
        evidence = {}
        for event in task_input["input"]["clinical_events"]:
            for row in event["evidence"]:
                ref = row["evidence_ref"]
                citation = {
                    key: row[key]
                    for key in ("source_handle", "quote", "occurrence")
                    if key in row
                }
                if ref in evidence and evidence[ref] != citation:
                    raise ValueError("ARCHIVE_EVIDENCE_REF_AMBIGUOUS")
                evidence[ref] = citation
        self.pool = VisibilityPool(binding, handles, evidence)
        validated = self.read("cp-construction-validation")
        validation_by_index = {}
        for status, rows in validated.items():
            for row in rows:
                index = row["item_index"]
                if index in validation_by_index:
                    raise ValueError("ARCHIVE_CP_INDEX_AMBIGUOUS")
                validation_by_index[index] = status
        items = result["final"]["items"]
        if set(validation_by_index) != set(range(len(items))):
            raise ValueError("ARCHIVE_CP_VALIDATION_COVERAGE_MISMATCH")
        self.checkpoints = {}
        self.anchor_context = {}
        self.candidate_statuses = {}
        for index, row in enumerate(items):
            label = f"CP{index + 1:02d}"
            self.candidate_statuses[label] = validation_by_index[index]
            self.checkpoints[label], self.anchor_context[label] = self.checkpoint(
                label, index, row
            )

    def read(self, name):
        raw = (self.path / f"{name}.json").read_bytes()
        self.hashes[f"{name}.json"] = hashlib.sha256(raw).hexdigest()
        return json.loads(raw)

    def checkpoint(self, label, index, row):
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
                body = clocks_with(self.pool.clocks[target.handle], BODY)
                if body:
                    trigger_records[target.handle] = body
                    trigger_spans[target.handle].append(target.anchor)
        # V6 may serialize a minute-level document clock with trailing ':00'.
        if boundary and boundary.precision == "SECOND":
            for clocks in trigger_records.values():
                if any(
                    c.window.start == boundary.start and c.window.precision == "MINUTE"
                    for c in clocks
                ):
                    boundary = clock_window(boundary_raw, "MINUTE")
                    break
        checkpoint_id = identity(
            "visibility-cp",
            self.alias,
            self.hashes["cp-construction-experiment.json"],
            index,
        )
        return Checkpoint(
            label,
            checkpoint_id,
            boundary_raw,
            boundary,
            row.get("decision_question"),
            row.get("time_basis"),
            trigger_records,
            dict(trigger_spans),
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


def model_input(archive, state, tools, input_limit, focus=None, review_options=None):
    cp = state.cp
    rows = [
        {
            **tools.metadata(source, handle),
            "default": state.defaults[handle].status,
            "text": source.text,
        }
        for handle, source in archive.pool.sources.items()
        if source.authorized
    ]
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
    }
    if focus:
        payload["review_focus"] = focus
    if review_options:
        payload["review_options"] = [
            {"evidence": ref, **citation} for ref, citation in review_options.items()
        ]
        payload["review_instruction"] = (
            "本次仅复核 review_options 中已逐字绑定的范围。evidence 字段必须是该表的句柄字符串，"
            "不能重抄或扩大引文。支持项仍可查整个来源池。证据不足以判定时跳过该项。"
        )
    for row in rows:
        if row["source_handle"] in refs:
            row["existing_evidence_refs"] = refs[row["source_handle"]]
    coverage = "ALL_SOURCE_BODIES_INLINE"
    anchor_handles = {row["source_handle"] for row in archive.anchor_context[cp.label]}
    if review_options:
        anchor_handles.update(row["source_handle"] for row in review_options.values())
        for row in rows:
            if row["source_handle"] not in anchor_handles:
                row.pop("text")
        coverage = "SCOPED_BODIES_AND_COMPLETE_DIRECTORY"
    meter = TokenMeter()
    if meter.measure_text(canonical(payload)) > input_limit:
        coverage = "COMPLETE_DIRECTORY_NARRATIVE_AND_REPORT_BODIES_LAB_RESULT_EXCERPTS"
        for row in rows:
            source = archive.pool.sources[row["source_handle"]]
            if clinical_type(source) == "检验":
                row.pop("text", None)
                row["lab_result_excerpt"] = {
                    name: source.text[start:end]
                    for name, start, end in objective_spans(source)
                    if name in {"检验结果值", "检验结果单位", "结果正常标志"}
                }
    if meter.measure_text(canonical(payload)) > input_limit:
        # Complete directory remains visible. The existing read tools supply
        # bodies on demand; no document is dropped to meet request capacity.
        coverage = "COMPLETE_DIRECTORY_WITH_PAGED_BODIES"
        for row in rows:
            if row["source_handle"] not in anchor_handles:
                row.pop("text", None)
    payload["source_coverage"] = coverage
    assert_model_surface(payload)
    return payload


def run_agent(
    archive, visibility, transport, out, limits, focus=None, review_options=None
):
    label = visibility.cp.label
    registry = ToolRegistry()
    tools = VisibilitySourceTools(archive.pool, limits)
    tools.install(registry)
    prompt_tokens = TokenMeter().measure_text(
        SYSTEM_PROMPT + canonical(registry.schemas())
    )
    payload = model_input(
        archive,
        visibility,
        tools,
        limits.request_input_tokens - prompt_tokens - 12,
        focus,
        review_options,
    )
    transport.unit = label
    with Session(
        out / "sessions" / f"{label}.jsonl",
        session_id=visibility.cp.checkpoint_id,
        metadata={
            "scope": "RETROSPECTIVE_FULL_COURSE",
            "policy_version": POLICY_VERSION,
        },
    ) as session:
        agent = Agent(
            session=session,
            tools=registry,
            transport=transport,
            meter=transport.meter,
            budget=Budget(
                max_requests=None, max_total_tokens=None, max_steps_per_turn=None
            ),
            system_prompt=SYSTEM_PROMPT,
            compaction=None,
        )
        result = agent.act(canonical(payload))
        if result.ok and (
            set(result.final) != {"assertions"}
            or not isinstance(result.final["assertions"], list)
        ):
            result = agent.act(
                '请完成当前 CP，返回 {"final":{"assertions":[...]}}。逐项输出；没有可支持的断言时返回空数组。'
            )
    if (
        not result.ok
        or set(result.final) != {"assertions"}
        or not isinstance(result.final["assertions"], list)
    ):
        raise ValueError("VISIBILITY_AGENT_INCOMPLETE_FINAL:" + result.stop)
    return result.final["assertions"], {
        "source_coverage": payload["source_coverage"],
        "explicit_reads": tools.coverage,
        "input_sha256": digest(payload),
        "stop": result.stop,
    }


def run_case(
    archive,
    selected,
    out,
    *,
    transport=None,
    limits=None,
    focus=None,
    review_options=None,
):
    research = out / "research"
    save_json(
        research / "source-inventory.json", archive.pool.inventory(), immutable=True
    )
    summary = {}
    for label in selected:
        visibility = CheckpointVisibility(archive.checkpoints[label], archive.pool)
        state, memory = visibility.materialize([])
        save_json(research / label / "default-state.json", state, immutable=True)
        agent_receipt = {"status": "DEFAULT_ONLY"}
        if transport is not None:
            print(label, "Boyu visibility", flush=True)
            try:
                assertions, run_receipt = run_agent(
                    archive, visibility, transport, out, limits, focus, review_options
                )
            except (RuntimeError, ValueError) as exc:
                agent_receipt = {
                    "status": "FAILED_DEFAULTS_RETAINED",
                    "error_type": type(exc).__name__,
                    "traceback": traceback.format_exc(),
                }
            else:
                state, memory = visibility.materialize(
                    assertions, allowed_target_refs=review_options
                )
                agent_receipt = {"status": "COMPLETED", **run_receipt}
        state["agent"] = agent_receipt
        save_json(research / label / "evidence-state.json", state, immutable=True)
        save_json(out / "memory" / f"{label}.json", memory, immutable=True)
        summary[label] = {
            "agent": agent_receipt["status"],
            "checkpoint_id": visibility.cp.checkpoint_id,
            "v6_validation": archive.candidate_statuses[label],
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
        }
        save_json(research / "progress.json", summary)
        print(
            label,
            summary[label]["agent"],
            summary[label]["counts"],
            summary[label]["assertions"],
            flush=True,
        )
    return summary


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--archive",
        required=True,
        type=Path,
        help="Read-only completed V6 case directory",
    )
    parser.add_argument(
        "--checkpoint",
        action="append",
        help="CP01 etc. Repeatable. Default: every archived CP.",
    )
    parser.add_argument(
        "--output", type=Path, default=ROOT / "private/evidence-visibility-v01"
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
    archive = Archive(args.archive.expanduser().resolve())
    selected = list(dict.fromkeys(args.checkpoint or archive.checkpoints))
    if unknown := set(selected) - archive.checkpoints.keys():
        parser.error("unknown archived CP: " + ", ".join(sorted(unknown)))
    if args.focus and (not args.execute or len(selected) != 1):
        parser.error("--focus requires --execute and one --checkpoint")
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
        parser.error("visibility outputs must be outside the immutable V6 archive")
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
        "formal_historical_replay": False,
        "independent_clinical_review": False,
        "normalization_used": False,
        "episode_relations_inferred": False,
        "implementation_sha256": {
            file.name: hashlib.sha256(file.read_bytes()).hexdigest()
            for file in (
                Path(__file__),
                Path(__file__).with_name("evidence_visibility.py"),
            )
        },
    }
    if args.focus:
        manifest["review_focus"] = args.focus
    if review_options:
        manifest["review_options_sha256"] = digest(review_options)
    with ExitStack() as stack:
        transport = limits = None
        repository = None
        if args.execute:
            settings = load_boyu_settings(ROOT)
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
            )
            stack.callback(lambda: runner.run(adapter.aclose()))
            gateway = UnifiedModelGateway(
                adapter, repository=repository, max_attempts=4
            )
            same_route = (
                archive.config["model"] == settings.model
                and archive.config["provider_profile"] == gateway.provider_profile
            )
            archived_budget = archive.config["budget"] if same_route else {}
            limits = EpisodeBudget.for_development(
                **{
                    key: archived_budget[key]
                    for key in (
                        "effective_request_tokens",
                        "max_output_tokens",
                        "headroom_tokens",
                    )
                    if key in archived_budget
                }
            )
            timeout = archive.config.get("timeout_seconds", 240.0)
            run_id = f"{EPISODE_DEVELOPMENT_BUDGET_ID}-visibility-{archive.alias}-{uuid4().hex}"
            manifest.update(
                {
                    "provider": "boyu",
                    "model": settings.model,
                    "provider_profile": gateway.provider_profile,
                    "run_id": run_id,
                    "request_capacity": asdict(limits),
                    "timeout_seconds": timeout,
                    "prompt_sha256": digest(SYSTEM_PROMPT),
                    "retry_attempts": gateway.max_attempts,
                }
            )
            config_hash = digest(manifest)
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
                settings.model,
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
                settings.model,
                out / "requests",
                contract_prefix="EPISODE12",
                request_prefix="EV01",
                limits=limits,
                development=True,
                timeout_seconds=timeout,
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
        )
        save_json(
            out / "run-summary.json",
            {
                "checkpoints": summary,
                "usage": usage_totals(repository) if repository else None,
            },
            immutable=True,
        )
    return int(
        any(row["agent"] == "FAILED_DEFAULTS_RETAINED" for row in summary.values())
    )


if __name__ == "__main__":
    raise SystemExit(main())
