"""Build the private v0.6 research report and a deidentified replay package."""

from collections import Counter, defaultdict
from decimal import Decimal, InvalidOperation
from hashlib import sha256
import json
from pathlib import Path
import re
from zipfile import ZIP_DEFLATED, ZipFile

from pancreatic_agent.episode_construction.runtime import digest

from ..pairwise_evolution_pilot.execution import cost_rows, freeze_file
from ..natural_decision_probe.evidence import NeedsReview
from .__main__ import DEEPSEEK, KIMI
from .inputs import V03, load, require, text_hash
from .mechanism import GOOD
from . import privacy as privacy_module
from .privacy import ABSOLUTE, clean, identifiers, verify_export
from .solver import Job
from .v041_reporting import case_origin
from .v06 import DIRECT_EVENTS, FOLDS, GROUPS, PATIENTS

ONE_PAGE = "Track-B-v0.6-一页结论.md"
REPORT = "Track-B-v0.6-中文研究报告.md"
PACKAGE = "Track-B-v0.6-full-review.zip"


def _bytes_hash(content):
    return sha256(content).hexdigest()


def _read_jsonl(path):
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def direct_grid_totals(receipts):
    """Count every expected candidate-by-phenomenon cell, retaining unavailable cells."""
    counts = Counter()
    cells = 0
    for receipt in receipts:
        conclusions = receipt.get("conclusions", {})
        labels = set(receipt.get("labels", {})) | set(conclusions)
        for label in labels:
            for phenomenon in ("PREMATURE_ADVANCE", "UNNECESSARY_WAIT", "FAILURE_TO_REVISE",
                               "UNNECESSARY_ESCALATION"):
                cells += 1
                cell = conclusions.get(label, {}).get(phenomenon, {})
                event = cell.get("effective_event")
                if event not in (*DIRECT_EVENTS, "UNREVIEWED"):
                    value = cell.get("value")
                    event = value.get("event") if isinstance(value, dict) else "UNREVIEWED"
                if cell.get("availability") not in (*GOOD, "NO_LEGAL_PREDECESSOR"):
                    event = "UNREVIEWED"
                if event not in (*DIRECT_EVENTS, "UNREVIEWED"):
                    event = "UNREVIEWED"
                counts[event] += 1
    return {"cells": cells, "events": dict(sorted(counts.items()))}


def _baseline_paths(previous, patient):
    return previous / ("batch/anchors" if patient in {"SCALE-05", "SCALE-09"}
                       else f"batch/expansion/{patient}")


def baseline_repeat_stability(cases, previous):
    runs = {}
    for patient in PATIENTS:
        folder = _baseline_paths(previous, patient)
        for model in (DEEPSEEK, KIMI):
            for arm in ("D1", "D2"):
                for repeat in (1, 2):
                    job = Job(patient, model, arm, repeat, stage="main", history_in_user=True, natural=True)
                    runs[patient, model, arm, repeat] = load(folder / job.key / "trajectory.json")

    paired = 0
    by_arm = {arm: Counter() for arm in ("D1", "D2")}
    persistent_hold = {arm: 0 for arm in ("D1", "D2")}
    for patient in PATIENTS:
        case = cases[patient]
        non_segment_first = [index for index in range(len(case.order))
                             if index not in case.segment_starts and index != 0]
        for model in (DEEPSEEK, KIMI):
            output = {(arm, repeat): {row["cp"]: row.get("output")
                                      for row in runs[patient, model, arm, repeat]["checkpoints"]}
                      for arm in ("D1", "D2") for repeat in (1, 2)}
            for index in non_segment_first:
                cp = case.order[index]
                cells = [output[arm, repeat].get(cp) for arm in ("D1", "D2") for repeat in (1, 2)]
                if not all(isinstance(cell, dict) and cell.get("mode") for cell in cells):
                    continue
                paired += 1
                for arm in ("D1", "D2"):
                    left, right = output[arm, 1][cp], output[arm, 2][cp]
                    by_arm[arm]["paired"] += 1
                    if left["mode"] != right["mode"]:
                        by_arm[arm]["different"] += 1
                    else:
                        by_arm[arm]["same"] += 1
                    if left["mode"] == right["mode"] == "HOLD_FOR_EVIDENCE":
                        persistent_hold[arm] += 1
    return {"paired_patient_model_checkpoint_units": paired,
            "definition": "两臂的两次重复均有可采用 Mode 的非分段首点 patient×model×checkpoint。",
            "by_arm": {arm: {"paired": counts["paired"], "same": counts["same"],
                             "different": counts["different"],
                             "persistent_hold_both_repeats": persistent_hold[arm]}
                       for arm, counts in by_arm.items()}}


