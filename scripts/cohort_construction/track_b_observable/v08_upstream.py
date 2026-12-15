"""Inventory authorized Episode Harness deliveries without sending any requests."""

from __future__ import annotations

import argparse
from collections import Counter
from hashlib import sha256
import json
from pathlib import Path
import subprocess
from zipfile import ZipFile

from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE
from pancreatic_agent.episode_construction.runtime import digest

from .v07 import DEEPSEEK, _json
from .v08 import PI_REVIEW, RUN, V07, file_hash, private_path, read_csv, read_json, write_csv


PUBLIC_COMMIT = "882bfd94a40c692549c0d6b7f68ff72aae58f8cd"
PUBLIC_MEMBER = "episode-harness-delivery-index-20261215.json"
INDEX = V07.parent / "track-a-expansion-20261214/recovery-720s-20261214/run-index.json"
COMPLETED = {"COMPLETED", "COMPLETED_WITH_SELECTION_ISSUES"}
REVIEW_FLAG = "COMPLETED_WITH_SELECTION_ISSUES"


def prefixes(turns):
    """Recompute the upstream local consumer's recorded transport prefixes."""
    history = [{"role": "system", "content": "Local transport contract check."}]
    for turn in turns:
        history.append({"role": "user", "content": turn["user"]})
        yield digest(history)
        history.append({"role": "assistant", "content": "LOCAL_TRANSPORT_CHECK"})


def read_arm(arm, alias, accepted_commits):
    readback = arm["readback"]
    frozen_path = Path(readback["frozen"])
    frozen = read_json(frozen_path)
    episode_path = Path(frozen["episode"])
    episode = read_json(episode_path)
    receipt = read_json(Path(arm["e2e_receipt"]))
    groups = frozen.get("segments") or [{"scope": frozen["scope"], "turns": frozen["turns"]}]
    turns = [turn for group in groups for turn in group["turns"]]
    if (
        file_hash(frozen_path) != readback["sha256"]
        or file_hash(episode_path) != readback["episode_sha256"]
        or frozen["episode_sha256"] != readback["episode_sha256"]
        or receipt["status"] != arm["status"] or receipt["status"] not in COMPLETED
        or receipt["patient_alias"] != alias
        or receipt["frozen_user_inputs"] != str(frozen_path)
        or receipt["episode"] != str(episode_path)
        or receipt["frozen_user_turn_count"] != len(turns) or frozen["turns"] != turns
        or receipt["frozen_segment_count"] != len(groups)
        or arm["execution_commit"] not in accepted_commits
        or readback["decision_provider_calls"] != 0
        or frozen["decision_model_called"] or receipt["decision_model_called"]
        or receipt["local_issue_checkpoints"] != arm["local_issue_checkpoints"]
    ):
        raise ValueError("E2E_OR_FROZEN_BINDING_MISMATCH")

    nodes = episode["checkpoints"]
    summary_path = Path(arm["visibility_directory"]) / "run-summary.json"
    selections = read_json(summary_path).get("checkpoints", {}) if summary_path.is_file() else {}
    points = []
    for segment, (group, check) in enumerate(zip(groups, readback["segments"], strict=True), 1):
        scope, turns = group["scope"], group["turns"]
        order = [turn["cp"] for turn in turns]
        if (
            order != check["order"] or len(set(order)) != len(order)
            or digest(turns) != scope["turns_sha256"] or scope["turns_sha256"] != check["turns_sha256"]
            or list(prefixes(turns)) != check["prefix_sha256"]
            or scope["patient"] != alias or scope["episode_sha256"] != readback["episode_sha256"]
            or scope["origin"] != "REAL_DEVELOPMENT_REPLAY" or scope["authorization_basis"] != DEVELOPMENT_SCOPE
            or not scope.get("delivery_sha256")
            or {turn["cp"]: turn["checkpoint_receipt"]["permission_sha256"] for turn in turns}
            != scope["checkpoint_permissions"]
        ):
            raise ValueError("CONSUMER_SEGMENT_SCOPE_MISMATCH")
        earlier = {}
        previous = None
        for turn in turns:
            cp = turn["cp"]
            cp_receipt = turn["checkpoint_receipt"]
            clinical = nodes[cp]["predecessor_cp"]
            replay = turn["episode_adjacent_from"]
            expected_ids = [earlier[replay]["checkpoint_id"], cp_receipt["checkpoint_id"]] if replay else None
            if (replay != previous or cp_receipt["predecessor_cp"] != clinical
                    or turn["adjacent_checkpoint_ids"] != expected_ids):
                raise ValueError("CHECKPOINT_PREDECESSOR_RECEIPT_MISMATCH")
            valid_edge = clinical in earlier and all(
                nodes[point]["status"] == "PROVISIONAL_READY" and nodes[point]["construction_status"] == "verified"
                for point in (cp, clinical)
            )
            state, count = cp_receipt["visibility_review"], cp_receipt["selection_issues"]
            local = cp in arm["local_issue_checkpoints"] or state == REVIEW_FLAG or bool(count)
            flag_mismatch = (state == REVIEW_FLAG) != bool(count)
            points.append({"segment": segment, "position": len(earlier) + 1, "checkpoint": cp,
                           "checkpoint_id": cp_receipt["checkpoint_id"],
                           "replay_predecessor": replay, "episode_predecessor": clinical,
                           "confirmed_episode_predecessor": clinical if valid_edge else None,
                           "local_review": local, "visibility_review": state,
                           "selection_issue_count": count, "visibility_flag_count_disagree": flag_mismatch,
                           "visibility_source_selection_issue_count": selections.get(cp, {}).get("source_selection_issues")})
            earlier[cp] = points[-1]
            previous = cp
    return dependency_points(points)


