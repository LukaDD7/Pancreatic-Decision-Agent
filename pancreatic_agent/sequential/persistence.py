from __future__ import annotations

import hashlib
import json
import math
import os
import secrets
import sqlite3
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from pancreatic_agent.contracts.pdac_v21 import SCHEMA_SEMANTIC_VERSION
from pancreatic_agent.contracts.pdac_v21.common import ArtifactRef

from .contracts import canonical_json, canonical_sha256, validate_stage_result
from .graphs import RUNTIME_GRAPH_VERSION
from .replay import QUALIFICATION_VERSION, object_ref, release_episode, require_current_review


class PersistenceError(RuntimeError):
    pass


class RevisionConflict(PersistenceError):
    pass


class LeaseConflict(PersistenceError):
    pass


class BindingMismatch(PersistenceError):
    pass


class ModelInvocationUnresolved(PersistenceError):
    pass


@dataclass(frozen=True)
class AttemptKey:
    run_id: str
    unit_id: str
    attempt_id: str
    input_sha256: str
    runtime_graph_version: str = RUNTIME_GRAPH_VERSION
    schema_version: str = SCHEMA_SEMANTIC_VERSION

    @property
    def stable_key(self) -> str:
        return canonical_sha256(self.__dict__)


@dataclass(frozen=True)
class AttemptLease:
    lease_id: str
    key: AttemptKey
    expected_revision: int
    executor_token: str


@dataclass(frozen=True)
class CommitReceipt:
    commit_id: str
    run_id: str
    unit_id: str
    attempt_id: str
    result_sha256: str
    run_revision: int
    duplicate: bool


@dataclass(frozen=True)
class AccessContext:
    patient_id: str
    purpose: str
    allowed_artifact_ids: frozenset[str]
    run_id: str | None = None


SCHEMA = """
CREATE TABLE IF NOT EXISTS runs (
    run_id TEXT PRIMARY KEY,
    patient_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    revision INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL,
    runtime_graph_version TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    executor_id TEXT,
    executor_token TEXT,
    lease_expires_at REAL,
    max_model_requests INTEGER NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS run_authorizations (
    run_id TEXT PRIMARY KEY REFERENCES runs(run_id),
    grant_id TEXT NOT NULL UNIQUE,
    scope TEXT NOT NULL,
    expires_at REAL NOT NULL,
    revoked INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS authorized_requests (
    run_id TEXT NOT NULL REFERENCES run_authorizations(run_id),
    request_sha256 TEXT NOT NULL,
    namespace TEXT NOT NULL,
    releases TEXT NOT NULL,
    PRIMARY KEY(run_id, request_sha256, namespace)
);
CREATE TABLE IF NOT EXISTS stage_attempts (
    attempt_key TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    unit_id TEXT NOT NULL,
    attempt_id TEXT NOT NULL,
    input_sha256 TEXT NOT NULL,
    runtime_graph_version TEXT NOT NULL,
    schema_version TEXT NOT NULL,
    lease_id TEXT NOT NULL UNIQUE,
    status TEXT NOT NULL,
    expected_revision INTEGER NOT NULL,
    result_json TEXT,
    result_sha256 TEXT,
    commit_id TEXT,
    UNIQUE(run_id, unit_id, attempt_id)
);
CREATE TABLE IF NOT EXISTS model_invocations (
    invocation_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    request_sha256 TEXT NOT NULL,
    cache_namespace TEXT NOT NULL,
    status TEXT NOT NULL,
    http_attempt_count INTEGER NOT NULL DEFAULT 0,
    usage_json TEXT,
    result_json TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS artifact_index (
    artifact_id TEXT NOT NULL,
    revision_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    hash_domain TEXT NOT NULL,
    media_type TEXT NOT NULL,
    relative_path TEXT NOT NULL UNIQUE,
    patient_id TEXT NOT NULL,
    purpose TEXT NOT NULL,
    registered_at TEXT NOT NULL,
    PRIMARY KEY(artifact_id, revision_id, sha256)
);
CREATE TABLE IF NOT EXISTS artifact_run_bindings (
    artifact_id TEXT NOT NULL, revision_id TEXT NOT NULL, sha256 TEXT NOT NULL,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    PRIMARY KEY(artifact_id, revision_id, sha256, run_id)
);
CREATE TABLE IF NOT EXISTS review_assignments (
    assignment_id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES runs(run_id),
    patient_id TEXT NOT NULL,
    revision INTEGER NOT NULL,
    checkpoint_ref_json TEXT NOT NULL,
    packet_sha256 TEXT NOT NULL,
    questionnaire_sha256 TEXT NOT NULL,
    clinical_content_sha256 TEXT NOT NULL,
    status TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS review_submissions (
    submission_id TEXT PRIMARY KEY,
    assignment_id TEXT NOT NULL REFERENCES review_assignments(assignment_id),
    assignment_revision INTEGER NOT NULL,
    submission_version INTEGER NOT NULL,
    payload_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(assignment_id, submission_version)
);
CREATE TABLE IF NOT EXISTS audit_events (
    event_id TEXT PRIMARY KEY,
    run_id TEXT,
    event_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    created_at TEXT NOT NULL
);
"""


def utc_now() -> str:
    return datetime.now(UTC).isoformat()


def _json(value: Any) -> str:
    if isinstance(value, BaseModel):
        return canonical_json(value.model_dump(mode="json"))
    return canonical_json(value)


def _result_refs(result: BaseModel) -> tuple[ArtifactRef, ...]:
    refs = list(result.partial_refs)
    for name in ("output_ref", "receipt_ref", "assignment_ref", "error_ref", "invocation_ref"):
        value = getattr(result, name, None)
        if value is not None:
            refs.append(value)
    return tuple(refs)


