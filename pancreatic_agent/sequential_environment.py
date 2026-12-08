"""Offline access to a materialized Layer 1 development Episode."""

import gzip
import json
import re
from collections import Counter, defaultdict
from copy import deepcopy
from dataclasses import dataclass
from hashlib import sha256
from itertools import chain, pairwise
from pathlib import Path

from pydantic import ValidationError

from .episode_construction.binding import SourceBinding
from .episode_construction.episode_materialization import INCOMPLETE_VISIBILITY_REVIEWS
from .episode_construction.evidence_visibility import CLINICAL_STATUS, subtract_ranges
from .episode_construction.runtime import SourceRecord, digest


class EnvironmentError(ValueError):
    """A Layer 1 artifact or a replay binding cannot be verified."""


def _json(path):
    return json.loads(path.read_bytes())


def _archive_json(archive, name, hashes):
    path = archive / name
    raw = (
        path.read_bytes()
        if path.exists()
        else gzip.decompress(path.with_suffix(".json.gz").read_bytes())
    )
    if sha256(raw).hexdigest() != hashes[name]:
        raise EnvironmentError(f"Archive digest mismatch: {name}")
    return json.loads(raw)


def _archive_sources(manifest, archive):
    hashes = manifest["archive_file_sha256"]
    ingress = _archive_json(archive, "ingress_receipt.json", hashes)
    try:
        sources = [
            SourceRecord.model_validate(row, strict=True)
            for row in _archive_json(archive, "sources.json", hashes)
        ]
    except ValidationError:
        raise EnvironmentError("Invalid source record in the bound archive") from None
    alias = manifest["patient_alias"]
    basis = ingress["authorization_basis"]
    if (
        not isinstance(alias, str)
        or not alias
        or ingress["patient_alias"] != alias
        or basis != "MANIFEST_VERIFIED_DEIDENTIFIED_DEVELOPMENT_DELIVERY"
        or ingress["redaction_idempotence"] != "PASS"
        or not ingress["delivery_file_sha256"]
        or ingress["new_body_manifest"]
        != [
            {
                "source_id": s.source_id,
                "source_version": s.source_version,
                "body_sha256": s.text_sha256,
            }
            for s in sources
        ]
    ):
        raise EnvironmentError("Unverified patient or archive delivery")
    binding = SourceBinding(alias, sources)
    names = _archive_json(archive, "handle_bindings.json", hashes)
    authorized = {
        names[key]: source
        for key, source in binding.sources.items()
        if source.authorized and source.authorization_basis == basis
    }
    if not authorized or len(set(names.values())) != len(names):
        raise EnvironmentError("Missing or ambiguous archived source permissions")
    return authorized


def _union(ranges):
    merged = []
    for start, end in sorted(ranges):
        if merged and start <= merged[-1][1]:
            start, previous_end = merged.pop()
            end = max(end, previous_end)
        merged.append((start, end))
    return merged


@dataclass(frozen=True)
class _Document:
    kind: str | None
    observed_at: str | None
    # Offsets stay in Runtime. Text here is already verified and permitted.
    excerpts: tuple[tuple[int, int, str, str], ...]

    def ranges(self):
        return _union((start, end) for start, end, _, _ in self.excerpts)

    def display(self, previously_permitted=()):
        excerpts = [
            {"field": field, "text": text[lo - start : hi - start]}
            for start, end, field, text in self.excerpts
            for lo, hi in subtract_ranges(start, end, previously_permitted)
        ]
        document = {"type": self.kind, "excerpts": excerpts}
        if self.observed_at is not None:
            document["observed_at"] = self.observed_at
        return document


