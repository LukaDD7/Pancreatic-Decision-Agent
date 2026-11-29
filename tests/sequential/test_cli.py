from __future__ import annotations

import json

from pancreatic_agent.sequential.__main__ import main
from pancreatic_agent.sequential.contracts import canonical_json
from tests.sequential.helpers import artifact
from tests.sequential.test_experiments import definition, z_suite
from tests.sequential.test_memory_decision import initial_state


def write_json(path, value):
    if hasattr(value, "model_dump"):
        value = value.model_dump(mode="json")
    path.write_text(canonical_json(value), encoding="utf-8")
    return path


def test_cli_precheck_and_durable_probe_are_offline_and_auditable(tmp_path, capsys):
    receipt_path = tmp_path / "precheck.json"
    assert main(["precheck", "--output", str(receipt_path)]) == 0
    precheck = json.loads(capsys.readouterr().out)
    assert precheck["status"] == "PASS" and precheck["model_called"] is False
    assert json.loads(receipt_path.read_text(encoding="utf-8")) == precheck

    database = tmp_path / "probe.sqlite"
    assert main(["durable-probe", "--database", str(database), "--run-id", "RUN-CLI",
                 "--input-value", "synthetic"]) == 0
    first = json.loads(capsys.readouterr().out)
    assert first["data_origin"] == "SYNTHETIC" and first["receipt"]["commit_count"] == 1
    assert main(["durable-probe", "--database", str(database), "--run-id", "RUN-CLI",
                 "--input-value", "synthetic", "--resume-record-id", "SUBMISSION-CLI"]) == 0
    resumed = json.loads(capsys.readouterr().out)
    assert resumed["result"]["resume_record_id"] == "SUBMISSION-CLI"
    assert resumed["receipt"]["commit_count"] == 1


def test_cli_replay_validates_sealed_exact_input_without_new_inference(tmp_path, capsys):
    _, release, packet, replay, _, _ = initial_state()
    replay_path = write_json(tmp_path / "replay.json", replay.replay)
    release_path = write_json(tmp_path / "release.json", release)
    output = tmp_path / "replay-receipt.json"
    assert main(["replay", "--replay-input", str(replay_path), "--release", str(release_path),
                 "--packet-sha256", packet["packet_sha256"], "--output", str(output)]) == 0
    receipt = json.loads(capsys.readouterr().out)
    assert receipt["status"] == "REPLAY_INPUT_VALID"
    assert receipt["new_inference"] is False and receipt["model_called"] is False
    assert receipt["exact_input_sha256"] == replay.replay.exact_input_sha256
    assert main(["replay", "--replay-input", str(replay_path), "--release", str(release_path),
                 "--packet-sha256", "0" * 64]) == 2
    assert "REPLAY_PACKET_HASH_MISMATCH" in capsys.readouterr().err


def test_cli_validates_b_z_f_and_s0_configuration_gates(tmp_path, capsys):
    suites = {
        "B": (definition("B1"), definition("B2", tools=("SOURCE_READER", "GUIDELINE_RETRIEVAL"), guideline=True)),
        "Z": z_suite(),
        "F": tuple(definition(item) for item in ("F0", "F1", "F2")),
    }
    for suite, definitions in suites.items():
        path = write_json(tmp_path / (suite + ".json"), [item.model_dump(mode="json") for item in definitions])
        command = ["validate-experiment", "--definitions", str(path), "--suite", suite]
        if suite == "Z":
            command += ["--z0-measurement-mode", "ISOLATED_MEASUREMENT_STEP"]
        assert main(command) == 0
        receipt = json.loads(capsys.readouterr().out)
        assert receipt["suite"] == suite and receipt["model_called"] is False
        assert len(receipt["definitions"]) == len(definitions)

    s0 = definition("S0", memory=("E", "B", "U"))
    definitions = write_json(tmp_path / "S0.json", [s0.model_dump(mode="json")])
    config = write_json(tmp_path / "s0-config.json", {
        "call_order": ["MEMORY", "DECISION", "CRITIC"],
        "z0_measurement_mode": None,
        "budget_scope": ["MEMORY", "DECISION", "CRITIC", "FORMAT_REPAIR", "MEASUREMENT"],
        "configuration_freeze_ref": artifact("S0-FREEZE").model_dump(mode="json"),
    })
    assert main(["validate-experiment", "--definitions", str(definitions), "--suite", "S0",
                 "--s0-config", str(config)]) == 0
    assert json.loads(capsys.readouterr().out)["status"] == "EXPERIMENT_CONFIGURATION_VALID"


def test_cli_failures_are_nonzero_and_never_overwrite_receipt(tmp_path, capsys):
    output = tmp_path / "receipt.json"
    output.write_text("keep", encoding="utf-8")
    assert main(["precheck", "--output", str(output)]) == 2
    assert output.read_text(encoding="utf-8") == "keep"
    error = json.loads(capsys.readouterr().err)
    assert error["status"] == "FAILED"
