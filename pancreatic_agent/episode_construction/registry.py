"""One clinical rule source, a small predicate interpreter, mandatory Skill loading."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import PROTOCOL_VERSION, SCHEMA_VERSION

STAGES = ("discovery", "cp-adjudication", "episode-lifecycle", "transition")
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REGISTRY = REPO_ROOT / "configs/pdac_decision_episode_rules.v1.json"
DEFAULT_SKILLS = (
    REPO_ROOT
    / "scripts/cohort_construction/p2_checkpoint_harness/skills/episode-protocol-v1"
)


def matches(condition: dict, facts: dict) -> bool:
    """No clinical keywords are embedded in the interpreter."""
    if len(condition) != 1:
        raise ValueError("DEEP-R01: one predicate operator required")
    operator, value = next(iter(condition.items()))
    if operator in {"all_of", "any_of"}:
        results = [matches(child, facts) for child in value]
        return all(results) if operator == "all_of" else any(results)
    if operator == "signals_any":
        return bool(set(value) & set(facts.get("signals", [])))
    lookup = {
        "clinical_phases_any": "clinical_phase",
        "event_kinds_any": "event_kind",
        "scopes_any": "scope",
    }
    if operator in lookup:
        return facts.get(lookup[operator]) in value
    if operator == "has_decision_question":
        return bool(facts.get("decision_question")) is value
    raise ValueError("DEEP-R01: unknown predicate " + operator)


class RuleRegistry:
    def __init__(self, path: Path = DEFAULT_REGISTRY, *, verify_source: bool = True):
        self.path = Path(path)
        raw = self.path.read_bytes()
        self.sha256 = hashlib.sha256(raw).hexdigest()
        self.document = json.loads(raw)
        self.version = self.document["registry_version"]
        if (
            self.version != SCHEMA_VERSION
            or self.document["protocol_version"] != PROTOCOL_VERSION
        ):
            raise ValueError("DEEP-R02: registry version mismatch")
        seen = set()
        required = {
            "rule_id",
            "source_guideline",
            "source_version",
            "source_section",
            "clinical_phase",
            "decision_domain",
            "trigger_conditions",
            "candidate_opportunity_types",
            "required_source_basis",
            "exclusion_conditions",
            "uncertainty_handling",
            "rule_version",
        }
        for rule in self.document["rules"]:
            if (
                not required <= rule.keys()
                or rule["rule_id"] in seen
                or rule["rule_version"] != self.version
            ):
                raise ValueError("DEEP-R02: incomplete, duplicate, or mismatched rule")
            seen.add(rule["rule_id"])
            for predicate in [
                rule["trigger_conditions"],
                rule["exclusion_conditions"],
                *rule["opportunity_projection"].values(),
            ]:
                matches(predicate, {})  # validate even unselected branches
        self.source_receipts = []
        for source in self.document["sources"]:
            receipt = {"source_id": source["source_id"], "status": source["status"]}
            if source["status"] != "MISSING" and verify_source:
                path = REPO_ROOT / source["local_path"]
                actual = hashlib.sha256(path.read_bytes()).hexdigest()
                if actual != source["sha256"]:
                    raise ValueError("DEEP-R03: guideline source hash mismatch")
                receipt["sha256"] = actual
            elif source["status"] != "MISSING":
                receipt["status"] = "NOT_VERIFIED_IN_THIS_LOAD"
            self.source_receipts.append(receipt)

    def applicable(self, facts: dict) -> list[dict]:
        return [
            r
            for r in self.document["rules"]
            if matches(r["trigger_conditions"], facts)
            and not matches(r["exclusion_conditions"], facts)
        ]

    def model_rules(self) -> dict:
        # Version is instruction provenance; runtime paths, hashes and source IDs stay outside.
        return {
            "rule_version": self.version,
            "clinical_rules": [
                {
                    key: r[key]
                    for key in (
                        "rule_id",
                        "source_guideline",
                        "source_version",
                        "source_section",
                        "clinical_phase",
                        "decision_domain",
                        "trigger_conditions",
                        "candidate_opportunity_types",
                        "required_source_basis",
                        "exclusion_conditions",
                        "uncertainty_handling",
                        "decision_question",
                    )
                }
                for r in self.document["rules"]
            ],
            "consensus_source": "MISSING",
        }


class StageSkills:
    def __init__(self, registry: RuleRegistry, root: Path = DEFAULT_SKILLS):
        self.registry = registry
        self.root = Path(root)

    def load(self, stage: str) -> tuple[str, dict]:
        if stage not in STAGES:
            raise ValueError("DEEP-S01: unknown mandatory stage")
        path = self.root / stage / "SKILL.md"
        text = path.read_text(encoding="utf-8")
        parts = text.split("---", 2)
        if len(parts) != 3 or parts[0].strip():
            raise ValueError("DEEP-S01: Skill frontmatter missing")
        fields = dict(
            line.split(":", 1) for line in parts[1].strip().splitlines() if ":" in line
        )
        fields = {k.strip(): v.strip() for k, v in fields.items()}
        if (
            fields.get("version") != SCHEMA_VERSION
            or fields.get("rule_registry_version") != self.registry.version
            or fields.get("name") != "episode-protocol-v1-" + stage
        ):
            raise ValueError("DEEP-S02: Skill/Registry contract mismatch")
        prompt = (
            parts[2].strip()
            + "\n\n"
            + json.dumps(self.registry.model_rules(), ensure_ascii=False)
        )
        return prompt, {
            "stage": stage,
            "skill_version": fields["version"],
            "skill_sha256": hashlib.sha256(text.encode()).hexdigest(),
            "skill_path": str(path),
            "loaded": True,
            "registry_version": self.registry.version,
            "registry_sha256": self.registry.sha256,
            "prompt_sha256": hashlib.sha256(prompt.encode()).hexdigest(),
        }
