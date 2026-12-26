"""Regression tests for Phase 1.5 N=160 incremental scaling and MiniMax-M4 Harness runner."""

from __future__ import annotations

import asyncio
from hashlib import sha256
import json
from pathlib import Path
import sqlite3
import time
from types import SimpleNamespace

import pytest

from scripts.cohort_construction.track_b_observable.v30 import harness_batch_runner as hbr


def test_dashscope_hard_redline_rejected(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="V30_FORBIDDEN_PROVIDER_CHANNEL"):
        hbr._resolve_minimax_key("DASHSCOPE_API_KEY")
    with pytest.raises(ValueError, match="V30_FORBIDDEN_PROVIDER_CHANNEL"):
        hbr.run_single_patient_worker(
            patient_row={
                "phase15_alias": "P15-999",
                "patient_uid": "u1",
                "archive_relpath": "x.json",
            },
            raw_pdac_dir=tmp_path,
            out_dir=tmp_path,
            harness_code_root=tmp_path,
            base_url="https://dashscope.aliyuncs.com/compatible-mode/v1",
        )
    with pytest.raises(ValueError, match="V30_FORBIDDEN_PROVIDER_CHANNEL"):
        hbr.probe_minimax_endpoints(base_url="https://other.example/v1")
    with pytest.raises(ValueError, match="V30_FORBIDDEN_HARNESS_MODEL"):
        hbr.probe_minimax_endpoints(model="another-model")


def test_project_raw_bundle_to_delivery_schema_and_clocks(tmp_path: Path) -> None:
    bundle = {
        "documents_all": [
            {
                "文书名称": "入院记录",
                "document_text": "主诉：上腹痛1月。",
                "create_time": "2024-05-01 10:00:00",
                "admission_time": "2024-05-01 09:00:00",
                "source_record_key": "doc-key-1",
            }
        ],
        "imaging_all": [
            {
                "index_report_uid": "img-uid-1",
                "exam_method": "腹部增强CT",
                "exam_datetime": "2024-05-02 14:30:00",
                "available_time_status": "时间未认证",
                "original_findings": "胰头占位",
                "original_impression": "考虑胰腺癌",
            }
        ],
        "laboratory_original_L1_all": [
            {
                "检验项目名称": "CA19-9",
                "检验结果值": "350",
                "检验结果单位": "U/mL",
                "结果正常标志": "H",
                "送检时间": None,
                "报告时间": "2024-05-02 12:00:00",
                "检验参考值": "<37",
                "row_hash": "lab-hash-1",
            }
        ],
        "pathology_source_rows_all": [
            {
                "病理号": "P24001",
                "标本类型": "穿刺",
                "标本名称": "胰头穿刺",
                "报告日期": "2024-05-05 16:00",
                "病理诊断": "腺癌",
                "source_record_key": "path-key-1",
            }
        ],
    }
    annex_path, info = hbr.project_raw_bundle_to_delivery(bundle, "abc123", "SCALE-01", tmp_path)
    assert annex_path.is_file()
    assert info["total_sources"] == 4
    assert info["source_counts"] == {"document": 1, "imaging": 1, "lab": 1, "pathology": 1}

    idx = json.loads((tmp_path / "packaging" / "delivery_file_index.json").read_text(encoding="utf-8"))
    assert idx["authorized_aliases"] == ["SCALE-01"]
    assert idx["files"][0]["sha256"] == info["delivery_file_sha256"]

    # Uncertified imaging report_time must remain null/NOT_DELIVERED with canonical UPPERCASE roles & precisions
    delivery = json.loads(annex_path.read_text(encoding="utf-8"))
    img_src = next(s for s in delivery["sources"] if s["type"] == "imaging")
    rep_clk = next(c for c in img_src["clocks"] if c["field_label"] == "report_time")
    exam_clk = next(c for c in img_src["clocks"] if c["field_label"] == "exam_time")
    assert rep_clk["parsed_value"] is None and rep_clk["precision"] is None and rep_clk["status"] == "NOT_DELIVERED"
    assert exam_clk["role"] == "EXAMINED" and exam_clk["precision"] == "SECOND" and exam_clk["status"] == "OBSERVED"


def test_minimax_stray_tool_calls_adapter_converts_to_json_content(monkeypatch) -> None:
    class _FakeInnerCompletions:
        async def create(self, **kwargs):
            assert kwargs["extra_body"]["reasoning_effort"] == "low"
            tc = SimpleNamespace(
                id="call_1",
                type="function",
                function=SimpleNamespace(name="search_sources", arguments='{"query": "SMV", "limit": 12}'),
            )
            msg = SimpleNamespace(content=None, tool_calls=[tc])
            choice = SimpleNamespace(message=msg, finish_reason="tool_calls")
            return SimpleNamespace(choices=[choice])

    class _FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            self.base_url = kwargs.get("base_url")
            self.chat = SimpleNamespace(completions=_FakeInnerCompletions())

        async def close(self):
            return None

    import openai

    monkeypatch.setattr(openai, "AsyncOpenAI", _FakeAsyncOpenAI)
    proxy = hbr._make_reasoning_effort_client("k1", hbr.DEFAULT_MINIMAX_BASE_URL, "low")
    resp = asyncio.run(proxy.chat.completions.create(model="MiniMax-M4", messages=[]))
    choice = resp.choices[0]
    assert choice.finish_reason == "stop"
    assert choice.message.tool_calls is None
    parsed = json.loads(choice.message.content)
    assert parsed == {"tool_calls": [{"name": "search_sources", "arguments": {"query": "SMV", "limit": 12}}]}


@pytest.mark.parametrize("value", [
    {"subcohort_tags": ["CONTROL_R0_UNCOMPLICATED"]},
    {"turns": [{"user": {"text": "ENRICHED_ABORTED_OR_R1R2"}}]},
])
def test_packet_rejects_outcome_strata(value) -> None:
    with pytest.raises(ValueError, match="LEAKAGE"):
        hbr._assert_no_outcome_fields_in_packet(value, context_label="wire-packet")


