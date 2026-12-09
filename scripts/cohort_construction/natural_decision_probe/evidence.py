"""Check published Episode and Visibility receipts and compare licensed spans."""

from collections import Counter, defaultdict
from dataclasses import dataclass
from gzip import decompress
from hashlib import sha256
from itertools import pairwise
import json

from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.episode_materialization import (
    INCOMPLETE_VISIBILITY_REVIEWS,
    ObservationScope,
    evidence_changes,
)
from pancreatic_agent.episode_construction.evidence_visibility import (
    CLINICAL_STATUS,
    clock_window,
    subtract_ranges,
)
from pancreatic_agent.episode_construction.live import (
    DEVELOPMENT_SCOPE,
    matches_prepared_sources,
)
from pancreatic_agent.episode_construction.runtime import SourceRecord, digest


class NeedsReview(ValueError):
    """A source, temporal boundary, or delta needs verification."""


def checked_json(path, expected=None):
    raw = path.read_bytes()
    actual = sha256(raw).hexdigest()
    if expected and actual != expected:
        raise NeedsReview(f"FILE_SHA256_MISMATCH: {path.name}")
    return json.loads(raw), actual


def _archive(construction, manifest):
    files = {}
    hashes = manifest["archive_file_sha256"]
    for name in (
        "ingress_receipt.json", "run_config.json", "sources.json",
        "handle_bindings.json", "cp-construction-input.json",
        "cp-construction-experiment.json", "cp-construction-validation.json",
    ):
        path = construction / name
        raw = path.read_bytes() if path.is_file() else decompress(
            (construction / f"{name}.gz").read_bytes()
        )
        if sha256(raw).hexdigest() != hashes[name]:
            raise NeedsReview(f"ARCHIVE_SHA256_MISMATCH: {name}")
        files[name] = json.loads(raw)
    ingress = files["ingress_receipt.json"]
    alias = manifest["patient_alias"]
    sources = [SourceRecord.model_validate(row, strict=True) for row in files["sources.json"]]
    if (ingress.get("authorization_basis") != DEVELOPMENT_SCOPE
            or not matches_prepared_sources(alias, sources, ingress, DEVELOPMENT_SCOPE)):
        raise NeedsReview("SOURCE_DELIVERY_MISMATCH")
    binding = SourceBinding(alias, sources)
    labels = files["handle_bindings.json"]
    handles = {labels[key]: source for key, source in binding.sources.items()}
    if len(handles) != len(sources):
        raise NeedsReview("SOURCE_LABEL_AMBIGUITY")
    return handles, ingress["delivery_file_sha256"]


@dataclass(frozen=True)
class Document:
    evidence: str
    version: str
    sources: tuple[tuple[str, str, str], ...]
    kind: str | None
    observed_at: str | None
    passages: tuple[tuple[int, int, str], ...]
    reasons: tuple[str, ...] = ()
    fields: tuple[tuple[int, int, str], ...] = ()

    def ranges(self):
        return [(start, end) for start, end, _ in self.passages]

    def outside(self, ranges):
        return tuple(
            (lo, hi, text[lo - start:hi - start])
            for start, end, text in self.passages
            for lo, hi in subtract_ranges(start, end, ranges)
        )

    def location(self, passages):
        return {
            "evidence_id": self.evidence,
            "projection_version": self.version,
            "sources": [
                {"handle": handle, "source_id": source_id, "source_version": version}
                for handle, source_id, version in self.sources
            ],
            "ranges": [[start, end] for start, end, _ in passages],
            "characters": sum(end - start for start, end, _ in passages),
            "nonspace_characters": sum(
                sum(not char.isspace() for char in text) for _, _, text in passages
            ),
            "observed_at": self.observed_at,
        }


@dataclass(frozen=True)
class Snapshot:
    cp: str
    decision_time: dict
    documents: dict
    receipt: dict


def _passages(excerpts):
    """Union contiguous intervals in the same verified immutable source."""
    parts = []
    for start, end, text in sorted(excerpts):
        if not parts or start > parts[-1][1]:
            parts.append((start, end, text))
        elif end > parts[-1][1]:
            left, right, prior = parts[-1]
            parts[-1] = (left, end, prior + text[right - start:])
    return tuple(parts)


