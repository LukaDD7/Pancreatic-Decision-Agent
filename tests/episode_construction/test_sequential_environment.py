"""R0-001–004 and R1A-001–002 cover the published Layer 1 → R0 handoff."""

import gzip
import json
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import httpx
import pytest

from pancreatic_agent.clinical_context import GAP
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
from pancreatic_agent.evidence_memory import _bind, _recheck
from pancreatic_agent import evidence_tools
from pancreatic_agent.sequential_environment import Environment, EnvironmentError
from scripts import run_pdac_r1b
from scripts.cohort_construction.model_api import ModelAPISettings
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


def test_r1a1_001_render_full_delta_and_tools_share_exact_allowed_passages(layer1):
    run, _, _ = layer1
    environment = Environment(run)
    first = environment.snapshot("CP06")
    assert first.decision_time == environment.full_input("CP06")["decision_time"]
    source = first.search_evidence("稳定段")[0]["source"]
    assert "稳定段。" in first.render_history()
    assert "遮蔽段" not in first.render_history()
    rendered = first.read_source(source, rendered=True)
    assert rendered.splitlines()[0] == source
    assert "临床观察时间：未知" in rendered

    expanded = environment.checkpoint("CP01", state_predecessor="CP06")
    assert "扩大段。" in expanded.render_delta()
    assert "稳定段。" not in expanded.render_delta()
    assert "稳定段。扩大段。" in expanded.read_source(source, rendered=True)
    assert expanded.search_evidence("段。扩大", rendered=True)[0]["source"] == source

    adjacent = environment.snapshot("CP07")
    assert "稳定段。新版段。" in adjacent.read_source(source, rendered=True)
    assert adjacent.search_evidence("段。新版", rendered=True)[0]["source"] == source

    split = environment.snapshot("CP08")
    assert "稳定段。" + GAP + "新版段。" in split.read_source(source, rendered=True)
    assert not split.search_evidence("段。新版", rendered=True)
    assert "遮蔽段" not in split.render_history()
    assert "新版段。" in split.search_evidence("新版段", rendered=True)[0]["text"]


def test_r1b_001_exact_binding_keeps_coordinate_identity_and_licensed_time(layer1):
    run, _, _ = layer1
    environment = Environment(run)
    contiguous = environment.snapshot("CP07")
    relocated = environment.snapshot("CP08")
    handle = contiguous.search_evidence("新版段。")[0]["source"]
    valid, error = _bind(contiguous, {"source": handle, "quote": "稳定段。新版段。"})
    assert error is None and valid.time is None
    assert _recheck(relocated, valid) is None
    assert _bind(relocated, {"source": handle, "quote": "稳定段。新版段。"})[0] is None

    old, error = _bind(contiguous, {"source": handle, "quote": "稳定段。"})
    assert error is None and _recheck(relocated, old) is None
    moved, error = _bind(relocated, {"source": handle, "quote": "稳定段。"})
    assert error is None and moved.id != old.id

    old, error = _bind(contiguous, {"source": handle, "quote": "新版段。"})
    assert error is None and _recheck(relocated, old) == old
    assert _bind(contiguous, {"source": handle, "quote": "新版段。", "time": "1999-01-01"})[0] is None
    ((group, document),) = contiguous.documents(handle)
    two_times = replace(contiguous, _current={handle: {
        group: document, ("other-version",): replace(document, observed_at="2020-01-09"),
    }})
    ambiguous, feedback = _bind(two_times, {"source": handle, "quote": "新版段。"})
    assert ambiguous is None and "2020-01-09" in feedback and "未知" in feedback
    selected, error = _bind(two_times, {"source": handle, "quote": "新版段。", "time": "2020-01-09"})
    assert error is None and selected.time == "2020-01-09"


def completion(content, *, fenced=False):
    text = json.dumps(content, ensure_ascii=False)
    if fenced:
        text = f"```json\n{text}\n```"
    return httpx.Response(200, json={"choices": [{
        "finish_reason": "stop", "message": {"content": text},
    }]})


