"""Run the PDAC R1b mechanism comparison, or verify its local evidence scope."""

import argparse
import json
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import httpx

from pancreatic_agent.clinical_context import render_time
from pancreatic_agent.evidence_memory import collect_evidence, render_evidence
from pancreatic_agent.evidence_tools import (
    MAX_TOOL_ROUNDS,
    TOOL_GUIDANCE,
    EvidenceRetrieval,
)
from pancreatic_agent.natural_decision import (
    MODEL_PARAMETERS,
    TIMEOUT,
    decide,
    write_private_json,
)
from pancreatic_agent.sequential_environment import Environment, EnvironmentError
from scripts.cohort_construction.model_api import load_boyu_settings

ROOT = Path(__file__).resolve().parents[1]
CONDITIONS = ("natural-with-retrieval", "e-single", "e-sequential")
RENDERER_PAIR = ("r1a-json", "r1a1-text")


def _scope(environment, snapshots):
    return {
        "patient": environment.patient,
        "episode_sha256": environment.episode_sha256,
        "checkpoint_permissions": {label: view.permission_sha256 for label, view in snapshots.items()},
    }


def _release_for(scope, declaration, endpoint):
    if not isinstance(declaration, dict) or any(
        declaration.get(key) != value for key, value in {
            "provider": "boyu", "endpoint": endpoint, "model": MODEL_PARAMETERS["model"],
        }.items()
    ):
        return None
    cases = declaration.get("episodes")
    if not isinstance(cases, list):
        return None
    for entry in cases:
        if not isinstance(entry, dict) or any(
            entry.get(key) != scope[key] for key in ("patient", "episode_sha256")
        ):
            continue
        permissions = entry.get("checkpoint_permissions")
        references = ("deidentification_review", "provider_authorization")
        if (
            isinstance(permissions, dict)
            and all(permissions.get(cp) == digest for cp, digest in scope["checkpoint_permissions"].items())
            and all(isinstance(entry.get(key), str) and entry[key].strip() for key in references)
        ):
            return {key: entry[key] for key in references}
    return None


def _condition(condition, environment, snapshots, prompts, send, directory):
    directory.mkdir(mode=0o700)
    decision_prompt, evidence_prompt = prompts
    previous, parent = [], None
    failures = 0
    for label, current in snapshots.items():
        cp_dir = directory / label
        cp_dir.mkdir(mode=0o700)
        retrieval = None
        if condition in RENDERER_PAIR:
            context = environment.full_input(label)
            user = None if condition == "r1a-json" else _history(current)
            result = decide(context, decision_prompt, send, cp_dir, user_content=user)
        else:
            if condition == CONDITIONS[0]:
                result, user, sources = None, _history(current), current.sources
            else:
                sequential = condition == "e-sequential"
                if sequential:
                    current = environment.checkpoint(label, state_predecessor=parent) if parent else current
                memory, error = collect_evidence(
                    current, previous, incremental=parent is not None,
                    prompt=evidence_prompt + "\n\n" + TOOL_GUIDANCE,
                    send=send, directory=cp_dir,
                )
                if sequential and error is None:
                    previous, parent = memory, label
                result = {"output": None, "technical_error": error, "stage": "evidence"} if error else None
                user = f"{render_time(current.decision_time)}\n\n已记录的临床证据\n\n{render_evidence(memory)}"
                sources = [entry.source for entry in memory]
            if result is None:
                retrieval = EvidenceRetrieval(current, sources)
                result = decide(
                    None, decision_prompt + "\n\n" + TOOL_GUIDANCE, send, cp_dir,
                    user_content=user, retrieval=retrieval,
                )
        write_private_json(cp_dir / "result.json", {
            "condition": condition, "environment": current.audit, **result,
            "decision_tool_calls": retrieval.calls if retrieval is not None else 0,
        })
        failures += result["output"] is None
        print(environment.patient, condition, label,
              result["output"]["mode"] if result["output"] else "TECHNICAL_ERROR", flush=True)
    return failures


