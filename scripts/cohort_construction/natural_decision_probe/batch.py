"""Freeze Batch 001 from the selected ledgers without creating a model request."""

from collections import Counter
from zipfile import ZipFile

from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE
from pancreatic_agent.episode_construction.runtime import digest

from .evidence import NeedsReview, checked_json
from .ledger import GPT_ARCHIVE, ROOT, Ledger
from .runner import PARAMETERS, PROBE, R1A_PROMPT_SHA256, freeze_turns, new_key, now, read_prompt, save
from .synthetic import controls


MANIFEST = PROBE / "manifests" / "batch_manifest.json"
DEPLOYMENTS = ("deepseek-v4-pro-0813", "z-ai/glm-5.3")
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


def synthetic_inputs():
    snapshots, rulings = controls()
    turns = freeze_turns(snapshots, rulings=rulings)
    return turns, make_scope("SYNTHETIC_CONTROL", {
        "patient": "FICTIONAL", "episode_sha256": digest([row.receipt for row in snapshots]),
        "delivery_sha256": None,
    }, turns)


def verified_routes():
    path = PROBE / "manifests" / "provider_transport_preflight.json"
    evidence, receipt_hash = checked_json(path)
    by_model = {row["request_payload"]["model"]: row for row in evidence}
    routes = {}
    for name in DEPLOYMENTS:
        row = by_model[name]
        parameters = {**PARAMETERS, "model": name}
        if (
            row["status"] != "SUCCESS" or row["scope"] != "SYNTHETIC_NO_PATIENT_CONTENT"
            or row["provider"] != "boyu"
            or row["reported_model"] != name.rsplit("/", 1)[-1]
            or any(row["request_payload"][key] != value for key, value in parameters.items())
        ):
            raise NeedsReview("DEPLOYMENT_PREFLIGHT_MISMATCH")
        routes[name] = {
            "provider": row["provider"], "endpoint": row["endpoint"],
            "parameters": parameters, "reported_model": row["reported_model"],
        }
    return routes, receipt_hash


def _delta_counts(turn):
    counts = Counter(change["event"] for change in turn["delta"])
    for location, label in (("earlier", "withdrawn"), ("later", "added")):
        for change in turn["delta"]:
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
            turns = freeze_turns(snapshots)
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
    turns = freeze_turns(snapshots)
    scope = make_scope("REAL_DEVELOPMENT_REPLAY", binding, turns)
    if scope != case["scope"]:
        raise NeedsReview("FROZEN_SOURCE_OR_CHECKPOINT_SCOPE_CHANGED")
    run, = (row for row in manifest["planned_runs"]
            if row["source_run_key"] == source_key and row["deployment"] == deployment)
    return turns, {**scope, "authorization_basis": DEVELOPMENT_SCOPE}, routes[deployment], run["run_key"]
