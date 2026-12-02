from __future__ import annotations

import argparse
import hashlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256
from pancreatic_agent.sequential.development import (
    DevelopmentReplaySettings,
    DevelopmentTransitionRunner,
)
from pancreatic_agent.sequential.episode_harness import EpisodeHarness
from pancreatic_agent.sequential.model_gateway import OpenAISDKAdapter
from pancreatic_agent.sequential.persistence import ArtifactRepository, RunRepository
from scripts.cohort_construction.model_api import load_boyu_settings
from scripts.cohort_construction.p2_checkpoint_harness.export_research_contract import (
    adapt_frozen_run,
    load_delivery_case,
)


def _load(path: Path) -> dict[str, Any]:
    value = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(value, dict):
        raise TypeError("JSON_OBJECT_REQUIRED:" + str(path))
    return value


def _write_private(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(canonical_json(value) + "\n", encoding="utf-8")
    os.chmod(path, 0o600)


def _safe_error(exc: Exception, api_key: str | None) -> str:
    message = f"{type(exc).__name__}: {exc}"
    if api_key:
        message = message.replace(api_key, "[REDACTED]")
    return message[:1000]


def _execution_provenance(migration_report: Path, report: dict[str, Any], *,
                          repository_root: Path | None = None) -> dict[str, Any]:
    root = repository_root if repository_root is not None else Path(__file__).resolve().parents[3]
    paths: set[Path] = set()
    for relative in ("pancreatic_agent/sequential", "pancreatic_agent/contracts/pdac_v21"):
        paths.update(path for path in (root / relative).rglob("*")
                     if path.is_file() and path.suffix in {".py", ".json"})
    package = root / "scripts/cohort_construction/p2_checkpoint_harness"
    for pattern in ("*.py", "stages/*.py", "tools/*.py"):
        paths.update(package.glob(pattern))
    for relative in ("pyproject.toml", "scripts/cohort_construction/model_api.py"):
        path = root / relative
        if path.is_file():
            paths.add(path)
    hashes = {str(path.relative_to(root)): hashlib.sha256(path.read_bytes()).hexdigest()
              for path in sorted(paths)}
    try:
        head = subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=root, stderr=subprocess.DEVNULL,
            timeout=10).decode().strip()
        dirty = bool(subprocess.check_output(
            ["git", "--no-optional-locks", "status", "--porcelain", "--", *hashes],
            cwd=root, stderr=subprocess.DEVNULL, timeout=10))
    except (OSError, subprocess.CalledProcessError, subprocess.TimeoutExpired):
        head, dirty = None, None
    return {
        "execution": {
            "git_head": head,
            "working_tree_dirty": dirty,
            "source_file_sha256": hashes,
            "source_tree_sha256": canonical_sha256(hashes),
        },
        "migration_input": {
            "code_commit": report["code_commit"],
            "report_byte_sha256": hashlib.sha256(migration_report.read_bytes()).hexdigest(),
        },
    }


