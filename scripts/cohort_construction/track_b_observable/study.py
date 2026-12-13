"""Run the two blinded evaluation views and the separate one-step feedback experiment."""

from concurrent.futures import ThreadPoolExecutor
from itertools import product

from ..natural_decision_probe.runner import _replace_receipt
from ..pairwise_evolution_pilot.comparison import mapping
from ..pairwise_evolution_pilot.execution import freeze_file, write_text
from .__main__ import DEEPSEEK, KIMI, MODELS, REPEATS, implementation, parallel
from .contracts import ARMS, BASE_STRATEGY, solver_system
from .evidence import Timeline
from .evolution import GROUPS, freeze_strategy, learning_input
from .inputs import CASES, load, require, text_hash
from .mechanism import GOOD, at_point, link_events, replay_at
from .review import (
    REVIEW_PROMPTS,
    comparator,
    evaluation,
    review_system,
    shared_scope,
    store_review,
    verify_orientation,
)
from .solver import Job, inspect_run, trajectory

PAIRS = (("D0", "D1"), ("D1", "D2"))


def main_runs(out, cases, gateway, *, history_in_user=False, arms=ARMS):
    rows = {}
    for patient, model, arm, repeat in product(cases, MODELS, arms, REPEATS):
        job = Job(patient, model, arm, repeat, history_in_user=history_in_user)
        path = out / job.key / "trajectory.json"
        if not path.is_file():
            continue
        value = load(path)
        case = cases[patient]
        require(value["identity"] == job.key and [row["cp"] for row in value["checkpoints"]] == list(case.order)
                and value["strategy_sha256"] == text_hash(BASE_STRATEGY), "SOLVER_INPUT_IDENTITY")
        system = solver_system(case.system, arm, history_in_user=history_in_user, clarify_commitment=history_in_user)
        require(value["system_sha256"] == text_hash(system), "SOLVER_INPUT_SYSTEM")
        inspect_run(case, job, path.parent, system, gateway.routes[model], value["checkpoints"])
        rows[patient, model, arm, repeat] = value
    return rows


def by_checkpoint(run):
    return {row["cp"]: row["output"] for row in run.get("checkpoints", []) if row["output"] is not None}


def arm_cases(runs, patient, model, repeat, arms):
    return {arm: by_checkpoint(runs.get((patient, model, arm, repeat), {})) for arm in arms}