def _permission_documents(memory, state, sources):
    """Bind each published excerpt and its copies to verified source coordinates."""
    provenance = state["memory_projection"]["provenance"]
    versions = [row["version"] for row in memory["evidence"]]
    if Counter(versions) != Counter(provenance.keys()):
        raise EnvironmentError("Published projection versions lack unique provenance")
    declared = Counter(
        (row["source_handle"], span["version"], span["start"], span["end"])
        for status in ("available", "unavailable", "unresolved")
        for row in state[status]
        for span in row.get("memory_ranges", ())
    )
    witnessed = Counter()
    evidence = defaultdict(dict)
    used_sources = set()
    for row in memory["evidence"]:
        by_excerpt = defaultdict(dict)
        for pos in provenance[row["version"]]:
            handle = pos["source_handle"]
            source = sources.get(handle)
            index, start, end = (pos[k] for k in ("excerpt", "start", "end"))
            if (
                source is None
                or source.source_id != pos["source_id"]
                or source.source_version != pos["source_version"]
                or source.clinical_source_type != row["type"]
                or any(type(n) is not int for n in (index, start, end))
                or not 0 <= index < len(row["excerpts"])
                or not 0 <= start < end <= len(source.text)
                or handle in by_excerpt[index]
                or source.text[start:end] != row["excerpts"][index]["text"]
            ):
                raise EnvironmentError(
                    "Published excerpt is outside verified source permission"
                )
            by_excerpt[index][handle] = (start, end)
            witnessed[(handle, row["version"], start, end)] += 1
        if not by_excerpt or len(by_excerpt) != len(row["excerpts"]):
            raise EnvironmentError("Published excerpt provenance is incomplete")
        handles = tuple(sorted(by_excerpt[0]))
        if (
            set(handles) & used_sources
            or any(
                locations.keys() != by_excerpt[0].keys()
                or len(set(locations.values())) != 1
                for locations in by_excerpt.values()
            )
            or any(sources[h].text != sources[handles[0]].text for h in handles[1:])
        ):
            raise EnvironmentError(
                "Published source versions or identical copies are ambiguous"
            )
        used_sources.update(handles)
        excerpts = tuple(
            (*by_excerpt[i][handles[0]], excerpt["field"], excerpt["text"])
            for i, excerpt in enumerate(row["excerpts"])
        )
        # These archive handles each bind one immutable source identity/version.
        # A different copy group has a different coordinate space.
        evidence[row["evidence"]][handles] = _Document(
            row["type"], row.get("observed_at"), excerpts
        )
    if witnessed != declared:
        raise EnvironmentError(
            "Published provenance disagrees with Layer 1 permission ranges"
        )
    return dict(evidence)


def _difference(current, previous):
    """Return the new excerpts and exact counts of gained/lost coordinates."""
    old = {key: doc.ranges() for key, doc in previous.items()}
    new = {key: doc.ranges() for key, doc in current.items()}
    if old == new:
        return [], 0, 0

    def characters(left, right):
        return sum(
            hi - lo
            for key, ranges in left.items()
            for start, end in ranges
            for lo, hi in subtract_ranges(start, end, right.get(key, ()))
        )

    documents = [
        doc
        for key, source in current.items()
        if (doc := source.display(old.get(key, ())))["excerpts"]
    ]
    return documents, characters(new, old), characters(old, new)


@dataclass(frozen=True)
class CheckpointEnvironment:
    """Tool methods are bound to the already verified current CP."""

    _current: dict
    _input: dict
    audit: dict

    def model_input(self):
        return deepcopy(self._input)

    def read_source(self, source: str):
        if source not in self._current:
            return {"error": "当前检查点无此可读来源"}
        return {"source": source, "documents": deepcopy(self._current[source])}

    def search_evidence(self, query: str):
        """Find a literal phrase within the currently permitted original passages."""
        if not query or not query.strip():
            raise ValueError("Provide a nonempty search phrase")
        hits = []
        for source, documents in self._current.items():
            matches = (
                (doc, part)
                for doc in documents
                for part in doc["excerpts"]
                if query in part["text"]
            )
            match = next(matches, None)
            if match:
                doc, part = match
                text = part["text"]
                start = text.index(query)
                hits.append(
                    {
                        "source": source,
                        "type": doc["type"],
                        "field": part["field"],
                        "text": text[max(0, start - 80) : start + len(query) + 80],
                    }
                )
                if len(hits) == 10:
                    break
        return hits


