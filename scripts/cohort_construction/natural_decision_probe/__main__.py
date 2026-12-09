"""Run the frozen Batch 001 inputs or an explicitly fictional control."""

import argparse
import json
from pathlib import Path
import sys

from .batch import DEPLOYMENTS, MANIFEST, prepare, real_inputs, synthetic_inputs, verified_routes
from .evidence import NeedsReview, checked_json
from .investigator import investigate
from .runner import PROBE, boyu_client, new_key, private_path, read_prompt, release_check, run_trajectory


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare", help="verify and freeze Batch 001 locally")
    synthetic = commands.add_parser("synthetic", help="model call with the checked-in fictional control")
    synthetic.add_argument("--model", choices=DEPLOYMENTS, required=True)
    real = commands.add_parser("decide", help="execute one authorized Batch 001 unit")
    real.add_argument("--patient", required=True)
    real.add_argument("--model", choices=DEPLOYMENTS, required=True)
    real.add_argument("--authorization", type=Path)
    branch = commands.add_parser("replay", help="replay a verified original as a separate branch")
    branch.add_argument("--parent", type=Path, required=True)
    branch.add_argument("--from-cp", required=True)
    branch.add_argument("--branch", choices=("NO_OP", "LOCAL_REPAIR", "ROOT_CAUSE_REPAIR"), required=True)
    branch.add_argument("--intervention", type=Path)
    branch.add_argument("--authorization", type=Path)
    study = commands.add_parser("investigate", help="review an original trajectory after its decisions are frozen")
    study.add_argument("--parent", type=Path, required=True)
    study.add_argument("--method", choices=("D0", "D1", "D2", "D3", "D4"), required=True)
    study.add_argument("--model", choices=DEPLOYMENTS, required=True)
    study.add_argument("--max-output-tokens", type=int, help="override the Investigator completion budget")
    study.add_argument("--anchor", type=Path)
    study.add_argument("--authorization", type=Path)
    args = parser.parse_args(argv)
    if args.command == "investigate" and args.max_output_tokens is not None and args.max_output_tokens < 1:
        parser.error("--max-output-tokens must be positive")
    try:
        if args.command == "prepare":
            manifest = prepare()
            print(json.dumps({"manifest": str(MANIFEST), "screening": manifest["screening"]}, ensure_ascii=False))
            return 0

        prompt = read_prompt()
        options = {}
        if args.command == "synthetic":
            turns, scope = synthetic_inputs()
            route = verified_routes()[0][args.model]
            output = PROBE / "trajectories" / new_key("SYNTHETIC")
        elif args.command == "decide":
            turns, scope, route, run_key = real_inputs(args.patient, args.model)
            release_check(scope, route, "natural-sequential-decision", args.authorization)
            output = PROBE / "trajectories" / run_key
            options["release_path"] = args.authorization
        else:
            parent, _ = checked_json(private_path(args.parent))
            model = parent["route"]["parameters"]["model"]
            if parent["scope"]["origin"] == "SYNTHETIC_CONTROL":
                turns, scope = synthetic_inputs()
                route = verified_routes()[0][model]
            else:
                turns, scope, route, _ = real_inputs(parent["scope"]["patient"], model)
            if args.command == "investigate":
                investigator_route = verified_routes()[0][args.model]
                if args.max_output_tokens is not None:
                    investigator_route["parameters"]["max_tokens"] = args.max_output_tokens
                release_check(scope, investigator_route, "posthoc-investigation", args.authorization)
                anchor = checked_json(private_path(args.anchor))[0] if args.anchor else None
                output = PROBE / "diagnostics" / new_key(args.method)
                with boyu_client(investigator_route) as client:
                    def study_send(payload):
                        return client.post(investigator_route["endpoint"], json=payload)

                    result = investigate(
                        args.parent, turns, scope, route, prompt, investigator_route, output,
                        args.method, study_send, anchor=anchor, release_path=args.authorization,
                    )
                print(json.dumps({
                    "run_key": result["run_key"], "origin": result["origin"], "status": result["status"],
                    "method": args.method, "stages": len(result["stages"]), "directory": str(output),
                }))
                return 0 if result["status"] == "COMPLETE" else 2
            release_check(scope, route, "controlled-rerun", args.authorization)
            intervention = checked_json(private_path(args.intervention))[0] if args.intervention else None
            options = {
                "release_path": args.authorization, "parent_path": args.parent, "start_cp": args.from_cp,
                "intervention": intervention, "branch": args.branch,
            }
            output = PROBE / "interventions" / new_key(args.branch)
        with boyu_client(route) as client:
            def send(payload):
                return client.post(route["endpoint"], json=payload)

            result = run_trajectory(turns, scope, route, prompt, output, send, **options)
    except NeedsReview as exc:
        print(f"REVIEW {exc}", file=sys.stderr)
        return 2
    except (KeyError, OSError, TypeError, ValueError) as exc:
        print(f"REVIEW {type(exc).__name__}", file=sys.stderr)
        return 2
    print(json.dumps({
        "run_key": result["run_key"], "origin": result["scope"]["origin"], "status": result["status"],
        "completed_checkpoints": sum(row["transport_status"] == "COMPLETE" for row in result["checkpoints"]),
        "contract_review_checkpoints": result["contract_review_checkpoints"], "directory": str(output),
    }))
    return 0 if result["status"] == "COMPLETE" else 2


if __name__ == "__main__":
    raise SystemExit(main())
