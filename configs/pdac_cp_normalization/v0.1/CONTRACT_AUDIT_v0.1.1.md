# PDAC CP Normalization v0.1.1 — Contract Audit and Freeze

- Date: 2026-12-04
- Base: `2f089a504c0dea16bb78df95aeb72d433d6a35d4`
- Branch: `pdac/cp-normalization-assets-v0.1.1-kimi`
- Source archive: `PDAC_CP_Normalization_v0.1.zip`

## Outcome

v0.1.1 is a contract-audited provisional research package. It preserves D1-D6, DQ01-DQ14, PH01-PH10/PH99, all question definitions, the source crosswalk and the separate research-scope profile. No taxonomy redesign, new registry, Agent, graph subsystem, real model call or v1.1 runtime change was introduced.

This is a technical contract freeze for review, not clinical validation, final CP truth adjudication or permission to merge.

## Actual task and responsibility map

The normalization Agent receives a synthetic or runtime-supplied candidate summary and opaque candidate/evidence handles. It judges the represented clinical question, candidate role, phase, pathway relevance, uncertainty and whether distinct questions require unitization. It does not decide clinical correctness, Action Space, Episode membership, Transition, final KEEP_CP or stable child identity.

The deterministic package adapter validates controlled fields and supplied references, derives domains, resolves research-scope roles and materializes stable split-child handles. Runtime integration remains responsible for persistence, permissions, source chronology and environment/source ledgers. Independent clinical reviewers remain responsible for unresolved semantic truth and final CP adjudication.

- Keep: original domains, questions, phases, source IDs, crosswalk, examples and six scope roles.
- Derive: parent domain, scope role and child identity.
- Hide from the model: child ID allocation, persistence and ledger mechanics.
- Merge: the three pseudo-role defaults into `CONTEXT_ONLY` plus structured rules.
- Remove: no clinical category, source or environment event class was removed.

## Findings and minimal changes

### CPNA-001 — Non-enumerated conditional scope roles

Evidence: v0.1 declared six roles but used `CONTEXT_ONLY_PENDING_PROTOCOL`, `CONTEXT_ONLY_UNLESS_LINKED_TO_DQ09` and `CONTEXT_ONLY_UNLESS_SURGICAL_READINESS_DECISION` in both the registry defaults and scope profile.

Root cause: contract defect; conditional prose had been serialized as role values. A consumer enforcing the six-value enum would reject these defaults or invent parallel semantics.

Change: all three defaults are now `CONTEXT_ONLY`. `conditional_rules` explicitly match question ID, candidate role and runtime-supplied related question IDs. `primary_candidate_guard` also evaluates pathway relevance. DQ06 identifies the required versioned study-protocol amendment as change control rather than a pseudo-role.

Acceptance: all registry/profile defaults and rule outputs belong to the six-role enum; DQ03 copy-forward, DQ06, DQ07, DQ08 and DQ11 boundary tests pass. Clinical importance does not override these rules.

### CPNA-002 — Split enum was not executable

Evidence: v0.1 allowed `SPLIT_INTO_MULTIPLE_CANDIDATES` but supplied no component structure or component-level evidence binding. The examples already required DQ07+DQ12 and DQ07+DQ10, so atomic upstream Discovery could not be assumed.

Root cause: model-facing/runtime responsibility gap, not a demonstrated model reasoning failure.

Change: `split_proposal.components` now contains 2-4 standard question IDs with separate evidence handles. The parent primary+secondary set and evidence union must exactly match the components. The model supplies no child IDs. The reference adapter deterministically derives distinct child handles from parent handle, position, question ID and sorted evidence handles.

Acceptance: DQ07+DQ12 and DQ07+DQ10 produce two children with the correct separate references and stable repeated identities. Missing split shape, unsupplied references and mismatched unions are rejected.

### CPNA-003 — Instance-dependent output constraints were absent

Evidence: v0.1 allowed OTHER without metadata, UNCLASSIFIABLE without `uncertainty_code`, primary duplication in secondary IDs and arbitrary evidence strings.

Root cause: incomplete Schema plus missing deterministic request-context validation.

Change: JSON Schema 2020-12 now enforces OTHER/UNCLASSIFIABLE conditional requirements and split shape. The deterministic validator enforces primary/secondary distinctness and membership in the supplied opaque evidence-handle set. These two instance-dependent checks are not falsely claimed to be portable standalone-Schema features.

Acceptance: positive and negative OTHER/UNCLASSIFIABLE controls, invalid/duplicate secondary IDs, raw paths and unknown parent/component references all behave as specified.

### CPNA-004 — Environment retention needed an operational boundary

Evidence: v0.1 documentation said context events were retained but did not sharply distinguish source-ledger audit retention, environment representation and current-study projection.

Root cause: documentation ambiguity; no runtime deletion was observed or modified in this asset-only task.

Change: README now defines the PDAC curative-intent management environment, distinguishes pathway irrelevance from permission to delete, and requires excluded events to retain source handles and exclusion/projection reasons. NAT delivery, dose/cycle changes, toxicity, restaging and complications remain environment records. Scope projection returns roles, not deletion.

Acceptance: context-only projection preserves event count, order, handles and input objects. No Transition, comparable CP or Action Space cardinality gate exists. Missing subsequent documentation remains UNCLASSIFIABLE/censor-unknown, not inferred DQ12.

### CPNA-005 — Registry projections and examples lacked executable verification

