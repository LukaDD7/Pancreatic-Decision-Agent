"""Verify and continue the existing SCALE-01 run through domain projection."""

import argparse
import json
import subprocess
import sys
import traceback
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path

from pancreatic_agent.contracts.pdac_v21 import SCHEMA_SEMANTIC_VERSION
from pancreatic_agent.episode_construction.binding import assert_model_surface
from pancreatic_agent.episode_construction.live import (
    LiveCase,
    budget_envelope,
    compact_chunks,
    translate,
    usage_totals,
)
from pancreatic_agent.episode_construction.budget import EpisodeExecutionProfile
from pancreatic_agent.episode_construction.normalization import (
    CPNormalizationV12,
    FinalizationRegistry,
    normalize_candidates,
)
from pancreatic_agent.episode_construction.registry import REPO_ROOT, StageSkills
from pancreatic_agent.episode_construction.runtime import canonical, digest
from pancreatic_agent.sequential.graphs import RUNTIME_GRAPH_VERSION
from pancreatic_agent.sequential.model_gateway import (
    OpenAISDKAdapter,
    UnifiedModelGateway,
)
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from scripts.cohort_construction.model_api import load_boyu_settings

from .create_overlay import (
    ARCHIVE_NAME,
    DRAFT_NAME,
    GROUP_IDS,
    bind_overlay,
    build_draft,
    json_bytes,
    read_approval,
    read_overlay,
    record_approval,
    write_once,
)
from .episode_overlay_preflight import (
    ALIAS,
    OVERLAY_DIRECTORY,
    RESERVED,
    RUN_ID,
    PreflightError,
    pilot_lock,
    preflight,
    read,
    require,
    sha_file,
    verify_historical_files,
)
from .tokens import TokenMeter

STAGE = "domain-projection"
CONTRACT = "EPISODE12_DOMAIN_PROJECTION"
APPROVAL_NAME = "pi_approval_receipt.v2.json"
RUNTIME_FILES = (
    Path(__file__).name, "create_overlay.py", "episode_overlay_preflight.py", "harness.py", "tokens.py",
)


@dataclass(frozen=True)
class RuntimeBinding:
    payloads: tuple[dict, ...]
    revision: dict


def compile_runtime(state, overlay, repo, *, model, provider_profile):
    """Derive and attest only the existing normalization task input."""
    config = state.config
    require(model == config["model"] and provider_profile == config["provider_profile"],
            "CONTINUATION_PROVIDER_OR_MODEL_CHANGED")
    registry = FinalizationRegistry()
    _, local = StageSkills(registry).load(STAGE)
    schema = CPNormalizationV12.model_json_schema()
    require(
        digest(schema) == config["stage_schemas"][STAGE]
        and local["skill_sha256"] == config["skills"][STAGE]
        and local["prompt_sha256"] == config["effective_prompts"][STAGE]
        and registry.sha256 == config["registry"]
        and registry.profile_sha256 == config["scope_profile_sha256"],
        "CONTINUATION_NORMALIZATION_CONTRACT_CHANGED",
    )
    catalog = overlay.catalog(state.source_tools.binding)
    handles = state.source_tools.reverse | overlay.evidence_ids
    require(catalog.public == overlay.evidence_ids, "CONTINUATION_EVIDENCE_HANDLE_ORDER_CHANGED")
    payloads = tuple(
        {"events": chunk}
        for chunk in compact_chunks(catalog.inputs(initial_only=True), state.budget.candidate_batch_characters)
    )
    require(payloads, "CONTINUATION_HAS_NO_SOURCE_BOUND_EVENTS")
    tasks = {}
    for index, payload in enumerate(payloads, 1):
        public_payload = translate(payload, handles)
        assert_model_surface(public_payload)
        task_input = {
            "stage": STAGE, "input": public_payload, "item_schema": schema,
            "clinical_reference": registry.model_rules(),
        }
        characters = len(canonical(task_input))
        estimated = TokenMeter().measure_text(canonical(task_input))
        require(estimated <= state.budget.request_input_tokens,
                f"CONTINUATION_TASK_INPUT_OVER_CONTEXT_LIMIT:{index:03d}")
        tasks[f"{index:03d}"] = {
            "task_input_sha256": digest(task_input), "candidate_count": len(payload["events"]),
            "task_input_characters": characters, "estimated_task_input_tokens": estimated,
        }
    script_dir = Path(__file__).parent.relative_to(repo)
    code = [str(script_dir / name) for name in RUNTIME_FILES] + [
        "pancreatic_agent/episode_construction/binding.py",
        "pancreatic_agent/episode_construction/normalization.py",
        "pancreatic_agent/episode_construction/pipeline.py",
        "pancreatic_agent/sequential/model_gateway.py",
        "pancreatic_agent/sequential/persistence.py",
        "scripts/cohort_construction/model_api.py",
    ]
    revision = {
        "continuation_contract_version": 1,
        "original_config_sha256": state.receipt["config_sha256"],
        "overlay_file_sha256": overlay.overlay_file_sha256,
        "git_head": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=repo, text=True).strip(),
        "runtime_files_sha256": {name: sha_file(repo / name) for name in code},
        "output_contract": CONTRACT,
        "normalization_schema_sha256": digest(schema),
        "normalization_skill_sha256": local["skill_sha256"],
        "normalization_prompt_sha256": local["prompt_sha256"],
        "task_inputs": tasks,
    }
    return RuntimeBinding(payloads, revision | {"runtime_revision_sha256": digest(revision)})


