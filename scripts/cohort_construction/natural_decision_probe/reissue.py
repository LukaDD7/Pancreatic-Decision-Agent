"""Reissue permitted development excerpts after a source-bound privacy deletion."""

from dataclasses import asdict, replace
from hashlib import sha256
from itertools import pairwise
from pathlib import Path
from zipfile import Path as Member, ZipFile

from pancreatic_agent.episode_construction.evidence_visibility import subtract_ranges
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE
from pancreatic_agent.episode_construction.runtime import digest, identity
from scripts.cohort_construction.p2_checkpoint_harness.stages.privacy import (
    ADDRESS_REPLACEMENT, deidentify_text,
)

from .batch import MANIFEST, make_scope
from .evidence import NeedsReview, _archive, _passages, checked_json, narrower_projection_resets
from .ledger import GPT_ARCHIVE, PRIVATE, Ledger
from .runner import _check_turns, freeze_turns, private_path, save


def _byte_sha(path):
    return sha256(path.read_bytes()).hexdigest()


def _translate(start, end, removed):
    def offset(position):
        return position - sum(max(0, min(position, right) - left) for left, right in removed)

    return offset(start), offset(end)


def _apply_source_patch(sources, patch):
    handles = {(row.source_id, row.source_version): handle for handle, row in sources.items()}
    updated, deletions, removed_values = dict(sources), {}, set()
    for change in patch["changes"]:
        candidate = change["corrected_source"]
        handle = handles.get((candidate["source_id"], change["old_source_version"]))
        if handle is None or handle in deletions:
            raise NeedsReview("REDACTION_SOURCE_NOT_UNIQUE")
        source = sources[handle]
        if source.text_sha256 != change["old_text_sha256"] or source.patient_id != candidate["patient_id"]:
            raise NeedsReview("REDACTION_SOURCE_VERSION_UNVERIFIED")
        ranges, end = [], 0
        for span in change["removed_spans"]:
            left, right = span["start"], span["end"]
            value = source.text[left:right]
            if (not end <= left < right <= len(source.text)
                    or not source.text[:left].endswith(ADDRESS_REPLACEMENT)
                    or sha256(value.encode()).hexdigest() != span["removed_sha256"]):
                raise NeedsReview("REDACTION_RANGE_NOT_BOUND")
            ranges.append((left, right))
            removed_values.add(value)
            end = right
        if not ranges:
            raise NeedsReview("REDACTION_RANGE_NOT_BOUND")
        body = "".join(source.text[left:right] for left, right in subtract_ranges(0, len(source.text), ranges))
        # The source metadata remains the frozen archive metadata. The candidate
        # may supply only the new version and the exact corrected body.
        replacement = {**source.model_dump(mode="json"), "source_version": candidate["source_version"],
                       "text": body, "text_sha256": sha256(body.encode()).hexdigest()}
        if (replacement["source_version"] == source.source_version
                or candidate["text"] != body or candidate["text_sha256"] != replacement["text_sha256"]):
            raise NeedsReview("REDACTION_CHANGES_EXCEED_BOUND_SOURCE_PATCH")
        updated[handle] = type(source).model_validate(replacement, strict=True)
        deletions[handle] = ranges
    if any(deidentify_text(row.text) != row.text or any(value in row.text for value in removed_values)
           for row in updated.values()):
        raise NeedsReview("REISSUED_SOURCE_PRIVACY_CHECK_FAILED")
    return updated, deletions


def _translate_document(document, originals, corrected, deletions):
    handles = [handle for handle, _, _ in document.sources]
    if not deletions.keys() & set(handles):
        return document, 0
    revised_sources = tuple((handle, corrected[handle].source_id, corrected[handle].source_version)
                            for handle in handles)
    excerpts, fields, previously_licensed = [], [], 0
    for start, end, label in document.fields:
        candidates = []
        for handle in handles:
            removals = deletions.get(handle, ())
            left, right = _translate(start, end, removals)
            text = corrected[handle].text[left:right]
            expected = "".join(originals[handle].text[a:b] for a, b in subtract_ranges(start, end, removals))
            if text != expected:
                raise NeedsReview("REISSUED_EXCERPT_NOT_BOUND_TO_PARENT_RANGE")
            previously_licensed += (end - start) - (right - left)
            candidates.append((left, right, text))
        if len(set(candidates)) != 1:
            raise NeedsReview("REISSUED_DUPLICATE_COPIES_DIVERGE")
        left, right, text = candidates[0]
        if left == right:
            continue
        excerpts.append((left, right, text))
        fields.append((left, right, label))
    if not fields:
        raise NeedsReview("REDACTION_REMOVES_WHOLE_PROJECTED_DOCUMENT")
    revised = replace(document, version=identity("redacted-visibility-version", document.version,
                                                revised_sources, excerpts, fields),
                      sources=revised_sources, passages=_passages(excerpts), fields=tuple(fields))
    return revised, previously_licensed


