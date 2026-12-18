"""Unified Phase 1 (existing 13 cases) and Phase 2 (8k+) cohort manifest & patient-level splitting.

Implements Section 3.1, Hard Prohibition #5, and CLI ``build-manifest``.
"""

from __future__ import annotations

from collections import Counter, defaultdict
import csv
from datetime import UTC, datetime
from hashlib import sha256
import json
from pathlib import Path
import random
import re
from typing import Any

from pancreatic_agent.episode_construction.runtime import digest

from . import DEFAULT_SEED
from .outcome_vault import assert_no_outcome_leakage
from .schemas import CohortManifest, CohortPhase, PatientManifestRow, SplitName, SubcohortTag


_YEAR_RE = re.compile(r"\b(20\d{2})\b")


def _extract_index_year(turns: list[dict[str, Any]]) -> int | None:
    """Extract earliest decision year from purified turns, returning None if de-identified/missing."""
    years: list[int] = []
    for turn in turns:
        raw_user = turn.get("user")
        body = json.loads(raw_user) if isinstance(raw_user, str) else raw_user
        if not isinstance(body, dict):
            continue
        dt = body.get("decision_time")
        if isinstance(dt, dict):
            orig = str(dt.get("original") or "")
            m = _YEAR_RE.search(orig)
            if m:
                years.append(int(m.group(1)))
        elif isinstance(dt, str):
            m = _YEAR_RE.search(dt)
            if m:
                years.append(int(m.group(1)))
    return min(years) if years else None


def _derive_subcohort_tags(
    patient_id: str,
    turns: list[dict[str, Any]],
    *,
    local_review: list[str] | None = None,
    explicit_tags: list[SubcohortTag] | None = None,
) -> list[SubcohortTag]:
    """Derive deterministic ex-ante subcohort tags without touching outcomes."""
    tags: list[SubcohortTag] = list(explicit_tags or [])
    if "REPRESENTATIVE" not in tags:
        tags.append("REPRESENTATIVE")
    if local_review:
        if "ENRICHED_CLOCK_ASYNC" not in tags:
            tags.append("ENRICHED_CLOCK_ASYNC")
    # Detect NAT keywords strictly in ex-ante purified clinical turns (non-outcome)
    joined_text = " ".join(str(turn.get("user") or "") for turn in turns)
    if any(kw in joined_text for kw in ("新辅助", "转化治疗", "AG方案", "FOLFIRINOX", "白蛋白紫杉醇", "吉西他滨")):
        if "ENRICHED_NAT_CONVERSION" not in tags:
            tags.append("ENRICHED_NAT_CONVERSION")
    return tags


def _discover_phase1_upstream(data_root: Path) -> list[dict[str, Any]]:
    """Discover consumer-verified Phase 1 cases from v0.8 upstream snapshot."""
    upstream_src = data_root / "upstream-source"
    upstream_dir = data_root / "upstream"
    sv_files = sorted(upstream_src.glob("source-verification-*.json"))
    queue_csv = upstream_dir / "queue.csv"
    if not sv_files or not queue_csv.is_file():
        return []

    sv_rows = json.loads(sv_files[-1].read_text(encoding="utf-8"))
    by_candidate = {r["candidate"]: r for r in sv_rows}

    discovered: list[dict[str, Any]] = []
    with queue_csv.open(encoding="utf-8-sig", newline="") as stream:
        for qrow in csv.DictReader(stream):
            if int(qrow.get("readable_points") or 0) <= 0:
                continue
            cand = qrow["candidate"]
            alias = qrow["public_alias"]
            sv = by_candidate.get(cand) or {}
            rb = sv.get("artifact_readback") or {}
            frozen_path = Path(rb.get("frozen", ""))
            if not frozen_path.is_file():
                continue
            frozen = json.loads(frozen_path.read_text(encoding="utf-8"))
            episode_path = Path(frozen["episode"])
            episode = json.loads(episode_path.read_text(encoding="utf-8")) if episode_path.is_file() else {}
            turns = list(frozen.get("turns") or [])
            cp_ids = [t["cp"] for t in turns]
            local_review = json.loads(qrow.get("local_review") or "[]")
            packet = {
                "packet_version": "v3.0",
                "patient_id": alias,
                "source_candidate": cand,
                "cp_ids": cp_ids,
                "turns": [
                    {
                        "cp": t["cp"],
                        "user": json.loads(t["user"]) if isinstance(t["user"], str) else t["user"],
                        "episode_adjacent_from": t.get("episode_adjacent_from"),
                        "predecessor_cp": (t.get("checkpoint_receipt") or {}).get("predecessor_cp"),
                        "source_index": t.get("source_index", {}),
                        "reset": bool(t.get("reset", False)),
                    }
                    for t in turns
                ],
                "episode_predecessors": {
                    cp: (episode.get("checkpoints", {}).get(cp) or {}).get("predecessor_cp")
                    for cp in cp_ids
                },
                "source_frozen_sha256": rb.get("sha256"),
                "source_episode_sha256": rb.get("episode_sha256"),
            }
            discovered.append({
                "patient_id": alias,
                "cp_ids": cp_ids,
                "index_year": _extract_index_year(turns),
                "subcohort_tags": _derive_subcohort_tags(alias, turns, local_review=local_review),
                "packet": packet,
            })
    return discovered


