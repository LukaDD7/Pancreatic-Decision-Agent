"""Project locked development responses into the existing clinical reference contracts."""

from collections import defaultdict
import re

from pancreatic_agent.contracts.pdac_v21.common import ActorType, ArtifactRef, DataOrigin, Producer
from pancreatic_agent.contracts.pdac_v21.memory_decision import BeliefDimension, DecisionMode
from pancreatic_agent.contracts.pdac_v21.review import (
    AnswerStatus,
    AnswerValue,
    ClinicalCRF,
    QuestionnaireResponse,
    RepeatedItemInstance,
)
from pancreatic_agent.sequential.contracts import canonical_sha256, seal
from pancreatic_agent.sequential.reference import (
    belief_consensus,
    categorical_consensus,
    mode_consensus,
    q4_majority,
    uncertainty_consensus,
)

from .study_forms import B, MODES, reference_questions
from .study_review import validate_response

PHASES = {"reference": "PHASE_1_INDEPENDENT", "confirmation": "PHASE_1_CONFIRMATION",
          "uncertainty": "PHASE_1_CONFIRMATION", "plans": "PHASE_2_ANONYMOUS_PLANS"}


def _ref(identity, revision, digest):
    return ArtifactRef(artifact_id=identity, revision_id=revision, sha256=digest,
                       hash_domain="CANONICAL_JSON_SHA256", media_type="application/json")


def _answer(value):
    if value in (None, "", []):
        return AnswerValue(answer_status=AnswerStatus.NOT_FILLED, value=None)
    if value in ("UNDETERMINED", "UNCERTAIN"):
        return AnswerValue(answer_status=AnswerStatus.UNDETERMINED, value=None)
    if value == "NOT_APPLICABLE":
        return AnswerValue(answer_status=AnswerStatus.NOT_APPLICABLE, value=None)
    if isinstance(value, list):
        return AnswerValue(answer_status=AnswerStatus.ANSWERED, value=None, value_list=tuple(value))
    return AnswerValue(answer_status=AnswerStatus.ANSWERED, value=value)


def _instance_id(value):
    return value if re.fullmatch(r"[A-Za-z0-9.-]{1,64}", value) else "ITEM-" + canonical_sha256(value)[:32]


def _encode(specs, values):
    """Convert tree answers to interoperable links and FHIR repeat instances."""
    answers, repeated = [], []
    for item in specs:
        link = item["id"]
        value = values.get(link)
        if item["kind"] == "repeat":
            for row in value or ():
                fields, children = _encode(item["children"], row)
                repeated.append(RepeatedItemInstance(item_instance_id=_instance_id(row["id"]),
                    parent_link_id=link, answers=fields, children=children))
        elif item["kind"] == "group":
            fields, children = _encode(item["children"], value or {})
            answers.extend((link + "." + key, answer) for key, answer in fields)
            repeated.extend(children)
        else:
            answers.append((link, _answer(value)))
    return tuple(answers), tuple(repeated)


def _make_crf(row, child, common_form, answers, repeated, *, output_id=None, output_hash=None):
    delivery, response = row["payload"], row["response"]
    reference_version = delivery["version"]
    form_digest = canonical_sha256(common_form)
    questionnaire = _ref("QUESTIONNAIRE-" + row["mode"], reference_version, form_digest)
    cp = row["checkpoint"]
    identity = "CRF-" + canonical_sha256([row["assignment"], child])[:32]
    return seal(ClinicalCRF(
        object_id=identity, revision_id="1", parent_revision_id=None, created_at=row["locked"],
        producer=Producer(actor_type=ActorType.INDEPENDENT_HUMAN, actor_id=row["reviewer"], run_id=None,
                          code_commit=None, model=None, prompt_sha256=None, config_sha256=delivery["form_sha256"]),
        input_bindings=(
            {"role": "assignment-delivery", "artifact_id": row["assignment"], "revision_id": reference_version,
             "sha256": delivery["delivery_sha256"]},
            {"role": "rendered-form", "artifact_id": row["assignment"], "revision_id": reference_version,
             "sha256": delivery["form_sha256"]},
            {"role": "locked-response", "artifact_id": row["assignment"], "revision_id": "1",
             "sha256": row["response_sha256"]},
        ),
        reviewer_assignment_id=row["assignment"], checkpoint_revision=delivery["revision"],
        packet_ref=_ref("PACKET-" + cp, delivery["revision"], delivery["packet_sha256"]),
        questionnaire_ref=questionnaire, clinical_content_sha256=delivery["licensed_sha256"],
        review_phase=PHASES[row["mode"]], reference_version=reference_version,
        submitted_at=row["locked"], response=QuestionnaireResponse(
            response_id=identity, questionnaire_ref=questionnaire, status="completed",
            answers=answers, repeated_groups=repeated, authored=response["authored"]),
        output_id=output_id, output_sha256=output_hash, locked=True,
        data_origin=DataOrigin.SYNTHETIC if delivery["synthetic"] else DataOrigin.REAL_REVIEW))