Evidence: v0.1 supplied JSON and JSONL plus prose examples, but no deterministic projection check or complete machine-valid outputs.

Root cause: missing contract-asset validation harness.

Change: JSON remains canonical; JSONL is a sorted-key compact deterministic projection. All 12 examples now include supplied handles and complete outputs, including new DQ07+DQ10 and OTHER examples. The 12 original validation cases are retained as T01-T12 and T13-T22 index the added contract controls. The repository guard rejects every tracked `.jsonl` suffix, so the three JSONL assets are kept in the deterministic ZIP rather than as separate tracked paths. The validator transparently reads either the extracted files or the ZIP; no content or validation case was removed.

Acceptance: D1-D6, DQ01-DQ14, PH01-PH10/PH99, all source links, JSONL bytes, source hashes, manifest counts and every example validate. `source_registry.json` and `source_crosswalk.txt` are byte-identical to v0.1.

## Required test mapping

1. DQ07+DQ12 split: `test_dq07_dq12_split_has_separate_evidence_and_scope_roles`.
2. DQ07+DQ10 split: `test_dq07_dq10_split_has_separate_evidence_and_scope_roles`.
3. DQ08 vs DQ09: `test_dq08_restaging_is_not_dq09_even_when_related`.
4. DQ03 copy-forward: `test_dq03_copy_forward_does_not_become_primary`.
5. OTHER vs UNCLASSIFIABLE: `test_other_and_unclassifiable_remain_distinct` plus required-field negative controls.
6. Scope resolution with candidate role: `test_scope_resolution_uses_candidate_role_and_pathway_relevance`.
7. Context-only retention: `test_context_only_events_are_retained_in_environment_projection`.
8. No Transition required: `test_no_transition_or_comparable_cp_is_required`.
9. One acceptable action: `test_one_acceptable_action_does_not_invalidate_candidate`.
10. No inferred termination: `test_missing_subsequent_documentation_does_not_infer_termination`.

Dedicated result: 23 tests passed. Asset validator result: PASS for 6 domains, 14 questions, 11 phases, 8 sources, 6 scope roles, 12 examples and 22 indexed validation cases. See `validation_receipt.json` for final commands and results.

## Source and privacy audit

The restricted NCCN PDF was not accessed, mined or included. Only the existing public abstract-level NCCN reference remains. Source registry SHA-256: `662c1bd0cf8f4731f8c84bc4423b4bb671709ce3927d29704d18e20dc3d00bf7`. Crosswalk SHA-256: `8c8d2c63b6dc4c68f7d0a714966ef99e77d3c93df37ab363fc530225dc4f66d7`.

Examples are synthetic and use opaque handles. No patient IDs, raw notes, local source paths, API keys or runtime internals are included. The updated DOCX removes obsolete pseudo-roles and the `PH99_UNKNOWN` inconsistency.

## Unresolved semantic questions / residual limits

- The current-study Scope Profile remains `PROVISIONAL_REQUIRES_PI_CONFIRMATION`; DQ06 cannot change without an actual versioned protocol amendment.
- Split proposals intentionally accept standard DQ IDs only. A proposed component requiring OTHER/UNCLASSIFIABLE remains UNCERTAIN for targeted review; no taxonomy inference is made.
- The stable-child algorithm is a deterministic package reference. Production persistence, retry deduplication and collision monitoring must be verified by the eventual runtime consumer; this branch does not claim that integration.
- Source-ledger exclusion reasons are specified but no production ledger was modified or end-to-end tested.
- No real-patient pilot, clinician semantic review or stochastic model comparison was performed. Technical validation does not measure clinical classification performance.
- Detailed NCCN page/footnote crosswalking remains blocked unless separate written AI-use permission is obtained.

## Exact changed-file list

All paths are relative to repository root; every committed change is inside the authorized asset/test/report scope.

- `configs/pdac_cp_normalization/v0.1/CP_Normalization_Reference_Form_v0.1.1.docx`
- `configs/pdac_cp_normalization/v0.1/CONTRACT_AUDIT_v0.1.1.md`
- `configs/pdac_cp_normalization/v0.1/KIMI_CODEX_HANDOFF.txt`
- `configs/pdac_cp_normalization/v0.1/PDAC_CP_Normalization_v0.1.1.zip`
- `configs/pdac_cp_normalization/v0.1/README.txt`
- `configs/pdac_cp_normalization/v0.1/clinical_phase_registry.json`
- `configs/pdac_cp_normalization/v0.1/cp_normalization_output.schema.json`
- `configs/pdac_cp_normalization/v0.1/cp_normalization_prompt.txt`
- `configs/pdac_cp_normalization/v0.1/decision_question_registry.json`
- `configs/pdac_cp_normalization/v0.1/manifest.json`
- `configs/pdac_cp_normalization/v0.1/research_scope_profile_pdac_curative_resection_v0.1.1.json`
- `configs/pdac_cp_normalization/v0.1/source_crosswalk.txt`
- `configs/pdac_cp_normalization/v0.1/source_registry.json`
- `configs/pdac_cp_normalization/v0.1/validate_contract_assets.py`
- `configs/pdac_cp_normalization/v0.1/validation_receipt.json`
- `tests/test_pdac_cp_normalization_contract_assets.py`

No file under `pancreatic_agent/`, Gateway, Persistence or existing v1.1 runtime was changed.
