"""Replay a Layer 1 development Episode and inspect its R0 evidence interface."""

import argparse
import json
import os
from pathlib import Path

from pancreatic_agent.sequential_environment import Environment


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=Path, help="Layer 1 Visibility run directory")
    parser.add_argument(
        "--archive", type=Path, help="Relocated copy of the bound source archive"
    )
    parser.add_argument("--checkpoint", help="Inspect one runnable CP")
    parser.add_argument(
        "--state-predecessor", help="Actual state parent for a single later CP"
    )
    parser.add_argument(
        "--search", action="append", default=[], help="Literal phrase to probe"
    )
    parser.add_argument(
        "--read", action="append", default=[], help="Source handle to probe"
    )
    parser.add_argument(
        "--output", type=Path, help="New private JSON file for exact inputs and results"
    )
    args = parser.parse_args(argv)
    if args.state_predecessor and not args.checkpoint:
        parser.error("--state-predecessor requires --checkpoint")
    if (args.search or args.read) and not args.output:
        parser.error("Tool probes require --output for private results")

    try:
        environment = Environment(args.run, archive=args.archive)
        replay = []
        parent = args.state_predecessor
        for label in (args.checkpoint,) if args.checkpoint else environment.order:
            current = environment.checkpoint(label, state_predecessor=parent)
            replay.append(
                {
                    "audit": current.audit,
                    "environment_input": current.model_input(),
                    "search_evidence": [
                        {"query": query, "result": current.search_evidence(query)}
                        for query in args.search
                    ],
                    "read_source": [
                        {"source": source, "result": current.read_source(source)}
                        for source in args.read
                    ],
                }
            )
            parent = label

        receipt = {
            "patient": environment.patient,
            "episode_sha256": environment.episode_sha256,
            "provisional_order": environment.order,
            "checkpoint_statuses": environment.checkpoints,
        }
        if args.output:
            with open(
                args.output,
                "x",
                encoding="utf-8",
                opener=lambda path, flags: os.open(path, flags, 0o600),
            ) as stream:
                json.dump(
                    {**receipt, "replay": replay}, stream, ensure_ascii=False, indent=2
                )
                stream.write("\n")
        print(
            json.dumps(
                {**receipt, "replay": [row["audit"] for row in replay]},
                ensure_ascii=False,
                indent=2,
            )
        )
    except (OSError, ValueError) as exc:
        parser.exit(2, f"R0: {exc}\n")


if __name__ == "__main__":
    main()
