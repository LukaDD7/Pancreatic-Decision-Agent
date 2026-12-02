from __future__ import annotations

from typing import TypeVar

from pydantic import BaseModel

from pancreatic_agent.contracts.pdac_v21.common import (
    ActorType,
    ArtifactRef,
    DataOrigin,
    InputBinding,
    Producer,
)
from pancreatic_agent.sequential.contracts import canonical_sha256, seal

T = TypeVar("T", bound=BaseModel)
ZERO_HASH = "0" * 64


def producer(actor_type=ActorType.PROGRAM, actor_id="synthetic-program"):
    return Producer(actor_type=actor_type, actor_id=actor_id, run_id="RUN-SYNTH", code_commit="development",
                    model=None, prompt_sha256=None, config_sha256=ZERO_HASH)


def artifact(artifact_id="ART-SYNTH", value=None, **overrides):
    fields = {"artifact_id": artifact_id, "revision_id": "rev-1",
                  "sha256": canonical_sha256(value if value is not None else artifact_id),
                  "hash_domain": "CANONICAL_JSON_SHA256", "media_type": "application/json"}
    fields.update(overrides)
    return ArtifactRef(**fields)


def make_object(model_cls: type[T], object_id="OBJ-SYNTH", **fields) -> T:
    base = {"object_id": object_id, "revision_id": "rev-1", "parent_revision_id": None,
                "created_at": "2026-11-29T00:00:00Z", "producer": producer(), "input_bindings": ()}
    if "data_origin" in model_cls.model_fields:
        base["data_origin"] = DataOrigin.SYNTHETIC
    base.update(fields)
    return seal(model_cls(**base))


def reseal(obj, **changes):
    return seal(obj.model_copy(update={**changes, "content_sha256": None}))


def ref_for(model) -> ArtifactRef:
    return artifact(model.object_id + "@" + model.revision_id,
                    model.model_dump(mode="json"), revision_id=model.revision_id,
                    sha256=model.content_sha256)


def binding(role="input", target="INPUT-SYNTH"):
    return InputBinding(role=role, artifact_id=target, revision_id="rev-1", sha256=ZERO_HASH)