class ArtifactRepository:
    def __init__(self, root: str | Path):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        os.chmod(self.root, 0o700)

    def _path(self, ref: ArtifactRef) -> Path:
        suffix = ".json" if ref.media_type == "application/json" else ".bin"
        return self.root / ref.artifact_id / ref.revision_id / (ref.sha256 + suffix)

    def put_immutable(self, value: BaseModel | dict[str, Any] | bytes, *, artifact_id: str,
                      revision_id: str, media_type: str = "application/json") -> ArtifactRef:
        if isinstance(value, bytes):
            payload = value
            domain = "BYTE_SHA256"
            media_type = media_type if media_type != "application/json" else "application/octet-stream"
        else:
            payload = _json(value).encode("utf-8")
            domain = "CANONICAL_JSON_SHA256"
        digest = hashlib.sha256(payload).hexdigest()
        ref = ArtifactRef(artifact_id=artifact_id, revision_id=revision_id, sha256=digest,
                          hash_domain=domain, media_type=media_type)
        path = self._path(ref)
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        temporary = path.with_name("." + secrets.token_hex(16) + ".tmp")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(payload)
                stream.flush()
                os.fsync(stream.fileno())
            if path.exists():
                if hashlib.sha256(path.read_bytes()).hexdigest() != digest:
                    raise PersistenceError("IMMUTABLE_ARTIFACT_COLLISION")
                temporary.unlink()
            else:
                os.replace(temporary, path)
                self._fsync_directory(path.parent)
        finally:
            if temporary.exists():
                temporary.unlink()
        return ref

    def read(self, ref: ArtifactRef, access: AccessContext | None = None,
             ledger: RunRepository | None = None) -> bytes:
        if access is not None:
            if ref.artifact_id not in access.allowed_artifact_ids:
                raise PermissionError("ARTIFACT_NOT_IN_TASK_ALLOWLIST")
            if ledger is None:
                raise PermissionError("ACCESS_RECEIPT_LEDGER_REQUIRED")
            ledger.authorize_artifact(ref, access)
        path = self._path(ref)
        payload = path.read_bytes()
        if hashlib.sha256(payload).hexdigest() != ref.sha256:
            raise BindingMismatch("ARTIFACT_HASH_MISMATCH")
        return payload

    def exists(self, ref: ArtifactRef) -> bool:
        path = self._path(ref)
        return path.is_file() and hashlib.sha256(path.read_bytes()).hexdigest() == ref.sha256

    @staticmethod
    def _fsync_directory(path: Path) -> None:
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


EPISODE_DEVELOPMENT_BUDGET_ID = "episode-development"


