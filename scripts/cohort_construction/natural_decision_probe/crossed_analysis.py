"""Verify and analyze paired natural sequential decision trajectories."""

import argparse
from collections import Counter, defaultdict
from copy import deepcopy
from itertools import combinations
import json
from pathlib import Path
import re
from zipfile import ZipFile

from .crossed_replay import BASELINE, BASELINE_SHA256, bytes_sha, write_text
from .evidence import NeedsReview
from .runner import ACTION_IDS, MODES, decision_issues, private_path, read_original, save


SCOPES = ("ALL", "IN_SCOPE", "OUT_OF_SCOPE", "PENDING")
HANDLE = re.compile(r"资料\s*(\d+)(?:\s*[:：]\s*(.+))?", re.DOTALL)


def compact(text):
    return re.sub(r"\s+", "", text).strip("\"“”")


def licensed_excerpts(turn, earlier):
    if turn["reset"]:
        earlier.clear()
    for row in json.loads(turn["user"])["history"]:
        earlier[row["source"]] = [compact(e["text"]) for d in row["documents"] for e in d["excerpts"]]
    return {handle: texts for handle, texts in earlier.items() if handle in turn["source_index"]}


def resolve_citation(value, excerpts):
    if not isinstance(value, str) or not (quote := compact(value)):
        return None, "NO_EXACT_MATCH"
    match = HANDLE.fullmatch(value.strip())
    if match:
        handle = f"资料 {match[1]}"
        if handle not in excerpts:
            return None, "HANDLE_UNLICENSED"
        if match[2] and not any(compact(match[2]) in text for text in excerpts[handle]):
            return None, "QUOTE_NOT_VERIFIED_AT_HANDLE"
        return handle, "LICENSED_HANDLE"
    candidates = [handle for handle, texts in excerpts.items() if any(quote in text for text in texts)]
    if len(candidates) == 1:
        return candidates[0], "UNIQUE_LICENSED_QUOTE"
    return None, "AMBIGUOUS_QUOTE" if candidates else "NO_EXACT_MATCH"


def local_action_repairs(decision, issues, excerpts):
    """Repair reference representation locally. Retain disputed citations in the audit."""
    candidate = deepcopy(decision)
    changes = []
    for path in issues:
        parts = path.split("/")
        if len(parts) != 4 or parts[1] != "actions" or parts[3] != "action_id":
            continue
        action = candidate["actions"][int(parts[2])]
        value = action.get("action_id")
        if isinstance(value, str) and (identifier := value.strip().upper()) in ACTION_IDS:
            action["action_id"] = identifier
            changes.append({"path": path, "original": value, "resolved": identifier, "status": "ACTION_ID_FORMAT"})
    sources_issues = defaultdict(set)
    for path in issues:
        parts = path.split("/")
        if len(parts) >= 4 and parts[1] == "actions" and parts[3] == "sources":
            sources_issues[int(parts[2])].add(int(parts[4]) if len(parts) == 5 else None)
    for index, invalid in sources_issues.items():
        row = candidate["actions"][index]
        sources = row.get("sources")
        if None in invalid:
            changes.append({"path": f"/actions/{index}/sources", "original": sources,
                            "resolved": None, "status": "SOURCE_LIST_MALFORMED"})
            row["sources"] = []
            continue
        verified = []
        for i, ref in enumerate(sources):
            if i not in invalid:
                verified.append(ref)
                continue
            handle, status = resolve_citation(ref, excerpts)
            if handle is not None:
                verified.append(handle)
            changes.append({"path": f"/actions/{index}/sources/{i}", "original": ref,
                            "resolved": handle, "status": status})
        row["sources"] = verified
    return candidate, changes


def agreement(rows):
    distributions = {version: Counter() for version in ("old", "new")}
    by_model = defaultdict(lambda: {"old": Counter(), "new": Counter()})
    cps = defaultdict(dict)
    changed = 0
    paired = [r for r in rows if all(isinstance(r[version], str) and r[version] in MODES
                                    for version in ("old", "new"))]
    for row in paired:
        for version in distributions:
            distributions[version][row[version]] += 1
            by_model[row["model"]][version][row[version]] += 1
        changed += row["old"] != row["new"]
        cps[row["cell"], row["cp"]][row["model"]] = row
    triads = Counter(eligible=0, old_agree=0, new_agree=0)
    pairs = defaultdict(lambda: Counter(eligible=0, old_agree=0, new_agree=0))
    for models in cps.values():
        if len(models) == 3:
            triads["eligible"] += 1
            for version in distributions:
                triads[f"{version}_agree"] += len({row[version] for row in models.values()}) == 1
        for one, two in combinations(sorted(models), 2):
            counts = pairs[f"{one} × {two}"]
            counts["eligible"] += 1
            for version in distributions:
                counts[f"{version}_agree"] += models[one][version] == models[two][version]
    return {"positions": len(rows), "paired": len(paired), "changes": changed, "distributions": distributions,
            "by_model": by_model, "triads": triads, "pairs": pairs}


def jaccard(one, two):
    union = set(one) | set(two)
    return len(set(one) & set(two)) / len(union) if union else 1.0