def test_resume_keeps_usable_replies_and_guards_unresolved_requests(tmp_path: Path) -> None:
    """V30-HARNESS-REPLAY-001: recover the latest attempt and guard older unresolved calls."""
    older = tmp_path / "attempt-1" / "construction"
    latest = tmp_path / "attempt-2" / "construction"
    for stage, statuses in ((older, ("SUCCESS", "IN_FLIGHT")), (latest, ("SUCCESS",))):
        stage.mkdir(parents=True)
        (stage / "run_config.json").write_text(json.dumps({"model": "MiniMax-M4", "provider_profile": "matching"}))
        with sqlite3.connect(stage / "runs.sqlite3") as con:
            con.execute("CREATE TABLE model_invocations (status TEXT, result_json TEXT)")
            con.executemany("INSERT INTO model_invocations VALUES (?, NULL)", [(status,) for status in statuses])
    replay, guard = hbr._discover_recoverable_stage_dirs(tmp_path, "construction", "MiniMax-M4", {"matching"})
    assert replay == [latest, older]
    assert guard == [older]
    assert hbr._discover_recoverable_stage_dirs(tmp_path, "construction", "MiniMax-M4", {"other"}) == ([], [])


def test_resume_binds_packet_to_locked_patient_and_split(tmp_path: Path) -> None:
    alias = "P15-001"
    subject = {"phase15_alias": alias, "patient_uid": "synthetic", "split": "DEV_EVOLUTION", "subcohort_track": "REPRESENTATIVE"}
    packet = tmp_path / "packets" / alias / "packet.json"
    receipt = tmp_path / "runs" / alias / "harness_run_receipt.json"
    packet.parent.mkdir(parents=True)
    receipt.parent.mkdir(parents=True)
    packet.write_text(json.dumps({
        "patient_id": alias, "packet_source": "LLM_EPISODE_HARNESS_MINIMAX_M4",
        "harness_model": hbr.DEFAULT_MINIMAX_MODEL, "harness_base_url": hbr.DEFAULT_MINIMAX_BASE_URL,
        "delivery_clock_schema_version": hbr.DELIVERY_CLOCK_SCHEMA_VERSION,
        "cp_ids": ["CP01"], "turns": [{"cp": "CP01", "user": {"question": "Proceed?"}}],
    }))
    receipt.write_text(json.dumps({
        "patient_id": alias, "patient_uid": subject["patient_uid"], "split": subject["split"],
        "subcohort_track": subject["subcohort_track"], "status": "COMPLETE",
        "model": hbr.DEFAULT_MINIMAX_MODEL, "base_url": hbr.DEFAULT_MINIMAX_BASE_URL,
        "delivery_info": {"delivery_clock_schema_version": hbr.DELIVERY_CLOCK_SCHEMA_VERSION},
        "cp_ids": ["CP01"], "zero_outcome_leakage_verified": True,
        "packet_sha256": sha256(packet.read_bytes()).hexdigest(),
    }))
    assert hbr._load_complete_packet(tmp_path, subject)["resumed_from_cache"] is True
    with pytest.raises(ValueError, match="BINDING_MISMATCH"):
        hbr._load_complete_packet(tmp_path, {**subject, "split": "TEST_HELD_OUT", "patient_uid": "other"})

    # Legacy packets lacking canonical clock schema version must NOT be resumed
    receipt.write_text(json.dumps({
        "patient_id": alias, "patient_uid": subject["patient_uid"], "split": subject["split"],
        "subcohort_track": subject["subcohort_track"], "status": "COMPLETE",
        "model": hbr.DEFAULT_MINIMAX_MODEL, "base_url": hbr.DEFAULT_MINIMAX_BASE_URL,
        "cp_ids": ["CP01"], "zero_outcome_leakage_verified": True,
        "packet_sha256": sha256(packet.read_bytes()).hexdigest(),
    }))
    assert hbr._load_complete_packet(tmp_path, subject) is None


def test_reported_tokens_are_counted_once_per_attempt(tmp_path: Path) -> None:
    call = {"stage": "discovery", "cache_hit": True, "usage": {"total_tokens": 99}, "attempts": [{"http_status": 429}]}
    (tmp_path / "calls.jsonl").write_text(json.dumps(call) + "\n")
    artifact = tmp_path / "artifacts" / "inv-attempt-1" / "1" / "attempt.json"
    artifact.parent.mkdir(parents=True)
    artifact.write_text(json.dumps({"http_status": 503, "provider_retry_after_seconds": 300, "usage": {"status": "UNKNOWN"}}))
    metrics = hbr._collect_call_metrics([tmp_path])
    assert metrics["http_503_count"] == 1 and metrics["http_429_count"] == 0
    assert metrics["provider_attempt_records"] == 1 and metrics["total_tokens"] == 0
    assert metrics["gateway_retry_not_before_epoch"] == artifact.stat().st_mtime + 300


def test_single_rate_limit_steps_down_after_wave(tmp_path: Path, monkeypatch) -> None:
    selection = tmp_path / "selection.json"
    aliases = [f"P15-{n:03}" for n in range(1, 16)]
    selection.write_text(json.dumps({"patients": [{"phase15_alias": alias} for alias in aliases]}))
    monkeypatch.setattr(hbr, "_resolve_minimax_keys", lambda *args: [("TEST_KEY", "synthetic")])
    tick = [1000.0]

    def sleep(seconds):
        tick[0] += seconds

    monkeypatch.setattr(hbr, "time", SimpleNamespace(time=lambda: tick[0], sleep=sleep, monotonic=time.monotonic))

    def complete(**kwargs):
        alias = kwargs["patient_id"]
        return {"patient_id": alias, "status": "COMPLETE", "metrics": {"http_429_count": int(alias == "P15-004")}}

    monkeypatch.setattr(hbr, "_spawn_patient_subprocess", complete)
    summary = hbr.run_stepped_batch(
        selection_path=selection, out_dir=tmp_path, harness_code_root=tmp_path,
        raw_pdac_dir=tmp_path, schedule=[3, 6, 8, 10],
    )
    assert summary["completed_count"] == 15
    assert [row["concurrency"] for row in summary["wave_history"]] == [3, 6, 3, 3]
    assert summary["wave_history"][1]["next_action"] == "STEP_DOWN_TO_3"


