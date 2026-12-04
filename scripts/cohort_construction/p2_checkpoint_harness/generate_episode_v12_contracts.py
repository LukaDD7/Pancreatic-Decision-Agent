"""Emit only v1.2 runtime contracts; historical schema snapshots are immutable."""

from pathlib import Path
import json

from pancreatic_agent.episode_construction.normalization import (
    ConstructionInputV12,
    NormalizedOpportunity,
    CPAdjudicationV12,
    CPNormalization,
)


def contracts():
    return {
        cls.__name__ + ".schema.json": cls.model_json_schema()
        for cls in (
            ConstructionInputV12,
            NormalizedOpportunity,
            CPAdjudicationV12,
            CPNormalization,
        )
    }


def main():
    root = (
        Path(__file__).resolve().parents[3]
        / "pancreatic_agent/episode_construction/schemas/v1.2"
    )
    root.mkdir(parents=True, exist_ok=True)
    for name, schema in contracts().items():
        (root / name).write_text(
            json.dumps(schema, ensure_ascii=False, indent=2) + "\n"
        )


if __name__ == "__main__":
    main()
