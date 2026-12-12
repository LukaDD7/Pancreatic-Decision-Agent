"""Run the fixed PDAC Pairwise Evolution Pilot v0.1."""

import argparse
from concurrent.futures import ThreadPoolExecutor
import fcntl
from hashlib import file_digest
from pathlib import Path
import secrets

from pancreatic_agent.episode_construction.runtime import digest
from scripts.cohort_construction.natural_decision_probe.runner import private_path

from .analysis import align_findings, compare_row, read_json, trace_behavior
from .comparison import compare_at, evaluate_at, feedback_counts, mapping, verify_at
from .execution import (
    Gateway, freeze_file, load_prompts, prompt_for, routes_for_plan, run_solver, write_text,
)
from .inputs import HERE, PLAN, byte_sha, load_cells
from .strategies import create_strategy, pairwise_feedback, reflection_feedback


def announce(message):
    print(message, flush=True)


def run_jobs(function, jobs, workers):
    with ThreadPoolExecutor(max_workers=workers) as pool:
        return list(pool.map(function, jobs))


def sha_file(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def freeze_experiment(out, args, cells, system, skill, prompts, routes):
    plan_dir = out / "freeze"
    seed_path = plan_dir / "blinding-seed.json"
    seed = read_json(seed_path)["seed"] if seed_path.is_file() else secrets.token_hex(16)
    freeze_file(seed_path, {"seed": seed})
    manifest = {
        "plan": PLAN, "plan_sha256": digest(PLAN), "archive_sha256": sha_file(args.snapshot),
        "adjudication_sha256": sha_file(args.audit),
        "decision_system_sha256": byte_sha(system.encode()),
        "decision_skill_sha256": byte_sha(skill.encode()),
        "prompts": {role: byte_sha(prompt_for(prompts, role).encode()) for role in prompts},
        "routes": routes, "blinding_seed_sha256": byte_sha(seed.encode()),
        "code_sha256": {path.name: sha_file(path) for path in sorted(HERE.glob("*.py")) if path.stem in {
                            "__main__", "inputs", "execution", "comparison", "strategies", "analysis",
                        }},
        "cohort": {key: {"harness": cell.harness, "eligible_order": cell.order, "frozen_count": len(cell.rows),
                         "frozen_sha256": cell.frozen_sha256, "scope": cell.scope}
                   for key, cell in cells.items()},
    }
    freeze_file(plan_dir / "experiment.json", manifest)
    write_text(plan_dir / "decision.system.txt", system)
    write_text(plan_dir / "decision-skill.md", skill)
    for role in prompts:
        write_text(plan_dir / f"{role}.prompt.md", prompt_for(prompts, role))
    for key, cell in cells.items():
        freeze_file(out / "audit" / f"{key}.json", {
            "patient": key, "harness": cell.harness, "source_run": cell.source_run, "rows": cell.rows,
            "consumed_order": cell.order, "episode_exclusions": cell.exclusions,
        })
        freeze_file(out / "dispatch" / f"{key}.json", {"scope": cell.scope, "turns": cell.turns})
    return seed


def gen0_and_feedback(cells, out, seed, system, skill, gateway, workers):
    def sol(job):
        cell, model = job
        result = run_solver(cell, model, out / "generation0" / cell.key / model, system, skill, gateway)
        announce(f"GEN0 {cell.key} {model} {result['status']} {len(result['checkpoints'])}/{len(cell.turns)}")
        return cell.key, model, result

    models = (PLAN["solver"], PLAN["challenger"])
    trajectory = {cell.key: {} for cell in cells}
    for key, model, result in run_jobs(sol, [(cell, model) for cell in cells for model in models], workers):
        trajectory[key][model] = result

    by_patient = {cell.key: cell for cell in cells}

    def comp(job):
        cell, index, condition = job
        cp = cell.order[index]
        blind = mapping(seed, f"development/{cell.key}/{cp}", *models)
        result = compare_at(cell, index, trajectory[cell.key], blind, condition, gateway,
                            out / "comparisons" / cell.key / cp / condition)
        announce(f"COMPARE {cell.key} {cp} {condition} {result['status']} {len(result['findings'])}")
        return result

    comparison_jobs = [(cell, i, condition) for cell in cells for i in range(len(cell.turns))
                       for condition in PLAN["conditions"]]
    comparisons = run_jobs(comp, comparison_jobs, workers)

    def verified(job):
        comparison, row = job
        patient, cp, condition = (comparison[key] for key in ("patient", "cp", "condition"))
        cell = by_patient[patient]
        result = verify_at(cell, cell.order.index(cp), trajectory[patient], comparison["blind_mapping"],
                           condition, row, gateway, out / "verification" / row["id"])
        announce(f"VERIFY {row['id']} {result['status']}")
        return result["id"], result

    verification = dict(run_jobs(verified, [(row, finding) for row in comparisons for finding in row["findings"]], workers))
    return trajectory, comparisons, verification


def run_heldout(cells, strategies, system, skill, gateway, out, workers):
    def work(job):
        cell, replicate, group = job
        root = out / "heldout" / cell.key / f"r{replicate}" / group
        results = run_solver(cell, PLAN["solver"], root, system, skill, gateway,
                             supplement=strategies[group]["supplement"])
        announce(f"REPLAY {cell.key} R{replicate} {group} {results['status']} {len(results['checkpoints'])}/{len(cell.turns)}")
        return (cell.key, replicate, group), results

    jobs = [(cell, replicate, group) for cell in cells for replicate in PLAN["replicates"] for group in PLAN["groups"]]
    return dict(run_jobs(work, jobs, workers))


def evaluate_heldout(cells, heldout, strategies, gateway, seed, out, workers):
    def evaluate(job, model=None):
        cell, index, replicate, new, prior, condition = job
        cp = cell.order[index]
        label = f"{new}__{prior}"
        blind = mapping(seed, f"heldout/{cell.key}/{replicate}/{cp}/{label}", new, prior)
        trajectories = {group: heldout[(cell.key, replicate, group)] for group in (new, prior)}
        skill_phrases = tuple(
            str(row[key]) for group in (new, prior) for row in strategies[group]["strategies"]
            for key in ("title", "applicable_when", "instruction")
        )
        folder = out / "evaluation" / cell.key / f"r{replicate}" / cp / label / condition
        if model:
            folder = folder / ("cross-" + model)
        result = evaluate_at(cell, index, trajectories, blind, condition, gateway, folder, skill_phrases, model=model)
        normalized = {**compare_row(result, new, prior, replicate), "evaluator": model or PLAN["evaluator"]}
        announce(f"EVAL {cell.key} R{replicate} {cp} {label} {condition} {result['status']}")
        return normalized

    jobs = [(cell, i, replicate, new, prior, condition)
            for cell in cells for i in range(len(cell.order)) for replicate in PLAN["replicates"]
            for new, prior in PLAN["pairs"] for condition in PLAN["conditions"]]
    primary = run_jobs(evaluate, jobs, workers)
    if not jobs or any(row["status"] == "COMPLETE" for row in primary):
        return primary
    # The transport/format criterion is independent of preferences. A disagreement is preserved.
    freeze_file(out / "heldout-primary-unavailable.json", primary)
    fallback_models = (PLAN["solver"], PLAN["comparator"])
    crossed_jobs = [(job, model) for job in jobs for model in fallback_models]
    crossed = run_jobs(lambda entry: evaluate(*entry), crossed_jobs, workers)
    freeze_file(out / "heldout-cross-evaluation.json", crossed)
    consensus = []
    for first, second in zip(crossed[::2], crossed[1::2], strict=True):
        row = {**first, "evaluator": "+".join(fallback_models)}
        if first["status"] != "COMPLETE" or second["status"] != "COMPLETE":
            row.update(status="CROSS_EVALUATION_INCOMPLETE", outcome="missing")
        else:
            row["evaluator_disagreement"] = first["outcome"] != second["outcome"]
            if row["evaluator_disagreement"]:
                row["outcome"] = "indeterminate"
            for key in ("both_materially_defective", "new_serious_risk_positions",
                        "prior_serious_risk_positions", "both_serious_risk_positions"):
                row[key] = first[key] and second[key]
            for key in ("new_bound_serious_claims", "prior_bound_serious_claims", "unbound_risk_claims"):
                row[key] = min(first[key], second[key])
        consensus.append(row)
    return consensus


def analyze(cells, trajectory, comparisons, verification, heldout_cells, heldout, strategies, out, gateway, workers):
    comp = {(r["patient"], r["cp"], r["condition"]): r for r in comparisons}

    def align(job):
        cell, index = job
        cp = cell.order[index]
        primary, longitudinal = [comp[(cell.key, cp, condition)] for condition in PLAN["conditions"]]
        return align_findings(cell, index, trajectory[cell.key], primary, longitudinal, verification, gateway,
                              out / "alignment" / cell.key / cp)

    def behavior(job):
        cell, index, replica, group = job
        results = {key: heldout[(cell.key, replica, key)] for key in ("Frozen", group)}
        value = trace_behavior(cell, index, results, "Frozen", group, strategies[group], gateway,
                               out / "behavior" / cell.key / f"r{replica}" / cell.order[index] / group)
        return {"replicate": replica, **value}

    alignment_jobs = [(cell, i) for cell in cells for i in range(len(cell.order))]
    behavior_jobs = [(cell, i, replica, group) for cell in heldout_cells for i in range(len(cell.order))
                     for replica in PLAN["replicates"] for group in PLAN["groups"] if group != "Frozen"]
    jobs = [(align, job) for job in alignment_jobs] + [(behavior, job) for job in behavior_jobs]
    analyses = run_jobs(lambda entry: entry[0](entry[1]), jobs, workers)
    return analyses[:len(alignment_jobs)], analyses[len(alignment_jobs):]


def execute(cells, out, seed, system, skill, gateway, workers):
    development = [cells[k] for k in PLAN["evolution"] if cells[k].turns]
    heldout_cells = [cells[k] for k in PLAN["heldout"] if cells[k].turns]
    smoke = cells[PLAN["smoke_patient"]]
    if not smoke.turns:
        raise ValueError("DESIGNATED_SMOKE_PREFIX_UNAVAILABLE")
    trajectories, comparisons, verification = gen0_and_feedback([smoke], out, seed, system, skill, gateway, workers)
    gate = {
        "patient": smoke.key, "eligible_checkpoints": smoke.order,
        "complete_trajectories": sum(r["status"] == "COMPLETE" for r in trajectories[smoke.key].values()),
        "comparisons_completed": sum(row["status"] == "COMPLETE" for row in comparisons),
        "verifications_exercised": sum(row.get("original", {}).get("status") == "COMPLETE" for row in verification.values()),
        "verified_findings": sum(row["passed"] for row in verification.values()),
    }
    expected = len(smoke.order) * len(PLAN["conditions"])
    if gate["complete_trajectories"] != 2 or gate["comparisons_completed"] != expected:
        raise RuntimeError(f"LIVE_SMOKE_NOT_COMPLETED:{gate}")
    freeze_file(out / "smoke.json", gate)
    announce(f"SMOKE {smoke.key} {gate['comparisons_completed']}/{expected} blind comparisons")
    others = [cell for cell in development if cell != smoke]
    more_trajectories, more_comparisons, more_verification = gen0_and_feedback(
        others, out, seed, system, skill, gateway, workers,
    )
    trajectories.update(more_trajectories)
    comparisons.extend(more_comparisons)
    verification.update(more_verification)
    freeze_file(out / "feedback-summary.json", {
        condition: feedback_counts([r for r in comparisons if r["condition"] == condition], verification)
        for condition in PLAN["conditions"]
    })

    points = {
        "Frozen": (None, set()),
        "Reflection": reflection_feedback(trajectories),
        "Pairwise-P": pairwise_feedback(comparisons, verification, "pointwise"),
        "Pairwise-L": pairwise_feedback(comparisons, verification, "longitudinal"),
    }

    def evolve(group):
        feedback, refs = points[group]
        outcome = create_strategy(group, skill, feedback, refs, gateway, out / "strategies" / group)
        announce(f"STRATEGY {group} {outcome['candidate_status']} {len(outcome['strategies'])}")
        return group, outcome

    strategies = dict(run_jobs(evolve, PLAN["groups"], workers))
    freeze_file(out / "strategy-lock.json", {k: v["skill_sha256"] for k, v in strategies.items()})
    heldout = run_heldout(heldout_cells, strategies, system, skill, gateway, out, workers)
    results = evaluate_heldout(heldout_cells, heldout, strategies, gateway, seed, out, workers)
    freeze_file(out / "heldout-results.json", results)
    alignment, behaviors = analyze(development, trajectories, comparisons, verification, heldout_cells, heldout,
                                   strategies, out, gateway, workers)
    freeze_file(out / "alignment-results.json", alignment)
    freeze_file(out / "behavior-results.json", behaviors)
    announce("PILOT execution and analysis recorded")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("snapshot", "original-root", "audit", "output"):
        parser.add_argument(f"--{name}", required=True, type=Path)
    parser.add_argument("--workers", type=int, default=10)
    parser.add_argument("--audit-only", action="store_true")
    args = parser.parse_args(argv)
    if args.workers < 1:
        parser.error("--workers must be positive")
    out = private_path(args.output)
    out.mkdir(parents=True, exist_ok=True, mode=0o700)
    with (out / ".execution.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        cells = load_cells(args.snapshot, args.original_root, args.audit)
        for key, cell in cells.items():
            announce(f"AUDIT {key} {len(cell.order)}/{len(cell.rows)} {' '.join(cell.order)}")
        system, skill, prompts = load_prompts()
        routes = routes_for_plan()
        seed = freeze_experiment(out, args, cells, system, skill, prompts, routes)
        if not args.audit_only:
            with Gateway(routes, prompts) as gateway:
                execute(cells, out, seed, system, skill, gateway, args.workers)


if __name__ == "__main__":
    main()
