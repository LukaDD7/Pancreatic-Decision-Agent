"""Offline-only, versioned research entry. Legacy run_case.py is unchanged."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from pancreatic_agent.episode_construction.history import (
    preproject_history,
    write_result,
)
from pancreatic_agent.episode_construction.pipeline import run_construction
from pancreatic_agent.episode_construction.registry import (
    DEFAULT_REGISTRY,
    RuleRegistry,
    StageSkills,
)
from pancreatic_agent.episode_construction.runtime import ConstructionInput
from pancreatic_agent.episode_construction.normalization import (
    ConstructionInputV12, ConstructionInputV12Finalization, NormalizationRegistry, FinalizationRegistry,
)
from pancreatic_agent.episode_construction import FINALIZATION_SCHEMA, NORMALIZATION_PROTOCOL


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument(
        "--input",
        type=Path,
        help="Local ConstructionInput JSON with recorded responses",
    )
    mode.add_argument(
        "--history-package", type=Path, help="Read-only aliased audit package"
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="Must be a new directory"
    )
    parser.add_argument("--registry", type=Path)
    parser.add_argument("--skills-root", type=Path)
    args = parser.parse_args(argv)
    if args.output.exists():
        raise FileExistsError("DEEP-I01: output already exists")
    document = json.loads(args.input.read_text()) if args.input else None
    v12 = document is not None and document.get("protocol_version") == NORMALIZATION_PROTOCOL
    if v12 and args.registry:
        raise ValueError("v1.2 uses the frozen normalization package; registry override unavailable")
    finalization = v12 and document.get("schema_version") == FINALIZATION_SCHEMA
    if finalization:
        registry = FinalizationRegistry()
        input_contract = ConstructionInputV12Finalization
    elif v12:
        registry = NormalizationRegistry()
        input_contract = ConstructionInputV12
    else:
        registry = RuleRegistry(args.registry or DEFAULT_REGISTRY)
        input_contract = ConstructionInput
    skills = StageSkills(registry, args.skills_root)
    if args.history_package:
        summary = preproject_history(
            args.history_package, args.output, registry=registry, skills=skills
        )
        print(
            json.dumps(
                {
                    "cases": len(summary["cases"]),
                    "real_model_requests": 0,
                    "independent_eligibility_grants": 0,
                    "input_files_unchanged": summary["source_files_read_unchanged"],
                }
            )
        )
    else:
        inputs = input_contract.model_validate(document)
        result = run_construction(inputs, registry=registry, skills=skills)
        write_result(result, args.output)
        print(json.dumps(result["counts"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