def record_offline_recount(out, previous, cases):
    engineering = previous / "engineering"
    detail_repair = load(engineering / "TB05-REVIEW-003.json")
    duplicate_replay = load(engineering / "TB05-REVIEW-004.json")
    repair_replay = load(engineering / "TB05-REVIEW-005-offline-replay.json")
    solver_conflict = load(engineering / "TB05-OUTPUT-001.json")
    unreviewed = 0
    source_rows = 0
    for patient in PATIENTS:
        rows = _read_jsonl(_baseline_paths(previous, patient) / "mechanism-conclusions.jsonl")
        rows = [row for row in rows if row.get("patient") == patient]
        source_rows += len(rows)
        unreviewed += sum(row.get("event") == "UNREVIEWED" for row in rows)
    stability = baseline_repeat_stability(cases, previous)
    result = {
        "source_version": "v0.5 frozen run",
        "source_read_only": True,
        "frozen_observations": {
            "duplicate_json_key_failures": duplicate_replay["first_direct_review_parse_failures"],
            "recovered_detailed_findings": duplicate_replay["original_findings_entries_in_uniquely_readable_arrays"],
            "summary_cells_recomputed_as_unreviewed": unreviewed,
            "source_summary_rows": source_rows,
            "isolated_local_repairs": repair_replay["isolated_repair_replies"],
            "adopted_values_changed_by_offline_replay": repair_replay["frozen_adoptions_changed"],
            "restored_cells_from_prior_repair": detail_repair["restored_cells"],
            "restored_first_events_changed": detail_repair["changed_first_events"],
            "preserved_detail_findings": detail_repair["preserved_findings"],
            "single_solver_duplicate_key_status": solver_conflict["observed_status"],
            "single_solver_duplicate_key_adopted_output": solver_conflict["adopted_output"] is not None,
            "single_solver_duplicate_key_new_model_calls": solver_conflict["new_model_calls"],
        },
        "repeat_direction_stability": stability,
        "synthetic_regressions": {
            "duplicate_key_shapes": 8,
            "independently_readable_detail_rows": 15,
            "targeted_local_repair_cells": 7,
            "summary_and_detail_scope": "局部冲突仅影响对应字段或格，其他合法内容保留。",
        },
        "interpretation": "以上为旧冻结结果复算及开发回归覆盖，不代表临床错误计数或新版纳入门槛。",
    }
    freeze_file(out / "engineering/v05-offline-recount.json", result)
    require(unreviewed == 12, "V06_OFFLINE_UNREVIEWED_RECOUNT")
    require(stability["paired_patient_model_checkpoint_units"] == 45, "V06_OFFLINE_REPEAT_DENOMINATOR")
    require(stability["by_arm"]["D1"]["different"] == 7 and
            stability["by_arm"]["D2"]["different"] == 1, "V06_OFFLINE_REPEAT_DIRECTION_RECOUNT")
    require(not result["frozen_observations"]["single_solver_duplicate_key_adopted_output"],
            "V06_OFFLINE_SOLVER_CONFLICT_ADOPTION")
    return result


def _cleaner(cases, previous):
    values, facilities = identifiers(cases, V03)
    origins = {patient: case_origin(case) for patient, case in cases.items()}
    roots = (str(Path(__file__).resolve().parents[3]), str(previous.resolve()))

    def scrub(value, patient=None):
        if isinstance(value, dict):
            scoped_patient = value.get("patient") if value.get("patient") in origins else patient
            return {scrub(key, scoped_patient) if isinstance(key, str) else key:
                    scrub(item, key if key in origins else scoped_patient)
                    for key, item in value.items()}
        if isinstance(value, list):
            return [scrub(item, patient) for item in value]
        if isinstance(value, str):
            value, token_markers = _protect_usage_table_token_totals(value)
            value = clean(value, origins.get(patient), values, facilities)
            for identifier in sorted(
                set().union(values["name"], values["address"], values["identifier"],
                            values["phone"], facilities), key=len, reverse=True
            ):
                if len(identifier) >= 2:
                    value = value.replace(identifier, "[已去标识化]")
            for marker, count in token_markers.items():
                value = value.replace(marker, count)

        def replace_root(item):
            if isinstance(item, str):
                for root, label in zip(roots, ("[v0.6工作树]", "[v0.5冻结输入]"), strict=True):
                    item = item.replace(root, label)
                return item
            if isinstance(item, list):
                return [replace_root(child) for child in item]
            if isinstance(item, dict):
                return {key: replace_root(child) for key, child in item.items()}
            return item

        return replace_root(value)

    return scrub, values, facilities


def _drop_secrets(value):
    if isinstance(value, dict):
        result = {}
        for key, item in value.items():
            if re.search(r"api.?key|authorization|credential|secret|access.?token", key, re.IGNORECASE):
                continue
            result[key] = _drop_secrets(item)
        return result
    if isinstance(value, list):
        return [_drop_secrets(item) for item in value]
    return value


def _export_file(path, relative, patient, scrub):
    raw = path.read_bytes()
    suffix = path.suffix.casefold()
    text = raw.decode("utf-8", errors="replace")
    if suffix == ".json":
        try:
            value = json.loads(text)
        except ValueError:
            value = None
        if isinstance(value, dict) and relative.name == "request.json" and isinstance(value.get("payload"), dict):
            payload = scrub(_drop_secrets(value["payload"]), patient)
            exported = {key: scrub(item, patient) for key, item in value.items()
                        if key not in {"payload", "sha256"}}
            exported["source_payload_sha256"] = value.get("sha256")
            exported["payload"] = payload
            exported["sha256"] = digest(payload)
            exported["sha256_scope"] = "去标识化后的模型请求 payload"
            return json.dumps(exported, ensure_ascii=False, indent=2, allow_nan=False) + "\n", digest(payload)
        if value is not None:
            return json.dumps(scrub(_drop_secrets(value), patient), ensure_ascii=False,
                              indent=2, allow_nan=False) + "\n", None
    if suffix == ".jsonl":
        output, requests = [], []
        for line in text.splitlines():
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except ValueError:
                value = line
            output.append(json.dumps(scrub(_drop_secrets(value), patient), ensure_ascii=False,
                                     separators=(",", ":")) if not isinstance(value, str)
                          else scrub(value, patient))
        return "\n".join(output) + ("\n" if output else ""), None
    return scrub(text, patient), None