def test_worker_client_rotates_to_backup_key_on_rate_limit_and_503(monkeypatch) -> None:
    import httpx
    import openai

    calls: list[str] = []

    class _FakeInnerCompletions:
        def __init__(self, key: str) -> None:
            self._key = key

        async def create(self, **kwargs):
            calls.append(self._key)
            if self._key == "primary-key":
                req = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
                resp = httpx.Response(503, request=req, headers={"retry-after": "300"})
                raise openai.InternalServerError("overloaded", response=resp, body=None)
            msg = SimpleNamespace(content='{"ok": true}', tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")])

    class _FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            self.base_url = kwargs.get("base_url")
            self.chat = SimpleNamespace(completions=_FakeInnerCompletions(kwargs["api_key"]))

        async def close(self):
            return None

    monkeypatch.setattr(openai, "AsyncOpenAI", _FakeAsyncOpenAI)
    proxy = hbr._make_reasoning_effort_client(
        "primary-key",
        hbr.DEFAULT_MINIMAX_BASE_URL,
        "low",
        backup_api_keys=("backup-key",),
    )
    resp = asyncio.run(proxy.chat.completions.create(model="MiniMax-M4", messages=[]))
    assert calls == ["primary-key", "backup-key"]
    assert resp.choices[0].message.content == '{"ok": true}'


def test_streaming_stray_tool_calls_adapted_to_json_content(monkeypatch) -> None:
    import openai

    class _FakeStream:
        response = None
        _request_id = "req-stream-1"

        async def close(self):
            return None

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            yield SimpleNamespace(
                id="cmpl-1",
                model="MiniMax-M4",
                choices=[SimpleNamespace(
                    index=0,
                    finish_reason=None,
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[SimpleNamespace(index=0, function=SimpleNamespace(name="search_sources", arguments='{"query":'))],
                    ),
                )],
            )
            yield SimpleNamespace(
                id="cmpl-1",
                model="MiniMax-M4",
                choices=[SimpleNamespace(
                    index=0,
                    finish_reason="tool_calls",
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[SimpleNamespace(index=0, function=SimpleNamespace(name=None, arguments=' "CA19-9"}'))],
                    ),
                )],
            )

    class _FakeInnerCompletions:
        async def create(self, **kwargs):
            assert kwargs.get("stream") is True
            return _FakeStream()

    class _FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            self.base_url = kwargs.get("base_url")
            self.chat = SimpleNamespace(completions=_FakeInnerCompletions())

        async def close(self):
            return None

    monkeypatch.setattr(openai, "AsyncOpenAI", _FakeAsyncOpenAI)
    proxy = hbr._make_reasoning_effort_client("k1", hbr.DEFAULT_MINIMAX_BASE_URL, "low")

    async def _collect():
        stream = await proxy.chat.completions.create(model="MiniMax-M4", messages=[], stream=True)
        out = []
        async for chunk in stream:
            out.append(chunk)
        return out

    chunks = asyncio.run(_collect())
    assert len(chunks) == 1
    assert chunks[0].choices[0].finish_reason == "stop"
    assert json.loads(chunks[0].choices[0].delta.content) == {
        "tool_calls": [{"name": "search_sources", "arguments": {"query": "CA19-9"}}]
    }


def test_v30_gateway_fast_fails_long_retry_after_and_keeps_nonstream_recovery_profile() -> None:
    import httpx
    import openai
    from pancreatic_agent.sequential.contracts import canonical_sha256
    from pancreatic_agent.sequential.model_gateway import (
        OpenAISDKAdapter,
        ProviderObservation,
        UnifiedModelGateway,
    )

    v30_cls = hbr._build_v30_gateway_class(
        UnifiedModelGateway,
        ProviderObservation,
        canonical_sha256,
        max_retry_after_seconds=60.0,
    )
    nonstream_adapter = OpenAISDKAdapter(
        api_key="k",
        base_url=hbr.DEFAULT_MINIMAX_BASE_URL,
        streaming=False,
        stream_idle_timeout_seconds=None,
    )
    stream_adapter = OpenAISDKAdapter(
        api_key="k",
        base_url=hbr.DEFAULT_MINIMAX_BASE_URL,
        streaming=True,
        stream_idle_timeout_seconds=120.0,
    )
    nonstream_gw = UnifiedModelGateway(nonstream_adapter)
    stream_gw = v30_cls(stream_adapter)
    assert nonstream_gw.provider_profile in stream_gw.episode_recovery_provider_profiles

    req = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
    resp_300 = httpx.Response(503, request=req, headers={"retry-after": "300"})
    exc_300 = openai.InternalServerError("busy", response=resp_300, body=None)
    obs_300 = v30_cls._classify_development_exception(exc_300, [exc_300])
    assert obs_300.http_status == 503
    assert obs_300.retry_after_seconds == 300.0
    assert obs_300.retryable is False

    resp_10 = httpx.Response(503, request=req, headers={"retry-after": "10"})
    exc_10 = openai.InternalServerError("brief", response=resp_10, body=None)
    obs_10 = v30_cls._classify_development_exception(exc_10, [exc_10])
    assert obs_10.retryable is True


def test_probe_checks_all_configured_keys_even_when_primary_gets_503(monkeypatch) -> None:
    import httpx

    monkeypatch.setattr(hbr, "_resolve_minimax_keys", lambda *args: [("KEY_1", "sec1"), ("KEY_2", "sec2")])
    seen: list[str] = []

    class _FakeClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def post(self, url, headers=None, json=None):
            auth = (headers or {}).get("Authorization", "")
            seen.append(auth)
            req = httpx.Request("POST", url)
            if "sec1" in auth:
                return httpx.Response(503, request=req, headers={"retry-after": "300"}, json={"error": {"type": "api_error", "message": "busy"}})
            return httpx.Response(200, request=req, json={"model": "MiniMax-M4", "choices": [{"message": {"content": '{"ready":true}'}}]})

    monkeypatch.setattr(httpx, "Client", _FakeClient)
    result = hbr.probe_minimax_endpoints()
    assert len(seen) == 2
    assert result["ready"] is True
    assert result["endpoints"][0]["ok_keys"] == ["KEY_2"]



