"""Reproducible offline checks; no network, plugin autoload, or model requests."""

from __future__ import annotations

import argparse
import hashlib
import importlib.machinery
import json
import os
import platform
import socket
import sys
from collections import Counter
from pathlib import Path
from unittest.mock import patch


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scope", choices=["new", "harness", "all", "layer1"], default="new")
    parser.add_argument(
        "--report", type=Path, required=True, help="New receipt file; never overwritten"
    )
    args = parser.parse_args(argv)
    if args.report.exists():
        raise FileExistsError("Offline acceptance receipt already exists")
    os.environ["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    attempts = []

    def forbidden(*_args, **_kwargs):
        attempts.append("SOCKET_CONNECT_BLOCKED")
        raise AssertionError(
            "External requests are forbidden during offline acceptance"
        )

    class Results:
        def __init__(self):
            self.counts = Counter()
            self.subtest_counts = Counter()
            self.collected = 0
            self.nodeids = []
            self.reports = []

        def pytest_collection_finish(self, session):
            self.collected = len(session.items)
            self.nodeids = [item.nodeid for item in session.items]

        def pytest_runtest_logreport(self, report):
            self.reports.append({"nodeid":report.nodeid,"when":report.when,
                "outcome":report.outcome,"subtest":hasattr(report,"context"),
                "failure":str(report.longrepr) if report.failed else None})
            if hasattr(report, "context"):
                self.subtest_counts[report.outcome] += 1
            elif report.when == "call":
                self.counts[report.outcome] += 1
            elif report.failed:
                self.counts["error"] += 1

    result = Results()
    root = Path(__file__).resolve().parents[3]
    selections = ["tests/episode_construction"]
    if args.scope in {"harness", "all"}:
        selections.append("scripts/cohort_construction/p2_checkpoint_harness/tests")
    if args.scope == "new":
        selections.append("tests/test_pdac_cp_normalization_contract_assets.py")
    if args.scope == "all":
        selections = ["tests", "scripts/cohort_construction/p2_checkpoint_harness/tests",
            "scripts/cohort_construction/p2_auto_checkpoint/tests"]
    if args.scope == "layer1":
        selections = ["scripts/cohort_construction/"+p+"/tests" for p in (
            "p2_checkpoint_fhir","p2_fhir_replay","p2_checkpoint_packet","p2_relation_graph","p2_checkpoint_ready_pipeline")]
    original_get_code = importlib.machinery.SourceFileLoader.get_code

    def project_source_code(loader, fullname):
        path = Path(loader.path).absolute()
        project_source = path.is_relative_to(root) and not any(
            path.is_relative_to(environment)
            for environment in (root / ".venv", Path(sys.prefix).absolute())
        )
        if project_source or fullname.startswith("langgraph."):
            # Compile project sources without touching blocked legacy caches.
            # Dependencies keep their ordinary import path and usable caches.
            return loader.source_to_code(loader.get_data(loader.path), loader.path)
        return original_get_code(loader, fullname)

    with (
        patch.object(socket, "create_connection", forbidden),
        patch.object(socket.socket, "connect", forbidden),
        patch.object(socket.socket, "connect_ex", forbidden),
        patch.object(sys, "dont_write_bytecode", True),
        patch.object(
            importlib.machinery.SourceFileLoader, "get_code", project_source_code
        ),
    ):
        import pytest

        status = int(
            pytest.main(
                ["-q", "--assert=plain", "--tb=short", "-p", "no:cacheprovider", *selections],
                plugins=[result],
            )
        )
    paths = [
        *sorted((root / "pancreatic_agent/episode_construction").rglob("*.py")),
        *sorted(
            (root / "pancreatic_agent/episode_construction/schemas").rglob("*.json")
        ),
        *sorted(
            (
                root
                / "scripts/cohort_construction/p2_checkpoint_harness/skills/episode-protocol-v1.1"
            ).rglob("SKILL.md")
        ),
        *sorted((root / "scripts/cohort_construction/p2_checkpoint_harness/skills/episode-protocol-v1.2").rglob("SKILL.md")),
        *sorted((root / "scripts/cohort_construction/p2_checkpoint_harness/skills/episode-protocol-v1.2.1").rglob("*.md")),
        *sorted(p for p in (root / "configs/pdac_cp_normalization/v0.1").iterdir() if p.is_file()),
        root / "config/episode_provider_capabilities.json",
        root / ".vscode/launch.json",
        root / "tests/test_pdac_cp_normalization_contract_assets.py",
        root / "scripts/cohort_construction/p2_checkpoint_harness/run_episode_protocol.py",
        root / "scripts/cohort_construction/p2_checkpoint_harness/generate_episode_v12_contracts.py",
        root / "configs/pdac_decision_episode_rules.v1.1.json",
        root
        / "scripts/cohort_construction/p2_checkpoint_harness/run_episode_live.py",
        root
        / "scripts/cohort_construction/p2_checkpoint_harness/audit_episode_live.py",
        Path(__file__).resolve(),
        *sorted((root / "tests/episode_construction").glob("*.py")),
        *[root/p for p in ("pancreatic_agent/sequential/model_gateway.py","pancreatic_agent/sequential/persistence.py",
            "scripts/cohort_construction/model_api.py", "scripts/cohort_construction/p2_checkpoint_harness/agent.py",
            "scripts/cohort_construction/p2_checkpoint_harness/harness.py",
            "scripts/cohort_construction/p2_checkpoint_harness/run_episode_continuation.py",
            "scripts/cohort_construction/p2_checkpoint_harness/session.py",
            "scripts/cohort_construction/p2_checkpoint_harness/regression_issue_map.json")],
    ]
    receipt = {
        "classification": "ENGINEERING",
        "scope": args.scope,
        "pytest_exit_code": status,
        "python": platform.python_version(),
        "pytest": pytest.__version__,
        "collected": result.collected,
        "nodeids": result.nodeids,
        "test_reports": result.reports,
        "outcomes": dict(result.counts),
        "subtest_outcomes": dict(result.subtest_counts),
        "selections": selections,
        "network_guard": "SOCKET_CONNECT_DENIED",
        "blocked_network_attempts": len(attempts),
        "plugin_autoload": False,
        "project_imports": "COMPILE_SOURCE_WITHOUT_LEGACY_BYTECODE_READ_OR_WRITE",
        "dependency_cache_bypass": ["langgraph.*"],
        "real_model_requests": 0,
        "independent_eligibility_grants": 0,
        "physician_tasks_created": 0,
        "independent_clinical": "MISSING",
        "files_sha256": {
            str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in paths
        },
    }
    args.report.parent.mkdir(parents=True, exist_ok=True)
    with args.report.open("x", encoding="utf-8") as stream:
        stream.write(json.dumps(receipt, ensure_ascii=False, indent=2) + "\n")
    return status or bool(attempts)


if __name__ == "__main__":
    raise SystemExit(main())
