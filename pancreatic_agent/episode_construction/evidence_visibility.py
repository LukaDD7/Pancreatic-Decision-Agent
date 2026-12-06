"""CP-local developmental visibility. No research availability or release is minted here."""

from __future__ import annotations

import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta

from .binding import BindingError, SourceBinding
from .runtime import BoundAnchor, SourceRecord, digest, identity
from .semantic import Citation

POLICY_VERSION = "evidence-visibility-v0.1"
CLINICAL_STATUS = "DEVELOPMENT_PROVISIONAL"
AVAILABLE, UNAVAILABLE, UNRESOLVED = "AVAILABLE", "UNAVAILABLE", "UNRESOLVED"
OBJECTIVE_TYPES = {"检验", "影像", "病理"}
ACQUISITION_ROLES = {
    "SAMPLED",
    "EXAMINED",
    "ACQUIRED",
    "PERFORMED",
    "ADMINISTERED",
    "TREATED",
}
BODY = {"DOCUMENTED_IN_BODY"}
CREATED = {"CREATED"}
REPORT = {"REPORTED"}
VERIFIED = {"VERIFIED"}


@dataclass(frozen=True)
class ClockWindow:
    start: datetime
    end: datetime  # Exclusive end of the precision interval.
    precision: str

    def relative_to(self, other: ClockWindow | None) -> str:
        if other is None or (self.start.tzinfo is None) != (other.start.tzinfo is None):
            return "UNKNOWN"
        if self.end <= other.start:
            return "BEFORE"
        if self.start >= other.end:
            return "AFTER"
        return "OVERLAP"


def clock_window(value, precision=None) -> ClockWindow | None:
    """Compare recorded precision intervals, including date-only and minute clocks."""
    if not isinstance(value, str):
        return None
    value = value.strip()
    if not re.fullmatch(
        r"\d{4}-\d\d(?:-\d\d(?:[ T]\d\d(?::\d\d(?::\d\d(?:\.\d{1,6})?)?)?(?:Z|[+-]\d\d:\d\d)?)?)?",
        value,
    ):
        return None
    try:
        if len(value) == 7:
            start = datetime.fromisoformat(value + "-01")
            inferred = "MONTH"
        else:
            start = datetime.fromisoformat(value)
            local_part = re.split(r"Z|[+-]", value[10:])[0]
            inferred = {0: "DAY", 3: "HOUR", 6: "MINUTE"}.get(len(local_part), "SECOND")
        precision = precision or inferred
        if precision == "MONTH":
            start = start.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
            end = start.replace(
                year=start.year + (start.month == 12), month=start.month % 12 + 1
            )
        elif precision == "DAY" and inferred != "MONTH":
            start = start.replace(hour=0, minute=0, second=0, microsecond=0)
            end = start + timedelta(days=1)
        elif precision == "HOUR" and inferred in {"HOUR", "MINUTE", "SECOND"}:
            start = start.replace(minute=0, second=0, microsecond=0)
            end = start + timedelta(hours=1)
        elif precision == "MINUTE" and inferred in {"MINUTE", "SECOND"}:
            start = start.replace(second=0, microsecond=0)
            end = start + timedelta(minutes=1)
        elif precision == inferred == "SECOND":
            end = start + timedelta(seconds=1)
        else:
            return None
    except (OverflowError, ValueError):
        return None
    return ClockWindow(start, end, precision)


@dataclass(frozen=True)
class DocumentClock:
    index: int
    raw: dict
    window: ClockWindow | None


def document_clocks(source: SourceRecord) -> tuple[DocumentClock, ...]:
    result = []
    for index, raw in enumerate(source.clocks):
        value = raw.get("parsed_value")
        zone = raw.get("timezone_as_recorded")
        if zone and not isinstance(zone, str):
            value = None
        elif (
            zone
            and isinstance(value, str)
            and not re.search(r"(?:Z|[+-]\d\d:\d\d)$", value[10:])
        ):
            # The V6 inputs are local wall clocks. If another delivery records a
            # zone separately, compare it only when the offset is explicit.
            offset = {"UTC": "+00:00", "Z": "+00:00"}.get(zone, zone)
            value = (
                value + offset
                if len(value) > 10 and re.fullmatch(r"[+-]\d\d:\d\d", offset)
                else None
            )
        window = (
            clock_window(value, raw.get("precision"))
            if raw.get("status") in (None, "OBSERVED")
            else None
        )
        result.append(DocumentClock(index, raw, window))
    return tuple(result)


