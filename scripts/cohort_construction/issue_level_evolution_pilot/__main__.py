"""Execute the fixed Track B Issue-level Contrastive Evolution Pilot v0.2."""

import argparse
import fcntl
from pathlib import Path
import secrets

from pancreatic_agent.episode_construction.runtime import digest
from scripts.cohort_construction.natural_decision_probe.evidence import NeedsReview
from scripts.cohort_construction.natural_decision_probe.runner import private_path

from ..pairwise_evolution_pilot.__main__ import run_jobs
from ..pairwise_evolution_pilot.analysis import read_json
from ..pairwise_evolution_pilot.execution import Gateway, freeze_file, routes_for_plan
from ..pairwise_evolution_pilot.inputs import byte_sha
from .alignment import align
from .evidence import Timeline
from .issues import discover, verify_issue
from .learning import evolve, feedback_sets
from .legacy import binding_audit, import_comparisons, repetitions
from .replay import replay
from .study import GROUPS, file_sha, load_work, log, prepare, prompts_and_skill, seal_prompts
from .track_a import DiagnosticCase, Snapshot, comparable_diagnostic_input


def development(timelines, trajectories, out, gateway, workers):
    def analyze(patient):
        result = discover(timelines[patient], trajectories[patient], gateway, out / "analyzer" / patient)
        log(f"ISSUES {patient} {result['status']} {len(result['issues'])}")
        return result

    issues = run_jobs(analyze, timelines, workers)
    freeze_file(out / "issue-results.json", issues)

    def verify(job):
        patient, row = job
        result = verify_issue(timelines[patient], trajectories[patient], row, gateway,
                              out / "verification" / row["id"])
        log(f"VERIFY {row['id']} {result['status']}")
        return result

    checks = run_jobs(verify, [(row["patient"], issue) for row in issues for issue in row["issues"]], workers)
    freeze_file(out / "issue-verification.json", {row["id"]: row for row in checks})


def development_inputs(args, root, out, snapshot, authority, system, skill, routes):
    cells, trajectories = prepare(args.source_private, args.v01, root, system, skill, routes)
    archived = {patient: Timeline(cell) for patient, cell in cells.items()}
    revised, audits, attestation = {}, {}, {}
    for patient, timeline in archived.items():
        case, audit = snapshot.development_audit(timeline.cell, timeline)
        revised[patient] = Timeline(DiagnosticCase(timeline.cell, case, audit))
        audits[patient] = audit
        if snapshot.sha != authority.sha:
            current, current_audit = authority.development_audit(timeline.cell, timeline)
            equivalent_audit = [{key: value for key, value in row.items() if key != "revised_user_sha256"}
                                for row in audit] == [
                {key: value for key, value in row.items() if key != "revised_user_sha256"} for row in current_audit
            ]
            licenses = comparable_diagnostic_input(case, timeline.order)
            if not equivalent_audit or licenses != comparable_diagnostic_input(current, timeline.order):
                raise NeedsReview("TRACK_B_DIAGNOSTIC_RELEASE_CHANGED_CLINICAL_CONTENT")
            attestation[patient] = {"matching_checkpoint_rulings": len(audit),
                                    "licensed_projection_sha256": digest(licenses),
                                    "revised_user_byte_equality_claimed": False}
        log(f"DEVELOPMENT_SCOPE {patient} {sum(r['learning_prefix_eligible'] for r in audit)}/{len(audit)}")
    freeze_file(out / "development-source-audit.json", {"snapshot_sha256": snapshot.sha, "audits": audits})
    if attestation:
        freeze_file(out / "diagnostic-version-bridge.json", {"diagnostic_sha256": snapshot.sha,
                                                             "active_sha256": authority.sha,
                                                             "cases": attestation})
    comparisons, repaired = import_comparisons(args.v01, archived, trajectories, audits, routes)
    freeze_file(out / "comparator-results.json", comparisons)
    freeze_file(out / "binding-regression.json", binding_audit(comparisons, repaired))
    freeze_file(out / "identical-input-repeats.json", repetitions(comparisons))
    log(f"ARCHIVE {len(comparisons)} comparisons and {len(repaired)} repaired bindings")
    return revised, trajectories, audits, comparisons


