"""Issue, lock and recover offline PDAC v2.1 development review assignments."""

import argparse
from contextlib import closing
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import re
from secrets import SystemRandom
import sqlite3

from pancreatic_agent.sequential.contracts import canonical_json, canonical_sha256
from scripts.cohort_construction.p2_checkpoint_fhir.common import parse_json_unique

from .study_forms import MODES, VERSION, form_tasks

ASSETS = Path(__file__).parent / "assets"
TITLE = {
    "origin": "独立原文事件重建", "material": "Episode Harness 材料质量审核",
    "reference": "独立临床评价 · 第一阶段", "confirmation": "完整动作组合确认", "uncertainty": "临床问题独立确认",
    "plans": "匿名计划评价 · 第二阶段", "mechanism": "Agent 认知与纵向更新评价",
    "rsi": "RSI 修复与进化效果评价",
}
TARGET_KINDS = {
    "material": {"episode", "management_event", "checkpoint", "packet", "evidence", "link", "change"},
    "mechanism": {"E", "B", "U", "decision", "update", "coverage"},
    "rsi": {"repair", "strategy"}, "confirmation": {"group"}, "uncertainty": {"question"}, "plans": {"plan"},
}
UNBLINDED = {"origin", "material"}
POST_REFERENCE = {"confirmation", "uncertainty", "plans", "mechanism", "rsi"}
SHA = re.compile(r"[0-9a-f]{64}")
ID = re.compile(r"[A-Za-z0-9_.-]{1,160}")


def now():
    return datetime.now(timezone.utc).isoformat()


def check_id(value):
    if not isinstance(value, str) or not ID.fullmatch(value):
        raise ValueError("INVALID_REVIEW_ID")
    return value


def check_sha(value):
    if not isinstance(value, str) or not SHA.fullmatch(value):
        raise ValueError("INVALID_REVIEW_HASH")
    return value


def read(path):
    return parse_json_unique(Path(path).read_text(encoding="utf-8"))


