"""Bind the six designated cells to their original formal consumption receipts."""

from collections import defaultdict
from dataclasses import dataclass
from hashlib import sha256
import json
from pathlib import Path
from zipfile import ZipFile

from pancreatic_agent.episode_construction.evidence_visibility import subtract_ranges
from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.episode_construction.visibility_live import Archive
from scripts.cohort_construction.natural_decision_probe.batch import continuous_inputs, make_scope
from scripts.cohort_construction.natural_decision_probe.evidence import NeedsReview, dialogue_order, load_episode
from scripts.cohort_construction.natural_decision_probe.runner import _check_turns

HERE = Path(__file__).resolve().parent
PLAN = json.loads((HERE / "plan.json").read_text(encoding="utf-8"))


def byte_sha(value):
    return sha256(value).hexdigest()


def project_snapshot(snapshot, turn, *, superseded=()):
    """Use the authoritative CP projection, retaining the Solver's source labels."""
    by_identity = defaultdict(list)
    for handle, entries in turn["source_index"].items():
        if handle in superseded:
            continue
        for entry in entries:
            identity = tuple(sorted(
                (source["handle"], source["source_id"], source["source_version"])
                for source in entry["sources"]
            ))
            by_identity[(entry["evidence_id"], identity)].append((handle, entry["supplied_at"]))
    view = {}
    for key, document in snapshot.documents.items():
        labels = by_identity.get(key, [])
        if not labels:
            if any(
                key == (entry["evidence_id"], tuple(sorted(
                    (row["handle"], row["source_id"], row["source_version"]) for row in entry["sources"]
                )))
                for handle in superseded for entry in turn["source_index"].get(handle, ())
            ):
                continue
            raise NeedsReview(f"MISSING_FROZEN_SOURCE_LABEL:{snapshot.cp}")
        handles = {handle for handle, _ in labels}
        if len(handles) != 1:
            raise NeedsReview(f"AMBIGUOUS_FROZEN_SOURCE_LABEL:{snapshot.cp}")
        view[labels[0][0]] = document
    return view


def visible_pieces(document, allowed=None):
    """Yield field excerpts with the exact Unicode coordinates used to bind quotes."""
    if allowed is None:
        allowed = document.ranges()
    for start, end, text in document.passages:
        for left, right, field in document.fields:
            for low, high in allowed:
                lo, hi = max(start, left, low), min(end, right, high)
                if lo < hi:
                    yield lo, hi, field, text[lo - start:hi - start]


@dataclass
class Cell:
    patient: str
    harness: str
    turns: list
    scope: dict
    snapshots: list
    frozen_sha256: str
    rows: list
    exclusions: dict
    source_run: str

    @property
    def key(self):
        return self.patient

    @property
    def order(self):
        return [turn["cp"] for turn in self.turns]

    def evidence(self, index, *, coordinates=False):
        endpoint = self.turns[index]
        current = project_snapshot(self.snapshots[index], endpoint, superseded=endpoint["superseded_sources"])
        sources = []
        for handle, doc in sorted(current.items(), key=lambda pair: int(pair[0].rsplit(" ", 1)[1])):
            entries = endpoint["source_index"][handle]
            passages = []
            for start, end, field, value in visible_pieces(doc):
                covered = []
                for entry in entries:
                    for lo, hi in entry["ranges"]:
                        for left, right in subtract_ranges(max(start, lo), min(end, hi), covered):
                            if left >= right:
                                continue
                            covered.append((left, right))
                            passages.append({
                                "field": field, "text": value[left - start:right - start], "since": entry["supplied_at"],
                                **({"start": left, "end": right} if coordinates else {}),
                            })
                if subtract_ranges(start, end, covered):
                    raise NeedsReview(f"ENDPOINT_EXCERPT_NOT_RELEASED:{endpoint['cp']}")
            sources.append({
                "source": handle, "type": doc.kind,
                **({"observed_at": doc.observed_at} if doc.observed_at else {}),
                "excerpts": passages,
                **({"sources": [{"handle": h, "source_id": sid, "source_version": version}
                               for h, sid, version in doc.sources]} if coordinates else {}),
            })
        user = json.loads(endpoint["user"])
        base = {
            "checkpoint": endpoint["cp"], "decision_time": user["decision_time"],
            "decision_question": user["decision_question"],
            "available_checkpoints": self.order[:index + 1], "evidence": sources,
        }
        return base

    def changes(self, index):
        """Expose historical changes as source handles. Never reintroduce retired text."""
        end_turn = self.turns[index]
        active = project_snapshot(self.snapshots[index], end_turn, superseded=end_turn["superseded_sources"])
        changes = []
        for turn in self.turns[:index + 1]:
            released = []
            for handle, doc in active.items():
                if any(
                    entry["supplied_at"] == turn["cp"] and any(
                        start < hi and lo < end for start, end in doc.ranges() for lo, hi in entry["ranges"]
                    )
                    for entry in end_turn["source_index"][handle]
                ):
                    released.append(handle)
            user = json.loads(turn["user"])
            changes.append({
                "cp": turn["cp"], "decision_time": user["decision_time"], "sources_released_or_extended": released,
                **({"material_change": user["evidence_changes"]} if user.get("evidence_changes") else {}),
            })
        return changes

    def bind_quote(self, index, citation):
        cp, handle, quote = (citation.get(key) for key in ("cp", "source", "quote"))
        order = self.order[:index + 1]
        if cp not in order or not isinstance(quote, str) or len(quote.strip()) < 2:
            return []
        prior = next((row for row in self.evidence(order.index(cp), coordinates=True)["evidence"]
                      if row["source"] == handle), None)
        current = next((row for row in self.evidence(index, coordinates=True)["evidence"]
                        if row["source"] == handle), None)
        if prior is None or current is None or prior["sources"] != current["sources"]:
            return []
        matches = authorized_quote(prior["excerpts"], current["excerpts"], quote)
        return [
            {"cp": cp, "handle": handle, "start": start, "end": end,
             "sources": [{"handle": row["handle"], "id": row["source_id"], "version": row["source_version"]}
                         for row in current["sources"]]}
            for start, end in matches
        ]