def clinical_crfs(row):
    mode = row["mode"]
    if mode not in PHASES or not row["response"]:
        return ()
    delivery, response, binding = row["payload"], row["response"], row["binding"]
    validate_response(delivery, response, final=True)
    if row["response_sha256"] != canonical_sha256(response):
        raise ValueError("LOCKED_RESPONSE_HASH_MISMATCH")
    tasks = delivery["form"]
    values = response["answers"]
    if mode == "reference":
        answers, repeated = _encode(tasks[0]["questions"], values["reference"])
        return (_make_crf(row, "reference", reference_questions(), answers, repeated),)

    results = []
    for task in tasks:
        alias = task["id"]
        identity = binding["target_ids"][alias]
        digest = binding["target_hashes"][alias]
        answers, repeated = _encode(task["questions"], values[alias])
        common_form = [task["questions"], digest]
        output_id, output_hash = None, None
        if mode == "plans":
            action_ids = binding["action_ids"][alias]
            remapped = []
            for key, answer in answers:
                if key.startswith("Q3."):
                    _, action, field = key.split(".", 2)
                    key = f"Q3.{action_ids[action]}.{field}"
                elif key == "Q4":
                    key = f"Q4.{identity}"
                elif key == "Q4.actions" and answer.value_list is not None:
                    answer = answer.model_copy(update={"value_list": tuple(action_ids[x] for x in answer.value_list)})
                remapped.append((key, answer))
            answers = tuple(remapped)
            output_id, output_hash = identity, digest
        elif mode == "uncertainty":
            repeated = (RepeatedItemInstance(item_instance_id=identity, parent_link_id="Q1d", answers=answers),)
            answers = ()
        results.append(_make_crf(row, identity, common_form, answers, repeated,
                                output_id=output_id, output_hash=output_hash))
    return tuple(results)


def _formation(result):
    return {"status": result.status, "reference": result.reference.model_dump(mode="json") if result.reference else None,
            "fields": result.field_results}


def reference_panels(rows):
    """Group exact packet revisions and plan objects, regardless of shuffled display names."""
    grouped = defaultdict(list)
    records = []
    for row in rows:
        crfs = clinical_crfs(row)
        records.extend(crfs)
        targets = ([row["binding"]["target_ids"][task["id"]] for task in row["payload"]["form"]]
                   if row["mode"] in ("confirmation", "uncertainty") else ())
        for index, crf in enumerate(crfs):
            key = (row["patient"], row["episode"], row["checkpoint"], crf.clinical_content_sha256,
                   row["mode"], crf.output_id or (targets[index] if targets else "reference"))
            grouped[key].append(crf)
    panels = []
    for key, group in grouped.items():
        patient, episode, checkpoint, licensed_sha, mode, target = key
        row = {"patient": patient, "episode": episode, "checkpoint": checkpoint,
               "licensed_sha256": licensed_sha, "mode": mode, "target": target,
               "votes_received": len(group), "assignments": [item.reviewer_assignment_id for item in group]}
        if len(group) != 5 or len({item.producer.actor_id for item in group}) != 5:
            panels.append({**row, "status": "REQUIRES_FIVE_DISTINCT_LOCKED_RESPONSES"})
            continue
        panel = tuple(group)
        if mode == "reference":
            reference = {key: categorical_consensus(panel, key) for key in ("Q1a", "Q1b", "Q1e")}
            reference["Q1c"] = {key: _formation(belief_consensus(panel, BeliefDimension(key))) for key in B}
            reference["Q2a"] = {mode: _formation(mode_consensus(panel, DecisionMode(mode))) for mode in MODES}
        elif mode == "uncertainty":
            reference = _formation(uncertainty_consensus(panel, target))
        elif mode == "confirmation":
            vote = categorical_consensus(panel, "vote", phase=PHASES[mode])
            reference = {"whole_group": vote, "clinically_confirmed": vote["category"] == "ACCEPTABLE",
                         "action_mapping": "PENDING_PROTOCOL_FREEZE"}
        else:
            reference = {key: categorical_consensus(panel, key, phase=PHASES[mode])
                         for key, _ in panel[0].response.answers if key.startswith("Q3.") and key.endswith(".value")}
            reference["Q4"] = categorical_consensus(panel, f"Q4.{target}", phase=PHASES[mode])
            reference["Q4_major"] = _formation(q4_majority(panel, target))
        panels.append({**row, "status": "TABULATED", "reference": reference})
    return {"crfs": [record.model_dump(mode="json") for record in records], "panels": panels}