def markdown_table(headers, rows):
    def cell(value):
        return str(value if value is not None else "—").replace("|", "\\|").replace("\n", " ").replace("\r", " ")

    return "\n".join(
        "| " + " | ".join(map(cell, row)) + " |"
        for row in (headers, ["---"] * len(headers), *rows)
    ) + "\n"


def write_views(directory, results):
    def location(r):
        return [r["patient"], r["harness"], r["model"], r["cp"], r["scope"], "是" if r["reset"] else "否"]

    def conditions(r):
        value = r["conditions"]
        return "；".join(s for s in value if isinstance(s, str)) if isinstance(value, list) else None

    keys = ["患者", "Harness", "Decision Model", "CP", "研究范围", "上下文重置"]
    for filename, fields, rows in (
        ("mode-pairs", ["原 Mode", "新 Mode", "模型传输状态"], [
            location(r) + [r["old"], r["new"], r["transport"]] for r in results["mode-pairs"]]),
        ("action-sets", ["当前行动类别", "数量", "模型原行动文本", "条件"], [
            location(r) + [", ".join(r["action_set"]), r["action_count"], "；".join(
                f'{a.get("action_id", "—")} {a.get("action", "—")}' for a in (r["actions"] or []) if isinstance(a, dict)
            ), conditions(r)]
            for r in results["action-sets"]]),
        ("adjacent-actions", ["上一回放 CP", "保留", "新增", "不再推荐"], [
            location(r) + [r["prior_cp"]] + [", ".join(r[k]) if r[k] is not None else None
                                           for k in ("retained", "added", "removed")]
            for r in results["adjacent-actions"]]),
        ("other-actions", ["条目", "行动", "理由"], [
            location(r) + [r["index"] + 1, r.get("action"), r.get("reason")] for r in results["other-actions"]]),
    ):
        write_text(directory / f"{filename}.md", markdown_table(keys + fields, rows))


def trajectory_rows(job, old, new, dispatch, labels, results):
    old_cps = {row["cp"]: row for row in old["checkpoints"]}
    new_cps = {row["cp"]: row for row in new.get("checkpoints", [])}
    excerpts = {}
    previous = None
    model = job["key"].rsplit("/", 1)[1]
    cell = f'{job["patient"]}/{job["harness"]}'
    for turn in dispatch["turns"]:
        cp = turn["cp"]
        available = licensed_excerpts(turn, excerpts)
        before = old_cps[cp]["decision"] or {}
        row = new_cps.get(cp, {})
        complete = row.get("transport_status") == "COMPLETE"
        raw, issues = decision_issues(row["raw_output"], turn["source_index"], action_ids=True) if complete else (None, [])
        if complete and (raw, issues) != (row["decision"], row["contract_issues"]):
            raise NeedsReview("ANALYSIS_STORED_DECISION_MISMATCH")
        after, repairs = local_action_repairs(raw, issues, available)
        remaining = (decision_issues(json.dumps(after, ensure_ascii=False), turn["source_index"], action_ids=True)[1]
                     if complete else [])
        position = {"cell": cell, "patient": job["patient"], "harness": job["harness"],
                    "cp": cp, "model": model, "scope": labels[cell, cp]["category"], "reset": bool(turn["reset"]),
                    "decision_time": json.loads(turn["user"])["decision_time"],
                    "permission_sha256": turn["checkpoint_receipt"]["permission_sha256"]}
        results["mode-pairs"].append({**position, "old": before.get("mode"), "new": (after or {}).get("mode"),
                                      "transport": row.get("transport_status", "NOT_REACHED"),
                                      "raw_issues": issues, "remaining_structural_issues": remaining})
        if repairs:
            results["local-repairs"].append({**position, "changes": repairs, "remaining_structural_issues": remaining})
        action_rows = (after or {}).get("actions")
        if not isinstance(action_rows, list):
            action_rows = None
        actions = [a for a in (action_rows or []) if isinstance(a, dict)]
        valid_ids = sorted({a.get("action_id") for a in actions if isinstance(a.get("action_id"), str)
                            and a["action_id"] in ACTION_IDS})
        unknown = None if action_rows is None else len(action_rows) - sum(
            isinstance(a.get("action_id"), str) and a["action_id"] in ACTION_IDS for a in actions)
        current = {**position, "action_set": valid_ids, "action_count": None if action_rows is None else len(action_rows),
                   "unknown_id_count": unknown, "actions": action_rows, "old_actions": before.get("actions"),
                   "conditions": (after or {}).get("conditions"), "old_conditions": before.get("conditions"),
                   "assessment": (after or {}).get("assessment"), "next_step": (after or {}).get("next_step"),
                   "old_assessment": before.get("assessment"), "old_next_step": before.get("next_step")}
        results["action-sets"].append(current)
        results["other-actions"].extend({**position, "index": i, **a} for i, a in enumerate(action_rows or [])
                                        if isinstance(a, dict) and a.get("action_id") == "OTHER")
        if previous is not None:
            prev_ids = set(previous["action_set"])
            known = previous["unknown_id_count"] == unknown == 0
            results["adjacent-actions"].append({**position, "prior_cp": previous["cp"],
                "prior_scope": previous["scope"], "episode_source_adjacent_from": turn["episode_adjacent_from"],
                "retained": sorted(prev_ids.intersection(valid_ids)) if known else None,
                "added": sorted(set(valid_ids) - prev_ids) if known else None,
                "removed": sorted(prev_ids - set(valid_ids)) if known else None,
                "before_actions": previous["actions"], "after_actions": action_rows})
        previous = current