def clocks_with(clocks, roles):
    return tuple(
        clock
        for clock in clocks
        if clock.raw.get("role") in roles and clock.window is not None
    )


def clinical_type(source):
    return (source.clinical_source_type or "").partition(" · ")[0]


@dataclass(frozen=True)
class Checkpoint:
    label: str
    checkpoint_id: str
    boundary_raw: str | None
    boundary: ClockWindow | None
    decision_question: str | None
    time_basis: str | None
    trigger_records: dict[str, tuple[DocumentClock, ...]] = field(default_factory=dict)
    trigger_spans: dict[str, list[BoundAnchor]] = field(default_factory=dict)

    def earlier_documentary_clocks(self):
        # A date-only V6 upper bound may be the scheduled procedure's date.
        # An earlier, bound trigger note is a reason to withhold evidence in
        # the intervening interval. Its body time is not a new decision instant.
        if self.boundary is None or self.boundary.precision not in {"DAY", "MONTH"}:
            return {}
        return {
            handle: tuple(
                clock
                for clock in clocks
                if clock.window.relative_to(self.boundary) == "BEFORE"
            )
            for handle, clocks in self.trigger_records.items()
        }

    def clearly_before(self, clock: ClockWindow) -> bool:
        return clock.relative_to(self.boundary) == "BEFORE" and all(
            clock.relative_to(witness.window) == "BEFORE"
            for witnesses in self.earlier_documentary_clocks().values()
            for witness in witnesses
        )


@dataclass(frozen=True)
class DefaultJudgment:
    status: str
    reason: str
    clock_indices: tuple[int, ...] = ()
    future_acquisition_guard: bool = False


def default_temporal_policy(
    source: SourceRecord, clocks, cp: Checkpoint
) -> DefaultJudgment:
    """Use event and document clocks as developmental proxies at a single CP."""
    if not source.authorized:
        return DefaultJudgment(UNAVAILABLE, "SOURCE_NOT_AUTHORIZED")
    if not source.text.strip():
        return DefaultJudgment(UNRESOLVED, "SOURCE_BODY_EMPTY")
    if cp.boundary is None:
        return DefaultJudgment(UNRESOLVED, "CP_BOUNDARY_UNKNOWN")
    acquired = clocks_with(clocks, ACQUISITION_ROLES)
    later = [
        clock for clock in acquired if clock.window.relative_to(cp.boundary) == "AFTER"
    ]
    if later:
        whole = len(later) == len(acquired)
        return DefaultJudgment(
            UNAVAILABLE if whole else UNRESOLVED,
            "ACQUISITION_AFTER_CP"
            if whole
            else "MIXED_OR_CONFLICTING_ACQUISITION_CLOCKS",
            tuple(clock.index for clock in acquired),
            future_acquisition_guard=True,
        )
    # A report records an interpretation. A later verification timestamp can
    # coexist with an already issued report. An exam/sample alone is never a result.
    reported = clocks_with(clocks, REPORT) or clocks_with(clocks, VERIFIED)
    body = clocks_with(clocks, BODY)
    created = clocks_with(clocks, CREATED)
    if clinical_type(source) not in OBJECTIVE_TYPES:
        recorded = body + created
        reason = "NARRATIVE_REQUIRES_SCOPED_EVIDENCE"
        if not recorded:
            reason = "DOCUMENT_CLOCK_UNKNOWN"
        elif not all(cp.clearly_before(clock.window) for clock in recorded):
            reason = "NARRATIVE_CLOCK_LATE_OR_OVERLAPPING"
        return DefaultJudgment(
            UNRESOLVED, reason, tuple(clock.index for clock in recorded)
        )
    basis = tuple(clock.index for clock in acquired + reported)
    if not reported:
        return DefaultJudgment(UNRESOLVED, "REPORT_CLOCK_UNKNOWN", basis)
    if not acquired:
        return DefaultJudgment(UNRESOLVED, "ACQUISITION_CLOCK_UNKNOWN", basis)
    if any(
        r.window.relative_to(a.window) == "BEFORE" for r in reported for a in acquired
    ):
        return DefaultJudgment(UNRESOLVED, "REPORT_CLOCK_PRECEDES_ACQUISITION", basis)
    relevant = acquired + reported
    if all(cp.clearly_before(clock.window) for clock in relevant):
        return DefaultJudgment(
            AVAILABLE, "REPORT_AND_ACQUISITION_BEFORE_CP_PROXY", basis
        )
    # A delayed report does not establish that the underlying finding was unseen.
    timing = {clock.window.relative_to(cp.boundary) for clock in relevant}
    if "UNKNOWN" in timing:
        reason = "INCOMPARABLE_ACQUISITION_OR_REPORT_CLOCK"
    elif "AFTER" in timing:
        reason = "REPORT_AFTER_CP_FINDING_AVAILABILITY_UNKNOWN"
    elif "OVERLAP" in timing:
        reason = "ACQUISITION_OR_REPORT_OVERLAPS_CP_PRECISION"
    else:
        reason = "REPORT_OR_ACQUISITION_AFTER_EARLIER_TRIGGER_NOTE"
    return DefaultJudgment(UNRESOLVED, reason, basis)


