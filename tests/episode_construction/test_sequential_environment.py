"""R0-001 through R0-004 exercise the published Layer 1 → R0 handoff."""

import gzip
import json
from hashlib import sha256

import pytest

from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.episode_materialization import (
    ObservationScope,
    materialize_episode,
)
from pancreatic_agent.episode_construction.evidence_visibility import (
    CLINICAL_STATUS,
    Checkpoint,
    CheckpointVisibility,
    VisibilityPool,
    clock_window,
)
from pancreatic_agent.episode_construction.live import (
    DEVELOPMENT_SCOPE,
    source_manifest,
)
from pancreatic_agent.episode_construction.runtime import SourceRecord, digest
from pancreatic_agent.sequential_environment import Environment, EnvironmentError
from scripts.run_pdac_r0 import main


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(value, ensure_ascii=False).encode()
    path.write_bytes(raw)
    return sha256(raw).hexdigest()


def source(key, text, version="1"):
    return SourceRecord(
        patient_id="SYNTHETIC-R0",
        source_id=key,
        source_version=version,
        clinical_source_type="临床文书 · 测试",
        text=text,
        text_sha256=sha256(text.encode()).hexdigest(),
        authorized=True,
        authorization_basis=DEVELOPMENT_SCOPE,
    )


@pytest.fixture
def layer1(tmp_path):
    archive, run = tmp_path / "archive", tmp_path / "visibility"
    original = "稳定段。扩大段。遮蔽段。"
    sources = [
        source("history", "历史保持。"),
        source("note", original),
        source("duplicate", original),
        source("note", "稳定段。遮蔽段。稳定段。新版段。", version="2"),
        source("regrant", "离开后返回。"),
        source("future", "未来资料。"),
    ]
    binding = SourceBinding("SYNTHETIC-R0", sources)
    handles = {f"S{i}": key for i, key in enumerate(binding.sources, 1)}
    pool = VisibilityPool(binding, handles, {})
    manifests = {
        "sources.json": [s.model_dump(mode="json") for s in sources],
        "handle_bindings.json": {key: handle for handle, key in handles.items()},
        "ingress_receipt.json": {
            "patient_alias": "SYNTHETIC-R0",
            "authorization_basis": DEVELOPMENT_SCOPE,
            "redaction_idempotence": "PASS",
            "delivery_file_sha256": "synthetic",
            "new_body_manifest": source_manifest(sources),
        },
    }
    hashes = {name: write(archive / name, value) for name, value in manifests.items()}
    sources_file = archive / "sources.json"
    (archive / "sources.json.gz").write_bytes(gzip.compress(sources_file.read_bytes()))
    sources_file.unlink()

    scope = ObservationScope.parse(
        {
            "observation_id": "R0-fixture",
            "start": "2020-01-01",
            "end": "2020-01-20",
        }
    )
    # CP labels are intentionally out of temporal order, with one held in the middle.
    dates = {
        "CP06": "2020-01-02",
        "CP02": None,
        "CP01": "2020-01-04",
        "CP04": "2020-01-06",
        "CP05": "2020-01-08",
        "CP07": "2020-01-10",
        "CP08": "2020-01-12",
        "CP03": "2020-02-01",
    }
    checkpoints = {
        label: Checkpoint(
            label, f"internal-{label}", day, clock_window(day), None, None
        )
        for label, day in dates.items()
    }
    license_by_cp = {
        "CP06": {"S2": ["稳定段。"], "S5": ["离开后返回。"]},
        "CP01": {"S2": ["稳定段。扩大段。"]},
        "CP04": {"S2": ["稳定段。"], "S5": ["离开后返回。"]},
        "CP05": {
            "S4": ["稳定段。新版段。"],
            "S5": ["离开后返回。"],
            "S6": ["未来资料。"],
        },
        "CP07": {
            "S4": ["稳定段。", "新版段。"],
            "S5": ["离开后返回。"],
            "S6": ["未来资料。"],
        },
    }
    license_by_cp["CP08"] = license_by_cp["CP07"]
    memory, reviews = {}, {}
    for label, license in license_by_cp.items():
        selections = {"S1": ["历史保持。"], **license}
        state, memory[label] = CheckpointVisibility(
            checkpoints[label], pool
        ).materialize(
            [
                {
                    "operation": "SELECT_SOURCE",
                    "source_handle": handle,
                    "reason": "fixture",
                    "release": [
                        {
                            "quote": text,
                            "reason": "fixture",
                            "occurrence": 2
                            if label == "CP07" and handle == "S4" and text == "稳定段。"
                            else 1,
                        }
                        for text in texts
                    ],
                }
                for handle, texts in selections.items()
            ],
            required_selection_handles=["S1", "S2", "S4", "S5", "S6"],
        )
        reviews[label] = "COMPLETED"
        state["agent"] = {"status": reviews[label]}
        write(run / "research" / label / "evidence-state.json", state)
        write(run / "memory" / f"{label}.json", memory[label])
    episode = materialize_episode(
        scope, checkpoints, dict.fromkeys(checkpoints, "verified"), memory, reviews
    )
    write(run / "research/episode.json", episode)
    write(
        run / "run-manifest.json",
        {
            "patient_alias": "SYNTHETIC-R0",
            "clinical_status": CLINICAL_STATUS,
            "checkpoints": list(license_by_cp),
            "archive": str(archive),
            "archive_file_sha256": hashes,
            "observation_scope": scope.declaration(),
        },
    )
    return run, archive, episode