def _documents(memory, state, sources):
    versions = [row["version"] for row in memory["evidence"]]
    provenance = state["memory_projection"]["provenance"]
    if Counter(versions) != Counter(provenance.keys()):
        raise NeedsReview("PROJECTION_VERSION_PROVENANCE_MISMATCH")
    declared, witnessed = Counter(), Counter()
    reasons = defaultdict(set)
    for status in ("available", "unavailable", "unresolved"):
        for row in state[status]:
            if "anchor" not in row:
                reasons[row["source_handle"]].add(row["reason"])
            if status == "unavailable" and row.get("memory_ranges"):
                raise NeedsReview("UNAVAILABLE_SOURCE_HAS_RELEASED_RANGES")
            for span in row.get("memory_ranges", ()):
                declared[(row["source_handle"], span["version"], span["start"], span["end"])] += 1
    documents, used = {}, set()
    for row in memory["evidence"]:
        version = row["version"]
        by_excerpt = defaultdict(dict)
        for pos in provenance[version]:
            handle = pos["source_handle"]
            record = sources.get(handle)
            index, start, end = (pos[key] for key in ("excerpt", "start", "end"))
            if (
                record is None
                or (record.source_id, record.source_version) != (pos["source_id"], pos["source_version"])
                or record.clinical_source_type != row["type"]
                or any(type(value) is not int for value in (index, start, end))
                or not 0 <= index < len(row["excerpts"])
                or not 0 <= start < end <= len(record.text)
                or record.text[start:end] != row["excerpts"][index]["text"]
                or handle in by_excerpt[index]
            ):
                raise NeedsReview("ORIGINAL_EXCERPT_BINDING_MISMATCH")
            by_excerpt[index][handle] = (start, end)
            witnessed[(handle, version, start, end)] += 1
        if not by_excerpt or len(by_excerpt) != len(row["excerpts"]):
            raise NeedsReview("ORIGINAL_EXCERPT_PROVENANCE_INCOMPLETE")
        handles = tuple(sorted(by_excerpt[0]))
        if used.intersection(handles) or any(
            locations.keys() != by_excerpt[0].keys() or len(set(locations.values())) != 1
            for locations in by_excerpt.values()
        ):
            raise NeedsReview("ORIGINAL_EXCERPT_COPY_SCOPE_AMBIGUOUS")
        used.update(handles)
        identity = tuple((h, sources[h].source_id, sources[h].source_version) for h in handles)
        excerpts = [
            (*by_excerpt[index][handles[0]], excerpt["text"])
            for index, excerpt in enumerate(row["excerpts"])
        ]
        key = row["evidence"], identity
        if key in documents:
            raise NeedsReview("PROJECTION_DOCUMENT_IDENTITY_DUPLICATE")
        documents[key] = Document(
            row["evidence"], version, identity, row["type"], row.get("observed_at"),
            _passages(excerpts), tuple(sorted(set.union(*(reasons[h] for h in handles)))),
            tuple((start, end, row["excerpts"][i]["field"])
                  for i, (start, end, _) in enumerate(excerpts)),
        )
    if declared != witnessed:
        raise NeedsReview("PUBLISHED_PERMISSION_RANGES_MISMATCH")
    return documents


