"""Consume the sealed Track A handoff without copying its private replay data."""

from collections import Counter, defaultdict
from dataclasses import dataclass
import json
import re

from scripts.cohort_construction.natural_decision_probe.evidence import NeedsReview
from scripts.cohort_construction.natural_decision_probe.runner import FROZEN_V2_PROMPT_SHA256, _check_turns

from ..pairwise_evolution_pilot.inputs import PLAN, byte_sha
from .study import BASE_COMMIT, DEVELOPMENT, HELDOUT


class Snapshot:
    def __init__(self, root, expected):
        self.root = root.resolve()
        raw = (self.root / "manifest.json").read_bytes()
        if not re.fullmatch(r"[a-f0-9]{64}", expected) or expected != byte_sha(raw):
            raise NeedsReview("TRACK_B_TRACK_A_MANIFEST_SEAL_MISMATCH")
        seal = (self.root / "manifest.sha256").read_text().split()
        if seal != [expected, "manifest.json"]:
            raise NeedsReview("TRACK_B_TRACK_A_DELIVERY_NOT_SEALED")
        self.sha = expected
        self.manifest = json.loads(raw)
        m = self.manifest
        if (m["snapshot_version"] not in {"track-a-research-replay-v1", "track-a-research-replay-v2"} or m["purpose"] != "MODEL_DEVELOPMENT"
                or m["execution_commit"] != PLAN["baseline_commit"]
                or m["natural_v2_prompt_sha256"] != FROZEN_V2_PROMPT_SHA256
                or m["pilot_consumer_commit"] != BASE_COMMIT
                or {p for p, split in m["patient_groups"].items() if split == "Held-out"} != set(HELDOUT)
                or any(m["patient_groups"].get(p) != "Evolution" for p in DEVELOPMENT)):
            raise NeedsReview("TRACK_B_TRACK_A_POLICY_OR_PATIENT_SPLIT_MISMATCH")

    def read(self, relative):
        path = self.root / relative
        if path.resolve() != path or not path.is_relative_to(self.root):
            raise NeedsReview("TRACK_B_TRACK_A_INPUT_PATH_MISMATCH")
        raw = path.read_bytes()
        if byte_sha(raw) != self.manifest["files_sha256"].get(relative):
            raise NeedsReview("TRACK_B_TRACK_A_INPUT_SEAL_MISMATCH")
        return json.loads(raw)

    def open(self, patient, split):
        if self.manifest["patient_groups"].get(patient) != split:
            raise NeedsReview("TRACK_B_TRACK_A_PATIENT_SPLIT_MISMATCH")
        selected = self.manifest["pilot_recommendations"][patient]
        run = selected["run"]
        case = self.manifest["cases"][run]
        files = {kind: f"inputs/{patient}/{run}/{kind}.json" for kind in ("natural", "pointwise")}
        if (selected["split"] != split or case["patient"] != patient or selected["files"] != files
                or case["input_files"] != files or case["order"] != selected["retained_order"]):
            raise NeedsReview("TRACK_B_TRACK_A_RUN_MISMATCH")
        natural, points = (self.read(files[kind]) for kind in ("natural", "pointwise"))
        turns, scope = natural["turns"], natural["scope"]
        _check_turns(turns, scope, sequential=True)
        if (scope["patient"] != patient or scope["research_replay_policy"] != self.manifest["snapshot_version"]
                or scope["crossed_archive_sha256"] != self.manifest["archive"]["sha256"]
                or scope["review_rulings_sha256"] != self.manifest["review_rulings_sha256"]
                or scope["checkpoint_permissions"] != case["permission_sha256_by_cp"]
                or [p["cp"] for p in points] != case["order"] or [t["cp"] for t in turns] != case["order"]
                or {p["cp"]: p["permission_sha256"] for p in points} != scope["checkpoint_permissions"]
                or len(turns) != selected["valid_cp_count"]):
            raise NeedsReview("TRACK_B_TRACK_A_CHECKPOINT_SCOPE_MISMATCH")
        edges = set(zip(case["order"], case["order"][1:]))
        pairs = [(row["from"], row["to"]) for row in selected["material_change_pairs"]]
        if len(set(pairs)) != len(pairs) or set(pairs) - edges or any(
            not row["reviewed_evidence_change"] for row in selected["material_change_pairs"]
        ):
            raise NeedsReview("TRACK_B_TRACK_A_MATERIAL_CHANGE_MISMATCH")
        return ReplayCase(patient, run, turns, points, {**scope, "research_replay_manifest_sha256": self.sha},
                          selected["material_change_pairs"])

    def development_audit(self, cell, archive_timeline):
        case = self.open(cell.key, "Evolution")
        record = self.manifest["cases"][case.run]
        if (case.scope["frozen_user_inputs_sha256"] != cell.frozen_sha256
                or record["source_run"].split("/")[-1] != cell.source_run.split("/")[-1]):
            raise NeedsReview("TRACK_B_REVISED_TO_ORIGINAL_CELL_MISMATCH")
        audit = {row["cp"]: row for row in self.read(record["comparison"])}
        prefix_clean, rows = True, []
        for i, turn in enumerate(cell.turns):
            cp = turn["cp"]
            review = audit[cp]
            if review["frozen_user_sha256"] != byte_sha(turn["user"].encode()):
                raise NeedsReview("TRACK_B_TRACK_A_TO_ORIGINAL_USER_MISMATCH")
            exposure = removed_exposures(archive_timeline.points[i], review["removed_intervals"])
            reasons = Counter(row["issue"] for row in exposure)
            prefix_clean = prefix_clean and review["status"] == "RETAIN" and not reasons
            rows.append({"cp": cp, "track_a_status": review["status"], "basis": review["basis"],
                         "frozen_user_sha256": review["frozen_user_sha256"],
                         "revised_user_sha256": review["revised_user_sha256"],
                         "removed_non_layout_exposures": dict(reasons), "witnesses": exposure,
                         "learning_prefix_eligible": prefix_clean})
        return case, rows