class ExistingRunRepository(RunRepository):
    """The continuation cannot allocate a replacement run."""

    def ensure_run(self, run_id, patient_id, purpose, *, max_model_requests):
        require(run_id == RUN_ID and patient_id == ALIAS, "CONTINUATION_ORIGINAL_RUN_ID_REQUIRED")
        row = self.connection.execute(
            "SELECT patient_id, purpose, max_model_requests, runtime_graph_version, schema_version "
            "FROM runs WHERE run_id=?", (RUN_ID,),
        ).fetchone()
        require(
            row is not None and tuple(row) == (
                ALIAS, purpose, max_model_requests, RUNTIME_GRAPH_VERSION, SCHEMA_SEMANTIC_VERSION,
            ),
            "CONTINUATION_EXISTING_RUN_CONFIGURATION_MISMATCH",
        )
        return False


class NormalizationGateway(UnifiedModelGateway):
    """Reuse the original source grant and restrict the request contract."""

    def __init__(self, adapter, repository, state):
        super().__init__(adapter, repository=repository, max_attempts=1)
        self.state = state

    def require_original_grant(self):
        grant_id, scope = self.repository.current_run_authorization(RUN_ID)
        require(grant_id == self.state.grant_id and scope == self.state.scope,
                "CONTINUATION_ORIGINAL_GRANT_CHANGED")

    def start_source_construction(self, context, sources, model, contracts, config_hash, **kwargs):
        self.require_original_grant()
        require(context.run_id == RUN_ID and CONTRACT in contracts, "CONTINUATION_ORIGINAL_RUN_ID_REQUIRED")
        super().start_source_construction(context, sources, model, (CONTRACT,), config_hash, resume=True)

    def require_normalization_request(self, request, context):
        require(
            context.model_dump(mode="json") == self.state.scope["context"]
            and request.output_contract == CONTRACT,
            "CONTINUATION_REFUSES_NON_NORMALIZATION_REQUEST",
        )
        self.require_original_grant()

    def bind_source_request(self, request, context, sources, config_hash):
        self.require_normalization_request(request, context)
        super().bind_source_request(request, context, sources, config_hash)

    async def invoke(self, request, context):
        self.require_normalization_request(request, context)
        return await super().invoke(request, context)


class NormalizationOnlyCase(LiveCase):
    def task(self, stage, unit, payload):
        require(stage == STAGE, "CONTINUATION_REFUSES_NON_NORMALIZATION_STAGE")
        return super().task(stage, unit, payload)

    def validate_item(self, stage, row):
        super().validate_item(stage, row)
        self.overlay.validate_classification(row)

    def rebuild(self):
        # LiveCase.record persists the real response and calls this adapter.
        # Preserve its original parent identities across revised clinical meaning.
        require(len(self.responses) == 1 and self.responses[0].stage == STAGE,
                "CONTINUATION_UNEXPECTED_STAGE_RESPONSE")
        issues = []
        candidates, _ = normalize_candidates(
            self.overlay.events, json.loads(self.responses[0].response_text), self.binding,
            self.registry, issues, self.normalization_evidence,
        )
        require(not issues, "CONTINUATION_RECORDED_NORMALIZATION_REVALIDATION_FAILED")
        self.result = {"opportunities": [row.model_dump(mode="json") for row in candidates]}
        return self.result


