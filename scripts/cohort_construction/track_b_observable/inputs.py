"""Read the final PI handoff. Audit metadata never enters Solver messages."""

from contextlib import contextmanager
from dataclasses import dataclass
from hashlib import sha256
import os
from pathlib import Path
from zipfile import ZipFile

from pancreatic_agent.episode_construction.runtime import digest
from pancreatic_agent.sequential.contracts import parse_json_bytes

from ..natural_decision_probe.evidence import NeedsReview
from ..natural_decision_probe.runner import ROOT, _check_turns, bind_development_run, now, private_path
from ..pairwise_evolution_pilot.execution import freeze_file

TRACK_A_COMMIT = "dabdf56efc0a07e07d14ee945b9150ba3c55f4c6"
TRACK_B_BASE = "d46afb785bbda528501c6891b6f0253d3ed8dcaf"
DELIVERY = Path("private/track-a-semantic-consolidation-20261213/PI-Review")
TRACK_A = ROOT.parent / "PDAC_Episode_Semantic_Simplification"
V03 = ROOT.parent / "PDAC_Explicit_State_Pairwise_Evolution_v03/private/explicit-state-pairwise-evolution-v03"
ZIP_NAME = "PDAC-Track-A-完整结果与过程-20261213.zip"
ZIP_SHA = "e521e866b27b6036d8b5dde4edb261c5fa4e8b860aaf31fb584d24fb4e562c61"
SYSTEM_SHA = "41b693694bb4958ca2f792e8fbc96600fc098a4848e3918d752d81809aab54db"
CASES = {
    "SCALE-09": (("CP01", "CP03", "CP04", "CP05", "CP06", "CP08"),
                 "5ace708052c054d4922cd5d4b6f1c530315afbc9ce845f772e83e29e9ae8062a"),
    "SCALE-05": (("CP01", "CP02", "CP07", "CP03", "CP04", "CP05", "CP06"),
                 "9d0ef0ab4c6759f46322c24722c966cad02b827ff774dab1db3f04b834f67078"),
}
COMMON = ("README.md", "delivery-audit.json", "git-receipt.json")
PLACEHOLDER = {
    "mode": "HOLD_FOR_EVIDENCE", "assessment": "本地消息组装校验，未运行临床决策模型。",
    "next_step": "本地传输占位。", "conditions": [], "actions": [],
}


def bytes_hash(data):
    return sha256(data).hexdigest()


def text_hash(text):
    return bytes_hash(text.encode("utf-8"))


def require(condition, reason):
    if not condition:
        raise NeedsReview(f"TB04_{reason}")


def load(path):
    return parse_json_bytes(path.read_bytes())


@dataclass(frozen=True)
class Case:
    patient: str
    turns: tuple
    scope: dict
    system: str
    bytes_sha256: str
    segment_starts: tuple = ()

    @property
    def order(self):
        return tuple(turn["cp"] for turn in self.turns)

    def segment_start(self, position):
        return next((index for index in range(position, 0, -1)
                     if index in self.segment_starts or self.turns[index].get("reset")), 0)


@contextmanager
def delivery_reader(path):
    if path.is_dir():
        yield lambda relative: (path / relative).read_bytes()
    else:
        with path.open("rb") as stream:
            require(bytes_hash_stream(stream) == ZIP_SHA, "DELIVERY_ZIP_HASH")
            with ZipFile(stream) as archive:
                yield lambda relative: archive.read((DELIVERY / relative).as_posix())


def bytes_hash_stream(stream):
    result = sha256()
    for chunk in iter(lambda: stream.read(1024 * 1024), b""):
        result.update(chunk)
    return result.hexdigest()


