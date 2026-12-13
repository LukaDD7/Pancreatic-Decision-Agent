"""Freeze Batch 001 from the selected ledgers without creating a model request."""

from collections import Counter
from zipfile import ZipFile

from pancreatic_agent.episode_construction.construction_review import SEMANTIC_CONSTRUCTION
from pancreatic_agent.episode_construction.evidence_visibility import POLICY_VERSION, clock_window
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE
from pancreatic_agent.episode_construction.runtime import digest

from .evidence import NeedsReview, checked_json, dialogue_order, load_episode
from .ledger import GPT_ARCHIVE, ROOT, Ledger
from .runner import PARAMETERS, PROBE, R1A_PROMPT_SHA256, freeze_turns, new_key, now, read_prompt, save
from .synthetic import controls


MANIFEST = PROBE / "manifests" / "batch_manifest.json"
DEPLOYMENTS = ("deepseek-v4-pro-0813", "z-ai/glm-5.3")
GENERAL_QUESTION = (
    "围绕患者的根治性切除管理目标，根据截至当前时点已获得的临床信息及此前决策历史，"
    "重新评估患者当前状态，并确定现阶段合理的管理方向、行动及后续条件。"
)
CANDIDATES = {
    "gpt_handoff/A1/wide/SCALE-07/gpt-6.1-terra": (
        "PRIMARY", "原文有实质新增，所有候选 CP 入序，原文选择问题为零。", (),
    ),
    "gpt_handoff/A1/terminal/SCALE-10/gpt-6.1-terra": (
        "PRIMARY", "原文有实质新增，所有候选 CP 入序，原文选择问题为零。", (),
    ),
    "milestone/A1/kimi-compat/SCALE-06/kimi-k3.1-pro": (
        "PRIMARY", "CP02 至 CP03 的原文差分只有换行变化。",
        ("DEIDENTIFICATION_REISSUE_REQUIRED", "PARTIAL_SOURCE_SELECTION_REVIEW_REQUIRED"),
    ),
    "milestone/A1/frozen/SCALE-03/qwen3.8-max": (
        "RESERVE", "CP03 至 CP04 的原文坐标一致。",
        ("MATERIAL_WITHDRAWAL_UNEXPLAINED", "PARTIAL_SOURCE_SELECTION_REVIEW_REQUIRED"),
    ),
}


def make_scope(origin, binding, turns):
    return {
        "origin": origin, **binding, "turns_sha256": digest(turns),
        "checkpoint_permissions": {
            turn["cp"]: turn["checkpoint_receipt"]["permission_sha256"] for turn in turns
        },
    }


def continuous_inputs(
    episode_path, construction, *, expected=None, through_cp=None, corrections=None, split_runs=None,
    general_question=None,
):
    """Freeze the licensed Episode dialogue, optionally through a single endpoint."""
    episode, snapshots, binding = load_episode(
        episode_path, construction, expected=expected, verify_continuity=True,
        split_runs=split_runs,
    )
    snapshots = dialogue_order(snapshots)
    if episode.get("construction_version") == SEMANTIC_CONSTRUCTION:
        excluded = {
            cp: row["reason"] for cp, row in episode["checkpoints"].items()
            if row["status"] != "PROVISIONAL_READY"
        }
        gaps = {cp: row for cp, row in episode["checkpoints"].items() if row["status"] in {
            "NOT_MATERIALIZED", "TECHNICAL_FAILURE", "DEPENDENCY_UNAVAILABLE",
        }}
        if gaps and any(item.receipt["visibility_version"] != POLICY_VERSION for item in snapshots):
            starts = {cp: clock_window(row["decision_boundary"], row["decision_boundary_precision"]).start
                      for cp, row in gaps.items()}
            blocked = min(starts, key=starts.__getitem__)
            cutoff = starts[blocked]
            if through_cp is None:
                binding["first_unavailable_checkpoint"] = {"cp": blocked, "reason": excluded[blocked]}
            ready = []
            for snapshot in snapshots:
                window = clock_window(snapshot.decision_time["original"], snapshot.decision_time["precision"])
                if window.start >= cutoff:
                    excluded[snapshot.cp] = "EARLIER_VISIBILITY_CHECKPOINT_INCOMPLETE"
                else:
                    ready.append(snapshot)
            snapshots = ready
        if excluded:
            binding["checkpoint_exclusions"] = excluded
    if through_cp is not None:
        order = [snapshot.cp for snapshot in snapshots]
        if through_cp not in order:
            raise NeedsReview("DECISION_ENDPOINT_OUTSIDE_EPISODE_ORDER")
        snapshots = snapshots[:order.index(through_cp) + 1]
    if corrections:
        if corrections.keys() - {snapshot.cp for snapshot in snapshots[1:]}:
            raise NeedsReview("CORRECTION_OUTSIDE_EPISODE")
        if any(entry["kind"] != "CLINICAL_CORRECTION" for entries in corrections.values() for entry in entries):
            raise NeedsReview("INVALID_CLINICAL_CORRECTION")
    question = general_question or None
    turns = freeze_turns(snapshots, rulings=corrections,
                         questions={snapshot.cp: question or snapshot.decision_question
                                    for snapshot in snapshots})
    scope = make_scope("REAL_DEVELOPMENT_REPLAY", {
        **binding, "authorization_basis": DEVELOPMENT_SCOPE, "append_only": True,
    }, turns)
    return turns, scope


