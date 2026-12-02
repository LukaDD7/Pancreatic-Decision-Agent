from __future__ import annotations

import json
import sqlite3
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypedDict

from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph
from langgraph.types import Command, interrupt
from pydantic import BaseModel

from pancreatic_agent.contracts.pdac_v21 import SCHEMA_SEMANTIC_VERSION

from .contracts import canonical_sha256, validate_stage_result

if TYPE_CHECKING:
    from .persistence import AttemptLease, RunRepository

RUNTIME_GRAPH_VERSION = "pdac-v21-runtime-graph-1.0.0"


class BusinessState(TypedDict, total=False):
    run_id: str
    unit_id: str
    attempt_id: str
    input_sha256: str
    executor_id: str
    executor_token: str
    review_assignment_id: str
    runtime_graph_version: str
    schema_version: str
    stage_result: dict[str, Any]
    recovered_commit: bool
    review_submission_id: str


BusinessExecutor = Callable[["AttemptLease"], BaseModel | dict[str, Any]]


def build_business_graph(
    repository: RunRepository,
    runtime_connection: sqlite3.Connection,
    executor: BusinessExecutor,
    *,
    after_commit: Callable[[], None] | None = None,
):
    from .persistence import AttemptKey

    def execute_or_recover(state: BusinessState) -> dict[str, Any]:
        key = AttemptKey(state["run_id"], state["unit_id"], state["attempt_id"], state["input_sha256"])
        committed = repository.committed_for_attempt(key)
        if committed is not None:
            result = validate_stage_result(json.loads(committed["result_json"]))
            return {"stage_result": result.model_dump(mode="json"), "recovered_commit": True}
        lease = repository.claim_attempt(
            key,
            repository.current_revision(key.run_id),
            executor_token=state["executor_token"],
        )
        result = validate_stage_result(executor(lease))
        repository.commit_result(lease, result, idempotency_key="STAGE:" + key.stable_key)
        if after_commit is not None:
            after_commit()
        return {"stage_result": result.model_dump(mode="json"), "recovered_commit": False}

    def wait_for_review(state: BusinessState) -> dict[str, Any]:
        assignment = interrupt({
            "assignment_id": state["review_assignment_id"],
            "stage_result_sha256": canonical_sha256(state["stage_result"]),
        })
        if not isinstance(assignment, dict) or assignment.get("assignment_id") != state["review_assignment_id"]:
            raise ValueError("RESUME_ASSIGNMENT_BINDING_MISMATCH")
        submission_id = assignment.get("submission_id")
        if not isinstance(submission_id, str) or not submission_id:
            raise ValueError("REAL_SUBMISSION_RECORD_REQUIRED")
        submission = repository.review_submission(
            state["review_assignment_id"], submission_id, state["run_id"])
        return {"review_submission_id": submission["submission_id"]}

    def finish(state: BusinessState) -> dict[str, Any]:
        if not state.get("review_submission_id"):
            raise ValueError("REAL_SUBMISSION_RECORD_REQUIRED")
        return {}

    graph = StateGraph(BusinessState)
    graph.add_node("execute_or_recover_business_commit", execute_or_recover)
    graph.add_node("wait_for_bound_review", wait_for_review)
    graph.add_node("advance_after_submitted_review", finish)
    graph.add_edge(START, "execute_or_recover_business_commit")
    graph.add_conditional_edges(
        "execute_or_recover_business_commit",
        lambda state: "review" if state["stage_result"]["status"] == "COMPLETED" else "terminal",
        {"review": "wait_for_bound_review", "terminal": END},
    )
    graph.add_edge("wait_for_bound_review", "advance_after_submitted_review")
    graph.add_edge("advance_after_submitted_review", END)
    return graph.compile(checkpointer=SqliteSaver(runtime_connection))


def run_business_graph(
    repository: RunRepository,
    runtime_connection: sqlite3.Connection,
    *,
    run_id: str,
    unit_id: str,
    attempt_id: str,
    input_sha256: str,
    executor_id: str,
    review_assignment_id: str,
    executor: BusinessExecutor,
    resume_submission_id: str | None = None,
    after_commit: Callable[[], None] | None = None,
) -> dict[str, Any]:
    repository.check_result_use(run_id)
    graph = build_business_graph(repository, runtime_connection, executor, after_commit=after_commit)
    thread_id = canonical_sha256({"run_id": run_id, "unit_id": unit_id, "attempt_id": attempt_id})
    config = {"configurable": {"thread_id": thread_id}}
    if resume_submission_id is not None:
        persisted = graph.get_state(config).values
        expected = {
            "run_id": run_id,
            "unit_id": unit_id,
            "attempt_id": attempt_id,
            "input_sha256": input_sha256,
            "executor_id": executor_id,
            "review_assignment_id": review_assignment_id,
            "runtime_graph_version": RUNTIME_GRAPH_VERSION,
            "schema_version": SCHEMA_SEMANTIC_VERSION,
        }
        mismatches = [name for name, value in expected.items() if persisted.get(name) != value]
        if mismatches:
            raise ValueError("BUSINESS_RESUME_BINDING_MISMATCH:" + ",".join(mismatches))
    token = repository.acquire_run_lease(run_id, executor_id)
    if resume_submission_id is None:
        result = graph.invoke({
            "run_id": run_id,
            "unit_id": unit_id,
            "attempt_id": attempt_id,
            "input_sha256": input_sha256,
            "executor_id": executor_id,
            "executor_token": token,
            "review_assignment_id": review_assignment_id,
            "runtime_graph_version": RUNTIME_GRAPH_VERSION,
            "schema_version": SCHEMA_SEMANTIC_VERSION,
        }, config=config, durability="sync")
    else:
        result = graph.invoke(Command(resume={
            "assignment_id": review_assignment_id,
            "submission_id": resume_submission_id,
        }), config=config, durability="sync")
    repository.check_result_use(run_id)
    return _public_result(result)