def read_case(read, patient, order, expected, file_bytes, delivery):
    def get(relative, sha=None):
        path = f"{patient}/{relative}"
        content = read(path)
        require(sha is None or bytes_hash(content) == sha, f"SOURCE_HASH:{relative}")
        file_bytes[path] = content
        return parse_json_bytes(content)

    frozen = get("frozen-decision-users.json", expected)
    manifest = get("manifest.json", delivery["manifest_sha256"])
    turns, scope = tuple(frozen["turns"]), frozen["scope"]
    require(scope["patient"] == manifest["patient"] == patient
            and scope["append_only"] is True
            and tuple(manifest["checkpoint_order"]) == order
            and tuple(turn["cp"] for turn in turns) == order
            and manifest["frozen_inputs_sha256"] == expected
            and scope["delivery_sha256"] == manifest["source_delivery_sha256"]
            and set(scope["checkpoint_exclusions"]) == set(manifest["open_checkpoints"])
            and not (set(order) & scope["checkpoint_exclusions"].keys())
            and manifest["conversation_segments"] == delivery["new_segments"] == 1
            and delivery["new_frozen_users"] == len(turns)
            and set(delivery["checkpoints"]) == set(order)
            and manifest["decision_assistant_history"] == "LOCAL_TRANSPORT_PLACEHOLDER_NOT_MODEL_OUTPUT"
            and frozen["decision_model_called"] is manifest["decision_model_called"] is False,
            "CASE_MANIFEST")
    _check_turns(turns, scope, sequential=True)
    bind_development_run(scope, manifest["decision_route"], "track-b-v04-ingress")
    episode = get("visibility/research/episode.json", frozen["episode_sha256"])
    require(frozen["episode_sha256"] == scope["episode_sha256"] == manifest["episode_sha256"]
            and tuple(episode["provisional_order"]) == order, "EPISODE_BINDING")

    users, sources, system = [], {}, None
    for position, turn in enumerate(turns):
        cp = turn["cp"]
        try:
            index = get(f"{cp}/index.json")
            audit = get(f"{cp}/source-audit.json")
            request = get(f"{cp}/decision-request.json", index["decision_request_sha256"])
            permission = turn["checkpoint_receipt"]
            memory = get(f"visibility/memory/{cp}.json", permission["memory_sha256"])
            state = get(f"visibility/research/{cp}/evidence-state.json", permission["state_sha256"])
            row = delivery["checkpoints"][cp]
            body = parse_json_bytes(turn["user"].encode("utf-8"))
            users.append(turn["user"])
            messages = request["messages"]
            current_system = messages[0]["content"]
            require(text_hash(current_system) == SYSTEM_SHA
                    and digest(current_system) == manifest["decision_prompt_sha256"]
                    and {k: v for k, v in request.items() if k != "messages"}
                    == manifest["decision_route"]["parameters"]
                    and [msg["role"] for msg in messages] == ["system", "user"] + ["assistant", "user"] * position
                    and [msg["content"] for msg in messages if msg["role"] == "user"] == users
                    and all(parse_json_bytes(msg["content"].encode("utf-8")) == PLACEHOLDER
                            for msg in messages if msg["role"] == "assistant"),
                    "EXACT_REQUEST_PREFIX")
            system = current_system
            require(index["episode"] == episode["checkpoints"][cp]
                    and body["checkpoint"] == state["checkpoint_label"] == cp
                    and body["decision_question"] == index["candidate"]["decision_question"] == audit["question"]
                    and body["decision_time"]["original"] == row["decision_time"] == audit["cutoff"]["original"]
                    and body["decision_time"]["precision"] == audit["cutoff"]["precision"]
                    and index["segment"] == audit["segment"] == 1
                    and index["segment_restart"] is None
                    and index["decision_model_called"] is turn["reset"] is turn["review_required"] is False
                    and not turn["superseded_sources"]
                    and index["prior_user_turns"] == row["historical_user_messages"] == audit["prior_users"] == position,
                    "CHECKPOINT_BINDING")

            # Recompute the Track A permission digest from its saved provenance.
            provenance = state["memory_projection"]["provenance"]
            memory_version = digest(memory)
            decision_time = {**body["decision_time"], "anchor_type": index["candidate"]["anchor_type"],
                             "interval": index["episode"]["ordering_interval"]}
            require(permission["checkpoint_id"] == memory["checkpoint_id"] == state["checkpoint_id"]
                    and memory_version == state["memory_content_sha256"] == index["episode"]["memory_content_sha256"]
                    and digest({"content": memory_version, "decision_time": decision_time, "spans": provenance})
                    == scope["checkpoint_permissions"][cp] == permission["permission_sha256"],
                    "PERMISSION_DIGEST")

            wire_handles = [item["source"] for item in body["history"]]
            new_entries = {handle: [e for e in entries if e["supplied_at"] == cp]
                           for handle, entries in turn["source_index"].items()}
            require(set(wire_handles) == {handle for handle, entries in new_entries.items() if entries}
                    and len(wire_handles) == len(set(wire_handles)) == index["sources_added_in_turn"]
                    and len(turn["source_index"]) == index["visible_sources"]
                    and row["distinct_bound_source_handles_in_request"] == audit["request_sources"],
                    "WIRE_SOURCE_COUNTS")
            by_version = {item["version"]: item for item in memory["evidence"]}
            for item in body["history"]:
                handle = item["source"]
                entries = new_entries[handle]
                require(len(entries) == 1, "WIRE_SOURCE_ENTRY")
                entry = entries[0]
                version = entry["projection_version"]
                released = by_version[version]
                # User carries the exact newly released text, potentially a subset of the projection.
                doc, = item["documents"]
                authorized = {(p["source_handle"], p["source_id"], p["source_version"]) for p in provenance[version]}
                require(entry["evidence_id"] == released["evidence"]
                        and all((p["handle"], p["source_id"], p["source_version"]) in authorized
                                for p in entry["sources"])
                        and all(any(excerpt["field"] == part["field"] and excerpt["text"] in part["text"]
                                    for part in released["excerpts"]) for excerpt in doc["excerpts"]),
                        "WIRE_SOURCE_PROVENANCE")
                sources.setdefault(handle, []).append(entry)
            require(sources == turn["source_index"], "SOURCE_HISTORY_CHANGED")
            denied = {entry["source_handle"] for entry in state["unavailable"]
                      if entry["reason"] == "DECISION_DOCUMENT_TYPE_EXCLUDED"}
            released_handles = {part["handle"] for entries in sources.values()
                                for entry in entries for part in entry["sources"]}
            require(len(denied) == audit["fixed_document_source_count"] == row["excluded_document_source_handles"]
                    and not released_handles.intersection(denied | set(audit["reconstruction_exclusions"])),
                    "EXCLUDED_SOURCE_IN_PREFIX")
        except (NeedsReview, FileNotFoundError, KeyError, TypeError, ValueError) as exc:
            code = str(exc) if isinstance(exc, NeedsReview) else type(exc).__name__
            raise NeedsReview(f"TB04_CHECKPOINT:{cp}:{code}") from exc
    return Case(patient, turns, scope, system, expected)


