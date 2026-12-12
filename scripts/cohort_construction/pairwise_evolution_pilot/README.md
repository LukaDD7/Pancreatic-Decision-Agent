# PDAC Pairwise Evolution Pilot v0.1

Pilot code on `pdac/pairwise-evolution-pilot-v01`, based on `545f974f001926b94e1a35023d87b4ec803b418c`. The pilot uses the archived v2 Natural Decision task and existing Boyu routes. It stops after one candidate per evolving group.

## Run against the frozen delivery

Use the project's Python 3.11 environment and existing Boyu settings. Keep the named archive and the matching original execution directory readable. The existing prompt archive and route receipts can be read through local symlinks in this worktree's ignored `private/` directory.

```bash
source_private=/absolute/path/to/original-worktree/private
pilot_output=private/pairwise-evolution-pilot-v01

mkdir -p private
ln -s "$source_private/pdac-r1b-pi-focused-review.zip" private/pdac-r1b-pi-focused-review.zip
ln -s "$source_private/natural_decision_probe" private/natural_decision_probe

python -m scripts.cohort_construction.pairwise_evolution_pilot \
  --snapshot "$source_private/pdac-episode-harness-discussion-20261212-234130-545f974.zip" \
  --original-root "$source_private/episode-harness-autonomous-20261212" \
  --audit "$pilot_output/audit-review.json" \
  --output "$pilot_output" --workers 10
```

Use the existing environment or the worktree-local ignored `.env.local` for the established provider settings. `audit-review.json` is the source-coordinate adjudication record under the private pilot output. Each configured patient maps frozen CP labels to a status, a basis, and any original source spans. A span entry contains the source handle, Unicode start and end offsets, and optionally the CP that first supplied the span. The loader rechecks matrix membership, snapshot bytes, the formal consumer, publication receipts and the audit coordinates. It dispatches the continuous original input prefix before the first failed CP. Use `--audit-only` to perform these steps and freeze the plan without sending model requests. To recover an interrupted run, reuse the same command, run directory, inputs and prompt versions. The existing transport checks request and response fingerprints and retains the original attempts.

The live smoke runs both v2 models through the complete admissible SCALE-09 prefix, then exercises Pointwise, Longitudinal and Verifier dispatch. The fictional regression suite exercises evidence binding, reference rejection, order reversal, the update/holdout boundary and two independent system-message slots. The smoke observations are part of the fixed Evolution cohort. This design avoids consuming a second Evolver candidate or a held-out case for a smoke test.

## Interfaces and timing

- The baseline and Generation 0 go through `natural_decision_probe.runner.run_trajectory`. The evolving solver passes the sealed base prompt and a separate Decision Skill message through the same pre-existing request builder, v2 parser, Boyu transport and receipt verifier. The two experiment replicas start separate Episode sessions.
- The Comparator and final models receive current evidence rebuilt from the authoritative Visibility projection, with the Solver's existing source handles. Pointwise and Longitudinal share the same current evidence and current decisions. Only Longitudinal receives past candidate decisions and evidence change locations. At the first CP their packets are identical.
- References bind to one position in a source version, within both the cited CP and endpoint permissions. Invalid and ambiguous claims are recorded locally. Two separately dispatched Verifier calls receive the same local claim with A/B reversed, alongside the same clinical history. Only local claims with positive binding, accepted direction and an orientation-consistent result enter learning. The overall Comparator preference is descriptive.
- The Evolver prompt and route are shared and each updated group gets one logical proposal. Wording outside the designated Decision Skill addition comes from the same sealed base. The Evolver has Evolution artifacts only, and the held-out Solver receives the resulting general instructions only.
- The fixed final evaluation route is GLM 5.3, a different family from the Kimi Comparator. If every third-family evaluation fails to produce a valid response, separate DeepSeek and Kimi sessions cross-evaluate the same pairs. The program records disagreements and uses an indeterminate primary outcome when the two families disagree.
- The analysis compares audited feedback by case/endpoint. The alignment uses a counterfactual review of whether the difference could be recovered from the current outputs. The held-out behavior analysis runs after the blind evaluation. Completed comparison denominators include ties and indeterminate results. Planned opportunities, missing comparisons and excluded CPs have separate counts.

## Local receipts and discussion archive

The private pilot directory contains the sealed plan and effective prompts under `freeze/`, input adjudications under `audit/`, and exact request/response receipts under the corresponding run stage. `comparisons/`, `verification/`, `strategies/`, `heldout/`, `evaluation/`, `alignment/` and `behavior/` contain the individual artifacts. The de-identified archive uses an allowlist of generic prompts, code, tables, Skill versions and the study report. It omits original records, actual requests and responses, original clinical quotes and provider secrets.

```bash
python -m pytest -q scripts/cohort_construction/pairwise_evolution_pilot/test_pilot.py \
  scripts/cohort_construction/natural_decision_probe/test_probe.py

python -m scripts.cohort_construction.pairwise_evolution_pilot.reporting --output "$pilot_output"
python -m scripts.cohort_construction.pairwise_evolution_pilot.reporting --output "$pilot_output" --package
```

Build the package after reviewing the generated strategies and report for patient-specific details. The archive manifest binds every entry to a SHA-256.
