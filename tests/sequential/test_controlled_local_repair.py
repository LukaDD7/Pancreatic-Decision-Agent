from __future__ import annotations

import hashlib

import pytest

from pancreatic_agent.sequential.development import DevelopmentReplayError
from pancreatic_agent.sequential.local_quote_repair import (
    execute_supported_quote_repair,
)
from scripts.cohort_construction.p2_checkpoint_harness.run_controlled_quote_repair import (
    execute,
)
from scripts.cohort_construction.p2_checkpoint_harness.run_development_critic_suite import (
    load_source_checkpoints,
)
from tests.sequential.test_ablation_live_chain import case
from tests.sequential.test_critic_live_chain import CriticProvider, source
from tests.sequential.test_development import SyntheticTransitionProvider
from tests.sequential.test_feedback_repair import (
    VERIFIER,
    make_claim,
    make_verification,
)


class ControlledProvider(CriticProvider):
    def __init__(self, *, no_claims=False, bad_quote_repair=False):
        super().__init__(literal_quote_claim=True, no_claims=no_claims)
        self.downstream = SyntheticTransitionProvider(reported_usage=True,
                                                     mutate_quote_repair=bad_quote_repair)

    async def send_once(self, request):
        if request.output_contract in {'PDAC21_MEMORY_QUOTE_REPAIR_V2', 'PDAC21_DECISION_CANDIDATE_V1'}:
            return await self.downstream.send_once(request)
        return await super().send_once(request)


def setup(tmp_path):
    source(tmp_path)
    harness, episode, transition, preflight = case()
    checkpoints, _ = load_source_checkpoints(harness, transition, tmp_path / 'source')
    return harness, episode, transition, checkpoints, preflight


def test_eh_r_001_controlled_source_critic_independent_verification_repair_and_decision_complete(tmp_path):
    args = setup(tmp_path)
    source_root = tmp_path / 'source'
    hashes = {str(path.relative_to(source_root)): hashlib.sha256(path.read_bytes()).hexdigest()
              for path in source_root.rglob('*') if path.is_file()}
    provider = ControlledProvider()
    result = execute(*args, source_root, tmp_path / 'repair', provider=provider,
                     model='synthetic', run_prefix='CONTROLLED-REPAIR')
    assert result['status'] == 'COMPLETED' and result['controlled_injection']
    assert result['natural_model_defect'] is False
    assert result['repair']['status'] == 'TECHNICAL_ONLY'
    assert result['repair']['defect_corrected'] is True
    assert result['repair']['acceptable_plan_preserved'] is None
    assert result['repair']['clinical_success_claim_permitted'] is False
    assert result['repair']['downstream_decision_completeness'] == 'PASS'
    assert len(provider.requests) == len(provider.downstream.requests) == 2
    assert result['source_checks'][0]['status'] == 'SUPPORTED'
    assert result['pending_independent_semantic_or_clinical_count'] == 0
    assert (tmp_path / 'repair' / 'pending_independent_verification.json').exists()
    assert all(hashlib.sha256((source_root / name).read_bytes()).hexdigest() == value
               for name, value in hashes.items())


def test_eh_r_001_missing_supported_critic_claim_stops_before_repair_or_decision(tmp_path):
    args = setup(tmp_path)
    provider = ControlledProvider(no_claims=True)
    with pytest.raises(ValueError, match='REAL_CRITIC_DID_NOT_PRODUCE_A_SUPPORTED'):
        execute(*args, tmp_path / 'source', tmp_path / 'repair', provider=provider,
                model='synthetic', run_prefix='CONTROLLED-NO-CLAIM')
    assert not provider.downstream.requests
    assert (tmp_path / 'repair' / 'failure_receipt.json').exists()


def test_eh_r_001_quote_repair_model_cannot_change_clinical_object_fields(tmp_path):
    args = setup(tmp_path)
    provider = ControlledProvider(bad_quote_repair=True)
    with pytest.raises(DevelopmentReplayError, match='QUOTE_REPAIR_INVALID_ITEM_CONTRACT'):
        execute(*args, tmp_path / 'source', tmp_path / 'repair', provider=provider,
                model='synthetic', run_prefix='CONTROLLED-REPAIR-FAULT')
    assert len(provider.downstream.requests) == 1


def test_eh_r_001_refuted_claim_cannot_trigger_any_model_call():
    from pancreatic_agent.sequential.critic import CriticVerificationError
    claim = make_claim(defect='QUOTE_NOT_VERBATIM', path='/evidence/0/exact_quote')
    record = make_verification(claim, status='REFUTED')
    with pytest.raises(CriticVerificationError, match='ONLY_SUPPORTED'):
        execute_supported_quote_repair(None, None, claim, record, verifier_ref=VERIFIER)


def test_eh_r_001_cross_patient_claim_stops_before_any_source_or_model_access():
    from types import SimpleNamespace

    from tests.sequential.test_memory_decision import initial_state
    _, _, _, _, original, _ = initial_state()
    claim = make_claim(defect='QUOTE_NOT_VERBATIM', path='/evidence/0/exact_quote')
    record = make_verification(claim)
    runner = SimpleNamespace(settings=SimpleNamespace(patient_id='ANOTHER-PATIENT', episode_id=original.episode_id))
    with pytest.raises(ValueError, match='LOCAL_REPAIR_PATIENT_OR_EPISODE_BINDING_MISMATCH'):
        execute_supported_quote_repair(runner, original, claim, record, verifier_ref=VERIFIER)