def test_r1b_002_sequential_partial_repair_withdrawal_and_decision_retrieval(layer1, tmp_path, monkeypatch):
    monkeypatch.setattr(evidence_tools, "MAX_TOOL_ROUNDS", 1)
    run, _, _ = layer1
    environment = Environment(run)
    snapshots = {cp: environment.snapshot(cp) for cp in environment.order[:3]}
    first = snapshots["CP06"]
    keep = first.search_evidence("稳定段。")[0]["source"]
    withheld = first.search_evidence("离开后返回。")[0]["source"]
    recovered = first.search_evidence("历史保持。")[0]["source"]
    output = {"mode": "HOLD_FOR_EVIDENCE", "assessment": "先补证。", "actions": [],
              "next_step": "复核。", "conditions": []}
    used_tool_output = {**output, "actions": [{"action": "复核", "reason": "依据原文", "sources": [recovered]}]}
    count = 0

    def send(payload):
        nonlocal count
        count += 1
        messages = payload["messages"]
        assert payload["model"] == "deepseek-v4-pro-0813"
        assert {tool["function"]["name"] for tool in payload["tools"]} == {"search_evidence", "read_source"}
        assert "遮蔽段。" not in json.dumps(messages, ensure_ascii=False)
        if count == 1:
            return completion({"evidence": [
                {"source": keep, "quote": "稳定段。"}, {"source": withheld, "quote": "离开后返回。"},
                {"source": keep, "quote": "不存在的原文"},
            ]}, fenced=True)
        if count == 2:
            assert f"第 3 条 {keep}" in messages[-1]["content"]
            assert "不存在的原文" not in messages[-1]["content"]
            assert "稳定段。" not in messages[-1]["content"]
            return completion({"evidence": [{"source": keep, "quote": "仍然无效"}]})
        if count == 3:
            assert "稳定段。" in messages[1]["content"]
            assert "离开后返回。" in messages[1]["content"]
            assert "历史保持。" not in messages[1]["content"]
            return httpx.Response(200, json={"choices": [{"finish_reason": "tool_calls", "message": {"tool_calls": [
                {"id": "t1", "type": "function", "function": {"name": "search_evidence", "arguments": '{"query":"历史保持"}'}},
                {"id": "t2", "type": "function", "function": {"name": "read_source", "arguments": '{"source":"资料 999"}'}},
            ]}}]})
        if count == 4:
            assert payload["tool_choice"] == "none"
            assert "历史保持。" in messages[-3]["content"]
            assert "当前检查点无此可读来源" == messages[-2]["content"]
            assert messages[-1]["role"] == "user"
            return completion(used_tool_output, fenced=True)
        if count == 5:
            user = messages[1]["content"]
            assert "稳定段。" in user and "扩大段。" in user
            assert "离开后返回。" not in user and "历史保持。" not in user
            return completion({"evidence": [{"source": keep, "quote": "稳定段。"}]})
        if count == 6:
            assert "离开后返回。" not in messages[1]["content"]
            return completion(output)
        if count == 7:
            user = messages[1]["content"]
            assert "离开后返回。" in user and "稳定段。" in user
            assert "扩大段。" not in user
            return completion({"evidence": []})
        assert count == 8
        assert "离开后返回。" not in messages[1]["content"]
        return completion(output)

    directory = tmp_path / "seq"
    assert run_pdac_r1b._condition("e-sequential", environment, snapshots, ("Decision", "Evidence"), send, directory) == 0
    assert count == 8
    initial = json.loads((directory / "CP06/memory-after.json").read_bytes())
    after = json.loads((directory / "CP01/memory-after.json").read_bytes())
    assert len(initial["evidence"]) == 2
    assert initial["repair_rejected"][0]["candidate"]["quote"] == "仍然无效"
    assert after["duplicates"] == 1 and after["added"] == []
    assert after["withheld"] == [initial["evidence"][1]["id"]]
    assert after["evidence"] == initial["evidence"][:1]
    receipt = json.loads((directory / "CP06/decision-turn-01.tools.json").read_bytes())
    assert [row["returned_sources"] for row in receipt] == [[recovered], []]