class RunRepository:
    def __init__(self, database: str | Path, artifacts: ArtifactRepository, *, read_only: bool = False):
        self.database = Path(database)
        self.artifacts = artifacts
        location = self.database.resolve().as_uri() + "?mode=ro" if read_only else str(self.database)
        self.connection = sqlite3.connect(location, uri=read_only, timeout=5, isolation_level=None, check_same_thread=False)
        self.connection.row_factory = sqlite3.Row
        if read_only:
            return
        self.connection.execute("PRAGMA journal_mode=WAL")
        self.connection.execute("PRAGMA synchronous=FULL")
        self.connection.execute("PRAGMA foreign_keys=ON")
        self.connection.execute("PRAGMA busy_timeout=5000")
        self.connection.executescript(SCHEMA)

    def close(self) -> None:
        self.connection.close()

    def _transaction(self):
        return _Transaction(self.connection)

    def create_run(self, run_id: str, patient_id: str, purpose: str, *, max_model_requests: int,
                   runtime_graph_version: str = RUNTIME_GRAPH_VERSION,
                   schema_version: str = SCHEMA_SEMANTIC_VERSION) -> None:
        with self._transaction():
            self.connection.execute("INSERT INTO runs(run_id,patient_id,purpose,status,runtime_graph_version,schema_version,max_model_requests,created_at) VALUES(?,?,?,'PLANNED',?,?,?,?)",
                                    (run_id, patient_id, purpose, runtime_graph_version, schema_version, max_model_requests, utc_now()))
            self._audit_locked(run_id, "RUN_PLANNED", {"patient_id": patient_id, "purpose": purpose}, secrets.token_hex(16))

    def ensure_run(self, run_id: str, patient_id: str, purpose: str, *, max_model_requests: int,
                   runtime_graph_version: str = RUNTIME_GRAPH_VERSION,
                   schema_version: str = SCHEMA_SEMANTIC_VERSION) -> bool:
        with self._transaction():
            existing = self.connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
            if existing is None:
                self.connection.execute("INSERT INTO runs(run_id,patient_id,purpose,status,runtime_graph_version,schema_version,max_model_requests,created_at) VALUES(?,?,?,'PLANNED',?,?,?,?)",
                                        (run_id, patient_id, purpose, runtime_graph_version, schema_version, max_model_requests, utc_now()))
                self._audit_locked(run_id, "RUN_PLANNED", {"patient_id": patient_id, "purpose": purpose}, secrets.token_hex(16))
                return True
            expected = (patient_id, purpose, max_model_requests, runtime_graph_version, schema_version)
            actual = tuple(existing[name] for name in ("patient_id", "purpose", "max_model_requests", "runtime_graph_version", "schema_version"))
            if actual != expected:
                raise BindingMismatch("EXISTING_RUN_CONFIGURATION_MISMATCH")
            return False

    def acquire_run_lease(self, run_id: str, executor_id: str, *, ttl_seconds: float = 60) -> str:
        token = secrets.token_hex(24)
        with self._transaction():
            row = self._run_locked(run_id)
            now = time.time()
            if row["executor_id"] and row["lease_expires_at"] > now and row["executor_id"] != executor_id:
                raise LeaseConflict("ACTIVE_RUN_EXECUTOR_EXISTS")
            self.connection.execute("UPDATE runs SET executor_id=?,executor_token=?,lease_expires_at=?,status='RUNNING' WHERE run_id=?",
                                    (executor_id, token, now + ttl_seconds, run_id))
            self._audit_locked(run_id, "RUN_LEASE_ACQUIRED", {"executor_id": executor_id}, secrets.token_hex(16))
        return token

    def _check_executor(self, run_id: str, token: str) -> sqlite3.Row:
        row = self._run_locked(run_id)
        if row["executor_token"] != token or row["lease_expires_at"] <= time.time():
            raise LeaseConflict("RUN_LEASE_INVALID_OR_EXPIRED")
        return row

    def claim_attempt(self, key: AttemptKey, expected_revision: int, *, executor_token: str) -> AttemptLease:
        with self._transaction():
            row = self._check_executor(key.run_id, executor_token)
            if row["revision"] != expected_revision:
                raise RevisionConflict("RUN_REVISION_CONFLICT")
            if row["runtime_graph_version"] != key.runtime_graph_version or row["schema_version"] != key.schema_version:
                raise BindingMismatch("STALE_GRAPH_OR_SCHEMA_VERSION")
            existing = self.connection.execute("SELECT * FROM stage_attempts WHERE attempt_key=?", (key.stable_key,)).fetchone()
            if existing is not None:
                if existing["status"] == "COMMITTED":
                    raise RevisionConflict("ATTEMPT_ALREADY_COMMITTED")
                raise LeaseConflict("ATTEMPT_ALREADY_CLAIMED")
            lease_id = secrets.token_hex(24)
            self.connection.execute("INSERT INTO stage_attempts(attempt_key,run_id,unit_id,attempt_id,input_sha256,runtime_graph_version,schema_version,lease_id,status,expected_revision) VALUES(?,?,?,?,?,?,?,?,'CLAIMED',?)",
                                    (key.stable_key, key.run_id, key.unit_id, key.attempt_id, key.input_sha256,
                                     key.runtime_graph_version, key.schema_version, lease_id, expected_revision))
            self._audit_locked(key.run_id, "ATTEMPT_CLAIMED", key.__dict__, lease_id)
            return AttemptLease(lease_id, key, expected_revision, executor_token)

    def committed_for_attempt(self, key: AttemptKey) -> dict[str, Any] | None:
        self.check_result_use(key.run_id)
        row = self.connection.execute("SELECT result_json,result_sha256,commit_id FROM stage_attempts WHERE attempt_key=? AND status='COMMITTED'",
                                      (key.stable_key,)).fetchone()
        if row is None:
            row = self.connection.execute("SELECT result_json,result_sha256,commit_id FROM stage_attempts WHERE run_id=? AND unit_id=? AND attempt_id=? AND input_sha256=? AND status='COMMITTED'",
                                          (key.run_id, key.unit_id, key.attempt_id, key.input_sha256)).fetchone()
            if row is not None:
                attempt = self.connection.execute("SELECT runtime_graph_version,schema_version FROM stage_attempts WHERE commit_id=?", (row["commit_id"],)).fetchone()
                if attempt["runtime_graph_version"] != key.runtime_graph_version or attempt["schema_version"] != key.schema_version:
                    raise BindingMismatch("STALE_COMMITTED_RESULT")
        return dict(row) if row is not None else None

    def commit_result(self, lease: AttemptLease, value: BaseModel | dict[str, Any], *,
                      idempotency_key: str, artifact_metadata: dict[str, tuple[str, str]] | None = None) -> CommitReceipt:
        result = validate_stage_result(value.model_dump(mode="json") if isinstance(value, BaseModel) else value)
        result_json = _json(result)
        result_hash = hashlib.sha256(result_json.encode("utf-8")).hexdigest()
        with self._transaction():
            self.check_result_use(lease.key.run_id)
            previous = self.connection.execute("SELECT payload_json,payload_sha256 FROM audit_events WHERE event_id=? AND event_type='STAGE_COMMITTED'",
                                               (idempotency_key,)).fetchone()
            if previous is not None:
                if previous["payload_sha256"] != result_hash:
                    raise RevisionConflict("IDEMPOTENCY_KEY_REUSED_WITH_DIFFERENT_RESULT")
                duplicate_receipt = dict(json.loads(previous["payload_json"])["receipt"])
                duplicate_receipt.pop("duplicate", None)
                return CommitReceipt(**duplicate_receipt, duplicate=True)
            run = self._check_executor(lease.key.run_id, lease.executor_token)
            attempt = self.connection.execute("SELECT * FROM stage_attempts WHERE lease_id=?", (lease.lease_id,)).fetchone()
            if attempt is None or attempt["status"] != "CLAIMED":
                raise LeaseConflict("ATTEMPT_LEASE_INVALID")
            self._check_attempt_binding(lease, attempt)
            result_identity = (result.run_id, result.unit_id, result.attempt_id, result.input_sha256)
            expected_identity = (lease.key.run_id, lease.key.unit_id, lease.key.attempt_id, lease.key.input_sha256)
            if result_identity != expected_identity:
                raise BindingMismatch("STAGE_RESULT_DOES_NOT_BELONG_TO_CURRENT_ATTEMPT")
            if run["revision"] != lease.expected_revision:
                raise RevisionConflict("RUN_REVISION_CONFLICT")
            refs = _result_refs(result)
            for ref in refs:
                if not self.artifacts.exists(ref):
                    raise BindingMismatch("COMMITTED_ARTIFACT_MISSING_OR_HASH_MISMATCH")
            new_revision = run["revision"] + 1
            updated = self.connection.execute("UPDATE runs SET revision=?,status='RUNNING' WHERE run_id=? AND revision=?",
                                              (new_revision, lease.key.run_id, lease.expected_revision))
            if updated.rowcount != 1:
                raise RevisionConflict("RUN_COMPARE_AND_SWAP_FAILED")
            for ref in refs:
                patient_id, purpose = (artifact_metadata or {}).get(ref.artifact_id, (run["patient_id"], run["purpose"]))
                if patient_id != run["patient_id"] or purpose != run["purpose"]:
                    raise BindingMismatch("ARTIFACT_PATIENT_OR_PURPOSE_MISMATCH")
                self._register_artifact_locked(ref, patient_id, purpose, lease.key.run_id)
            committed_receipt = CommitReceipt(idempotency_key, lease.key.run_id, lease.key.unit_id,
                                              lease.key.attempt_id, result_hash, new_revision, False)
            self.connection.execute("UPDATE stage_attempts SET status='COMMITTED',result_json=?,result_sha256=?,commit_id=? WHERE lease_id=?",
                                    (result_json, result_hash, idempotency_key, lease.lease_id))
            self._audit_locked(lease.key.run_id, "STAGE_COMMITTED",
                               {"result": json.loads(result_json), "receipt": committed_receipt.__dict__}, idempotency_key,
                               payload_sha256=result_hash)
            return committed_receipt

    def _check_attempt_binding(self, lease: AttemptLease, attempt: sqlite3.Row) -> None:
        key = lease.key
        expected = (key.run_id, key.unit_id, key.attempt_id, key.input_sha256)
        actual = tuple(attempt[name] for name in ("run_id", "unit_id", "attempt_id", "input_sha256"))
        if expected != actual or attempt["attempt_key"] != key.stable_key:
            raise BindingMismatch("ATTEMPT_IDENTITY_BINDING_MISMATCH")
        if key.runtime_graph_version != attempt["runtime_graph_version"] or key.schema_version != attempt["schema_version"]:
            raise BindingMismatch("ATTEMPT_VERSION_BINDING_MISMATCH")

    def _register_artifact_locked(self, ref: ArtifactRef, patient_id: str, purpose: str, run_id: str) -> None:
        path = self.artifacts._path(ref)
        self.connection.execute("INSERT OR IGNORE INTO artifact_index(artifact_id,revision_id,sha256,hash_domain,media_type,relative_path,patient_id,purpose,registered_at) VALUES(?,?,?,?,?,?,?,?,?)",
                                (ref.artifact_id, ref.revision_id, ref.sha256, ref.hash_domain, ref.media_type,
                                 str(path.relative_to(self.artifacts.root)), patient_id, purpose, utc_now()))

        self.connection.execute("INSERT OR IGNORE INTO artifact_run_bindings VALUES(?,?,?,?)",
            (ref.artifact_id, ref.revision_id, ref.sha256, run_id))

    def register_artifact(self, run_id: str, ref: ArtifactRef, *, unique_revision=False) -> None:
        with self._transaction():
            run = self._run_locked(run_id)
            if unique_revision:
                self.current_run_authorization(run_id)
                if self.connection.execute(
                    "SELECT 1 FROM artifact_run_bindings WHERE run_id=? AND artifact_id=? AND revision_id=? AND sha256<>?",
                    (run_id, ref.artifact_id, ref.revision_id, ref.sha256)).fetchone():
                    raise RevisionConflict("RUN_ARTIFACT_REVISION_ALREADY_COMMITTED")
            if not self.artifacts.exists(ref):
                raise BindingMismatch("ARTIFACT_NOT_DURABLE")
            self._register_artifact_locked(ref, run["patient_id"], run["purpose"], run_id)
            self._audit_locked(run_id, "ARTIFACT_REGISTERED", ref.model_dump(mode="json"), secrets.token_hex(16))

    def read_registered_json_revision(self, access: AccessContext, artifact_id: str, revision_id: str):
        """Resolve an immutable completed step from the original run ledger."""
        rows = self.connection.execute(
            "SELECT sha256 FROM artifact_run_bindings WHERE run_id=? AND artifact_id=? AND revision_id=?",
            (access.run_id, artifact_id, revision_id)).fetchall()
        if len(rows) != 1:
            raise BindingMismatch("UNIQUE_REGISTERED_RUN_ARTIFACT_REQUIRED")
        ref = ArtifactRef(artifact_id=artifact_id, revision_id=revision_id, sha256=rows[0]["sha256"],
                          hash_domain="CANONICAL_JSON_SHA256", media_type="application/json")
        return json.loads(self.artifacts.read(ref, access, self))

    def authorize_artifact(self, ref: ArtifactRef, access: AccessContext) -> None:
        row = self.connection.execute("SELECT patient_id,purpose FROM artifact_index WHERE artifact_id=? AND revision_id=? AND sha256=?",
                                      (ref.artifact_id, ref.revision_id, ref.sha256)).fetchone()
        if row is None or row["patient_id"] != access.patient_id or row["purpose"] != access.purpose:
            raise PermissionError("ARTIFACT_ACCESS_DENIED")
        owners = {item[0] for item in self.connection.execute(
            "SELECT run_id FROM artifact_run_bindings WHERE artifact_id=? AND revision_id=? AND sha256=?",
            (ref.artifact_id, ref.revision_id, ref.sha256))}
        if not owners or (access.run_id is not None and access.run_id not in owners):
            raise PermissionError("ARTIFACT_RUN_PROVENANCE_REQUIRED")
        for owner in ({access.run_id} if access.run_id is not None else owners):
            self.check_result_use(owner)
        self._audit(None, "ARTIFACT_READ", {"patient_id": access.patient_id, "artifact_id": ref.artifact_id, "sha256": ref.sha256, "purpose": access.purpose})

    def authorize_model_invocation(self, run_id: str, patient_id: str, purpose: str) -> None:
        run = self._run_locked(run_id)
        if run["patient_id"] != patient_id or run["purpose"] != purpose:
            raise BindingMismatch("MODEL_CONTEXT_PATIENT_OR_PURPOSE_MISMATCH")

    def run_purpose(self, run_id: str) -> str:
        return self._run_locked(run_id)["purpose"]

    def grant_model_run(self, context, *, episode_id, releases, model, output_contracts, expires_at,
                        authorized_by, provider_profile, config_hash, comparison_context=None):
        """Coordinator entry point. A run has one immutable scope and cannot be re-granted."""
        refs = list(releases)
        if (not refs or not output_contracts or not authorized_by or not episode_id or not model
                or not provider_profile or not isinstance(expires_at, (float, int)) or not math.isfinite(expires_at) or expires_at <= time.time()):
            raise BindingMismatch("INVALID_RUN_AUTHORIZATION")
        purposes = {r.purpose for r in refs}
        if len(purposes) != 1 or any(r.patient_id != context.patient_id for r in refs):
            raise BindingMismatch("RUN_RELEASE_PATIENT_OR_PURPOSE_MISMATCH")
        if any(release_episode(r) != episode_id for r in refs):
            raise BindingMismatch("RUN_RELEASE_EPISODE_MISMATCH")
        purpose = refs[0].purpose
        if purpose == "MODEL_FORMAL":
            if context.purpose == "D_evo":
                raise BindingMismatch("RUN_RELEASE_PURPOSE_NOT_PERMITTED")
            for release in refs:
                require_current_review(release, purpose)
        elif purpose != "MODEL_DEVELOPMENT" or context.purpose not in ("D_evo", "D_accept"):
            raise BindingMismatch("RUN_RELEASE_PURPOSE_NOT_PERMITTED")
        if any(r.packet_status not in {"DRAFT", "REVIEW_REQUIRED", "RELEASED"} for r in refs):
            raise BindingMismatch("RUN_RELEASE_STATUS_NOT_PERMITTED")
        releases_by_cp = {r.checkpoint_ref.artifact_id: object_ref(r).sha256 for r in refs}
        if len(releases_by_cp) != len(refs):
            raise BindingMismatch("AMBIGUOUS_RUN_CHECKPOINT_RELEASE")
        if comparison_context is not None:
            original = context.model_dump(exclude={"condition", "cache_namespace"})
            if (comparison_context.model_dump(exclude={"condition", "cache_namespace"}) != original
                    or comparison_context.condition not in {context.condition + "-DECISION-MEDIATED",
                                                            context.condition + "-DECISION-AUGMENTED"}
                    or purpose != "MODEL_DEVELOPMENT"):
                raise BindingMismatch("INVALID_DECISION_COMPARISON_SCOPE")
        scope = {"comparison": comparison_context.model_dump(mode="json") if comparison_context else None,
                 "context": context.model_dump(mode="json"), "episode_id": episode_id, "model": model,
                 "provider_profile": provider_profile, "purpose": purpose, "policy": QUALIFICATION_VERSION,
                 "contracts": sorted(set(output_contracts)), "releases": releases_by_cp,
                 "authorized_by": authorized_by, "config_hash": config_hash,
                 "ledger": canonical_sha256(str(self.database.resolve()))}
        with self._transaction():
            self.authorize_model_invocation(context.run_id, context.patient_id, context.purpose)
            if (self.connection.execute("SELECT 1 FROM model_invocations WHERE run_id=?", (context.run_id,)).fetchone()
                    or self.connection.execute("SELECT 1 FROM stage_attempts WHERE run_id=?", (context.run_id,)).fetchone()):
                raise BindingMismatch("CANNOT_AUTHORIZE_HISTORICAL_RUN")
            if self.has_run_authorization(context.run_id):
                raise BindingMismatch("RUN_AUTHORIZATION_ALREADY_ISSUED")
            grant = secrets.token_hex(24)
            self.connection.execute("INSERT INTO run_authorizations VALUES(?,?,?,?,0)",
                                    (context.run_id, grant, _json(scope), expires_at))
            self._audit_locked(context.run_id, "RUN_AUTHORIZED", {"grant": grant, "scope_sha256": canonical_sha256(scope),
                                "expires_at": expires_at}, grant)
        return grant

    def grant_source_construction_run(self, context, *, sources, model, output_contracts,
                                      expires_at, authorized_by, provider_profile, config_hash):
        """Development source construction before CPs exist; never a research release.

        The trusted ingress binds authorized, deidentified source bytes. This
        scope cannot be consumed by check_release_scope or formal replay.
        """
        refs = list(sources)
        required = {"source_handle", "patient_alias", "body_sha256", "source_version",
                    "deidentification_receipt_sha256", "authorization_basis"}
        development = context.budget_id == EPISODE_DEVELOPMENT_BUDGET_ID
        valid_expiry = (development and expires_at is None) or (
            isinstance(expires_at, (float, int)) and math.isfinite(expires_at) and expires_at > time.time()
        )
        if (context.purpose != "D_evo" or context.condition != "EPISODE_CONSTRUCTION_RETROSPECTIVE"
                or not refs or not authorized_by or not model or not output_contracts
                or not valid_expiry
                or any(not required <= r.keys() or any(not r[k] for k in required)
                       or r["patient_alias"] != context.patient_id for r in refs)
                or len({r["source_handle"] for r in refs}) != len(refs)
                or any(not c.startswith(("EPISODE11_", "EPISODE12_")) for c in output_contracts)):
            raise BindingMismatch("INVALID_SOURCE_CONSTRUCTION_AUTHORIZATION")
        scope = {"comparison":None, "context":context.model_dump(mode="json"),
                 "episode_id":None, "model":model, "provider_profile":provider_profile,
                 "purpose":"SOURCE_CONSTRUCTION_RETROSPECTIVE", "policy":QUALIFICATION_VERSION,
                 "contracts":sorted(set(output_contracts)), "releases":{},
                 "sources":refs, "source_scope_sha256":canonical_sha256(refs),
                 "authorized_by":authorized_by, "config_hash":config_hash,
                 "ledger":canonical_sha256(str(self.database.resolve()))}
        with self._transaction():
            self.authorize_model_invocation(context.run_id, context.patient_id, context.purpose)
            if self.has_run_authorization(context.run_id) or self.connection.execute(
                    "SELECT 1 FROM model_invocations WHERE run_id=?", (context.run_id,)).fetchone():
                raise BindingMismatch("CANNOT_REAUTHORIZE_SOURCE_RUN")
            grant = secrets.token_hex(24)
            self.connection.execute("INSERT INTO run_authorizations VALUES(?,?,?,?,0)",
                                    (context.run_id, grant, _json(scope), math.inf if expires_at is None else expires_at))
            self._audit_locked(context.run_id, "SOURCE_CONSTRUCTION_AUTHORIZED",
                               {"scope_sha256":canonical_sha256(scope), "expires_at":expires_at}, grant)
        return grant

    def check_source_construction_scope(self, context, sources, model, provider_profile, config_hash):
        grant, scope = self.current_run_authorization(context.run_id)
        if (scope["purpose"] != "SOURCE_CONSTRUCTION_RETROSPECTIVE"
                or scope["context"] != context.model_dump(mode="json")
                or scope["model"] != model or scope["provider_profile"] != provider_profile
                or scope["source_scope_sha256"] != canonical_sha256(list(sources))
                or scope["config_hash"] != config_hash):
            raise BindingMismatch("SOURCE_CONSTRUCTION_SCOPE_CHANGED")
        return grant, scope

    def bind_source_construction_request(self, request, context, sources, provider_profile, config_hash):
        with self._transaction():
            grant, scope = self.check_source_construction_scope(
                context, sources, request.model, provider_profile, config_hash)
            if request.output_contract not in scope["contracts"]:
                raise BindingMismatch("RUN_REQUEST_CONTRACT_OUTSIDE_SCOPE")
            self.connection.execute("INSERT OR IGNORE INTO authorized_requests VALUES(?,?,?,?)",
                (context.run_id, canonical_sha256(request.model_dump(mode="json")),
                 context.cache_namespace + "-" + grant, scope["source_scope_sha256"]))

    def has_run_authorization(self, run_id):
        return self.connection.execute("SELECT 1 FROM run_authorizations WHERE run_id=?", (run_id,)).fetchone() is not None

    def revoke_model_run(self, run_id, grant_id):
        with self._transaction():
            changed = self.connection.execute("UPDATE run_authorizations SET revoked=1 WHERE run_id=? AND grant_id=? AND revoked=0",
                                              (run_id, grant_id)).rowcount
            if changed != 1:
                raise BindingMismatch("ACTIVE_RUN_AUTHORIZATION_NOT_FOUND")
            self._audit_locked(run_id, "RUN_AUTHORIZATION_REVOKED", {"grant": grant_id}, grant_id + ":revoke")

    def current_run_authorization(self, run_id):
        row = self.connection.execute("SELECT * FROM run_authorizations WHERE run_id=?", (run_id,)).fetchone()
        if row is None or row["revoked"] or row["expires_at"] <= time.time():
            raise BindingMismatch("RUN_AUTHORIZATION_MISSING_EXPIRED_OR_REVOKED")
        scope = json.loads(row["scope"])
        if scope.get("ledger") != canonical_sha256(str(self.database.resolve())):
            raise BindingMismatch("ORIGINAL_AUTHORIZATION_LEDGER_REQUIRED")
        if scope["policy"] != QUALIFICATION_VERSION:
            raise BindingMismatch("RUN_AUTHORIZATION_POLICY_CHANGED")
        self.authorize_model_invocation(run_id, scope["context"]["patient_id"], scope["context"]["purpose"])
        return row["grant_id"], scope

    def check_result_use(self, run_id):
        """Historical artifacts remain readable offline. Live use of model runs requires a grant."""
        if self.has_run_authorization(run_id) or self.connection.execute(
                "SELECT 1 FROM model_invocations WHERE run_id=? LIMIT 1", (run_id,)).fetchone():
            self.current_run_authorization(run_id)

    def verify_model_result(self, request, result, context):
        grant, _ = self.current_run_authorization(context.run_id)
        digest = canonical_sha256(request.model_dump(mode="json"))
        namespace = context.cache_namespace + "-" + grant
        self.validate_request_use(context.run_id, digest, namespace)
        row = self.connection.execute(
            "SELECT result_json FROM model_invocations WHERE run_id=? AND invocation_id=? AND request_sha256=? AND cache_namespace=?",
            (context.run_id, result.invocation_id, digest, namespace)).fetchone()
        if row is None or not row["result_json"]:
            raise BindingMismatch("MODEL_RESULT_PROVENANCE_MISSING")
        saved = json.loads(row["result_json"])
        actual = result.model_dump(mode="json")
        for flag in ("cache_hit", "provider_invocation_occurred"):
            actual.pop(flag)
            saved.pop(flag)
        if actual != saved:
            raise BindingMismatch("MODEL_RESULT_PROVENANCE_CHANGED")

    def check_release_scope(self, context, episode_id, releases, model, provider_profile):
        grant, scope = self.current_run_authorization(context.run_id)
        if (context.model_dump(mode="json") not in (scope["context"], scope.get("comparison")) or scope["model"] != model
                or scope["provider_profile"] != provider_profile or scope["episode_id"] != episode_id or not releases):
            raise BindingMismatch("RUN_AUTHORIZATION_SCOPE_MISMATCH")
        for release in releases:
            if (release.patient_id != context.patient_id or release.purpose != scope["purpose"]
                    or scope["releases"].get(release.checkpoint_ref.artifact_id) != object_ref(release).sha256):
                raise BindingMismatch("RUN_AUTHORIZATION_RELEASE_CHANGED")
        return grant, scope

    def bind_model_request(self, request, context, episode_id, releases, provider_profile):
        """Called only by trusted prompt builders after projection, including every repair/tool turn."""
        with self._transaction():
            grant, scope = self.check_release_scope(context, episode_id, releases, request.model, provider_profile)
            if (request.output_contract not in scope["contracts"] or
                    (context.model_dump(mode="json") == scope.get("comparison") and
                     request.output_contract not in {"PDAC21_DECISION_CANDIDATE_V1", "PDAC21_DECISION_CANDIDATE_V2"})):
                raise BindingMismatch("RUN_REQUEST_CONTRACT_OUTSIDE_SCOPE")
            digest = canonical_sha256(request.model_dump(mode="json"))
            namespace = context.cache_namespace + "-" + grant
            members = _json(sorted(r.content_sha256 for r in releases))
            self.connection.execute("INSERT OR IGNORE INTO authorized_requests VALUES(?,?,?,?)",
                                    (context.run_id, digest, namespace, members))
            stored = self.connection.execute("SELECT releases FROM authorized_requests WHERE run_id=? AND request_sha256=? AND namespace=?",
                                             (context.run_id, digest, namespace)).fetchone()
            if stored["releases"] != members:
                raise BindingMismatch("REQUEST_RELEASE_BINDING_CHANGED")

    def validate_request_use(self, run_id, digest, namespace):
        grant, scope = self.current_run_authorization(run_id)
        namespaces = {ctx["cache_namespace"] + "-" + grant for ctx in (scope["context"], scope.get("comparison")) if ctx}
        if namespace not in namespaces or not self.connection.execute(
                "SELECT 1 FROM authorized_requests WHERE run_id=? AND request_sha256=? AND namespace=?",
                (run_id, digest, namespace)).fetchone():
            raise BindingMismatch("FINAL_REQUEST_NOT_BOUND_TO_RUN")

    def begin_model_invocation(self, run_id: str, invocation_id: str, request_sha256: str, cache_namespace: str) -> str:
        with self._transaction():
            self.validate_request_use(run_id, request_sha256, cache_namespace)
            existing = self.connection.execute(
                "SELECT status FROM model_invocations WHERE run_id=? AND request_sha256=? AND cache_namespace=?",
                (run_id, request_sha256, cache_namespace)).fetchall()
            if any(row["status"] == "SUCCESS" for row in existing):
                return "SUCCESS"
            unresolved = next((row["status"] for row in existing
                               if row["status"] in {"IN_FLIGHT", "EXTERNAL_OUTCOME_UNKNOWN"}), None)
            if unresolved is not None:
                raise ModelInvocationUnresolved("MODEL_INVOCATION_UNRESOLVED:" + unresolved)
            now = utc_now()
            self.connection.execute("INSERT INTO model_invocations(invocation_id,run_id,request_sha256,cache_namespace,status,created_at,updated_at) VALUES(?,?,?,?,'IN_FLIGHT',?,?)",
                                    (invocation_id, run_id, request_sha256, cache_namespace, now, now))
            self._audit_locked(run_id, "MODEL_INVOCATION_STARTED", {"invocation_id": invocation_id, "request_sha256": request_sha256, "cache_namespace": cache_namespace}, invocation_id + ":start")
            return "STARTED"

    def successful_model_result(self, run_id: str, request_sha256: str, cache_namespace: str) -> dict[str, Any] | None:
        self.validate_request_use(run_id, request_sha256, cache_namespace)
        row = self.connection.execute("SELECT result_json FROM model_invocations WHERE run_id=? AND request_sha256=? AND cache_namespace=? AND status='SUCCESS' ORDER BY created_at LIMIT 1",
                                      (run_id, request_sha256, cache_namespace)).fetchone()
        return json.loads(row["result_json"]) if row is not None else None

    def reserve_http_attempt(self, invocation_id: str) -> int:
        with self._transaction():
            invocation = self.connection.execute("SELECT * FROM model_invocations WHERE invocation_id=?", (invocation_id,)).fetchone()
            if invocation is None or invocation["status"] != "IN_FLIGHT":
                raise BindingMismatch("MODEL_INVOCATION_NOT_ACTIVE")
            run = self._run_locked(invocation["run_id"])
            try:
                self.validate_request_use(invocation["run_id"], invocation["request_sha256"], invocation["cache_namespace"])
            except BindingMismatch as exc:
                refusal = exc
            else:
                refusal = None
            # The independent Episode runner uses zero to represent an unset
            # request cap in the existing non-null SQLite column.
            unlimited = False
            if refusal is None and run["max_model_requests"] == 0:
                _, scope = self.current_run_authorization(invocation["run_id"])
                unlimited = (scope["purpose"] == "SOURCE_CONSTRUCTION_RETROSPECTIVE"
                             and scope["context"]["budget_id"] == EPISODE_DEVELOPMENT_BUDGET_ID)
            used = self.connection.execute("SELECT COALESCE(SUM(http_attempt_count),0) AS used FROM model_invocations WHERE run_id=?",
                                           (invocation["run_id"],)).fetchone()["used"]
            if refusal is None and (unlimited or used < run["max_model_requests"]):
                number = invocation["http_attempt_count"] + 1
                self.connection.execute("UPDATE model_invocations SET http_attempt_count=?,updated_at=? WHERE invocation_id=?",
                                        (number, utc_now(), invocation_id))
                return number
            status = "AUTHORIZATION_REFUSED" if refusal else "BUDGET_EXHAUSTED"
            self.connection.execute("UPDATE model_invocations SET status=?,updated_at=? WHERE invocation_id=?",
                                    (status, utc_now(), invocation_id))
        if refusal:
            raise refusal
        raise PersistenceError("MODEL_BUDGET_EXHAUSTED")

    def finish_model_invocation(self, invocation_id: str, status: str, result: dict[str, Any], usage: dict[str, Any]) -> None:
        if status == "EXTERNAL_OUTCOME_UNKNOWN" and usage.get("status") != "UNKNOWN":
            raise BindingMismatch("UNKNOWN_OUTCOME_USAGE_MUST_BE_UNKNOWN")
        with self._transaction():
            row = self.connection.execute("SELECT run_id FROM model_invocations WHERE invocation_id=?", (invocation_id,)).fetchone()
            if row is None:
                raise BindingMismatch("MODEL_INVOCATION_NOT_FOUND")
            self.connection.execute("UPDATE model_invocations SET status=?,result_json=?,usage_json=?,updated_at=? WHERE invocation_id=?",
                                    (status, _json(result), _json(usage), utc_now(), invocation_id))
            self._audit_locked(row["run_id"], "MODEL_INVOCATION_FINISHED", {"invocation_id": invocation_id, "status": status}, invocation_id + ":finish:" + status)

    def current_revision(self, run_id: str) -> int:
        return self._run_locked(run_id)["revision"]

    def review_submission(self, assignment_id: str, submission_id: str, run_id: str) -> dict[str, Any]:
        row = self.connection.execute(
            "SELECT s.submission_id,s.assignment_id,s.payload_json,a.run_id,a.status "
            "FROM review_submissions s JOIN review_assignments a ON a.assignment_id=s.assignment_id "
            "WHERE s.submission_id=? AND s.assignment_id=?",
            (submission_id, assignment_id),
        ).fetchone()
        if row is None or row["run_id"] != run_id or row["status"] == "SUPERSEDED":
            raise BindingMismatch("REAL_REVIEW_SUBMISSION_NOT_FOUND_OR_STALE")
        return {"submission_id": row["submission_id"], "assignment_id": row["assignment_id"],
                "payload": json.loads(row["payload_json"])}

    def create_review_assignment(self, assignment_id: str, run_id: str, checkpoint_ref: ArtifactRef,
                                 packet_sha256: str, questionnaire_sha256: str,
                                 clinical_content_sha256: str, *, revision: int = 1) -> None:
        binding = {"assignment_id": assignment_id, "run_id": run_id,
                       "checkpoint_ref": checkpoint_ref.model_dump(mode="json"), "packet_sha256": packet_sha256,
                       "questionnaire_sha256": questionnaire_sha256, "clinical_content_sha256": clinical_content_sha256,
                       "revision": revision}
        with self._transaction():
            run = self._run_locked(run_id)
            existing = self.connection.execute("SELECT * FROM review_assignments WHERE assignment_id=?", (assignment_id,)).fetchone()
            if existing is not None:
                old = {"assignment_id": assignment_id, "run_id": run_id,
                           "checkpoint_ref": json.loads(existing["checkpoint_ref_json"]), "packet_sha256": existing["packet_sha256"],
                           "questionnaire_sha256": existing["questionnaire_sha256"], "clinical_content_sha256": existing["clinical_content_sha256"],
                           "revision": existing["revision"]}
                if old != binding:
                    raise RevisionConflict("ASSIGNMENT_ID_REUSED_WITH_DIFFERENT_BINDING")
                return
            self.connection.execute("INSERT INTO review_assignments(assignment_id,run_id,patient_id,revision,checkpoint_ref_json,packet_sha256,questionnaire_sha256,clinical_content_sha256,status,created_at) VALUES(?,?,?,?,?,?,?,?,'ASSIGNED',?)",
                                    (assignment_id, run_id, run["patient_id"], revision, _json(checkpoint_ref), packet_sha256,
                                     questionnaire_sha256, clinical_content_sha256, utc_now()))
            self._audit_locked(run_id, "REVIEW_ASSIGNMENT_CREATED", binding, assignment_id + ":create")

    def submit_review(self, assignment_id: str, submission_id: str, payload: dict[str, Any], *,
                      expected_revision: int, submission_version: int = 1) -> bool:
        payload_json, payload_hash = _json(payload), canonical_sha256(payload)
        with self._transaction():
            assignment = self.connection.execute("SELECT * FROM review_assignments WHERE assignment_id=?", (assignment_id,)).fetchone()
            if assignment is None or assignment["status"] == "SUPERSEDED" or assignment["revision"] != expected_revision:
                raise BindingMismatch("STALE_OR_UNKNOWN_ASSIGNMENT")
            bindings = payload.get("bindings")
            expected = {"packet_sha256": assignment["packet_sha256"], "questionnaire_sha256": assignment["questionnaire_sha256"],
                        "clinical_content_sha256": assignment["clinical_content_sha256"], "checkpoint_ref": json.loads(assignment["checkpoint_ref_json"])}
            if bindings != expected:
                raise BindingMismatch("REVIEW_PACKET_OR_FORM_BINDING_MISMATCH")
            existing = self.connection.execute("SELECT * FROM review_submissions WHERE submission_id=?", (submission_id,)).fetchone()
            if existing is not None:
                if existing["payload_sha256"] != payload_hash or existing["assignment_id"] != assignment_id:
                    raise RevisionConflict("SUBMISSION_ID_REUSED")
                return False
            try:
                self.connection.execute("INSERT INTO review_submissions(submission_id,assignment_id,assignment_revision,submission_version,payload_sha256,payload_json,created_at) VALUES(?,?,?,?,?,?,?)",
                                        (submission_id, assignment_id, expected_revision, submission_version, payload_hash, payload_json, utc_now()))
            except sqlite3.IntegrityError as exc:
                raise RevisionConflict("ASSIGNMENT_SUBMISSION_VERSION_CONFLICT") from exc
            self._audit_locked(assignment["run_id"], "REVIEW_SUBMITTED", {"assignment_id": assignment_id, "submission_id": submission_id, "payload_sha256": payload_hash}, submission_id)
            return True

    def backup(self, destination: str | Path) -> None:
        path = Path(destination)
        if path.exists():
            raise PersistenceError("BACKUP_DESTINATION_EXISTS")
        target = sqlite3.connect(str(path))
        try:
            self.connection.backup(target)
        finally:
            target.close()

    def reconcile_artifacts(self) -> dict[str, list[str]]:
        indexed = {row["relative_path"]: row for row in self.connection.execute("SELECT * FROM artifact_index")}
        on_disk = {str(path.relative_to(self.artifacts.root)): path for path in self.artifacts.root.rglob("*")
                   if path.is_file() and not path.name.startswith(".")}
        result = {"orphan_files": sorted(set(on_disk) - set(indexed)),
                  "missing_files": sorted(set(indexed) - set(on_disk)), "hash_mismatches": []}
        for relative in set(indexed) & set(on_disk):
            if hashlib.sha256(on_disk[relative].read_bytes()).hexdigest() != indexed[relative]["sha256"]:
                result["hash_mismatches"].append(relative)
        return result

    def _run_locked(self, run_id: str) -> sqlite3.Row:
        row = self.connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise BindingMismatch("RUN_NOT_FOUND")
        return row

    def _audit_locked(self, run_id: str | None, event_type: str, payload: Any, event_id: str,
                      payload_sha256: str | None = None) -> None:
        encoded = _json(payload)
        self.connection.execute("INSERT INTO audit_events(event_id,run_id,event_type,payload_json,payload_sha256,created_at) VALUES(?,?,?,?,?,?)",
                                (event_id, run_id, event_type, encoded, payload_sha256 or hashlib.sha256(encoded.encode()).hexdigest(), utc_now()))

    def _audit(self, run_id: str | None, event_type: str, payload: Any) -> None:
        with self._transaction():
            self._audit_locked(run_id, event_type, payload, secrets.token_hex(16))


class _Transaction:
    def __init__(self, connection: sqlite3.Connection):
        self.connection = connection

    def __enter__(self):
        self.connection.execute("BEGIN IMMEDIATE")
        return self.connection

    def __exit__(self, exc_type, exc, traceback):
        if exc_type is None:
            self.connection.commit()
        else:
            self.connection.rollback()
        return False