@dataclass(frozen=True)
class Evidence:
    handle: str
    anchor: BoundAnchor | None = None

    @property
    def key(self):
        return self.anchor.anchor_id if self.anchor else self.handle

    def overlaps(self, other):
        return self.handle == other.handle and (
            self.anchor is None
            or other.anchor is None
            or self.anchor.start < other.anchor.end
            and other.anchor.start < self.anchor.end
        )

    def dump(self):
        return {
            "source_handle": self.handle,
            "anchor": self.anchor.model_dump(mode="json") if self.anchor else None,
        }


# These are original delivery labels. Each emitted excerpt retains its own
# source and coordinates. Unknown sections and later addenda stay in the audit.
PROJECTION_FIELDS = {
    "检验": {
        "检验项目名称",
        "检验结果值",
        "检验结果单位",
        "结果正常标志",
        "检验参考值",
        "标本",
    },
    "影像": {"original_findings", "original_impression"},
    "病理": {"病理诊断", "肉眼所见", "镜下所见"},
}
_FIELD = re.compile(r"^\[([^\[\]\r\n]+)\][ \t]*\r?$", re.MULTILINE)
_BODY_DATE = re.compile(r"(?<!\d)(20\d{2})[-/年](\d{1,2})[-/月](\d{1,2})(?:日)?(?!\d)")
_MANAGEMENT_TEXT = re.compile(
    r"取消手术|暂缓.{0,12}(?:手术|麻醉|穿刺|活检|EUS)|已行.{0,12}(?:手术|切除|化疗)|"
    r"(?:实施|拟行|建议|决定|定于).{0,16}(?:切除术|手术|化疗|放疗|EUS.?FNA)|"
    r"术后转入|术后入ICU|出院医嘱|生存结局|已经死亡|已死亡",
    re.IGNORECASE,
)


def objective_spans(source):
    allowed = PROJECTION_FIELDS.get(clinical_type(source), set())
    labels = list(_FIELD.finditer(source.text)) if allowed else []
    for index, label in enumerate(labels):
        if label[1] not in allowed:
            continue
        start = label.end()
        end = labels[index + 1].start() if index + 1 < len(labels) else len(source.text)
        content = source.text[start:end]
        if content.strip():
            yield (
                label[1],
                start + len(content) - len(content.lstrip()),
                start + len(content.rstrip()),
            )


def projection_safe(text, cp):
    if _MANAGEMENT_TEXT.search(text):
        return False
    for year, month, day in _BODY_DATE.findall(text):
        dated = clock_window(f"{year}-{int(month):02}-{int(day):02}")
        if dated is None or not cp.clearly_before(dated):
            return False
    return True


