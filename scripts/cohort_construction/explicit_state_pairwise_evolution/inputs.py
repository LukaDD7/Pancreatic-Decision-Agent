"""Consume the sealed Track A release and freeze the actual model instructions."""

from dataclasses import dataclass
from hashlib import sha256
from importlib import import_module
import json
from pathlib import Path
import sys

from pancreatic_agent.episode_construction.evidence_visibility import subtract_ranges
from pancreatic_agent.episode_construction.runtime import digest
from ..natural_decision_probe.crossed_replay import episode_routes
from ..natural_decision_probe.decision_contract import decision_schema, revised_prompt
from ..natural_decision_probe.evidence import NeedsReview
from ..natural_decision_probe.runner import (
    FROZEN_V2_PROMPT_SHA256, PROBE, ROOT, _checked_attempt, read_prompt,
)
from ..pairwise_evolution_pilot.execution import freeze_file, response_json, write_text

HERE = Path(__file__).resolve().parent
SOURCE = ROOT.parent / "PDAC_Episode_Harness_Dev"
PLAN = json.loads((HERE / "plan.json").read_bytes())
SPLITS = {"learning": "Evolution", "evaluation": "Held-out"}
STATE_PROPERTIES = {"clinical_evidence": {"type": "string"},
                    "clinical_assessment": {"type": "string"},
                    "unresolved_issues": {"type": "array", "items": {"type": "string"}}}
STATE_SCHEMA = {"type": "object", "required": list(STATE_PROPERTIES), "properties": STATE_PROPERTIES}
CORE_ROLES = ("comparator", "verifier", "evolver", "evaluator", "strategy-check", "mechanism")


def compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def text_hash(value):
    return sha256(value.encode("utf-8")).hexdigest()


def read_manifest(root):
    blob = (root / "manifest.json").read_bytes()
    if sha256(blob).hexdigest() != PLAN["snapshot_sha256"]:
        raise NeedsReview("ES03_SNAPSHOT_MANIFEST_MISMATCH")
    manifest = json.loads(blob)
    if manifest["natural_v2_prompt_sha256"] != FROZEN_V2_PROMPT_SHA256:
        raise NeedsReview("ES03_SNAPSHOT_CONTRACT_MISMATCH")
    return manifest


def sealed_consumer(path, manifest):
    path = path.resolve()
    names = ("replay_archive", "projection", "consumers")
    for name in names:
        filename = name + ".py"
        if sha256((path / filename).read_bytes()).hexdigest() != manifest["implementation_sha256"][filename]:
            raise NeedsReview(f"ES03_CONSUMER_HASH_CHANGED:{filename}")
    sys.path.insert(0, str(path))
    write_bytecode = sys.dont_write_bytecode
    sys.dont_write_bytecode = True
    try:
        for name in names:
            module = import_module(name)
            if Path(module.__file__).resolve() != path / (name + ".py"):
                raise NeedsReview(f"ES03_CONSUMER_IMPORT_MISMATCH:{name}")
    finally:
        sys.dont_write_bytecode = write_bytecode
        sys.path.pop(0)
    return module


@dataclass(frozen=True)
class Case:
    release: object
    common_users: dict
    active_sources: dict
    material_edges: list

    @property
    def patient(self):
        return self.release.patient

    @property
    def order(self):
        return self.release.order


