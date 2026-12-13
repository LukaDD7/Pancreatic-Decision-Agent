"""Read prespecified Track A deliveries and keep their source qualification in Track B."""

import json
import os
import re
import subprocess
import sys
from pathlib import Path

from pancreatic_agent.episode_construction.runtime import digest

from ..natural_decision_probe.runner import ROOT, _check_turns, _replace_receipt, bind_development_run, now
from ..pairwise_evolution_pilot.execution import freeze_file
from .inputs import CASES, Case, load, require, text_hash, bytes_hash, read_case


TRACK_A_ROOT = ROOT.parent / "PDAC_Track_A_Automation"
TRACK_A_RUN = TRACK_A_ROOT / "private/track-a-automation-20261213"
TRACK_A_VERIFIER = TRACK_A_ROOT / "private/question-fix-worktree"
FALLBACK = {"batch-1": ("SCALE-02", "SCALE-01"),
            "batch-2": ("SCALE-08", "SCALE-06", "SCALE-10"),
            "batch-3-locked": ("SCALE-03", "SCALE-04", "SCALE-07")}
BATCHES = tuple(FALLBACK)
USABLE = {"COMPLETED", "COMPLETED_WITH_SELECTION_ISSUES"}


def local_path(value, underneath):
    candidate = Path(value).resolve()
    require(candidate.is_relative_to(underneath.resolve()), "TRACK_A_PATH_SCOPE")
    return candidate


def wrapper(frozen, patient, delivery_sha, system, frozen_hash, routes, *, verification):
    """Consume the exact User strings after checks of the producer's signed scope and prefix."""
    require(frozen["classification"] == "FROZEN_DOWNSTREAM_USER_INPUT_NOT_EXECUTED"
            and frozen["decision_model_called"] is False
            and verification["sha256"] == frozen_hash
            and verification["episode_sha256"] == frozen["episode_sha256"]
            and verification["decision_provider_calls"] == 0, "TRACK_A_FROZEN_CLASSIFICATION")
    segments = frozen.get("segments") or [{"turns": frozen["turns"], "scope": frozen["scope"], "restart": None}]
    require((frozen["scope"] is None) == (len(segments) > 1)
            and [row for segment in segments for row in segment["turns"]] == frozen["turns"]
            and len(segments) == len(verification["segments"]), "TRACK_A_SEGMENT_INDEX")
    starts, permissions = [], {}
    count = 0
    for index, (segment, checked) in enumerate(zip(segments, verification["segments"], strict=True)):
        turns, scope, restart = (segment[key] for key in ("turns", "scope", "restart"))
        require((restart is None if index == 0 else isinstance(restart, dict)
                 and restart.get("basis") == "EXPLICIT_RANGE_OR_SOURCE_RESTRICTION"
                 and restart.get("first_affected_checkpoint") in permissions
                 and bool(restart.get("source_handle"))), "TRACK_A_RESET")
        require(scope["patient"] == patient and scope["episode_sha256"] == frozen["episode_sha256"]
                and scope["origin"] == "REAL_DEVELOPMENT_REPLAY" and scope["delivery_sha256"] == delivery_sha
                and scope["append_only"] is True and checked["turns_sha256"] == scope["turns_sha256"]
                and set(scope["checkpoint_permissions"]).isdisjoint(permissions)
                and not set(scope["checkpoint_permissions"]).intersection(scope.get("checkpoint_exclusions", {})),
                "TRACK_A_PERMISSION_SCOPE")
        _check_turns(turns, scope, sequential=True)
        for name, route in routes.items():
            bind_development_run(scope, route, f"track-b-v041-ingress/{name}")
        users, prefixes = [], []
        for turn in turns:
            if users:
                users.append({"role": "assistant", "content": "LOCAL_TRANSPORT_CHECK"})
            users.append({"role": "user", "content": turn["user"]})
            prefixes.append(digest([{"role": "system", "content": "Local transport contract check."}, *users]))
            body = json.loads(turn["user"])
            require(body["checkpoint"] == turn["cp"] and bool(body["decision_question"].strip())
                    and all(entry["supplied_at"] in {item["cp"] for item in turns[:len(prefixes)]}
                            for entries in turn["source_index"].values() for entry in entries),
                    "TRACK_A_USER_SOURCE_PREFIX")
        require(checked["order"] == [row["cp"] for row in turns] and checked["prefix_sha256"] == prefixes,
                "TRACK_A_EXACT_USER_PREFIX")
        starts.append(count)
        count += len(turns)
        permissions.update(scope["checkpoint_permissions"])
    first = segments[0]["scope"]
    combined = {**first, "checkpoint_permissions": permissions, "turns_sha256": digest(frozen["turns"])}
    return Case(patient, tuple(frozen["turns"]), combined, system, frozen_hash, tuple(starts))


