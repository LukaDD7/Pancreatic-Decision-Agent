"""Reuse the blinded review roles with direct candidate-level observations."""

from dataclasses import replace

from ..natural_decision_probe.runner import _replace_receipt
from ..pairwise_evolution_pilot.comparison import mapping
from .__main__ import parallel
from .evidence import Timeline
from .mechanism import GOOD, direct_at_point, link_events
from .review import evaluation
from .study import PAIRS, by_checkpoint, learning_comparisons


def assess(out, cases, runs, gateway, roles, seed, workers):
    cells = {}
    for (patient, model, arm, repeat), run in sorted(runs.items()):
        cells.setdefault((patient, model, repeat), {})[arm] = by_checkpoint(run)
    tasks = {"mechanism": {}, "common": {}}
    for (patient, model, repeat), trajectories in cells.items():
        clinical = Timeline(cases[patient])
        for cp in clinical.order:
            for pair in PAIRS:
                if any(arm not in trajectories for arm in pair):
                    continue
                pair_name = "-vs-".join(pair)
                key = f"{patient}/{model}/r{repeat}/{pair_name}/{cp}"
                tasks["common"][key] = clinical, cp, trajectories, pair
                if pair == ("D1", "D2"):
                    tasks["mechanism"][f"{patient}/{model}/r{repeat}/{cp}"] = clinical, cp, trajectories, pair

    def run(kind, key):
        timeline, cp, trajectories, pair = tasks[kind][key]
        labels = mapping(seed, f"{kind}/{key}", *pair)
        folder = out / kind / key
        if kind == "mechanism":
            return direct_at_point(timeline, cp, trajectories, labels, folder, out, gateway, roles)
        if not all(cp in trajectories[arm] for arm in pair):
            return {"cp": cp, "labels": labels, "availability": "CANDIDATE_UNAVAILABLE"}
        return evaluation(timeline, cp, {arm: trajectories[arm][cp] for arm in pair}, labels,
                          folder, out, gateway, roles)

    outputs = {}
    index_path = out / "independent-review-index.json"
    for kind, jobs in tasks.items():
        outputs[kind] = parallel(list(jobs), lambda key: run(kind, key), workers)
        _replace_receipt(index_path, [{
            "stage": stage, "key": key, "status": row.get("status", row.get("availability")),
            "labels": row.get("labels"), "usable": row.get("usable"),
            "preference": row.get("preference"), "reason": row.get("reason"),
        } for stage, results in outputs.items() for key, row in sorted(results.items())])
        print(f"{out.name} {kind}: {len(outputs[kind])}/{len(jobs)} jobs accounted for", flush=True)

    grouped = {}
    for key, result in sorted(outputs["mechanism"].items()):
        patient, model, repeat, cp = key.split("/")
        case = cases[patient]
        first_cp = case.order[case.segment_start(case.order.index(cp))]
        for entry in result.get("findings", []):
            if entry["availability"] not in GOOD or entry["value"]["event"] != "SUPPORTED":
                continue
            value = entry["value"]
            grouped.setdefault((patient, first_cp), []).append({
                "cp": cp, "model": model, "repeat": repeat, "arm": result["labels"][value["candidate"]], **value})
    index = []
    for (patient, start), found in grouped.items():
        case = cases[patient]
        folder = out / "link-segments" / start if len(case.segment_starts) > 1 else out
        records = sorted(found, key=lambda row: case.order.index(row["cp"]))
        receipt = link_events(patient, records, folder, gateway, roles, direct=True)
        index.append({"patient": patient, "segment_first": start, "status": receipt["status"],
                      "groups": len(receipt["groups"]), "events": len(records),
                      "receipt": (folder / "issue-linking" / patient / "linkage.json").relative_to(out).as_posix()})
    _replace_receipt(out / "issue-linking-index.json", index)


def compare(out, cases, runs, gateway, roles, seed, workers):
    d2 = {(patient, model, repeat): result for (patient, model, arm, repeat), result in runs.items() if arm == "D2"}
    repeat_set = tuple(sorted({repeat for _, _, repeat in d2}))
    together = {patient: Timeline(case) for patient, case in cases.items() if len(case.segment_starts) < 2}
    if together:
        learning_comparisons(out, together, d2, gateway, roles, seed, workers, repeats=repeat_set)

    index = []
    for name, case in cases.items():
        if len(case.segment_starts) < 2:
            continue
        starts = case.segment_starts
        for start, end in zip(starts, (*starts[1:], len(case.order)), strict=True):
            segment = replace(case, turns=case.turns[start:end], segment_starts=())
            points = set(segment.order)
            candidates = {}
            for key, run in d2.items():
                if key[0] != name:
                    continue
                rows = [step for step in run["checkpoints"] if step["cp"] in points]
                complete = len(rows) == len(points) and all(step["output"] is not None for step in rows)
                candidates[key] = {**run, "checkpoints": rows, "status": "COMPLETE" if complete else "INCOMPLETE"}
            folder = out / "cross-segments" / segment.order[0]
            learning_comparisons(folder, {name: Timeline(segment)}, candidates, gateway, roles, seed, workers,
                                 repeats=repeat_set)
            index.append((folder / "comparison-index.json").relative_to(out).as_posix())
    if together:
        index.insert(0, "comparison-index.json")
    _replace_receipt(out / "comparison-paths.json", index)