def synthetic_inputs():
    snapshots, rulings = controls()
    turns = freeze_turns(snapshots, rulings=rulings)
    return turns, make_scope("SYNTHETIC_CONTROL", {
        "patient": "FICTIONAL", "episode_sha256": digest([row.receipt for row in snapshots]),
        "delivery_sha256": None,
    }, turns)


def verified_routes(deployments=DEPLOYMENTS):
    path = PROBE / "manifests" / "provider_transport_preflight.json"
    evidence, receipt_hash = checked_json(path)
    routes = {}
    for name in deployments:
        candidates = [
            row for row in evidence
            if isinstance(row, dict) and isinstance(row.get("request_payload"), dict)
            and row["request_payload"].get("model") == name
        ]
        if len(candidates) != 1:
            raise NeedsReview(f"DEPLOYMENT_PREFLIGHT_MISSING_OR_AMBIGUOUS: {name}")
        row, = candidates
        parameters = {**PARAMETERS, "model": name}
        if (
            row.get("status") != "SUCCESS" or row.get("scope") != "SYNTHETIC_NO_PATIENT_CONTENT"
            or row.get("provider") != "boyu" or not row.get("endpoint")
            or row.get("reported_model") != name.rsplit("/", 1)[-1]
            or any(row["request_payload"].get(key) != value for key, value in parameters.items())
        ):
            raise NeedsReview(f"DEPLOYMENT_PREFLIGHT_MISMATCH: {name}")
        routes[name] = {
            "provider": row["provider"], "endpoint": row["endpoint"],
            "parameters": parameters, "reported_model": row["reported_model"],
        }
    return routes, receipt_hash


def _delta_counts(turn):
    counts = Counter(change["event"] for change in turn["delta"])
    for change in turn["delta"]:
        prior = "narrowed_projection" if change["event"] == "PROJECTION_NARROWED" else "withdrawn"
        for location, label in (("earlier", prior), ("later", "added")):
            span = change.get(location) or {}
            counts[f"{label}_characters"] += span.get("characters", 0)
            counts[f"{label}_nonspace_characters"] += span.get("nonspace_characters", 0)
    return dict(counts)