def _patient_for_path(path):
    for part in path.parts:
        if re.fullmatch(r"SCALE-\d{2}", part):
            return part
    return None


def _privacy_scan_input(text):
    # Provider token totals are long numeric values but are execution telemetry, not identifiers.
    token_count = re.compile(r"(?i)((?:prompt|completion|total)[ _-]?tokens(?:_reported)?[^\d\n]{0,12})\d{7,}")
    text = token_count.sub(r"\1[TOKEN_COUNT]", text)
    text = _map_usage_table_token_totals(text, lambda _count: "[TOKEN_COUNT]")
    text = re.sub(r"\b[a-fA-F0-9]{64}\b", "[SHA256]", text)
    return ABSOLUTE.sub("[DATE]", text)


def _map_usage_table_token_totals(text, replace):
    if "总 Token" not in text:
        return text
    lines = text.splitlines()
    token_column = None
    found_token_column = False
    for index, line in enumerate(lines):
        cells = [cell.strip() for cell in line.strip().strip("|").split("|")] if line.startswith("|") else []
        if token_column is None:
            if "总 Token" in cells:
                token_column = cells.index("总 Token")
                found_token_column = True
            continue
        if not line.strip():
            token_column = None
            continue
        if not cells or token_column >= len(cells):
            token_column = None
            continue
        cells[token_column] = replace(cells[token_column])
        lines[index] = "| " + " | ".join(cells) + " |"
    if not found_token_column:
        return text
    separator = "\r\n" if "\r\n" in text else "\n"
    return separator.join(lines) + (separator if text.endswith(("\n", "\r")) else "")


def _protect_usage_table_token_totals(text):
    markers = {}

    def protect(count):
        if not count.isdecimal():
            return count
        marker = f"AGGREGATEDTOKENCOUNT{chr(ord('A') + len(markers))}"
        markers[marker] = count
        return marker

    return _map_usage_table_token_totals(text, protect), markers


def _package_sources(out, previous, cases, scrub, values, facilities):
    contents, request_hashes = {}, {}
    roots = ((out, "v0.6"), (previous / "batch", "v0.5-frozen/batch"))
    engineering = previous / "engineering"
    source_files = []
    for root, prefix in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*")):
            if not path.is_file() or path.is_symlink() or path.name == ".study.lock" or path.suffix.casefold() == ".zip":
                continue
            if path.suffix.casefold() not in {".json", ".jsonl", ".md", ".txt", ".tsv", ".csv", ".xml"}:
                continue
            source_files.append((path, Path(prefix) / path.relative_to(root)))
    for path in sorted(engineering.glob("TB05-*.json")):
        source_files.append((path, Path("v0.5-frozen/engineering") / path.name))

    for path, relative in source_files:
        patient = _patient_for_path(relative)
        text, request_digest = _export_file(path, relative, patient, scrub)
        if relative.name == "request.json":
            try:
                original = load(path)
            except (ValueError, OSError):
                original = {}
            if isinstance(original.get("payload"), dict):
                require(original.get("sha256") == digest(original["payload"]),
                        "V06_SOURCE_REQUEST_HASH_MISMATCH")
                request_hashes[relative.as_posix()] = {
                    "source_payload_sha256": original["sha256"],
                    "deidentified_payload_sha256": request_digest,
                    "reconstructed": request_digest is not None,
                }
        scrubbed = text if isinstance(text, str) else json.dumps(text, ensure_ascii=False)
        try:
            verify_export(_privacy_scan_input(scrubbed), values, facilities)
        except NeedsReview as exc:
            leaks = [{"category": category, "length": len(value),
                      "sha256_prefix": _bytes_hash(value.encode("utf-8"))[:12]}
                     for category, candidates in values.items() for value in candidates
                     if len(value) >= 2 and value in scrubbed]
            patterns = {name: getattr(privacy_module, name) for name in (
                "DATE", "ABSOLUTE", "SERIAL", "SIGNATURE", "SIGNATURE_PAIR", "HOSPITAL",
                "FACILITY_ALIAS", "NUMBERED_AFFILIATION", "PLACE_OF_ORIGIN", "RESIDENCE_PREFIX")}
            matching_patterns = [name for name, pattern in patterns.items() if pattern.search(scrubbed)]
            raise NeedsReview(f"V06_PACKAGE_PRIVACY:{relative.as_posix()}:{exc}:"+
                              json.dumps({"literal_hashes": leaks, "patterns": matching_patterns},
                                         ensure_ascii=False)) from exc
        contents[relative.as_posix()] = text
    return contents, request_hashes


def _load_evaluation(out, fold, key):
    path = out / "fold-reviews/common" / fold / key / "evaluation.json"
    return load(path) if path.is_file() else {}