def independent_review(out, timelines, runs, gateway, roles, seed, workers, *, pairs=PAIRS,
                       mechanism_arms=("D1", "D2"), link_opportunities=False):
    task = {}
    for patient, model, repeat in product(timelines, MODELS, REPEATS):
        timeline = timelines[patient]
        for cp in timeline.order:
            for left, right in pairs:
                arms = (left, right)
                key = f"{patient}/{model}/r{repeat}/{left}-vs-{right}/{cp}"
                task["common", key] = (timeline, cp, arm_cases(runs, patient, model, repeat, arms), arms)
            key = f"{patient}/{model}/r{repeat}/{cp}"
            task["mechanism", key] = (timeline, cp, arm_cases(runs, patient, model, repeat, mechanism_arms),
                                      mechanism_arms)

    def run(job):
        kind, key = job
        timeline, cp, trajectories, arms = task[job]
        labels = mapping(seed, f"{kind}/{key}", *arms) if len(arms) == 2 else {"A": arms[0]}
        folder = out / kind / key
        available = {label: arm for label, arm in labels.items() if cp in trajectories[arm]}
        if not available or available != labels and (kind == "common" or not link_opportunities):
            return {"cp": cp, "status": "CANDIDATE_UNAVAILABLE", "labels": labels}
        labels = available
        if kind == "common":
            return evaluation(timeline, cp, {arm: value[cp] for arm, value in trajectories.items()}, labels,
                              folder, out, gateway, roles)
        return at_point(timeline, cp, trajectories, labels, folder, out, gateway, roles)

    outputs = parallel(list(task), run, workers)
    _replace_receipt(out / "independent-review-index.json", [
        {"stage": kind, "key": key, "status": row.get("status", row.get("availability")),
         "raw_preference": row.get("raw_preference"), "reported_preference": row.get("preference"),
         "labels": row.get("labels"), "usable": row.get("usable"), "support": row.get("evidence_support"),
         "finding_count": len(row.get("findings", []))}
        for (kind, key), row in sorted(outputs.items())
    ])
    print(f"Independent review jobs accounted for: {len(outputs)}/{len(task)}", flush=True)
    events = {}
    for (kind, key), result in sorted(outputs.items()):
        if kind != "mechanism" or "findings" not in result:
            continue
        patient, model, repeat, cp = key.split("/")
        for item in result["findings"]:
            value = item.get("value") or {}
            supported = value.get("event") == "SUPPORTED"
            if item["availability"] in GOOD and (supported or link_opportunities
                                                   and value["opportunity"] != "NO"):
                scope = {"cp": cp, "model": model, "repeat": repeat,
                         "arm": result["labels"][value["candidate"]]} if link_opportunities else {"cp": cp}
                events.setdefault(patient, []).append({**scope, **value})
        if link_opportunities:
            for item in result["unresolved_opportunities"]:
                original = result["confirmed_opportunities"][item["opportunity_ref"]]
                events.setdefault(patient, []).append({**item, "cp": cp, "model": model, "repeat": repeat,
                    "arm": result["labels"][item["candidate"]], "event": "UNREVIEWED",
                    "supporting_fact": original["supporting_fact"], "action_response": "本次行为缺少可用评审。"})
    def link(patient):
        case = timelines[patient].case
        indexed = {}
        for event in events.get(patient, []):
            position = case.order.index(event["cp"])
            indexed.setdefault(case.segment_start(position), []).append(event)
        if not link_opportunities or not any(case.segment_starts[1:]):
            ordered = sorted(events.get(patient, []), key=lambda row: case.order.index(row["cp"]))
            return link_events(patient, ordered, out, gateway, roles, include_opportunities=link_opportunities)
        result = {"status": "LINKED", "groups": [], "items": {}, "members": {}}
        for start, found in sorted(indexed.items()):
            prefix = case.order[start]
            ordered = sorted(found, key=lambda row: case.order.index(row["cp"]))
            partial = link_events(patient, ordered, out / "link-segments" / prefix, gateway, roles,
                                  include_opportunities=True)
            if partial["status"] != "LINKED":
                result["status"] = "UNRESOLVED"
            for field in ("items", "members"):
                result[field].update({f"{prefix}/{ref}": item for ref, item in partial[field].items()})
            result["groups"].extend([[f"{prefix}/{ref}" for ref in group] for group in partial["groups"]])
        return result

    linked = parallel(list(timelines), link, workers)

    def group_summary(patient, result):
        items = result.get("items", {})
        members = result.get("members", {})
        groups = result.get("groups", [])
        supports = set(items) if not link_opportunities else {ref for ref, item in members.items()
                                                              if item["event"] == "SUPPORTED"}
        supported = [[ref for ref in group if ref in supports] for group in groups]
        supported = [group for group in supported if group]
        first = [{"phenomenon": items[group[0]]["现象"],
                  "cp": min((items[ref]["时点"] for ref in group), key=timelines[patient].order.index)}
                 for group in supported]
        summary = {"status": result["status"], "supports": len(supports), "group_count": len(groups),
                   "first_occurrence": first}
        if link_opportunities:
            summary["problems"] = [
                {"phenomenon": items[group[0]]["现象"],
                 "observations": len({(members[ref]["model"], members[ref]["repeat"], members[ref]["arm"],
                                       members[ref]["cp"]) for ref in group}),
                 "opportunity_yes": any(members[ref]["opportunity"] == "YES" for ref in group),
                 "observed_supported": any(ref in supports for ref in group)}
                for group in groups
            ]
        return summary

    _replace_receipt(out / "issue-linking-index.json",
                     {patient: group_summary(patient, result) for patient, result in linked.items()})
    return outputs


def learning_comparisons(out, timelines, d2, gateway, roles, seed, workers, *, repeats=REPEATS):
    pairs = {}
    for patient, repeat in product(timelines, repeats):
        candidates = {name: d2.get((patient, model, repeat), {}) for name, model in
                      (("target", DEEPSEEK), ("alternate", KIMI))}
        if all(run.get("status") == "COMPLETE" for run in candidates.values()):
            pairs[patient, repeat] = {name: by_checkpoint(run) for name, run in candidates.items()}
    index = out / "comparison-index.json"
    sealed = load(index)["findings"] if index.is_file() else []
    order = dict.fromkeys([*((row["patient"], row["repeat"]) for row in sealed), *pairs])
    completed = parallel(list(pairs), lambda job: comparator(timelines[job[0]], pairs[job], job[1], out, gateway, roles, seed),
                         workers)
    # Keep the feedback order already used by an existing proposal request.
    comparisons = {pair: completed[pair] for pair in order if pair in completed}
    jobs, items = [], {}
    for (patient, repeat), compared in comparisons.items():
        print(f"Comparator {patient}/r{repeat}: {compared['status']} {len(compared.get('findings', []))} claims", flush=True)
        for item in compared.get("findings", []):
            identity = (patient, repeat, item["id"])
            items[identity] = item
            if item["availability"] in GOOD:
                jobs.extend([(*identity, "original"), (*identity, "swapped")])
    def verify(job):
        patient, repeat, ref, orientation = job
        pair = (patient, repeat)
        return verify_orientation(timelines[patient], pairs[pair], comparisons[pair], items[patient, repeat, ref],
                                  orientation, out, gateway, roles)

    orientations = parallel(jobs, verify, workers)
    verified = {}
    for identity, item in items.items():
        if item["availability"] in GOOD:
            checks = [orientations[(*identity, direction)] for direction in ("original", "swapped")]
            result = shared_scope(item, *checks)
        else:
            result = {"id": item["id"], "passed": False, "status": item["availability"], "shared_scope": None}
        patient, repeat, ref = identity
        verified[identity] = result
        store_review(out / "verification" / patient / f"r{repeat}" / ref / "combined.json", result, gateway)
    _replace_receipt(index, {
        "planned_pairs": len(timelines) * len(repeats), "comparisons": [
            {"patient": patient, "repeat": repeat, "status": comparisons.get((patient, repeat), {}).get(
                "status", "CANDIDATE_UNAVAILABLE")}
            for patient, repeat in product(timelines, repeats)
        ],
        "findings": [{"patient": patient, "repeat": repeat, "id": ref,
                      "initial_availability": items[patient, repeat, ref]["availability"],
                      "checkpoint_binding": (items[patient, repeat, ref].get("checkpoint_binding") or {}).get("method"),
                      "verdict": row["status"]}
                     for (patient, repeat, ref), row in verified.items()],
        "verification_calls": len(orientations),
    })
    return comparisons, verified


