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
    DEFAULT_SKILLS,
    RuleRegistry,
    StageSkills,
)
from pancreatic_agent.episode_construction.runtime import ConstructionInput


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
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY)
    parser.add_argument("--skills-root", type=Path, default=DEFAULT_SKILLS)
    args = parser.parse_args(argv)
    if args.output.exists():
        raise FileExistsError("DEEP-I01: output already exists")
    registry = RuleRegistry(args.registry)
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
        inputs = ConstructionInput.model_validate_json(args.input.read_text())
        result = run_construction(inputs, registry=registry, skills=skills)
        write_result(result, args.output)
        print(json.dumps(result["counts"], ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
