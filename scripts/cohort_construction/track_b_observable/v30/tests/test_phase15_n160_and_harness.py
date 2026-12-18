"""Regression tests for Phase 1.5 N=160 incremental scaling and MiniMax-M4 Harness runner."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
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

    # Uncertified imaging report_time must remain unknown/null
    delivery = json.loads(annex_path.read_text(encoding="utf-8"))
    img_src = next(s for s in delivery["sources"] if s["type"] == "imaging")
    rep_clk = next(c for c in img_src["clocks"] if c["field_label"] == "report_time")
    assert rep_clk["parsed_value"] is None and rep_clk["precision"] == "unknown"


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
    proxy = hbr._make_reasoning_effort_client("k1", "http://106.14.38.45:10006/v1", "low", backup_api_key="k2")
    resp = asyncio.run(proxy.chat.completions.create(model="MiniMax-M4", messages=[]))
    choice = resp.choices[0]
    assert choice.finish_reason == "stop"
    assert choice.message.tool_calls is None
    parsed = json.loads(choice.message.content)
    assert parsed == {"tool_calls": [{"name": "search_sources", "arguments": {"query": "SMV", "limit": 12}}]}
