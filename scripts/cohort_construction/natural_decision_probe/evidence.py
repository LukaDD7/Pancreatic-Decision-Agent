"""Check published Episode and Visibility receipts and compare licensed spans."""

from collections import Counter, defaultdict
from dataclasses import dataclass, field
from gzip import decompress
from hashlib import sha256
from itertools import pairwise
import json

from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.construction_review import SEMANTIC_CONSTRUCTION
from pancreatic_agent.episode_construction.episode_materialization import (
    INCOMPLETE_VISIBILITY_REVIEWS,
    ObservationScope,
    episode_candidates,
    evidence_changes,
    visibility_predecessor,
)
from pancreatic_agent.episode_construction.evidence_visibility import (
    CLINICAL_STATUS,
    DECISION_EXCLUSION,
    POLICY_VERSION,
    REVIEW_FAILED,
    clock_window,
    decision_excluded_handles,
    subtract_ranges,
)
from pancreatic_agent.episode_construction.live import (
    DEVELOPMENT_SCOPE,
    matches_prepared_sources,
)
from pancreatic_agent.episode_construction.runtime import SourceRecord, digest, identity
from pancreatic_agent.episode_construction.visibility_live import Archive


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
    result = files["cp-construction-experiment.json"]
    if result.get("construction_version") == SEMANTIC_CONSTRUCTION:
        raise NeedsReview("EPISODE_CONSTRUCTION_VERSION_MISMATCH")
    return handles, ingress["delivery_file_sha256"], result["final"]["items"]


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
    visibility: dict | None = field(default=None, repr=False, compare=False)
    decision_question: str | None = None


def with_predecessors(snapshots):
    """Read the original Visibility dependencies for frozen historical artifacts."""
    seen = {}
    previous = None
    for current in snapshots:
        parent = current.receipt.get("predecessor_cp", previous.cp if previous else None)
        if parent is not None and parent not in seen:
            raise NeedsReview("DECISION_PREDECESSOR_UNAVAILABLE")
        yield seen.get(parent), current
        seen[current.cp] = current
        previous = current


def dialogue_order(snapshots):
    """Order the released CPs by their frozen times, retaining published order for ties."""
    def time(snapshot):
        window = clock_window(snapshot.decision_time["original"], snapshot.decision_time["precision"])
        if window is None:
            raise NeedsReview(f"DECISION_TIME_UNVERIFIED: {snapshot.cp}")
        return window.start

    try:
        return sorted(snapshots, key=time)
    except TypeError as exc:
        raise NeedsReview("DECISION_TIMES_INCOMPARABLE") from exc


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
                or not record.authorized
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


def _verify_continuity_receipt(state, manifest, previous, documents, sources):
    agent = state["agent"]
    expected = previous.receipt["checkpoint_id"] if previous else None
    if (
        manifest["review_mode"] != "AUTONOMOUS"
        or agent["review_mode"] != "AUTONOMOUS"
        or agent.get("predecessor_checkpoint_id") != expected
    ):
        raise NeedsReview("VISIBILITY_PREDECESSOR_MISMATCH")
    released = {
        handle: doc.ranges() for doc in documents.values() for handle, _, _ in doc.sources
    }
    for row in state["unavailable"]:
        if not (anchor := row.get("anchor")):
            continue
        handle = row["source_handle"]
        source = sources.get(handle)
        start, end = anchor["start"], anchor["end"]
        if (
            source is None
            or (source.source_id, source.source_version) != (anchor["source_id"], anchor["source_version"])
            or type(start) is not int or type(end) is not int
            or not 0 <= start < end <= len(source.text)
            or source.text[start:end] != anchor["exact_quote"]
        ):
            raise NeedsReview("UNAVAILABLE_EXCERPT_NOT_BOUND")
        if any(left < end and start < right for left, right in released.get(handle, ())):
            raise NeedsReview("UNAVAILABLE_EXCERPT_RELEASED")