def dependency_points(points):
    pending, history = {}, {}
    dependencies = []
    for point in points:
        cp, segment = point["checkpoint"], point["segment"]
        replay = point["replay_predecessor"]
        clinical = point["confirmed_episode_predecessor"]
        replay_pending = sorted(history.get((segment, replay), ()))
        clinical_pending = sorted(pending.get((segment, clinical), ()))
        local = {cp} if point["local_review"] else set()
        history[segment, cp] = local.union(replay_pending)
        pending[segment, cp] = local.union(clinical_pending)
        dependencies.append({key: value for key, value in point.items() if key != "checkpoint_id"} | {
            "depends_on_local_review_in_replay": replay_pending,
            "depends_on_local_review_in_episode": clinical_pending,
        })
    return dependencies


def inventory(index_path, upstream, pi_review, out, kit):
    raw = index_path.read_bytes()
    index = json.loads(raw)
    snapshot = out / "upstream-source"
    snapshot.mkdir(parents=True, exist_ok=True, mode=0o700)
    previous_file = snapshot / "run-index.json"
    if previous_file.is_file():
        previous = previous_file.read_bytes()
        (snapshot / f"index-{sha256(previous).hexdigest()}.json").write_bytes(previous)
    index_hash = sha256(raw).hexdigest()
    (snapshot / f"index-{index_hash}.json").write_bytes(raw)
    order_file = Path(index["frozen_order"])
    freeze = read_json(order_file)
    if digest(freeze["cases"]) != freeze["case_order_sha256"] or (
            freeze["case_order_sha256"] != index["frozen_order_sha256"]):
        raise ValueError("UPSTREAM_FROZEN_ORDER_CONTENT_MISMATCH")
    patients = sorted(freeze["cases"], key=lambda row: row["case_order"])
    by_alias = {row["patient_alias"]: row["patient_uid"] for row in patients}
    by_uid = set(by_alias.values())
    frozen_old = read_json(Path(freeze["deduplication"]["old_uid_source"]))
    prior_uids = {row["patient_uid"] for row in frozen_old["selected"]}
    if set(by_alias) != set(index["cases"]) or len(by_uid) != len(patients):
        raise ValueError("UPSTREAM_UID_OR_QUEUE_MISMATCH")
    studied = read_json(out / "frozen-run.json")
    studied_uids = {by_alias[alias]: subject for alias, subject in studied["patient_map"].items()}
    public_bytes = subprocess.check_output(
        ["git", "show", f"{PUBLIC_COMMIT}:docs/episode-v1.2/{PUBLIC_MEMBER}"], cwd=upstream)
    with ZipFile(kit) as package:
        kit_bytes = package.read(PUBLIC_MEMBER)
    public = json.loads(public_bytes)
    public_index = {row["patient_alias"]: row for row in public["rows"]
                    if row["reconstruction_model"] == DEEPSEEK and row["patient_alias"] in by_alias}
    pi_path = pi_review / "staging/补评与扩展"
    pi_rows = {row["候选编号"]: row for row in read_csv(pi_path / "扩展候选患者30例.csv")}
    pi_receipt = read_json(pi_path / "上游冻结回读核对.json")
    rows, points, private_trace = [], [], []
    for patient in patients:
        alias = patient["patient_alias"]
        label = f"候选{patient['case_order']:02}"
        case = index["cases"][alias]
        arm = case["models"][DEEPSEEK]
        if case["source_bundle_sha256"] != patient["source_bundle_sha256"]:
            raise ValueError(f"UPSTREAM_SOURCE_BUNDLE_MISMATCH:{label}")
        status = arm["status"]
        evidence, problem = [], None
        if arm.get("readback"):
            try:
                evidence = read_arm(arm, case["runner_alias"], index["accepted_execution_commits"])
            except (KeyError, OSError, TypeError, ValueError) as exc:
                problem = type(exc).__name__ if not isinstance(exc, ValueError) else str(exc)
        study_subject = studied_uids.get(patient["patient_uid"])
        study_snapshot_relation = None
        if study_subject:
            readback = arm.get("readback") or {}
            trial = studied["cases"][alias]
            current = (readback.get("sha256"), readback.get("episode_sha256"))
            before = (trial["frozen_sha256"], trial["episode_sha256"])
            study_snapshot_relation = ("UNVERIFIED" if not evidence else
                                       "UNCHANGED" if current == before else "CHANGED")
        pi_record, previous = pi_rows[label], public_index[alias]
        local = [point["checkpoint"] for point in evidence if point["local_review"]]
        dependent = [point["checkpoint"] for point in evidence if
                     point["depends_on_local_review_in_replay"] or point["depends_on_local_review_in_episode"]]
        discrepancy = [point["checkpoint"] for point in evidence if point["visibility_flag_count_disagree"]]
        if study_subject:
            disposition = "已评六例，按稳定UID去重"
        elif evidence:
            disposition = "按时点核对待审与依赖" if local else "新增可读候选"
        elif status in COMPLETED:
            disposition = "完成，待消费者回读核实"
        else:
            disposition = "待上游继续交付"
        order = [[point["checkpoint"] for point in evidence if point["segment"] == seg]
                 for seg in sorted({point["segment"] for point in evidence})]
        points.extend({"candidate": label, **point} for point in evidence)
        rows.append({"candidate": label, "public_alias": alias, "execution_commit": arm.get("execution_commit"),
                     "upstream_status": status, "request_completion": arm.get("request_completion"),
                     "prior_study_subject": study_subject, "overlap_prior_ten": patient["patient_uid"] in prior_uids,
                     "study_frozen_source_relation": study_snapshot_relation,
                     "public_status": previous["source_status"], "public_readable_points": previous["readable_decision_points"],
                     "pi_status": pi_record["DeepSeek状态"], "pi_readable_points": int(pi_record["DeepSeek回读时点数"] or 0),
                     "declared_frozen_points": arm.get("frozen_checkpoints"),
                     "readable_points": len(evidence), "frozen_order": order,
                     "confirmed_episode_edges": [f"{point['checkpoint']}←{point['confirmed_episode_predecessor']}"
                                                 for point in evidence if point["confirmed_episode_predecessor"]],
                     "local_review": local, "descendants_requiring_dependency_check": dependent,
                     "local_status_count_disagree": discrepancy, "consumer_check": problem or
                     ("VERIFIED" if evidence else "NO_CONSUMER_READBACK_IN_INDEX"),
                     "planning_status": disposition})
        private_trace.append({"candidate": label, "artifact_readback": arm.get("readback"),
                              "e2e_receipt": arm.get("e2e_receipt"), "error": problem})
    next_batch = [row for row in rows if row["readable_points"] and not row["prior_study_subject"]]
    summary = {"snapshot_utc": index["updated_at_utc"], "snapshot_sha256": index_hash,
               "frozen_order_file_sha256": file_hash(order_file),
               "public_commit": PUBLIC_COMMIT, "public_kit_index_identical": public_bytes == kit_bytes,
               "public_snapshot_utc": public["snapshot_as_of_utc"],
               "pi_snapshot_utc": pi_receipt["索引更新UTC"],
               "queue_patients": len(rows), "duplicate_stable_uids": len(rows) - len(by_uid),
               "overlap_prior_ten": len(by_uid & prior_uids), "overlap_studied_six": len(by_uid & studied_uids.keys()),
               "study_frozen_source_changes": [row["candidate"] for row in rows
                                               if row["study_frozen_source_relation"] == "CHANGED"],
               "deepseek_status": dict(Counter(row["upstream_status"] for row in rows)),
               "consumer_verified_patients": sum(bool(row["readable_points"]) for row in rows),
               "consumer_verified_points": sum(row["readable_points"] for row in rows),
               "new_planning_patients": len(next_batch), "new_planning_points": sum(row["readable_points"] for row in next_batch),
               "new_planning_confirmed_edges": sum(len(row["confirmed_episode_edges"]) for row in next_batch),
               "new_with_local_review": sum(bool(row["local_review"]) for row in next_batch),
               "new_local_review_points": sum(len(row["local_review"]) for row in next_batch),
               "new_consumer_declared_only": [row["candidate"] for row in rows if row["upstream_status"] in COMPLETED
                                              and not row["readable_points"]],
               "new_decision_calls": 0}
    _json(snapshot / f"source-verification-{index_hash}.json", private_trace)
    directory = out / "upstream"
    for name, table in (("queue", rows), ("checkpoints", points), ("next-batch", next_batch)):
        write_csv(directory / f"{name}.csv", [
            {key: json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value
             for key, value in row.items()} for row in table])
    _json(directory / "summary.json", summary)
    return summary


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--index", type=Path, default=INDEX)
    parser.add_argument("--upstream", type=Path, default=V07.parent.parent)
    parser.add_argument("--pi-review", type=Path, default=PI_REVIEW)
    parser.add_argument("--output", type=Path, default=RUN)
    parser.add_argument("--kit", type=Path, default=Path.home() / "Downloads/PDAC_v07_Overnight_Kit_882bfd9.zip")
    args = parser.parse_args()
    result = inventory(args.index, args.upstream, args.pi_review, private_path(args.output), args.kit)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