class ProbeState(TypedDict, total=False):
    run_id: str
    input_value: str
    deterministic_hash: str
    assignment_id: str
    resume_record_id: str
    runtime_graph_version: str


def _connect(path: str | Path) -> sqlite3.Connection:
    connection = sqlite3.connect(str(path), check_same_thread=False, timeout=5)
    connection.execute("PRAGMA journal_mode=WAL")
    connection.execute("PRAGMA synchronous=FULL")
    connection.execute("PRAGMA foreign_keys=ON")
    connection.execute("CREATE TABLE IF NOT EXISTS synthetic_probe_commit (run_id TEXT PRIMARY KEY, input_hash TEXT NOT NULL, assignment_id TEXT NOT NULL)")
    return connection


def build_durable_probe(connection: sqlite3.Connection):
    def compute(state: ProbeState) -> dict[str, Any]:
        digest = canonical_sha256({"run_id": state["run_id"], "input": state["input_value"], "graph": RUNTIME_GRAPH_VERSION})
        assignment_id = "ASSIGN-" + digest[:24]
        connection.execute("INSERT OR IGNORE INTO synthetic_probe_commit(run_id,input_hash,assignment_id) VALUES(?,?,?)",
                           (state["run_id"], digest, assignment_id))
        saved = connection.execute("SELECT input_hash,assignment_id FROM synthetic_probe_commit WHERE run_id=?", (state["run_id"],)).fetchone()
        connection.commit()
        if saved is None or saved[0] != digest:
            raise ValueError("STALE_RUNTIME_RESUME_REJECTED")
        return {"deterministic_hash": digest, "assignment_id": saved[1], "runtime_graph_version": RUNTIME_GRAPH_VERSION}

    def wait_for_review(state: ProbeState) -> dict[str, Any]:
        resume_value = interrupt({"assignment_id": state["assignment_id"], "deterministic_hash": state["deterministic_hash"]})
        if not isinstance(resume_value, dict) or resume_value.get("assignment_id") != state["assignment_id"]:
            raise ValueError("RESUME_ASSIGNMENT_BINDING_MISMATCH")
        return {"resume_record_id": resume_value.get("record_id")}

    def finish(state: ProbeState) -> dict[str, Any]:
        if not state.get("resume_record_id"):
            raise ValueError("REAL_SUBMISSION_RECORD_REQUIRED")
        return {}

    graph = StateGraph(ProbeState)
    graph.add_node("admit_run", compute)
    graph.add_node("score_or_queue_review", wait_for_review)
    graph.add_node("advance_to_reviewed_next_cp", finish)
    graph.add_edge(START, "admit_run")
    graph.add_edge("admit_run", "score_or_queue_review")
    graph.add_edge("score_or_queue_review", "advance_to_reviewed_next_cp")
    graph.add_edge("advance_to_reviewed_next_cp", END)
    return graph.compile(checkpointer=SqliteSaver(connection))


def run_durable_probe(path: str | Path, run_id: str, input_value: str, *, resume_record_id: str | None = None) -> dict[str, Any]:
    connection = _connect(path)
    try:
        graph = build_durable_probe(connection)
        config = {"configurable": {"thread_id": run_id}}
        if resume_record_id is None:
            result = graph.invoke({"run_id": run_id, "input_value": input_value,
                                   "runtime_graph_version": RUNTIME_GRAPH_VERSION}, config=config, durability="sync")
        else:
            assignment = connection.execute("SELECT assignment_id,input_hash FROM synthetic_probe_commit WHERE run_id=?", (run_id,)).fetchone()
            if assignment is None:
                raise ValueError("RUN_NOT_FOUND")
            if canonical_sha256({"run_id": run_id, "input": input_value, "graph": RUNTIME_GRAPH_VERSION}) != assignment[1]:
                raise ValueError("STALE_RUNTIME_RESUME_REJECTED")
            result = graph.invoke(Command(resume={"assignment_id": assignment[0], "record_id": resume_record_id}),
                                  config=config, durability="sync")
        return _public_result(result)
    finally:
        connection.close()


def _public_result(result: dict[str, Any]) -> dict[str, Any]:
    public = {key: value for key, value in result.items() if key != "__interrupt__"}
    if "__interrupt__" in result:
        interruptions = []
        for item in result["__interrupt__"]:
            if not hasattr(item, "value") or not hasattr(item, "id"):
                raise ValueError("UNKNOWN_INTERRUPT_SERIALIZATION")
            interruptions.append({"id": item.id, "value": item.value})
        public["__interrupt__"] = interruptions
    encoded = json.dumps(public, ensure_ascii=False, allow_nan=False)
    return json.loads(encoded)


def probe_receipt(path: str | Path, run_id: str) -> dict[str, Any]:
    connection = _connect(path)
    try:
        row = connection.execute("SELECT input_hash,assignment_id FROM synthetic_probe_commit WHERE run_id=?", (run_id,)).fetchone()
        count = connection.execute("SELECT COUNT(*) FROM synthetic_probe_commit WHERE run_id=?", (run_id,)).fetchone()[0]
        if row is None:
            raise ValueError("RUN_NOT_FOUND")
        return {"run_id": run_id, "deterministic_hash": row[0], "assignment_id": row[1], "commit_count": count}
    finally:
        connection.close()