def _verify_semantic_episode(archive, rows, scope):
    bound, eligible = episode_candidates(
        scope, archive.checkpoints, archive.candidate_statuses, semantic=archive.semantic_candidates,
    )
    if rows.keys() != bound.keys():
        raise NeedsReview("CONSTRUCTION_CHECKPOINT_COVERAGE_MISMATCH")
    for cp, row in rows.items():
        candidate = bound[cp]
        if "predecessor_cp" not in row or row["predecessor_cp"] != candidate["predecessor_cp"]:
            raise NeedsReview(f"CONSTRUCTION_PREDECESSOR_MISMATCH: {cp}")
        if any(row.get(key) != candidate[key] for key in (
            "checkpoint_id", "construction_status", "phase", "decision_boundary", "decision_boundary_precision",
            "ordering_interval", "observation_relation",
        )) or (row["status"] == "PROVISIONAL_READY" and cp not in eligible):
            raise NeedsReview(f"CONSTRUCTION_CHECKPOINT_BINDING_MISMATCH: {cp}")


def load_episode(
    episode_path, construction, *, expected=None, split_runs=None, verify_continuity=False, through_cp=None,
):
    """Read one recorded Episode directly. Paths can be pathlib or zipfile paths."""
    episode, episode_hash = checked_json(episode_path, expected)
    order = episode["provisional_order"]
    rows = episode["checkpoints"]
    published = episode["evidence_comparisons"]
    scope = ObservationScope.parse(episode["observation_scope"])
    version = episode.get("construction_version")
    if version not in (None, SEMANTIC_CONSTRUCTION):
        raise NeedsReview("EPISODE_CONSTRUCTION_VERSION_MISMATCH")
    semantic = version == SEMANTIC_CONSTRUCTION
    if (
        episode["clinical_status"] != CLINICAL_STATUS
        or len(set(order)) != len(order)
        or len({row["checkpoint_id"] for row in rows.values()}) != len(rows)
        or set(order) != {cp for cp, row in rows.items() if row["status"] == "PROVISIONAL_READY"}
    ):
        raise NeedsReview("PUBLISHED_ORDER_OR_SCOPE_MISMATCH")
    parents = {}
    for index, cp in enumerate(order):
        if semantic:
            parent = rows[cp]["predecessor_cp"]
            if "visibility_predecessor_cp" in rows[cp]:
                parent = rows[cp]["visibility_predecessor_cp"]
                if parent != visibility_predecessor(rows, cp, parents):
                    raise NeedsReview(f"PUBLISHED_PREDECESSOR_MISMATCH: {cp}")
        else:
            parent = order[index - 1] if index else None
        if parent is not None and parent not in parents:
            raise NeedsReview(f"PUBLISHED_PREDECESSOR_MISMATCH: {cp}")
        parents[cp] = parent
    adjacent = [(parent, cp) for cp, parent in parents.items() if parent is not None]
    if [(row["earlier_checkpoint"], row["later_checkpoint"]) for row in published] != adjacent:
        raise NeedsReview("PUBLISHED_ORDER_OR_SCOPE_MISMATCH")
    if through_cp is not None:
        if through_cp not in parents:
            raise NeedsReview("DECISION_ENDPOINT_OUTSIDE_EPISODE_ORDER")
        ancestors = set()
        cp = through_cp
        while cp is not None:
            ancestors.add(cp)
            cp = parents[cp]
        order = [cp for cp in order if cp in ancestors]
    archive_binding = None
    previous_end = None
    snapshots, memories = {}, {}
    for cp in order:
        row = rows[cp]
        paths = split_runs[cp] if split_runs is not None else {}
        run = paths.get("run", episode_path.parent.parent)
        manifest, manifest_hash = checked_json(run / "run-manifest.json", paths.get("manifest_sha256"))
        signature = manifest["archive_file_sha256"], manifest["patient_alias"]
        if archive_binding is None:
            if semantic:
                archive = Archive(
                    construction, expected_hashes=signature[0], archived_policy=manifest["policy_version"],
                )
                if (archive.construction_version != version or archive.hashes != signature[0]
                        or archive.alias != signature[1]):
                    raise NeedsReview("RUN_CONSTRUCTION_BINDING_MISMATCH")
                _verify_semantic_episode(archive, rows, scope)
                sources, delivery_hash = archive.pool.sources, archive.ingress["delivery_file_sha256"]
            else:
                sources, delivery_hash, items = _archive(construction, manifest)
            active_policy = manifest["policy_version"]
            excluded_sources = decision_excluded_handles(sources)
            archive_binding = signature
        if (
            manifest["policy_version"] != active_policy
            or signature != archive_binding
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
            or not semantic and len({point.tzinfo is None for point in (
                scope.window.start, start.start, end.start, window.start
            )}) != 1
            or not semantic and not (
                scope.window.start <= start.start <= window.start < window.end == end.start <= scope.window.end
            )
            or not semantic and previous_end is not None and previous_end > start.start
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
            or (not semantic and not memory["evidence"])
            or digest(memory) != row["memory_content_sha256"]
            or state["memory_content_sha256"] != row["memory_content_sha256"]
        ):
            raise NeedsReview(f"CHECKPOINT_PACKAGE_OR_TIME_MISMATCH: {cp}")
        previous_end = end.start
        documents = _documents(memory, state, sources)
        if any(h in excluded_sources for doc in documents.values() for h, _, _ in doc.sources):
            raise NeedsReview(DECISION_EXCLUSION)
        question = None
        if semantic or verify_continuity:
            predecessor = snapshots.get(parents[cp])
            fixed = manifest.get("fixed_predecessor")
            if fixed is not None or (
                semantic and predecessor is not None and predecessor.receipt["manifest_sha256"] != manifest_hash
            ):
                if predecessor is None or fixed is None or fixed["checkpoint"] != predecessor.cp or any(
                    fixed["sha256"].get(name) != predecessor.receipt[f"{name}_sha256"]
                    for name in ("manifest", "state", "memory")
                ):
                    raise NeedsReview(f"FIXED_VISIBILITY_PREDECESSOR_MISMATCH: {cp}")
            _verify_continuity_receipt(state, manifest, predecessor, documents, sources)
        if semantic:
            candidate = archive.checkpoints[cp]
            question = candidate.decision_question
            decision_time.update(anchor_type=candidate.anchor_type, interval=row["ordering_interval"])
        elif verify_continuity:
            index = int(cp[2:]) - 1 if cp.startswith("CP") and cp[2:].isdigit() else -1
            if (
                not 0 <= index < len(items)
                or cp != f"CP{index + 1:02d}"
                or row["checkpoint_id"] != identity(
                    "visibility-cp", manifest["patient_alias"],
                    manifest["archive_file_sha256"]["cp-construction-experiment.json"], index,
                )
            ):
                raise NeedsReview(f"CONSTRUCTION_CHECKPOINT_BINDING_MISMATCH: {cp}")
            question = items[index].get("decision_question")
        memories[cp] = memory
        snapshots[cp] = Snapshot(cp, decision_time, documents, {
            **({"predecessor_cp": parents[cp]} if semantic else {}),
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
        }, visibility=state, decision_question=question)
    for (earlier, later), comparison in zip(adjacent, published, strict=True):
        if later not in memories:
            continue
        changes = evidence_changes(memories[earlier], memories[later])
        if any(comparison[key] != value for key, value in changes.items()):
            raise NeedsReview("PUBLISHED_EVIDENCE_COMPARISON_MISMATCH")
    return episode, list(snapshots.values()), {
        "episode_sha256": episode_hash,
        "patient": archive_binding[1] if archive_binding else None,
        "delivery_sha256": delivery_hash if archive_binding else None,
    }


