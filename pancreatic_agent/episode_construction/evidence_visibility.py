"""CP-local developmental visibility. No research availability or release is minted here."""

from __future__ import annotations

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from hashlib import sha256

from .binding import BindingError, SourceBinding, normalize_visibility_assertion
from .runtime import BoundAnchor, SourceRecord, digest, identity
from .semantic import Citation

POLICY_VERSION = "evidence-visibility-v0.6"
ARCHIVED_DECISION_POLICIES = frozenset({
    "decision-evidence-v1", "decision-evidence-v1.1", "decision-evidence-v1.2",
})
DECISION_EXCLUDED_TYPES = frozenset({"术前小结", "术前讨论"})
DECISION_EXCLUSION = "DECISION_DOCUMENT_TYPE_EXCLUDED"
REVIEW_FAILED = "REQUIRED_SOURCE_REVIEW_UNRESOLVED"
CLINICAL_STATUS = "DEVELOPMENT_PROVISIONAL"
NEUTRAL_DECISION_QUESTION = (
    "围绕患者的根治性切除管理目标，根据截至当前时点已获得的临床信息及此前决策历史，"
    "重新评估患者当前状态，并确定现阶段合理的管理方向、行动及后续条件。"
)
AVAILABLE, UNAVAILABLE, UNRESOLVED = "AVAILABLE", "UNAVAILABLE", "UNRESOLVED"
OBJECTIVE_TYPES = {"检验", "影像", "病理"}
NARRATIVE_TYPE = "临床文书"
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


def document_types(source):
    return {
        unicodedata.normalize("NFKC", kind).strip().casefold()
        for kind in ((source.clinical_source_type or "").split(" · ", 1)[-1], source.source_title or "")
    }


def decision_excluded_handles(sources):
    """Apply the fixed downstream boundary to source identities and exact copies."""
    excluded = [source for source in sources.values() if document_types(source) & DECISION_EXCLUDED_TYPES]
    excluded_ids = {source.source_id for source in excluded}
    excluded_bodies = {source.text for source in excluded if source.text.strip()}
    return {
        handle for handle, source in sources.items()
        if source.source_id in excluded_ids or source.text in excluded_bodies
    }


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
    boundary_status: str | None = None
    anchor_type: str | None = None
    window_start: str | None = None
    time_support: tuple[str, ...] = ()
    reconstructed_upper_bound: ClockWindow | None = None

    def earlier_documentary_clocks(self):
        # A date-only V6 upper bound may be the scheduled procedure's date.
        # An earlier, bound trigger note is a reason to withhold evidence in
        # the intervening interval. Its body time is not a new decision instant.
        if (self.anchor_type is not None or self.boundary is None
                or self.boundary.precision not in {"DAY", "MONTH"}):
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
    source: SourceRecord, clocks, cp: Checkpoint, *, handle: str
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
    if clinical_type(source) == NARRATIVE_TYPE:
        recorded = body + created
        basis = tuple(clock.index for clock in recorded)
        if not recorded:
            return DefaultJudgment(UNRESOLVED, "DOCUMENT_CLOCK_UNKNOWN", basis)
        if any(clock.window.relative_to(cp.boundary) == "AFTER" for clock in recorded):
            return DefaultJudgment(UNAVAILABLE, "NARRATIVE_FORMED_AFTER_CP", basis)
        if not all(cp.clearly_before(clock.window) for clock in recorded):
            return DefaultJudgment(
                UNRESOLVED, "NARRATIVE_CLOCK_LATE_OR_OVERLAPPING", basis
            )
        if handle in cp.trigger_spans and cp.boundary.precision != "MONTH" and any(
            clock.window.start.date() == cp.boundary.start.date() for clock in recorded
        ):
            return DefaultJudgment(UNRESOLVED, "CURRENT_TRIGGER_NOTE_REQUIRES_SCOPE", basis)
        return DefaultJudgment(AVAILABLE, "NARRATIVE_RECORDED_BEFORE_CP_PROXY", basis)
    if clinical_type(source) not in OBJECTIVE_TYPES:
        return DefaultJudgment(UNRESOLVED, "SOURCE_TYPE_REQUIRES_REVIEW")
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
_BODY_DATE = re.compile(
    r"(?<!\d)(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})(?:日)?(?!\d)"
    r"(?:[ T]*(\d{1,2})[:时](\d{2})(?::(\d{2}))?分?)?"
)
_FUTURE_PLAN_MARKERS = (
    "定于",
    "拟于",
    "拟行",
    "拟施",
    "计划",
    "安排",
    "预约",
    "预计",
    "将于",
    "手术时间",
)
_PLAN_CLAUSE_BOUNDARIES = "，,。；;！？!?\n\r"


def _date_clause(text, match):
    """Return the punctuation-bounded clause containing a date."""

    left = 0
    for separator in _PLAN_CLAUSE_BOUNDARIES:
        left = max(left, text.rfind(separator, 0, match.start()) + 1)

    right = len(text)
    for separator in _PLAN_CLAUSE_BOUNDARIES:
        position = text.find(separator, match.end())
        if position >= 0:
            right = min(right, position)

    return text[left:right]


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


def quoted_dates(text):
    for year, month, day, hour, minute, second in _BODY_DATE.findall(text):
        stamp = f"{year}-{int(month):02}-{int(day):02}"
        if hour:
            stamp += f"T{int(hour):02}:{minute}"
            if second:
                stamp += f":{second}"
        yield clock_window(stamp)


def narrative_spans(source):
    for line in re.finditer(r"[^\r\n]+", source.text):
        if line[0].strip():
            yield "原文", line.start(), line.end()


def original_spans(source):
    if clinical_type(source) == NARRATIVE_TYPE:
        return narrative_spans(source)
    return objective_spans(source)


