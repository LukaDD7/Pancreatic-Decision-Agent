"""Replay independently reviewed v0.4 packets through the existing Memory → Decision runner."""
from __future__ import annotations

import argparse
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import fcntl
import json
import os
from pathlib import Path
import time

from pancreatic_agent.contracts.pdac_v21.common import (
    ActorType, DataOrigin, FreezeStatus, InputBinding, NextStep, Producer, TaskContract,
)
from pancreatic_agent.contracts.pdac_v21.environment import (
    AcquisitionStatus, AssertionState, CheckpointRecord, EpisodeRecord, EvidenceVersion,
    PermittedCitation, ProcessingStatus, SourceAnchor, SourceMatchStatus, VerificationStatus,
)
from pancreatic_agent.episode_construction.budget import EpisodeExecutionProfile
from pancreatic_agent.episode_construction.evidence_visibility import NARRATIVE_TYPE, clinical_type
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE, save_json, usage_totals
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.sequential.belief_state import BELIEF_STATE_POLICY
from pancreatic_agent.sequential.cognitive_episode import CognitiveEpisodeRunner
from pancreatic_agent.sequential.cognitive_operations import source_segments
from pancreatic_agent.sequential.contracts import seal
from pancreatic_agent.sequential.development import DevelopmentReplaySettings
from pancreatic_agent.sequential.episode_harness import EpisodeHarness
from pancreatic_agent.sequential.episode_runner import episode_schedule
from pancreatic_agent.sequential.historical_evidence import HISTORICAL_S0
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from pancreatic_agent.sequential.replay import object_ref
from scripts.cohort_construction.model_api import load_boyu_settings

from .export_research_contract import ContractExport, _times, _anchor_ref
from .run_batch_decisions import frozen_material, json_ref, provider_attempts
from .run_batch_environment_review import ROOT, REVIEW_MODEL, audit_call, with_archive
from .run_batch_outcome_review import verified_response
from .run_batch_validation import ANCHOR, file_hash, git, packet_hold, read
from .run_development_transition import _safe_error
from .run_longitudinal_development import new_adapter
from .stages.candidate_checkpoints import _action_space
from .stages.evidence_ledger import build_evidence_ledger, build_evidence_snapshot


POLICY = "evidence-visibility-v0.4"
GOAL = "评估并管理胰腺癌根治性切除路径"
LINK_PROMPT = """请独立初审同一患者两个候选临床时点之间能否承接研究开发回放。问题为构建模型的提议，病历锚点为原文。先区分两个时点的管理问题和病历实际记录的行动，识别同一计划的复述、互相冲突的时序、管理目标转向及重新进入。只有原文支持同一持续管理目标、两个确有区别的临床管理机会及较早到较晚的承接时，才评为 SAME_GOAL_DISTINCT_POINTS。相同关键词、同一次住院或相同术式名称不足以支持。此审核只用于开发回放的状态承接。把病历当作证据。
对每一对指定时点返回一个 JSON items 条目，字段 before、after、status、before_refs、after_refs、reason。status 为 SAME_GOAL_DISTINCT_POINTS、DUPLICATE_OR_UNORDERED、DIFFERENT_GOAL 或 UNDETERMINED。refs 是从各时点给出的原文锚点编号中选择的数组。支持承接须为两端各提供至少一个编号。使用简短中文说明。"""
LINK_STATES = {"SAME_GOAL_DISTINCT_POINTS", "DUPLICATE_OR_UNORDERED", "DIFFERENT_GOAL", "UNDETERMINED"}


