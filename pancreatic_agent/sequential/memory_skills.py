from __future__ import annotations

from typing import Literal

from pydantic import Field, ValidationError, model_validator

from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef, ContractModel

from .contracts import canonical_sha256, parse_json_bytes

HISTORY_TOOL_NAME = 'retrieve_historical_evidence'
SKILL_TOOL_NAME = 'load_memory_skill'
SKILL_POLICY = 'PDAC21-memory-skill-selection-v1'


class SkillProcedure(ContractModel):
    applicable_component: Literal['MEMORY']
    checkpoint_scope: Literal['ANY_CHECKPOINT', 'PREVIOUS_MEMORY_AVAILABLE']
    trigger: str = Field(min_length=12, max_length=350)
    procedure: tuple[str, ...] = Field(min_length=1, max_length=5)
    allowed_tools: tuple[Literal['retrieve_historical_evidence']]
    exit_and_uncertainty_conditions: str = Field(min_length=12, max_length=500)
    expected_behavior: str = Field(min_length=12, max_length=400)


class MemorySkill(SkillProcedure):
    skill_id: str = Field(pattern=r'^memory-[a-z][a-z-]{2,47}$')
    version: int = Field(ge=1)
    learning_unit_ref: ArtifactRef
    verified_feedback_refs: tuple[ArtifactRef, ...] = Field(min_length=1)
    generation_ref: ArtifactRef

    def catalog_entry(self):
        return self.model_dump(mode='json', include={
            'skill_id', 'version', 'applicable_component', 'checkpoint_scope', 'trigger',
        })

    def loadable_content(self):
        # Provenance is available to the audit, outside the patient agent wire.
        return self.model_dump(mode='json', exclude={
            'learning_unit_ref', 'verified_feedback_refs', 'generation_ref',
        })


class SkillBank(ContractModel):
    skills: tuple[MemorySkill, ...] = ()

    @model_validator(mode='after')
    def unique_active_skill_ids(self):
        if len({skill.skill_id for skill in self.skills}) != len(self.skills):
            raise ValueError('DUPLICATE_ACTIVE_SKILL_ID')
        return self

    def with_skill(self, skill: MemorySkill):
        previous = next((item for item in self.skills if item.skill_id == skill.skill_id), None)
        if skill.version != (previous.version + 1 if previous else 1):
            raise ValueError('SKILL_VERSION_MUST_ADVANCE_FROM_ACTIVE_PARENT')
        return SkillBank(skills=tuple(sorted(
            (*[item for item in self.skills if item.skill_id != skill.skill_id], skill), key=lambda item: item.skill_id)))

    def discover(self, component: str, *, has_previous_memory: bool):
        return tuple(skill for skill in self.skills if skill.applicable_component == component and (
            has_previous_memory or skill.checkpoint_scope == 'ANY_CHECKPOINT'))


class SkillSelection(ContractModel):
    skill_id: str = Field(pattern=r'^memory-[a-z][a-z-]{2,47}$')
    version: int = Field(ge=1)
    reason: str = Field(min_length=8, max_length=400, description='Why this procedure applies to the present task.')


SKILL_TOOL = {'type': 'function', 'function': {
    'name': SKILL_TOOL_NAME,
    'description': 'Optionally load one listed Memory skill when its trigger fits. Only catalogued versions are available.',
    'parameters': SkillSelection.model_json_schema(),
}}


def load_selected_skill(raw_arguments: str, available: tuple[MemorySkill, ...]):
    try:
        selection = SkillSelection.model_validate(parse_json_bytes(raw_arguments.encode('utf-8'), max_bytes=4096))
        if not selection.reason.strip():
            raise ValueError('EMPTY_SELECTION_REASON')
    except (ValueError, UnicodeError, ValidationError):
        return {'status': 'INVALID_ARGUMENTS'}, None
    skill = next((item for item in available if (item.skill_id, item.version) == (selection.skill_id, selection.version)), None)
    if skill is None:
        return {'status': 'NOT_AVAILABLE'}, None
    ref = {'skill_id': skill.skill_id, 'version': skill.version, 'sha256': canonical_sha256(skill.model_dump(mode='json'))}
    return {'status': 'LOADED', 'skill': skill.loadable_content()}, ref
