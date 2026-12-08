"""Read the exact strategy selected by a completed development transfer run."""

import json

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef
from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256
from pancreatic_agent.sequential.memory_skills import SkillBank
from pancreatic_agent.sequential.persistence import ArtifactRepository
from pancreatic_agent.sequential.technical_rsi import StrategyVersion, strategy_version


CONDITIONS = {"S_single", "S_long"}
SELECTION_ID = "MATERIALIZED-STRATEGY-SELECTION"


def read_strategy(archive, ref):
    body = json.loads(archive.read(ref))
    return StrategyVersion(body["content"], ref, SkillBank.model_validate_json(canonical_json(body["skill_bank"])))


def retain_strategy(runner, strategy):
    stored = strategy_version(runner, strategy.content, strategy.ref.revision_id, skill_bank=strategy.skill_bank)
    if stored.ref != strategy.ref:
        raise ValueError("STRATEGY_ARTIFACT_CHANGED_IN_RUNTIME")
    return stored.ref


def active_strategy(path):
    result = json.loads((path / "acceptance.json").read_text(encoding="utf-8"))
    preflight = json.loads((path / "preflight.json").read_text(encoding="utf-8"))
    archive = ArtifactRepository(path / "artifacts")
    selection = ArtifactRef(artifact_id=SELECTION_ID, revision_id="1", sha256=canonical_sha256(result),
                            hash_domain="CANONICAL_JSON_SHA256", media_type="application/json")
    archive.read(selection)
    cases = result["cases"]
    accepted = all(row["paired"]["decision"] == "ACCEPT" for row in cases.values())
    condition = preflight["condition"]
    status = "ACCEPTED_TECHNICAL" if accepted else "REJECTED"
    chosen = preflight["candidate" if accepted else "parent"]
    if (not cases or cases.keys() != preflight["targets"].keys() or condition not in CONDITIONS
            or result.get("preflight_sha256") != canonical_sha256(preflight)
            or result["status"] != status or result["active"] != chosen):
        raise ValueError("STRATEGY_SELECTION_MISMATCH")
    return condition, read_strategy(archive, ArtifactRef.model_validate(chosen))