def test_worker_client_retries_connection_reset_with_backoff_and_rotation(monkeypatch) -> None:
    import httpx
    import openai

    calls: list[str] = []
    sleeps: list[float] = []

    async def _fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    monkeypatch.setattr(hbr.asyncio, "sleep", _fake_sleep)

    class _FakeInnerCompletions:
        def __init__(self, key: str) -> None:
            self._key = key

        async def create(self, **kwargs):
            calls.append(self._key)
            if len(calls) <= 3:
                req = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
                raise openai.APIConnectionError(message="Connection error.", request=req) from ConnectionResetError(54, "Connection reset by peer")
            msg = SimpleNamespace(content='{"ok": true}', tool_calls=None)
            return SimpleNamespace(choices=[SimpleNamespace(message=msg, finish_reason="stop")])

    class _FakeAsyncOpenAI:
        def __init__(self, **kwargs):
            self.base_url = kwargs.get("base_url")
            self.chat = SimpleNamespace(completions=_FakeInnerCompletions(kwargs["api_key"]))

        async def close(self):
            return None

    monkeypatch.setattr(openai, "AsyncOpenAI", _FakeAsyncOpenAI)
    proxy = hbr._make_reasoning_effort_client(
        "primary-key",
        hbr.DEFAULT_MINIMAX_BASE_URL,
        "low",
        backup_api_keys=("backup-key",),
        transport_retry_attempts=4,
        transport_retry_backoff_seconds=2.0,
    )
    resp = asyncio.run(proxy.chat.completions.create(model="MiniMax-M4", messages=[]))
    assert calls == ["primary-key", "backup-key", "primary-key", "backup-key"]
    assert sleeps == [2.0, 4.0, 8.0]
    assert resp.choices[0].message.content == '{"ok": true}'


def test_v30_gateway_reclassifies_pre_header_connection_reset_as_retryable_provider_error() -> None:
    import httpx
    import openai
    from pancreatic_agent.sequential.contracts import canonical_sha256
    from pancreatic_agent.sequential.model_gateway import (
        ProviderObservation,
        UnifiedModelGateway,
    )

    v30_cls = hbr._build_v30_gateway_class(
        UnifiedModelGateway,
        ProviderObservation,
        canonical_sha256,
    )
    req = httpx.Request("POST", "https://example.invalid/v1/chat/completions")
    rst = ConnectionResetError(54, "Connection reset by peer")
    read_err = httpx.ReadError("reset")
    read_err.__cause__ = rst
    api_err = openai.APIConnectionError(message="Connection error.", request=req)
    api_err.__cause__ = read_err

    obs = v30_cls._classify_development_exception(api_err, [api_err, read_err, rst])
    assert obs.status == "PROVIDER_ERROR"
    assert obs.error_code == "PROVIDER_CONNECTION_RESET_BEFORE_HEADERS"
    assert obs.retryable is True
    assert obs.outcome_unknown is False


def test_clear_stale_guards_skips_in_flight_ledgers_and_collects_unresolved_unknowns(tmp_path: Path) -> None:
    in_flight_dir = tmp_path / "attempt-1" / "construction"
    ok_dir = tmp_path / "attempt-2" / "construction"
    unknown_dir = tmp_path / "attempt-3" / "construction"

    for stage, rows in (
        (in_flight_dir, [("inv-if", "sha-if", "IN_FLIGHT", None)]),
        (ok_dir, [("inv-ok1", "sha-1", "SUCCESS", None), ("inv-ok2", "sha-2", "SUCCESS", None)]),
        (
            unknown_dir,
            [
                ("inv-ok3", "sha-3", "SUCCESS", None),
                ("inv-unk-resolved", "sha-2", "EXTERNAL_OUTCOME_UNKNOWN", None),
                ("inv-unk-open", "sha-4", "EXTERNAL_OUTCOME_UNKNOWN", None),
            ],
        ),
    ):
        stage.mkdir(parents=True)
        (stage / "run_config.json").write_text(json.dumps({"model": "MiniMax-M4", "provider_profile": "matching"}))
        with sqlite3.connect(stage / "runs.sqlite3") as con:
            con.execute(
                "CREATE TABLE model_invocations (invocation_id TEXT, request_sha256 TEXT, status TEXT, result_json TEXT)"
            )
            con.executemany("INSERT INTO model_invocations VALUES (?, ?, ?, ?)", rows)

    replay, guard = hbr._discover_recoverable_stage_dirs(
        tmp_path, "construction", "MiniMax-M4", {"matching"}, clear_stale_guards=True
    )
    assert replay == [unknown_dir, ok_dir]
    assert guard == []
    assert hbr._collect_retryable_unknown_invocations(replay) == ("inv-unk-open",)


def test_boyu_default_gateway_and_cross_gateway_recovery_profiles() -> None:
    from pancreatic_agent.sequential.contracts import canonical_sha256
    from pancreatic_agent.sequential.model_gateway import (
        OpenAISDKAdapter,
        ProviderObservation,
        UnifiedModelGateway,
    )

    assert hbr.DEFAULT_MINIMAX_BASE_URL == "https://apicz.boyuerichdata.com/v1"
    assert hbr.DEFAULT_MINIMAX_API_KEY_ENV == "BOYU_API_KEY"
    assert hbr.DEFAULT_MINIMAX_BACKUP_KEY_ENV is None
    assert hbr.LEGACY_MINIMAX_BASE_URL in hbr.ALLOWED_MINIMAX_BASE_URLS

    v30_cls = hbr._build_v30_gateway_class(
        UnifiedModelGateway,
        ProviderObservation,
        canonical_sha256,
    )
    boyu_raw = OpenAISDKAdapter(
        api_key="k",
        base_url=hbr.DEFAULT_BOYU_BASE_URL,
        streaming=True,
        stream_idle_timeout_seconds=120.0,
    )
    boyu_gw = v30_cls(hbr._V30RetryableStreamAdapter(boyu_raw, ProviderObservation))

    legacy_nonstream_gw = UnifiedModelGateway(
        OpenAISDKAdapter(
            api_key="k",
            base_url=hbr.LEGACY_MINIMAX_BASE_URL,
            streaming=False,
            stream_idle_timeout_seconds=None,
        )
    )
    legacy_stream_gw = UnifiedModelGateway(
        OpenAISDKAdapter(
            api_key="k",
            base_url=hbr.LEGACY_MINIMAX_BASE_URL,
            streaming=True,
            stream_idle_timeout_seconds=120.0,
        )
    )
    assert legacy_nonstream_gw.provider_profile in boyu_gw.episode_recovery_provider_profiles
    assert legacy_stream_gw.provider_profile in boyu_gw.episode_recovery_provider_profiles