def materialize(release):
    """Keep the frozen User question and clock, using each endpoint's authoritative text."""
    common, active, prior_text = {}, {}, {}
    for turn, point in zip(release.turns, release.points, strict=True):
        cp = turn["cp"]
        user = json.loads(turn["user"])
        if (point["cp"] != cp or user["checkpoint"] != cp or not user.get("decision_question")
                or user["decision_time"] != point["decision_time"]
                or point["decision_time"] != {"evidence_cutoff": point["evidence_cutoff"],
                                               "precision": point["cutoff_precision"]}):
            raise NeedsReview(f"ES03_USER_SCOPE_MISMATCH:{cp}")
        history, active[cp], delta_docs, current_text, source_clocks = [], {}, {}, {}, {}
        for row in point["evidence"]:
            label = row["source"]
            if label in active[cp]:
                raise NeedsReview(f"ES03_AMBIGUOUS_SOURCE:{cp}:{label}")
            entries = turn["source_index"][label]
            active[cp][label] = entries
            source_clocks[label] = row["observed_at"]
            visible = []
            for part in row["excerpts"]:
                start, end = part["start"], part["end"]
                ranges = [tuple(pair) for entry in entries if entry["sources"] == row["sources"]
                          and entry["evidence_id"] == row["evidence_id"] and entry["supplied_at"] == part["since"]
                          for pair in entry["ranges"]]
                if start >= end or len(part["text"]) != end - start or subtract_ranges(start, end, ranges):
                    raise NeedsReview(f"ES03_EXCERPT_OUTSIDE_PERMISSION:{cp}:{label}")
                span = {key: part[key] for key in ("field", "text")}
                visible.append(span)
                if part["since"] == cp:
                    delta_docs.setdefault(label, []).append(span)
                for pos, char in enumerate(part["text"], start):
                    if not char.isspace():
                        current_text[(label, part["field"], pos)] = char
            doc = {"type": row["type"], "excerpts": visible}
            if row["observed_at"]:
                doc["observed_at"] = row["observed_at"]
            history.append({"source": label, "documents": [doc]})
        original_delta = {block["source"]: block["documents"][0] for block in user["history"]}
        if (original_delta.keys() != delta_docs.keys() or len(original_delta) != len(user["history"])
                or any(len(block["documents"]) != 1 for block in user["history"])
                or any(doc["excerpts"] != delta_docs[label] or doc.get("observed_at") != source_clocks[label]
                       for label, doc in original_delta.items())):
            raise NeedsReview(f"ES03_NATURAL_POINTWISE_DELTA_MISMATCH:{cp}")
        # A source correction has an explicit historical version. A permission loss cannot
        # silently re-enter through free-text state or old model recommendations.
        superseded = set(turn["superseded_sources"])
        if any(key[0] not in superseded and current_text.get(key) != char for key, char in prior_text.items()):
            raise NeedsReview(f"ES03_REVOKED_TEXT_REQUIRES_DEPENDENT_HISTORY_REVIEW:{release.patient}:{cp}")
        prior_text = current_text
        common[cp] = {key: value for key, value in user.items() if key not in {"history", "instructions"}}
        common[cp]["history"] = history
        if superseded:
            common[cp]["superseded_sources"] = sorted(superseded)
    return common, active


def open_split(root, consumer, manifest, split):
    result = {}
    for patient, (harness, count) in PLAN[split].items():
        release = consumer.open_pilot(root, patient, split=SPLITS[split],
                                      expected_manifest_sha256=PLAN["snapshot_sha256"])
        rec = manifest["pilot_recommendations"][patient]
        if (len(release.order) != count or release.order != rec["retained_order"]
                or rec["technical_coverage"] != "COMPLETE"
                or manifest["cases"][release.run]["model"] != harness):
            raise NeedsReview(f"ES03_CASE_SET_MISMATCH:{patient}")
        edges = [{"from": edge["from"], "to": edge["to"]} for edge in rec["material_change_pairs"]]
        if any(release.order.index(e["from"]) + 1 != release.order.index(e["to"]) for e in edges):
            raise NeedsReview(f"ES03_UNBOUND_EVIDENCE_CHANGE:{patient}")
        common, active = materialize(release)
        result[patient] = Case(release, common, active, edges)
    return result