def _history(current):
    return render_time(current.decision_time) + "\n\n许可病历原文\n\n" + current.render_history()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("runs", type=Path, nargs="+", help="Layer 1 Visibility runs")
    parser.add_argument("--archive", type=Path, help="Relocated archive for one Episode")
    parser.add_argument("--through", help="Replay a prefix ending at this CP in one Episode")
    parser.add_argument("--output", required=True, type=Path, help="New directory below private/")
    parser.add_argument("--execute", type=Path, metavar="RELEASE_JSON", help="Scoped de-identification and provider authorization record")
    arms = parser.add_mutually_exclusive_group()
    arms.add_argument("--condition", choices=CONDITIONS, action="append")
    arms.add_argument("--compare-renderers", action="store_true", help="Matched legacy JSON and clinical text requests with the frozen R1a prompt, without retrieval")
    args = parser.parse_args(argv)
    if (args.archive or args.through) and len(args.runs) != 1:
        parser.error("--archive and --through require one Episode")
    output = args.output.resolve()
    if not any(part.name == "private" for part in output.parents):
        parser.error("--output must be below private/")

    conditions = RENDERER_PAIR if args.compare_renderers else tuple(dict.fromkeys(args.condition or CONDITIONS))
    try:
        settings = load_boyu_settings(ROOT) if args.execute else None
        endpoint = settings.chat_completions_url if settings else None
        release_bytes = args.execute.read_bytes() if args.execute else None
        declaration = json.loads(release_bytes) if release_bytes is not None else None
        prompt_files = ("config/pdac-r1a-system.md", "config/pdac-r1b-evidence.md")
        prompts = tuple((ROOT / name).read_text(encoding="utf-8") for name in prompt_files)
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        output.mkdir(mode=0o700)
        prepared, episodes = [], []
        for i, run in enumerate(args.runs, 1):
            record = {"directory": f"episode-{i:02d}", "source_run": str(run.resolve())}
            try:
                environment = Environment(run, archive=args.archive)
                order = environment.order
                if args.through:
                    order = order[:order.index(args.through) + 1]
                if not order:
                    raise EnvironmentError("No runnable CPs")
                snapshots = {label: environment.snapshot(label) for label in order}
            except (OSError, ValueError) as exc:
                record.update(status="ENVIRONMENT_ERROR", error=str(exc))
            else:
                scope = _scope(environment, snapshots)
                release = _release_for(scope, declaration, endpoint) if settings else None
                status = "RELEASE_VERIFIED" if release else "RELEASE_UNVERIFIED" if settings else "OFFLINE_VERIFIED"
                record.update(**scope, order=order, checkpoint_statuses=environment.checkpoints,
                              status=status, release=release)
                if release:
                    prepared.append((record, environment, snapshots))
            episodes.append(record)
            print(record.get("patient", record["directory"]), record["status"], flush=True)
        write_private_json(output / "run.json", {
            "started_at_utc": datetime.now(UTC).isoformat(), "conditions": conditions,
            "provider": "boyu" if settings else None, "endpoint": endpoint,
            "release_sha256": sha256(release_bytes).hexdigest() if release_bytes is not None else None,
            "request_parameters": MODEL_PARAMETERS, "timeout_seconds": TIMEOUT.as_dict(),
            "tool_round_limit": MAX_TOOL_ROUNDS,
            "prompt_sha256": {name: sha256(prompt.encode()).hexdigest() for name, prompt in zip(prompt_files, prompts)},
            "code_sha256": {name: sha256((ROOT / name).read_bytes()).hexdigest() for name in (
                "pancreatic_agent/sequential_environment.py", "pancreatic_agent/clinical_context.py",
                "pancreatic_agent/natural_decision.py", "pancreatic_agent/evidence_tools.py",
                "pancreatic_agent/evidence_memory.py", "scripts/run_pdac_r1b.py",
            )},
            "episodes": episodes,
        })
        failures = sum(row["status"] not in {"OFFLINE_VERIFIED", "RELEASE_VERIFIED"} for row in episodes)
        for record, environment, snapshots in prepared:
            base = output / record["directory"]
            base.mkdir(mode=0o700)
            deltas = base / "environment"
            deltas.mkdir(mode=0o700)
            parent = None
            for label, snapshot in snapshots.items():
                view = environment.checkpoint(label, state_predecessor=parent) if parent else snapshot
                write_private_json(deltas / f"{label}.json", {
                    "permission_sha256": snapshot.permission_sha256,
                    "decision_time": view.decision_time,
                    "audit": view.audit,
                    "delta": view.model_input(),
                })
                parent = label
            with httpx.Client(
                headers={"Authorization": "Bearer " + settings.api_key},
                timeout=TIMEOUT, follow_redirects=False, trust_env=False,
            ) as client:
                for condition in conditions:
                    failures += _condition(
                        condition, environment, snapshots, prompts,
                        lambda payload: client.post(endpoint, json=payload), base / condition,
                    )
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(2, f"R1b: {type(exc).__name__}\n")
    return int(failures > 0)


if __name__ == "__main__":
    raise SystemExit(main())