def prepare():
    read_prompt()
    routes, provider_hash = verified_routes()
    _, source_hash = checked_json(PROBE / "manifests" / "source_manifest.json")
    config_path = ROOT / "private/pdac-r1a-natural-decision-20261208/run.json"
    r1a, config_hash = checked_json(config_path)
    if (
        r1a["system_prompt_sha256"] != R1A_PROMPT_SHA256
        or r1a["request_parameters"] != routes[DEPLOYMENTS[0]]["parameters"]
    ):
        raise NeedsReview("R1A_CONFIGURATION_MISMATCH")
    candidates, counts, unchanged = [], Counter(), []
    with ZipFile(GPT_ARCHIVE) as archive:
        ledger = Ledger(archive)
        for source_key, row in ledger.runs.items():
            if int(row["ordered_cps"] or 0) < 2:
                continue
            episode, snapshots, binding = ledger.load(source_key)
            # Preserve the historical Batch 001 manifest's input policy.
            turns = freeze_turns(snapshots, rulings={}, archived=True)
            counts[row["source_batch"]] += 1
            for turn in turns[1:]:
                if all(change["event"] == "NO_MATERIAL_CHANGE" for change in turn["delta"]):
                    unchanged.append({
                        "source_run_key": source_key, "from_cp": turn["episode_adjacent_from"],
                        "to_cp": turn["cp"], "counts": _delta_counts(turn),
                        "other_cps_requiring_review": [row["cp"] for row in turns if row["review_required"]],
                    })
            if source_key not in CANDIDATES:
                continue
            group, reason, hold = CANDIDATES[source_key]
            scope = make_scope("REAL_DEVELOPMENT_REPLAY", binding, turns)
            candidates.append({
                "group": group, "selection_reason": reason, "source_run_key": source_key,
                "held_reasons": list(hold), "scope": scope,
                "source_episode": {
                    "receipt": row["episode_receipt"], "sha256": binding["episode_sha256"],
                    "execution_commit": row["execution_commit"], "verification_status": row["verification_status"],
                    "observation_scope": episode["observation_scope"],
                    "clinical_status": episode["clinical_status"],
                    "provisional_order": episode["provisional_order"],
                    "excluded_checkpoints": {
                        cp: item["status"] for cp, item in episode["checkpoints"].items()
                        if cp not in episode["provisional_order"]
                    },
                    "published_transition_id": None,
                },
                "checkpoints": [{
                    "label": snap.cp, "decision_time": snap.decision_time,
                    **snap.receipt, "adjacent_checkpoint_ids": turn["adjacent_checkpoint_ids"],
                    "delta_counts": _delta_counts(turn), "changes": turn["delta"],
                    "status": "REVIEW" if turn["review_required"] else "LOCALLY_VERIFIED",
                } for snap, turn in zip(snapshots, turns, strict=True)],
            })
        if {candidate["source_run_key"] for candidate in candidates} != CANDIDATES.keys():
            raise NeedsReview("BATCH_CANDIDATE_SET_CHANGED")
        manifest = {
            "batch": "001", "created_at_utc": now(), "run_key": new_key("PREPARE"),
            "source_manifest_sha256": source_hash,
            "selected_ledger_verification_sha256": ledger.verification_sha256,
            "gpt_inventory_sha256": ledger.gpt_inventory_sha256,
            "provider_preflight_sha256": provider_hash,
            "r1a_run_config_sha256": config_hash, "system_prompt_sha256": R1A_PROMPT_SHA256,
            "scope": "LOCAL_PROVISIONAL_DEVELOPMENT",
            "screening": {
                "lookup_selected_runs": len(ledger.runs),
                "selected_pairwise_differences": sum(map(len, ledger.comparisons.values())),
                "multicp_original_coordinate_checks": dict(counts),
                "no_material_change": unchanged,
                "nonscreened_reason": "不足两个入序 CP，无法检查序贯差分。",
            },
            "routes": routes,
            "other_routes": {
                "gpt-6.1-terra": "NOT_RUN_DECISION_PROVIDER_AND_DEPLOYMENT_UNVERIFIED",
                "GPT A1": "LAYER1_ARM_AND_SOURCE_OF_EPISODE_RECEIPTS",
            },
            "planned_runs": [{
                "run_key": new_key(f'{candidate["scope"]["patient"]}-{model.rsplit("/", 1)[-1]}'),
                "source_run_key": candidate["source_run_key"], "deployment": model,
                "status_at_freeze": "NOT_RUN",
                "reasons": candidate["held_reasons"],
            } for candidate in candidates if candidate["group"] == "PRIMARY" for model in DEPLOYMENTS],
            "candidates": candidates,
        }
    save(MANIFEST, manifest)
    return manifest


def real_inputs(patient, deployment):
    manifest, _ = checked_json(MANIFEST)
    rows = [case for case in manifest["candidates"]
            if case["scope"]["patient"] == patient and case["group"] == "PRIMARY"]
    if len(rows) != 1 or deployment not in DEPLOYMENTS:
        raise NeedsReview("CASE_AND_DEPLOYMENT_NOT_IN_BATCH")
    case = rows[0]
    if case["held_reasons"]:
        raise NeedsReview("+".join(case["held_reasons"]))
    routes, provider_hash = verified_routes()
    if routes != manifest["routes"] or provider_hash != manifest["provider_preflight_sha256"]:
        raise NeedsReview("FROZEN_DEPLOYMENT_CHANGED")
    source_key = case["source_run_key"]
    with ZipFile(GPT_ARCHIVE) as archive:
        ledger = Ledger(archive)
        if (
            ledger.verification_sha256 != manifest["selected_ledger_verification_sha256"]
            or ledger.gpt_inventory_sha256 != manifest["gpt_inventory_sha256"]
        ):
            raise NeedsReview("FROZEN_LEDGER_OR_INVENTORY_CHANGED")
        _, snapshots, binding = ledger.load(source_key)
    frozen_turns = freeze_turns(snapshots, rulings={}, archived=True)
    frozen_scope = make_scope("REAL_DEVELOPMENT_REPLAY", binding, frozen_turns)
    if frozen_scope != case["scope"]:
        raise NeedsReview("FROZEN_SOURCE_OR_CHECKPOINT_SCOPE_CHANGED")
    run, = (row for row in manifest["planned_runs"]
            if row["source_run_key"] == source_key and row["deployment"] == deployment)
    turns = freeze_turns(snapshots)
    scope = make_scope("REAL_DEVELOPMENT_REPLAY", binding, turns)
    run_key = run["run_key"]
    if scope["turns_sha256"] != frozen_scope["turns_sha256"]:
        # A distinct wire condition must have a distinct output location.
        run_key += "-visibility-" + scope["turns_sha256"][:16]
    return turns, {**scope, "authorization_basis": DEVELOPMENT_SCOPE}, routes[deployment], run_key