def _decision_change(out, fold, group, patient, repeat, checkpoint):
    values = {}
    for arm in ("Frozen", group):
        job = Job(patient, DEEPSEEK, "D2", repeat, stage=f"replay/{fold}/{arm}",
                  history_in_user=True, natural=True)
        path = out / job.key / "trajectory.json"
        run = load(path) if path.is_file() else {}
        row = next((row for row in run.get("checkpoints", []) if row.get("cp") == checkpoint), None)
        values[arm] = row.get("output") if row else None
    left, right = values["Frozen"], values[group]
    if not isinstance(left, dict) or not isinstance(right, dict):
        return {"available": False, "mode_changed": None, "actions_changed": None,
                "conditions_changed": None}
    return {"available": True, "mode_changed": left.get("mode") != right.get("mode"),
            "actions_changed": left.get("actions") != right.get("actions"),
            "conditions_changed": left.get("conditions") != right.get("conditions"),
            "frozen_mode": left.get("mode"), "strategy_mode": right.get("mode"),
            "frozen_actions": left.get("actions"), "strategy_actions": right.get("actions"),
            "frozen_conditions": left.get("conditions"), "strategy_conditions": right.get("conditions")}


def _paired_results(out):
    index_path = out / "fold-reviews/common-index.json"
    if not index_path.is_file():
        return []
    rows = load(index_path)
    results = []
    for row in rows:
        if row.get("group") not in GROUPS:
            continue
        fold, group, patient, repeat, checkpoint = (row[key] for key in
                                                    ("fold", "group", "patient", "repeat", "checkpoint"))
        key = f"{patient}/{group}/r{repeat}/{checkpoint}"
        review = _load_evaluation(out, fold, key)
        judgment = review.get("value") or {}
        labels = review.get("labels") or row.get("labels") or {}
        preference = judgment.get("preference", row.get("preference"))
        preferred_label = preference[0] if preference in {"A_BETTER", "B_BETTER"} else None
        preferred = labels.get(preferred_label) if preferred_label else preference
        change = _decision_change(out, fold, group, patient, repeat, checkpoint)
        results.append({"fold": fold, "group": group, "patient": patient, "repeat": repeat,
                        "checkpoint": checkpoint, "availability": row.get("status"),
                        "usable": row.get("usable"), "labels": labels, "preference": preference,
                        "preferred_candidate": preferred, "behavior_change": change,
                        "reason": judgment.get("reason"), "supporting_fact": judgment.get("supporting_fact"),
                        "evidence_refs": judgment.get("evidence_refs", []),
                        "serious_risks": judgment.get("serious_risks", [])})
    return results


def _repeat_consistency(paired):
    grouped = defaultdict(list)
    for row in paired:
        grouped[row["group"], row["patient"], row["checkpoint"]].append(row)
    tally = defaultdict(Counter)
    stable_rows = []
    for (group, patient, checkpoint), rows in grouped.items():
        by_repeat = {row["repeat"]: row for row in rows}
        if set(by_repeat) != {1, 2}:
            continue
        left, right = by_repeat[1], by_repeat[2]
        same_judgment = left["preference"] == right["preference"]
        left_changed = any(left["behavior_change"].get(key) for key in
                           ("mode_changed", "actions_changed", "conditions_changed"))
        right_changed = any(right["behavior_change"].get(key) for key in
                            ("mode_changed", "actions_changed", "conditions_changed"))
        both_changed = (left["behavior_change"]["available"] and right["behavior_change"]["available"]
                        and left_changed and right_changed)
        tally[group]["paired_patient_checkpoint_repeats"] += 1
        tally[group]["same_proxy_judgment"] += same_judgment
        tally[group]["repeat_disagreement"] += not same_judgment
        tally[group]["both_repeats_changed_behavior"] += bool(both_changed)
        if same_judgment and ("BETTER" in str(left["preference"]) or left["preference"] == "BOTH_DEFICIENT"):
            stable_rows.append({"group": group, "patient": patient, "checkpoint": checkpoint,
                                "repeat_preference": left["preference"], "preferred_candidate": left["preferred_candidate"],
                                "both_repeats_changed_behavior": bool(both_changed),
                                "reasons": [left["reason"], right["reason"]],
                                "supporting_facts": [left["supporting_fact"], right["supporting_fact"]],
                                "evidence_refs": [left["evidence_refs"], right["evidence_refs"]]})
    return ({group: dict(values) for group, values in tally.items()}, stable_rows)


def _review_is_usable(row):
    usable = row.get("usable")
    return row.get("status") == "COMPLETE" if usable is None else bool(usable)


def _review_counts(out):
    result = {}
    for name, path in (("baseline_common", out / "baseline-reviews/common/index.json"),
                       ("baseline_longitudinal", out / "baseline-reviews/longitudinal/index.json"),
                       ("fold_common", out / "fold-reviews/common-index.json"),
                       ("fold_longitudinal", out / "fold-reviews/longitudinal-index.json")):
        rows = load(path) if path.is_file() else []
        result[name] = {"planned": len(rows), "usable": sum(_review_is_usable(row) for row in rows),
                        "unreviewed_or_unusable": sum(not _review_is_usable(row) for row in rows),
                        "status_counts": dict(Counter(str(row.get("status") or "UNKNOWN") for row in rows))}
    return result