def evolution(timelines, trajectories, audits, comparisons, skill, out, gateway, workers, snapshot_sha):
    prior = load_work(out, required=("issue-results", "issue-verification"))
    issues, verification = prior["issue-results"], prior["issue-verification"]
    feedback, traces = feedback_sets(trajectories, audits, comparisons, issues, verification)
    for group in GROUPS:
        freeze_file(out / "strategies" / group / "eligible-feedback.json", feedback[group])
    by_patient = {row["patient"]: row["issues"] for row in issues}

    def job(entry):
        if entry in GROUPS:
            return evolve(entry, skill, feedback[entry], traces[entry], gateway, out)
        result = align(timelines[entry], trajectories[entry], [row for row in comparisons if row["patient"] == entry],
                       by_patient[entry], verification, gateway, out / "alignment" / entry)
        log(f"ALIGN {entry} {result['status']} {len(result['judgments'])}")
        return entry, result

    results = dict(run_jobs(job, [*GROUPS, *timelines], workers))
    freeze_file(out / "alignment-results.json", [results[patient] for patient in timelines])
    freeze_file(out / "strategy-lock.json", {"track_a_manifest_sha256": snapshot_sha,
                                            "skills": {group: results[group]["skill_sha256"] for group in GROUPS}})


def lock_and_replay(root, out, snapshot, system, skill, gateway, workers):
    frozen = read_json(root / "freeze" / "inputs.json")
    lock = read_json(out / "strategy-lock.json")
    if (frozen["decision_system_sha256"] != byte_sha(system.encode())
            or frozen["base_skill_sha256"] != byte_sha(skill.encode())
            or lock["track_a_manifest_sha256"] != snapshot.sha
            or set(lock["skills"]) != set(GROUPS)):
        raise NeedsReview("TRACK_B_SOLVER_OR_SNAPSHOT_BINDING_MISMATCH")
    strategies = {}
    for group, sha in lock["skills"].items():
        path = out / "strategies" / group
        version = read_json(path / "strategy.json")
        supplement = (path / "supplement.md").read_text(encoding="utf-8")
        if (sha != version["skill_sha256"] or sha != file_sha(path / "Decision-Skill.md")
                or supplement != version["supplement"] or byte_sha(supplement.encode()) != version["supplement_sha256"]
                or version["base_skill_sha256"] != frozen["base_skill_sha256"]):
            raise NeedsReview("TRACK_B_HELDOUT_SKILL_NOT_FROZEN")
        strategies[group] = version
    path = out / "freeze" / "heldout-blinding-seed.json"
    seed = read_json(path)["seed"] if path.is_file() else secrets.token_hex(16)
    freeze_file(path, {"seed": seed})
    replay(snapshot, strategies, system, skill, gateway, out, workers, seed)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("source-private", "v01", "output", "track-a"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--track-a-sha256", required=True)
    parser.add_argument("--diagnostic-track-a", type=Path)
    parser.add_argument("--diagnostic-track-a-sha256")
    parser.add_argument("--stage", choices=("prepare", "discover", "evolve", "replay", "all"), default="all")
    parser.add_argument("--workers", type=int, default=12)
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be positive")
    if bool(args.diagnostic_track_a) != bool(args.diagnostic_track_a_sha256):
        parser.error("Supply both diagnostic snapshot and its manifest hash.")
    root = private_path(args.output)
    root.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (root / ".workflow.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        system, skill, prompts = prompts_and_skill()
        routes = routes_for_plan()
        snapshot = Snapshot(args.track_a, args.track_a_sha256)
        out = root / "v02"
        if args.stage != "replay":
            diagnostic = (Snapshot(args.diagnostic_track_a, args.diagnostic_track_a_sha256)
                          if args.diagnostic_track_a else snapshot)
            inputs = development_inputs(args, root, out, diagnostic, snapshot, system, skill, routes)
        if args.stage == "prepare":
            return
        with Gateway(routes, prompts) as gateway:
            if args.stage in {"discover", "all"}:
                seal_prompts(out, prompts, ("analyzer", "verify_evidence"))
                development(*inputs[:2], out, gateway, args.workers)
            if args.stage in {"evolve", "all"}:
                seal_prompts(out, prompts, ("increment", "evolver"))
                evolution(*inputs, skill, out, gateway, args.workers, snapshot.sha)
            if args.stage in {"replay", "all"}:
                seal_prompts(out, prompts, ("final_assessment", "applicability", "intervention", "verify_evidence"))
                lock_and_replay(root, out, snapshot, system, skill, gateway, args.workers)


if __name__ == "__main__":
    main()