def _discover_directory_packets(data_root: Path) -> list[dict[str, Any]]:
    """Discover normalized EpisodePacket directories (works identically for Phase 1 & Phase 2 8k+)."""
    discovered: list[dict[str, Any]] = []
    candidates = sorted(
        list(data_root.glob("*/packet.json")) + list(data_root.glob("*/frozen-decision-users.json"))
    )
    seen: set[str] = set()
    for path in candidates:
        raw = json.loads(path.read_text(encoding="utf-8"))
        pid = str(
            raw.get("patient_id")
            or (raw.get("scope") or {}).get("patient")
            or path.parent.name
        ).strip()
        if pid in seen:
            continue
        seen.add(pid)
        turns = list(raw.get("turns") or [])
        if not turns:
            continue
        cp_ids = [t["cp"] for t in turns]
        explicit_tags = raw.get("subcohort_tags")
        packet = {
            "packet_version": "v3.0",
            "patient_id": pid,
            "cp_ids": cp_ids,
            "turns": [
                {
                    "cp": t["cp"],
                    "user": json.loads(t["user"]) if isinstance(t["user"], str) else t["user"],
                    "episode_adjacent_from": t.get("episode_adjacent_from"),
                    "predecessor_cp": t.get("predecessor_cp")
                    or (t.get("checkpoint_receipt") or {}).get("predecessor_cp"),
                    "source_index": t.get("source_index", {}),
                    "reset": bool(t.get("reset", False)),
                }
                for t in turns
            ],
            "episode_predecessors": raw.get("episode_predecessors") or {
                t["cp"]: t.get("predecessor_cp") or (t.get("checkpoint_receipt") or {}).get("predecessor_cp")
                for t in turns
            },
        }
        discovered.append({
            "patient_id": pid,
            "cp_ids": cp_ids,
            "index_year": raw.get("index_year") if raw.get("index_year") is not None else _extract_index_year(turns),
            "subcohort_tags": _derive_subcohort_tags(pid, turns, explicit_tags=explicit_tags),
            "packet": packet,
        })
    return discovered