def propose(out, timelines, d2, comparisons, verified, gateway, roles, workers):
    planned = set(product(CASES, REPEATS))
    ready = {model: {cell for cell in planned if d2.get((cell[0], model, cell[1]), {}).get("status") == "COMPLETE"}
             for model in MODELS}
    available = []
    blocked = {}
    for group in GROUPS:
        if ready[DEEPSEEK] != planned:
            blocked[group] = "TARGET_TRAJECTORIES_INCOMPLETE"
        elif group != "Reflection" and ready[KIMI] != planned:
            blocked[group] = "ALTERNATE_TRAJECTORIES_INCOMPLETE"
        elif group == "Pairwise" and {pair for pair, row in comparisons.items() if row["status"] == "COMPLETE"} != planned:
            blocked[group] = "COMPARATOR_PAIRS_INCOMPLETE"
        else:
            available.append(group)
    requests = {group: learning_input(group, timelines, d2, comparisons, verified, DEEPSEEK, KIMI)[0] for group in available}
    if "Contrast" in requests:
        require([{k: v for k, v in row.items() if k != "alternate_trajectories"} for row in requests["Contrast"]["cases"]]
                == requests["Reflection"]["cases"], "REFLECTION_INPUT_CONTRAST")
    if "Pairwise" in requests:
        require([{k: v for k, v in row.items() if k != "verified_pairwise_findings"} for row in requests["Pairwise"]["cases"]]
                == requests["Contrast"]["cases"], "CONTRAST_INPUT_PAIRWISE")
    proposals = parallel(available, lambda group: freeze_strategy(group, timelines, d2, comparisons, verified, out,
                                                                 gateway, roles, DEEPSEEK, KIMI), workers)
    proposals.update({group: {"group": group, "status": status, "deployed": False} for group, status in blocked.items()})
    representatives = {}
    for group in GROUPS:
        item = proposals[group]
        if item.get("deployed"):
            representatives.setdefault(item["strategy_sha256"], []).append(group)
        print(f"Evolver {group}: {item['status']}", flush=True)
    freeze_file(out / "freeze/strategy-lock.json", {
        "frozen_strategy_sha256": text_hash(BASE_STRATEGY),
        "groups": {group: {"status": item["status"], "strategy_sha256": item.get("strategy_sha256")}
                   for group, item in proposals.items()},
        "representatives": representatives,
    })
    return representatives