def local_provider(repo):
    settings = load_boyu_settings(repo=repo)
    adapter = OpenAISDKAdapter(
        api_key=settings.api_key, base_url=settings.chat_completions_url.removesuffix("/chat/completions"),
        thinking=settings.thinking, fresh_client_per_request=True,
    )
    return adapter, settings.model, UnifiedModelGateway(adapter).provider_profile


def verify_read_only(state):
    verify_historical_files(state.case, state.hashes)
    wal = state.ledger_path.with_name(state.ledger_path.name + "-wal")
    require(sha_file(state.ledger_path) == state.receipt["ledger"]["ledger_file_sha256"]
            and (not wal.exists() or wal.stat().st_size == 0), "ORIGINAL_LEDGER_CHANGED_DURING_PREFLIGHT")


def preflight_report(state, overlay, runtime, approval_sha):
    core = overlay.document["sma"]["proposed_core"]["anchor"]
    unresolved = overlay.document["sma"]["independent_unresolved_citation"]
    return state.receipt | {
        "status": "READ_ONLY_PREFLIGHT_PASSED",
        "agent_preparation": "DRAFT_PREPARED",
        "pi_clinical_adjudication": "EXACT_OVERLAY_RECEIPT_VERIFIED" if approval_sha else "AWAITING_EXPLICIT_APPROVAL",
        "original_pilot_run_authorization": "VERIFIED_ACTIVE",
        "runtime_binding": "VERIFIED_OFFLINE",
        "overlay_file_sha256": overlay.overlay_file_sha256,
        "pi_approval_receipt_sha256": approval_sha,
        "runtime_revision": runtime.revision,
        "discovery_007_resolution": {
            "failure_layer": "MACOS_DATALESS_FILE_READ",
            "resolution": "ORIGINAL_FILE_MATERIALIZED_AND_HASH_VERIFIED",
        },
        "sma": {
            "source_handle": "S0036", "verification": "EXACT_UNIQUE_SOURCE_MATCH",
            **{key: core[key] for key in ("source_sha256", "coordinate_unit", "start", "end")},
        },
        "separate_lymph_node_citation": {
            "status": unresolved["status"], "candidate_intervals": unresolved["candidate_intervals"],
        },
        "preoperative_candidate_cp_evidence": list(GROUP_IDS),
        "consent": {
            key: overlay.document["consent"][key] for key in (
                "effective_meaning", "speaker_or_signer_identity", "independent_patient_preference",
            )
        },
    }


def settle_normalization(state, case, response_links):
    """Reconcile the same ledger against historical and new exact responses."""
    repository = case.repository
    expected = {}
    for request, result in state.requests.values():
        expected[request["request_sha256"]] = result
    links = []
    for link in response_links:
        request_path, result_path = (case.out / link[key] for key in ("request_file", "result_file"))
        request, result = read(request_path), read(result_path)
        key = link["request_sha256"]
        raw_response = result["raw_content"]
        raw_response_sha = sha256(raw_response.encode()).hexdigest() if raw_response is not None else None
        require(
            request["request"]["output_contract"] == CONTRACT and request["stage"] == STAGE
            and key == digest(request["request"]) == result["request_sha256"]
            and link["raw_content_sha256"] == result["raw_content_sha256"]
            and result["raw_content_sha256"] == raw_response_sha
            and key not in expected,
            "CONTINUATION_RESPONSE_PROVENANCE_MISMATCH",
        )
        expected[key] = result
        links.append(link | {
            "request_file_sha256": sha_file(request_path), "result_file_sha256": sha_file(result_path),
            "invocation_id": result["invocation_id"], "status": result["status"],
            "usage": result["usage"], "finish_reason": result["finish_reason"],
        })
    rows = repository.connection.execute("SELECT * FROM model_invocations WHERE run_id=?", (RUN_ID,)).fetchall()
    require(len(rows) == len(expected) and {r["request_sha256"] for r in rows} == expected.keys(),
            "CONTINUATION_LEDGER_REQUEST_IDENTITIES_MISMATCH")
    for row in rows:
        result = expected[row["request_sha256"]]
        require(
            row["invocation_id"] == result["invocation_id"] and row["status"] == result["status"]
            and row["http_attempt_count"] == 1 and json.loads(row["result_json"]) == result
            and json.loads(row["usage_json"]) == result["usage"],
            "CONTINUATION_LEDGER_SETTLEMENT_MISMATCH",
        )
    return links