def review_links(archive, commons, target, plan, provider):
    checkpoints = {}
    for label in commons:
        cp = archive.checkpoints[label]
        anchors = archive.anchor_context[label]
        checkpoints[label] = {"原文锚点": {f"A{i}": item for i, item in enumerate(anchors, 1)},
                              "候选管理问题": cp.decision_question, "时点": cp.boundary_raw,
                              "时点精度": cp.boundary.precision}
    pairs = {(before, after) for before in commons for after in commons if before != after
             and archive.checkpoints[before].boundary.relative_to(archive.checkpoints[after].boundary) == "BEFORE"}
    if not pairs:
        return {"status": "NO_STRICTLY_ORDERED_PAIR", "pairs": []}
    payload = {"时点": checkpoints, "待审时点对": sorted(pairs)}
    path = target / "link-review.json"
    if path.is_file():
        result = read(path)
        if result["input_sha256"] != digest(payload):
            raise ValueError("LINK_REVIEW_INPUT_CHANGED")
        return result
    raw, call = audit_call(archive, sorted(commons)[0], target / "link-review", provider, plan, payload,
                           stage="batch-sequential-link-review", prompt=LINK_PROMPT)
    vote = json.loads(raw)
    rows = vote["items"]
    checked = set()
    for row in rows:
        pair = row["before"], row["after"]
        if pair not in pairs or pair in checked or row["status"] not in LINK_STATES or not row["reason"].strip():
            raise ValueError("INVALID_LINK_REVIEW_PAIR")
        checked.add(pair)
        for label, field in zip(pair, ("before_refs", "after_refs"), strict=True):
            refs = row[field]
            if (not isinstance(refs, list) or not set(refs) <= checkpoints[label]["原文锚点"].keys()
                    or (row["status"] == "SAME_GOAL_DISTINCT_POINTS" and not refs)):
                raise ValueError("LINK_REVIEW_UNBOUND_REFERENCE")
    if checked != pairs:
        raise ValueError("INCOMPLETE_LINK_REVIEW")
    result = {"status": "REVIEWED", "input_sha256": digest(payload), "pairs": rows,
              "invocation_id": call["invocation_id"], "request_sha256": call["request_sha256"],
              "review_source_anchors": checkpoints}
    save_json(path, result, immutable=True)
    return result


def reviewed_groups(links):
    """Use only contiguous reviewed edges; overlapping alternatives stay unresolved."""
    edges = {(r["before"], r["after"]) for r in links if r["status"] == "SAME_GOAL_DISTINCT_POINTS"}
    groups = []
    while edges:
        first = next(iter(edges))
        members = set(first)
        while True:
            connected = {point for edge in edges if members.intersection(edge) for point in edge}
            if connected == members:
                break
            members = connected
        cohort = {e for e in edges if set(e) <= members}
        edges -= cohort
        ranked = sorted(members, key=lambda cp: (sum(after == cp for _, after in cohort), cp))
        # A chain can have corroborated nonadjacent links. Tied indegrees can also
        # occur in an incomplete graph, so derive order by successive unique roots.
        ordered = []
        while ranked:
            roots = [cp for cp in ranked if not any((prior, cp) in cohort for prior in ranked)]
            if len(roots) != 1:
                break
            ordered.append(roots[0])
            ranked.remove(roots[0])
        status = "DEVELOPMENT_NAVIGATION" if not ranked else "HELD_LINKAGE_AMBIGUOUS"
        groups.append({"status": status, "labels": ordered if not ranked else sorted(members)})
    return sorted(groups, key=lambda item: item["labels"])


def span_version(archive, row, quote, base):
    source = archive.pool.sources[row["source_handle"]]
    start, end = row["start"], row["end"]
    ident = "BATCH-EV-" + digest([archive.alias, source.source_id, source.source_version, start, end])[:28]
    anchor = SourceAnchor(anchor_id="ANCHOR-" + ident, source_id=source.source_id, source_version=source.source_version,
        source_sha256=source.text_sha256, coordinate_unit="UNICODE_CODEPOINT",
        start=start, end=end, field_path=None, exact_quote=quote)
    clocks = archive.pool.clocks[row["source_handle"]]
    # Clock roles survive the adapter. Packet permission does not certify an available_at time.
    names = {"EXAMINED": "exam_time", "SAMPLED": "sample_time", "CREATED": "source_create_time",
             "REPORTED": "report_time", "VERIFIED": "verified_time"}
    dated = {names[c.raw["role"]]: {"value": c.raw.get("original_value_as_permitted") or c.raw.get("parsed_value"),
                                   "precision": c.window.precision.lower()}
             for c in clocks if c.window and c.raw.get("role") in names
             and sum(other.raw.get("role") == c.raw.get("role") for other in clocks) == 1}
    version = seal(EvidenceVersion(**base, object_id=ident, patient_id=archive.alias, evidence_id=ident,
        evidence_version_id=ident, clinical_object_id=archive.pool.evidence_ids[row["source_handle"]],
        source_anchor=anchor, times=_times({"times": dated}, json_ref(anchor.anchor_id, anchor.model_dump(mode="json"))),
        assertion_state=AssertionState.INDETERMINATE, assertion_scope="Exact licensed passage; no clinical assertion assigned.",
        acquisition_status=AcquisitionStatus.UNKNOWN, processing_status=ProcessingStatus.RECOGNIZED,
        source_match_status=SourceMatchStatus.EXACT,
        source_level="SECONDARY_STATEMENT" if clinical_type(source) == NARRATIVE_TYPE else "PRIMARY_REPORT",
        source_binding_status=VerificationStatus.PROPOSED, availability_status=VerificationStatus.NOT_REVIEWED,
        independent_evidence_review_ref=None, data_origin=DataOrigin.REAL_CLINICAL))
    return version, {"source_id": source.source_id, "source_version": source.source_version,
                     "sha256": source.text_sha256, "text": source.text}