class VisibilityPool:
    """The authorized source pool and exact reference resolution, shared read-only by CPs."""

    def __init__(self, binding: SourceBinding, handles, evidence_refs):
        self.binding = binding
        self.handles = handles  # Public handle -> existing SourceBinding handle.
        self.sources = {
            label: binding.sources[internal] for label, internal in handles.items()
        }
        self.clocks = {
            label: document_clocks(source) for label, source in self.sources.items()
        }
        self.evidence_refs = evidence_refs
        self.duplicate_keys = {
            label: digest(
                [
                    source.text_sha256 or digest(source.text),
                    source.clinical_source_type,
                    [
                        {k: v for k, v in clock.items() if k != "basis"}
                        for clock in source.clocks
                    ],
                ]
            )
            for label, source in self.sources.items()
        }

    def resolve(self, ref) -> Evidence:
        if isinstance(ref, str):
            if ref in self.handles:
                self.binding.require(self.handles[ref])
                return Evidence(ref)
            if ref not in self.evidence_refs:
                raise BindingError("UNKNOWN_EVIDENCE_HANDLE")
            ref = self.evidence_refs[ref]
        citation = Citation.model_validate(ref, strict=True)
        handle = citation.source_handle
        if handle not in self.handles:
            raise BindingError("UNKNOWN_SOURCE_HANDLE")
        anchor = self.binding.bind(
            citation.model_copy(update={"source_handle": self.handles[handle]})
        )
        return Evidence(handle, anchor)

    def inventory(self):
        duplicates = defaultdict(list)
        for handle, signature in self.duplicate_keys.items():
            duplicates[signature].append(handle)
        return {
            "sources": {
                handle: source.model_dump(mode="json", exclude={"text", "file_handle"})
                for handle, source in self.sources.items()
            },
            "identical_body_type_and_clock_groups": [
                group for group in duplicates.values() if len(group) > 1
            ],
        }


