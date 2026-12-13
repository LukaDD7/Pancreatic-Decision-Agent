"""Deterministic development environments over a declared observation window."""

from collections import defaultdict
from dataclasses import dataclass
from graphlib import TopologicalSorter
from itertools import pairwise

from .construction_review import SEMANTIC_CONSTRUCTION
from .evidence_visibility import CLINICAL_STATUS, Checkpoint, ClockWindow, clock_window
from .runtime import digest


INCOMPLETE_VISIBILITY_REVIEWS = frozenset({
    "FAILED_DEFAULTS_RETAINED", "FAILED_REVIEW_CANDIDATES_HELD", "UNSAFE_VISIBILITY_RESULT",
})


@dataclass(frozen=True)
class ObservationScope:
    observation_id: str
    start: str
    end: str
    window: ClockWindow

    @classmethod
    def parse(cls, value):
        if not isinstance(value, dict) or value.keys() != {
            "observation_id",
            "start",
            "end",
        }:
            raise ValueError("OBSERVATION_SCOPE_REQUIRES_ID_START_AND_END")
        if (
            not isinstance(value["observation_id"], str)
            or not value["observation_id"].strip()
        ):
            raise ValueError("OBSERVATION_ID_REQUIRED")
        start, end = clock_window(value["start"]), clock_window(value["end"])
        if (
            start is None
            or end is None
            or start.relative_to(end) in {"UNKNOWN", "AFTER"}
        ):
            raise ValueError("INVALID_OR_INCOMPARABLE_OBSERVATION_INTERVAL")
        return cls(**value, window=ClockWindow(start.start, end.end, "OBSERVATION"))

    def declaration(self):
        return {
            "observation_id": self.observation_id,
            "start": self.start,
            "end": self.end,
        }


def decision_interval(checkpoint: Checkpoint):
    boundary = checkpoint.reconstructed_upper_bound or checkpoint.boundary
    if boundary is None:
        return None
    if checkpoint.anchor_type is not None:
        start = clock_window(checkpoint.window_start)
        if start and start.relative_to(boundary) in {"BEFORE", "OVERLAP"}:
            return ClockWindow(min(start.start, boundary.start), boundary.end, boundary.precision)
        return boundary
    # A coarse V6 upper bound can follow the documentation of the decision by
    # a day or more. Expand the ordering envelope without assigning an instant.
    start = min(
        (
            clock.window.start
            for clocks in checkpoint.earlier_documentary_clocks().values()
            for clock in clocks
        ),
        default=boundary.start,
    )
    return ClockWindow(start, boundary.end, boundary.precision)


def evidence_changes(earlier, later):
    def versions(memory):
        result = defaultdict(set)
        for row in memory["evidence"]:
            result[row["evidence"]].add(row["version"])
        return result

    before, after = versions(earlier), versions(later)
    return {
        "added": [
            {"evidence": key, "versions": sorted(after[key])}
            for key in sorted(after.keys() - before.keys())
        ],
        "revised": [
            {
                "evidence": key,
                "prior_versions": sorted(before[key]),
                "versions": sorted(after[key]),
            }
            for key in sorted(before.keys() & after.keys())
            if before[key] != after[key]
        ],
        "withdrawn": [
            {"evidence": key, "prior_versions": sorted(before[key])}
            for key in sorted(before.keys() - after.keys())
        ],
    }