class Environment:
    """Read current or incremental evidence from one Layer 1 development Episode."""

    def __init__(self, run: Path, *, archive: Path | None = None):
        self._run = Path(run)
        try:
            episode = _json(self._run / "research/episode.json")
            manifest = _json(self._run / "run-manifest.json")
            self._checkpoints = episode["checkpoints"]
            self.order = tuple(episode["provisional_order"])
            self._comparisons = episode["evidence_comparisons"]
            ready = {
                label
                for label, row in self._checkpoints.items()
                if row["status"] == "PROVISIONAL_READY"
            }
            ids = [row["checkpoint_id"] for row in self._checkpoints.values()]
            if (
                not isinstance(episode["provisional_order"], list)
                or any(
                    not re.fullmatch(r"CP[0-9]{2,}", label)
                    for label in self._checkpoints
                )
                or any(
                    row["status"]
                    not in {"PROVISIONAL_READY", "HELD", "OUTSIDE_OBSERVATION"}
                    for row in self._checkpoints.values()
                )
                or len(set(ids)) != len(ids)
                or len(set(self.order)) != len(self.order)
                or set(self.order) != ready
                or not ready.issubset(manifest["checkpoints"])
                or [
                    (comparison["earlier_checkpoint"], comparison["later_checkpoint"])
                    for comparison in self._comparisons
                ]
                != list(pairwise(self.order))
            ):
                raise EnvironmentError(
                    "Layer 1 CP order is absent, ambiguous or inconsistent"
                )
            if (
                episode["clinical_status"] != CLINICAL_STATUS
                or manifest["clinical_status"] != CLINICAL_STATUS
                or episode["observation_scope"] != manifest["observation_scope"]
            ):
                raise EnvironmentError("Episode and Visibility run scope disagree")
            self.patient = manifest["patient_alias"]
            self.episode_sha256 = digest(episode)
            self._sources = _archive_sources(
                manifest, Path(archive or manifest["archive"])
            )
        except (
            OSError,
            EOFError,
            AttributeError,
            TypeError,
            KeyError,
            ValueError,
        ) as exc:
            raise EnvironmentError(f"Cannot open Layer 1 Episode: {exc}") from exc
        self._packages = {}

    @property
    def checkpoints(self):
        """Layer 1 checkpoint status and any held/out-of-observation reason."""
        return {
            label: {"status": row["status"], "reason": row.get("reason")}
            for label, row in self._checkpoints.items()
        }

    def _require_runnable(self, label):
        if label not in self.order:
            raise EnvironmentError(
                f"{label} is not runnable: {self.checkpoints.get(label)}"
            )

    def _load(self, label):
        if label not in self._packages:
            row = self._checkpoints[label]
            path = f"memory/{label}.json"
            try:
                if row["memory_path"] != path:
                    raise EnvironmentError("Unexpected CP memory path")
                memory = _json(self._run / path)
                state = _json(self._run / "research" / label / "evidence-state.json")
                if (
                    memory["status"] != "PROVISIONAL_MATERIAL"
                    or not memory["evidence"]
                    or state["checkpoint_label"] != label
                    or memory["checkpoint_id"] != row["checkpoint_id"]
                    or state["checkpoint_id"] != row["checkpoint_id"]
                    or memory["clinical_status"] != CLINICAL_STATUS
                    or state["clinical_status"] != CLINICAL_STATUS
                    or state["policy_version"] != memory["policy_version"]
                    or not isinstance(row["decision_boundary"], str)
                    or not row["decision_boundary"]
                    or state["decision_boundary"]["original"]
                    != row["decision_boundary"]
                    or not isinstance(row["decision_boundary_precision"], str)
                    or not row["decision_boundary_precision"]
                    or state["decision_boundary"]["precision"]
                    != row["decision_boundary_precision"]
                    or state["agent"]["status"] != row["visibility_review"]
                    or state["agent"]["status"] in INCOMPLETE_VISIBILITY_REVIEWS
                    or digest(memory) != row["memory_content_sha256"]
                    or state["memory_content_sha256"] != row["memory_content_sha256"]
                ):
                    raise EnvironmentError(
                        "CP package identity, status or digest mismatch"
                    )
                documents = _permission_documents(memory, state, self._sources)
            except (OSError, AttributeError, TypeError, KeyError, ValueError) as exc:
                raise EnvironmentError(
                    f"Cannot verify {label} evidence: {exc}"
                ) from exc
            self._packages[label] = documents
        return self._packages[label]

    def _source_handles(self, label, current):
        # Walk the published membership changes backwards, using only the
        # current package and its past. No earlier CP text is needed.
        changes = self._comparisons[:self.order.index(label)]
        try:
            deltas = [
                (
                    {row["evidence"] for row in change["added"]},
                    {row["evidence"] for row in change["withdrawn"]},
                )
                for change in changes
            ]
        except (KeyError, TypeError):
            raise EnvironmentError(f"Invalid published evidence changes for {label}") from None
        first = set(current)
        for added, withdrawn in reversed(deltas):
            if not added <= first or withdrawn & first:
                raise EnvironmentError(f"Inconsistent published evidence changes for {label}")
            first.difference_update(added)
            first.update(withdrawn)
        introduced = dict.fromkeys(chain(sorted(first), *(sorted(a) for a, _ in deltas)))
        return {key: f"资料 {number}" for number, key in enumerate(introduced, 1)}

    @staticmethod
    def _readable(current, handles):
        return {
            handles[key]: [doc.display() for doc in documents.values()]
            for key, documents in current.items()
        }

    def full_input(self, label: str):
        """Return the published decision time and all current licensed history."""
        self._require_runnable(label)
        current = self._load(label)
        readable = self._readable(current, self._source_handles(label, current))
        row = self._checkpoints[label]
        return {
            "decision_time": {
                "original": row["decision_boundary"],
                "precision": row["decision_boundary_precision"],
            },
            "history": [
                {"source": handle, "documents": documents}
                for handle, documents in readable.items()
            ],
        }

    def checkpoint(self, label: str, *, state_predecessor: str | None):
        self._require_runnable(label)
        index = self.order.index(label)
        if (index == 0 and state_predecessor is not None) or (
            index > 0 and state_predecessor not in self.order[:index]
        ):
            raise EnvironmentError(f"Unresolved actual state predecessor for {label}")
        previous = self._load(state_predecessor) if state_predecessor else {}
        current = self._load(label)
        handles = self._source_handles(label, current)
        if not previous.keys() <= handles.keys():
            raise EnvironmentError(f"Published evidence history omits a source before {label}")
        readable = self._readable(current, handles)
        changes = {"checkpoint": label, "added": [], "revised": [], "withdrawn": []}
        gained = lost = 0
        for key in dict.fromkeys([*current, *previous]):
            handle = handles[key]
            documents, gain, loss = _difference(
                current.get(key, {}), previous.get(key, {})
            )
            gained += gain
            lost += loss
            if key not in current:
                changes["withdrawn"].append(handle)
            elif key not in previous:
                changes["added"].append({"source": handle, "documents": documents})
            elif gain or loss:
                changes["revised"].append(
                    {
                        "source": handle,
                        "documents": documents,
                        "prior_text_withdrawn": bool(loss),
                    }
                )
        audit = {
            "checkpoint": label,
            "state_predecessor": state_predecessor,
            "memory_content_sha256": self._checkpoints[label]["memory_content_sha256"],
            "source_count": len(current),
            "document_version_count": sum(len(docs) for docs in current.values()),
            "permitted_characters": sum(
                end - start
                for docs in current.values()
                for doc in docs.values()
                for start, end in doc.ranges()
            ),
            "new_characters": gained,
            "withdrawn_characters": lost,
            **{k: len(changes[k]) for k in ("added", "revised", "withdrawn")},
        }
        return CheckpointEnvironment(readable, changes, audit)
