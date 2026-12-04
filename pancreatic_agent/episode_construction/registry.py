"""Versioned clinical references; applicability belongs to the Agent."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from . import NORMALIZATION_SCHEMA, PROTOCOL_VERSION, SCHEMA_VERSION

STAGES = ("source-inventory", "discovery", "domain-projection", "cp-adjudication",
          "episode-lifecycle", "transition", "temporal-eligibility", "research-material-projection")
REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_REGISTRY = REPO_ROOT / "configs/pdac_decision_episode_rules.v1.1.json"
DEFAULT_SKILLS = REPO_ROOT / "scripts/cohort_construction/p2_checkpoint_harness/skills/episode-protocol-v1.1"


class RuleRegistry:
    normalization = False
    protocol_version = PROTOCOL_VERSION
    skill_prefix = "episode-protocol-v11-"
    skills_root = DEFAULT_SKILLS
    def __init__(self, path: Path = DEFAULT_REGISTRY, *, verify_source: bool = True):
        self.path = Path(path)
        raw = self.path.read_bytes()
        self.sha256 = hashlib.sha256(raw).hexdigest()
        self.document = json.loads(raw)
        self.version = self.document["registry_version"]
        if self.version != SCHEMA_VERSION or self.document["protocol_version"] != PROTOCOL_VERSION:
            raise ValueError("DEEP-R02: registry version mismatch")
        self.rule_ids = {r["rule_id"] for r in self.document["rules"]}
        if len(self.rule_ids) != len(self.document["rules"]) or any(r["rule_version"] != self.version for r in self.document["rules"]):
            raise ValueError("DEEP-R02: duplicate or mismatched rule")
        self.source_receipts = []
        for source in self.document["sources"]:
            receipt = {"source_id":source["source_id"], "status":source["status"]}
            if source["status"] != "MISSING" and verify_source:
                actual = hashlib.sha256((REPO_ROOT/source["local_path"]).read_bytes()).hexdigest()
                if actual != source["sha256"]: raise ValueError("DEEP-R03: guideline source hash mismatch")
                receipt["sha256"] = actual
            elif source["status"] != "MISSING": receipt["status"] = "NOT_VERIFIED_IN_THIS_LOAD"
            self.source_receipts.append(receipt)

    def model_rules(self):
        return {"rule_version":self.version, "role":self.document["role"],
                "clinical_rules":self.document["rules"], "consensus_source":"MISSING",
                "instructions":"Clinical reference only. No exact-signal admission gate. Unclassified source-backed opportunities remain eligible for semantic review."}


class StageSkills:
    def __init__(self, registry: RuleRegistry, root: Path | None = None):
        self.registry, self.root = registry, Path(root or registry.skills_root)

    def load(self, stage):
        if stage not in STAGES: raise ValueError("DEEP-S01: unknown mandatory stage")
        path = self.root/stage/"SKILL.md"
        expected_version = self.registry.version
        override = getattr(self.registry, "skill_overrides", None)
        if override is not None and self.root == self.registry.skills_root:
            variant = override / stage / "SKILL.md"
            if variant.is_file():
                path = variant
            else:
                expected_version = NORMALIZATION_SCHEMA
        text = path.read_text(encoding="utf-8")
        parts = text.split("---",2)
        if len(parts)!=3 or parts[0].strip(): raise ValueError("DEEP-S01: Skill frontmatter missing")
        fields = dict(line.split(":",1) for line in parts[1].strip().splitlines() if ":" in line)
        fields = {k.strip():v.strip() for k,v in fields.items()}
        prefix = "1.2." if self.registry.normalization else "1.1."
        if not fields.get("version", "").startswith(prefix) or fields.get("rule_registry_version") != expected_version:
            raise ValueError("DEEP-S02: Skill/Registry contract mismatch")
        prompt = parts[2].strip()
        if self.registry.normalization and stage == "domain-projection":
            normalization_prompt = self.registry.model_prompt()
            if normalization_prompt:
                prompt += "\n\n" + normalization_prompt
        return prompt, {"stage":stage,"skill_version":fields["version"],
            "skill_sha256":hashlib.sha256(text.encode()).hexdigest(), "skill_path":str(path),
            "catalog_present":True, "local_content_read":True, "loaded":False,
            "injected":False, "request_after_load":False, "observed_use":"NOT_OBSERVED",
            "registry_version":self.registry.version, "registry_sha256":self.registry.sha256,
            "prompt_sha256":hashlib.sha256(prompt.encode()).hexdigest()}