def test_retryable_stream_adapter_marks_stream_error_retryable() -> None:
    from pancreatic_agent.sequential.model_gateway import ProviderObservation

    class _FakeAdapter:
        async def send_once(self, request):
            return ProviderObservation(
                status="PROVIDER_ERROR",
                error_code="PROVIDER_STREAM_ERROR",
                retryable=False,
            )

        async def aclose(self):
            return None

    inner = _FakeAdapter()
    wrapped = hbr._V30RetryableStreamAdapter(inner, ProviderObservation)
    assert wrapped.adapter is inner
    obs = asyncio.run(wrapped.send_once(object()))
    assert obs.status == "PROVIDER_ERROR"
    assert obs.error_code == "PROVIDER_STREAM_ERROR"
    assert obs.retryable is True


def test_collect_retryable_unknown_deduplicates_by_logical_request_key(tmp_path: Path) -> None:
    att1 = tmp_path / "attempt-1" / "construction"
    att2 = tmp_path / "attempt-2" / "construction"
    for stage in (att1, att2):
        (stage / "requests").mkdir(parents=True)

    # Same logical request (stage, unit, messages) with different request_id & timeout_seconds -> different request_sha256
    req_resolved_1 = {
        "request_sha256": "sha-att1-resolved",
        "stage": "discovery",
        "unit": "step-1",
        "request": {"request_id": "req-1", "timeout_seconds": 360.0, "messages": [{"role": "user", "content": "A"}]},
    }
    req_resolved_2 = {
        "request_sha256": "sha-att2-resolved",
        "stage": "discovery",
        "unit": "step-1",
        "request": {"request_id": "req-2", "timeout_seconds": 300.0, "messages": [{"role": "user", "content": "A"}]},
    }
    req_open = {
        "request_sha256": "sha-att1-open",
        "stage": "discovery",
        "unit": "step-2",
        "request": {"request_id": "req-3", "timeout_seconds": 360.0, "messages": [{"role": "user", "content": "B"}]},
    }
    (att1 / "requests" / "001.request.json").write_text(json.dumps(req_resolved_1), encoding="utf-8")
    (att1 / "requests" / "002.request.json").write_text(json.dumps(req_open), encoding="utf-8")
    (att2 / "requests" / "001.request.json").write_text(json.dumps(req_resolved_2), encoding="utf-8")

    with sqlite3.connect(att1 / "runs.sqlite3") as con:
        con.execute("CREATE TABLE model_invocations (invocation_id TEXT, request_sha256 TEXT, status TEXT, result_json TEXT)")
        con.executemany(
            "INSERT INTO model_invocations VALUES (?, ?, ?, ?)",
            [
                ("inv-resolved-earlier", "sha-att1-resolved", "EXTERNAL_OUTCOME_UNKNOWN", None),
                ("inv-still-open", "sha-att1-open", "EXTERNAL_OUTCOME_UNKNOWN", None),
            ],
        )
    with sqlite3.connect(att2 / "runs.sqlite3") as con:
        con.execute("CREATE TABLE model_invocations (invocation_id TEXT, request_sha256 TEXT, status TEXT, result_json TEXT)")
        con.execute(
            "INSERT INTO model_invocations VALUES (?, ?, ?, ?)",
            ("inv-succeeded-later", "sha-att2-resolved", "SUCCESS", None),
        )

    assert hbr._collect_retryable_unknown_invocations([att2, att1]) == ("inv-still-open",)


def test_streaming_stray_tool_calls_adapted_after_leading_whitespace() -> None:
    class _FakeStream:
        response = None
        _request_id = "req-ws-1"

        async def close(self):
            return None

        def __aiter__(self):
            return self._gen()

        async def _gen(self):
            yield SimpleNamespace(
                id="cmpl-ws",
                model="MiniMax-M4",
                choices=[SimpleNamespace(index=0, finish_reason=None, delta=SimpleNamespace(content="\n", tool_calls=None))],
            )
            yield SimpleNamespace(
                id="cmpl-ws",
                model="MiniMax-M4",
                choices=[SimpleNamespace(
                    index=0,
                    finish_reason="tool_calls",
                    delta=SimpleNamespace(
                        content=None,
                        tool_calls=[SimpleNamespace(index=0, function=SimpleNamespace(name="read_source", arguments='{"source_id": "S1"}'))],
                    ),
                )],
            )

    async def _collect():
        proxy = hbr._StrayToolCallsStreamProxy(_FakeStream())
        return [c async for c in proxy]

    chunks = asyncio.run(_collect())
    assert len(chunks) == 1
    assert chunks[0].choices[0].finish_reason == "stop"
    assert chunks[0].choices[0].delta.tool_calls is None
    assert json.loads(chunks[0].choices[0].delta.content) == {
        "tool_calls": [{"name": "read_source", "arguments": {"source_id": "S1"}}]
    }


def test_generous_e2e_defaults_and_empty_request_id_sanitization() -> None:
    from pancreatic_agent.sequential.model_gateway import ProviderObservation

    assert hbr.DEFAULT_MAX_STEPS_PER_TURN == 48
    assert hbr.DEFAULT_CONTEXT_TOKENS == 500_000
    assert hbr.DEFAULT_MAX_OUTPUT_TOKENS == 32_768

    class _EmptyIdAdapter:
        async def send_once(self, request):
            return ProviderObservation(
                status="SUCCESS",
                provider_request_id="",
                http_request_id="   ",
            )

        async def aclose(self):
            return None

    wrapped = hbr._V30RetryableStreamAdapter(_EmptyIdAdapter(), ProviderObservation)
    obs = asyncio.run(wrapped.send_once(object()))
    assert obs.provider_request_id is None
    assert obs.http_request_id is None