def test_r1b_003_run_release_binds_endpoint_and_exact_permission_before_any_transport(layer1, tmp_path, monkeypatch):
    run, _, _ = layer1
    private = tmp_path / "private"
    private.mkdir()
    off = private / "offline"
    assert run_pdac_r1b.main([str(run), "--through", "CP06", "--output", str(off)]) == 0
    case = json.loads((off / "run.json").read_bytes())["episodes"][0]
    declaration = {
        "provider": "boyu", "endpoint": "https://example.test/v1/chat/completions",
        "model": "deepseek-v4-pro-0813", "episodes": [
            {**case, "deidentification_review": "synthetic", "provider_authorization": "mock"},
        ],
    }
    assert run_pdac_r1b._release_for(case, declaration, declaration["endpoint"])
    assert run_pdac_r1b._release_for(case, declaration, "https://different.test/v1/chat/completions") is None
    declaration["episodes"][0]["checkpoint_permissions"] = {"CP06": "wrong-scope"}
    release = private / "release.json"
    write(release, declaration)
    monkeypatch.setattr(run_pdac_r1b, "load_boyu_settings", lambda _: ModelAPISettings(
        "synthetic", "https://example.test/v1", "deepseek-v4-pro-0813",
    ))
    monkeypatch.setattr(httpx, "Client", lambda **_: pytest.fail("Unverified scope reached transport"))
    blocked = private / "blocked"
    assert run_pdac_r1b.main([str(run), "--through", "CP06", "--output", str(blocked), "--execute", str(release)]) == 1
    assert list(path.name for path in Path(blocked).iterdir()) == ["run.json"]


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
    history = next(
        row["source"]
        for row in Environment(run).full_input("CP06")["history"]
        if texts(row) == ["历史保持。"]
    )
    main(
        [
            str(run),
            "--search",
            "历史保持。",
            "--read",
            history,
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


def test_r1a_001_current_history_matches_replay_and_skips_unneeded_packages(layer1):
    run, _, episode = layer1
    environment = Environment(run)
    expected = {}
    parent = None
    for label in environment.order:
        full = environment.full_input(label)
        view = environment.checkpoint(label, state_predecessor=parent)
        row = episode["checkpoints"][label]
        assert full["decision_time"] == {
            "original": row["decision_boundary"],
            "precision": row["decision_boundary_precision"],
        }
        assert full["history"] == [
            view.read_source(r["source"]) for r in full["history"]
        ]
        expected[label] = full
        parent = label
    assert expected["CP06"]["decision_time"]["precision"] == "DAY"
    assert expected["CP06"]["decision_time"]["original"] == "2020-01-02"
    future = next(
        row["source"]
        for row in expected["CP05"]["history"]
        if "未来资料。" in texts(row)
    )
    assert future not in {row["source"] for row in expected["CP01"]["history"]}
    assert not any("未来资料。" in texts(row) for row in expected["CP01"]["history"])
    for label in reversed(environment.order):
        assert Environment(run).full_input(label) == expected[label]
    # A single later request must not require any other CP's released text.
    for label in environment.order:
        if label != "CP04":
            (run / "memory" / f"{label}.json").unlink()
    assert Environment(run).full_input("CP04") == expected["CP04"]
    with pytest.raises(EnvironmentError, match="CP_BOUNDARY_UNKNOWN"):
        Environment(run).full_input("CP02")


def test_r1a_002_rejects_disagreement_on_published_decision_precision(layer1):
    run, _, episode = layer1
    episode["checkpoints"]["CP06"]["decision_boundary_precision"] = "SECOND"
    write(run / "research/episode.json", episode)
    with pytest.raises(
        EnvironmentError, match="CP package identity, status or digest mismatch"
    ):
        Environment(run).full_input("CP06")


def test_r1a_003_actual_entrypoint_isolates_cps_and_repairs_only_invalid_fields(
    layer1, tmp_path, monkeypatch, capsys
):
    import httpx

    from scripts import run_pdac_r1a
    from scripts.cohort_construction.model_api import ModelAPISettings

    run, _, _ = layer1
    env = Environment(run)
    snapshots = [env.full_input(cp) for cp in env.order]
    dropped = next(
        row["source"]
        for row in snapshots[0]["history"]
        if texts(row) == ["离开后返回。"]
    )
    retained = snapshots[1]["history"][0]["source"]
    replies, sent = [], []
    for index in range(len(snapshots)):
        replies.append(
            {
                "mode": "ADVANCE",
                "assessment": f"合成判断 {index}",
                "next_step": "继续准备",
                "actions": [
                    {"action": "新评估", "reason": "说明", "sources": []},
                    {"action": "维持安排", "reason": "独立说明", "sources": []},
                ],
                "conditions": ["如条件变化再评估"],
            }
        )
    first_draft = replies[1]
    first_draft["actions"][0]["sources"] = [retained, dropped]
    first_draft["conditions"].append(5)
    patch = {
        "/actions/0/sources": [retained],
        "/conditions/1": "如检查提示改变路径则复核",
        "/assessment": "尝试改写有效判断",
        "/actions/1": {"action": "尝试改写另一行动"},
    }
    replies.insert(2, patch)

    def handle(request):
        payload = json.loads(request.content)
        sent.append(payload)
        return httpx.Response(
            200,
            json={
                "model": payload["model"],
                "choices": [
                    {
                        "finish_reason": "stop",
                        "message": {
                            "content": json.dumps(
                                replies[len(sent) - 1], ensure_ascii=False
                            )
                        },
                    }
                ],
                "usage": {
                    "prompt_tokens": 20,
                    "completion_tokens": 10,
                    "total_tokens": 30,
                },
            },
        )

    client = httpx.Client
    monkeypatch.setattr(
        httpx,
        "Client",
        lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs),
    )
    monkeypatch.setattr(
        run_pdac_r1a,
        "load_boyu_settings",
        lambda _: ModelAPISettings(
            "synthetic-key", "https://test.invalid/v1", "irrelevant-model"
        ),
    )
    output = tmp_path / "private" / "r1a"
    assert run_pdac_r1a.main([str(run), "--output", str(output), "--execute"]) == 0
    assert len(sent) == len(snapshots) + 1
    regular = [payload for i, payload in enumerate(sent) if i != 2]
    prompt = run_pdac_r1a.PROMPT.read_text()
    for label, payload, snapshot in zip(env.order, regular, snapshots, strict=True):
        messages = payload["messages"]
        assert [row["role"] for row in messages] == ["system", "user"]
        assert messages[0]["content"] == prompt
        assert json.loads(messages[1]["content"]) == snapshot
        assert "tools" not in payload and "previous_response_id" not in payload
        request_path = output / "episode-01" / label / "decision-1.request.json"
        assert json.loads(request_path.read_bytes())["payload"] == payload
        assert request_path.stat().st_mode & 0o777 == 0o600
    repair_messages = sent[2]["messages"]
    assert repair_messages[:2] == sent[1]["messages"]
    assert json.loads(repair_messages[2]["content"]) == first_draft
    assert "/actions/0/sources" in repair_messages[3]["content"]
    assert "/conditions/1" in repair_messages[3]["content"]
    assert "合成判断 0" not in json.dumps(repair_messages, ensure_ascii=False)
    result_dir = output / "episode-01" / env.order[1]
    result = json.loads((result_dir / "result.json").read_bytes())["output"]
    assert result == {
        **first_draft,
        "actions": [
            {**first_draft["actions"][0], "sources": [retained]},
            first_draft["actions"][1],
        ],
        "conditions": [first_draft["conditions"][0], patch["/conditions/1"]],
    }
    recorded = json.loads((result_dir / "repair-1.response.json").read_bytes())
    assert recorded["usage"]["total_tokens"] == 30
    assert (
        json.loads(
            json.loads(recorded["response_body"])["choices"][0]["message"]["content"]
        )
        == patch
    )
    assert "合成判断" not in capsys.readouterr().out