def offline_verify(verifier, archive, receipt_dir, out, patient):
    """Use the producer's verifier with scratch in Track B. Its transport is a local stub."""
    git = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=verifier, text=True).strip()
    check = (
        "from pathlib import Path\nimport json,sys\n"
        "from scripts.cohort_construction.p2_checkpoint_harness.audit_track_a import verify\n"
        "print(json.dumps(verify(Path(sys.argv[1]),Path(sys.argv[2]),receipt_dir=Path(sys.argv[3]))))"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    result = subprocess.run([sys.executable, "-B", "-c", check, str(archive), str(out), str(receipt_dir)],
                            cwd=verifier, text=True, capture_output=True, env=env)
    if result.returncode:
        lines = result.stderr.strip().splitlines()
        detail = lines[-1] if lines else "no diagnostic"
        _replace_receipt(out / "inventory" / patient / "offline-verifier-error.json",
                         {"commit": git, "detail": detail})
        require(False, "TRACK_A_OFFLINE_VERIFIER_FAILED")
    return json.loads(result.stdout), git


def automation_delivery(root, batch, patient, prepared, plan_hash, preflight_hash, holds):
    work = root / batch / patient
    process_path = work / "receipt.json"
    if not process_path.is_file():
        return None, {"status": "NOT_DELIVERED", "upstream": "RUNNING_OR_INTERRUPTED" if (
            work / "process.log").is_file() else "QUEUED"}
    process = load(process_path)
    commit = process["execution_commit"]
    batch_receipts = [load(path) for path in work.parent.glob("batch*.json")]
    require(process["patient_alias"] == patient and any(
        patient in meta["patient_aliases"] and meta["execution_commit"] == commit
        and (plan_hash is None or meta["plan_sha256"] == plan_hash)
        and meta["source_preflight_sha256"] == preflight_hash for meta in batch_receipts), "TRACK_A_BATCH_BINDING")
    if not process.get("run_dir"):
        return None, {"status": "UNCONSUMABLE", "reason": "NO_CONSTRUCTION_RUN", "source_commit": commit}
    archive = local_path(process["run_dir"], work)
    first = archive / "e2e-result.json"
    if not first.is_file():
        return None, {"status": "NOT_DELIVERED", "upstream": "NO_E2E_RECEIPT", "source_commit": commit}
    prior = load(first)
    if prior["status"] not in USABLE or not prior.get("frozen_user_inputs"):
        reason = (prior.get("freeze_error") or {}).get("error", "NO_FROZEN_DECISION_DELIVERY")
        return None, {"status": "UNCONSUMABLE", "upstream": prior["status"], "source_commit": commit,
                      "reason": reason}
    held = commit in holds.get("affected_execution_commits", [])
    receipt_dir = root / "question-refreeze" / patient if held else archive
    if held and not (receipt_dir / "verify.json").is_file():
        return None, {"status": "NOT_DELIVERED", "upstream": "QUESTION_RELEASE_HELD", "source_commit": commit}
    e2e = load(receipt_dir / "e2e-result.json")
    metadata = {"source_commit": commit,
                "upstream": e2e["status"], "refreeze": held,
                "local_issue_checkpoints": e2e.get("local_issue_checkpoints", []),
                "upstream_missing": e2e.get("missing_checkpoints", {})}
    if e2e["status"] not in USABLE or not e2e.get("frozen_user_inputs"):
        return None, {"status": "UNCONSUMABLE", **metadata, "reason": "NO_FROZEN_DECISION_DELIVERY"}
    require(e2e["patient_alias"] == patient and Path(e2e["construction_run"]).resolve() == archive
            and e2e["decision_model_called"] is False and e2e.get("general_question_applied") is True,
            "TRACK_A_E2E_RELEASE")
    candidates = [receipt_dir / name for name in ("frozen-user-inputs.json", "frozen-decision-users.json")
                  if (receipt_dir / name).is_file()]
    path = local_path(e2e["frozen_user_inputs"], receipt_dir)
    require(path in candidates and (not held or prior.get("frozen_user_inputs") and
            e2e.get("original_frozen_sha256") == bytes_hash(
                local_path(prior["frozen_user_inputs"], archive).read_bytes())), "TRACK_A_RELEASE_FILE")
    config = load(archive / "pre-run-freeze.json")
    require(config["patient_alias"] == patient and config["delivery_file_sha256"] == prepared["delivery_sha256"]
            and config["execution_commit"] == commit, "TRACK_A_AUTHORIZED_SOURCE")
    return (archive, receipt_dir, path, e2e), metadata


def seal_new(out, patient, source, record, prepared, verifier, system, routes):
    archive, receipt_dir, path, e2e = source
    local = out / "expansion" / patient / "ingress"
    frozen_bytes = path.read_bytes()
    frozen_hash = bytes_hash(frozen_bytes)
    frozen = json.loads(frozen_bytes)
    if frozen.get("classification") == "FROZEN_DOWNSTREAM_USER_INPUT_NOT_EXECUTED":
        episode = local_path(e2e["episode"], archive.parent)
        episode_data = load(episode)
        require(e2e["episode"] == frozen["episode"]
                and bytes_hash(episode.read_bytes()) == frozen["episode_sha256"]
                and e2e["frozen_user_turn_count"] == len(frozen["turns"])
                and e2e["frozen_segment_count"] == len(frozen.get("segments") or [frozen])
                and set(episode_data["provisional_order"]) == {row["cp"] for row in frozen["turns"]},
                "TRACK_A_EPISODE_BINDING")
        published = receipt_dir / "verify.json"
        if not published.is_file() and not e2e.get("refreeze_classification"):
            published = archive.parent.parent / "verify.json"
        if (local / "receipt.json").is_file():
            saved = load(local / "receipt.json")
            verification, verifier_commit = saved["verification"], saved["verifier_commit"]
            if published.is_file():
                require(load(published) == verification, "TRACK_A_READBACK_DISAGREEMENT")
        elif published.is_file():
            verification = load(published)
            verifier_commit = "published Track A readback"
        else:
            verification, verifier_commit = offline_verify(verifier, archive, receipt_dir, out, patient)
        require(Path(verification["frozen"]).resolve() == path, "TRACK_A_VERIFIED_RELEASE_FILE")
        case = wrapper(frozen, patient, prepared["delivery_sha256"], system, frozen_hash, routes,
                       verification=verification)
    else:
        # The other producer format is a PI-Review directory with a witnessed transport prefix.
        audit_path = path.parent.parent / "delivery-audit.json"
        audit = load(audit_path)
        git = load(audit_path.parent / "git-receipt.json")
        require(git["delivery_audit_sha256"] == bytes_hash(audit_path.read_bytes())
                and git["commit"] == git["confirmed_remote_commit"] == audit["code"]["commit"]
                and git["commit"] == record["source_commit"], "TRACK_A_PI_REVIEW_BINDING")
        info = audit["cases"][patient]
        manifest = load(path.parent / "manifest.json")
        files = {}
        case = read_case(lambda name: (audit_path.parent / name).read_bytes(), patient,
                         tuple(manifest["checkpoint_order"]), frozen_hash, files, info)
        require(case.scope["delivery_sha256"] == prepared["delivery_sha256"] and case.system == system,
                "TRACK_A_PI_REVIEW_SCOPE")
        verification = {name: bytes_hash(data) for name, data in files.items()}
        verifier_commit = git["commit"]
    local.mkdir(mode=0o700, exist_ok=True, parents=True)
    copied = local / path.name
    if not copied.is_file():
        with copied.open("xb") as stream:
            stream.write(frozen_bytes)
        copied.chmod(0o400)
    require(bytes_hash(copied.read_bytes()) == frozen_hash, "TRACK_A_COPIED_FREEZE_CHANGED")
    freeze_file(local / "receipt.json", {
        **record, "source_file": str(path), "source_sha256": frozen_hash,
        "episode_sha256": frozen["episode_sha256"], "delivery_sha256": prepared["delivery_sha256"],
        "verifier_commit": verifier_commit, "verification": verification, "order": list(case.order),
        "segment_starts": list(case.segment_starts), "user_sha256": {row["cp"]: text_hash(row["user"])
                                                                for row in case.turns},
    })
    return case


def inventory(out, root, verifier, system, routes, *, exclude=(), fallback=FALLBACK, retained=None):
    root = root.resolve()
    plan_path, checked_path = root / "plan.json", root / "source-preflight.json"
    plan = load(plan_path)["batches"] if plan_path.is_file() else fallback
    all_patients = [patient for batch in BATCHES for patient in plan[batch]]
    require(len(all_patients) == len(set(all_patients)) <= 8
            and all(re.fullmatch(r"SCALE-(0[1-9]|10)", patient) and patient not in CASES for patient in all_patients)
            and sum(len(plan[batch]) for batch in BATCHES[:2]) <= 5, "TRACK_A_BATCH_ORDER")
    preparation = load(checked_path)["cases"] if checked_path.is_file() else []
    prepared = {row["alias"]: row for row in preparation if row["status"] == "PREPARED"}
    exposures = root / "prior-development-exposure.json"
    historical = load(exposures)["cases"] if exposures.is_file() else {}
    holds = root / "question-release-hold.json"
    holds = load(holds) if holds.is_file() else {}
    plan_hash = bytes_hash(plan_path.read_bytes()) if plan_path.is_file() else None
    preflight_hash = bytes_hash(checked_path.read_bytes()) if checked_path.is_file() else None
    accepted, results = {}, {}
    for batch in BATCHES:
        for patient in plan[batch]:
            record = {"batch": batch, "patient": patient, "historical_development": historical.get(patient, [])}
            if patient in exclude:
                results[patient] = {**record, "status": "EXCLUDED_BY_PROTOCOL"}
                continue
            if retained and patient in retained:
                accepted[patient] = retained[patient]
                results[patient] = {**record, "status": "VERIFIED_FROZEN", "retained_first_delivery": True,
                                    "checkpoints": list(accepted[patient].order)}
                continue
            if patient not in prepared:
                results[patient] = {**record, "status": "PERMISSION_UNVERIFIED"}
                continue
            try:
                source, detail = automation_delivery(root, batch, patient, prepared[patient], plan_hash,
                                                     preflight_hash, holds)
                record.update(detail)
                if source:
                    accepted[patient] = seal_new(out, patient, source, record, prepared[patient],
                                                 verifier, system, routes)
                    record.update(status="VERIFIED_FROZEN", checkpoints=list(accepted[patient].order))
            except (OSError, RuntimeError, ValueError, KeyError, TypeError, subprocess.SubprocessError) as exc:
                record.update(status="UNCONSUMABLE", reason=str(exc) if str(exc).startswith("TB04_")
                              else type(exc).__name__)
            results[patient] = record
    status = {"checked_at": now(), "plan_sha256": plan_hash, "patients": results,
              "batch_order": {batch: list(plan[batch]) for batch in BATCHES}, "anchor_source": "v0.4 PI-Review"}
    path = out / "inventory/latest.json"
    previous = load(path) if path.is_file() else {}
    _replace_receipt(path, status)
    if previous.get("patients") != results:
        freeze_file(out / "inventory" / f"check-{status['checked_at'].replace(':', '')}.json", status)
    return accepted, status
