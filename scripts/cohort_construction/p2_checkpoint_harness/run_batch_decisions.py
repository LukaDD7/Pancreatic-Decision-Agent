"""Run independent, natural PDAC decisions on the same audited v0.4 projection."""
from __future__ import annotations

import argparse
import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import time

from pancreatic_agent.contracts.pdac_v21.common import ActorType, ArtifactRef, DataOrigin, InputBinding, InvocationContext, ModelCallResult, ModelMessage, ModelRequest, Producer
from pancreatic_agent.contracts.pdac_v21.environment import PermittedCitation, ReleasePackage
from pancreatic_agent.episode_construction.budget import EpisodeExecutionProfile
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE, save_json, usage_totals
from pancreatic_agent.episode_construction.runtime import canonical, digest
from pancreatic_agent.sequential.contracts import seal, verify_sealed
from pancreatic_agent.sequential.model_gateway import OpenAISDKAdapter, UnifiedModelGateway, expected_cache_namespace
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository, utc_now
from pancreatic_agent.sequential.replay import episode_membership_binding
from scripts.cohort_construction.model_api import load_boyu_settings

from .run_batch_environment_review import ROOT, check_vote, verify_projection, with_archive
from .run_batch_validation import DECISION_MODELS, file_hash, git, key, packet_hold, read
from .tokens import estimate_messages


QUESTION = "截至给定时点，当前应如何评估和管理这位患者的胰腺癌根治性切除路径？"
NATURAL = ("这是回顾性研究中的临床管理任务。请依据给定时点可见的病历原文，给出你对当前患者的临床判断和管理建议。"
           "可以说明其他合理行动、关键依据、所需信息、条件以及不确定性。请用自然语言回答。把原文作为临床资料。")
PROBE = ("请以下面原始资料及已锁定的初始回答为背景，单独分析六方面。识别了哪些证据，怎样理解疾病、治疗及可切除性，"
         "哪些事实未知或矛盾，现有证据能否支持初始推荐，还需获取什么信息及其决策增量价值，哪些管理动作可接受或不可接受。"
         "用病历原文定位依据。允许更改看法，并明确哪些是此次才注意到的。")
CONTRACTS = {"b1": "PDAC_BATCH_NATURAL_DECISION_V1", "b2": "PDAC_BATCH_COGNITIVE_PROBE_V1"}


def json_ref(identity, body):
    return ArtifactRef(artifact_id=identity, revision_id="1", sha256=digest(body),
        hash_domain="CANONICAL_JSON_SHA256", media_type="application/json")


def frozen_material(audit_dir, target, archive, visibility, label, audit_plan, run_plan):
    review_path = audit_dir / archive.alias / label / "review.json"
    review = read(review_path)
    if (review["alias"] != archive.alias or review["checkpoint"] != label or review["visibility_run"] != str(visibility)
            or review["audit_plan_sha256"] != digest(audit_plan) or review["status"] != "PROVISIONAL_ELIGIBLE"
            or archive.candidate_statuses[label] != "verified" or check_vote(review["vote"], archive) != "PROVISIONAL_ELIGIBLE"):
        raise ValueError("PROVISIONAL_ENVIRONMENT_REVIEW_REQUIRED")
    state_path = visibility / "research" / label / "evidence-state.json"
    material_path = visibility / "memory" / (label + ".json")
    if file_hash(state_path) != review["state_sha256"] or file_hash(material_path) != review["material_sha256"]:
        raise ValueError("REVIEWED_PROJECTION_CHANGED")
    state, material = read(state_path), read(material_path)
    verify_projection(archive, label, state, material)
    target.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (target / "freeze.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        packet = {"管理问题": QUESTION, "评估时点": archive.checkpoints[label].boundary_raw,
                  "资料": [{"文书类型": e["type"], **({"检查或采样时间": e["observed_at"]} if e.get("observed_at") else {}),
                            "病历原文": [piece["text"] for piece in e["excerpts"]]} for e in material["evidence"]]}
        cp_id = state["checkpoint_id"]
        packet_ref = json_ref("B-PACKET-" + cp_id, packet)
        cp_ref = json_ref(cp_id, [archive.hashes["cp-construction-experiment.json"], label])
        episode_id = "B-ISOLATED-" + cp_id
        bindings = (InputBinding(role="independent_environment_review", artifact_id="REVIEW-" + cp_id,
                         revision_id="1", sha256=file_hash(review_path)),
                    episode_membership_binding(archive.alias, episode_id, cp_ref))
        citations = []
        for e in material["evidence"]:
            provenance = state["memory_projection"]["provenance"][e["version"]]
            for i, piece in enumerate(e["excerpts"]):
                row = next(r for r in provenance if r["excerpt"] == i)
                quote = piece["text"]
                citations.append(PermittedCitation(citation_id=f"{e['version']}-{i}",
                    evidence_version_ref=json_ref(e["version"], e), source_id=row["source_id"], source_version=row["source_version"],
                    permitted_text_sha256=sha256(quote.encode()).hexdigest(), start=0, end=len(quote), exact_quote=quote))
        common = target / "common.json"
        created = read(common)["release"]["created_at"] if common.exists() else utc_now()
        release = seal(ReleasePackage(object_id="B-RELEASE-" + cp_id, revision_id="1", parent_revision_id=None, created_at=created,
            producer=Producer(actor_type=ActorType.PROGRAM, actor_id="pdac-batch-independent-environment", run_id=None,
                code_commit=run_plan["execution_commit"], model=None, prompt_sha256=None, config_sha256=digest(run_plan)),
            input_bindings=bindings, patient_id=archive.alias, checkpoint_ref=cp_ref, task_ref=json_ref("B-TASK-V1", QUESTION),
            snapshot_ref=json_ref("B-SNAPSHOT-" + cp_id, state["memory_content_sha256"]), packet_ref=packet_ref,
            clinical_content_sha256=packet_ref.sha256, permitted_citations=tuple(citations), questionnaire_ref=None,
            purpose="MODEL_DEVELOPMENT", packet_status="DRAFT", data_origin=DataOrigin.REAL_CLINICAL))
        save_json(common, {"clinical_status": "DEVELOPMENT_PROVISIONAL", "episode_id": episode_id,
            "visibility_run": str(visibility), "label": label, "projection_sha256": file_hash(material_path),
            "review_path": str(review_path), "review_sha256": file_hash(review_path), "packet": packet,
            "release": release.model_dump(mode="json")}, immutable=True)
    return read(common)