def compare(before, after, rulings=(), *, retain_history=False):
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
        elif not retain_history and (lost_content or lost_clock):
            kind = "RETRACTED"
            loss_basis = "REVIEW"
        elif current and not prior:
            kind = "ADDED"
        elif gained_content or (clock_changed and (not retain_history or current.observed_at)):
            kind = "AVAILABILITY_CHANGED"
        elif retain_history and (lost_content or lost_clock):
            kind = "PROJECTION_NARROWED"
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
        if kind in {"ADDED", "AVAILABILITY_CHANGED"} or gained_content or (clock_changed and not retain_history):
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


def historical_restriction(snapshots, *, explicit=False):
    """Locate the first released passage affected by a source-bound restriction."""
    released = defaultdict(list)
    restrictions = {
        "SOURCE_NOT_AUTHORIZED", "ACQUISITION_AFTER_CP", "IDENTICAL_COPY_RESTRICTED", DECISION_EXCLUSION,
    }
    earliest = None
    for position, snapshot in enumerate(snapshots):
        if snapshot.visibility is not None:
            state = snapshot.visibility
            if state["checkpoint_id"] != snapshot.receipt["checkpoint_id"]:
                raise NeedsReview("REVOCATION_STATE_NOT_BOUND")
            for entry in state["unavailable"] + state["unresolved"]:
                handle, reason = entry["source_handle"], entry["reason"]
                genuine = reason in restrictions or explicit and (
                    reason == REVIEW_FAILED or reason == "AGENT_ASSERTION" and entry in state["unavailable"]
                )
                if not genuine or handle not in released:
                    continue
                anchor = entry.get("anchor")
                for first, doc in released[handle]:
                    if anchor is None or any(
                        (h, sid, version) == (handle, anchor["source_id"], anchor["source_version"])
                        and any(start < anchor["end"] and anchor["start"] < end for start, end in doc.ranges())
                        for h, sid, version in doc.sources
                    ):
                        if earliest is None or first < earliest[0]:
                            earliest = first, handle, position
                        break
        for doc in snapshot.documents.values():
            for handle, _, _ in doc.sources:
                released[handle].append((position, doc))
    return earliest


