"""Configuration and frozen Natural Decision inputs shared by Track B stages."""

from hashlib import file_digest
import json
from pathlib import Path

from scripts.cohort_construction.natural_decision_probe.evidence import NeedsReview
from scripts.cohort_construction.natural_decision_probe.runner import (
    _verify_original, _verify_original_transport, decision_issues,
)

from ..pairwise_evolution_pilot.analysis import read_json
from ..pairwise_evolution_pilot.execution import freeze_file, load_prompts, prompt_for, write_text
from ..pairwise_evolution_pilot.inputs import PLAN, byte_sha, load_cells

HERE = Path(__file__).resolve().parent
BASE_COMMIT = "8a445a07475f02fe62d3783513f74812b7f4d0b2"
DEVELOPMENT = ("SCALE-05", "SCALE-09")
HELDOUT = tuple(PLAN["heldout"])
MODELS = (PLAN["solver"], PLAN["challenger"])
GROUPS = (*PLAN["groups"], "Trajectory-directed")
FOCUS = "CF-L-05-CP06-04"
BINDING_REGRESSION = "CF-L-05-CP07-03"
ISSUE_LABELS = dict(zip(("A", "B"), MODELS, strict=True))


def file_sha(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def prompts_and_skill():
    system, skill, prompts = load_prompts()
    for path in sorted((HERE / "prompts").glob("*.md")):
        role = path.stem
        text = path.read_text(encoding="utf-8")
        prompts[role] = text if role == "evolver" else f'{text}\n\n{prompts["guidelines"]}'
    return system, skill, prompts


def prepare(source, historical, out, system, skill, routes):
    archived = read_json(historical / "freeze/experiment.json")
    snapshot, review = source / PLAN["snapshot"], historical / "audit-review.json"
    if (archived["archive_sha256"] != file_sha(snapshot)
            or archived["adjudication_sha256"] != file_sha(review)
            or archived["decision_system_sha256"] != byte_sha(system.encode())
            or archived["decision_skill_sha256"] != byte_sha(skill.encode())
            or archived["routes"] != routes):
        raise NeedsReview("TRACK_B_HISTORICAL_FREEZE_MISMATCH")
    cells = load_cells(snapshot, source / "episode-harness-autonomous-20261212", review, patients=DEVELOPMENT)
    trajectories, hashes = {}, {}
    historical_strategies = {}
    for patient, cell in cells.items():
        expected = archived["cohort"][patient]
        if (expected["eligible_order"] != cell.order or expected["scope"] != cell.scope
                or expected["frozen_sha256"] != cell.frozen_sha256):
            raise NeedsReview("TRACK_B_HISTORICAL_CELL_MISMATCH")
        trajectories[patient], hashes[patient] = {}, {}
        for model in MODELS:
            path = historical / "generation0" / patient / model / "trajectory.json"
            run, metadata = read_json(path), read_json(path.with_name("run.json"))
            if (run["run_key"] != model or any(run.get(key) != value for key, value in metadata.items())
                    or run.get("visibility_prefix") or run.get("transport_resume")):
                raise NeedsReview("TRACK_B_ORIGINAL_RUN_METADATA_MISMATCH")
            _verify_original(run, cell.turns, system)
            _verify_original_transport(path, run["checkpoints"])
            for row, turn in zip(run["checkpoints"], cell.turns, strict=True):
                if decision_issues(row["raw_output"], turn["source_index"], action_ids=True) != (
                    row["decision"], row["contract_issues"],
                ):
                    raise NeedsReview("TRACK_B_ORIGINAL_DECISION_PARSE_MISMATCH")
            if (run["branch"] != "ORIGINAL" or run["decision_contract"] != "v2" or run["status"] != "COMPLETE"
                    or run["route"] != routes[model] or run["scope"] != cell.scope):
                raise NeedsReview("TRACK_B_TRAJECTORY_NOT_ORIGINAL")
            trajectories[patient][model] = run
            hashes[patient][model] = {"sha256": file_sha(path), "request_count": len(run["checkpoints"])}
    for group in PLAN["groups"]:
        root = historical / "strategies" / group
        entry = read_json(root / "strategy.json")
        skill_sha = file_sha(root / "Decision-Skill.md")
        if skill_sha != entry["skill_sha256"] or skill_sha != read_json(historical / "strategy-lock.json")[group]:
            raise NeedsReview("TRACK_B_HISTORICAL_SKILL_MISMATCH")
        historical_strategies[group] = entry["skill_sha256"]
    freeze_file(out / "freeze" / "inputs.json", {
        "version": "0.2", "base_commit": BASE_COMMIT, "historical_experiment_sha256": file_sha(
            historical / "freeze/experiment.json"), "original_archive_sha256": archived["archive_sha256"],
        "v01_generation0": hashes, "cohort": {key: cell.order for key, cell in cells.items()},
        "historical_skill_sha256": historical_strategies, "solver": PLAN["solver"], "evolver": PLAN["evolver"],
        "base_skill_sha256": byte_sha(skill.encode()), "decision_system_sha256": byte_sha(system.encode()),
        "groups": GROUPS, "strategy_update_limit": 1, "max_strategies": PLAN["max_strategies"],
        "heldout_patients": HELDOUT, "routes": routes,
    })
    write_text(out / "freeze" / "decision.system.txt", system)
    write_text(out / "freeze" / "decision-skill.md", skill)
    return cells, trajectories


def seal_prompts(out, prompts, roles):
    for role in roles:
        write_text(out / "freeze" / f"{role}.prompt.md", prompt_for(prompts, role))


def load_work(out, *, required):
    return {name: read_json(out / f"{name}.json") for name in required}


def log(message):
    print(message, flush=True)