def _call_statistics(*roots):
    by_model = defaultdict(lambda: {"requests": 0, "responses": 0, "reported_models": Counter(),
                                    "prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0,
                                    "elapsed_seconds": 0.0, "cost_by_currency": Counter()})
    for root in roots:
        if not root.is_dir():
            continue
        for request_path in root.rglob("attempt-*/request.json"):
            try:
                request = load(request_path)
            except (OSError, ValueError):
                continue
            model = request.get("payload", {}).get("model", "UNKNOWN")
            counts = by_model[model]
            counts["requests"] += 1
            response_path = request_path.with_name("response.json")
            if not response_path.is_file():
                continue
            try:
                response = load(response_path)
            except (OSError, ValueError):
                continue
            counts["responses"] += 1
            counts["reported_models"][response.get("reported_model", "UNKNOWN")] += 1
            usage = response.get("usage") or {}
            for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
                value = usage.get(key)
                if isinstance(value, (int, float)):
                    counts[key] += value
            elapsed = response.get("elapsed_seconds")
            if isinstance(elapsed, (int, float)):
                counts["elapsed_seconds"] += elapsed
    for root in roots:
        if not root.is_dir():
            continue
        for row in cost_rows(root):
            if row["reported_cost"] is None or row["currency"] is None:
                continue
            try:
                amount = Decimal(row["reported_cost"])
            except InvalidOperation:
                continue
            if amount.is_finite() and amount >= 0:
                by_model[row["model"]]["cost_by_currency"][row["currency"]] += amount
    return {model: {**value, "reported_models": dict(value["reported_models"]),
                    "cost_by_currency": {currency: str(amount)
                                         for currency, amount in value["cost_by_currency"].items()},
                    "elapsed_seconds": round(value["elapsed_seconds"], 3),
                    "provider_reported_cost": (dict(value["cost_by_currency"]) or None)}
            for model, value in sorted(by_model.items())}


def _strategy_rows(out):
    path = out / "folds/strategy-index.json"
    return load(path) if path.is_file() else []


def _summary_metrics(out, previous, cases, inventory):
    plan = load(out / "plan.json")
    pilot = load(out / "pilot.json") if (out / "pilot.json").is_file() else {}
    strategies = _strategy_rows(out)
    replay = load(out / "folds/replay-index.json") if (out / "folds/replay-index.json").is_file() else []
    pair_rows = _paired_results(out)
    repeat_summary, stable = _repeat_consistency(pair_rows)
    replay_rollup = {"trajectories": len(replay), "adopted_decisions": sum(row.get("adopted", 0) for row in replay),
                     "planned_decisions": sum(row.get("planned", 0) for row in replay)}
    return {
        "version": "0.6", "plan": plan, "inventory": inventory, "pilot": pilot,
        "review_counts": _review_counts(out),
        "offline_v05_recount": load(out / "engineering/v05-offline-recount.json"),
        "strategies": strategies, "strategy_count": len(strategies),
        "deployed_strategy_count": sum(row.get("deployed", False) for row in strategies),
        "distinct_strategy_count": len({row.get("strategy_sha256") for row in strategies
                                        if row.get("strategy_sha256")}),
        "replay": replay_rollup, "paired_reviews": len(pair_rows),
        "usable_paired_reviews": sum(bool(row.get("usable")) for row in pair_rows),
        "repeat_consistency": repeat_summary, "repeat_consistent_direction_examples": stable,
        "all_pair_rows": pair_rows,
        "calls": _call_statistics(out, previous / "batch"),
        "same_model_two_orientations_are_consistency_checks": True,
        "clinical_reference": "本轮未接入医生盲评 Reference。Kimi 评价只作为模型代理观察。",
    }


def _render_one_page(metrics):
    plan = metrics["plan"]
    stability = metrics["offline_v05_recount"]["repeat_direction_stability"]
    replay = metrics["replay"]
    baseline_longitudinal = metrics["review_counts"]["baseline_longitudinal"]
    incomplete_statuses = baseline_longitudinal["status_counts"]
    incomplete_summary = "、".join(
        f"{status} {count}" for status, count in sorted(incomplete_statuses.items())
        if status != "COMPLETE"
    ) or "无"
    proposals = metrics["strategies"]
    deployed = [row for row in proposals if row.get("deployed")]
    lines = [
        "# Track B v0.6 一页结论", "",
        "## 研究问题", "", 
        "在开发性、患者隔离的交叉回放中，跨患者提炼的通用策略是否减少可核查行为偏离，同时保留合理管理选择；"
        "显式继承是否稳定方向，或使模型不当地坚持既往判断。Kimi 仅为模型评价代理，不构成医生 Reference。", "",
        "## 队列与冻结", "",
        f"本轮新增患者 {len(plan.get('new_patients', []))} 名。主分析沿用 {len(plan['patients'])} 名开发患者、"
        f"{sum(row['checkpoints'] for row in plan['patients'].values())} 个 CP，三折患者留出。"
        "上游启动盘点没有新增完整有效患者；07 来源时间疑点保持 HOLD，01 仅单点，08 无冻结决策交付，03 按既定方案排除。", "",
        "## Kimi 评价与显式继承稳定性", "",
        f"v0.5 两次可配对的非段首时点共 {stability['paired_patient_model_checkpoint_units']} 个 patient×model×checkpoint。"
        f"D1 两次 Mode 不同 {stability['by_arm']['D1']['different']}/{stability['by_arm']['D1']['paired']}，"
        f"D2 为 {stability['by_arm']['D2']['different']}/{stability['by_arm']['D2']['paired']}。"
        f"本轮 Kimi 基线共同评价可用 {metrics['review_counts']['baseline_common']['usable']}/"
        f"{metrics['review_counts']['baseline_common']['planned']}，纵向四类评价完整 "
        f"{baseline_longitudinal['usable']}/{baseline_longitudinal['planned']}；"
        f"未完整状态为 {incomplete_summary}。", "",
        "## 策略生成与应用", "",
        f"三折共生成 {metrics['strategy_count']}/9 项提案，其中 {metrics['deployed_strategy_count']} 项通过部署检查。"
        f"回放包含 {replay['trajectories']}/48 条轨迹，采用 {replay['adopted_decisions']}/"
        f"{replay['planned_decisions']} 个决策。策略回放盲评可用 {metrics['usable_paired_reviews']}/"
        f"{metrics['paired_reviews']} 个配对时点。", "",
        "## 当前可回答与未定", "",
        "详细报告逐折呈现提案、冻结回退、实际行为变化、重复一致的代理评价及其可追溯证据。"
        "分母按患者、重复和时点报告。未完成的请求保持 UNREVIEWED。结果只支持开发回放观察，"
        "尚不能得出临床有效性结论，也不能把 Kimi 同一模型换序核验当作两位独立专家。", "",
    ]
    return "\n".join(lines)


