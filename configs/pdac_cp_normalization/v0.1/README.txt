PDAC CP NORMALIZATION REFERENCE v0.1.1
Status: contract-audited provisional research vocabulary; not a clinical
guideline, validated ontology, Action Space rubric, or RSI protocol.

PURPOSE
Normalize candidate events/opportunities in a PDAC curative-intent
management environment. Candidate normalization does not confirm an
independent CP and does not assess clinical correctness.

VERSION AND CANONICAL ASSETS
v0.1.1 preserves D1-D6, DQ01-DQ14, PH01-PH10 and PH99 from v0.1.
decision_question_registry.json is canonical. Its JSONL projection is
generated with UTF-8, sorted keys, compact separators and one trailing
newline per question. The repository safety guard rejects every tracked
*.jsonl path, regardless of content. To preserve both that guard and the
complete deliverable, decision_question_registry.jsonl, examples.jsonl
and validation_cases.jsonl are distributed in the deterministic ZIP;
validate_contract_assets.py reads them from the ZIP when standalone
files are absent. Extracting the ZIP yields the ordinary 17-file package.
Run validate_contract_assets.py to verify the projection and examples.
The research scope profile is versioned separately as v0.1.1.

FILES
- decision_question_registry.json / .jsonl: six domains and 14 questions.
- clinical_phase_registry.json: phase vocabulary.
- cp_normalization_output.schema.json: concise model-facing contract.
- cp_normalization_prompt.txt: semantic instructions.
- research_scope_profile_pdac_curative_resection_v0.1.1.json: scope rules.
- examples.jsonl: synthetic inputs, supplied handles and complete outputs.
- validation_cases.jsonl: executable boundary-test index.
- validate_contract_assets.py: deterministic asset/instance validator and
  reference scope/split adapters.
- source_registry.json and source_crosswalk.txt: preserved source basis.
- CP_Normalization_Reference_Form_v0.1.1.docx: human review form.
- manifest.json: package counts and version.

AGENT / RUNTIME RESPONSIBILITIES
Agent: interpret the supplied candidate, choose candidate_role, phase,
one primary question, optional distinct secondary questions, pathway
relevance, evidence handles and concise rationale. Agent may propose a
split but does not allocate child identities or final CP status.
Runtime: supply opaque handles, validate references and registry IDs,
derive parent domain, allocate stable child identities, preserve source
provenance and apply the separate research-scope projection.
Independent reviewer: unresolved clinical semantic truth and final CP
adjudication under the research protocol.

UNITIZATION INVARIANT
Upstream Discovery does not guarantee atomic decision events; one note
may contain treatment context and a separate surgical-pathway decision.
SPLIT_INTO_MULTIPLE_CANDIDATES therefore requires split_proposal with
2-4 components. Each component contains only a standard
primary_question_id and its own non-empty evidence_refs. Component
question IDs must exactly represent the parent primary plus secondary
IDs; their evidence union must equal parent evidence_refs. A shared
source handle may support multiple components when semantically valid.
Runtime materializes distinct stable child handles from parent handle,
component position, question ID and sorted evidence handles. Model
output must not contain child IDs. A split component without a standard
question or distinct evidence remains UNCERTAIN for targeted review.
No separate Agent or graph subsystem is introduced.

SCOPE ROLE RESOLUTION
Only six roles are legal: PRIMARY_DECISION_CANDIDATE,
PATHWAY_ENABLING_REVIEW, CONTEXT_ONLY, OUTCOME_OR_EPISODE_BOUNDARY,
OUTCOME_ONLY and REVIEW_REQUIRED. Conditional prose is not a role.
The resolver evaluates primary_question_id, candidate_role,
pathway_relevance and runtime-supplied related_question_ids.
- DQ03 copy-forward remains CONTEXT_ONLY.
- DQ07 treatment/toxicity remains CONTEXT_ONLY, including when linked to
  a separate DQ12 termination/reactivation or DQ10 surgery deferral.
- DQ08 restaging remains CONTEXT_ONLY; explicit exploration is DQ09.
- DQ11 remains CONTEXT_ONLY; separate readiness/timing decisions are
  represented independently as DQ09 or DQ10.
- DQ06 remains CONTEXT_ONLY unless a versioned study-protocol amendment
  and corresponding new profile explicitly change the rule.
- A default primary role requires POTENTIAL_DECISION_OPPORTUNITY and
  direct/enabling pathway relevance; otherwise REVIEW_REQUIRED.
Clinical importance alone never upgrades an event to primary.

ENVIRONMENT VERSUS CURRENT-STUDY SCOPE
The environment includes the PDAC curative-intent management course:
diagnosis, staging, baseline resectability and fitness, initial strategy,
NAT delivery, dose/cycle changes, toxicity and supportive management,
restaging, complications, surgical assessment, operative events and
outcomes. UNRELATED_TO_CURATIVE_PATHWAY describes pathway relevance; it
does not by itself authorize deletion or prove irrelevance to the broader
management environment. Events outside that environment remain
auditable in the source ledger with their original source handles and an
exclusion/projection reason; they are not rewritten into clinical facts.
All normalized environment candidates remain in the environment ledger.
Current-study filtering is a versioned role projection, not deletion.
NAT delivery, dose/cycle modification, toxicity, restaging and
complications must remain represented even when CONTEXT_ONLY.

VALIDATION BOUNDARY
JSON Schema validates structure, controlled values, OTHER metadata,
UNCLASSIFIABLE uncertainty and split shape. The deterministic validator
additionally checks instance-dependent constraints that standard JSON
Schema 2020-12 cannot express without request-specific schema generation:
secondary IDs must not repeat primary; every parent/component evidence
reference must belong to the supplied opaque-handle set; handles cannot
contain paths, whitespace or raw free text; split question and evidence
unions must be exact. No raw evidence text or local paths are accepted as
evidence handles.

RETENTION / NON-GATES
No Transition, comparable prior/subsequent CP, Episode membership,
Action Space cardinality or multiple acceptable actions is required.
One acceptable action does not invalidate a candidate. Missing later
documentation does not infer curative-intent termination; use
censor/unknown rather than DQ12 without an explicit decision.

NCCN LICENSE NOTE
The restricted NCCN PDF pages were not used or mined. The crosswalk uses
only the permitted public abstract-level reference. Detailed NCCN
page/footnote crosswalking requires separate written permission
explicitly allowing AI-assisted processing. The source registry and
crosswalk restrictions are preserved unchanged from v0.1.

BEFORE FORMAL RESEARCH
Confirm applicable source permissions, localize Chinese terms, pilot on
a high-recall sample, inspect OTHER/UNCLASSIFIABLE, compare independent
Agent sessions and clinician review, and freeze the taxonomy/profile
versions before locked validation.
