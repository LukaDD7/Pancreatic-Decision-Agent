"""Read the selected 2026-12-09 ledger rows and their original receipts."""

from collections import defaultdict
import csv
from hashlib import sha256
from io import StringIO
from pathlib import Path
from zipfile import Path as Member, ZipFile

from pancreatic_agent.episode_construction.episode_materialization import ObservationScope

from .evidence import NeedsReview, checked_json, load_episode


ROOT = Path(__file__).resolve().parents[3]
PRIVATE = ROOT / "private"
RESULTS = PRIVATE / "episode-harness-results-20261209"
GPT_ARCHIVE = PRIVATE / "GPT_A1_交接结果_20261209.zip"


def _same_artifact(left, right):
    if isinstance(left, Member) and isinstance(right, Member):
        return left.root is right.root and left.at == right.at
    return isinstance(left, Path) and isinstance(right, Path) and left.resolve() == right.resolve()


def _table(name, verification):
    raw = (RESULTS / name).read_bytes()
    receipt = verification["totals"]["by_table"][name]
    rows = list(csv.DictReader(StringIO(raw.decode("utf-8-sig"))))
    if sha256(raw).hexdigest() != receipt["sha256"] or len(rows) != receipt["rows"]:
        raise NeedsReview("LEDGER_SHA256_OR_ROW_COUNT_MISMATCH")
    return [row for row in rows if row["lookup_selected"] == "yes"]