def test_projected_clocks_integrate_with_frozen_evidence_visibility(tmp_path: Path) -> None:
    """Projected clocks must be parsed by frozen evidence_visibility so pre-CP labs/docs/imaging auto-release."""
    import subprocess
    import sys

    bundle = {
        "documents_all": [
            {
                "文书名称": "首次病程记录",
                "document_text": "2024-04-11 22:43\u3000\u3000首次病程记录\n患者因上腹痛入院。",
                "create_time": "2024-04-11 22:44:47",
                "admission_time": "2024-04-11 18:54:01",
                "source_record_key": "doc-pre",
            },
            {
                "文书名称": "刘文宇主治医师首次查房记录",
                "document_text": "2024-04-12 16:44\u3000\u3000刘文宇主治医师首次查房记录\n查房见病情稳定。",
                "create_time": "2024-05-04 16:44:22",
                "admission_time": "2024-04-11 18:54:01",
                "source_record_key": "doc-delayed-entry",
            },
        ],
        "imaging_all": [
            {
                "index_report_uid": "img-pre-uncert",
                "exam_method": "胰腺增强CT",
                "exam_datetime": "2024-04-12 09:30:00",
                "available_time_status": "来源检查日期/时间；签发及阅片时点未认证",
                "original_findings": "胰头见2.5cm低密度灶。",
                "original_impression": "考虑胰头癌。",
            },
            {
                "index_report_uid": "img-pre-cert",
                "exam_method": "胸部CT",
                "exam_datetime": "2024-04-12 08:00:00",
                "report_datetime": "2024-04-12 11:00:00",
                "available_time_status": "已认证",
                "original_findings": "双肺未见明确转移灶。",
                "original_impression": "双肺未见异常。",
            },
            {
                "index_report_uid": "img-post",
                "exam_method": "术后复查MR",
                "exam_datetime": "2024-04-20 10:00:00",
                "available_time_status": "来源检查日期/时间；签发及阅片时点未认证",
                "original_findings": "术后改变。",
                "original_impression": "术后改变。",
            },
        ],
        "laboratory_original_L1_all": [
            {
                "检验项目名称": "CA19-9",
                "检验结果值": "350",
                "检验结果单位": "U/mL",
                "结果正常标志": "H",
                "送检时间": "2024-04-11 20:45:30",
                "报告时间": "2024-04-12 10:38:16",
                "检验参考值": "<37",
                "检验单号": "24D1256982",
                "标本": "血",
                "row_hash": "lab-pre",
            },
            {
                "检验项目名称": "CA19-9",
                "检验结果值": "45",
                "检验结果单位": "U/mL",
                "结果正常标志": "H",
                "送检时间": "2024-04-20 08:00:00",
                "报告时间": "2024-04-20 11:00:00",
                "检验参考值": "<37",
                "检验单号": "24D2000001",
                "标本": "血",
                "row_hash": "lab-post",
            },
        ],
        "pathology_source_rows_all": [
            {
                "病理号": "2407273",
                "标本类型": "大标本",
                "取材日期": "2024-04-18",
                "报告日期": "2024-04-22 15:06",
                "病理诊断": "胰头导管腺癌",
                "source_record_key": "path-post",
            }
        ],
    }
    delivery_dir = tmp_path / "delivery"
    prep_dir = tmp_path / "prep"
    annex_path, info = hbr.project_raw_bundle_to_delivery(bundle, "sha-test", "SCALE-01", delivery_dir)
    assert info["delivery_clock_schema_version"] == hbr.DELIVERY_CLOCK_SCHEMA_VERSION

    probe_code = """
import json, sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.evidence_visibility import (
    AVAILABLE, UNAVAILABLE, UNRESOLVED, Checkpoint, CheckpointVisibility, VisibilityPool, clock_window,
)
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE, prepare_sources

annex_path, prep_dir = Path(sys.argv[2]), Path(sys.argv[3])
alias, sources, _ = prepare_sources(annex_path, prep_dir, authorization_basis=DEVELOPMENT_SCOPE, expected_alias="SCALE-01")
binding = SourceBinding(alias, sources)
handles = {f"S{i:04d}": h for i, h in enumerate(binding.sources, start=1)}
pool = VisibilityPool(binding, handles, {})
cp = Checkpoint("CP01", "vis-CP01", "2024-04-13 10:00:00", clock_window("2024-04-13 10:00:00"), None, None)
vis = CheckpointVisibility(cp, pool)

by_title = {src.source_title: (h, vis.defaults[h], pool.clocks[h]) for h, src in pool.sources.items()}
assert by_title["首次病程记录"][1].status == AVAILABLE, by_title["首次病程记录"][1]
assert by_title["胸部CT"][1].status == AVAILABLE, by_title["胸部CT"][1]
lab_pre_handle = next(h for h, src in pool.sources.items() if src.clinical_source_type == "检验" and "[检验结果值]\\n350" in src.text)
lab_post_handle = next(h for h, src in pool.sources.items() if src.clinical_source_type == "检验" and "[检验结果值]\\n45" in src.text)
assert vis.defaults[lab_pre_handle].status == AVAILABLE, vis.defaults[lab_pre_handle]
assert vis.defaults[lab_post_handle].status == UNAVAILABLE, vis.defaults[lab_post_handle]
assert by_title["术后复查MR"][1].status == UNAVAILABLE, by_title["术后复查MR"][1]
assert by_title["原始病理报告"][1].status == UNAVAILABLE, by_title["原始病理报告"][1]

img_uncert_handle = by_title["胰腺增强CT"][0]
assert vis.defaults[img_uncert_handle].status == UNRESOLVED
assert vis.defaults[img_uncert_handle].reason == "REPORT_CLOCK_UNKNOWN"
assert img_uncert_handle in vis.delayed_report_candidates()

delayed_clocks = by_title["刘文宇主治医师首次查房记录"][2]
body_clk = next(c for c in delayed_clocks if c.raw["role"] == "DOCUMENTED_IN_BODY")
assert body_clk.window is not None and body_clk.raw["parsed_value"] == "2024-04-12 16:44:00" and body_clk.raw["precision"] == "MINUTE"

_, memory = vis.materialize([])
mem_types = {e["type"] for e in memory["evidence"]}
assert {"临床文书", "检验", "影像"}.issubset(mem_types), mem_types
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe_code, str(hbr.DEFAULT_HARNESS_FROZEN_CODE.resolve()), str(annex_path), str(prep_dir)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"


def test_mandatory_imaging_report_time_supplement_startup_guard(tmp_path: Path, monkeypatch) -> None:
    """Episode Harness must refuse to start if 报告时间补充表.csv is missing, empty, or malformed."""
    monkeypatch.delenv(hbr.IMAGING_REPORT_TIME_CSV_ENV, raising=False)
    monkeypatch.setattr(hbr, "_load_env_local", lambda *a, **kw: {})

    # 1. Missing CSV when repo/raw_pdac_dir lack it
    with pytest.raises(FileNotFoundError, match="V30_MISSING_IMAGING_REPORT_TIME_SUPPLEMENT"):
        hbr.resolve_imaging_report_time_csv(None, raw_pdac_dir=tmp_path, repo_root=tmp_path)

    # 2. Missing explicit path blocks run_single_patient_worker BEFORE any LLM call
    with pytest.raises(FileNotFoundError, match="V30_MISSING_IMAGING_REPORT_TIME_SUPPLEMENT"):
        hbr.run_single_patient_worker(
            patient_row={"phase15_alias": "P15-004", "patient_uid": "u-test", "archive_relpath": "x.json"},
            raw_pdac_dir=tmp_path,
            out_dir=tmp_path,
            harness_code_root=tmp_path,
            imaging_report_time_csv=tmp_path / "does_not_exist.csv",
        )

    # 3. Missing required columns fails fast
    bad_cols = tmp_path / "bad_cols.csv"
    bad_cols.write_text("patient_uid,index_report_uid\nu1,r1\n", encoding="utf-8-sig")
    with pytest.raises(ValueError, match="V30_INVALID_IMAGING_REPORT_TIME_SUPPLEMENT"):
        hbr.load_imaging_report_time_supplement(bad_cols)

    # 4. Empty / zero valid report times fails fast
    empty_vals = tmp_path / "empty_vals.csv"
    empty_vals.write_text(
        "patient_uid,index_report_uid,报告日期,报告时间,审核日期,审核时间\nu1,r1,,,,\n",
        encoding="utf-8-sig",
    )
    with pytest.raises(ValueError, match="V30_EMPTY_IMAGING_REPORT_TIME_SUPPLEMENT"):
        hbr.load_imaging_report_time_supplement(empty_vals)

    # 5. run_stepped_batch also fails fast before spawning workers
    selection = tmp_path / "selection.json"
    selection.write_text(json.dumps({"patients": [{"phase15_alias": "P15-004", "patient_uid": "u1"}]}))
    with pytest.raises(ValueError, match="V30_INVALID_IMAGING_REPORT_TIME_SUPPLEMENT"):
        hbr.run_stepped_batch(
            selection_path=selection,
            raw_pdac_dir=tmp_path,
            out_dir=tmp_path,
            harness_code_root=tmp_path,
            imaging_report_time_csv=bad_cols,
            schedule=[3],
        )


def test_v3_imaging_supplement_lab_report_only_and_semantic_imaging_visibility(tmp_path: Path) -> None:
    """Verify v3 end-to-end visibility: supplement imaging clocks, 2025 lab report-only, 术前小结 witness & semantic rescue."""
    import subprocess
    import sys

    supp_csv = tmp_path / "报告时间补充表.csv"
    supp_csv.write_text(
        "patient_uid,index_report_uid,原影像或检查编号,原检查日期时间,匹配状态,报告日期,报告时间,审核日期,审核时间\n"
        "uid-1,img-supp-hit,E001,2024-04-12 08:01:50,编号加日期方法匹配,2024-04-12,08:21:07,2024-04-12,09:07:04\n"
        "uid-1,img-uncert-corrob,E002,2024-04-14 09:00:00,匹配但五字段为空,,,,\n"
        "uid-1,img-uncert-semantic,E003,2024-04-14 10:00:00,未匹配,,,,\n"
        "uid-1,img-post-cp,E004,2024-04-20 10:00:00,未匹配,,,,\n",
        encoding="utf-8-sig",
    )
    supp = hbr.load_imaging_report_time_supplement(supp_csv, patient_uid="uid-1")
    assert supp["total_rows"] == 4 and supp["reported_rows"] == 1

    bundle = {
        "patient_uid": "uid-1",
        "documents_all": [
            {
                "文书名称": "术前小结",
                "document_text": "2024-04-15 15:00\u3000\u3000术前小结\n胰腺MR提示胰头2.5cm占位，拟行胰十二指肠切除术。",
                "create_time": "2024-04-15 15:05:00",
                "admission_time": "2024-04-11 18:00:00",
                "source_record_key": "doc-preop-summary",
            },
        ],
        "imaging_all": [
            {
                "index_report_uid": "img-supp-hit",
                "exam_method": "胸部正位",
                "exam_datetime": "2024-04-12 08:01:50",
                "available_time_status": "来源检查日期/时间；签发及阅片时点未认证",
                "original_findings": "双肺纹理清晰。",
                "original_impression": "心肺未见明确异常。",
            },
            {
                "index_report_uid": "img-uncert-corrob",
                "exam_method": "胰腺MR平扫+增强",
                "exam_datetime": "2024-04-14 09:00:00",
                "available_time_status": "来源检查日期/时间；签发及阅片时点未认证",
                "original_findings": "胰头见2.5cm占位病变。",
                "original_impression": "考虑胰头癌。",
            },
            {
                "index_report_uid": "img-uncert-semantic",
                "exam_method": "腹部超声",
                "exam_datetime": "2024-04-14 10:00:00",
                "available_time_status": "来源检查日期/时间；签发及阅片时点未认证",
                "original_findings": "肝内外胆管轻度扩张。",
                "original_impression": "胆管扩张待查。",
            },
            {
                "index_report_uid": "img-post-cp",
                "exam_method": "术后复查CT",
                "exam_datetime": "2024-04-20 10:00:00",
                "available_time_status": "来源检查日期/时间；签发及阅片时点未认证",
                "original_findings": "胰十二指肠切除术后改变。",
                "original_impression": "术后改变。",
            },
        ],
        "laboratory_original_L1_all": [
            {
                "检验项目名称": "CA19-9",
                "检验结果值": "520",
                "检验结果单位": "U/mL",
                "结果正常标志": "H",
                "送检时间": None,
                "报告时间": "2024-04-15 10:00:00",
                "检验参考值": "<37",
                "row_hash": "lab-2025-pre",
            },
            {
                "检验项目名称": "CA19-9",
                "检验结果值": "42",
                "检验结果单位": "U/mL",
                "结果正常标志": "H",
                "送检时间": None,
                "报告时间": "2024-04-18 10:00:00",
                "检验参考值": "<37",
                "row_hash": "lab-2025-post",
            },
        ],
    }
    delivery_dir = tmp_path / "delivery"
    prep_dir = tmp_path / "prep"
    annex_path, info = hbr.project_raw_bundle_to_delivery(
        bundle,
        "sha-v3",
        "SCALE-01",
        delivery_dir,
        patient_uid="uid-1",
        imaging_report_time_supplement=supp,
    )
    assert info["delivery_clock_schema_version"] == "v3_imaging_supp_and_lab_report"
    assert info["imaging_supplement_stats"]["reported_populated"] == 1
    assert info["imaging_supplement_stats"]["verified_populated"] == 1
    assert info["imaging_supplement_stats"]["missing_report_time"] == 3

    probe_code = """