def episode_candidates(scope, checkpoints, candidate_statuses, *, semantic=None):
    """Find candidates with a verified, comparable window before reviewing evidence."""
    intervals = {label: decision_interval(cp) for label, cp in checkpoints.items()}
    rows, eligible = {}, []
    for label, cp in checkpoints.items():
        interval = intervals[label]
        row = {
            "checkpoint_id": cp.checkpoint_id,
            "construction_status": candidate_statuses[label],
            "decision_boundary": cp.boundary_raw,
            "decision_boundary_precision": cp.boundary.precision
            if cp.boundary
            else None,
            "ordering_interval": (
                [interval.start.isoformat(), interval.end.isoformat()]
                if interval
                else None
            ),
            "visibility_review": None,
            "status": "HELD",
        }
        rows[label] = row
        if semantic is not None:
            row.update(semantic[label])
            row["observation_relation"] = interval.relative_to(scope.window) if interval else "UNKNOWN"
            if row.get("study_scope") == "POSTOPERATIVE_CONTEXT":
                row.update(status="OUTSIDE_STUDY_SCOPE", reason="POSTOPERATIVE_CONTEXT")
            elif row.get("study_scope") == "INDEPENDENT_INTRAOPERATIVE":
                row.update(status="INDEPENDENT_STUDY_LAYER", reason="INTRAOPERATIVE_OUTSIDE_PRIMARY_TRAJECTORY")
            elif candidate_statuses[label] == "rejected":
                row.update(status="UNPASS", reason="CONSTRUCTION_UNPASS")
            elif candidate_statuses[label] != "verified" or interval is None:
                row.update(status="CONSTRUCTION_REVIEW_REQUIRED",
                           reason="CP_BOUNDARY_UNKNOWN" if interval is None else "CONSTRUCTION_CANDIDATE_UNRESOLVED")
            else:
                row["status"] = "NOT_MATERIALIZED"
            continue
        if interval is None:
            row["reason"] = "CP_BOUNDARY_UNKNOWN"
            continue
        relation = interval.relative_to(scope.window)
        if relation in {"BEFORE", "AFTER"}:
            row.update(
                status="OUTSIDE_OBSERVATION", reason="CP_OUTSIDE_OBSERVATION_WINDOW"
            )
            continue
        if relation == "UNKNOWN":
            row["reason"] = "INCOMPARABLE_OBSERVATION_CLOCK"
            continue
        if interval.start < scope.window.start or interval.end > scope.window.end:
            row["reason"] = "CP_INTERVAL_CROSSES_OBSERVATION_BOUNDARY"
            continue
        overlaps = sorted(
            other
            for other, other_interval in intervals.items()
            if other != label
            and other_interval
            and interval.relative_to(other_interval) not in {"BEFORE", "AFTER"}
        )
        if overlaps:
            row.update(
                reason="CP_ORDER_UNRESOLVED", overlapping_or_incomparable=overlaps
            )
        elif (
            cp.boundary_status == "UNRESOLVED"
            or candidate_statuses[label] != "verified"
        ):
            row["reason"] = "CONSTRUCTION_CANDIDATE_UNRESOLVED"
        else:
            eligible.append(label)
    if semantic is None:
        return rows, sorted(eligible, key=lambda label: intervals[label].start)

    # The agent adjudicates the edges. The sort only schedules dependencies.
    graph = TopologicalSorter({
        label: (row["predecessor_cp"],) if row["predecessor_cp"] else ()
        for label, row in rows.items() if row["status"] == "NOT_MATERIALIZED"
    })
    for label in graph.static_order():
        row = rows[label]
        if row["status"] != "NOT_MATERIALIZED":
            continue
        if row["predecessor_cp"] is None or row["predecessor_cp"] in eligible:
            eligible.append(label)
        else:
            row.update(status="DEPENDENCY_UNAVAILABLE", reason="CONSTRUCTION_PREDECESSOR_UNAVAILABLE")
    return rows, eligible


def visibility_predecessor(rows, label, permitted):
    """Find the nearest consumable declared ancestor for development replay."""
    parent = rows[label]["predecessor_cp"]
    while parent is not None and parent not in permitted:
        parent = rows[parent]["predecessor_cp"]
    return parent


def materialize_episode(
    scope, checkpoints, candidate_statuses, material, review_statuses, *, semantic=None,
):
    """Index CP packages and compare only the material for declared predecessors."""
    rows, eligible = episode_candidates(scope, checkpoints, candidate_statuses, semantic=semantic)
    for label, row in rows.items():
        row["visibility_review"] = review_statuses.get(label)
    ordered = []
    for label in eligible:
        row = rows[label]
        memory = material.get(label)
        if review_statuses.get(label) in INCOMPLETE_VISIBILITY_REVIEWS:
            row.update(reason="VISIBILITY_REVIEW_INCOMPLETE")
            if semantic is not None:
                row["status"] = "TECHNICAL_FAILURE"
        elif memory is None or (semantic is not None and review_statuses.get(label) == "DEFAULT_ONLY"):
            row["reason"] = "CP_NOT_MATERIALIZED_IN_RUN"
        elif memory["checkpoint_id"] != row["checkpoint_id"]:
            raise ValueError("EPISODE_MEMORY_CHECKPOINT_MISMATCH")
        elif memory.get("status") == "HELD" or (semantic is None and not memory["evidence"]):
            row.update(status="HELD", reason="NO_VISIBLE_EVIDENCE")
        else:
            row.update(
                status="PROVISIONAL_READY",
                memory_path=f"memory/{label}.json",
                memory_content_sha256=digest(memory),
            )
            if semantic is not None:
                parent = visibility_predecessor(rows, label, ordered)
                if parent != row["predecessor_cp"]:
                    row["visibility_predecessor_cp"] = parent
            ordered.append(label)

    comparisons = []
    adjacency = pairwise(ordered) if semantic is None else (
        (parent, label) for label in ordered
        if (parent := rows[label].get("visibility_predecessor_cp", rows[label]["predecessor_cp"])) is not None
    )
    for previous, current in adjacency:
        comparisons.append(
            {
                "earlier_checkpoint": previous,
                "later_checkpoint": current,
                **evidence_changes(material[previous], material[current]),
            }
        )
    return {
        **({"construction_version": SEMANTIC_CONSTRUCTION} if semantic is not None else {}),
        "clinical_status": CLINICAL_STATUS,
        "observation_scope": scope.declaration(),
        "checkpoints": rows,
        "provisional_order": ordered,
        "evidence_comparisons": comparisons,
    }
