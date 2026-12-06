"""Reconstruct CP visibility from V6 and materialize a declared observation window."""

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
from .episode_materialization import ObservationScope, materialize_episode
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

SYSTEM_PROMPT = """你是回顾性 Evidence Visibility Agent。你的任务是核对当前临床决策之前患者的哪些原文已经可见。使用同一患者的全来源目录、完整原文、默认可见性和记录时钟。临床决策问题及 Construction 的引文用于定位。决策上界若只有日期，仍保留日期精度；查房或手术时刻可作为独立时钟依据。无需逐条重复默认判断。优先报告有临床影响的遗漏、时间冲突和需要局部放行或遮蔽的文本。

临床病史、症状、查体、实际既往治疗或管理承诺、耐受性、意愿与障碍可用时应保留原文。已经发生的既往行动可以成为当前事实。当前目标决策实际采取了哪项管理及其后果必须遮蔽，注意不同文书可能重复同一决定。指出已默认纳入的混合记录中需要遮蔽的原文。晚写或混合文书优先用独立的较早原文支持。若当前已绑定的临床决策引文在同一原文范围内明确先写给定的病史、发现或患者意愿，随后写出当前采取的管理，可同时提交两条断言：将最小的前置临床原文标为 AVAILABLE，将同一引文内后续的当前管理答案精确标为 UNAVAILABLE，两条都引用该原文范围作为支持。仅靠字面位置无法证明时间，需说明临床先后。整份当前文书或事后结果保留遮蔽。请勿给出 E/B/U、患者总结、管理建议或决策结论。

对尚未报告的检验、影像、病理，提前可见性需要找到决策前或在本次决策中明确使用检查发现的临床原文。先核对该原文是否指向同一次检查或采样，考虑不同日期、模态、部位、已有旧检查和泛化临床描述，允许未定。再比较原文中实际使用的细节。只从晚发报告选一个可与临床原文对应的最短连续片段，保留必要的阴性或不确定措辞。不得把一个发现扩大为同一句中的其他部位、角度、尺寸、结果或术式。晚发客观结果的 AVAILABLE 项另提供 shared_finding，填写两处逐字相同的具体对象名称，例如某条命名血管。两处完整表述可以不同：临床记录的明确病灶包绕可以支持报告中对同一命名血管的接触，前提是有充分临床依据识别同一次检查。在 reason 写明检查匹配及替代解释。若只有大类发现或时间接近，保持未解决并跳过该断言。检查后4–6小时可能有初步发现是待医院核实的假设，时差本身不足以推定可见。

对晚写检验回顾，逐项核对早报原始检验的项目、数值、单位、采样和报告时钟，用早报原始检验作 evidence、晚写原文作 supported_by。检查或送检的时间不能证明结果已出。晚于决策的实际采样、检查、治疗及其结果阻断放行。检查默认池中未被 Construction 引用的关键证据。对时序判断正确却需语义复核的代表性证据可确认默认，必要时使用空断言数组。

需读原文时使用 {"tool_calls":[{"name":"read_source","arguments":{"source_handle":"…"}}]} 或 list_sources / search_sources。完成时返回 {"final":{"assertions":[...]}}。每项使用 evidence、operation、supported_by、reason，晚发客观结果提前可见时另给 shared_finding。operation 只能是 AVAILABLE 或 UNAVAILABLE。evidence 是一个引用，supported_by 是引用数组。每个引用可以是来源句柄、已有 evidence_ref，或 {"source_handle":"…","quote":"一段连续原文"}。重复引文附 1 起始的 occurrence。反转默认判断使用非空支持引文，提前放行一律绑定精确原文范围和另一来源的逐字引文。报告晚发且临床用证未定时省略该项，只有证据支持当时不可见时提交 UNAVAILABLE。当前 CP 身份由运行时绑定。"""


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
                trigger_spans[target.handle].append(target.anchor)
                body = clocks_with(self.pool.clocks[target.handle], BODY)
                if body:
                    trigger_records[target.handle] = body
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
            row.get("boundary_status"),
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
            "晚发客观结果的 AVAILABLE 必须包含 shared_finding，取目标和支持原文中逐字相同的具体对象。"
            '例如字段结构 {"evidence":"Q0001","operation":"AVAILABLE","supported_by":["E…"],'
            '"shared_finding":"某处的具体命名","reason":"原文支持同次检查及该发现的依据"}。'
        )
    for row in rows:
        if row["source_handle"] in refs:
            row["existing_evidence_refs"] = refs[row["source_handle"]]
    coverage = "COMPLETE_DIRECTORY_NARRATIVE_AND_REPORT_BODIES_LAB_RESULT_EXCERPTS"
    anchor_handles = {row["source_handle"] for row in archive.anchor_context[cp.label]}
    if review_options:
        anchor_handles.update(row["source_handle"] for row in review_options.values())
        for row in rows:
            if row["source_handle"] not in anchor_handles:
                row.pop("text")
        coverage = "SCOPED_BODIES_AND_COMPLETE_DIRECTORY"
    else:
        for row in rows:
            source = archive.pool.sources[row["source_handle"]]
            if clinical_type(source) == "检验":
                # Include the complete clinical result and all its original
                # clocks inline. Registry fields remain available via read_source.
                row.pop("text")
                row["lab_result_excerpts"] = [
                    [name, source.text[start:end]]
                    for name, start, end in objective_spans(source)
                ]
    meter = TokenMeter()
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
    observation_scope=None,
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
    for label in selected:
        visibility = CheckpointVisibility(archive.checkpoints[label], archive.pool)
        state, memory = visibility.materialize([])
        save_json(research / label / "default-state.json", state, immutable=True)
        save_json(research / label / "default-memory.json", memory, immutable=True)
        agent_receipt = {"status": "DEFAULT_ONLY"}
        if transport is not None and visibility.cp.boundary is None:
            agent_receipt = {"status": "HELD_UNKNOWN_BOUNDARY"}
        elif transport is not None:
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
        state["agent"] = {"review_mode": review_mode, **agent_receipt}
        save_json(research / label / "evidence-state.json", state, immutable=True)
        material[label] = memory
        if memory["status"] == "HELD":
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
        }
        save_json(research / "progress.json", summary)
        print(
            label,
            summary[label]["agent"],
            summary[label]["counts"],
            summary[label]["assertions"],
            flush=True,
        )
    if observation_scope:
        episode = materialize_episode(
            observation_scope,
            archive.checkpoints,
            archive.candidate_statuses,
            material,
            {label: row["agent"] for label, row in summary.items()},
        )
        save_json(research / "episode.json", episode, immutable=True)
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
        "--output", type=Path, default=ROOT / "private/evidence-visibility-v02"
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
                Path(__file__).with_name("evidence_visibility.py"),
                Path(__file__).with_name("episode_materialization.py"),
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
                request_prefix="EV02",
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
            observation_scope=observation_scope,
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
