"""Freeze and run the Episode V6 / Visibility v0.4 development matrix."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import fcntl
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory

from pancreatic_agent.episode_construction.evidence_visibility import clock_window
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE, prepare_sources, save_json
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.episode_construction.visibility_live import Archive


CONSTRUCTION = "scripts.cohort_construction.p2_checkpoint_harness.run_episode_live"
VISIBILITY = "pancreatic_agent.episode_construction.visibility_live"
MODELS = ("deepseek-v4-pro-0813", "z-ai/glm-5.3", "kimi-k3.1-pro", "qwen3.8-max")
DECISION_MODELS = MODELS[:3]
ANCHOR = MODELS[0]


def read(path):
    return json.loads(path.read_bytes())


def file_hash(path):
    return sha256(path.read_bytes()).hexdigest()


def git(code, *args):
    return subprocess.check_output(["git", "-C", str(code), *args], text=True).strip()


def key(model):
    return model.replace("/", "_")


def packet_hold(matrix, common):
    """Find a disposition for this exact clinical packet, including on reuse."""
    packet = digest(common["packet"])
    path = matrix / "audit" / "packet-holds" / (packet + ".json")
    if not path.is_file():
        return None
    receipt = read(path)
    release = common["release"]
    if (receipt["packet_sha256"] != packet or release["packet_ref"]["sha256"] != packet
            or receipt["patient"] != release["patient_id"] or receipt["status"] != "HELD_POSTRELEASE_REVIEW"):
        raise ValueError("PACKET_DISPOSITION_BINDING_INVALID")
    return receipt


def observation_window(sources, alias):
    dates = []
    for source in sources:
        for clock in source.clocks:
            value = clock.get("original_value_as_permitted") or clock.get("parsed_value")
            if (window := clock_window(value)) is not None:
                dates.extend((window.start.date(), window.end.date()))
    if not dates:
        return None
    # The observation scope indexes the delivered corpus. It cannot supply a missing CP clock.
    return {"observation_id": f"{alias}-delivery-span",
            "start": (min(dates) - timedelta(days=1)).isoformat(),
            "end": (max(dates) + timedelta(days=1)).isoformat()}


def assert_frozen_code(code, plan):
    if git(code, "rev-parse", "HEAD") != plan["execution_commit"] or git(code, "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("EXECUTION_WORKTREE_DIFFERS_FROM_FROZEN_MANIFEST")


def freeze(root, code, package, baseline_commit, historical_paths, prior_exposure_aliases=()):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    if (root / "manifest.json").exists():
        raise ValueError("MATRIX_ALREADY_FROZEN")
    index = package / "packaging/delivery_file_index.json"
    candidates = sorted(package.glob("annex/*/aliased_sources.json"))
    prior_exposure = set(prior_exposure_aliases)
    if prior_exposure - {path.parent.name for path in candidates}:
        raise ValueError("PRIOR_EXPOSURE_ALIAS_NOT_IN_DELIVERY")
    cases = []
    for path in candidates:
        alias = path.parent.name
        row = {"alias": alias, "delivery_file": str(path), "delivery_sha256": file_hash(path),
               "targeted_v04_exposure": alias in prior_exposure}
        try:
            with TemporaryDirectory(dir=root) as temp:
                _, sources, ingress = prepare_sources(path, Path(temp), authorization_basis=DEVELOPMENT_SCOPE,
                                                      expected_alias=alias)
            row.update(source_count=len(sources), source_characters=sum(len(source.text) for source in sources),
                       source_manifest=ingress["new_body_manifest"], observation_scope=observation_window(sources, alias),
                       preflight="PREPARED")
        except (OSError, ValueError, KeyError, TypeError) as exc:
            row.update(preflight="HELD", exception_type=type(exc).__name__, reason=str(exc))
        cases.append(row)
    prepared = {row["alias"] for row in cases if row["preflight"] == "PREPARED"}
    if len(prepared) > 20:
        raise ValueError("FREEZE_A_PREDECLARED_CLINICAL_SELECTION_FOR_MORE_THAN_20_CASES")
    tracked = (
        "pancreatic_agent/episode_construction", "pancreatic_agent/sequential", "pancreatic_agent/contracts/pdac_v21",
        "scripts/cohort_construction/p2_checkpoint_harness/skills", "configs", "references", CONSTRUCTION.replace(".", "/") + ".py",
        "config/model_provider.json", "config/episode_provider_capabilities.json", "pyproject.toml", "uv.lock",
    )
    files = git(code, "ls-files", "--", *tracked).splitlines()
    historical = []
    for path in historical_paths:
        if path.is_file():
            historical.append({"path": str(path), "sha256": file_hash(path)})
            continue
        snapshot = {str(p.relative_to(path)): file_hash(p) for p in sorted(path.rglob("*"))
                    if p.is_file() and not p.name.endswith(("-shm", "-wal"))}
        if not snapshot:
            raise ValueError("HISTORICAL_ARCHIVE_UNAVAILABLE")
        historical.append({"path": str(path), "file_sha256": snapshot})
    plan = {"schema_version": 1, "clinical_status": "DEVELOPMENT_PROVISIONAL",
            "baseline_commit": git(code, "rev-parse", baseline_commit), "execution_commit": git(code, "rev-parse", "HEAD"),
            "code_file_sha256": {p: file_hash(code / p) for p in files}, "python": sys.version,
            "package": str(package), "delivery_index_sha256": file_hash(index), "cases": cases,
            "cohort_selection": "All cases in the validated aliased source delivery, fixed before batch inference",
            "layer2_aliases": sorted(prepared)[:15], "layer2_selection": "Use the complete eligible delivery when it has at most 15 cases",
            "construction_version": "V6", "visibility_policy": "evidence-visibility-v0.4", "models": MODELS,
            "decision_models": DECISION_MODELS, "benchmark_construction_model": ANCHOR,
            "prior_artifacts": historical}
    assert_frozen_code(code, plan)
    save_json(root / "manifest.json", plan, immutable=True)
    print(f"Frozen {len(cases)} cases, {len(prepared)} passed ingress", flush=True)


def run_stage(code, stage, model, module, args):
    stage.mkdir(mode=0o700, exist_ok=True, parents=True)
    with (stage / "lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = stage / "receipt.json"
        if result.exists():
            return read(result)
        output = stage / "runs"
        if output.exists():
            raise ValueError("STAGE_INTERRUPTED_REQUIRES_LEDGER_RECONCILIATION")
        env = {**os.environ, "PDAC_CP_CONSTRUCTION_EXPERIMENT": "1", "PYTHONUNBUFFERED": "1"}
        env.pop("PYTHONPATH", None)
        command = [sys.executable, "-m", module, *map(str, args), "--model", model, "--output", str(output)]
        # The child dies with an interrupted terminal group. An incomplete stage is never blindly replayed.
        with (stage / "process.log").open("xb") as log:
            exit_code = subprocess.run(command, cwd=code, env=env, stdout=log,
                                       stderr=subprocess.STDOUT, check=False).returncode
        paths = list(output.iterdir()) if output.is_dir() else []
        row = {"command": command, "model": model, "exit_code": exit_code,
               "run_dir": str(paths[0]) if len(paths) == 1 else None}
        save_json(result, row, immutable=True)
        return row


def stage_directory(root, lane, alias, model):
    return root / lane / alias / key(model)


def visibility(root, code, case, model, archive, lane):
    stage = stage_directory(root, lane, case["alias"], model) / "visibility"
    args = ["--archive", archive, "--execute"]
    if case["observation_scope"]:
        scope = root / "observation" / (case["alias"] + ".json")
        if read(scope) != case["observation_scope"]:
            raise ValueError("OBSERVATION_WINDOW_CHANGED")
        args.extend(("--observation-scope", scope))
    return run_stage(code, stage, model, VISIBILITY, args)


def run_cell(root, code, plan, case, model, lane):
    alias = case["alias"]
    anchor_stage = stage_directory(root, "a1", alias, ANCHOR)
    if lane == "a2" and model == ANCHOR:
        raise ValueError("A2_ANCHOR_IS_MEASURED_BY_A1")
    if lane == "a1":
        delivery = Path(case["delivery_file"])
        if file_hash(delivery) != case["delivery_sha256"]:
            raise ValueError("DELIVERY_CHANGED")
        stage = stage_directory(root, "a1", alias, model) / "construction"
        receipt = run_stage(code, stage, model, CONSTRUCTION,
                            ["--profile", "development", "--patient", alias, "--package", plan["package"]])
    else:
        path = anchor_stage / "construction/receipt.json"
        if not path.is_file():
            return "WAITING_FOR_PREDECLARED_ANCHOR"
        receipt = read(path)
    if receipt["exit_code"] != 0 or receipt["run_dir"] is None:
        return "CONSTRUCTION_FAILED"
    archive = Path(receipt["run_dir"])
    bound = Archive(archive)
    if bound.alias != alias or bound.ingress["delivery_file_sha256"] != case["delivery_sha256"]:
        raise ValueError("CONSTRUCTION_ARCHIVE_DOES_NOT_MATCH_FROZEN_PATIENT")
    receipt = visibility(root, code, case, model, archive, lane)
    return "MATERIALIZED" if receipt["exit_code"] == 0 else "VISIBILITY_PARTIAL_OR_FAILED"


def execute(root, code, lane, models, workers):
    plan = read(root / "manifest.json")
    assert_frozen_code(code, plan)
    if file_hash(Path(plan["package"]) / "packaging/delivery_file_index.json") != plan["delivery_index_sha256"]:
        raise ValueError("DELIVERY_INDEX_CHANGED")
    cases = [case for case in plan["cases"] if case["preflight"] == "PREPARED"]
    (root / "observation").mkdir(exist_ok=True, mode=0o700)
    for case in cases:
        if case["observation_scope"]:
            path = root / "observation" / (case["alias"] + ".json")
            if not path.exists():
                save_json(path, case["observation_scope"], immutable=True)
    if lane == "a2":
        models = [model for model in models if model != ANCHOR]

    def work(pair):
        case, model = pair
        alias = case["alias"]
        status = "HELD_LOCAL_DISK_CAPACITY"
        try:
            if shutil.disk_usage(root).free > 512 * 1024 ** 2:
                status = run_cell(root, code, plan, case, model, lane)
        except Exception as exc:
            status = f"{type(exc).__name__}: {exc}"
        print(json.dumps({"lane": lane, "alias": alias, "model": model, "status": status}, ensure_ascii=False), flush=True)

    with ThreadPoolExecutor(max_workers=workers) as executor:
        list(executor.map(work, ((case, model) for case in cases for model in models)))


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--root", type=Path, required=True)
    parser.add_argument("--code", type=Path, required=True)
    subs = parser.add_subparsers(dest="command", required=True)
    freeze_cmd = subs.add_parser("freeze")
    freeze_cmd.add_argument("--package", type=Path, required=True)
    freeze_cmd.add_argument("--baseline-commit", required=True)
    freeze_cmd.add_argument("--archive", type=Path, action="append", default=[])
    freeze_cmd.add_argument("--prior-exposure-alias", action="append", default=[],
                            help="Repeat for cases previously exposed to targeted v0.4 development")
    for lane in ("a1", "a2"):
        p = subs.add_parser(lane)
        p.add_argument("--model", choices=MODELS, action="append")
        p.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()
    private = Path(__file__).resolve().parents[3] / "private"
    root = args.root.resolve()
    if root == private or not root.is_relative_to(private):
        parser.error("--root must be beneath the workspace private directory")
    code = args.code.resolve()
    if args.command == "freeze":
        freeze(root, code, args.package.resolve(), args.baseline_commit, [p.resolve() for p in args.archive],
               args.prior_exposure_alias)
    else:
        execute(root, code, args.command, args.model or MODELS, args.workers)


if __name__ == "__main__":
    main()