import sys
from pathlib import Path

sys.path.insert(0, sys.argv[1])
from pancreatic_agent.episode_construction.binding import SourceBinding
from pancreatic_agent.episode_construction.evidence_visibility import (
    AVAILABLE, UNAVAILABLE, UNRESOLVED, Checkpoint, CheckpointVisibility, VisibilityPool, clock_window,
)
from pancreatic_agent.episode_construction.live import DEVELOPMENT_SCOPE, prepare_sources

annex_path, prep_dir = Path(sys.argv[2]), Path(sys.argv[3])
alias, sources, _ = prepare_sources(annex_path, prep_dir, authorization_basis=DEVELOPMENT_SCOPE, expected_alias="SCALE-01")
binding = SourceBinding(alias, sources)
handles = {f"S{i:04d}": h for i, h in enumerate(binding.sources, start=1)}
pool = VisibilityPool(binding, handles, {})
cp = Checkpoint("CP03", "vis-CP03", "2024-04-16 16:51:00", clock_window("2024-04-16 16:51:00"), None, None)
vis = CheckpointVisibility(cp, pool)

by_title = {src.source_title: h for h, src in pool.sources.items()}
h_preop = by_title["术前小结"]
h_chest = by_title["胸部正位"]
h_mr = by_title["胰腺MR平扫+增强"]
h_us = by_title["腹部超声"]
h_post_img = by_title["术后复查CT"]
h_lab_pre = next(h for h, s in pool.sources.items() if s.clinical_source_type == "检验" and "520" in s.text)
h_lab_post = next(h for h, s in pool.sources.items() if s.clinical_source_type == "检验" and "42" in s.text)