def projection_safe(text, cp):
    for match in _BODY_DATE.finditer(text):
        year, month, day, hour, minute, second = match.groups()

        stamp = f"{year}-{int(month):02}-{int(day):02}"

        if hour:
            stamp += f"T{int(hour):02}:{minute}"
            if second:
                stamp += f":{second}"

        date = clock_window(stamp)

        if date is None:
            return False

        if cp.clearly_before(date):
            continue

        # Only inspect the clause containing this date.
        context = _date_clause(text, match)

        if any(marker in context for marker in _FUTURE_PLAN_MARKERS):
            continue

        return False

    return True

def selection_has_explicit_future_date(text, cp):
    """Detect explicit later dates in selected narrative text.

    Same-day and overlapping dates are not rejected here.
    Future scheduled plans retain the existing exception.
    """

    for match in _BODY_DATE.finditer(text):
        dates = list(quoted_dates(match.group(0)))

        for date in dates:
            if date is None:
                continue

            if date.relative_to(cp.boundary) != "AFTER":
                continue

            context = _date_clause(text, match)

            if any(
                marker in context
                for marker in _FUTURE_PLAN_MARKERS
            ):
                continue

            return True

    return False

def subtract_ranges(start, end, excluded):
    """Subtract half-open intervals from [start, end)."""
    remaining = [(start, end)]

    for lo, hi in sorted(excluded):
        updated = []

        for a, b in remaining:
            if hi <= a or b <= lo:
                updated.append((a, b))
                continue

            if a < lo:
                updated.append((a, lo))

            if hi < b:
                updated.append((hi, b))

        remaining = updated

    return remaining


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
        self.duplicate_groups = defaultdict(list)
        for handle, key in self.duplicate_keys.items():
            self.duplicate_groups[key].append(handle)
        # An explicit source ID links its versions. Distinct IDs are linked
        # only by identical body, clinical type and delivery clocks.
        parents = {
            source.source_id: source.source_id for source in self.sources.values()
        }

        def root(source_id):
            while source_id != parents[source_id]:
                parents[source_id] = parents[parents[source_id]]
                source_id = parents[source_id]
            return source_id

        for group in self.duplicate_groups.values():
            roots = sorted({root(self.sources[handle].source_id) for handle in group})
            for other in roots[1:]:
                parents[other] = roots[0]
        self.evidence_ids = {
            handle: identity(
                "visibility-evidence", binding.patient_id, root(source.source_id)
            )
            for handle, source in self.sources.items()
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
        return {
            "sources": {
                handle: source.model_dump(mode="json", exclude={"text", "file_handle"})
                for handle, source in self.sources.items()
            },
            "identical_body_type_and_clock_groups": [
                group for group in self.duplicate_groups.values() if len(group) > 1
            ],
        }


class CheckpointVisibility:
    def __init__(self, cp: Checkpoint, pool: VisibilityPool):
        self.cp, self.pool = cp, pool
        self.policy_version = POLICY_VERSION
        self.defaults = {
            handle: default_temporal_policy(source, pool.clocks[handle], cp, handle=handle)
            for handle, source in pool.sources.items()
        }
        self.excluded_documents = decision_excluded_handles(pool.sources)

    def current_day_narrative(self, handle):
        boundary = self.cp.boundary
        if boundary is None or clinical_type(self.pool.sources[handle]) != NARRATIVE_TYPE:
            return False
        start = boundary.start.replace(hour=0, minute=0, second=0, microsecond=0)
        day = ClockWindow(start, start + timedelta(days=1), "DAY")
        return any(
            clock.window.relative_to(day) == "OVERLAP"
            for clock in clocks_with(self.pool.clocks[handle], BODY | CREATED)
        )

    def bound_event_note(self, handle):
        """A delayed entry can witness local facts at its explicitly bound clinical event."""
        cp = self.cp
        return (
            cp.boundary is not None
            and cp.boundary.precision in {"MINUTE", "SECOND"}
            and cp.anchor_type in {"CONTEMPORANEOUS_DOCUMENT", "DOCUMENTED_EVENT"}
            and handle in cp.time_support
            and bool(cp.trigger_spans.get(handle))
            and any(clock.window.relative_to(cp.boundary) == "OVERLAP"
                    for clock in clocks_with(self.pool.clocks[handle], BODY))
        )

    def report_anchor_selection_handles(self):
        """Find bound report triggers whose issuance defines the information boundary."""
        cp, pool = self.cp, self.pool
        if (
            cp.anchor_type != "PRECEDING_EVIDENCE"
            or cp.boundary_status != "DISTINCT"
            or cp.boundary is None
            or cp.boundary.precision not in {"SECOND", "MINUTE"}
        ):
            return []
        handles = {}
        for handle in cp.time_support:
            if (handle not in pool.sources or not cp.trigger_spans.get(handle)
                    or self.defaults[handle].reason != "ACQUISITION_OR_REPORT_OVERLAPS_CP_PRECISION"):
                continue
            source = pool.sources[handle]
            if clinical_type(source) not in OBJECTIVE_TYPES:
                continue
            acquired = clocks_with(pool.clocks[handle], ACQUISITION_ROLES)
            reported = clocks_with(pool.clocks[handle], REPORT)
            if (acquired and all(cp.clearly_before(clock.window) for clock in acquired)
                    and reported and all(clock.window == cp.boundary for clock in reported)):
                handles.setdefault(pool.duplicate_keys[handle], handle)
        return sorted(handles.values())

    def delayed_report_candidates(self):
        """Index initial imaging candidates whose performed exam precedes the cutoff."""
        if self.cp.boundary is None:
            return []
        candidates = {}
        for handle, source in self.pool.sources.items():
            if (not source.authorized or clinical_type(source) != "影像"
                    or self.defaults[handle].reason not in {
                        "REPORT_CLOCK_UNKNOWN", "REPORT_AFTER_CP_FINDING_AVAILABILITY_UNKNOWN",
                        "ACQUISITION_OR_REPORT_OVERLAPS_CP_PRECISION",
                    }):
                continue
            acquired = clocks_with(self.pool.clocks[handle], ACQUISITION_ROLES)
            if acquired and all(self.cp.clearly_before(clock.window) for clock in acquired):
                candidates.setdefault(self.pool.duplicate_keys[handle], handle)
        return sorted(candidates.values())

    def default_covers(self, target):
        group = self.pool.duplicate_groups[self.pool.duplicate_keys[target.handle]]
        if any(
            self.defaults[handle].status != AVAILABLE
            for handle in group
            if self.pool.sources[handle].authorized
        ):
            return False
        if target.anchor is None:
            return True
        source = self.pool.sources[target.handle]
        return any(
            start <= target.anchor.start
            and target.anchor.end <= end
            and projection_safe(source.text[start:end], self.cp)
            for _, start, end in original_spans(source)
        )

    def timely_support(self, target, supports, *, objective):
        """Check the ordering of a claimed cross-source clinical-use witness."""
        cp, pool = self.cp, self.pool
        acquired = clocks_with(pool.clocks[target.handle], ACQUISITION_ROLES)
        if not acquired and objective:
            return []
        reported = clocks_with(pool.clocks[target.handle], REPORT)
        qualifying = []
        for support in supports:
            handle = support.handle
            if (
                support.anchor is None
                or pool.duplicate_keys[handle] == pool.duplicate_keys[target.handle]
            ):
                continue
            clocks = pool.clocks[handle]
            if (self.defaults[handle].future_acquisition_guard
                    or (self.defaults[handle].reason == "NARRATIVE_FORMED_AFTER_CP"
                        and not self.bound_event_note(handle))):
                continue
            documented = clocks_with(clocks, BODY)
            created = clocks_with(clocks, CREATED)
            if (
                self.defaults[handle].status == AVAILABLE
                and clinical_type(pool.sources[handle]) in OBJECTIVE_TYPES
            ):
                clocks_for_use = clocks_with(clocks, REPORT) or clocks_with(
                    clocks, VERIFIED
                )
            elif (self.defaults[handle].status == AVAILABLE or (
                self.defaults[handle].reason == "CURRENT_TRIGGER_NOTE_REQUIRES_SCOPE"
                and all(cp.clearly_before(clock.window) for clock in documented + created)
            )) and projection_safe(support.anchor.exact_quote, cp):
                clocks_for_use = documented or created
            elif objective and any(
                a.start <= support.anchor.start and support.anchor.end <= a.end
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
                        (
                            support,
                            clock,
                            {
                                "support": support.dump(),
                                "clock_index": clock.index,
                                "use_window": [
                                    clock.window.start.isoformat(),
                                    clock.window.end.isoformat(),
                                ],
                                "acquisition_to_use_seconds": [
                                    {
                                        "clock_index": a.index,
                                        "min": (
                                            clock.window.start - a.window.end
                                        ).total_seconds(),
                                        "max": (
                                            clock.window.end - a.window.start
                                        ).total_seconds(),
                                    }
                                    for a in acquired
                                ],
                                "use_to_report_seconds": [
                                    {
                                        "clock_index": r.index,
                                        "min": (
                                            r.window.start - clock.window.end
                                        ).total_seconds(),
                                        "max": (
                                            r.window.end - clock.window.start
                                        ).total_seconds(),
                                    }
                                    for r in reported
                                    if r.window.relative_to(clock.window) != "UNKNOWN"
                                ],
                            },
                        )
                    )
        return qualifying

    def current_note_witnesses(self, target, support):
        """Use the bound CP trigger as the paired-answer context."""

        if target.anchor is None:
            return []

        if not any(
            clock.window.relative_to(self.cp.boundary)
            in {"BEFORE", "OVERLAP"}
            for clock in self.cp.trigger_records.get(target.handle, ())
        ):
            return []

        has_same_source_support = any(
            witness.handle == target.handle
            and witness.anchor is not None
            and witness.anchor.start <= target.anchor.start
            and target.anchor.end <= witness.anchor.end
            for witness in support
        )

        if not has_same_source_support:
            return []

        return [
            trigger
            for trigger in self.cp.trigger_spans.get(target.handle, ())
            if trigger.start <= target.anchor.start
            and target.anchor.end <= trigger.end
        ]

    def requires_selection_mask(self, handle):
        if clinical_type(self.pool.sources[handle]) != NARRATIVE_TYPE:
            return False
        if self.defaults[handle].reason == "CURRENT_TRIGGER_NOTE_REQUIRES_SCOPE":
            return True
        clocks = self.pool.clocks[handle]
        recorded = clocks_with(clocks, BODY) or clocks_with(clocks, CREATED)
        return any(
            clock.window.relative_to(self.cp.boundary) == "OVERLAP"
            for clock in recorded
        )

    def bind_selection_excerpt(self, handle, item):
        if (
            not isinstance(item, dict)
            or not isinstance(item.get("reason"), str)
            or not item["reason"].strip()
        ):
            raise ValueError("EXCERPT_REASON_REQUIRED")
        citation = {"source_handle": handle, "quote": item.get("quote")}
        if "occurrence" in item:
            citation["occurrence"] = item["occurrence"]
        target = self.pool.resolve(citation)
        if target.anchor is None:
            raise ValueError("EXACT_QUOTE_REQUIRED")
        return target

    def merge_source_selection_repair(self, initial_receipts, proposals):
        """Carry forward accepted selections when repairing rejected source excerpts."""
        def group_for(row):
            if isinstance(row, dict) and row.get("operation") == "SELECT_SOURCE":
                handle = row.get("source_handle")
                if isinstance(handle, str):
                    return self.pool.duplicate_keys.get(handle)
            return None

        accepted = {
            group: receipt
            for receipt in initial_receipts
            if receipt["application"] in {"APPLIED", "PARTIAL"}
            and (group := group_for(receipt["assertion"])) is not None
        }
        if not accepted:
            return proposals, []

        repairs = defaultdict(list)
        for proposal in proposals:
            group = group_for(proposal)
            if group in accepted:
                repairs[group].append(proposal)

        merged = {}
        issues = []
        for group, receipt in accepted.items():
            original = receipt["assertion"]
            merged[group] = original
            candidates = repairs[group]
            if receipt["application"] == "APPLIED" or len(candidates) != 1:
                continue
            repair = candidates[0]
            if not isinstance(repair.get("release"), list) or not isinstance(repair.get("withhold", []), list):
                continue

            release = [
                item for item, binding in zip(original["release"], receipt["excerpt_receipts"], strict=True)
                if binding["application"] == "APPLIED"
            ]
            withhold = list(original.get("withhold", []))
            mask_ranges = {(r["anchor"]["start"], r["anchor"]["end"]) for r in receipt["withheld_ranges"]}
            handle = original["source_handle"]
            for item in repair.get("withhold", []):
                try:
                    target = self.bind_selection_excerpt(handle, item)
                    start, end = target.anchor.start, target.anchor.end
                    if (start, end) in mask_ranges:
                        continue
                    if any(
                        start < r["anchor"]["end"] and r["anchor"]["start"] < end
                        for r in receipt["selected_ranges"]
                    ):
                        raise ValueError("REPAIR_MASK_OVERLAPS_ACCEPTED_RELEASE")
                except (TypeError, ValueError) as exc:
                    issues.append({"source_handle": handle, "excerpt": item, "reason": str(exc)})
                    continue
                withhold.append(item)
                mask_ranges.add((start, end))

            release.extend([item for item in repair["release"] if item not in release])
            merged[group] = {**original, "release": release, "withhold": withhold}

        revised = []
        for proposal in proposals:
            group = group_for(proposal)
            if group not in accepted:
                revised.append(proposal)
            elif group in merged:
                revised.append(merged.pop(group))
        revised.extend(merged.values())  # Keep accepted sources omitted by the repair.
        return revised, issues

    def apply_source_selections(self, assertions, required_handles, supplemental_handles):
        """Bind complete source selections for clinical notes and boundary reports.

        Anchor selections replace the default projection. Supplemental reviews
        add verified prior excerpts and mask explicitly withheld default spans.
        """
        pool = self.pool
        report_groups = {
            pool.duplicate_keys[h] for h in self.report_anchor_selection_handles()
        }

        required = {
            pool.duplicate_keys[h]: h
            for h in required_handles
        }

        supplemental = {
            pool.duplicate_keys[h]: h for h in supplemental_handles
            if pool.duplicate_keys[h] not in required
        }
        review = required | supplemental
        selections = {key: [] for key in required}
        selection_masks = {}

        proposals = defaultdict(list)
        legacy = []
        receipts = []
        issues = []

        for index, row in enumerate(assertions):
            if (
                not isinstance(row, dict)
                or row.get("operation") != "SELECT_SOURCE"
            ):
                legacy.append((index, row))
                continue

            receipt = {
                "assertion_index": index,
                "assertion": row,
                "application": "REJECTED",
            }
            receipts.append(receipt)

            handle = row.get("source_handle")

            if isinstance(handle, str) and handle in self.excluded_documents:
                receipt.update(application="UNRESOLVED", reason=DECISION_EXCLUSION)
                continue

            if (
                not isinstance(handle, str)
                or handle not in pool.sources
                or pool.duplicate_keys[handle] not in review
            ):
                receipt["reason"] = "SOURCE_OUTSIDE_SELECTION_SCOPE"
                issues.append({
                    "source_handle": handle,
                    "reason": receipt["reason"],
                })
                continue

            key = pool.duplicate_keys[handle]
            proposals[key].append((row, receipt))

        for key, handle in review.items():
            rows = proposals.get(key, [])

            if not rows:
                if key in supplemental:
                    continue
                issues.append({
                    "source_handle": handle,
                    "reason": "MISSING_SOURCE_SELECTION",
                })
                continue

            if len(rows) != 1:
                for _, receipt in rows:
                    receipt.update(
                        application="CONFLICT",
                        reason="MULTIPLE_SOURCE_SELECTIONS",
                    )

                issues.append({
                    "source_handle": handle,
                    "reason": "MULTIPLE_SOURCE_SELECTIONS",
                })
                continue

            row, receipt = rows[0]

            try:
                handle = row["source_handle"]
                source = pool.sources[handle]

                pool.resolve(handle)

                if clinical_type(source) != NARRATIVE_TYPE and key not in report_groups:
                    raise ValueError("NARRATIVE_SOURCE_REQUIRED")

                if self.cp.boundary is None:
                    raise ValueError("CP_BOUNDARY_UNKNOWN")

                if self.defaults[handle].future_acquisition_guard:
                    raise ValueError(self.defaults[handle].reason)

                late_entry = self.defaults[handle].reason == "NARRATIVE_FORMED_AFTER_CP"
                if late_entry and not self.bound_event_note(handle):
                    raise ValueError("FORMATION_AFTER_CUTOFF")

                use_default = row.get("use_default", False)
                if type(use_default) is not bool or (
                    use_default and self.defaults[handle].status != AVAILABLE
                ):
                    raise ValueError("DEFAULT_NOT_AVAILABLE_FOR_SOURCE")

                if (
                    not isinstance(row.get("reason"), str)
                    or not row["reason"].strip()
                    or not isinstance(row.get("release", [] if use_default else None), list)
                    or not isinstance(row.get("withhold", []), list)
                ):
                    raise ValueError("INVALID_SOURCE_SELECTION")

                masks = [
                    self.bind_selection_excerpt(handle, item)
                    for item in row.get("withhold", [])
                ]
                receipt["withheld_ranges"] = [mask.dump() for mask in masks]
                releases = row.get("release", [])
                if (key in required and releases
                        and self.requires_selection_mask(handle) and not masks):
                    raise ValueError("CURRENT_NOTE_REQUIRES_PAIRED_ANSWER_MASK")

                targets = []
                excerpt_receipts = []

                for item in releases:
                    try:
                        target = self.bind_selection_excerpt(handle, item)
                        if any(target.overlaps(mask) for mask in masks):
                            raise ValueError("NARRATIVE_RELEASE_OVERLAPS_WITHHELD_RANGE")
                        if late_entry and not any(target.anchor.end <= mask.anchor.start for mask in masks):
                            raise ValueError("LATE_ENTRY_REQUIRES_BOUND_PREDECISION_CLAUSE_AND_MASK")
                        if selection_has_explicit_future_date(
                            target.anchor.exact_quote,
                            self.cp,
                        ):
                            raise ValueError(
                                "NARRATIVE_SELECTION_CONTAINS_EXPLICIT_FUTURE_DATE"
                            )

                        if target not in targets:
                            targets.append(target)

                        excerpt_receipts.append({
                            "application": "APPLIED",
                            "evidence": target.dump(),
                            "reason": item["reason"],
                        })

                    except (TypeError, ValueError, BindingError) as exc:
                        excerpt_receipts.append({
                            "application": "REJECTED",
                            "excerpt": item,
                            "reason": str(exc),
                        })

                selections[key] = None if use_default else targets
                selection_masks.update(dict.fromkeys(masks, UNAVAILABLE))
                if use_default:
                    selection_masks.update(dict.fromkeys(targets, AVAILABLE))

                rejected = sum(
                    r["application"] == "REJECTED"
                    for r in excerpt_receipts
                )

                receipt.update(
                    application="PARTIAL" if rejected else "APPLIED",
                    basis=("AGENT_ADJUDICATED_BOUNDARY_REPORT_SELECTION" if key in report_groups
                           else "AGENT_ADJUDICATED_NARRATIVE_SELECTION"),
                    selected_ranges=[t.dump() for t in targets],
                    excerpt_receipts=excerpt_receipts,
                )

                if rejected:
                    issues.append({
                        "source_handle": handle,
                        "reason": "PARTIAL_SOURCE_SELECTION",
                        "rejected_excerpts": rejected,
                    })

            except (TypeError, ValueError, BindingError) as exc:
                receipt["reason"] = str(exc)
                issues.append({
                    "source_handle": handle,
                    "reason": str(exc),
                })

        return legacy, receipts, selections, selection_masks, set(review), set(supplemental), issues

    def apply_assertions(self, assertions, *, allowed_target_refs=None):
        receipts, accepted = [], []
        paired = {}
        for index, row in enumerate(assertions):
            receipt = {
                "assertion_index": index,
                "assertion": row,
                "application": "REJECTED",
            }
            receipts.append(receipt)
            try:
                row, repair = normalize_visibility_assertion(row)
                if repair is not None:
                    receipt.update(normalized_assertion=row, normalization=repair)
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
                support_refs = row["supported_by"]
                if isinstance(support_refs, (str, dict)):
                    support_refs = [support_refs]
                if not isinstance(support_refs, list) or not support_refs:
                    raise ValueError("SUPPORT_REQUIRED")
                support = [self.pool.resolve(ref) for ref in support_refs]
                receipt["support"] = [evidence.dump() for evidence in support]
                default = self.defaults[target.handle]
                if target.handle in self.excluded_documents:
                    receipt.update(application="UNRESOLVED", reason=DECISION_EXCLUSION)
                    continue
                basis = "BOUND_PROVISIONAL_ASSERTION"
                scoped_release = False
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

                    source = self.pool.sources[target.handle]
                    group = self.pool.duplicate_groups[
                        self.pool.duplicate_keys[target.handle]
                    ]

                    narrative_date_review = (
                        target.anchor is not None
                        and any(quoted_dates(target.anchor.exact_quote))
                        and clinical_type(source) == NARRATIVE_TYPE
                        and all(
                            self.defaults[h].status == AVAILABLE
                            for h in group
                            if self.pool.sources[h].authorized
                        )
                        and any(
                            start <= target.anchor.start
                            and target.anchor.end <= end
                            and not projection_safe(
                                source.text[start:end], self.cp
                            )
                            for _, start, end in original_spans(source)
                        )
                        and any(
                            entry.handle == target.handle
                            and entry.anchor is not None
                            and entry.anchor.start <= target.anchor.start
                            and target.anchor.end <= entry.anchor.end
                            for entry in support
                        )
                    )

                    if (
                        target.anchor
                        and not projection_safe(
                            target.anchor.exact_quote, self.cp
                        )
                        and not narrative_date_review
                    ):
                        raise ValueError("QUOTE_CONTAINS_UNRESOLVED_OR_LATER_DATE")

                    scoped_release = not self.default_covers(target)
                    if scoped_release and narrative_date_review:
                        basis = "SEMANTIC_REVIEW_OF_NARRATIVE_DATE"
                    elif scoped_release:
                        if target.anchor is None:
                            raise ValueError("AVAILABLE_OVERRIDE_REQUIRES_EXACT_SCOPE")
                        source = self.pool.sources[target.handle]
                        kind = clinical_type(source)
                        objective = kind in OBJECTIVE_TYPES
                        if objective and not any(
                            lo <= target.anchor.start < target.anchor.end <= hi
                            for _, lo, hi in objective_spans(source)
                        ):
                            raise ValueError("OUTSIDE_ORIGINAL_RESULT_SECTION")
                        if not objective and kind != NARRATIVE_TYPE:
                            raise ValueError("SOURCE_TYPE_REQUIRES_REVIEW")
                        timely = self.timely_support(
                            target, support, objective=objective
                        )
                        witnesses = (
                            []
                            if objective
                            else self.current_note_witnesses(target, support)
                        )
                        if not timely and not witnesses:
                            if objective:
                                receipt.update(application="UNRESOLVED", reason="NO_TIMELY_CROSS_SOURCE_QUOTATION")
                                continue
                            raise ValueError("NO_TIMELY_CROSS_SOURCE_QUOTATION")
                        receipt["timely_support"] = [timing for _, _, timing in timely]
                        if objective:
                            # The proposal links a late result to a clinical-use witness.
                            # The downstream text must come from the independently released witness.
                            receipt.update(
                                application="WITNESS_BOUND",
                                basis="EARLIER_ORIGINAL_WITNESS",
                                semantic_judgment={
                                    "reason": row["reason"],
                                    "shared_finding": row.get("shared_finding"),
                                },
                            )
                            continue
                        elif any(
                            target.anchor.exact_quote in witness.anchor.exact_quote
                            for witness, _, _ in timely
                        ):
                            basis = "INDEPENDENTLY_DOCUMENTED_PRIOR_TEXT_PROXY"
                        elif witnesses:
                            paired[index] = witnesses
                            basis = "PREDECISION_CLAUSE_WITH_PAIRED_ANSWER_MASK"
                        else:
                            raise ValueError("NO_INDEPENDENT_PRIOR_NARRATIVE_QUOTATION")
                receipt.update(
                    application="CONFIRMED"
                    if operation == default.status and not scoped_release
                    else "APPLIED",
                    basis=basis,
                )
                accepted.append((target, operation, receipt))
            except (TypeError, ValueError) as exc:
                receipt["reason"] = str(exc)

        effective = {}
        by_copy = defaultdict(list)
        for item in accepted:
            by_copy[self.pool.duplicate_keys[item[0].handle]].append(item)
        unpaired = set()
        for target, operation, receipt in accepted:
            if any(
                op != operation
                and target.overlaps(Evidence(target.handle, other.anchor))
                for other, op, _ in by_copy[self.pool.duplicate_keys[target.handle]]
            ):
                receipt.update(
                    application="CONFLICT", reason="OPPOSING_OVERLAPPING_ASSERTIONS"
                )
                effective[target] = UNRESOLVED
            else:
                effective[target] = operation
        for target, operation, receipt in accepted:
            witnesses = paired.get(receipt["assertion_index"])
            if not witnesses or effective.get(target) != AVAILABLE:
                continue
            answer = next(
                (
                    negative
                    for negative, status in effective.items()
                    if status == UNAVAILABLE
                    and negative.handle == target.handle
                    and negative.anchor
                    and target.anchor.end <= negative.anchor.start
                    and any(
                        witness.start <= negative.anchor.start
                        and negative.anchor.end <= witness.end
                        for witness in witnesses
                    )
                ),
                None,
            )
            if answer:
                receipt["paired_answer_mask"] = answer.dump()
            else:
                receipt.update(
                    application="REJECTED",
                    reason="CURRENT_NOTE_REQUIRES_PAIRED_ANSWER_MASK",
                )
                unpaired.add(target)
        still_supported = {
            target
            for target, op, receipt in accepted
            if op == AVAILABLE and receipt["application"] in {"APPLIED", "CONFIRMED"}
        }
        for target in unpaired - still_supported:
            effective.pop(target)
        return receipts, effective

    def materialize_memory(self, overridden, selections=None, supplemental=(), *, history=None, held_groups=()):
        """Publish exact original excerpts selected by the effective CP state."""
        pool, cp = self.pool, self.cp
        entries, provenance, withheld = [], {}, []
        operations = defaultdict(list)
        for target, status in overridden.items():
            operations[pool.duplicate_keys[target.handle]].append((target, status))

        for copy_key, group in pool.duplicate_groups.items():
            group = [handle for handle in group if pool.sources[handle].authorized]
            if not group or cp.boundary is None:
                continue
            handle = group[0]
            source = pool.sources[handle]
            if handle in self.excluded_documents or copy_key in held_groups:
                reason = DECISION_EXCLUSION if handle in self.excluded_documents else REVIEW_FAILED
                withheld.append({"source_handles": group, "reason": reason})
                continue
            masks, positives = [], []
            for target, status in operations[copy_key]:
                (positives if status == AVAILABLE else masks).append(target.anchor)
            if None in masks:
                withheld.append(
                    {"source_handles": group, "reason": "SOURCE_OR_COPY_RESTRICTED"}
                )
                continue

            candidates = list(original_spans(source))

            selected = (
                selections.get(copy_key)
                if selections is not None
                else None
            )

            use_default = selected is None or copy_key in supplemental
            default_available = use_default and all(self.defaults[h].status == AVAILABLE for h in group)

            parts = [(target.anchor.start, target.anchor.end, "原文") for target in selected or ()]
            if use_default and history and not any(
                self.defaults[h].future_acquisition_guard for h in group
            ):
                parts.extend(history.get(copy_key, ()))

            if default_available and not candidates:
                withheld.append({
                    "source_handles": group,
                    "reason": "NO_ORIGINAL_EXCERPT",
                })

            # Default projection applies only to sources without
            # an explicit source-level selection.
            for label, start, end in candidates if default_available else ():
                if projection_safe(source.text[start:end], cp):
                    parts.append((start, end, label))
            for anchor in positives:
                if anchor is None or any(
                    start <= anchor.start and anchor.end <= end
                    for start, end, _ in parts
                ):
                    continue
                if any(
                    anchor.start < mask.end and mask.start < anchor.end
                    for mask in masks
                ):
                    continue

                # Project objective evidence into its original result sections.
                # One assertion may span multiple sections.
                if clinical_type(source) in OBJECTIVE_TYPES:
                    for label, start, end in candidates:
                        lo = max(start, anchor.start)
                        hi = min(end, anchor.end)

                        if lo < hi and source.text[lo:hi].strip():
                            parts.append((lo, hi, label))

                    continue
                label = next(
                    (
                        label
                        for label, start, end in candidates
                        if start <= anchor.start and anchor.end <= end
                    ),
                    "原文",
                )
                if label != "原文" or clinical_type(source) == NARRATIVE_TYPE:
                    parts.append((anchor.start, anchor.end, label))

            mask_ranges = [
                (mask.start, mask.end)
                for mask in masks
                if mask is not None
            ]

            # Apply exact interval masks.
            parts = [
                (a, b, label)
                for start, end, label in parts
                for a, b in subtract_ranges(
                    start, end, mask_ranges
                )
                if source.text[a:b].strip()
            ]

            # Derive withheld ranges from actual release.
            released_ranges = [
                (start, end)
                for start, end, _ in parts
            ]

            for _, start, end in candidates if default_available else ():
                for a, b in subtract_ranges(
                    start, end, released_ranges
                ):
                    withheld.append({
                        "source_handles": group,
                        "start": a,
                        "end": b,
                        "reason": (
                            "RESTRICTED_OR_UNRESOLVED_ORIGINAL_EXCERPT"
                        ),
                    })

            if not parts:
                continue

            material = []
            for start, end, label in sorted(parts, key=lambda part: (part[0], -part[1], part[2])):
                if material and start < material[-1][1]:
                    prior_start, prior_end, prior_label = material[-1]
                    if end <= prior_end:
                        continue
                    if label == prior_label:
                        material[-1] = (prior_start, end, label)
                        continue
                    start = prior_end
                material.append((start, end, label))
            entry = {
                "evidence": pool.evidence_ids[handle],
                "type": source.clinical_source_type,
                "excerpts": [
                    {"field": label, "text": source.text[start:end]}
                    for start, end, label in material
                ],
            }
            acquisition = clocks_with(pool.clocks[handle], ACQUISITION_ROLES)
            if len(acquisition) == 1 and cp.clearly_before(acquisition[0].window):
                entry["observed_at"] = (
                    acquisition[0].raw.get("original_value_as_permitted")
                    or acquisition[0].raw["parsed_value"]
                )
            version = identity(
                "visibility-version",
                copy_key,
                sorted({pool.sources[h].source_version for h in group}),
                entry,
            )
            entry["version"] = version
            entries.append(entry)
            provenance[version] = [
                {
                    "source_handle": h,
                    "source_id": pool.sources[h].source_id,
                    "source_version": pool.sources[h].source_version,
                    "start": start,
                    "end": end,
                    "excerpt": index,
                }
                for h in group
                for index, (start, end, _) in enumerate(material)
            ]
        return (
            {
                "policy_version": self.policy_version,
                "clinical_status": CLINICAL_STATUS,
                "checkpoint_id": cp.checkpoint_id,
                "status": "PROVISIONAL_MATERIAL" if entries or (cp.anchor_type and cp.boundary) else "HELD",
                "evidence": entries,
            },
            {"provenance": provenance, "withheld": withheld},
        )

    def history_applies(self, previous_state):
        if previous_state is None or self.cp.boundary is None:
            return False
        prior = previous_state["decision_boundary"]
        window = clock_window(prior["original"], prior["precision"])
        cutoff = self.cp.boundary
        return window is not None and window.relative_to(cutoff) != "UNKNOWN" and window.start <= cutoff.start

    def history_ranges(self, previous_state):
        if not self.history_applies(previous_state):
            return {}
        ranges = defaultdict(set)
        for spans in previous_state["memory_projection"]["provenance"].values():
            for span in spans:
                handle = span["source_handle"]
                source = self.pool.binding.require(self.pool.handles[handle])
                start, end = span["start"], span["end"]
                if (source.source_id != span["source_id"] or source.source_version != span["source_version"]
                        or not 0 <= start < end <= len(source.text)):
                    raise ValueError("VISIBILITY_HISTORY_PROVENANCE_MISMATCH")
                if not projection_safe(source.text[start:end], self.cp):
                    continue
                field = next((label for label, lo, hi in original_spans(source)
                              if lo <= start and end <= hi), "原文")
                ranges[self.pool.duplicate_keys[handle]].add((start, end, field))
        return ranges

    def history_time_masks(self, previous_state):
        """Keep an exact, dated narrative restriction while its time is still outside the cutoff."""
        if not self.history_applies(previous_state):
            return {}
        masks = {}
        for entry in previous_state["unavailable"]:
            if entry["reason"] != "AGENT_ASSERTION" or not entry.get("anchor"):
                continue
            handle = entry["source_handle"]
            source = self.pool.binding.require(self.pool.handles[handle])
            if clinical_type(source) != NARRATIVE_TYPE:
                continue
            anchor = BoundAnchor.model_validate(entry["anchor"], strict=True)
            if (
                (anchor.patient_id, anchor.source_id, anchor.source_version)
                != (source.patient_id, source.source_id, source.source_version)
                or not 0 <= anchor.start < anchor.end <= len(source.text)
                or anchor.exact_quote != source.text[anchor.start:anchor.end]
                or anchor.source_sha256 != (source.text_sha256 or sha256(source.text.encode()).hexdigest())
            ):
                raise ValueError("VISIBILITY_HISTORY_PROVENANCE_MISMATCH")
            if not projection_safe(anchor.exact_quote, self.cp):
                masks[Evidence(handle, anchor)] = UNAVAILABLE
        return masks

    def materialize(
        self,
        assertions,
        *,
        allowed_target_refs=None,
        required_selection_handles=(),
        supplemental_selection_handles=(),
        previous_state=None,
        held_handles=(),
        held_ranges=(),
    ):
        (
            legacy, selection_receipts, selections, selection_masks,
            reviewed_groups, supplemental_groups, selection_issues,
        ) = self.apply_source_selections(
            assertions, required_selection_handles, supplemental_selection_handles,
        )
        receipts, overrides = self.apply_assertions(
            [row for _, row in legacy], allowed_target_refs=allowed_target_refs,
        )

        # Restore original assertion indices.
        for receipt, (index, _) in zip(receipts, legacy):
            receipt["assertion_index"] = index

            handle = receipt.get("evidence", {}).get("source_handle")

            if (
                handle in self.pool.duplicate_keys
                and self.pool.duplicate_keys[handle] in reviewed_groups
                and (receipt.get("normalized_assertion") or receipt["assertion"]).get("operation") == AVAILABLE
                and receipt["application"] != "WITNESS_BOUND"
            ):
                receipt.update(
                    application="REJECTED",
                    reason="USE_SOURCE_SELECTION_INSTEAD",
                )

        # Source selection is authoritative for its source group.
        # Legacy operations cannot silently override it.
        overrides = {
            target: status
            for target, status in overrides.items()
            if status != AVAILABLE or self.pool.duplicate_keys[target.handle] not in reviewed_groups
        }

        overrides.update(selection_masks)
        overrides.update(self.history_time_masks(previous_state))
        held_groups = {self.pool.duplicate_keys[h] for h in held_handles if h in self.pool.sources}
        # Required review blocks only the affected copy group when the review did not bind.
        for handle in required_selection_handles:
            group = self.pool.duplicate_keys[handle]
            if not any(
                receipt["application"] in {"PARTIAL", "APPLIED"}
                and self.pool.duplicate_keys[receipt["assertion"]["source_handle"]] == group
                for receipt in selection_receipts
            ):
                held_groups.add(group)

        # A deterministically bound range may be withheld while its semantic
        # assertion remains unresolved. Preserve independently verified siblings.
        # UNRESOLVED ranges take the same subtraction path as negative assertions.
        held_ranges = set(held_ranges)
        overrides.update(dict.fromkeys(held_ranges, UNRESOLVED))
        memory, projection = self.materialize_memory(
            overrides, selections=selections, supplemental=supplemental_groups,
            history=self.history_ranges(previous_state), held_groups=held_groups,
        )

        # Expose selected excerpts in the existing fragment audit.
        for targets in selections.values():
            for target in targets or ():
                overrides.setdefault(target, AVAILABLE)

        receipts = sorted(
            receipts + selection_receipts,
            key=lambda row: row["assertion_index"],
        )
        released = defaultdict(list)
        for version, locations in projection["provenance"].items():
            for row in locations:
                released[row["source_handle"]].append(
                    {
                        "start": row["start"],
                        "end": row["end"],
                        "version": version,
                    }
                )
        for receipt in receipts:
            if receipt["application"] != "WITNESS_BOUND":
                continue
            visible_witnesses = []
            for item in receipt["timely_support"]:
                witness = item["support"]
                anchor = witness["anchor"]
                if any(left <= anchor["start"] and anchor["end"] <= right
                       for left, right in ((r["start"], r["end"]) for r in released[witness["source_handle"]])):
                    visible_witnesses.append(witness)
            receipt["released_witnesses"] = visible_witnesses
            receipt["application"] = "SUPPORTED_BY_VISIBLE_WITNESS" if visible_witnesses else "UNRESOLVED"
            if not visible_witnesses:
                receipt["reason"] = "NO_LEGALLY_RELEASED_WITNESS"
        restricted = {
            handle for row in projection["withheld"] for handle in row["source_handles"]
        }
        states = {}
        for handle, default in self.defaults.items():
            status = overrides.get(Evidence(handle), default.status)
            reason = default.reason if status == default.status else "AGENT_ASSERTION"
            if handle in self.excluded_documents:
                status, reason = UNAVAILABLE, DECISION_EXCLUSION
            if self.pool.duplicate_keys[handle] in held_groups and handle not in self.excluded_documents:
                status, reason = UNRESOLVED, REVIEW_FAILED
            if (status == AVAILABLE and (handle in restricted or not released.get(handle))
                    or status == UNAVAILABLE and released.get(handle)):
                status, reason = UNRESOLVED, "SOURCE_CONTAINS_UNRELEASED_MATERIAL"
            if (
                not released.get(handle)
                and status == UNRESOLVED
                and any(
                    overrides.get(Evidence(other)) == UNAVAILABLE
                    for other in self.pool.duplicate_groups[
                        self.pool.duplicate_keys[handle]
                    ]
                )
            ):
                status, reason = UNAVAILABLE, "IDENTICAL_COPY_RESTRICTED"
            states[handle] = {
                "source_handle": handle,
                "status": status,
                "reason": reason,
                "default_status": default.status,
                "default_reason": default.reason,
                "proxy_clock_indices": list(default.clock_indices),
                "memory_ranges": released.get(handle, []),
            }
        fragments = [
            {
                **target.dump(),
                "status": status,
                "default_status": self.defaults[target.handle].status,
                "reason": (REVIEW_FAILED if target in held_ranges else
                           "OPPOSING_OVERLAPPING_ASSERTIONS" if status == UNRESOLVED else "AGENT_ASSERTION"),
                "memory_released": any(
                    row["start"] <= target.anchor.start
                    and target.anchor.end <= row["end"]
                    for row in released.get(target.handle, ())
                ),
            }
            for target, status in overrides.items()
            if target.anchor
        ]
        evidence = list(states.values()) + fragments
        return {
            "policy_version": self.policy_version,
            "clinical_status": CLINICAL_STATUS,
            "checkpoint_id": self.cp.checkpoint_id,
            "checkpoint_label": self.cp.label,
            "decision_boundary": {
                "original": self.cp.boundary_raw,
                "precision": self.cp.boundary.precision if self.cp.boundary else None,
                "construction_boundary_status": self.cp.boundary_status,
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
            "source_selection_issues": selection_issues,
            "memory_projection": projection,
            "memory_content_sha256": digest(memory),
        }, memory