def assign_patient_splits(
    records: list[dict[str, Any]],
    *,
    seed: int = DEFAULT_SEED,
    temporal_cutoff_year: int | None = None,
    ratios: tuple[float, float, float] = (0.45, 0.20, 0.35),
) -> dict[str, SplitName]:
    """Deterministic, patient-level stratified split across the 4 splits.

    Guarantees:
      - Every patient appears in exactly one split (zero cross-split patient leakage).
      - If ``temporal_cutoff_year`` is set, patients with ``index_year >= temporal_cutoff_year``
        are assigned to ``TEST_TEMPORAL`` (up to a cap leaving at least 3 patients for DEV/VAL/TEST
        when cohort size permits).
      - Earlier/undated patients are stratified by primary subcohort tag across
        ``DEV_EVOLUTION``, ``VAL_GATE``, ``TEST_HELD_OUT``.
    """
    if not records:
        raise ValueError("V30_EMPTY_COHORT_FOR_SPLITTING")
    ordered = sorted(records, key=lambda r: r["patient_id"])
    assignments: dict[str, SplitName] = {}

    temporal_pool: list[dict[str, Any]] = []
    non_temporal_pool: list[dict[str, Any]] = []
    if temporal_cutoff_year is not None:
        for rec in ordered:
            yr = rec.get("index_year")
            if yr is not None and yr >= temporal_cutoff_year:
                temporal_pool.append(rec)
            else:
                non_temporal_pool.append(rec)
        # Ensure non-temporal pool is never empty if cohort has >= 4 patients
        if len(non_temporal_pool) < 3 and len(ordered) >= 4:
            rng_fix = random.Random(seed + 17)
            rng_fix.shuffle(temporal_pool)
            while len(non_temporal_pool) < 3 and temporal_pool:
                non_temporal_pool.append(temporal_pool.pop())
        for rec in temporal_pool:
            assignments[rec["patient_id"]] = "TEST_TEMPORAL"
    else:
        non_temporal_pool = list(ordered)

    # Stratify non-temporal patients by primary tag (preferring enriched tag if present)
    strata: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for rec in non_temporal_pool:
        tags = rec.get("subcohort_tags") or ["REPRESENTATIVE"]
        non_rep = [t for t in tags if t != "REPRESENTATIVE"]
        key = non_rep[0] if non_rep else "REPRESENTATIVE"
        strata[key].append(rec)

    rng = random.Random(seed)
    interleaved: list[dict[str, Any]] = []
    for key in sorted(strata):
        bucket = sorted(strata[key], key=lambda r: r["patient_id"])
        rng.shuffle(bucket)
        interleaved.extend(bucket)

    n = len(interleaved)
    if n == 1:
        assignments[interleaved[0]["patient_id"]] = "DEV_EVOLUTION"
    elif n == 2:
        assignments[interleaved[0]["patient_id"]] = "DEV_EVOLUTION"
        assignments[interleaved[1]["patient_id"]] = "TEST_HELD_OUT"
    else:
        n_val = max(1, round(n * ratios[1]))
        n_test = max(1, round(n * ratios[2]))
        n_dev = n - n_val - n_test
        if n_dev < 1:
            n_dev = 1
            if n_test > 1:
                n_test -= 1
            elif n_val > 1:
                n_val -= 1
        for rec in interleaved[:n_dev]:
            assignments[rec["patient_id"]] = "DEV_EVOLUTION"
        for rec in interleaved[n_dev : n_dev + n_val]:
            assignments[rec["patient_id"]] = "VAL_GATE"
        for rec in interleaved[n_dev + n_val :]:
            assignments[rec["patient_id"]] = "TEST_HELD_OUT"

    # Hard Prohibition #5: explicit pairwise disjointness assertion
    by_split: dict[SplitName, set[str]] = {
        "DEV_EVOLUTION": set(),
        "VAL_GATE": set(),
        "TEST_HELD_OUT": set(),
        "TEST_TEMPORAL": set(),
    }
    for pid, split in assignments.items():
        by_split[split].add(pid)
    split_names = list(by_split.keys())
    for i in range(len(split_names)):
        for j in range(i + 1, len(split_names)):
            overlap = by_split[split_names[i]] & by_split[split_names[j]]
            if overlap:
                raise ValueError(f"V30_SPLIT_PATIENT_LEAKAGE:{split_names[i]}&{split_names[j]}:{sorted(overlap)}")

    return assignments