# 1. Supplement imaging auto-releases
assert vis.defaults[h_chest].status == AVAILABLE, vis.defaults[h_chest]
# 2. 2025+ lab without sample_time evaluates on report_time directly
assert vis.defaults[h_lab_pre].status == AVAILABLE and vis.defaults[h_lab_pre].reason == "REPORT_BEFORE_CP_WITHOUT_SAMPLE_CLOCK"
assert vis.defaults[h_lab_post].status == UNAVAILABLE and vis.defaults[h_lab_post].reason == "REPORT_AFTER_CP_WITHOUT_SAMPLE_CLOCK"
# 3. Post-CP imaging stays hard-blocked
assert vis.defaults[h_post_img].status == UNAVAILABLE and vis.defaults[h_post_img].future_acquisition_guard

assertions = [
    # Corroborate MR via research-side 术前小结 -> releases ORIGINAL MR report, keeps 术前小结 excluded
    {
        "operation": "AVAILABLE",
        "evidence": h_mr,
        "supported_by": [{"source_handle": h_preop, "quote": "胰腺MR提示胰头2.5cm占位"}],
        "reason": "术前小结记录了该MR发现，说明决策前已获知",
    },
    # Semantic clinical-turnaround release for uncertified US (>48h before CP)
    {
        "operation": "AVAILABLE",
        "evidence": h_us,
        "supported_by": [h_us],
        "reason": "超声完成于决策前逾54小时，常规4-6小时即可获知且与术前评估相关",
    },
    # Attempt to release post-CP imaging MUST be rejected
    {
        "operation": "AVAILABLE",
        "evidence": h_post_img,
        "supported_by": [h_post_img],
        "reason": "测试违规释放术后影像",
    },
]
state, memory = vis.materialize(assertions)
released_handles = {
    span["source_handle"]
    for spans in state["memory_projection"]["provenance"].values()
    for span in spans
}
assert h_chest in released_handles
assert h_lab_pre in released_handles
assert h_lab_post not in released_handles
assert h_mr in released_handles
assert h_us in released_handles
assert h_preop not in released_handles  # 术前小结 strictly excluded from downstream memory
assert h_post_img not in released_handles  # Post-CP imaging strictly blocked

receipt_by_idx = {r["assertion_index"]: r for r in state["assertions"]}
assert receipt_by_idx[0]["application"] == "APPLIED"
assert receipt_by_idx[0]["basis"] == "CORROBORATED_IMAGING_REPORT_PROXY"
assert receipt_by_idx[1]["application"] == "APPLIED"
assert receipt_by_idx[1]["basis"] == "AGENT_ADJUDICATED_CLINICAL_IMAGING_AVAILABILITY"
assert receipt_by_idx[2]["application"] == "REJECTED"
assert receipt_by_idx[2]["reason"] == "ACQUISITION_AFTER_CP"
"""
    proc = subprocess.run(
        [sys.executable, "-c", probe_code, str(hbr.DEFAULT_HARNESS_FROZEN_CODE.resolve()), str(annex_path), str(prep_dir)],
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"