def joined_excerpts(excerpts):
    """Join only adjacent or overlapping intervals from this one source version."""
    joined = []
    for part in sorted(excerpts, key=lambda row: (row["start"], row["end"])):
        start, end, text = (part[key] for key in ("start", "end", "text"))
        if not 0 <= start < end or len(text) != end - start:
            raise NeedsReview("PILOT_EXCERPT_COORDINATES_MISMATCH")
        if not joined or start > joined[-1][1]:
            joined.append((start, end, text))
            continue
        first, last, prefix = joined[-1]
        overlap = min(last, end) - start
        if prefix[start - first:start - first + overlap] != text[:overlap]:
            raise NeedsReview("PILOT_OVERLAPPING_EXCERPTS_DIFFER")
        if end > last:
            joined[-1] = first, end, prefix + text[overlap:]
    return joined


def authorized_quote(prior, current, quote):
    """Require a unique occurrence in the intersection of the two permission sets."""
    active = joined_excerpts(current)
    matches = []
    for start, _, text in joined_excerpts(prior):
        offset = text.find(quote)
        while offset != -1:
            left = start + offset
            right = left + len(quote)
            if any(lo <= left < right <= hi and value[left-lo:right-lo] == quote for lo, hi, value in active):
                matches.append((left, right))
            offset = text.find(quote, offset + 1)
    return matches if len(matches) == 1 else []


def audit_location(source_handle, start, end, turn, sources, *, position=None):
    record = sources[source_handle]
    if not 0 <= start < end <= len(record.text):
        raise NeedsReview("AUDIT_COORDINATE_OUTSIDE_ORIGINAL")
    matches = [
        handle for handle, entries in turn["source_index"].items()
        if any(
            entry["supplied_at"] == (position or turn["cp"])
            and any(source["handle"] == source_handle for source in entry["sources"])
            and any(lo <= start and end <= hi for lo, hi in entry["ranges"])
            for entry in entries
        )
    ]
    return {
        "source_handle": source_handle, "source_id": record.source_id, "source_version": record.source_version,
        "coordinate_unit": "UNICODE_CODEPOINT", "start": start, "end": end,
        "frozen_refs": matches, "original_quote": record.text[start:end],
    }