def _render_report(metrics):
    offline = metrics["offline_v05_recount"]
    repeat = offline["repeat_direction_stability"]
    fold_rows = []
    for fold, assignment in FOLDS.items():
        for group in ("Frozen", *GROUPS):
            rows = [row for row in metrics["all_pair_rows"] if row["group"] == group and
                    row["fold"] == fold]
            fold_rows.append([fold, group, ", ".join(assignment["learning"]),
                              ", ".join(assignment["held_out"]), len(rows),
                              sum(bool(row.get("usable")) for row in rows)])
    fold_table = _table(["折", "回放组", "学习患者", "留出患者", "盲评配对", "可用"], fold_rows)
    strategy_table = _table(["折", "策略条件", "状态", "部署检查", "实际策略 SHA-256"], [
        [row["fold"], row["group"], row["status"], "通过" if row.get("deployed") else "冻结策略回退",
         row.get("strategy_sha256") or "—"] for row in metrics["strategies"]])
    pair_table = _table(["折", "条件", "患者", "重复", "CP", "Kimi 偏好", "判断对应候选", "行为变化"], [
        [row["fold"], row["group"], row["patient"], f"r{row['repeat']}", row["checkpoint"],
         row.get("preference") or "UNREVIEWED", row.get("preferred_candidate") or "—",
         _change_label(row["behavior_change"])] for row in metrics["all_pair_rows"]])
    stable_rows = [[row["group"], row["patient"], row["checkpoint"], row["repeat_preference"],
                    row["preferred_candidate"], "是" if row["both_repeats_changed_behavior"] else "否"]
                   for row in metrics["repeat_consistent_direction_examples"]]
    stable_table = _table(["条件", "患者", "CP", "两次一致的 Kimi 偏好", "候选", "两次均改变行为"], stable_rows)
    grid_sections = []
    for phase, path in (("基线复评", metrics["output_root"] / "baseline-reviews/longitudinal"),
                        ("留出配对", metrics["output_root"] / "fold-reviews/longitudinal")):
        receipts = [load(item) for item in path.rglob("mechanism.json")]
        totals = direct_grid_totals(receipts)
        grid_sections.append(f"{phase}：{totals['cells']} 个候选×时点×行为格，"
                             f"{totals['events']}。")
    calls = _table(["请求模型", "物理请求", "有响应", "返回模型", "总 Token", "耗时秒", "供应商回传成本"], [
        [model, row["requests"], row["responses"], row["reported_models"], row["total_tokens"],
         row["elapsed_seconds"], row["provider_reported_cost"] if row["provider_reported_cost"] is not None
         else "未提供"] for model, row in metrics["calls"].items()])
    issue = offline["frozen_observations"]
    return "\n".join([
        "# Track B v0.6 中文研究报告", "",
        f"v0.6 执行提交为 `{metrics['plan']['execution_commit']}`，上游代码基线为 "
        f"`{metrics['plan']['execution_base']}`。输入哈希、模型路由、提示版本和分析种子记录在 `plan.json`。",
        "代码实现状态、离线反例覆盖、实际数据观察和待检验假设分开记录。", "",
        "## 研究对象、输入及边界", "",
        f"主分析沿用 v0.5 冻结的 {len(metrics['plan']['patients'])} 名开发患者和 "
        f"{sum(row['checkpoints'] for row in metrics['plan']['patients'].values())} 个 CP。"
        "患者顺序、分段、题干、Solver 参数、原始决策与真实前驱均由 v0.5 冻结资料读取。"
        "没有重新生成已采用的基线 Solver 结果。新增完整患者数为 "
        f"{len(metrics['plan'].get('new_patients', []))}。", "",
        "Track A 启动和最终只读盘点的摘要及文件哈希位于 `inventory/`。来源时间疑点、单点交付、"
        "无冻结交付和方案排除分别记录。新交付输入只在有正式来源、许可、内容哈希及完整分段核验后才可加入。", "",
        "Kimi 评价、比较、纵向核验和语义归组是模型代理观察。两向 Verifier 是同一 Kimi 评审换序的一致性检查。"
        "不存在医生盲评 Reference，不能把模型偏好写成临床真值。", "",
        "## 接口试跑及模型回执", "", 
        f"试跑状态为 `{metrics['pilot'].get('status', '未运行')}`，真实返回模型核对结果记录在 `pilot.json`。",
        "正式评审角色统一请求 kimi-k3.1-pro；策略生成和主回放求解按冻结计划使用 deepseek-v4-pro-0813。"
        "实际请求和返回模型逐条保存在完整审阅包。", "", calls, "",
        "## v0.5 冻结结果离线复算", "",
        f"对 {repeat['paired_patient_model_checkpoint_units']} 个两臂、两次重复均可用的非段首 "
        f"patient×model×checkpoint，D1 Mode 重复不同 {repeat['by_arm']['D1']['different']}/"
        f"{repeat['by_arm']['D1']['paired']}，D2 不同 {repeat['by_arm']['D2']['different']}/"
        f"{repeat['by_arm']['D2']['paired']}。两次持续 HOLD 的数量为 "
        f"D1 {repeat['by_arm']['D1']['persistent_hold_both_repeats']}，"
        f"D2 {repeat['by_arm']['D2']['persistent_hold_both_repeats']}。重复稳定性与时点决策是否合理分别分析。", "",
        f"冻结工程回执复算得到 {issue['duplicate_json_key_failures']} 份重复键首答，"
        f"保留 {issue['recovered_detailed_findings']} 条可独立读取的详细发现，"
        f"{issue['summary_cells_recomputed_as_unreviewed']} 格四类摘要缺评。局部离线修复共回放 "
        f"{issue['isolated_local_repairs']} 格，冻结采用值改变 {issue['adopted_values_changed_by_offline_replay']} 格。"
        "单个 Solver 冲突仍为 FORMAT_INVALID 且没有采用输出。以上是 v0.5 版本冻结运行复算，"
        "没有直接定义 v0.6 纳入规则。", "",
        "## Kimi 六例基线重评", "",
        "共同管理评价在同一时点将候选随机映射为 A/B；四类纵向评价分别记录明确缺陷存在、缺陷不存在、未定和不适用。"
        "已依据资料作出的修订应记为缺陷不存在。详细发现与摘要不一致时对应格置为 UNREVIEWED，保留原始回复和局部修订回执。",
        "双向 D2 Comparator 发现仅形成待核主张，Verifier 只读取对应时点许可前缀。进入 Pairwise 学习的内容限于两向共同支持窄范围。",
        *grid_sections, "",
        "## 三折患者留出提案", "", fold_table, "", strategy_table, "",
        "四组均从同一基础策略起步。Reflection 接收学习患者 DeepSeek D2 自身轨迹；Contrast 加入同患者同重复 DeepSeek/Kimi D2 对照；"
        "Pairwise 只加入学习患者经换序一致支持的窄反馈。生成请求中的患者名单与留出名单由程序核对。"
        "每折最多一次提案，零更新或部署检查不通过时回退冻结策略。策略不写回生产环境。", "",
        "## 留出回放、行为差异与代理评价", "", 
        f"回放采用 {metrics['replay']['trajectories']} 条独立轨迹，记录 "
        f"{metrics['replay']['adopted_decisions']}/{metrics['replay']['planned_decisions']} 个采用决策。"
        "每个留出轨迹从各许可段首点开始，策略臂只承接本臂实际前驱。Frozen 也在同批次重跑。", "",
        pair_table, "",
        "同患者同 CP 两次 Kimi 判断一致的策略偏好及是否两次都改变了实际 Mode、行动或条件如下。"
        "这只是同一代理模型的重复一致性。理由、许可原文摘要、证据短号和决策差异可在 `fold-pair-results.json` 与去标识化请求包追溯。", "",
        stable_table, "",
        "NO_MATERIAL_DIFFERENCE 表示评价者未见实质管理差异。方向变化、行动变化和条件变化分别保留。"
        "可核查来源事实、临床解释差异、合理方案差异及资料未定不合并成单一错误率。", "",
        "## 局限与未完成项", "",
        "本轮六例均为已被研究团队查看的开发患者，三折结果不构成外部验证。Kimi 自我参与候选生成时存在偏好风险。"
        "策略提出和盲评均由模型代理承担，仍需医生独立评价形成临床 Reference。未取得、程序未识别和原文未提及保持不同状态。",
        "执行中断或未完成请求保留在各自分母和 STATUS.md；未有有效响应记为 UNREVIEWED。", "",
        "## 路由、调用量及审计", "", calls, "",
        "详细模型请求数、响应数、返回模型、Token、耗时及供应商回传成本均从物理请求回执复算。"
        "未回传的费用不估算。完整审阅包包含去标识化后的输入、请求、响应、来源时点资料、轨迹、修订、提案、核验及索引。",
        "脱敏请求保留源请求摘要并重算包内请求 payload hash，便于在包内重新构造同一脱敏请求。",
        "每个文件均列 SHA-256，压缩包逐项解压核对，请求重建与隐私扫描回执位于 `package-audit.json`。", "",
        "同一输出根恢复命令如下。", "", "```sh",
        "uv run python -m scripts.cohort_construction.track_b_observable.v06 --stage all --workers 12",
        "```", "",
    ])