def build_manifest(
    phase: CohortPhase,
    data_root: Path,
    out_dir: Path,
    *,
    seed: int = DEFAULT_SEED,
    temporal_cutoff_year: int | None = None,
    dry_run: bool = False,
    resume: bool = False,
) -> tuple[CohortManifest, dict[str, Any]]:
    """Build v3.0 CohortManifest and purified packet snapshots.

    Writes ``<out_dir>/manifest.json``, ``<out_dir>/cohort_summary.json``, and
    purified packets under ``<out_dir>/packets/<patient_id>/packet.json``.
    """
    data_root = Path(data_root).resolve()
    out_dir = Path(out_dir).resolve()
    manifest_file = out_dir / "manifest.json"
    summary_file = out_dir / "cohort_summary.json"

    if resume and manifest_file.is_file() and summary_file.is_file():
        manifest = CohortManifest.model_validate_json(manifest_file.read_text(encoding="utf-8"))
        summary = json.loads(summary_file.read_text(encoding="utf-8"))
        return manifest, summary

    discovered: list[dict[str, Any]] = []
    if phase == "PHASE1_EXISTING":
        discovered = _discover_phase1_upstream(data_root)
        if not discovered:
            discovered = _discover_directory_packets(data_root)
    elif phase == "PHASE2_FULL_8K":
        discovered = _discover_directory_packets(data_root)
    else:
        raise ValueError(f"V30_UNKNOWN_PHASE:{phase}")

    if not discovered:
        raise FileNotFoundError(f"V30_NO_PATIENTS_FOUND:{phase}:{data_root}")

    if temporal_cutoff_year is None:
        years = sorted({r["index_year"] for r in discovered if r.get("index_year") is not None})
        if len(years) >= 2:
            temporal_cutoff_year = years[-1]

    split_map = assign_patient_splits(
        discovered,
        seed=seed,
        temporal_cutoff_year=temporal_cutoff_year,
    )

    patient_rows: list[PatientManifestRow] = []
    packets_to_write: list[tuple[Path, str]] = []
    for rec in sorted(discovered, key=lambda r: r["patient_id"]):
        pid = rec["patient_id"]
        packet = rec["packet"]
        # Enforce zero outcome fields in purified packets (clinical free text is preserved as-is)
        assert_no_outcome_leakage(packet, scan_outcome_regex=False, context_label=f"packet:{pid}")
        serialized = json.dumps(packet, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
        packet_sha = sha256(serialized.encode("utf-8")).hexdigest()
        relpath = f"packets/{pid}"
        packets_to_write.append((out_dir / relpath / "packet.json", serialized))
        patient_rows.append(
            PatientManifestRow(
                patient_id=pid,
                cohort_phase=phase,
                index_year=rec["index_year"],
                cp_ids=rec["cp_ids"],
                has_longitudinal_pair=len(rec["cp_ids"]) >= 2,
                subcohort_tags=rec["subcohort_tags"],
                split=split_map[pid],
                packet_dir_relpath=relpath,
                packet_sha256=packet_sha,
            )
        )

    body_for_hash = {
        "manifest_version": "v3.0",
        "phase": phase,
        "split_seed": seed,
        "temporal_cutoff_year": temporal_cutoff_year,
        "patients": [row.model_dump(mode="json") for row in patient_rows],
    }
    manifest_sha = digest(body_for_hash)
    manifest = CohortManifest(
        manifest_version="v3.0",
        generated_at_iso=datetime.now(UTC).isoformat(),
        phase=phase,
        split_seed=seed,
        temporal_cutoff_year=temporal_cutoff_year,
        patients=patient_rows,
        manifest_sha256=manifest_sha,
    )

    split_counts = dict(Counter(row.split for row in patient_rows))
    cp_by_split: dict[str, int] = defaultdict(int)
    tag_counts: Counter[str] = Counter()
    year_counts: Counter[str] = Counter()
    for row in patient_rows:
        cp_by_split[row.split] += len(row.cp_ids)
        for tag in row.subcohort_tags:
            tag_counts[tag] += 1
        year_counts[str(row.index_year)] += 1

    summary = {
        "manifest_version": manifest.manifest_version,
        "phase": phase,
        "split_seed": seed,
        "temporal_cutoff_year": temporal_cutoff_year,
        "total_patients": len(patient_rows),
        "total_checkpoints": sum(len(r.cp_ids) for r in patient_rows),
        "longitudinal_patients": sum(r.has_longitudinal_pair for r in patient_rows),
        "patients_by_split": split_counts,
        "checkpoints_by_split": dict(cp_by_split),
        "subcohort_tag_counts": dict(tag_counts),
        "index_year_counts": dict(year_counts),
        "manifest_sha256": manifest_sha,
        "dry_run": dry_run,
    }

    if not dry_run:
        out_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        for ppath, content in packets_to_write:
            ppath.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
            ppath.write_text(content, encoding="utf-8")
        manifest_file.write_text(
            json.dumps(manifest.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        summary_file.write_text(
            json.dumps(summary, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

    return manifest, summary