def load_episode(episode_path, construction, *, expected=None, split_runs=None):
    """Read one recorded Episode directly. Paths can be pathlib or zipfile paths."""
    episode, episode_hash = checked_json(episode_path, expected)
    order = episode["provisional_order"]
    rows = episode["checkpoints"]
    published = episode["evidence_comparisons"]
    scope = ObservationScope.parse(episode["observation_scope"])
    adjacent = list(pairwise(order))
    if (
        episode["clinical_status"] != CLINICAL_STATUS
        or len(set(order)) != len(order)
        or len({row["checkpoint_id"] for row in rows.values()}) != len(rows)
        or set(order) != {cp for cp, row in rows.items() if row["status"] == "PROVISIONAL_READY"}
        or [(row["earlier_checkpoint"], row["later_checkpoint"]) for row in published] != adjacent
    ):
        raise NeedsReview("PUBLISHED_ORDER_OR_SCOPE_MISMATCH")
    archive_binding = None
    previous_end = None
    snapshots, memories = [], {}
    for cp in order:
        row = rows[cp]
        paths = split_runs[cp] if split_runs else {}
        run = paths.get("run", episode_path.parent.parent)
        manifest, manifest_hash = checked_json(run / "run-manifest.json", paths.get("manifest_sha256"))
        signature = manifest["archive_file_sha256"], manifest["patient_alias"]
        if archive_binding is None:
            sources, delivery_hash = _archive(construction, manifest)
            archive_binding = signature
        if (
            signature != archive_binding
            or manifest["clinical_status"] != episode["clinical_status"]
            or manifest["observation_scope"] != episode["observation_scope"]
            or cp not in manifest["checkpoints"]
            or row["memory_path"] != f"memory/{cp}.json"
        ):
            raise NeedsReview("RUN_EPISODE_BINDING_MISMATCH")
        memory, memory_hash = checked_json(run / row["memory_path"], paths.get("memory_sha256"))
        state, state_hash = checked_json(run / "research" / cp / "evidence-state.json", paths.get("state_sha256"))
        decision_time = {
            "original": row["decision_boundary"],
            "precision": row["decision_boundary_precision"],
        }
        window = clock_window(decision_time["original"], decision_time["precision"])
        start, end = map(clock_window, row["ordering_interval"])
        if (
            not window or not start or not end
            or len({point.tzinfo is None for point in (
                scope.window.start, start.start, end.start, window.start
            )}) != 1
            or not scope.window.start <= start.start <= window.start < window.end == end.start <= scope.window.end
            or (previous_end is not None and previous_end > start.start)
            or state["checkpoint_label"] != cp
            or not row["checkpoint_id"]
            or memory["checkpoint_id"] != row["checkpoint_id"]
            or state["checkpoint_id"] != row["checkpoint_id"]
            or row["construction_status"] != "verified"
            or not all(state["decision_boundary"].get(key) == value for key, value in decision_time.items())
            or state["agent"]["status"] != row["visibility_review"]
            or row["visibility_review"] in INCOMPLETE_VISIBILITY_REVIEWS
            or manifest["policy_version"] != memory["policy_version"]
            or state["policy_version"] != memory["policy_version"]
            or any(item["clinical_status"] != CLINICAL_STATUS for item in (state, memory))
            or memory["status"] != "PROVISIONAL_MATERIAL"
            or not memory["evidence"]
            or digest(memory) != row["memory_content_sha256"]
            or state["memory_content_sha256"] != row["memory_content_sha256"]
        ):
            raise NeedsReview(f"CHECKPOINT_PACKAGE_OR_TIME_MISMATCH: {cp}")
        previous_end = end.start
        documents = _documents(memory, state, sources)
        memories[cp] = memory
        snapshots.append(Snapshot(cp, decision_time, documents, {
            "checkpoint_id": row["checkpoint_id"], "run_id": manifest["run_id"],
            "ordering_interval": row["ordering_interval"],
            "memory_sha256": memory_hash, "state_sha256": state_hash,
            "manifest_sha256": manifest_hash, "visibility_version": manifest["policy_version"],
            "visibility_review": row["visibility_review"],
            "selection_issues": len(state["source_selection_issues"]),
            "visibility_counts": {key: len(state[key]) for key in (
                "available", "unavailable", "unresolved"
            )},
            "formal_historical_replay": manifest["formal_historical_replay"],
            "independent_clinical_review": manifest["independent_clinical_review"],
            "implementation_sha256": manifest["implementation_sha256"],
            "permission_sha256": digest({
                "content": digest(memory), "decision_time": decision_time,
                "spans": state["memory_projection"]["provenance"],
            }),
        }))
    for (earlier, later), comparison in zip(adjacent, published, strict=True):
        changes = evidence_changes(memories[earlier], memories[later])
        if any(comparison[key] != value for key, value in changes.items()):
            raise NeedsReview("PUBLISHED_EVIDENCE_COMPARISON_MISMATCH")
    return episode, snapshots, {
        "episode_sha256": episode_hash,
        "patient": archive_binding[1] if archive_binding else None,
        "delivery_sha256": delivery_hash if archive_binding else None,
    }