def reissue_scale06(patch_path, output, *, source_key=None):
    """Reissue one selected A1 Episode over the reviewed SCALE-06 source bodies."""
    patch, patch_hash = checked_json(Path(patch_path))
    with ZipFile(PRIVATE / "pdac-r1b-pi-focused-review.zip") as review:
        folder = Member(review, "06-real-release-status/scale06-redaction-candidate-v1/")
        preview, _ = checked_json(folder / "checkpoint-translation.statistics.json")
        statistics, _ = checked_json(folder / "source-changes.statistics.json")
    if (patch_hash != preview["source_patch_sha256"] or patch["issue"] != statistics["issue"]
            or patch["input_episode_sha256"] != preview["input_episode_sha256"]
            or patch["input_archive_sha256"] != statistics["input_archive_sha256"]):
        raise NeedsReview("REDACTION_PATCH_DIFFERS_FROM_FROZEN_REVIEW")

    batch, _ = checked_json(MANIFEST)
    case, = (row for row in batch["candidates"] if row["scope"]["patient"] == "SCALE-06")
    original_key = case["source_run_key"]
    source_key = source_key or original_key
    with ZipFile(GPT_ARCHIVE) as archive:
        ledger = Ledger(archive)
        if (ledger.verification_sha256 != batch["selected_ledger_verification_sha256"]
                or ledger.gpt_inventory_sha256 != batch["gpt_inventory_sha256"]):
            raise NeedsReview("FROZEN_LEDGER_CHANGED")
        row = ledger.runs[source_key]
        if row["case"] != "SCALE-06" or row["arm"] != "A1":
            raise NeedsReview("REDACTION_EPISODE_OUTSIDE_CASE_OR_ARM")
        episode, snapshots, binding = ledger.load(source_key)
        construction = ledger.path(row["construction_experiment"]).parent
        if not snapshots or binding["delivery_sha256"] != case["scope"]["delivery_sha256"]:
            raise NeedsReview("REDACTION_EPISODE_USES_DIFFERENT_DELIVERY")
        checkpoints = {r["checkpoint"]: r for r in ledger.checkpoints[source_key]}
        states = {snap.cp: checked_json(ledger.path(checkpoints[snap.cp]["visibility_state"]),
                                       snap.receipt["state_sha256"])[0] for snap in snapshots}
        run = ledger.path(checkpoints[snapshots[0].cp]["visibility_state"]).parent.parent.parent
        run_manifest, _ = checked_json(run / "run-manifest.json", snapshots[0].receipt["manifest_sha256"])
        originals, _, _ = _archive(construction, run_manifest)
        parent_row = ledger.runs[original_key]
        parent_archive = ledger.path(parent_row["construction_experiment"]).parent
        if _byte_sha(parent_archive / "sources.json.gz") != patch["input_archive_sha256"]:
            raise NeedsReview("REVIEWED_REDACTION_ARCHIVE_CHANGED")
        if source_key == original_key:
            if make_scope("REAL_DEVELOPMENT_REPLAY", binding, freeze_turns(snapshots, archived=True)) != case["scope"]:
                raise NeedsReview("PARENT_EPISODE_CHANGED")
        else:
            parent_run = ledger.path(parent_row["episode_receipt"]).parent.parent
            parent_manifest, _ = checked_json(parent_run / "run-manifest.json",
                                             case["checkpoints"][0]["manifest_sha256"])
            parent_sources, _, _ = _archive(parent_archive, parent_manifest)
            source_keys = {(r.source_id, r.source_version, r.text_sha256) for r in originals.values()}
            reviewed_keys = {(r.source_id, r.source_version, r.text_sha256) for r in parent_sources.values()}
            if source_keys != reviewed_keys:
                raise NeedsReview("REDACTION_SOURCE_ROSTER_DIFFERS_FROM_REVIEWED_ARCHIVE")
    corrected, deletions = _apply_source_patch(originals, patch)
    if (len(originals) != statistics["source_count"]
            or len(deletions) != statistics["corrected_source_count"]
            or len(originals) - len(deletions) != statistics["unchanged_source_count"]):
        raise NeedsReview("REDACTION_SOURCE_COUNTS_CHANGED")

    output = private_path(output)
    output.mkdir(parents=True, mode=0o700, exist_ok=False)
    source_path = output / "sources.json"
    save(source_path, {handle: row.model_dump(mode="json") for handle, row in corrected.items()})
    delivery_hash = _byte_sha(source_path)
    reissued, review_rows = [], []
    for snapshot in snapshots:
        cp = snapshot.cp
        state = states[cp]
        projected = {handle for document in snapshot.documents.values() for handle, _, _ in document.sources}
        issues = state["source_selection_issues"]
        # A partial selection can still have verified released excerpts. Only
        # those existing ranges are translated below, and unresolved issues stay recorded.
        if any(issue["source_handle"] in projected and issue["reason"] != "PARTIAL_SOURCE_SELECTION"
               for issue in issues):
            raise NeedsReview("UNRESOLVED_SOURCE_SELECTION_INTERSECTS_RELEASED_PROJECTION")
        documents, removed = {}, 0
        for document in snapshot.documents.values():
            released, count = _translate_document(document, originals, corrected, deletions)
            documents[(released.evidence, released.sources)] = released
            removed += count
        if len(documents) != len(snapshot.documents):
            raise NeedsReview("REISSUE_DOCUMENT_IDENTITY_COLLISION")
        material = {
            "checkpoint": cp, "checkpoint_id": snapshot.receipt["checkpoint_id"],
            "decision_time": snapshot.decision_time, "source_delivery_sha256": delivery_hash,
            "parent_permission_sha256": snapshot.receipt["permission_sha256"],
            "documents": [asdict(document) for document in documents.values()],
            "retained_source_selection_issues": issues,
        }
        material_path = output / "checkpoints" / f"{cp}.json"
        save(material_path, material)
        observed_material, material_hash = checked_json(material_path)
        permission_hash = digest(observed_material)
        if permission_hash != digest(material):
            raise NeedsReview("REISSUED_MATERIAL_SERIALIZATION_MISMATCH")
        receipt = {"checkpoint_id": snapshot.receipt["checkpoint_id"],
                   "permission_sha256": permission_hash, "reissued_material_sha256": material_hash,
                   "parent": snapshot.receipt}
        reissued.append(replace(snapshot, documents=documents, receipt=receipt))
        review_rows.append({"checkpoint": cp, "checkpoint_id": receipt["checkpoint_id"],
                            "material_sha256": material_hash, "permission_sha256": permission_hash,
                            "removed_licensed_characters": removed, "document_count": len(documents),
                            "selection_issues_kept_outside_projection": sum(issue["source_handle"] not in projected
                                                                            for issue in issues)})

    turns = freeze_turns(reissued, rulings=narrower_projection_resets(reissued, states), archived=True)
    parent_turns = freeze_turns(snapshots, rulings=narrower_projection_resets(snapshots, states), archived=True)
    for earlier, later in zip(parent_turns, turns, strict=True):
        if (earlier["cp"] != later["cp"] or earlier["reset"] != later["reset"]
                or {event["event"] for event in earlier["delta"]} != {event["event"] for event in later["delta"]}):
            raise NeedsReview("REDACTION_CHANGED_CLINICAL_SEQUENCE_OR_DELTA_CATEGORIES")
    payload = {"status": "DEVELOPMENT_REISSUED", "source_run_key": source_key,
               "parent_episode_sha256": binding["episode_sha256"], "parent_delivery_sha256": binding["delivery_sha256"],
               "r1b_preview_episode_sha256": preview["input_episode_sha256"],
               "source_archive_sha256": patch["input_archive_sha256"], "reviewed_source_patch_sha256": patch_hash,
               "source_delivery_sha256": delivery_hash, "source_count": len(corrected),
               "changed_source_count": len(deletions), "checkpoint_order": episode["provisional_order"],
               "checkpoints": review_rows,
               "adjacent_delta_categories": [{"from": a["cp"], "to": b["cp"],
                                              "events": sorted({item["event"] for item in b["delta"]})}
                                             for a, b in pairwise(turns)]}
    if source_key != original_key:
        payload["context_reset_checkpoints"] = [turn["cp"] for turn in turns if turn["reset"]]
        payload["selected_construction_sources_sha256"] = run_manifest["archive_file_sha256"]["sources.json"]
    episode_path = output / "episode.json"
    save(episode_path, payload)
    scope = make_scope("REAL_DEVELOPMENT_REPLAY", {"patient": binding["patient"],
                       "episode_sha256": _byte_sha(episode_path), "delivery_sha256": delivery_hash,
                       "authorization_basis": DEVELOPMENT_SCOPE}, turns)
    _check_turns(turns, scope)
    save(output / "dispatch-inputs.json", {"scope": scope, "turns": turns})
    return payload