def load_cells(snapshot_zip, original_root, audit_path, *, patients=None):
    """Read original files first, confirm release artifacts against the named snapshot and formal consumer."""
    review = json.loads(audit_path.read_bytes())
    cells = {}
    selected = {**PLAN["evolution"], **PLAN["heldout"]}
    if set(review) != set(selected) or (patients is not None and not set(patients) <= selected.keys()):
        raise NeedsReview("PILOT_AUDIT_COHORT_MISMATCH")
    if patients is not None:
        selected = {key: selected[key] for key in patients}
    with ZipFile(snapshot_zip) as bundle:
        matrix = json.loads(bundle.read("MATRIX_SNAPSHOT.json"))
        if matrix["execution_commit"] != PLAN["baseline_commit"] or matrix["totals"]["frozen_turns"] != 64:
            raise NeedsReview("PILOT_ARCHIVE_FREEZE_MISMATCH")
        for patient, harness in selected.items():
            entry, = (r for r in matrix["cells"] if (r["patient"], r["model"]) == (patient, harness))
            run = original_root / entry["run"]
            research = original_root / entry["visibility_run"] / "research"
            episode_path = research / "episode.json"
            selected_files = [(run / "frozen-user-inputs.json", f"{entry['run']}/frozen-user-inputs.json"),
                              (episode_path, f"{entry['visibility_run']}/research/episode.json")]
            raw = []
            for file, member in selected_files:
                blob = file.read_bytes()
                if blob != bundle.read(member):
                    raise NeedsReview(f"PILOT_ARCHIVE_MEMBER_MISMATCH:{patient}:{file.name}")
                raw.append(blob)
            frozen, published = map(json.loads, raw)
            if (entry["status"] != "COMPLETED" or frozen["decision_model_called"] is not False
                    or frozen["classification"] != "FROZEN_DOWNSTREAM_USER_INPUT_NOT_EXECUTED"
                    or frozen["episode_sha256"] != byte_sha(raw[1])
                    or len(frozen["turns"]) != entry["frozen_turns"]):
                raise NeedsReview(f"PILOT_FROZEN_USER_MISMATCH:{patient}")
            turns, scope = continuous_inputs(
                episode_path, run, expected=frozen["episode_sha256"], general_question=frozen["general_question"],
            )
            _check_turns(turns, scope, sequential=True)
            # JSON transport materializes tuples as arrays. The archived User strings must still match exactly.
            if digest(turns) != digest(frozen["turns"]) or scope != frozen["scope"]:
                raise NeedsReview(f"PILOT_FORMAL_CONSUMER_MISMATCH:{patient}")
            turns = frozen["turns"]
            _, snapshots, _ = load_episode(episode_path, run, expected=frozen["episode_sha256"], verify_continuity=True)
            snapshots = dialogue_order(snapshots)
            source_pool = Archive(run).pool.sources
            audit_rows = []
            first_block = None
            if set(review[patient]) != {turn["cp"] for turn in turns}:
                raise NeedsReview(f"PILOT_AUDIT_CHECKPOINT_MISMATCH:{patient}")
            for index, turn in enumerate(turns):
                cp = turn["cp"]
                state = research / cp / "evidence-state.json"
                member = f"{entry['visibility_run']}/research/{cp}/evidence-state.json"
                if state.read_bytes() != bundle.read(member):
                    raise NeedsReview(f"PILOT_VISIBILITY_STATE_MISMATCH:{patient}:{cp}")
                entry_review = review[patient][cp]
                reasons = entry_review["status"]
                if reasons not in {"PASS", "TARGET_LEAK", "TIME_UNVERIFIED", "FUTURE_LEAK"}:
                    raise NeedsReview(f"PILOT_AUDIT_INVALID_STATUS:{patient}:{cp}")
                if reasons != "PASS" and first_block is None:
                    first_block = index
                locations = []
                for witness in entry_review.get("locations", []):
                    source_handle, left, right, *position = witness
                    locations.append(audit_location(
                        source_handle, left, right, turn, source_pool, position=position[0] if position else None,
                    ))
                if reasons != "PASS" and not any(location["frozen_refs"] for location in locations):
                    raise NeedsReview(f"PILOT_EXCLUSION_LACKS_FROZEN_WITNESS:{patient}:{cp}")
                audit_rows.append({
                    "cp": cp, "status": reasons, "decision_time": json.loads(turn["user"])["decision_time"],
                    "basis": entry_review["basis"], "locations": locations,
                    "consumed": first_block is None, "predecessor": turn["episode_adjacent_from"],
                    "selection_issue_count": turn["checkpoint_receipt"]["selection_issues"],
                    "user_sha256": byte_sha(turn["user"].encode()),
                    "visibility_state_sha256": turn["checkpoint_receipt"]["state_sha256"],
                })
            eligible = turns[:first_block]
            admissible_scope = make_scope(scope["origin"], {
                **{name: value for name, value in scope.items() if name not in ("turns_sha256", "checkpoint_permissions")},
                "pilot_original_turns_sha256": scope["turns_sha256"],
                "pilot_original_frozen_file_sha256": byte_sha(raw[0]),
                "pilot_prefix_endpoint": eligible[-1]["cp"] if eligible else None,
            }, eligible)
            if eligible:
                _check_turns(eligible, admissible_scope, sequential=True)
            cells[patient] = Cell(patient, harness, eligible, admissible_scope, snapshots[:first_block],
                                  byte_sha(raw[0]), audit_rows, scope.get("checkpoint_exclusions", {}), str(run))
    return cells