def write_once(path, content):
    path = Path(path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    from os import O_CREAT, O_EXCL, O_WRONLY, fdopen, open as open_fd
    fd = open_fd(path, O_WRONLY | O_CREAT | O_EXCL, 0o600)
    with fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
        stream.write(content)


def _paragraph(value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError("REVIEW_TEXT_REQUIRED")
    return value


def _evidence_projection(raw):
    documents = []
    for row in raw:
        if set(row) - {"id", "type", "time", "text", "source"}:
            raise ValueError("UNEXPECTED_EVIDENCE_FIELD")
        documents.append({
            "id": check_id(row["id"]), "type": _paragraph(row["type"]),
            "time": row.get("time") or "", "text": _paragraph(row["text"]),
            "source": _paragraph(row.get("source") or row["id"]),
        })
    if len({row["id"] for row in documents}) != len(documents):
        raise ValueError("DUPLICATE_EVIDENCE_ID")
    if any(not isinstance(row["time"], str) for row in documents):
        raise ValueError("INVALID_EVIDENCE_TIME")
    return sorted(documents, key=lambda row: (not row["time"], row["time"], row["type"], row["id"]))


def _refs(values, known):
    if not isinstance(values, list) or not all(isinstance(item, str) for item in values):
        raise ValueError("INVALID_REVIEW_REFERENCES")
    if len(set(values)) != len(values) or set(values) - known:
        raise ValueError("REVIEW_REFERENCE_OUTSIDE_ASSIGNMENT")
    return values


def licensed_content(raw):
    """Use a strict projection with current CP material and a separately bound packet version."""
    required = {"patient", "episode", "checkpoint", "revision", "time", "question", "packet_sha256", "evidence"}
    if not required <= set(raw) <= required | {"checkpoint_label", "clinical_status"}:
        raise ValueError("UNRECOGNIZED_LICENSED_CONTENT")
    if "clinical_status" in raw and raw["clinical_status"] != "DEVELOPMENT_PROVISIONAL":
        raise ValueError("UNRECOGNIZED_REVIEW_CLINICAL_STATUS")
    return {**{key: check_id(raw[key]) for key in ("patient", "episode", "checkpoint", "revision")},
            **({"checkpoint_label": _paragraph(raw["checkpoint_label"])} if "checkpoint_label" in raw else {}),
            **({"clinical_status": raw["clinical_status"]} if "clinical_status" in raw else {}),
            "time": _paragraph(raw["time"]), "question": _paragraph(raw["question"]),
            "packet_sha256": check_sha(raw["packet_sha256"]), "evidence": _evidence_projection(raw["evidence"])}


def _target_projection(mode, raw, known, pairs):
    kind = raw["kind"]
    if kind not in TARGET_KINDS[mode]:
        raise ValueError("WRONG_REVIEW_TARGET_KIND")
    action_fields = {"actions", "mode", "conditions"} if mode == "plans" else set()
    pair_fields = {"left", "right", "relationship", "lesson"} if mode == "rsi" else set()
    material_fields = {"before_evidence", "after_evidence", "time"} if mode == "material" else set()
    update_fields = {"before_text", "after_text"} if mode == "mechanism" and kind == "update" else set()
    if set(raw) - ({"id", "kind", "label", "text", "evidence"} | action_fields | pair_fields | material_fields | update_fields):
        raise ValueError("UNEXPECTED_REVIEW_TARGET_FIELD")
    row = {"id": check_id(raw["id"]), "kind": kind, "label": _paragraph(raw["label"]),
           "text": raw.get("text", ""), "evidence": _refs(raw.get("evidence", []), known)}
    if not isinstance(row["text"], str):
        raise ValueError("INVALID_REVIEW_TARGET_TEXT")
    for key in update_fields & raw.keys():
        if not isinstance(raw[key], str):
            raise ValueError("INVALID_REVIEW_UPDATE_TEXT")
        row[key] = raw[key]
    if mode == "plans":
        actions = raw["actions"]
        if raw["mode"] not in MODES or any(set(action) != {"id", "text", "information"} for action in actions):
            raise ValueError("INVALID_ANONYMOUS_PLAN")
        if any(type(action["information"]) is not bool for action in actions):
            raise ValueError("INVALID_INFORMATION_ACTION_BINDING")
        row.update(mode=MODES[raw["mode"]], conditions=raw.get("conditions", ""),
                   actions=[{"id": check_id(a["id"]), "text": _paragraph(a["text"]),
                             "information": a["information"]} for a in actions])
        if len({a["id"] for a in row["actions"]}) != len(actions) or not isinstance(row["conditions"], str):
            raise ValueError("INVALID_PLAN_ACTIONS_OR_CONDITIONS")
    if mode == "rsi":
        choices = ["left", "right"]
        SystemRandom().shuffle(choices)
        pairs[row["id"]] = choices
        row["pair"] = [_paragraph(raw[key]) for key in choices]
        row["label"] = "匿名配对"
        row["text"] = _paragraph(raw["relationship"])
        if "lesson" in raw:
            row["lesson"] = _paragraph(raw["lesson"])
    if mode == "material":
        for key in ("before_evidence", "after_evidence"):
            row[key] = _refs(raw.get(key, []), known)
        row["time"] = raw.get("time", "")
        if not isinstance(row["time"], str):
            raise ValueError("INVALID_REVIEW_TARGET_TIME")
    return row


def confirmation_targets(rows, licensed_sha, mode):
    """Project whole groups and original questions from five independent submissions."""
    sources = [row for row in rows if row["mode"] == "reference" and row["response"]
               and row["payload"]["licensed_sha256"] == licensed_sha]
    if len(sources) != 5 or len({row["reviewer"] for row in sources}) != 5:
        raise ValueError("INDEPENDENT_FIVE_REVIEWER_PANEL_REQUIRED")
    targets = {}
    for row in sources:
        values = row["response"]["answers"]["reference"]
        if mode == "uncertainty":
            candidates = [*values.get("Q1d", []), *row["payload"]["prior_questions"]]
            for candidate in candidates:
                problem, step = candidate["problem"], candidate["next_step"]
                identity = "U-" + canonical_sha256([row["patient"], problem, step])[:24]
                target = targets.setdefault(identity, {"id": identity, "kind": "question",
                        "label": problem, "text": "下一关键步骤 " + step, "evidence": []})
                target["evidence"] = sorted(set(target["evidence"]) | set(candidate.get("evidence", [])))
            continue
        for group in values.get("Q2b", []):
            actions = [{k: v for k, v in a.items() if k != "id"} for a in group["actions"]]
            constraints = {k: group[k] for k in ("prerequisites", "prohibited", "timing") if group.get(k)}
            signature = [group["mode"], actions, constraints]
            identity = "G-" + canonical_sha256(signature)[:24]
            lines = [" · ".join(a.get(k, "") for k in ("action", "timing", "condition") if a.get(k)) for a in actions]
            for key, label in (("prerequisites", "前置条件"), ("prohibited", "禁止动作"), ("timing", "组合时序")):
                if key in constraints:
                    lines.append(label + " · " + constraints[key])
            target = targets.setdefault(identity, {"id": identity, "kind": "group",
                      "label": MODES[group["mode"]], "text": "\n".join(lines), "evidence": []})
            target["evidence"] = sorted(set(target["evidence"]) | set(group.get("evidence", [])))
    return list(targets.values())


class ReviewLedger:
    """Coordinator-owned release registry. Only an imported final response locks a stage."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.path.touch(mode=0o600, exist_ok=True)
        self.db = sqlite3.connect(self.path, isolation_level="IMMEDIATE")
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE IF NOT EXISTS timelines (
                patient TEXT NOT NULL, episode TEXT NOT NULL, body TEXT NOT NULL,
                PRIMARY KEY (patient, episode)
            );
            CREATE TABLE IF NOT EXISTS assignments (
                id TEXT PRIMARY KEY, reviewer TEXT NOT NULL, patient TEXT NOT NULL,
                episode TEXT NOT NULL, checkpoint TEXT NOT NULL, mode TEXT NOT NULL,
                body TEXT NOT NULL, binding TEXT NOT NULL, issued TEXT NOT NULL,
                UNIQUE (reviewer, patient, checkpoint, mode)
            );
            CREATE TABLE IF NOT EXISTS final_responses (
                assignment TEXT PRIMARY KEY REFERENCES assignments(id),
                body TEXT NOT NULL, sha TEXT NOT NULL, locked TEXT NOT NULL
            );
        """)

    def close(self):
        self.db.close()

    def register_timeline(self, patient, episode, checkpoints):
        """Bind each license, its strictly earlier CPs and its optional question predecessor."""
        check_id(patient)
        check_id(episode)
        if not isinstance(checkpoints, list) or not checkpoints:
            raise ValueError("REVIEW_TIMELINE_EMPTY")
        self._timeline_rows(checkpoints)
        body = canonical_json(checkpoints)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            old = self.db.execute("SELECT body FROM timelines WHERE patient=? AND episode=?", (patient, episode)).fetchone()
            if old and old["body"] != body:
                raise ValueError("REVIEW_TIMELINE_ALREADY_REGISTERED")
            if not old:
                self.db.execute("INSERT INTO timelines VALUES (?,?,?)", (patient, episode, body))

    @staticmethod
    def _timeline_rows(checkpoints):
        rows = {}
        for row in checkpoints:
            if not isinstance(row, dict):
                raise ValueError("INVALID_REVIEW_TIMELINE_ROW")
            if len(checkpoints) == 1 and set(row) == {"checkpoint", "licensed_sha256"}:
                row = {**row, "predecessors": [], "state_parent": None}
            if set(row) != {"checkpoint", "licensed_sha256", "predecessors", "state_parent"}:
                raise ValueError("REVIEW_TIMELINE_EXPLICIT_ORDER_REQUIRED")
            checkpoint = check_id(row["checkpoint"])
            check_sha(row["licensed_sha256"])
            if checkpoint in rows:
                raise ValueError("DUPLICATE_TIMELINE_CHECKPOINT")
            rows[checkpoint] = row
        predecessors = {key: set(_refs(row["predecessors"], rows.keys())) for key, row in rows.items()}
        for checkpoint, row in rows.items():
            earlier = predecessors[checkpoint]
            parent = row["state_parent"]
            if (checkpoint in earlier or parent is not None and check_id(parent) not in earlier
                    or any(predecessors[key] - earlier for key in earlier)):
                raise ValueError("INVALID_REVIEW_TIMELINE_ORDER")
        return rows

    def _timeline(self, license):
        row = self.db.execute("SELECT body FROM timelines WHERE patient=? AND episode=?",
                              (license["patient"], license["episode"])).fetchone()
        if row is None:
            raise ValueError("REVIEW_TIMELINE_REQUIRED")
        timeline = self._timeline_rows(json.loads(row["body"]))
        step = timeline.get(license["checkpoint"])
        if step is None:
            raise ValueError("CHECKPOINT_OUTSIDE_REVIEW_TIMELINE")
        if step["licensed_sha256"] != canonical_sha256(license):
            raise ValueError("REVIEW_TIMELINE_LICENSE_MISMATCH")
        return timeline

    def _exposure(self, assignment, reviewer, license, mode, timeline):
        patient, checkpoint = license["patient"], license["checkpoint"]
        existing = self.db.execute("""
            SELECT a.*, r.sha, r.body AS response FROM assignments a
            LEFT JOIN final_responses r ON a.id=r.assignment
            WHERE a.reviewer=? AND a.patient=? AND a.id!=?
        """, (reviewer, patient, assignment)).fetchall()
        current = [r for r in existing if r["checkpoint"] == checkpoint and r["episode"] == license["episode"]]
        if mode == "origin" and any(r["mode"] == "material" for r in existing):
            raise ValueError("INDEPENDENT_RECONSTRUCTION_EXPOSURE_CONFLICT")
        if mode == "material" and any(r["mode"] == "origin" and not r["sha"] for r in existing):
            raise ValueError("INDEPENDENT_RECONSTRUCTION_AWAITING_LOCK")
        if mode == "reference" and any(r["mode"] in UNBLINDED or
                 (r["checkpoint"] == checkpoint and r["mode"] in POST_REFERENCE) for r in existing):
            raise ValueError("BLINDED_REFERENCE_EXPOSURE_CONFLICT")
        if mode in POST_REFERENCE and any(r["mode"] in UNBLINDED for r in existing):
            raise ValueError("BLINDED_OUTPUT_EXPOSURE_CONFLICT")
        if mode in UNBLINDED and any(r["mode"] in POST_REFERENCE | {"reference"} and not r["sha"] for r in existing):
            raise ValueError("OPEN_BLINDED_REVIEW_CONFLICT")
        prior_questions, locked = [], None
        if mode in POST_REFERENCE:
            reference = next((r for r in current if r["mode"] == "reference" and r["sha"]), None)
            if reference is None or json.loads(reference["body"])["licensed_sha256"] != canonical_sha256(license):
                raise ValueError("MATCHING_REFERENCE_LOCK_REQUIRED")
            locked = reference["sha"]
            timeline = self._timeline(license)
        other_references = [r for r in existing if r["mode"] == "reference" and r not in current]
        if timeline and any(r["episode"] != license["episode"] or r["checkpoint"] not in timeline
                            for r in other_references):
            raise ValueError("REVIEW_CHECKPOINT_ORDER_UNESTABLISHED")
        if timeline and any(checkpoint in timeline[r["checkpoint"]]["predecessors"] for r in other_references):
            raise ValueError("LATER_CHECKPOINT_ALREADY_EXPOSED")
        if mode in {"confirmation", "uncertainty"}:
            panel = self.db.execute("""
                SELECT a.reviewer, a.body FROM assignments a
                JOIN final_responses r ON a.id=r.assignment
                WHERE a.patient=? AND a.episode=? AND a.checkpoint=? AND a.mode='reference'
            """, (patient, license["episode"], checkpoint)).fetchall()
            matching = {r["reviewer"] for r in panel
                        if json.loads(r["body"])["licensed_sha256"] == canonical_sha256(license)}
            if len(matching) != 5:
                raise ValueError("INDEPENDENT_FIVE_REVIEWER_PANEL_REQUIRED")
        previous_checkpoint = timeline[checkpoint]["state_parent"] if mode == "reference" else None
        if mode == "reference":
            earlier = timeline[checkpoint]["predecessors"]
            if any(r["checkpoint"] not in earlier for r in other_references):
                raise ValueError("REVIEW_CHECKPOINT_ORDER_UNESTABLISHED")
            if any(r["episode"] == license["episode"] and r["checkpoint"] in earlier
                   and (r["mode"] in POST_REFERENCE or r["mode"] == "reference" and r["checkpoint"] != previous_checkpoint)
                   and not r["sha"] for r in existing):
                raise ValueError("PREVIOUS_REVIEW_AWAITING_LOCK")
        if previous_checkpoint:
            previous = next((r for r in existing if r["checkpoint"] == previous_checkpoint
                             and r["episode"] == license["episode"] and r["mode"] == "reference" and r["sha"]), None)
            if previous is None:
                raise ValueError("PREVIOUS_REFERENCE_LOCK_REQUIRED")
            prior = json.loads(previous["response"])["answers"]["reference"]
            previous_payload = json.loads(previous["body"])
            prior_questions = [{**row, "status": prior["prior." + row["id"]]["status"],
                                "blocking": prior["prior." + row["id"]]["blocking"]}
                               for row in previous_payload["prior_questions"]]
            prior_questions.extend({k: row[k] for k in ("id", "problem", "next_step", "status", "blocking")}
                                   for row in prior.get("Q1d", []))
            locked = previous["sha"]
        return locked, prior_questions

    def issue(self, *, assignment, reviewer, mode, license, targets=(), synthetic=False, engineering_qa=False):
        check_id(assignment)
        check_id(reviewer)
        if mode not in TITLE or (mode in TARGET_KINDS) != bool(targets):
            raise ValueError("INVALID_REVIEW_MODE_OR_TARGETS")
        if type(synthetic) is not bool or type(engineering_qa) is not bool:
            raise ValueError("INVALID_REVIEW_ASSIGNMENT_KIND")
        content = licensed_content(license)
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            timeline = self._timeline(content) if mode == "reference" else None
            lock, prior = self._exposure(assignment, reviewer, content, mode, timeline)
            previous_checkpoint = timeline[content["checkpoint"]]["state_parent"] if mode == "reference" else None
            pairs = {}
            if mode in {"confirmation", "uncertainty"}:
                candidates = confirmation_targets(self.collected(), canonical_sha256(content), mode)
                allowed = {row["id"]: row for row in candidates}
                if any(row != allowed.get(row.get("id")) for row in targets):
                    raise ValueError("CONFIRMATION_MUST_USE_WHOLE_INDEPENDENT_PROPOSALS")
            evidence = content["evidence"]
            projects = [_target_projection(mode, row, {d["id"] for d in evidence}, pairs) for row in targets]
            target_binding = {row["id"]: canonical_sha256(row) for row in targets}
            if len(target_binding) != len(projects):
                raise ValueError("DUPLICATE_REVIEW_TARGET_ID")
            action_map = {}
            if mode in {"plans", "rsi"}:
                SystemRandom().shuffle(projects)
                id_map = {row["id"]: f"output-{index}" for index, row in enumerate(projects, 1)}
                for index, row in enumerate(projects, 1):
                    row["id"], row["label"] = id_map[row["id"]], f"{'计划' if mode == 'plans' else '配对'} {index}"
                    action_map[row["id"]] = {}
                    for number, action in enumerate(row.get("actions", ()), 1):
                        anonymous = f"action-{number}"
                        action_map[row["id"]][anonymous] = action["id"]
                        action["id"] = anonymous
            else:
                id_map = {row["id"]: row["id"] for row in projects}
            payload = {"version": VERSION, "mode": mode, "title": TITLE[mode],
                       "assignment": assignment, "reviewer": reviewer, "checkpoint": content["checkpoint"],
                       "checkpoint_label": content.get("checkpoint_label", ""),
                       "revision": content["revision"], "time": content["time"], "question": content["question"],
                       "packet_sha256": content["packet_sha256"], "licensed_sha256": canonical_sha256(content),
                       "evidence": evidence, "targets": projects, "prior_questions": prior,
                       "prior_lock": lock, "synthetic": synthetic, "engineering_qa": engineering_qa}
            if "clinical_status" in content:
                payload["clinical_status"] = content["clinical_status"]
            payload["form"] = form_tasks(mode, payload)
            payload["form_sha256"] = canonical_sha256(payload["form"])
            payload["delivery_sha256"] = canonical_sha256(payload)
            binding = {"target_hashes": {id_map[k]: v for k, v in target_binding.items()},
                       "target_ids": {v: k for k, v in id_map.items()},
                       "action_ids": action_map,
                       "rsi_order": {id_map[k]: v for k, v in pairs.items()},
                       "previous_checkpoint": previous_checkpoint}
            self.db.execute("INSERT INTO assignments VALUES (?,?,?,?,?,?,?,?,?)", (
                assignment, reviewer, content["patient"], content["episode"], content["checkpoint"],
                mode, canonical_json(payload), canonical_json(binding), now()))
        return payload

    def assignment(self, identity):
        row = self.db.execute("SELECT * FROM assignments WHERE id=?", (identity,)).fetchone()
        if row is None:
            raise ValueError("REVIEW_ASSIGNMENT_UNKNOWN")
        return row

    def receive(self, response):
        with self.db:
            self.db.execute("BEGIN IMMEDIATE")
            row = self.assignment(response["assignment"])
            payload, binding = json.loads(row["body"]), json.loads(row["binding"])
            validate_response(payload, response, final=True)
            existing = self.db.execute("SELECT sha,locked FROM final_responses WHERE assignment=?", (row["id"],)).fetchone()
            sha = canonical_sha256(response)
            if existing and existing["sha"] != sha:
                raise ValueError("REVIEW_STAGE_ALREADY_LOCKED")
            locked = existing["locked"] if existing else now()
            if not existing:
                self.db.execute("INSERT INTO final_responses VALUES (?,?,?,?)", (
                    row["id"], canonical_json(response), sha, locked))
        return {"assignment": row["id"], "reviewer": row["reviewer"], "patient": row["patient"],
                "episode": row["episode"], "checkpoint": row["checkpoint"], "mode": row["mode"],
                "locked": locked, "response_sha256": sha, "binding": binding, "response": response}

    def collected(self):
        """Return the original answers and the exact questionnaire/target bindings."""
        for row in self.db.execute("""
            SELECT a.*, r.body AS response, r.sha, r.locked FROM assignments a
            LEFT JOIN final_responses r ON r.assignment=a.id ORDER BY a.issued, a.id
        """):
            yield {"assignment": row["id"], "reviewer": row["reviewer"], "patient": row["patient"],
                   "episode": row["episode"], "checkpoint": row["checkpoint"], "mode": row["mode"],
                   "locked": row["locked"], "response_sha256": row["sha"], "binding": json.loads(row["binding"]),
                   "payload": json.loads(row["body"]), "response": json.loads(row["response"]) if row["response"] else None}


def _validate_questions(questions, values, evidence, actions, *, final):
    fields = {q["id"]: q for q in questions}
    if not isinstance(values, dict) or set(values) - fields.keys():
        raise ValueError("UNKNOWN_ANSWER_FIELD")
    for key, q in fields.items():
        value = values.get(key)
        kind = q["kind"]
        if value is None or value == [] or value == "":
            if final and (q["required"] or kind == "group"):
                raise ValueError("MISSING_REVIEW_ANSWER:" + key)
            continue
        if kind == "choice":
            if not isinstance(value, str) or value not in q["options"]:
                raise ValueError("INVALID_CHOICE:" + key)
        elif kind in {"evidence", "actions"}:
            _refs(value, evidence if kind == "evidence" else actions)
        elif kind == "repeat":
            if not isinstance(value, list) or len(value) > 500:
                raise ValueError("INVALID_REPEATED_GROUP")
            identities = set()
            for row in value:
                if not isinstance(row, dict):
                    raise ValueError("INVALID_REPEATED_GROUP_ROW")
                identity = check_id(row.get("id"))
                if identity in identities:
                    raise ValueError("DUPLICATE_REPEATED_GROUP_ID")
                identities.add(identity)
                _validate_questions(q["children"], {k: v for k, v in row.items() if k != "id"}, evidence, actions, final=final)
        elif kind == "group":
            _validate_questions(q["children"], value, evidence, actions, final=final)
        elif not isinstance(value, str) or not value.strip() or len(value) > 8000:
            raise ValueError("INVALID_REVIEW_TEXT:" + key)


BOUND_FIELDS = ("assignment", "reviewer", "mode", "checkpoint", "revision",
                "packet_sha256", "licensed_sha256", "form_sha256", "delivery_sha256")


def validate_response(payload, response, *, final):
    if set(response) != {*BOUND_FIELDS, "status", "authored", "answers", "version"}:
        raise ValueError("REVIEW_RESPONSE_WRONG_FIELDS")
    if (response["version"] != payload["version"] or response["status"] != ("FINAL" if final else "DRAFT")
            or any(response[k] != payload[k] for k in BOUND_FIELDS)):
        raise ValueError("REVIEW_RESPONSE_BINDING_MISMATCH")
    if not isinstance(response["authored"], str) or datetime.fromisoformat(response["authored"]).tzinfo is None:
        raise ValueError("REVIEW_RESPONSE_TIMESTAMP_INVALID")
    tasks = {item["id"]: item for item in payload["form"]}
    answers = response["answers"]
    if not isinstance(answers, dict) or set(answers) - tasks.keys() or (final and set(answers) != tasks.keys()):
        raise ValueError("REVIEW_TARGET_SET_MISMATCH")
    evidence = {item["id"] for item in payload["evidence"]}
    action_ids = {row["id"]: {item["id"] for item in row.get("actions", [])} for row in payload["targets"]}
    for key, value in answers.items():
        _validate_questions(tasks[key]["questions"], value, evidence, action_ids.get(key, set()), final=final)
    if final and payload["mode"] == "reference":
        items = answers["reference"]
        accepted = {mode for mode in MODES if items["Q2a." + mode] == "ACCEPTABLE"}
        if accepted != {row["mode"] for row in items.get("Q2b", [])}:
            raise ValueError("EACH_ACCEPTED_MODE_REQUIRES_A_COMPLETE_PLAN_GROUP")
        if items["Q1a"] == "SUBSTANTIAL_MISSING" and not items.get("Q1a.missing"):
            raise ValueError("MISSING_EVIDENCE_DESCRIPTION_REQUIRED")
        if items["Q1b"] == "CONFLICT" and not items.get("Q1b.evidence"):
            raise ValueError("CONFLICT_EVIDENCE_REQUIRED")
    if final and payload["mode"] == "uncertainty":
        for value in answers.values():
            if value["existence"] == "ABSENT" and any(value[key] != "NOT_APPLICABLE" for key in ("status", "blocking")):
                raise ValueError("ABSENT_ISSUE_STATE_AND_BLOCKING_NOT_APPLICABLE")
            if value["existence"] == "PRESENT" and any(value[key] == "NOT_APPLICABLE" for key in ("status", "blocking")):
                raise ValueError("PRESENT_ISSUE_REQUIRES_STATE_AND_BLOCKING_JUDGMENT")
    if final and payload["mode"] == "plans":
        for value in answers.values():
            if value["Q4"] in {"MINOR", "MODERATE", "MAJOR", "UNCERTAIN"} and not value.get("Q4.reason"):
                raise ValueError("Q4_REASON_REQUIRED")
    if final and payload["mode"] == "origin" and any(
        not row.get("evidence") for group in ("events", "opportunities") for row in answers["origin"].get(group, [])
    ):
        raise ValueError("ORIGIN_EVENT_REQUIRES_SOURCE")


def render(payload):
    value = canonical_json(payload)
    for symbol in ("&", "<", ">", "\u2028", "\u2029"):
        value = value.replace(symbol, "\\u%04x" % ord(symbol))
    template = (ASSETS / "study.html").read_text(encoding="utf-8")
    return (template.replace("/* CSS */", (ASSETS / "study.css").read_text(encoding="utf-8"))
            .replace("/* JS */", (ASSETS / "study.js").read_text(encoding="utf-8"))
            .replace("__ASSIGNMENT_JSON__", value))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--ledger", required=True, type=Path)
    sub = parser.add_subparsers(dest="action", required=True)
    issue = sub.add_parser("issue")
    issue.add_argument("--input", type=Path, required=True, help="Coordinator-verified license and mode-specific targets")
    issue.add_argument("--input-sha256", required=True, help="Expected SHA-256 of the raw input file")
    issue.add_argument("--assignment", required=True)
    issue.add_argument("--reviewer", required=True)
    issue.add_argument("--mode", choices=TITLE, required=True)
    issue.add_argument("--synthetic", action="store_true")
    issue.add_argument("--engineering-qa", action="store_true", help="Mark a non-clinical interface test")
    issue.add_argument("--output", type=Path, required=True)
    show = sub.add_parser("render")
    show.add_argument("--assignment", required=True)
    show.add_argument("--output", type=Path, required=True)
    receive = sub.add_parser("receive")
    receive.add_argument("--response", type=Path, required=True)
    receive.add_argument("--output", type=Path, required=True)
    timeline = sub.add_parser("register-timeline")
    timeline.add_argument("--input", type=Path, required=True)
    timeline.add_argument("--input-sha256", required=True)
    args = parser.parse_args(argv)
    with closing(ReviewLedger(args.ledger)) as ledger:
        if args.action in {"issue", "register-timeline"}:
            source = args.input.read_bytes()
            if sha256(source).hexdigest() != check_sha(args.input_sha256):
                raise ValueError("UNEXPECTED_REVIEW_INPUT_SHA256")
            supplied = parse_json_unique(source.decode("utf-8"))
            if args.action == "register-timeline":
                ledger.register_timeline(**supplied)
                return
            data = ledger.issue(assignment=args.assignment, reviewer=args.reviewer, mode=args.mode,
                                synthetic=args.synthetic, engineering_qa=args.engineering_qa, **supplied)
            write_once(args.output, render(data))
        elif args.action == "render":
            write_once(args.output, render(json.loads(ledger.assignment(args.assignment)["body"])))
        else:
            write_once(args.output, canonical_json(ledger.receive(read(args.response))))


if __name__ == "__main__":
    main()