def run_normalization(state, overlay, runtime, approval_path, adapter, model, repo):
    approval_sha = read_approval(approval_path, overlay.overlay_file_sha256)
    verify_read_only(state)
    out = approval_path.parent / "continuation"
    require(not out.is_symlink() and not out.resolve().is_relative_to(state.case.resolve()),
            "CONTINUATION_OUTPUT_OVERLAPS_ORIGINAL_CASE")
    manifest = {
        "run_id": RUN_ID, "original_experiment_binding": overlay.document["baseline"],
        "pi_approval_receipt_file_sha256": approval_sha, "runtime_revision": runtime.revision,
        "historical_tasks": state.receipt["tasks"], "transition_status": "DISABLED_OPTIONAL",
        "execution_profile": EpisodeExecutionProfile.for_production(state.budget).run_config(),
    }
    manifest_path = out / "continuation_manifest.json"
    write_once(manifest_path, json_bytes(manifest))
    repository = ExistingRunRepository(state.ledger_path, ArtifactRepository(state.ledger_path.parent / "artifacts"))
    try:
        gateway = NormalizationGateway(adapter, repository, state)
        case = NormalizationOnlyCase(
            alias=ALIAS, sources=state.sources, ingress=state.ingress, root=repo, out=out,
            repository=repository, gateway=gateway, model=model, resume=True, protocol="1.2",
            budget=state.budget, pilot_authorization=state.authorization, retained_run_config=state.config,
        )
        try:
            require(case.run_id == RUN_ID and case.config_hash == state.receipt["config_sha256"],
                    "CONTINUATION_ORIGINAL_CONFIGURATION_MISMATCH")
            case.overlay = overlay
            case.handles.update(overlay.evidence_ids)
            case.result = {"discovery": [event.model_dump(mode="json") for event in overlay.events]}
            items = []
            for index, payload in enumerate(runtime.payloads, 1):
                unit = f"{index:03d}"
                rows = case.task(STAGE, unit, payload)
                require(case.stage_receipts[-1]["task_input_sha256"]
                        == runtime.revision["task_inputs"][unit]["task_input_sha256"],
                        f"CONTINUATION_TASK_INPUT_BINDING:{unit}")
                for row in rows:
                    overlay.validate_classification(row)
                items.extend(rows)
            case.record(STAGE, items)
            verify_historical_files(state.case, state.hashes)
            gateway.require_original_grant()
            usage = usage_totals(repository, RUN_ID)
            envelope = budget_envelope(repository)
            require(set(envelope["quarantined_patients"]) == RESERVED
                    and envelope["unknown_case_token_reserve"] == state.receipt["ledger"]["reservations"]["SCALE-02"],
                    "CONTINUATION_QUARANTINE_RESERVATIONS_CHANGED")
            response_links = case.responses[0].model_dump(mode="json")["source_calls"]
            result = case.result | {
                "run_id": RUN_ID, "status": "COMPLETED_THROUGH_DOMAIN_PROJECTION",
                "continuation_manifest_file_sha256": sha_file(manifest_path),
                "runtime_revision_sha256": runtime.revision["runtime_revision_sha256"],
                "overlay_file_sha256": overlay.overlay_file_sha256,
                "transition_status": "DISABLED_OPTIONAL", "normalization_receipts": case.stage_receipts,
                "local_repair_journal": case.invalid,
                "normalization_model_responses": settle_normalization(state, case, response_links),
                "preoperative_candidate_cp_relation": overlay.document["preoperative_candidate_cp"]["candidate_group_id"],
                "cumulative_usage": usage, "global_budget_envelope": envelope,
                "normalization_http_requests": usage["supplier_requests"] - state.receipt["ledger"]["settled_http_requests"],
                "normalization_reported_tokens": usage["reported_tokens"] - state.receipt["ledger"]["case_reported_tokens"],
            }
            write_once(out / "domain-projection_result.json", json_bytes(result))
        finally:
            case.harness.close()
    finally:
        repository.close()
    return out / "domain-projection_result.json"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--review", type=Path, required=True, help="Authorized local Discovery review directory")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--prepare-overlay", action="store_true", help="Verify history, then persist an Agent draft")
    mode.add_argument("--preflight", action="store_true", help="Verify existing history and overlay without dispatch")
    mode.add_argument("--record-pi-approval", type=Path, metavar="HUMAN_DECISION",
                      help="Record a documented human decision naming the exact overlay file SHA-256")
    mode.add_argument("--execute", action="store_true", help="Consume the verified PI receipt and resume")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--stop-after", choices=[STAGE])
    args = parser.parse_args(argv)
    if args.execute != bool(args.resume and args.stop_after == STAGE) or (
        not args.execute and (args.resume or args.stop_after)
    ):
        parser.error("--execute requires --resume --stop-after domain-projection")
    try:
        review = args.review.resolve(strict=True)
        overlay_dir = review / OVERLAY_DIRECTORY
        require(overlay_dir.is_dir() and not overlay_dir.is_symlink(), "LOCAL_OVERLAY_DIRECTORY_REQUIRED")
        overlay_path = overlay_dir / DRAFT_NAME
        approval_path = overlay_dir / APPROVAL_NAME
        require(not overlay_path.is_symlink(), "LOCAL_OVERLAY_FILE_REQUIRED")
        with pilot_lock(review, exclusive=args.execute) as ledger:
            state = preflight(review, REPO_ROOT, ledger)
            if args.prepare_overlay:
                draft = build_draft(state, overlay_dir / ARCHIVE_NAME)
                body = json_bytes(draft)
                overlay = bind_overlay(state, draft, sha256(body).hexdigest())
            else:
                overlay = read_overlay(overlay_path, state)
            verify_read_only(state)
            if args.record_pi_approval:
                record_approval(approval_path, args.record_pi_approval, overlay.overlay_file_sha256)
                print("PI_APPROVAL_RECEIPT_RECORDED", approval_path)
                print("pi_approval_receipt_sha256", read_approval(approval_path, overlay.overlay_file_sha256))
                return 0
            if args.execute:
                read_approval(approval_path, overlay.overlay_file_sha256)
            # The SDK adapter is configured locally and creates its client only on send.
            adapter, model, profile = local_provider(REPO_ROOT)
            runtime = compile_runtime(state, overlay, REPO_ROOT, model=model, provider_profile=profile)
            verify_read_only(state)
            if args.execute:
                result_path = run_normalization(state, overlay, runtime, approval_path, adapter, model, REPO_ROOT)
                print("COMPLETED_THROUGH_DOMAIN_PROJECTION", result_path)
                return 0
            approval_sha = read_approval(approval_path, overlay.overlay_file_sha256) if approval_path.exists() else None
            report = preflight_report(state, overlay, runtime, approval_sha)
            if args.prepare_overlay:
                write_once(overlay_path, body)
                data = json_bytes(report)
                report_path = overlay_dir / f"readonly_preflight.v2.{sha256(data).hexdigest()[:12]}.json"
                write_once(report_path, data)
                print(report["status"], report_path)
            else:
                print(report["status"])
            print("overlay_file_sha256", overlay.overlay_file_sha256)
            print("runtime_revision_sha256", runtime.revision["runtime_revision_sha256"])
            print("pi_clinical_adjudication", report["pi_clinical_adjudication"])
    except Exception as exc:  # noqa: BLE001 - prevent patient inputs in CLI tracebacks
        # Validation errors can contain input values. Emit frames without their
        # locals and disclose only deliberately safe artifact diagnostics.
        traceback.print_tb(exc.__traceback__, file=sys.stderr)
        detail = f" {exc}" if isinstance(exc, PreflightError) else ""
        print(f"CONTINUATION_BLOCKED {type(exc).__name__}{detail}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
