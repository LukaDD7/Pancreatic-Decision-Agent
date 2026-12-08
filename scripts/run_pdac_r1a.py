"""Run the PDAC R1a Natural Decision baseline on frozen R0 Episodes."""

import argparse
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import Path

import httpx

from pancreatic_agent.natural_decision import (
    MODEL_PARAMETERS,
    TIMEOUT,
    decide,
    write_private_json,
)
from pancreatic_agent.sequential_environment import Environment, EnvironmentError
from scripts.cohort_construction.model_api import load_boyu_settings

ROOT = Path(__file__).resolve().parents[1]
PROMPT = ROOT / "config/pdac-r1a-system.md"


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "runs", nargs="+", type=Path, help="Layer 1 Visibility run directories"
    )
    parser.add_argument("--checkpoint", help="Run a single CP in a single Episode")
    parser.add_argument(
        "--archive", type=Path, help="Relocated bound archive for a single Episode"
    )
    parser.add_argument(
        "--output", required=True, type=Path, help="New directory below private/"
    )
    parser.add_argument(
        "--execute",
        required=True,
        action="store_true",
        help="Send licensed history to Boyu",
    )
    args = parser.parse_args(argv)
    if (args.checkpoint or args.archive) and len(args.runs) != 1:
        parser.error("--checkpoint and --archive require a single Episode")
    output = args.output.resolve()
    if not any(part.name == "private" for part in output.parents):
        parser.error("--output must be below private/")

    try:
        prepared = []
        for number, run in enumerate(args.runs, 1):
            environment = Environment(run, archive=args.archive)
            order = (args.checkpoint,) if args.checkpoint else environment.order
            if not order or any(cp not in environment.order for cp in order):
                parser.error(f"No matching runnable CP in Episode {number}")
            prepared.append(
                (
                    environment,
                    {
                        "directory": f"episode-{number:02d}",
                        "source_run": str(run.resolve()),
                        "patient": environment.patient,
                        "episode_sha256": environment.episode_sha256,
                        "order": order,
                        "checkpoint_statuses": environment.checkpoints,
                    },
                )
            )
        settings = load_boyu_settings(ROOT)
        prompt = PROMPT.read_text(encoding="utf-8")
        output.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        output.mkdir(mode=0o700)
        write_private_json(
            output / "run.json",
            {
                "started_at_utc": datetime.now(UTC).isoformat(),
                "condition": "B1/Z0",
                "provider": "boyu",
                "endpoint": settings.chat_completions_url,
                "request_parameters": MODEL_PARAMETERS,
                "timeout_seconds": TIMEOUT.as_dict(),
                "system_prompt_sha256": sha256(prompt.encode()).hexdigest(),
                "code_sha256": {
                    name: sha256((ROOT / name).read_bytes()).hexdigest()
                    for name in (
                        "pancreatic_agent/sequential_environment.py",
                        "pancreatic_agent/natural_decision.py",
                        "scripts/run_pdac_r1a.py",
                    )
                },
                "episodes": [episode for _, episode in prepared],
            },
        )
        failures = 0
        for environment, episode in prepared:
            episode_dir = output / episode["directory"]
            episode_dir.mkdir(mode=0o700)
            for label in episode["order"]:
                directory = episode_dir / label
                directory.mkdir(mode=0o700)
                try:
                    current = environment.full_input(label)
                except EnvironmentError as exc:
                    result = {"output": None, "technical_error": str(exc)}
                else:
                    # The provider gets independent messages and HTTP clients across CPs.
                    with httpx.Client(
                        headers={"Authorization": "Bearer " + settings.api_key},
                        timeout=TIMEOUT,
                        follow_redirects=False,
                        trust_env=False,
                    ) as client:
                        result = decide(
                            current,
                            prompt,
                            lambda payload: client.post(
                                settings.chat_completions_url, json=payload
                            ),
                            directory,
                        )
                write_private_json(directory / "result.json", result)
                failures += result["output"] is None
                status = (
                    result["output"]["mode"] if result["output"] else "TECHNICAL_ERROR"
                )
                print(environment.patient, label, status, flush=True)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(2, f"R1a: {type(exc).__name__}\n")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