class CheckpointVisibility:
    def __init__(self, cp: Checkpoint, pool: VisibilityPool):
        self.cp, self.pool = cp, pool
        self.defaults = {
            handle: default_temporal_policy(source, pool.clocks[handle], cp)
            for handle, source in pool.sources.items()
        }

    def timely_support(self, target, supports):
        """Check the ordering of a claimed cross-source clinical-use witness."""
        cp, pool = self.cp, self.pool
        acquired = clocks_with(pool.clocks[target.handle], ACQUISITION_ROLES)
        if (
            not acquired
            and clinical_type(pool.sources[target.handle]) in OBJECTIVE_TYPES
        ):
            return []
        qualifying = []
        for support in supports:
            handle = support.handle
            if (
                support.anchor is None
                or pool.duplicate_keys[handle] == pool.duplicate_keys[target.handle]
            ):
                continue
            clocks = pool.clocks[handle]
            if self.defaults[handle].future_acquisition_guard:
                continue
            documented = clocks_with(clocks, BODY)
            created = clocks_with(clocks, CREATED)
            if self.defaults[handle].status == AVAILABLE:
                clocks_for_use = clocks_with(clocks, REPORT) or clocks_with(
                    clocks, VERIFIED
                )
            elif (
                documented
                and created
                and all(cp.clearly_before(c.window) for c in documented + created)
            ):
                clocks_for_use = documented
            elif any(
                a.start < support.anchor.end and support.anchor.start < a.end
                for a in cp.trigger_spans.get(handle, ())
            ):
                # Only a bound source on this CP can corroborate clinical use
                # inside its imprecise decision interval when written later.
                clocks_for_use = tuple(
                    c
                    for c in cp.trigger_records.get(handle, ())
                    if c.window.relative_to(cp.boundary) == "OVERLAP"
                    and all(
                        c.window.relative_to(w.window) == "BEFORE"
                        for ws in cp.earlier_documentary_clocks().values()
                        for w in ws
                    )
                )
            else:
                continue
            for clock in clocks_for_use:
                if all(
                    a.window.relative_to(clock.window) == "BEFORE" for a in acquired
                ):
                    qualifying.append(
                        {"support": support.dump(), "clock_index": clock.index}
                    )
        return qualifying

    def apply_assertions(self, assertions, *, allowed_target_refs=None):
        receipts, accepted = [], []
        for index, row in enumerate(assertions):
            receipt = {
                "assertion_index": index,
                "assertion": row,
                "application": "REJECTED",
            }
            receipts.append(receipt)
            try:
                if not isinstance(row, dict) or set(row) != {
                    "evidence",
                    "operation",
                    "supported_by",
                    "reason",
                }:
                    raise ValueError("INVALID_ASSERTION_FIELDS")
                operation = row["operation"]
                if (
                    operation not in (AVAILABLE, UNAVAILABLE)
                    or not isinstance(row["reason"], str)
                    or not row["reason"].strip()
                ):
                    raise ValueError("INVALID_OPERATION_OR_REASON")
                if allowed_target_refs is not None and (
                    not isinstance(row["evidence"], str)
                    or row["evidence"] not in allowed_target_refs
                ):
                    raise ValueError("ASSERTION_OUTSIDE_SCOPED_REVIEW")
                target = self.pool.resolve(row["evidence"])
                receipt["evidence"] = target.dump()
                if not isinstance(row["supported_by"], list) or not row["supported_by"]:
                    raise ValueError("SUPPORT_REQUIRED")
                support = [self.pool.resolve(ref) for ref in row["supported_by"]]
                receipt["support"] = [evidence.dump() for evidence in support]
                default = self.defaults[target.handle]
                basis = "BOUND_PROVISIONAL_ASSERTION"
                if (
                    operation == UNAVAILABLE
                    and default.status != UNAVAILABLE
                    and not any(entry.anchor for entry in support)
                ):
                    raise ValueError("UNAVAILABLE_OVERRIDE_REQUIRES_QUOTED_BASIS")
                if operation == AVAILABLE:
                    if self.cp.boundary is None:
                        raise ValueError("CP_BOUNDARY_UNKNOWN")
                    if default.future_acquisition_guard:
                        raise ValueError(default.reason)
                    if default.status != AVAILABLE:
                        if target.anchor is None:
                            raise ValueError("AVAILABLE_OVERRIDE_REQUIRES_EXACT_SCOPE")
                        clocks = self.pool.clocks[target.handle]
                        document = clocks_with(clocks, BODY) + clocks_with(
                            clocks, CREATED
                        )
                        dated_narrative = (
                            clinical_type(self.pool.sources[target.handle])
                            not in OBJECTIVE_TYPES
                            and clocks_with(clocks, BODY)
                            and clocks_with(clocks, CREATED)
                            and all(self.cp.clearly_before(c.window) for c in document)
                        )
                        if not dated_narrative:
                            timely = self.timely_support(target, support)
                            if not timely:
                                raise ValueError("NO_TIMELY_CROSS_SOURCE_QUOTATION")
                            receipt["timely_support"] = timely
                            basis = "CROSS_SOURCE_PROVISIONAL_AVAILABILITY"
                receipt.update(
                    application="CONFIRMED"
                    if operation == default.status
                    else "APPLIED",
                    basis=basis,
                )
                accepted.append((target, operation, receipt))
            except (TypeError, ValueError) as exc:
                receipt["reason"] = str(exc)

        effective = {}
        for target, operation, receipt in accepted:
            if any(
                op != operation and target.overlaps(other) for other, op, _ in accepted
            ):
                receipt.update(
                    application="CONFLICT", reason="OPPOSING_OVERLAPPING_ASSERTIONS"
                )
                effective[target] = UNRESOLVED
            else:
                effective[target] = operation
        return receipts, effective

    def materialize_memory(self, overridden):
        """Project allowlisted original result text. Retrospective audit never enters this file."""
        pool, cp = self.pool, self.cp
        entries, withheld = {}, []
        exclusions = defaultdict(list)
        for target, status in overridden.items():
            if status != AVAILABLE:
                exclusions[pool.duplicate_keys[target.handle]].append(target)

        for handle, source in pool.sources.items():
            if not source.authorized or cp.boundary is None:
                continue
            if self.defaults[handle].status != AVAILABLE:
                continue
            # Byte-identical time-matched copies cannot bypass a projection mask.
            masks = exclusions[pool.duplicate_keys[handle]]
            if any(target.anchor is None for target in masks):
                withheld.append(
                    {
                        "source_handle": handle,
                        "reason": "SOURCE_OR_IDENTICAL_COPY_RESTRICTED",
                    }
                )
                continue
            parts = list(objective_spans(source))
            if not parts:
                withheld.append(
                    {
                        "source_handle": handle,
                        "reason": "NO_PERMITTED_OBJECTIVE_EXCERPT",
                    }
                )
            excerpts, locations = [], []
            for label, start, end in parts:
                snippet = source.text[start:end]
                if any(
                    start < m.anchor.end and m.anchor.start < end for m in masks
                ) or not projection_safe(snippet, cp):
                    withheld.append(
                        {
                            "source_handle": handle,
                            "start": start,
                            "end": end,
                            "reason": "RESTRICTED_OR_UNRESOLVED_EXCERPT",
                        }
                    )
                    continue
                locations.append(
                    {
                        "source_handle": handle,
                        "start": start,
                        "end": end,
                        "excerpt": len(excerpts),
                    }
                )
                excerpts.append({"field": label, "text": snippet})
            if not excerpts:
                continue
            key = identity(
                "evidence",
                pool.binding.patient_id,
                pool.duplicate_keys[handle],
                [(position["start"], position["end"]) for position in locations],
            )
            entry, provenance = entries.setdefault(
                key,
                (
                    {
                        "evidence": key,
                        "type": source.clinical_source_type,
                        "excerpts": excerpts,
                    },
                    [],
                ),
            )
            provenance.extend(locations)
            acquisition = clocks_with(pool.clocks[handle], ACQUISITION_ROLES)
            if len(acquisition) == 1 and cp.clearly_before(acquisition[0].window):
                entry["observed_at"] = (
                    acquisition[0].raw.get("original_value_as_permitted")
                    or acquisition[0].raw["parsed_value"]
                )
        # Time-ordered support establishes a plausible early observation. The
        # assertion can still overstate what was known in the delayed document.
        # Audit the bound quote separately from the isolated Memory content.
        for target, status in overridden.items():
            if status == AVAILABLE and self.defaults[target.handle].status != AVAILABLE:
                withheld.append(
                    {
                        "source_handle": target.handle,
                        "anchor_id": target.anchor.anchor_id,
                        "reason": "PROVISIONAL_OVERRIDE_AUDIT_ONLY",
                    }
                )
        return (
            {
                "policy_version": POLICY_VERSION,
                "clinical_status": CLINICAL_STATUS,
                "checkpoint_id": cp.checkpoint_id,
                "evidence": [entry for entry, _ in entries.values()],
            },
            {
                "provenance": {
                    key: locations for key, (_, locations) in entries.items()
                },
                "withheld": withheld,
            },
        )

    def materialize(self, assertions, *, allowed_target_refs=None):
        receipts, overrides = self.apply_assertions(
            assertions, allowed_target_refs=allowed_target_refs
        )
        states = {}
        for handle, default in self.defaults.items():
            status = overrides.get(Evidence(handle), default.status)
            reason = default.reason if status == default.status else "AGENT_ASSERTION"
            if status == AVAILABLE and any(
                target.handle == handle and target.anchor and op != AVAILABLE
                for target, op in overrides.items()
            ):
                status, reason = UNRESOLVED, "SOURCE_CONTAINS_RESTRICTED_SPAN"
            states[handle] = {
                "source_handle": handle,
                "status": status,
                "reason": reason,
                "default_status": default.status,
                "default_reason": default.reason,
                "proxy_clock_indices": list(default.clock_indices),
            }
        fragments = [
            {
                **target.dump(),
                "status": status,
                "default_status": self.defaults[target.handle].status,
                "reason": "OPPOSING_OVERLAPPING_ASSERTIONS"
                if status == UNRESOLVED
                else "AGENT_ASSERTION",
            }
            for target, status in overrides.items()
            if target.anchor
        ]
        evidence = list(states.values()) + fragments
        memory, projection = self.materialize_memory(overrides)
        return {
            "policy_version": POLICY_VERSION,
            "clinical_status": CLINICAL_STATUS,
            "checkpoint_id": self.cp.checkpoint_id,
            "checkpoint_label": self.cp.label,
            "decision_boundary": {
                "original": self.cp.boundary_raw,
                "precision": self.cp.boundary.precision if self.cp.boundary else None,
                "construction_time_basis": self.cp.time_basis,
                "earlier_trigger_note_clocks": {
                    handle: [c.index for c in clocks]
                    for handle, clocks in self.cp.earlier_documentary_clocks().items()
                    if clocks
                },
            },
            "available": [entry for entry in evidence if entry["status"] == AVAILABLE],
            "unavailable": [
                entry for entry in evidence if entry["status"] == UNAVAILABLE
            ],
            "unresolved": [
                entry for entry in evidence if entry["status"] == UNRESOLVED
            ],
            "assertions": receipts,
            "memory_projection": projection,
            "memory_content_sha256": digest(memory),
        }, memory
