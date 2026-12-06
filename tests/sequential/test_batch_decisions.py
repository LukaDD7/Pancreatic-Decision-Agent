from types import SimpleNamespace

import pytest

from pancreatic_agent.sequential.contracts import seal
from pancreatic_agent.sequential.model_gateway import OpenAISDKAdapter
from scripts.cohort_construction.p2_checkpoint_harness import run_batch_decisions as batch
from tests.sequential.synthetic import checkpoint
from tests.sequential.test_memory_decision import release_at


def test_batch_b_001_restores_disk_release_before_natural_and_probe_dispatch(tmp_path, monkeypatch):
    model = batch.DECISION_MODELS[0]
    calls = []
    raw = "  自然回答。\n"

    async def create(**kwargs):
        calls.append(kwargs)
        return SimpleNamespace(id=f"fixture-{len(calls)}", model=model, usage=None,
            choices=[SimpleNamespace(message=SimpleNamespace(content=raw, refusal=None), finish_reason="stop")])

    async def close():
        pass

    client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=create)), close=close)
    monkeypatch.setattr(batch, "OpenAISDKAdapter", lambda **kwargs: OpenAISDKAdapter(**kwargs, client=client))
    provider = SimpleNamespace(api_key="fixture", thinking="disabled", chat_completions_url="https://apicz.boyuerichdata.com/v1/chat/completions")
    cp = checkpoint()
    release, _ = release_at(cp)
    packet = {"管理问题": batch.QUESTION, "资料": [{"病历原文": ["合成资料。"]}]}
    packet_ref = batch.json_ref("TEST-PACKET", packet)
    release = seal(release.model_copy(update={"packet_ref": packet_ref, "clinical_content_sha256": packet_ref.sha256}))
    common = {"episode_id": cp.episode_id, "packet": packet, "release": release.model_dump(mode="json")}
    path = tmp_path / "common.json"
    batch.save_json(path, common, immutable=True)
    reloaded = batch.read(path)
    plan = {"provider_echoes": {model: [model]}}

    assert batch.execute_decision(tmp_path, reloaded, provider, model, "b1", plan) == "SUCCESS"
    assert batch.execute_decision(tmp_path, reloaded, provider, model, "b2", plan) == "SUCCESS"
    observation = batch.read(tmp_path / model / "b1" / "result.json")
    assert observation["call"]["raw_content"] == raw
    assert len(calls) == 2
    assert len(calls[0]["messages"]) == 2 and "response_format" not in calls[0]
    assert raw.strip() in calls[1]["messages"][-1]["content"]
    assert batch.execute_decision(tmp_path, reloaded, provider, model, "b1", plan) == "SUCCESS"
    assert len(calls) == 2

    rerun = tmp_path / "probe-capacity-condition"
    assert batch.execute_decision(rerun, reloaded, provider, model, "b2", plan,
                                  probe_baseline=tmp_path, max_output_tokens=65536) == "SUCCESS"
    assert calls[2]["max_tokens"] == 65536
    assert calls[2]["messages"] == calls[1]["messages"]
    assert not (rerun / model / "b1").exists()

    changed = {**reloaded, "packet": {"管理问题": "修改后的输入。"}}
    with pytest.raises(ValueError, match="COMMON_DECISION_PACKET_CHANGED"):
        batch.execute_decision(tmp_path / "changed", changed, provider, model, "b1", plan)
    assert len(calls) == 3