def prepare_development_transition(delivery_root: Path, migration_report: Path,
                                   case_id: str, transition_id: str):
    report = _load(migration_report)
    execution_provenance = _execution_provenance(migration_report, report)
    case_report = next(
        item for item in report["cases"] if item.get("case_id") == case_id)
    if case_report.get("development_replay_status") != "PASS":
        raise ValueError("CASE_NOT_DEVELOPMENT_REPLAYABLE")
    run, _ = load_delivery_case(
        delivery_root / case_id,
        created_at=report["created_at"],
        code_commit=report["code_commit"],
        data_origin=report["data_origin"],
    )
    exported = adapt_frozen_run(run, run.get("exact_sources"), report["policy_versions"])
    harness = EpisodeHarness(exported)
    episodes = harness.get_episodes(case_id)
    matches = [
        (episode, transition)
        for episode in episodes
        for transition in harness.get_transitions(episode.episode_id)
        if transition.transition_id == transition_id
    ]
    if len(matches) != 1:
        raise ValueError("SELECTED_TRANSITION_NOT_UNIQUE_IN_CASE")
    episode, transition = matches[0]
    frozen_path = (migration_report.parent / case_id / "transitions" /
                   (transition_id + ".json"))
    frozen = _load(frozen_path)
    if frozen != transition.model_dump(mode="json"):
        raise ValueError("REBUILT_TRANSITION_DIFFERS_FROM_FROZEN_R2")
    delta = harness.get_evidence_delta(transition_id)
    before_release, before_packet = harness.development_release(
        transition.from_checkpoint_ref.artifact_id)
    after_release, after_packet = harness.development_release(
        transition.to_checkpoint_ref.artifact_id)
    preflight = {
        "format": "pdac-development-transition-preflight-1.0.0",
        "status": "PASS" if transition.mechanical_receipt.status == "PASS" else "REVIEW_REQUIRED",
        "case_id": case_id,
        "data_origin": run["data_origin"],
        "execution_provenance": execution_provenance,
        "episode_id": episode.episode_id,
        "transition_id": transition_id,
        "transition_content_sha256": transition.content_sha256,
        "frozen_transition_sha256": canonical_sha256(frozen),
        "reconstruction_matches_frozen_r2": True,
        "before_checkpoint_id": transition.from_checkpoint_ref.artifact_id,
        "after_checkpoint_id": transition.to_checkpoint_ref.artifact_id,
        "before_citation_count": len(before_release.permitted_citations),
        "after_citation_count": len(after_release.permitted_citations),
        "before_packet_sha256": before_packet["packet_sha256"],
        "after_packet_sha256": after_packet["packet_sha256"],
        "candidate_clinical_delta_count": len(delta.deltas),
        "candidate_processing_delta_count": len(delta.processing),
        "candidate_pending_delta_count": len(delta.pending),
        "formal_analysis_eligibility": transition.analysis_eligibility,
        "independent_review_status": "NOT_REVIEWED",
    }
    return harness, episode, transition, preflight


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Replay one r61 candidate transition with four base calls and bounded quote-only repairs.")
    parser.add_argument("--delivery-root", type=Path, required=True)
    parser.add_argument("--migration-report", type=Path, required=True)
    parser.add_argument("--case-id", required=True)
    parser.add_argument("--transition-id", required=True)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--run-id")
    parser.add_argument("--model")
    parser.add_argument("--authorization-ref", help="Approved clinical development run authorization reference")
    parser.add_argument("--authorization-expires-at", type=float, help="Approval expiry as Unix time")
    parser.add_argument("--max-output-tokens", type=int, default=6000)
    parser.add_argument("--timeout-seconds", type=float, default=300)
    parser.add_argument("--inter-request-delay-seconds", type=float, default=5)
    parser.add_argument("--preflight-only", action="store_true")
    args = parser.parse_args(argv)
    repository = None
    api_key = None
    requested_model = args.model
    output_created = False
    execution_provenance = None
    try:
        harness, episode, transition, preflight = prepare_development_transition(
            args.delivery_root, args.migration_report, args.case_id, args.transition_id)
        execution_provenance = preflight["execution_provenance"]
        if args.preflight_only:
            print(canonical_json(preflight))
            return 0 if preflight["status"] == "PASS" else 2
        if preflight["status"] != "PASS":
            raise ValueError("DEVELOPMENT_TRANSITION_NOT_MECHANICALLY_REPLAYABLE")
        if args.output_dir.exists():
            raise ValueError("OUTPUT_MUST_BE_NEW_DIRECTORY:" + str(args.output_dir))
        args.output_dir.mkdir(parents=True, mode=0o700)
        output_created = True
        os.chmod(args.output_dir, 0o700)
        _write_private(args.output_dir / "preflight.json", preflight)
        provider = load_boyu_settings()
        api_key = provider.api_key
        model = args.model or provider.model
        requested_model = model
        run_id = args.run_id or "DEV-" + args.case_id + "-" + args.transition_id.removeprefix("TRANS-")[:16]
        repository = RunRepository(
            args.output_dir / "runs.sqlite3",
            ArtifactRepository(args.output_dir / "artifacts"))
        settings = DevelopmentReplaySettings(
            run_id=run_id,
            patient_id=args.case_id,
            episode_id=episode.episode_id,
            model=model,
            system_version="PDAC21-episode-harness-development-1.0.0",
            memory_policy_version="PDAC21-development-memory-1.0.0",
            code_commit=execution_provenance["execution"]["git_head"],
            execution_provenance=execution_provenance,
            authorization_ref=args.authorization_ref,
            authorization_expires_at=args.authorization_expires_at,
            provider_thinking=provider.thinking,
            provider_fresh_client_per_request=True,
            max_output_tokens=args.max_output_tokens,
            timeout_seconds=args.timeout_seconds,
            inter_request_delay_seconds=args.inter_request_delay_seconds,
            max_model_requests=6,
        )
        base_url = provider.chat_completions_url.removesuffix("/chat/completions")
        adapter = OpenAISDKAdapter(
            api_key=provider.api_key, base_url=base_url, thinking=provider.thinking,
            fresh_client_per_request=True)
        result = DevelopmentTransitionRunner(harness, settings, repository, adapter).execute(
            args.transition_id)
        _write_private(args.output_dir / "development_receipt.json", result.receipt)
        _write_private(args.output_dir / "critic_input_preparation.json", result.critic_input_preparation)
        _write_private(args.output_dir / "run_summary.json", {
            "format": "pdac-development-transition-run-summary-1.0.0",
            "status": "COMPLETED",
            "run_id": run_id,
            "case_id": args.case_id,
            "transition_id": args.transition_id,
            "requested_model": model,
            "execution_provenance": execution_provenance,
            "provider_thinking": provider.thinking,
            "provider_fresh_client_per_request": True,
            "inter_request_delay_seconds": args.inter_request_delay_seconds,
            "logical_model_call_count": result.receipt["logical_model_call_count"],
            "base_stage_call_count": result.receipt["base_stage_call_count"],
            "local_quote_repair_call_count": result.receipt["local_quote_repair_call_count"],
            "local_programmatic_update_type_repair_count": result.receipt[
                "local_programmatic_update_type_repair_count"],
            "provider_invocation_count": result.receipt["provider_invocation_count"],
            "cache_hit_count": result.receipt["cache_hit_count"],
            "usage": result.receipt["usage"],
            "decision_completeness_statuses": result.receipt["decision_completeness_statuses"],
            "critic_model_called": False,
            "clinical_evaluation_created": False,
            "independent_review_status": "NOT_REVIEWED",
            "formal_analysis_eligibility": transition.analysis_eligibility,
            "temporal_availability_check": "REVIEW_REQUIRED",
        })
        print(canonical_json(_load(args.output_dir / "run_summary.json")))
        return 0
    except Exception as exc:  # noqa: BLE001 - CLI boundary writes a sanitized failure receipt.
        failure = {
            "format": "pdac-development-transition-failure-1.0.0",
            "status": "FAILED",
            "case_id": args.case_id,
            "transition_id": args.transition_id,
            "requested_model": requested_model,
            "execution_provenance": execution_provenance,
            "error": _safe_error(exc, api_key),
            "completion_receipt_created": False,
            "critic_model_called": False,
            "clinical_evaluation_created": False,
            "independent_review_status": "NOT_REVIEWED",
        }
        if output_created:
            _write_private(args.output_dir / "failure_receipt.json", failure)
        print(canonical_json(failure), file=sys.stderr)
        return 2
    finally:
        if repository is not None:
            repository.close()


if __name__ == "__main__":
    raise SystemExit(main())