class Ledger:
    def __init__(self, archive: ZipFile):
        self.archive = archive
        self.verification, self.verification_sha256 = checked_json(RESULTS / "verification.json")
        self.runs = {}
        for row in _table("case-model-runs.csv", self.verification):
            key = row["run_key"]
            if key in self.runs:
                raise NeedsReview("DUPLICATE_SELECTED_RUN_KEY")
            self.runs[key] = row
        self.checkpoints, self.comparisons = defaultdict(list), defaultdict(list)
        for name, grouped in (
            ("checkpoints.csv", self.checkpoints),
            ("adjacent-evidence-diffs.csv", self.comparisons),
        ):
            for row in _table(name, self.verification):
                parent = self.runs.get(row["run_key"])
                if not parent or any(row[key] != parent[key] for key in (
                    "case", "source_batch", "model", "arm", "condition",
                )):
                    raise NeedsReview("SELECTED_LEDGER_JOIN_MISMATCH")
                grouped[row["run_key"]].append(row)

        raw_inventory = archive.read("SHA256SUMS.txt")
        self.gpt_inventory_sha256 = sha256(raw_inventory).hexdigest()
        inventory = raw_inventory.decode().splitlines()
        self.archive_hashes = {line[66:]: line[:64] for line in inventory if line}
        if len(self.archive_hashes) != self.verification["gpt_handoff"]["member_sha256_verified"]:
            raise NeedsReview("GPT_MEMBER_INVENTORY_LENGTH_MISMATCH")

    def path(self, locator):
        path, separator, member = locator.partition("!")
        if separator:
            if (ROOT / path).resolve() != GPT_ARCHIVE.resolve() or member not in self.archive_hashes:
                raise NeedsReview("ZIP_MEMBER_NOT_IN_VERIFIED_INVENTORY")
            return Member(self.archive, member)
        return ROOT / path

    def _gpt_checkpoint_paths(self, episode_path, cps):
        run = episode_path.parent.parent
        return {cp: {
            "run": run,
            "manifest_sha256": self.archive_hashes[(run / "run-manifest.json").at],
            "memory_sha256": self.archive_hashes[(run / "memory" / f"{cp}.json").at],
            "state_sha256": self.archive_hashes[(run / "research" / cp / "evidence-state.json").at],
        } for cp in cps}

    def _issue12_checkpoint_paths(self, row, key, order):
        receipt_path = self.path(row["verification_receipt"])
        index_path = self.path(row["source_record"])
        known_registries = {
            (ROOT / path).resolve(): digest
            for path, digest in self.verification["issue12"]["paths_and_sha256"].items()
        }
        index, _ = checked_json(index_path, known_registries[index_path.resolve()])
        unit = index["units"][key.split("/", 2)[2]]
        if unit["status"] != row["verification_status"]:
            raise NeedsReview("RECOVERY_UNIT_STATUS_MISMATCH")
        if unit["status"] == "ORIGINAL_VERIFIED":
            checked_json(self.path(row["visibility_record"]), unit["visibility_summary_sha256"])
            return None
        receipt, _ = checked_json(receipt_path, unit["unit_receipt_sha256"])
        summary, _ = checked_json(
            self.path(row["visibility_record"]), receipt["visibility_summary_sha256"]
        )
        if summary["episode_sha256"] != row["episode_sha256"]:
            raise NeedsReview("RECOVERY_EPISODE_SHA256_MISMATCH")
        return {
            cp: {
                "run": Path(summary["checkpoints"][cp]["run"]),
                **{field: summary["checkpoints"][cp][field] for field in (
                    "manifest_sha256", "memory_sha256", "state_sha256",
                )},
            }
            for cp in order
        }

    def load(self, key):
        row = self.runs[key]
        path = self.path(row["episode_receipt"])
        construction = self.path(row["construction_experiment"]).parent
        raw_episode, _ = checked_json(path, row["episode_sha256"])
        scope_path = self.path(row["observation_scope"])
        scope, _ = checked_json(scope_path, row["observation_scope_sha256"])
        if ObservationScope.parse(scope).declaration() != raw_episode["observation_scope"]:
            raise NeedsReview("EPISODE_OBSERVATION_SCOPE_MISMATCH")
        checked_json(self.path(row["construction_config"]), row["construction_config_sha256"])
        cp_order = raw_episode["provisional_order"]
        split = None
        if row["source_batch"] == "gpt_handoff":
            if row["episode_sha256"] != self.archive_hashes[path.at]:
                raise NeedsReview("GPT_EPISODE_SHA256_MISMATCH")
            split = self._gpt_checkpoint_paths(path, cp_order)
        elif row["source_batch"] == "issue12":
            split = self._issue12_checkpoint_paths(row, key, cp_order)
        episode, snapshots, binding = load_episode(
            path, construction, expected=row["episode_sha256"], split_runs=split,
        )
        if len(cp_order) != int(row["ordered_cps"]):
            raise NeedsReview("EPISODE_COUNT_DISAGREES_WITH_LEDGER")
        if snapshots and (binding["patient"], binding["delivery_sha256"]) != (
            row["case"], row["delivery_sha256"],
        ):
            raise NeedsReview("EPISODE_DELIVERY_DISAGREES_WITH_LEDGER")
        by_cp = {item["checkpoint"]: item for item in self.checkpoints[key]}
        if set(by_cp) != episode["checkpoints"].keys():
            raise NeedsReview("CHECKPOINT_LEDGER_SET_MISMATCH")
        for i, cp in enumerate(cp_order, 1):
            run = split[cp]["run"] if split else path.parent.parent
            ledger_cp = by_cp[cp]
            if (
                ledger_cp["episode_status"] != "PROVISIONAL_READY"
                or int(ledger_cp["episode_order"]) != i
                or not _same_artifact(self.path(ledger_cp["memory_receipt"]), run / "memory" / f"{cp}.json")
                or not _same_artifact(
                    self.path(ledger_cp["visibility_state"]), run / "research" / cp / "evidence-state.json"
                )
            ):
                raise NeedsReview("CHECKPOINT_ARTIFACT_DISAGREES_WITH_LEDGER")
        expected_comparisons = {
            (item["earlier_checkpoint"], item["later_checkpoint"]): item
            for item in self.comparisons[key]
        }
        if len(expected_comparisons) != len(episode["evidence_comparisons"]):
            raise NeedsReview("COMPARISON_LEDGER_COUNT_MISMATCH")
        for item in episode["evidence_comparisons"]:
            pair = item["earlier_checkpoint"], item["later_checkpoint"]
            counts = expected_comparisons.get(pair)
            if not counts or any(len(item[field]) != int(counts[f"{field}_evidence_keys"])
                                 for field in ("added", "revised", "withdrawn")):
                raise NeedsReview("COMPARISON_LEDGER_MISMATCH")
        return episode, snapshots, binding