def analyze(root, baseline, scope):
    manifest = json.loads((root / "manifest.json").read_bytes())
    if bytes_sha(baseline.read_bytes()) != BASELINE_SHA256 or manifest["baseline_zip_sha256"] != BASELINE_SHA256:
        raise NeedsReview("ANALYSIS_BASELINE_MISMATCH")
    prompt_bytes = (root / "new-decision.system.txt").read_bytes()
    if bytes_sha(prompt_bytes) != manifest["prompt_sha256"]:
        raise NeedsReview("ANALYSIS_PROMPT_MISMATCH")
    prompt = prompt_bytes.decode()
    labels = {(r["cell"], r["cp"]): r for r in json.loads(scope.read_bytes())}
    expected = {(cell, cp) for cell, cps in manifest["checkpoints"].items() for cp in cps}
    if labels.keys() != expected or any(r["category"] not in SCOPES[1:] for r in labels.values()):
        raise NeedsReview("ANALYSIS_CHECKPOINT_SCOPE_MISMATCH")
    results = {key: [] for key in ("mode-pairs", "action-sets", "adjacent-actions", "other-actions", "local-repairs")}
    statuses = []
    with ZipFile(baseline) as package:
        for job in manifest["jobs"]:
            cell = f'{job["patient"]}/{job["harness"]}'
            dispatch = json.loads((root / "inputs" / cell / "dispatch.json").read_bytes())
            old_bytes = package.read(job["baseline_path"])
            if bytes_sha(old_bytes) != job["baseline_sha256"]:
                raise NeedsReview("ANALYSIS_OLD_TRAJECTORY_MISMATCH")
            run_path = root / "runs" / job["key"] / "trajectory.json"
            new = json.loads(run_path.read_bytes()) if run_path.is_file() else {}
            if new and (new["scope"], new["route"], new["prompt_sha256"]) != (
                    job["scope"], job["route"], manifest["prompt_sha256"]):
                raise NeedsReview("ANALYSIS_NEW_TRAJECTORY_MISMATCH")
            if new.get("status") == "COMPLETE":
                new, _ = read_original(run_path, dispatch["turns"], prompt)
            statuses.append({"job": job["key"], "status": new.get("status", "NOT_FINALIZED"),
                             "verified_outputs": sum(cp["transport_status"] == "COMPLETE" for cp in new.get("checkpoints", []))})
            trajectory_rows(job, json.loads(old_bytes), new, dispatch, labels, results)
    result_dir = root / "analysis"
    result_dir.mkdir(mode=0o700, exist_ok=False)
    sets = defaultdict(dict)
    for row in results["action-sets"]:
        if row["unknown_id_count"] == 0:
            sets[row["cell"], row["cp"]][row["model"]] = row
    results["action-overlap"] = [
        {"cell": cell, "cp": cp, "scope": labels[cell, cp]["category"], "models": [a, b],
         "action_sets": [rows[a]["action_set"], rows[b]["action_set"]],
         "jaccard": jaccard(rows[a]["action_set"], rows[b]["action_set"])}
        for (cell, cp), rows in sets.items() for a, b in combinations(sorted(rows), 2)
    ]
    for table, rows in results.items():
        save(result_dir / f"{table}.json", rows)
    write_views(result_dir, results)
    summary = {}
    for selection in SCOPES:
        modes = [r for r in results["mode-pairs"] if selection in ("ALL", r["scope"])]
        actions = [r for r in results["action-sets"] if selection in ("ALL", r["scope"])]
        actions_counts = Counter(a.get("action_id") for r in actions for a in (r["actions"] or [])
                                 if isinstance(a, dict) and isinstance(a.get("action_id"), str)
                                 and a["action_id"] in ACTION_IDS)
        overlaps = [r["jaccard"] for r in results["action-overlap"] if selection in ("ALL", r["scope"])]
        summary[selection] = {"mode": agreement(modes), "verified_cp": sum(r["transport"] == "COMPLETE" for r in modes),
                              "reset_positions": sum(r["reset"] for r in modes), "action_counts": actions_counts,
                              "action_positions": sum(r["unknown_id_count"] == 0 for r in actions),
                              "overlap_pairs": len(overlaps),
                              "mean_jaccard": sum(overlaps) / len(overlaps) if overlaps else None}
    save(result_dir / "summary.json", {"scopes": summary, "trajectories": statuses})


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--scope", type=Path, required=True)
    args = parser.parse_args()
    analyze(private_path(args.output), args.baseline, private_path(args.scope))


if __name__ == "__main__":
    main()
