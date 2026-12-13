"""Project request-local evidence references and enforce checkpoint permissions."""

import json
import re

from pancreatic_agent.episode_construction.evidence_visibility import subtract_ranges
from scripts.cohort_construction.natural_decision_probe.evidence import NeedsReview

from ..pairwise_evolution_pilot.comparison import can_compare, original_candidate
from ..pairwise_evolution_pilot.inputs import authorized_quote, joined_excerpts


BLIND_IDENTITIES = re.compile(r"\b(?:Frozen(?:-repeat)?|Reflection|Pairwise-[PL]|Trajectory-directed|STR-[A-Z0-9-]+)\b", re.I)


class Timeline:
    def __init__(self, cell):
        self.cell = cell
        self.order = cell.order
        self.points = [cell.evidence(i, coordinates=True) for i in range(len(self.order))]
        self.sources = [{row["source"]: row for row in point["evidence"]} for point in self.points]

    def bind_quote(self, endpoint, citation):
        cp, label, quote = (citation[key] for key in ("cp", "source", "quote"))
        if cp not in self.order[:endpoint + 1] or len(quote.strip()) < 2:
            return []
        past = self.sources[self.order.index(cp)].get(label)
        current = self.sources[endpoint].get(label)
        if not past or not current or past["sources"] != current["sources"]:
            return []
        return [{"cp": cp, "source": label, "start": start, "end": end, "sources": current["sources"]}
                for start, end in authorized_quote(past["excerpts"], current["excerpts"], quote)]

    def view(self, indices, *, endpoint):
        """Keep time-indexed visibility and withhold passages retired at this endpoint."""
        indices = sorted(set(indices))
        if not indices or indices[0] < 0 or indices[-1] > endpoint or endpoint >= len(self.order):
            raise NeedsReview("TRACK_B_VIEW_OUTSIDE_PREFIX")
        active = self.sources[endpoint]
        allowed = {label: joined_excerpts(row["excerpts"]) for label, row in active.items()}
        lookup, catalog, checkpoints = {}, {}, []
        for i in indices:
            ids = []
            for label, row in self.sources[i].items():
                if label not in active or row["sources"] != active[label]["sources"]:
                    continue
                for part in row["excerpts"]:
                    left, right = part["start"], part["end"]
                    for start, end, current in allowed[label]:
                        lo, hi = max(left, start), min(right, end)
                        if lo >= hi:
                            continue
                        text = part["text"][lo-left:hi-left]
                        if text != current[lo-start:hi-start]:
                            raise NeedsReview("TRACK_B_SOURCE_VERSION_TEXT_MISMATCH")
                        identity = (label, lo, hi, part["field"], text)
                        if identity not in lookup:
                            ref = f"E{len(lookup) + 1:04}"
                            lookup[identity] = ref
                            catalog[ref] = {
                                "source": label, "type": row["type"], "field": part["field"],
                                **({"observed_at": row["observed_at"]} if row.get("observed_at") else {}),
                                "text": text, "start": lo, "end": hi, "sources": row["sources"], "visible_at": [],
                            }
                        ref = lookup[identity]
                        if ref not in ids:
                            ids.append(ref)
                            catalog[ref]["visible_at"].append(self.order[i])
            point = self.points[i]
            public = ("checkpoint", "decision_time", "decision_question", "evidence_cutoff",
                      "historical_input_status", "track_a_clinical_evidence_status")
            checkpoints.append({key: point[key] for key in public if key in point} | {"evidence_refs": ids})
        return View(checkpoints, catalog, endpoint)


class View:
    def __init__(self, checkpoints, catalog, endpoint):
        self.checkpoints = checkpoints
        self.catalog = catalog
        self.endpoint = endpoint

    def packet(self):
        return {"checkpoints": self.checkpoints, "evidence": {
            ref: {key: value for key, value in row.items() if key not in {"start", "end", "sources", "visible_at"}}
            for ref, row in self.catalog.items()
        }}

    def bind(self, refs, checkpoints):
        if not refs or len(set(refs)) != len(refs):
            return []
        scope = set(checkpoints)
        bound = []
        for ref in refs:
            row = self.catalog.get(ref)
            if not row or not scope.intersection(row["visible_at"]):
                return []
            bound.append({"ref": ref, **{key: row[key] for key in ("source", "start", "end", "sources")},
                          "checkpoints": [cp for cp in row["visible_at"] if cp in scope]})
        return bound

    def refs_for(self, location, *, cp=None):
        cp = cp or location["cp"]
        start, end = location["start"], location["end"]
        refs = {ref: (part["start"], part["end"]) for ref, part in self.catalog.items()
                if part["source"] == location["source"] and cp in part["visible_at"]
                and part["sources"] == location["sources"]
                and max(start, part["start"]) < min(end, part["end"])}
        return list(refs) if not subtract_ranges(start, end, refs.values()) else []


def decision_packet(timeline, view, trajectories, labels, *, skill_phrases=()):
    order = timeline.order
    indices = [order.index(row["checkpoint"]) for row in view.checkpoints]
    if not can_compare(trajectories, max(indices)):
        raise NeedsReview("TRACK_B_CANDIDATE_PREFIX_UNAVAILABLE")
    for model in labels.values():
        if [row["cp"] for row in trajectories[model]["checkpoints"][:max(indices) + 1]] != order[:max(indices) + 1]:
            raise NeedsReview("TRACK_B_CANDIDATE_ORDER_MISMATCH")
    result = view.packet()
    for row, i in zip(result["checkpoints"], indices, strict=True):
        row["candidates"] = {
            label: original_candidate(trajectories[model]["checkpoints"][i], skill_phrases)
            for label, model in labels.items()
        }
        if "historical_input_status" in row:
            # Track A assigns its own request-local source labels.
            for candidate in row["candidates"].values():
                for action in candidate.get("actions", []):
                    if isinstance(action, dict):
                        action.pop("sources", None)
    if any(model in {"Frozen", "Frozen-repeat", "Reflection", "Pairwise-P", "Pairwise-L", "Trajectory-directed"}
           for model in labels.values()):
        for row in result["checkpoints"]:
            serialized = json.dumps(row["candidates"], ensure_ascii=False)
            row["candidates"] = json.loads(BLIND_IDENTITIES.sub("[研究组已遮蔽]", serialized))
    retired = set(timeline.cell.turns[view.endpoint]["superseded_sources"])
    if retired and any(
        reference in json.dumps(row["candidates"], ensure_ascii=False) for row in result["checkpoints"]
        for reference in retired
    ):
        raise NeedsReview("TRACK_B_CANDIDATE_RETIRED_REFERENCE")
    return result
