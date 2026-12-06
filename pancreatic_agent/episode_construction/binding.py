"""Deterministic source binding, exact quote resolution and opaque semantic handles."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable

from pydantic import ValidationError

from .runtime import BoundAnchor, SourceRecord, identity
from .semantic import Citation


class BindingError(ValueError):
    pass


_VISIBILITY_ACTION_FIELDS = {"operation", "supported_by", "reason"}
_VISIBILITY_ASSERTION_FIELDS = _VISIBILITY_ACTION_FIELDS | {"evidence"}
_VISIBILITY_AUDIT_FIELDS = {"shared_finding", "note"}


def normalize_visibility_assertion(row):
    """Move misplaced action fields out of a citation when they have one owner."""
    if not isinstance(row, dict):
        raise BindingError("INVALID_ASSERTION_FIELDS")

    evidence = row.get("evidence")
    misplaced = (
        evidence.keys() & _VISIBILITY_ACTION_FIELDS
        if isinstance(evidence, dict)
        else set()
    )
    repair = None
    if misplaced:
        outer_action = row.keys() & _VISIBILITY_ACTION_FIELDS
        if (
            misplaced & outer_action
            or misplaced | outer_action != _VISIBILITY_ACTION_FIELDS
            or row.keys() - _VISIBILITY_ASSERTION_FIELDS - _VISIBILITY_AUDIT_FIELDS
        ):
            raise BindingError("AMBIGUOUS_NESTED_ASSERTION_FIELDS")

        action = {**{key: row[key] for key in outer_action}, **{key: evidence[key] for key in misplaced}}
        operation = action["operation"]
        support = action["supported_by"]
        reason = action["reason"]
        if (
            not isinstance(operation, str) or not operation.strip()
            or not isinstance(support, (str, dict, list)) or not support
            or not isinstance(reason, str) or not reason.strip()
        ):
            raise BindingError("INCOMPLETE_NESTED_ASSERTION_FIELDS")

        citation = {key: value for key, value in evidence.items() if key not in misplaced}
        try:
            Citation.model_validate(citation, strict=True)
        except ValidationError:
            raise BindingError("INVALID_NESTED_ASSERTION_CITATION") from None

        moved = sorted(misplaced)
        row = {**row, "evidence": citation, **action}
        repair = {
            "issue_id": "EV-007" if not outer_action else "EV-008",
            "status": "REPAIRED",
            "from": "evidence",
            "moved_fields": moved,
        }

    if (
        not _VISIBILITY_ASSERTION_FIELDS <= row.keys()
        or row.keys() - _VISIBILITY_ASSERTION_FIELDS - _VISIBILITY_AUDIT_FIELDS
    ):
        raise BindingError("INVALID_ASSERTION_FIELDS")
    return row, repair


class SourceBinding:
    def __init__(self, patient_id: str, sources: Iterable[SourceRecord]):
        self.patient_id = patient_id
        self.sources: dict[str, SourceRecord] = {}
        self.handles: dict[tuple[str, str], str] = {}
        for source in sources:
            if source.patient_id != patient_id:
                raise BindingError("DEEP-B04: cross-patient source")
            key = (source.source_id, source.source_version)
            if key in self.handles:
                raise BindingError("DEEP-B06: duplicate source identity/version")
            handle = identity(
                "source",
                patient_id,
                *key,
                hashlib.sha256(source.text.encode()).hexdigest(),
            )
            self.handles[key] = handle
            self.sources[handle] = source

    def handle(self, source_id: str, version: str | None = None) -> str:
        candidates = [
            h
            for (sid, ver), h in self.handles.items()
            if sid == source_id and (version is None or ver == version)
        ]
        if len(candidates) != 1:
            raise BindingError("DEEP-B07: source/version missing or ambiguous")
        return candidates[0]

    def require(self, handle: str) -> SourceRecord:
        source = self.sources.get(handle)
        if source is None:
            raise BindingError("DEEP-B07: unknown source handle")
        if not source.authorized:
            raise BindingError("DEEP-B03: source not authorized")
        return source

    def bind(self, citation: Citation) -> BoundAnchor:
        source = self.require(citation.source_handle)
        positions, offset = [], 0
        while True:
            start = source.text.find(citation.quote, offset)
            if start < 0:
                break
            positions.append(start)
            offset = start + 1
        if not positions:
            raise BindingError("DEEP-B08: exact quote missing")
        if len(positions) > 1 and citation.occurrence is None:
            raise BindingError("DEEP-B09: quote ambiguous; occurrence required")
        index = (citation.occurrence or 1) - 1
        if index >= len(positions):
            raise BindingError("DEEP-B10: occurrence outside source")
        start = positions[index]
        sha = hashlib.sha256(source.text.encode()).hexdigest()
        return BoundAnchor(
            anchor_id=identity(
                "anchor",
                self.patient_id,
                source.source_id,
                source.source_version,
                sha,
                start,
                citation.quote,
            ),
            patient_id=self.patient_id,
            source_id=source.source_id,
            source_version=source.source_version,
            source_sha256=sha,
            start=start,
            end=start + len(citation.quote),
            exact_quote=citation.quote,
        )

    def bind_many(self, citations: Iterable[Citation]) -> list[BoundAnchor]:
        anchors = {a.anchor_id: a for a in (self.bind(c) for c in citations)}
        return [anchors[key] for key in sorted(anchors)]

    def cite_anchor(self, anchor: dict) -> Citation:
        source_id = anchor.get("source", anchor.get("source_id"))
        version = anchor.get("version", anchor.get("source_version"))
        handle = self.handle(source_id, version)
        source = self.require(handle)
        quote = anchor.get("exact_quote", anchor.get("quote"))
        start, end = anchor.get("start"), anchor.get("end")
        expected_hash = anchor.get("body_sha256", anchor.get("source_sha256"))
        actual_hash = hashlib.sha256(source.text.encode()).hexdigest()
        if expected_hash and expected_hash != actual_hash:
            raise BindingError("DEEP-B02: historical anchor body hash mismatch")
        if (
            start is None
            or end != start + len(quote or "")
            or source.text[start:end] != quote
        ):
            raise BindingError("DEEP-B11: historical coordinates disagree with source")
        positions, offset = [], 0
        while quote:
            pos = source.text.find(quote, offset)
            if pos < 0:
                break
            positions.append(pos)
            offset = pos + 1
        if start not in positions:
            raise BindingError("DEEP-B08: historical quote missing")
        return Citation(
            source_handle=handle, quote=quote, occurrence=positions.index(start) + 1
        )

    def model_sources(self) -> list[dict]:
        return [
            {**s.model_metadata(h), "evidence_summary": s.text}
            for h, s in sorted(self.sources.items())
            if s.authorized
        ]


_RUNTIME_KEYS = {
    "checkpoint_id",
    "episode_id",
    "patient_id",
    "patient_alias",
    "source_id",
    "source_version",
    "hash",
    "sha256",
    "content_sha256",
    "file_handle",
    "file_path",
    "path",
    "authorization",
    "migration",
    "validation_receipts",
    "runtime_state",
    "run_id",
}


def assert_model_surface(value):
    """An allowlisted schema plus recursive guard protects every generated payload."""
    if isinstance(value, dict):
        for key, child in value.items():
            if key in _RUNTIME_KEYS or key.endswith("_sha256"):
                raise BindingError("DEEP-B12: runtime field leaked: " + key)
            assert_model_surface(child)
    elif isinstance(value, list):
        for child in value:
            assert_model_surface(child)