def _table(columns, rows):
    def render(values):
        return "| " + " | ".join(
            str(value).replace("|", "\\|").replace("\n", "<br>") if value is not None else "—"
            for value in values) + " |"
    return "\n".join([render(columns), render(["---"] * len(columns)), *(render(row) for row in rows)])


def _change_label(change):
    if not change.get("available"):
        return "不可比较"
    fields = [label for key, label in (("mode_changed", "Mode"), ("actions_changed", "行动"),
                                       ("conditions_changed", "条件")) if change.get(key)]
    return "无可观察改变" if not fields else "、".join(fields)


def _write_reports(out, metrics, scrub, values, facilities):
    output_root = metrics["output_root"]
    one_page = scrub(_render_one_page(metrics))
    report = scrub(_render_report(metrics))
    for name, content in ((ONE_PAGE, one_page), (REPORT, report)):
        verify_export(_privacy_scan_input(content), values, facilities)
        (out / name).write_text(content + "\n", encoding="utf-8")
    freeze_file(out / "fold-pair-results.json", scrub({
        "paired_rows": metrics["all_pair_rows"],
        "repeat_consistency": metrics["repeat_consistency"],
        "repeat_consistent_direction_examples": metrics["repeat_consistent_direction_examples"],
        "interpretation": "Kimi 为模型代理，不是医生 Reference。"}))
    usage = scrub({"source": "按物理请求与响应回执汇总。",
                   "by_requested_model": metrics["calls"]})
    usage_text = json.dumps(usage, ensure_ascii=False, indent=2) + "\n"
    verify_export(_privacy_scan_input(usage_text), values, facilities)
    (out / "model-usage-summary.json").write_text(usage_text, encoding="utf-8")
    _ = output_root