def removed_exposures(point, intervals):
    """Prove a clinical timing or target ruling intersects actually supplied text."""
    by_identity = defaultdict(list)
    for item in intervals:
        if not item["issue"].startswith("RR-SCOPE"):
            by_identity[(item["source_handle"], item["source_id"], item["source_version"])].append(item)
    rows = set()
    for doc in point["evidence"]:
        for source in doc["sources"]:
            identity = source["handle"], source["source_id"], source["source_version"]
            for item in by_identity[identity]:
                for part in doc["excerpts"]:
                    start, end = max(part["start"], item["start"]), min(part["end"], item["end"])
                    if start < end and (text := part["text"][start-part["start"]:end-part["start"]]).strip():
                        rows.add((doc["source"], start, end, item["issue"], byte_sha(text.encode())))
    return [{"source": label, "start": start, "end": end, "issue": issue, "text_sha256": sha}
            for label, start, end, issue, sha in sorted(rows)]


@dataclass
class ReplayCase:
    key: str
    run: str
    turns: list
    points: list
    scope: dict
    material_pairs: list

    @property
    def order(self):
        return [turn["cp"] for turn in self.turns]

    def evidence(self, index, *, coordinates=False):
        point, turn = self.points[index], self.turns[index]
        user = json.loads(turn["user"])
        sources = point["evidence"]
        if not coordinates:
            sources = [{key: row[key] for key in ("source", "type", "observed_at")}
                       | {"excerpts": [{key: part[key] for key in ("field", "text", "since")}
                                       for part in row["excerpts"]]} for row in sources]
        return {"checkpoint": point["cp"], "decision_time": user["decision_time"],
                "decision_question": user["decision_question"], "evidence_cutoff": point["evidence_cutoff"],
                "evidence": sources, "available_checkpoints": self.order[:index + 1]}


@dataclass
class DiagnosticCase:
    original: object
    revised: ReplayCase
    rulings: list

    @property
    def key(self):
        return self.original.key

    @property
    def order(self):
        return self.original.order

    @property
    def turns(self):
        return self.original.turns

    def evidence(self, index, *, coordinates=False):
        cp = self.order[index]
        ruling = self.rulings[index]
        if cp in self.revised.order:
            point = self.revised.evidence(self.revised.order.index(cp), coordinates=coordinates)
        else:
            user = json.loads(self.turns[index]["user"])
            point = {"checkpoint": cp, "decision_time": user["decision_time"],
                     "decision_question": user["decision_question"], "evidence": []}
        return {**point, "historical_input_status": ("MATCHED" if ruling["learning_prefix_eligible"]
                                                       else "ARCHIVED_DECISION_ONLY"),
                "track_a_clinical_evidence_status": ruling["track_a_status"]}


def comparable_diagnostic_input(case, original_order):
    """Compare licensed coordinates and cutoff, apart from delivery-specific identity fields."""
    points = []
    for i, cp in enumerate(case.order):
        if cp not in original_order:
            continue
        point = case.points[i]
        points.append({
            "cp": cp, "cutoff": point["evidence_cutoff"], "cutoff_precision": point["cutoff_precision"],
            "question": json.loads(case.turns[i]["user"])["decision_question"],
            "evidence": [{key: value for key, value in row.items() if key != "projection_version"}
                         for row in point["evidence"]],
        })
    return points