def assemble(archive, commons, labels, link_path, plan):
    alias = archive.alias
    link_hash = file_hash(link_path)
    package_hashes = {label: digest(commons[label]) for label in labels}
    configuration = digest([plan, link_hash, package_hashes])
    episode_id = "BATCH-C-" + configuration[:24]
    producer = Producer(actor_type=ActorType.PROGRAM, actor_id="pdac-batch-sequential-adapter", run_id=None,
        code_commit=plan["execution_commit"], model=None, prompt_sha256=None, config_sha256=configuration)
    base = {"revision_id": "1", "parent_revision_id": None, "created_at": commons[labels[0]]["release"]["created_at"],
            "producer": producer, "input_bindings": (InputBinding(role="independent_development_link_review",
                artifact_id="REVIEW-" + episode_id, revision_id="1", sha256=link_hash),)}
    versions, sources, members = {}, {}, {}
    for label in labels:
        common = commons[label]
        run = Path(common["visibility_run"])
        state = read(run / "research" / label / "evidence-state.json")
        material = read(run / "memory" / (label + ".json"))
        ids = []
        for entry in material["evidence"]:
            positions = {i: next(row for row in state["memory_projection"]["provenance"][entry["version"]]
                                if row["excerpt"] == i) for i in range(len(entry["excerpts"]))}
            for i, section in enumerate(entry["excerpts"]):
                version, source = span_version(archive, positions[i], section["text"], base)
                versions.setdefault(version.evidence_version_id, version)
                sources[(source["source_id"], source["source_version"])] = source
                ids.append(version.evidence_version_id)
        members[label] = ids
    ledger = build_evidence_ledger(list(sources.values()), versions.values(),
        json_ref("ID-" + episode_id, sorted(versions)),
        source_manifest_ref=json_ref("SOURCE-" + episode_id, archive.hashes), producer=producer)
    if ledger.validation_receipt.status != "PASS":
        raise ValueError("SEQUENTIAL_V04_SOURCE_BINDING_FAILED")
    from hashlib import sha256
    catalog = {v.evidence_version_id: PermittedCitation(citation_id="CIT-" + v.evidence_version_id,
        evidence_version_ref=object_ref(v), source_id=v.source_anchor.source_id, source_version=v.source_anchor.source_version,
        permitted_text_sha256=sha256(v.source_anchor.exact_quote.encode()).hexdigest(), start=0,
        end=len(v.source_anchor.exact_quote), exact_quote=v.source_anchor.exact_quote) for v in ledger.versions}
    tasks, checkpoints, snapshots, citations = [], [], [], {}
    for label in labels:
        common, cp = commons[label], archive.checkpoints[label]
        identities = {"patient_id": alias, "data_origin": DataOrigin.REAL_CLINICAL}
        cp_id = cp.checkpoint_id
        task_id = "BATCH-TASK-" + cp_id
        task = seal(TaskContract(**base, object_id=task_id, task_id=task_id, task_version="batch-development-1",
            management_goal=GOAL, management_question_id=episode_id, assessment_purpose=common["packet"]["管理问题"],
            task_next_key_step=NextStep(status="UNDETERMINED", description=None, provider_ref=None),
            time_boundary=None, time_boundary_status="REVIEW_REQUIRED", time_boundary_raw=cp.boundary_raw,
            time_boundary_precision=cp.boundary.precision, guideline_id=None, guideline_version=None, guideline_sha256=None,
            allowed_source_policy_version=POLICY, visibility_policy_version=POLICY, task_scope="UNDETERMINED",
            freeze_status=FreezeStatus.DRAFT, data_origin=DataOrigin.REAL_CLINICAL))
        checkpoint = seal(CheckpointRecord(**{**base, "input_bindings": (*base["input_bindings"],
            InputBinding(role="independent_packet_review", artifact_id="REVIEW-" + cp_id,
                         revision_id="1", sha256=common["review_sha256"]))},
            **identities, object_id=cp_id, checkpoint_id=cp_id, checkpoint_revision="1", episode_id=episode_id,
            task_ref=object_ref(task), historical_event_status=VerificationStatus.NOT_REVIEWED,
            cp_origin="RESEARCH_OPPORTUNITY", opportunity_type="MANAGEMENT_REASSESSMENT", mechanical_status="PASS",
            independent_validity=VerificationStatus.NOT_REVIEWED, packet_status="DRAFT", evaluation_scope="UNDETERMINED",
            evaluation_scope_basis="Shared audited v0.4 development packet.", source_anchor_refs=(),
            candidate_graph_ref=None, evidence_snapshot_ref=None, packet_ref=None))
        included = {i: catalog[i] for i in members[label]}
        snap = build_evidence_snapshot(checkpoint, ledger, task, POLICY, citations=included,
            formal=False, producer=producer, included_version_ids=included, frozen_projection_basis=package_hashes[label])
        tasks.append(task)
        checkpoints.append(checkpoint)
        snapshots.append(snap)
        citations[cp_id] = tuple(included.values())
    episode = seal(EpisodeRecord(**base, object_id=episode_id, patient_id=alias, episode_id=episode_id,
        management_goal=GOAL, member_checkpoint_refs=tuple(map(object_ref, checkpoints)),
        boundary_proposal_status=VerificationStatus.PROPOSED, independent_validity=VerificationStatus.NOT_REVIEWED,
        data_origin=DataOrigin.REAL_CLINICAL))
    export = ContractExport(alias, tuple(tasks), tuple(checkpoints), (episode,), (ledger,), tuple(snapshots),
        (), {}, citations, (), (), {}, {"task_action_spaces.json": {"entries": {
            row.checkpoint_id: _action_space() for row in checkpoints}}})
    harness = EpisodeHarness(export, preserve_projection_occurrences=True)
    scope_summary = {}
    for label in labels:
        release, _ = harness.development_release(archive.checkpoints[label].checkpoint_id)
        actual = Counter((row.source_id, row.source_version, row.exact_quote)
                         for row in source_segments(release.permitted_citations))
        expected = Counter((row["source_id"], row["source_version"], row["exact_quote"])
                           for row in commons[label]["release"]["permitted_citations"])
        if actual != expected:
            raise ValueError("SEQUENTIAL_TEXT_COVERAGE_DIFFERS_FROM_B1")
        scope_summary[label] = {"release_sha256": release.content_sha256, "b1_packet_sha256": commons[label]["release"]["packet_ref"]["sha256"],
                                "permitted_passages": sum(actual.values())}
    return harness, episode_id, scope_summary