def check_historical_access(snapshots):
    """Fail if a previously released original overlaps an active restriction."""
    explicit = any(item.receipt.get("visibility_version") == POLICY_VERSION for item in snapshots)
    if conflict := historical_restriction(snapshots, explicit=explicit):
        first, handle, detected_at = conflict
        raise NeedsReview(f"REPAIR_VISIBILITY_FROM: {snapshots[first].cp} ({handle}, {snapshots[detected_at].cp})")


def narrower_projection_resets(snapshots, states):
    """Reproduce frozen Batch 001 releases and their original reset rule."""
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


def source_bound_revocations(snapshots):
    """Recognize explicit restrictions covering the lost text in a verified receipt."""
    rulings = defaultdict(list)
    for previous, current in with_predecessors(snapshots):
        if previous is None:
            continue
        state = current.visibility
        if not state or state["checkpoint_id"] != current.receipt["checkpoint_id"]:
            raise NeedsReview("REVOCATION_STATE_NOT_BOUND")
        unavailable = defaultdict(list)
        for entry in state["unavailable"]:
            unavailable[entry["source_handle"]].append(entry)
        for key, prior in previous.documents.items():
            later = current.documents.get(key)
            lost = prior.outside(later.ranges() if later else ())
            whole_source = False
            masks = []
            for handle, source_id, source_version in prior.sources:
                for entry in unavailable[handle]:
                    anchor = entry.get("anchor")
                    if anchor:
                        if (anchor["source_id"], anchor["source_version"]) == (source_id, source_version):
                            masks.append((anchor["start"], anchor["end"]))
                    elif entry["reason"] in {
                        "SOURCE_NOT_AUTHORIZED", "ACQUISITION_AFTER_CP", "AGENT_ASSERTION",
                        "IDENTICAL_COPY_RESTRICTED",
                    }:
                        whole_source = True
            clock_lost = prior.observed_at and (
                later is None or later.observed_at != prior.observed_at
            )
            fully_masked = any(body.strip() for _, _, body in lost) and not any(
                body[lo - start:hi - start].strip()
                for start, end, body in lost
                for lo, hi in subtract_ranges(start, end, masks)
            )
            if not ((whole_source and (lost or clock_lost)) or (fully_masked and not clock_lost)):
                continue
            rulings[current.cp].append({
                "kind": "ACCESS_REVOKED",
                "prior_projection_version": prior.version,
                "before_permission_sha256": previous.receipt["permission_sha256"],
                "after_permission_sha256": current.receipt["permission_sha256"],
                "basis": "当前可见性回执明确限制了该原始来源或撤回的原文范围。",
            })
    return dict(rulings)