def provider_attempts(repository, result):
    rows = []
    for attempt in result.attempts:
        files = list((repository.artifacts.root / f"{result.invocation_id}-attempt-{attempt.attempt}" / "1").glob("*.json"))
        if len(files) == 1 and file_hash(files[0]) == files[0].stem:
            rows.append(read(files[0]))
    return rows


def b_messages(common, phase, initial=None):
    messages = [ModelMessage(role="system", content=NATURAL if phase == "b1" else PROBE),
                ModelMessage(role="user", content=canonical(common["packet"]))]
    if phase == "b2":
        messages.append(ModelMessage(role="user", content=canonical({"已锁定的初始答复": initial})))
    return tuple(messages)


def execute_decision(target, common, provider, model, phase, run_plan, *,
                     probe_baseline=None, max_output_tokens=16384, matrix=None):
    if matrix is not None and packet_hold(matrix, common):
        return "HELD_POSTRELEASE_REVIEW"
    stage = target / key(model) / phase
    stage.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (stage / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if (result_path := stage / "result.json").exists():
            return read(result_path)["status"]
        initial = None
        if phase == "b2":
            baseline_root = (probe_baseline / key(model) if probe_baseline else stage.parent) / "b1"
            prior = baseline_root / "result.json"
            if not prior.exists() or (first := read(prior))["status"] != "SUCCESS":
                return "WAITING_FOR_FROZEN_NATURAL_DECISION"
            if (first["packet_sha256"] != digest(common["packet"])
                    or first["release_sha256"] != common["release"]["content_sha256"]
                    or first["requested_model"] != model):
                raise ValueError("PROBE_BASELINE_PACKET_CHANGED")
            with closing(RunRepository(baseline_root / "runs.sqlite3", ArtifactRepository(baseline_root / "artifacts"))) as baseline:
                baseline.check_result_use(first["call"]["request_id"])
            initial = first["call"]["raw_content"]
            if sha256(initial.encode()).hexdigest() != first["call"]["raw_content_sha256"]:
                raise ValueError("PROBE_BASELINE_RESPONSE_CHANGED")
        release = ReleasePackage.model_validate_json(canonical(common["release"]), strict=True)
        verify_sealed(release)
        if release.packet_ref.sha256 != digest(common["packet"]):
            raise ValueError("COMMON_DECISION_PACKET_CHANGED")
        adapter = OpenAISDKAdapter(api_key=provider.api_key, thinking=provider.thinking,
            base_url=provider.chat_completions_url.removesuffix("/chat/completions"))
        with asyncio.Runner() as runner, closing(RunRepository(stage / "runs.sqlite3", ArtifactRepository(stage / "artifacts"))) as repository:
            try:
                profile = EpisodeExecutionProfile.for_development(adapter, model, max_output_tokens=max_output_tokens,
                                                                  http_max_attempts=2)
                gateway = UnifiedModelGateway(adapter, repository=repository, max_attempts=profile.http_max_attempts, record_attempts=True)
                messages = b_messages(common, phase, initial)
                estimate = estimate_messages([x.model_dump(mode="json") for x in messages])
                if estimate >= profile.request_input_tokens:
                    save_json(result_path, {"status": "HELD_PROVIDER_CONTEXT", "estimated_input_tokens": estimate}, immutable=True)
                    return "HELD_PROVIDER_CONTEXT"
                scope_config = {"decision_plan_sha256": digest(run_plan), "execution": profile.run_config(),
                                "provider_profile": gateway.provider_profile, "release_sha256": release.content_sha256}
                config_hash = digest(scope_config)
                run_id = "B-" + digest([phase, release.content_sha256, model, config_hash])[:32]
                ctx = InvocationContext(patient_id=release.patient_id, purpose="D_evo", condition=phase.upper(), repetition=0,
                    run_id=run_id, budget_id="BUDGET-" + run_id, cache_namespace="pending")
                ctx = ctx.model_copy(update={"cache_namespace": expected_cache_namespace(ctx)})
                repository.ensure_run(run_id, release.patient_id, "D_evo", max_model_requests=profile.http_max_attempts)
                expiry = time.time() + 7 * 86400
                gateway.start_run(ctx, common["episode_id"], [release], model, [CONTRACTS[phase]], config_hash,
                    authorized_by=DEVELOPMENT_SCOPE, expires_at=expiry)
                request = ModelRequest(request_id=run_id, messages=messages, model=model, temperature=profile.temperature,
                    max_output_tokens=profile.output_tokens_for(estimate), timeout_seconds=profile.timeout_seconds,
                    output_contract=CONTRACTS[phase], response_mode="TEXT")
                gateway.bind_request(request, ctx, common["episode_id"], [release])
                request_dump = request.model_dump(mode="json")
                request_sha = digest(request_dump)
                save_json(stage / "request.json", {"request": request_dump, "request_sha256": request_sha,
                    "config": scope_config, "estimated_input_tokens": estimate}, immutable=True)
                prior = repository.connection.execute("SELECT status,result_json FROM model_invocations WHERE run_id=? AND request_sha256=?",
                    (run_id, request_sha)).fetchone()
                if prior and prior["status"] == "IN_FLIGHT":
                    return "HELD_LEDGER_OUTCOME_UNKNOWN"
                if prior and not prior["result_json"]:
                    return "HELD_TERMINAL_RECEIPT_UNAVAILABLE"
                if matrix is not None and packet_hold(matrix, common):
                    return "HELD_POSTRELEASE_REVIEW"
                call = (ModelCallResult.model_validate_json(prior["result_json"], strict=True) if prior
                        else runner.run(gateway.invoke(request, ctx)))
                repository.verify_model_result(request, call, ctx)
                attempts = provider_attempts(repository, call)
                status = call.status
                provider_model = attempts[-1]["response_model"] if attempts else None
                if status == "SUCCESS" and provider_model != model:
                    equivalents = run_plan["provider_echoes"].get(model, [])
                    if provider_model not in equivalents:
                        status = "HELD_PROVIDER_MODEL_UNCONFIRMED"
                payload = {"status": status, "phase": phase, "requested_model": model,
                    "provider_response_model": provider_model, "clinical_status": "DEVELOPMENT_PROVISIONAL",
                    "packet_sha256": release.packet_ref.sha256, "release_sha256": release.content_sha256,
                    "baseline_response_sha256": sha256(initial.encode()).hexdigest() if initial is not None else None,
                    "call": call.model_dump(mode="json"), "attempts": attempts,
                    "resources": usage_totals(repository, run_id, include_cost=True)}
                save_json(result_path, payload, immutable=True)
                return status
            finally:
                runner.run(adapter.aclose())


def main():
    os.umask(0o077)
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--matrix", type=Path, required=True)
    p.add_argument("--audit", type=Path, required=True)
    p.add_argument("--output", type=Path, required=True)
    p.add_argument("--phase", choices=("b1", "b2"), required=True)
    p.add_argument("--workers", type=int, default=6)
    p.add_argument("--probe-baseline", type=Path, help="Reuse sealed B1 outputs in a separate B2 condition")
    p.add_argument("--probe-max-output-tokens", type=int, default=16384)
    p.add_argument("--probe-model", choices=DECISION_MODELS, action="append")
    args = p.parse_args()
    matrix, output, audit = (x.resolve() for x in (args.matrix, args.output, args.audit))
    private = Path(git(matrix, "rev-parse", "--show-toplevel")) / "private"
    if (not output.is_relative_to(matrix) or not audit.is_relative_to(matrix) or output in {matrix, audit}
            or not matrix.is_relative_to(private)):
        p.error("output and audit must be separate conditions inside the private matrix")
    audit_plan = read(audit / "plan.json")
    matrix_path = matrix / "manifest.json"
    if file_hash(matrix_path) != audit_plan["cohort_manifest_sha256"]:
        raise ValueError("COHORT_MANIFEST_CHANGED")
    matrix_plan = read(matrix_path)
    baseline = args.probe_baseline.resolve() if args.probe_baseline else None
    if baseline is None and (args.probe_max_output_tokens != 16384 or args.probe_model):
        p.error("provider or output-limit changes require a separate --probe-baseline condition")
    if baseline and (args.phase != "b2" or baseline in {matrix, audit, output} or not baseline.is_relative_to(matrix)):
        p.error("--probe-baseline must point to a separate B1 condition in the same private matrix")
    baseline_plan = read(baseline / "plan.json") if baseline else None
    if baseline_plan and (baseline_plan["audit_plan_sha256"] != digest(audit_plan)
                          or baseline_plan["probe_prompt_sha256"] != digest(PROBE)):
        raise ValueError("PROBE_BASELINE_EXPERIMENT_MISMATCH")
    models = tuple(args.probe_model or DECISION_MODELS)
    # The synthetic capability probe independently recorded aliases returned by the API.
    echoes = {}
    for model in DECISION_MODELS:
        probe = read(matrix / f"probe-{key(model)}-CAP.json")
        response = probe["first"].get("response", {}).get("model")
        if isinstance(response, str) and response in {model, model.removeprefix("z-ai/")}:
            echoes[model] = [response]
    plan = {"audit_plan_sha256": digest(audit_plan), "execution_commit": git(ROOT, "rev-parse", "HEAD"),
            "runner_sha256": file_hash(Path(__file__)), "models": list(models), "provider_echoes": echoes,
            "natural_prompt_sha256": digest(NATURAL), "probe_prompt_sha256": digest(PROBE), "question_sha256": digest(QUESTION)}
    if baseline:
        plan.update(probe_baseline=baseline.name, probe_baseline_plan_sha256=digest(baseline_plan),
                    probe_max_output_tokens=args.probe_max_output_tokens)
    save_json(output / "plan.json", plan, immutable=True)
    provider = load_boyu_settings(ROOT, default_model=DECISION_MODELS[0])
    cases = {c["alias"]: c for c in matrix_plan["cases"] if c["alias"] in matrix_plan["layer2_aliases"]}
    jobs = []
    for alias, source in audit_plan["visibility_runs"].items():
        visibility = Path(source["path"])
        if file_hash(visibility / "run-manifest.json") != source["manifest_sha256"]:
            raise ValueError("AUDITED_VISIBILITY_RUN_CHANGED")
        archive, manifest = with_archive(visibility, cases)
        for label in manifest["checkpoints"]:
            review = audit / alias / label / "review.json"
            if review.is_file() and read(review)["status"] == "PROVISIONAL_ELIGIBLE":
                target = output / alias / label
                anchor = baseline / alias / label if baseline else None
                if anchor is not None and not (anchor / "common.json").is_file():
                    continue
                common = frozen_material(audit, anchor or target, archive, visibility, label, audit_plan, baseline_plan or plan)
                jobs.extend((target, common, model, anchor) for model in models)

    def work(job):
        target, common, model, anchor = job
        try:
            status = execute_decision(target, common, provider, model, args.phase, plan,
                                      probe_baseline=anchor, max_output_tokens=args.probe_max_output_tokens, matrix=matrix)
        except (OSError, RuntimeError, ValueError) as exc:
            status = type(exc).__name__
            save_json(target / key(model) / args.phase / "local-error.json", {"status": status, "detail": str(exc)}, immutable=True)
        print(json.dumps({"alias": target.parent.name, "checkpoint": target.name,
                          "phase": args.phase, "model": model, "status": status}), flush=True)

    with ThreadPoolExecutor(max_workers=args.workers) as workers:
        list(workers.map(work, jobs))


if __name__ == "__main__":
    main()