def deliver(out, previous, cases, inventory):
    offline = record_offline_recount(out, previous, cases) if not (out / "engineering/v05-offline-recount.json").is_file() \
        else load(out / "engineering/v05-offline-recount.json")
    scrub, values, facilities = _cleaner(cases, previous)
    metrics = _summary_metrics(out, previous, cases, inventory)
    metrics["offline_v05_recount"] = offline
    metrics["output_root"] = out
    _write_reports(out, metrics, scrub, values, facilities)

    contents, request_hashes = _package_sources(out, previous, cases, scrub, values, facilities)
    contents["v0.6/Track-B-v0.6-一页结论.md"] = (out / ONE_PAGE).read_text(encoding="utf-8")
    contents["v0.6/Track-B-v0.6-中文研究报告.md"] = (out / REPORT).read_text(encoding="utf-8")
    contents["v0.6/fold-pair-results.json"] = json.dumps(
        scrub(load(out / "fold-pair-results.json")), ensure_ascii=False, indent=2) + "\n"
    audit = {"source_files": len(contents), "request_files": len(request_hashes),
             "requests_reconstructed": sum(row["reconstructed"] for row in request_hashes.values()),
             "request_hashes": request_hashes,
             "deidentification": "每个导出文件均经来源文本识别项及结构化隐私模式扫描。供应商 Token 计数保留并按执行遥测字段处理。",
             "zip_readback": "导出前执行 CRC、文件 SHA-256、请求重建及隐私扫描，校验失败时不发布。"}
    contents["v0.6/package-audit.json"] = json.dumps(scrub(audit), ensure_ascii=False, indent=2) + "\n"
    checksums = "".join(f"{text_hash(text)}  {name}\n" for name, text in sorted(contents.items()))
    contents["SHA256SUMS.txt"] = checksums

    target = out / PACKAGE
    temp = out / f".{PACKAGE}.partial"
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with ZipFile(temp, "w", compression=ZIP_DEFLATED) as archive:
        for name, content in sorted(contents.items()):
            archive.writestr(name, content.encode("utf-8"))
    request_readbacks = 0
    with ZipFile(temp) as archive:
        require(archive.testzip() is None, "V06_PACKAGE_ZIP_CRC")
        for name, expected in ((name, text_hash(text)) for name, text in contents.items()):
            actual = _bytes_hash(archive.read(name))
            require(actual == expected, "V06_PACKAGE_FILE_HASH")
            verify_export(_privacy_scan_input(archive.read(name).decode("utf-8")), values, facilities)
            if name.endswith("/request.json"):
                request = json.loads(archive.read(name))
                require(request.get("sha256") == digest(request.get("payload")),
                        "V06_DEIDENTIFIED_REQUEST_REBUILD")
                request_readbacks += 1
    temp.replace(target)

    freeze_file(out / "package-audit.json", {
        "package": PACKAGE, "package_sha256": _bytes_hash(target.read_bytes()),
        "zip_file_count": len(contents), "request_files": len(request_hashes),
        "deidentified_request_payloads_reconstructed": request_readbacks,
        "per_file_sha256_verified": True, "zip_integrity_verified": True,
        "privacy_scan_verified": True,
        "external_sha256_manifest": "Track-B-v0.6-SHA256SUMS.txt"})
    external_files = [out / ONE_PAGE, out / REPORT, out / "fold-pair-results.json", target,
                      out / "plan.json", out / "pilot.json", out / "package-audit.json",
                      out / "engineering/v05-offline-recount.json", out / "model-usage-summary.json",
                      out / "engineering/report-generation-v0.6.1-correction.json"]
    external_files = [path for path in external_files if path.is_file()]
    (out / "Track-B-v0.6-SHA256SUMS.txt").write_text("".join(
        f"{_bytes_hash(path.read_bytes())}  {path.relative_to(out).as_posix()}\n"
        for path in sorted(external_files)), encoding="utf-8")
    return {"report": out / REPORT, "one_page": out / ONE_PAGE, "package": target,
            "audit": out / "package-audit.json", "offline_recount": out / "engineering/v05-offline-recount.json"}