def compare(before, after, rulings=()):
    """Compute original-coordinate changes and apply only documented dispositions."""
    old = before.documents if before else {}
    new = after.documents
    events, increments = [], {}
    by_version = {row.version: key for key, row in old.items()}
    after_versions = {row.version: key for key, row in new.items()}
    if len(by_version) != len(old) or len(after_versions) != len(new):
        raise NeedsReview("AMBIGUOUS_PROJECTION_VERSION")
    dispositions = {}
    for ruling in rulings:
        prior_version = ruling["prior_projection_version"]
        kind = ruling["kind"]
        key = by_version.get(prior_version)
        replacement = after_versions.get(ruling.get("replacement_projection_version"))
        if (
            key is None or key in dispositions
            or kind not in {"CLINICAL_CORRECTION", "ACCESS_REVOKED"}
            or not isinstance(ruling["basis"], str) or not ruling["basis"].strip()
            or ruling["before_permission_sha256"] != before.receipt["permission_sha256"]
            or ruling["after_permission_sha256"] != after.receipt["permission_sha256"]
            or (kind == "CLINICAL_CORRECTION" and (
                replacement is None or ruling["replacement_projection_version"] == prior_version
            ))
            or (kind == "ACCESS_REVOKED" and ruling.get("replacement_projection_version") is not None)
        ):
            raise NeedsReview("CHANGE_DISPOSITION_NOT_BOUND")
        dispositions[key] = (ruling, replacement)
    replacement_keys = {replacement for key, (_, replacement) in dispositions.items()
                        if replacement is not None and replacement != key and replacement not in old}
    for key in dict.fromkeys([*old, *new]):
        prior, current = old.get(key), new.get(key)
        if key in replacement_keys:
            increments[key] = (current, current.passages)
            continue
        gained = current.outside(prior.ranges() if prior else ()) if current else ()
        lost = prior.outside(current.ranges() if current else ()) if prior else ()
        old_locations = prior.location(lost) if prior else None
        new_locations = current.location(gained) if current else None
        lost_content = bool(old_locations and old_locations["nonspace_characters"] > 0)
        gained_content = bool(new_locations and new_locations["nonspace_characters"] > 0)
        lost_clock = bool(prior and prior.observed_at and (
            not current or prior.observed_at != current.observed_at
        ))
        clock_changed = bool(prior and current and prior.observed_at != current.observed_at)
        ruling, replacement_key = dispositions.get(key, (None, None))
        loss_basis = None
        if ruling:
            loss_basis = ruling["kind"]
            if loss_basis == "ACCESS_REVOKED":
                if not (lost or lost_clock):
                    raise NeedsReview("NO_REVOKED_RANGE_OR_CLOCK")
                kind = "RETRACTED"
            else:
                kind = "MODIFIED"
        elif lost_content or lost_clock:
            kind = "RETRACTED"
            loss_basis = "REVIEW"
        elif current and not prior:
            kind = "ADDED"
        elif gained_content or clock_changed:
            kind = "AVAILABILITY_CHANGED"
        elif gained or lost or (prior and current and prior.version != current.version):
            kind = "NO_MATERIAL_CHANGE"
        else:
            continue
        event = {
            "event": kind,
            "evidence_id": key[0],
            "earlier": old_locations,
            "later": new_locations,
            "earlier_time": before.decision_time if before else None,
            "later_time": after.decision_time,
            "later_visibility_reasons": current.reasons if current else (),
            "loss_basis": loss_basis,
        }
        if ruling:
            event["disposition_reference"] = ruling["basis"]
        if replacement_key is not None:
            replacement = new[replacement_key]
            event["replacement_evidence_id"] = replacement.evidence
            event["replacement"] = replacement.location(replacement.passages)
            if replacement_key in replacement_keys:
                event["later"] = event["replacement"]
        events.append(event)
        if kind == "ADDED" or gained_content or clock_changed:
            increments[key] = (current, gained if kind == "ADDED" or gained_content else ())
    if not events:
        events.append({
            "event": "NO_MATERIAL_CHANGE",
            "evidence_id": None,
            "earlier_time": before.decision_time if before else None,
            "later_time": after.decision_time,
            "loss_basis": None,
        })
    return events, increments


def narrower_projection_resets(snapshots, states):
    """Reset research dialogue when verified later permissions withhold old spans."""
    rulings = defaultdict(list)
    withheld_reasons = {"NARRATIVE_CLOCK_LATE_OR_OVERLAPPING", "SOURCE_CONTAINS_UNRELEASED_MATERIAL"}
    for previous, current in pairwise(snapshots):
        state = states[current.cp]
        if state["checkpoint_id"] != current.receipt["checkpoint_id"]:
            raise NeedsReview("NARROWER_PROJECTION_STATE_NOT_BOUND")
        held = {
            entry["source_handle"] for entry in state["unresolved"] + state["unavailable"]
            if not entry.get("anchor") and entry["reason"] in withheld_reasons
        }
        events, _ = compare(previous, current)
        for event in events:
            if event["loss_basis"] != "REVIEW":
                continue
            earlier = event["earlier"]
            if (not earlier or not earlier["nonspace_characters"]
                    or not {row["handle"] for row in earlier["sources"]} <= held):
                continue
            rules = rulings[current.cp]
            rules.append({
                "kind": "ACCESS_REVOKED", "prior_projection_version": earlier["projection_version"],
                "before_permission_sha256": previous.receipt["permission_sha256"],
                "after_permission_sha256": current.receipt["permission_sha256"],
                "basis": "研究回放按冻结许可范围重建上下文。后续可见性回执扣留了先前部分原文字段。",
            })
    return dict(rulings)