def prompts_and_routes():
    archived = (PROBE / "crossed-contract-v2/new-decision.system.txt").read_bytes()
    if sha256(archived).hexdigest() != FROZEN_V2_PROMPT_SHA256:
        raise NeedsReview("ES03_ARCHIVED_NATURAL_PROMPT_MISMATCH")
    prompts = {path.stem: path.read_text(encoding="utf-8") for path in sorted((HERE / "prompts").glob("*.md"))}
    prompts["decision-contract"] = revised_prompt(read_prompt())
    prompts["guidelines"] = (HERE.parent / "pairwise_evolution_pilot/prompts/guidelines.md").read_text(encoding="utf-8")
    models = (PLAN["solver"], PLAN["challenger"], PLAN["comparator"])
    routes, exclusions = episode_routes(models)
    if exclusions:
        raise NeedsReview(f"ES03_ROUTE_UNAVAILABLE:{exclusions}")
    # The routed GLM is always-thinking. The Chat Completions gateway confirmed low is supported.
    glm = routes[PLAN["comparator"]]
    parameters = {key: value for key, value in glm["parameters"].items() if key != "thinking"}
    routes[PLAN["comparator"]] = {**glm, "parameters": {**parameters, "reasoning_effort": PLAN["glm_review_reasoning_effort"]}}
    role_models = {role: PLAN[role] for role in CORE_ROLES if role != "verifier"}
    preflight = ROOT / "private/route-preflight-v03/qwen"
    role_models["verifier"] = PLAN["verifier_fallback"]
    if (preflight / "route.json").is_file():
        route = json.loads((preflight / "route.json").read_bytes())
        model = PLAN["verifier_preferred"]
        request = json.loads((preflight / "request.json").read_bytes())
        tested = _checked_attempt(preflight, "v03/qwen/preflight", route, request["payload"]["messages"])
        if (route["parameters"]["model"] != model or tested["status"] != "COMPLETE"
                or response_json(tested["raw_assistant_text"]) != {"status": "OK"}):
            raise NeedsReview("ES03_VERIFIER_PREFLIGHT_MISMATCH")
        routes[model] = route
        role_models["verifier"] = model
    return prompts, routes, role_models


def solver_system(prompts, strategy, condition):
    components = [prompts["decision-contract"].rstrip(), prompts["history"].rstrip()]
    if condition == "A1":
        components.extend(("## State Instructions\n\n" + prompts["state"].rstrip(),
                           "在同一个 JSON 对象内保留全部 Decision 字段并增加 patient_state 属性。"
                           "previous_patient_state 为空时，依据本次原文建立状态。\n"
                           + compact({"patient_state": STATE_SCHEMA})))
    components.extend(("## Decision Strategy\n\n" + strategy.rstrip(),
                       "## Guideline Context\n\n" + prompts["guidelines"].rstrip()))
    return "\n\n".join(components) + "\n"


def task_system(prompts, role):
    return prompts[role].rstrip() + "\n\n## Guideline Context\n\n" + prompts["guidelines"]


def freeze_plan(out, prompts, routes, role_models, seed):
    for name, text in prompts.items():
        write_text(out / "freeze" / f"{name}.md", text)
    systems = {condition: solver_system(prompts, prompts["base-strategy"], condition)
               for condition in PLAN["conditions"]}
    systems.update({role: task_system(prompts, role) for role in CORE_ROLES})
    for name, text in systems.items():
        write_text(out / "freeze" / f"{name}.system.txt", text)
    freeze_file(out / "freeze" / "decision-schema.json", decision_schema(action_ids=True))
    freeze_file(out / "freeze" / "state-schema.json", STATE_SCHEMA)
    freeze_file(out / "freeze" / "experiment.json", {
        **PLAN, "seed": seed, "routes": routes, "role_models": role_models,
        "archived_natural_v2_prompt_sha256": FROZEN_V2_PROMPT_SHA256,
        "prompt_sha256": {name: text_hash(text) for name, text in prompts.items()},
        "effective_system_sha256": {name: text_hash(text) for name, text in systems.items()},
        "decision_schema_sha256": digest(decision_schema(action_ids=True)), "state_schema_sha256": digest(STATE_SCHEMA),
    })