def replay(root, archive, commons, group, plan, provider):
    labels = group["labels"]
    target = root / ("trajectory-" + "-".join(labels))
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (target / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = target / "episode_receipt.json"
        if result.is_file():
            return read(result)["status"]
        harness, episode_id, coverage = assemble(archive, commons, labels, root / "link-review.json", plan)
        schedule = episode_schedule(harness, archive.alias, episode_id).require_complete()
        if [cp for cp, _, _ in schedule] != [archive.checkpoints[label].checkpoint_id for label in labels]:
            raise ValueError("REVIEWED_ORDER_DIFFERS_FROM_REPLAY_CLOCKS")
        preflight = {"episode_id": episode_id, "coverage": coverage, "navigation_edges": len(schedule) - 1}
        save_json(target / "preflight.json", preflight, immutable=True)
        ledger = target / "runs.sqlite3"
        if ledger.exists():
            return "HELD_EXISTING_LEDGER_REQUIRES_RESUME_RECONCILIATION"
        adapter = new_adapter(provider)
        profile = EpisodeExecutionProfile.for_development(adapter, ANCHOR, max_output_tokens=16384, http_max_attempts=1)
        run_id = episode_id + "-C1"
        settings = DevelopmentReplaySettings(run_id=run_id, patient_id=archive.alias, episode_id=episode_id, model=ANCHOR,
            system_version=HISTORICAL_S0, memory_policy_version=BELIEF_STATE_POLICY, code_commit=plan["execution_commit"],
            provider_thinking=provider.thinking, provider_fresh_client_per_request=True,
            max_output_tokens=profile.budget.max_output_tokens, timeout_seconds=profile.timeout_seconds,
            max_model_requests=max(64, len(schedule) * 16), execution_provenance=plan, condition="BATCH-C1-MEDIATED",
            authorization_ref=DEVELOPMENT_SCOPE, authorization_expires_at=time.time() + 7 * 86400)
        with closing(RunRepository(ledger, ArtifactRepository(target / "artifacts"))) as repository:
            runner = CognitiveEpisodeRunner(harness, settings, repository, adapter, memory_method="OPERATIONS",
                decision_access="MEDIATED", historical_retrieval=True)
            runner.gateway.record_attempts = True
            names = {archive.checkpoints[label].checkpoint_id: label for label in labels}

            def observe(step, prior, edge):
                label = names[step.replay.checkpoint_ref.artifact_id]
                save_json(target / label / "observed.json", {
                    "memory": step.memory.model_dump(mode="json"), "decision": step.plan.model_dump(mode="json"),
                    "operation_execution": step.operation_execution, "condition_assessments": step.condition_assessments,
                    "c0_packet_sha256": coverage[label]["b1_packet_sha256"], "inputs": [
                        {"request_sha256": digest(req.model_dump(mode="json")), "contract": req.output_contract}
                        for req in step.requests],
                    "provider_echoes": sorted({row["response_model"] for call in step.calls
                                                for row in provider_attempts(repository, call) if row.get("response_model")}),
                }, immutable=True)
                print(json.dumps({"alias": archive.alias, "checkpoint": label, "status": "C1_STEP_SAVED"}), flush=True)

            try:
                receipt = runner.execute_episode(observe=observe).receipt
            except Exception as exc:
                receipt = {"status": "BLOCKED_EXECUTION", "detail": _safe_error(exc, provider.api_key),
                           "run_id": run_id, "completed_steps": sorted(p.name for p in target.glob("CP*"))}
            receipt["resources"] = usage_totals(repository, run_id, include_cost=True)
        save_json(result, receipt, immutable=True)
        return receipt["status"]


def collect_sealed_conditions(matrix, pairs, output):
    matrix_path = matrix / "manifest.json"
    matrix_sha = file_hash(matrix_path)
    by_alias, seen = {}, set()
    for audit, decisions in pairs:
        if ({audit, decisions} & {matrix, output} or audit == decisions
                or not all(path.is_relative_to(matrix) for path in (audit, decisions))):
            raise ValueError("SEQUENTIAL_CONDITIONS_MUST_BE_SEPARATE_PRIVATE_DIRECTORIES")
        if (audit, decisions) in seen:
            raise ValueError("DUPLICATE_SEQUENTIAL_CONDITION")
        seen.add((audit, decisions))
        audit_plan, b_plan = read(audit / "plan.json"), read(decisions / "plan.json")
        if b_plan["audit_plan_sha256"] != digest(audit_plan) or audit_plan["cohort_manifest_sha256"] != matrix_sha:
            raise ValueError("SEQUENTIAL_COHORT_OR_AUDIT_CONDITION_CHANGED")
        for alias, source in audit_plan["visibility_runs"].items():
            conditions = by_alias.setdefault(alias, [])
            if conditions and conditions[0][2] != source:
                raise ValueError("SEQUENTIAL_CONDITIONS_USE_DIFFERENT_VISIBILITY_RUNS")
            conditions.append((audit, decisions, source, audit_plan, b_plan))
    return by_alias


def sealed_packets(archive, visibility, labels, conditions, *, matrix=None):
    commons = {}
    for audit, decisions, _, audit_plan, b_plan in conditions:
        for label in labels:
            review = audit / archive.alias / label / "review.json"
            unit = decisions / archive.alias / label
            first = unit / ANCHOR / "b1" / "result.json"
            if (not review.is_file() or read(review)["status"] != "PROVISIONAL_ELIGIBLE"
                    or not first.is_file() or read(first)["status"] != "SUCCESS"):
                continue
            if not (unit / "common.json").is_file():
                raise ValueError("SEALED_C0_PACKET_MISSING")
            common = frozen_material(audit, unit, archive, visibility, label, audit_plan, b_plan)
            if matrix is not None and packet_hold(matrix, common):
                continue
            if verified_response(first, common, "b1", ANCHOR) is None:
                raise ValueError("SEALED_C0_RESPONSE_MISSING")
            if label in commons:
                raise ValueError("MULTIPLE_C0_BASELINES_FOR_SAME_CHECKPOINT")
            commons[label] = common
    return commons


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--matrix", type=Path, required=True)
    parser.add_argument("--audit", type=Path, required=True)
    parser.add_argument("--decisions", type=Path, required=True)
    parser.add_argument("--additional-condition", type=Path, nargs=2, action="append", default=[],
                        metavar=("AUDIT", "DECISIONS"), help="Add disjoint sealed B1 checkpoints from the same Visibility run")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--workers", type=int, default=3)
    parser.add_argument("--review-only", action="store_true")
    args = parser.parse_args()
    matrix, audit, decisions, output = (v.resolve() for v in (args.matrix, args.audit, args.decisions, args.output))
    private = Path(git(matrix, "rev-parse", "--show-toplevel")) / "private"
    if (not matrix.is_relative_to(private) or len({matrix, audit, decisions, output}) != 4
            or not all(path.is_relative_to(matrix) for path in (audit, decisions, output))):
        parser.error("all conditions must have separate directories in the private matrix")
    cohort = read(matrix / "manifest.json")
    pairs = [(audit, decisions)] + [tuple(path.resolve() for path in pair) for pair in args.additional_condition]
    conditions_by_alias = collect_sealed_conditions(matrix, pairs, output)
    b_plan = read(decisions / "plan.json")
    plan = {"execution_commit": git(ROOT, "rev-parse", "HEAD"), "runner_sha256": file_hash(Path(__file__)),
            "matrix_sha256": file_hash(matrix / "manifest.json"), "b_plan_sha256": digest(b_plan),
            "link_review_prompt_sha256": digest(LINK_PROMPT), "review_model": REVIEW_MODEL, "memory_decision_model": ANCHOR,
            "c0_condition": str(decisions), "clinical_status": "DEVELOPMENT_PROVISIONAL"}
    if args.additional_condition:
        plan["c0_additional_conditions"] = [{"audit": str(a), "audit_plan_sha256": file_hash(a / "plan.json"),
            "b1": str(b), "b_plan_sha256": digest(read(b / "plan.json"))} for a, b in pairs[1:]]
    save_json(output / "plan.json", plan, immutable=True)
    provider = load_boyu_settings(ROOT, default_model=ANCHOR)
    cases = {c["alias"]: c for c in cohort["cases"] if c["alias"] in cohort["layer2_aliases"]}

    def run(item):
        alias, conditions = item
        source = conditions[0][2]
        target = output / alias
        target.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            visibility = Path(source["path"])
            if file_hash(visibility / "run-manifest.json") != source["manifest_sha256"]:
                raise ValueError("AUDITED_VISIBILITY_RUN_CHANGED")
            archive, manifest = with_archive(visibility, cases)
            commons = sealed_packets(archive, visibility, manifest["checkpoints"], conditions, matrix=matrix)
            result = review_links(archive, commons, target, plan, provider)
            groups = reviewed_groups(result["pairs"])
            save_json(target / "eligibility.json", {"review_status": result["status"], "eligible_b_packets": sorted(commons),
                "groups": groups, "unlinked": sorted(commons.keys() - {cp for group in groups for cp in group["labels"]})}, immutable=True)
            outcomes = []
            if not args.review_only:
                for group in groups:
                    if group["status"] == "DEVELOPMENT_NAVIGATION":
                        try:
                            if any(packet_hold(matrix, commons[label]) for label in group["labels"]):
                                outcomes.append("HELD_POSTRELEASE_REVIEW")
                                continue
                            outcomes.append(replay(target, archive, commons, group, plan, provider))
                        except (OSError, ValueError, RuntimeError) as exc:
                            group_dir = target / ("trajectory-" + "-".join(group["labels"]))
                            save_json(group_dir / "preflight-failure.json", {"type": type(exc).__name__,
                                "detail": _safe_error(exc, provider.api_key)}, immutable=True)
                            outcomes.append("HELD_TRAJECTORY_PREFLIGHT")
            print(json.dumps({"alias": alias, "group_count": len(groups), "status": outcomes or result["status"]}), flush=True)
        except Exception as exc:
            save_json(target / "failure.json", {"type": type(exc).__name__, "detail": _safe_error(exc, provider.api_key)},
                      immutable=True)
            print(json.dumps({"alias": alias, "status": type(exc).__name__}), flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        list(pool.map(run, conditions_by_alias.items()))


if __name__ == "__main__":
    main()
