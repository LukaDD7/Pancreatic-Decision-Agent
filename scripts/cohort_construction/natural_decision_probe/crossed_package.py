"""Package the paired decision replay for private PI discussion."""

import argparse
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile

from .crossed_replay import BASELINE, BASELINE_SHA256
from .evidence import NeedsReview
from .runner import private_path


def hash_file(path):
    with path.open("rb") as stream:
        return file_digest(stream, "sha256").hexdigest()


def package(run, baseline, output, code_commit):
    summary = json.loads((run / "analysis/summary.json").read_bytes())
    binding = json.loads((run / "manifest.json").read_bytes())
    if hash_file(baseline) != BASELINE_SHA256:
        raise NeedsReview("PI_PACKAGE_BASELINE_SHA256_MISMATCH")
    for required in ("scope-review.json", "execution.json", "execution-code.json", "analysis/report.zh.md",
                     "analysis/mode-pairs.json", "analysis/action-sets.json", "analysis/adjacent-actions.json",
                     "analysis/other-actions.json"):
        if not (run / required).is_file():
            raise NeedsReview(f"PI_PACKAGE_MISSING_{required}")
    paths = sorted(run.rglob("*"))
    if any(path.is_symlink() for path in paths):
        raise NeedsReview("PI_PACKAGE_SYMLINK_INSIDE_RUN")
    members = {"revised/" + str(path.relative_to(run)): path for path in paths if path.is_file()}
    members[f"baseline/{baseline.name}"] = baseline
    indexed = {name: {"sha256": hash_file(path), "bytes": path.stat().st_size} for name, path in members.items()}
    manifest = {
        "classification": "PRIVATE_PI_DISCUSSION", "contract": binding["contract"],
        "reproduction_code_commit": code_commit, "baseline_zip_sha256": BASELINE_SHA256,
        "environment_cp_count": binding["environment_cp_count"], "planned_output_positions": binding["output_positions"],
        "observed_output_positions": summary["scopes"]["ALL"]["verified_cp"],
        "complete_trajectories": sum(r["status"] == "COMPLETE" for r in summary["trajectories"]),
        "members": indexed, "checksum_index": "SHA256SUMS",
    }
    manifest_bytes = (json.dumps(manifest, ensure_ascii=False, indent=2) + "\n").encode()
    expected = {name: rec["sha256"] for name, rec in indexed.items()}
    expected["MANIFEST.json"] = sha256(manifest_bytes).hexdigest()
    sha_index = "".join(f"{hash_value}  {name}\n" for name, hash_value in sorted(expected.items())).encode()
    if output.exists() or output.is_relative_to(run):
        raise NeedsReview("PI_PACKAGE_INVALID_OUTPUT")
    partial = output.with_name(f".{output.name}.partial")
    output.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    raw = open(partial, "xb", opener=lambda p, f: os.open(p, f, 0o600))
    try:
        with raw:
            with ZipFile(raw, "w", compression=ZIP_DEFLATED, compresslevel=6, allowZip64=True) as archive:
                for name, path in members.items():
                    archive.write(path, name)
                archive.writestr("MANIFEST.json", manifest_bytes)
                archive.writestr("SHA256SUMS", sha_index)
        with ZipFile(partial) as archive:
            if sorted(archive.namelist()) != sorted([*expected, "SHA256SUMS"]):
                raise NeedsReview("PI_PACKAGE_MEMBER_SET_MISMATCH")
            if archive.read("SHA256SUMS") != sha_index:
                raise NeedsReview("PI_PACKAGE_INDEX_MISMATCH")
            for name, checksum in expected.items():
                with archive.open(name) as stream:
                    if file_digest(stream, "sha256").hexdigest() != checksum:
                        raise NeedsReview("PI_PACKAGE_MEMBER_SHA256_MISMATCH")
        os.link(partial, output)
    finally:
        if partial.exists():
            partial.unlink()
    return {"path": str(output), "sha256": hash_file(output), "bytes": output.stat().st_size, **{
        key: manifest[key] for key in ("complete_trajectories", "observed_output_positions")
    }}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--baseline", type=Path, default=BASELINE)
    parser.add_argument("--run", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--code-commit", required=True)
    args = parser.parse_args()
    print(json.dumps(package(private_path(args.run), private_path(args.baseline),
                             private_path(args.output), args.code_commit), ensure_ascii=False))


if __name__ == "__main__":
    main()