def texts(result):
    return [part["text"] for doc in result["documents"] for part in doc["excerpts"]]


def test_r0_001_real_layer1_projection_deltas_and_scoped_tools(layer1):
    run, _, episode = layer1
    environment = Environment(run)
    assert environment.order == ("CP06", "CP01", "CP04", "CP05", "CP07", "CP08")
    assert environment.checkpoints["CP02"] == {
        "status": "HELD",
        "reason": "CP_BOUNDARY_UNKNOWN",
    }
    assert environment.checkpoints["CP03"]["status"] == "OUTSIDE_OBSERVATION"
    first = environment.checkpoint("CP06", state_predecessor=None)
    history, changing, regrant = first.model_input()["added"]
    history, changing, regrant = (row["source"] for row in (history, changing, regrant))
    assert texts(first.read_source(history)) == ["历史保持。"]
    assert first.search_evidence("未来资料。") == []
    assert first.search_evidence("遮蔽段。") == []

    expanded = environment.checkpoint("CP01", state_predecessor="CP06")
    assert expanded.model_input()["added"] == []
    assert expanded.model_input()["withdrawn"] == [regrant]
    (revision,) = expanded.model_input()["revised"]
    assert revision["source"] == changing
    assert texts(revision) == ["扩大段。"]
    assert not revision["prior_text_withdrawn"]
    assert texts(expanded.read_source(history)) == ["历史保持。"]
    assert expanded.search_evidence("历史保持。")[0]["source"] == history
    assert expanded.read_source(regrant) == {"error": "当前检查点无此可读来源"}
    assert expanded.search_evidence("离开后返回。") == []

    shrunk = environment.checkpoint("CP04", state_predecessor="CP01")
    (revision,) = shrunk.model_input()["revised"]
    assert revision == {
        "source": changing,
        "documents": [],
        "prior_text_withdrawn": True,
    }
    assert texts(shrunk.read_source(changing)) == ["稳定段。"]
    assert shrunk.search_evidence("扩大段。") == []
    assert shrunk.model_input()["added"][0]["source"] == regrant
    assert texts(shrunk.read_source(regrant)) == ["离开后返回。"]

    replaced = environment.checkpoint("CP05", state_predecessor="CP04")
    (revision,) = replaced.model_input()["revised"]
    assert revision["source"] == changing and revision["prior_text_withdrawn"]
    assert texts(revision) == ["稳定段。新版段。"]
    future = replaced.search_evidence("未来资料。")[0]["source"]
    assert texts(replaced.read_source(future)) == ["未来资料。"]
    assert first.read_source(future) == expanded.read_source(regrant)
    assert shrunk.search_evidence("未来资料。") == []
    assert expanded.search_evidence("扩大段。")[0]["source"] == changing

    reframed = environment.checkpoint("CP07", state_predecessor="CP05")
    assert len(episode["evidence_comparisons"][-2]["revised"]) == 1
    assert reframed.model_input() == {
        "checkpoint": "CP07",
        "added": [],
        "revised": [],
        "withdrawn": [],
    }
    assert texts(reframed.read_source(changing)) == ["稳定段。", "新版段。"]
    assert reframed.search_evidence("段。新版") == []
    relocated = environment.checkpoint("CP08", state_predecessor="CP07")
    assert episode["evidence_comparisons"][-1]["revised"] == []
    (revision,) = relocated.model_input()["revised"]
    assert revision["source"] == changing and revision["prior_text_withdrawn"]
    assert texts(revision) == ["稳定段。"]
    assert (
        relocated.audit["new_characters"]
        == relocated.audit["withdrawn_characters"]
        == 4
    )
    assert texts(relocated.read_source(changing)) == texts(
        reframed.read_source(changing)
    )
    assert expanded.audit["new_characters"] == len("扩大段。")
    assert expanded.audit["withdrawn_characters"] == len("离开后返回。")