def consume(read):
    common = {name: read(name) for name in COMMON}
    audit = parse_json_bytes(common["delivery-audit.json"])
    receipt = parse_json_bytes(common["git-receipt.json"])
    require(common["README.md"] and receipt["delivery_audit_sha256"] == bytes_hash(common["delivery-audit.json"])
            and receipt["commit"] == receipt["confirmed_remote_commit"] == audit["code"]["commit"] == TRACK_A_COMMIT,
            "DELIVERY_VINTAGE")
    cases, blocked = {}, {}
    for patient, (order, expected) in CASES.items():
        files = {}
        try:
            cases[patient] = read_case(read, patient, order, expected, files, audit["cases"][patient])
        except (NeedsReview, FileNotFoundError, KeyError, TypeError, ValueError) as exc:
            reason = str(exc) if isinstance(exc, NeedsReview) else type(exc).__name__
            blocked[patient] = {"path": f"{DELIVERY}/{patient}/frozen-decision-users.json",
                                "expected_sha256": expected, "reason": reason}
        else:
            common.update(files)
    return cases, blocked, common


def snapshot(output, source=None):
    """Copy verified bytes once and recheck the sealed copy before any consumption."""
    output = private_path(output)
    frozen = output / "snapshot"
    manifest = output / "snapshot.json"
    if manifest.is_file():
        saved = load(manifest)
        with delivery_reader(frozen) as read:
            cases, _, files = consume(read)
        require(list(cases) == saved["cases"]
                and {path: bytes_hash(data) for path, data in files.items()} == saved["files_sha256"],
                "SNAPSHOT_CHANGED")
        return cases, saved["blocked"]

    candidates = (source,) if source else (TRACK_A / DELIVERY, TRACK_A / "private/exports" / ZIP_NAME,
                                           ROOT.parent / "PDAC_Episode_Harness_Dev" / DELIVERY,
                                           Path.home() / "Downloads" / ZIP_NAME)
    attempts = {}
    accepted = None
    for candidate in candidates:
        if not candidate.exists():
            continue
        try:
            with delivery_reader(candidate) as read:
                cases, blocked, files = consume(read)
        except (NeedsReview, OSError, KeyError, ValueError) as exc:
            attempts[str(candidate)] = str(exc) if isinstance(exc, NeedsReview) else type(exc).__name__
            continue
        if accepted is None or len(cases) > len(accepted[1]):
            accepted = (candidate, cases, blocked, files)
        if len(cases) == len(CASES):
            break
    if accepted is None:
        return {}, {patient: {"path": f"{DELIVERY}/{patient}/frozen-decision-users.json",
                              "expected_sha256": expected,"sources_checked": attempts}
                    for patient, (_, expected) in CASES.items()}
    candidate, cases, blocked, files = accepted
    if not cases:
        return {}, blocked
    for path, data in files.items():
        destination = frozen / path
        destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        if destination.exists():
            require(destination.read_bytes() == data, "SNAPSHOT_PARTIAL_COPY_CHANGED")
        else:
            with destination.open("xb") as target:
                target.write(data)
        destination.chmod(0o400)
    freeze_file(manifest, {
        "version": "0.4", "source_commit": TRACK_A_COMMIT, "source": str(candidate), "frozen_at_utc": now(),
        "delivery_zip_sha256": ZIP_SHA if candidate.is_file() else None,
        "cases": list(cases), "blocked": blocked, "files_sha256": {path: bytes_hash(data) for path, data in files.items()},
        "user_sha256": {patient: {turn["cp"]: text_hash(turn["user"]) for turn in case.turns}
                        for patient, case in cases.items()},
        "order": {patient: list(case.order) for patient, case in cases.items()},
        "permission_sha256": {patient: case.scope["checkpoint_permissions"] for patient, case in cases.items()},
    })
    os.chmod(manifest, 0o400)
    return cases, blocked