def replay(out, timelines, runs, strategies, frozen_repeats, gateway, roles, seed, workers):
    frozen_repeat = "Frozen-repeat"
    texts = {frozen_repeat: BASE_STRATEGY}
    targets = {}
    for digest, groups in strategies.items():
        folder = out / "strategies" / groups[0]
        text = (folder / "proposed-strategy.md").read_text(encoding="utf-8")
        targets[digest] = {group: load(out / "strategies" / group / "behavior-target.json") for group in groups}
        for value in targets[digest].values():
            require(value["strategy_sha256"] == text_hash(text) == digest
                    and value["solver_system_sha256"] == text_hash(solver_system(next(iter(timelines.values())).case.system,
                                                                                 "D2", text)),
                    "REPLAY_LOCKED_STRATEGY")
        texts[digest] = text
    jobs = [Job(patient, DEEPSEEK, "D2", repeat, stage=f"replay/{name}")
            for name, patient, repeat in product(strategies, timelines, REPEATS)]
    replays = frozen_repeats | parallel(jobs, lambda job: trajectory(timelines[job.patient].case, job, out, gateway,
                                                                    texts[job.stage.split("/")[-1]]), workers)
    _replace_receipt(out / "replay-index.json", [
        {"identity": job.key, "status": value["status"], "strategy_sha256": value.get("strategy_sha256"),
         "complete": len(by_checkpoint(value)), "planned": len(timelines[job.patient].order)}
        for job, value in sorted(replays.items(), key=lambda entry: entry[0].key)
    ])
    phrases = tuple(dict.fromkeys(part for text in texts.values() for part in text.splitlines() if part.strip()))
    tasks = {}
    for name, patient, repeat in product(texts, timelines, REPEATS):
        timeline = timelines[patient]
        baseline = by_checkpoint(runs.get((patient, DEEPSEEK, "D2", repeat), {}))
        candidate_job = Job(patient, DEEPSEEK, "D2", repeat, stage=f"replay/{name}")
        study_trajectory = by_checkpoint(replays[candidate_job])
        pair = {"baseline": baseline, "comparison": study_trajectory}
        for cp in timeline.order:
            key = f"{patient}/{name}/r{repeat}/{cp}"
            tasks["management", key] = (timeline, cp, pair, None)
            if name in targets:
                for group, target in targets[name].items():
                    tasks["target", f"{key}/{group}"] = (timeline, cp, pair, target["target"])
    # Evaluate the same claimed behavior against independently sampled Frozen.
    for digest, group_targets in targets.items():
        for patient, repeat in product(timelines, REPEATS):
            timeline = timelines[patient]
            base = by_checkpoint(runs.get((patient, DEEPSEEK, "D2", repeat), {}))
            extra = by_checkpoint(replays[Job(patient, DEEPSEEK, "D2", repeat, stage=f"replay/{frozen_repeat}")])
            for cp, (group, target) in product(timeline.order, group_targets.items()):
                key = f"{patient}/{digest}/r{repeat}/{cp}/{group}"
                tasks["target-sampling", key] = (timeline, cp, {"baseline": base, "comparison": extra}, target["target"])

    def evaluate_replay(job):
        kind, key = job
        timeline, cp, pair, target = tasks[job]
        labels = mapping(seed, f"{kind}/{key}", *pair)
        if not all(cp in run for run in pair.values()):
            return {"status": "CANDIDATE_UNAVAILABLE"}
        folder = out / "replay-review" / kind / key
        if kind == "management":
            return evaluation(timeline, cp, {key: at[cp] for key, at in pair.items()}, labels, folder, out, gateway, roles,
                              phrases=phrases)
        return replay_at(timeline, cp, pair, labels, target, folder, out, gateway, roles, phrases)

    assessed = parallel(list(tasks), evaluate_replay, workers)
    _replace_receipt(out / "replay-review-index.json", [
        {"stage": kind, "key": key, "status": row.get("status", row.get("availability", "RECEIPT")),
         "preference": row.get("preference"), "labels": row.get("labels"), "usable": row.get("usable")}
        for (kind, key), row in sorted(assessed.items())
    ])
    print(f"Replay review jobs accounted for: {len(assessed)}/{len(tasks)}", flush=True)


def study(out, cases, gateway, models, seed, workers):
    roles = models | {role: models["mechanism"] for role in ("opportunity", "replay-review", "issue-linking")}
    for role in roles:
        write_text(out / "freeze" / f"{role}.system.txt", review_system(role))
    implementation(out, "review", "evidence.py", "review.py", "mechanism.py", "evolution.py", "study.py",
                   *(str(path.relative_to(REVIEW_PROMPTS.parent)) for path in sorted(REVIEW_PROMPTS.glob("*.md"))))
    timelines = {patient: Timeline(case) for patient, case in cases.items()}
    runs = main_runs(out, cases, gateway)
    d2 = {(patient, model, repeat): run for (patient, model, arm, repeat), run in runs.items() if arm == "D2"}
    frozen_jobs = [Job(patient, DEEPSEEK, "D2", repeat, stage="replay/Frozen-repeat")
                   for patient, repeat in product(timelines, REPEATS)]
    with ThreadPoolExecutor(max_workers=2) as pool:
        independent = pool.submit(independent_review, out, timelines, runs, gateway, roles, seed, max(1, workers // 2))
        repeat_control = pool.submit(parallel, frozen_jobs,
                                     lambda job: trajectory(cases[job.patient], job, out, gateway), 4)
        comparisons, verified = learning_comparisons(out, timelines, d2, gateway, roles, seed, workers)
        strategies = propose(out, timelines, d2, comparisons, verified, gateway, roles, workers)
        replay(out, timelines, runs, strategies, repeat_control.result(), gateway, roles, seed, workers)
        independent.result()
