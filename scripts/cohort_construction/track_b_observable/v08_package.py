"""Build and verify the text-free v0.8 recalculation archive."""

from __future__ import annotations

import argparse
from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile

from .v08 import ROOT, RUN, private_path, read_json
from .v07 import _json


TABLES = (
    "table1_memory_phenomena", "rq1_timepoint_detail", "rq1_paired_changes", "rq1_v1_v8_field_counts",
    "rq1_v1_v8_measures", "rq1_direct_disagreements", "table2_feedback", "rq2_target_detail",
    "rq2_claim_detail", "rq2_reference_coverage", "rq2_domain_coverage", "rq2_legacy_dual",
    "table3_independent_review",
)
DOCS = ("pdac-v08-研究结论.md", "pdac-v08-实施与结果.md", "pdac-v08-评价接口.md")
RECOMPUTE = """import argparse
from hashlib import sha256
import json
from pathlib import Path

from pdac_v08.v08_tables import tables, write_tables


def main():
    package = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description="Offline PDAC v0.8 table recalculation")
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    for line in (package / "SHA256SUMS.txt").read_text().splitlines():
        expected, name = line.split("  ", 1)
        if sha256((package / name).read_bytes()).hexdigest() != expected:
            raise ValueError(f"Checksum mismatch: {name}")
    source = json.loads((package / "data/typed_recalculation_input.json").read_bytes())
    result = tables(source)
    if args.out.resolve() == package / "tables":
        raise ValueError("Use a new output directory for recomputation")
    write_tables(args.out, result)
    for name in result:
        path = f"{name}.csv"
        if (args.out / path).read_bytes() != (package / "tables" / path).read_bytes():
            raise ValueError(f"Table mismatch: {path}")
    print(f"Verified checksums and reproduced {len(result)} research tables.")


if __name__ == "__main__":
    main()
"""
README = """# PDAC v0.8 脱敏复算包

先阅读《一页研究结论》和《实施与结果》。`data/` 保留评审枚举、当次对象号、匿名研究编号和计算所需的相等关系。候选范围和新增对象用局部替代码表示。各研究表保留临床未定、技术未评和不适用。具体模型请求、原始回复及医生材料位于授权研究目录。

`tables/` 包含三张研究主表及其逐项复算表。`execution/` 是实际调用记录的分阶段汇总。`upstream/` 是只读交付盘点。`doctor/` 是合成浏览器测试及待裁决材料覆盖回执。

使用 Python 3.11 或兼容版本，以及 `jsonschema>=4.25,<5`，从解压目录执行：

```sh
python recompute.py --out ./recomputed
```

脚本先核对文件 SHA-256，再从类型化字段重新计算研究表并逐字节比对。
"""


def as_json(value):
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode()


def pack(out):
    folder = out / "analysis"
    content = {
        "README.md": README.encode(),
        "requirements.txt": b"jsonschema>=4.25,<5\n",
        "recompute.py": RECOMPUTE.encode(),
        "pdac_v08/__init__.py": b"",
        "data/typed_recalculation_input.json": (folder / "typed_recalculation_input.json").read_bytes(),
    }
    for name in ("v08_contract.py", "v08_tables.py"):
        content[f"pdac_v08/{name}"] = Path(__file__).with_name(name).read_bytes()
    for name in DOCS:
        content[f"研究报告/{name}"] = (ROOT / "docs" / name).read_bytes()
    for name in TABLES:
        content[f"tables/{name}.csv"] = (folder / f"{name}.csv").read_bytes()
    for name in ("actual_call_counts", "rq2_generation_parameters", "rq1_review_quality"):
        content[f"execution/{name}.csv"] = (folder / f"{name}.csv").read_bytes()
    summary = read_json(folder / "run_summary.json")
    content["execution/run_summary.json"] = as_json({k: v for k, v in summary.items() if k != "legacy_anchors"})
    for name in ("queue", "checkpoints", "next-batch"):
        content[f"upstream/{name}.csv"] = (out / "upstream" / f"{name}.csv").read_bytes()
    upstream = read_json(out / "upstream/summary.json")
    content["upstream/summary.json"] = as_json({key: val for key, val in upstream.items() if "sha256" not in key})
    browser = read_json(out / "doctor/browser-receipt.json")
    content["doctor/browser-receipt.json"] = as_json({k: v for k, v in browser.items() if k != "downloads"})
    content["doctor/mapping-receipt.json"] = (out / "doctor/mapping-receipt.json").read_bytes()
    content["doctor/rq2_physician_disputes.csv"] = (folder / "rq2_physician_disputes.csv").read_bytes()
    code = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    base = "4993a6775811738f6dd4d37a372ab59de5b2ede5"
    content["execution/code.json"] = as_json({"base": base, "commit": code,
                                             "branch": subprocess.check_output(
                                                 ["git", "branch", "--show-current"], cwd=ROOT, text=True).strip()})
    data_only = [name for name in content if name.split("/")[0] in {"data", "tables", "doctor", "execution", "upstream"}]
    forbidden = (str(Path.home()), "/private/", "patient_uid", "source_prefix", "raw_assistant_text", '"messages"')
    for name in data_only:
        if any(marker.encode() in content[name] for marker in forbidden):
            raise ValueError(f"UNEXPECTED_PRIVATE_VALUE:{name}")
    content["SHA256SUMS.txt"] = "".join(f"{sha256(data).hexdigest()}  {name}\n"
                                     for name, data in sorted(content.items())).encode()
    directory = out / "deliverables"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    target = directory / "PDAC-v08-deidentified-recalculation.zip"
    temporary = target.with_suffix(".tmp")
    with ZipFile(temporary, "w", compression=ZIP_DEFLATED, compresslevel=9) as archive:
        for name, data in sorted(content.items()):
            archive.writestr(name, data)
    with TemporaryDirectory(dir=directory) as scratch, ZipFile(temporary) as archive:
        if archive.testzip() is not None:
            raise ValueError("V08_ARCHIVE_CRC_MISMATCH")
        stage = Path(scratch)
        archive.extractall(stage)
        verified = subprocess.check_output([sys.executable, str(stage / "recompute.py"), "--out", str(stage / "out")],
                                           cwd=stage, text=True)
    temporary.chmod(0o600)
    temporary.replace(target)
    checksum = sha256(target.read_bytes()).hexdigest()
    target.with_suffix(".zip.sha256").write_text(f"{checksum}  {target.name}\n", encoding="utf-8")
    _json(directory / "验证回执.json", {
        "archive": target.name, "sha256": checksum, "members": len(content), "code_commit": code,
        "private_marker_check": "PASS", "offline_recalculation": verified.strip()})
    return target


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=RUN)
    args = parser.parse_args()
    print(pack(private_path(args.output)))


if __name__ == "__main__":
    main()