def test_r0_002_uses_actual_state_parent_without_opening_held_or_skipped_packages(
    layer1,
):
    run, _, _ = layer1
    (run / "memory/CP01.json").unlink()
    environment = Environment(run)
    skipped = environment.checkpoint("CP04", state_predecessor="CP06")
    assert skipped.model_input() == {
        "checkpoint": "CP04",
        "added": [],
        "revised": [],
        "withdrawn": [],
    }
    for parent in (None, "CP02", "CP04", "CP05", "unknown"):
        with pytest.raises(
            EnvironmentError, match="Unresolved actual state predecessor"
        ):
            environment.checkpoint("CP04", state_predecessor=parent)
    with pytest.raises(EnvironmentError, match="CP_BOUNDARY_UNKNOWN"):
        environment.checkpoint("CP02", state_predecessor="CP06")
    with pytest.raises(EnvironmentError, match="Cannot verify CP01 evidence"):
        environment.checkpoint("CP04", state_predecessor="CP01")


@pytest.mark.parametrize(
    "field", ["order", "edges", "memory", "coordinates", "permission", "archive"]
)
def test_r0_003_rejects_unverified_artifacts(layer1, field):
    run, archive, episode = layer1
    if field in {"order", "edges"}:
        if field == "order":
            episode["provisional_order"].append("CP02")
        else:
            episode["provisional_order"].reverse()
        write(run / "research/episode.json", episode)
        with pytest.raises(EnvironmentError, match="CP order"):
            Environment(run)
        return
    if field == "archive":
        (archive / "sources.json.gz").write_bytes(gzip.compress(b"[]"))
        with pytest.raises(EnvironmentError, match="Archive digest mismatch"):
            Environment(run)
        return
    state_path = run / "research/CP06/evidence-state.json"
    state = json.loads(state_path.read_bytes())
    if field == "memory":
        path = run / "memory/CP06.json"
        memory = json.loads(path.read_bytes())
        memory["evidence"][0]["excerpts"][0]["text"] = "未许可文本"
        write(path, memory)
        # The two original Layer 1 digests still bind the authentic package.
        assert digest(memory) != state["memory_content_sha256"]
    elif field == "coordinates":
        locations = next(iter(state["memory_projection"]["provenance"].values()))
        locations[0]["end"] += 1
        write(state_path, state)
    else:
        row = next(
            row
            for status in ("available", "unavailable", "unresolved")
            for row in state[status]
            if row.get("memory_ranges")
        )
        row["memory_ranges"].clear()
        write(state_path, state)
    with pytest.raises(EnvironmentError, match="Cannot verify CP06 evidence"):
        Environment(run).checkpoint("CP06", state_predecessor=None)


def test_r0_004_offline_entrypoint_records_actual_tool_results(
    layer1, tmp_path, capsys
):
    run, _, _ = layer1
    output = tmp_path / "private-replay.json"
    main(
        [
            str(run),
            "--search",
            "历史保持。",
            "--read",
            "资料 1",
            "--output",
            str(output),
        ]
    )
    report = json.loads(output.read_bytes())
    assert len(report["replay"]) == 6
    assert output.stat().st_mode & 0o777 == 0o600
    for row in report["replay"]:
        assert row["search_evidence"][0]["result"][0]["text"] == "历史保持。"
        assert texts(row["read_source"][0]["result"]) == ["历史保持。"]
    assert "历史保持。" not in capsys.readouterr().out
