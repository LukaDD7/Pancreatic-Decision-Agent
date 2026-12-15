"""Exercise the real offline HTML download and the researcher merge in Chrome.

Run directly with Playwright installed. The required source pages contain only
synthetic test cases prepared by v08_doctor.
"""

from __future__ import annotations

import argparse
from copy import deepcopy
from hashlib import sha256
import json
from pathlib import Path
from subprocess import run
import sys


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    path.write_text(json.dumps(value, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def merge(script, folder, key, output):
    run([sys.executable, str(script), str(folder), str(key), str(output)], check=True)
    return json.loads(output.read_bytes())["records"]


def required_values(locator, tag, select_index):
    for field in locator.locator("[required]").all():
        name = field.get_attribute("name")
        kind = field.evaluate("(element) => element.tagName")
        if kind == "SELECT":
            field.select_option(index=select_index)
        else:
            field.fill("R01" if name == "reviewer_code" else f"{tag}-{name}")


def download(material, folder, browser):
    page = browser.new_page(accept_downloads=True)
    errors = []
    page.on("pageerror", lambda exc: errors.append(str(exc)))
    page.goto((folder / f"{material}.html").as_uri())
    assert not page.locator("#candidates").is_visible()
    required_values(page.locator("#clinical"), "独立初判", 1)
    page.locator("#lock").click()
    a, b = (page.locator(f'[data-candidate="{label}"]') for label in "AB")
    assert a.is_visible() and not b.is_visible() and not page.locator("#comparison").is_visible()
    required_values(a, f"{material}-甲", 1)
    page.locator("#lock-A").click()
    assert not a.is_visible() and b.is_visible() and not page.locator("#comparison").is_visible()
    required_values(b, f"{material}-乙", 2)
    page.locator("#lock-B").click()
    assert not b.is_visible() and page.locator("#comparison").is_visible()
    required_values(page.locator("#comparison"), "比较和争议", 1)
    destination = folder / "downloads" / f"{material}.json"
    destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    with page.expect_download() as event:
        page.locator("#export").click()
    event.value.save_as(destination)
    assert not errors, errors
    page.close()
    return json.loads(destination.read_bytes())


def main(argv=None):
    from playwright.sync_api import sync_playwright

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    parser.add_argument("legacy_merge", type=Path)
    parser.add_argument("--chrome", default="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")
    args = parser.parse_args(argv)
    folder = args.folder.resolve()
    updated = folder.parents[0] / "merge_responses.py"
    key = folder / "key.json"
    with sync_playwright() as p:
        browser = p.chromium.launch(executable_path=args.chrome, headless=True)
        engine = browser.version
        forms = {name: download(name, folder, browser) for name in ("T01", "T02")}
        browser.close()
    by_material = merge(updated, folder / "downloads", key, folder / "merged.json")
    assert len(by_material) == 2
    fields = 0
    for result in by_material:
        response = result["response"]
        material = response["material_id"]
        assert result["status"] == "MATCHED"
        values = forms[material]["candidate_assessments"]
        by_role = result["candidate_assessments_by_study_role"]
        assert values["A"]["acceptability"] != values["B"]["acceptability"]
        assert values["A"]["basis"] != values["B"]["basis"]
        baseline, strategy = ("A", "B") if material == "T01" else ("B", "A")
        assert by_role == {"baseline": values[baseline], "strategy": values[strategy]}
        assert response["form_version"] == result["normalized_form_version"]
        assert "2026-12-16" in response["form_version"] and response["dispute_assessments"]["Q01"]["judgment"]
        fields += sum(len(side) for side in by_role.values())

    original = forms["T01"]
    legacy_shape = deepcopy(original)
    legacy_shape["version"] = legacy_shape.pop("form_version")
    legacy_shape["candidate_assessments"] = {
        f"{label}_{field}": value for label, row in original["candidate_assessments"].items()
        for field, value in row.items()}
    old_dir = folder / "legacy-flat"
    write(old_dir / "01.json", legacy_shape)
    prior = merge(args.legacy_merge, old_dir, key, folder / "legacy-merged.json")[0]
    assert prior["status"] == "MATCHED" and set(prior["candidate_assessments_by_study_role"].values()) == {None}
    recovered = merge(updated, old_dir, key, folder / "legacy-shape-merged.json")[0]
    assert recovered["status"] == "MATCHED"
    assert recovered["normalized_candidate_assessments"] == original["candidate_assessments"]

    controls = {
        "01-original": (original, "MATCHED"),
        "02-repeat": (original, "DUPLICATE_IDENTICAL"),
        "03-missing-side": ({**original, "candidate_assessments": {"A": original["candidate_assessments"]["A"]}},
                            "MISSING_CANDIDATE_ASSESSMENT"),
        "04-bad-form": ({**original, "form_version": "test-version"}, "FORM_VERSION_MISMATCH"),
        "05-bad-hash": ({**original, "material_sha256": "wrong"}, "CONTENT_HASH_MISMATCH"),
        "06-form-conflict": ({**original, "version": "inconsistent-version"}, "RESPONSE_FORM_VERSION_CONFLICT"),
        "07-bad-package": ({**original, "package_version": "wrong"}, "PACKAGE_VERSION_MISMATCH"),
        "08-bad-order": ({**original, "presentation_order": ["B", "A"]}, "PRESENTATION_ORDER_MISMATCH"),
    }
    controls_path = folder / "negative-controls"
    for label, (record, _) in controls.items():
        write(controls_path / f"{label}.json", record)
    verified = merge(updated, controls_path, key, folder / "negative-merged.json")
    actual = {Path(row["source_file"]).stem: row["status"] for row in verified}
    assert actual == {label: expected for label, (_, expected) in controls.items()}

    clash = folder / "different-resubmissions"
    write(clash / "01.json", original)
    write(clash / "02.json", {**original, "comparison": {"comparison_relation": "different"}})
    conflicts = merge(updated, clash, key, folder / "conflict-merged.json")
    assert [x["status"] for x in conflicts] == ["DUPLICATE_CONFLICT"] * 2
    assert all("candidate_assessments_by_study_role" not in x for x in conflicts)
    receipt = {"engine": "Google Chrome (Playwright)", "browser_version": engine, "real_downloads": 2,
               "mapped_candidate_fields": fields, "labels_swapped": True, "historical_shape_merged": True,
               "v07_false_matched_reproduced": True, "controls": actual, "repeated_conflict_unadopted": True,
               "downloads": {name: sha256((folder / "downloads" / f"{name}.json").read_bytes()).hexdigest()
                             for name in forms}}
    write(folder.parent / "browser-receipt.json", receipt)
    print(json.dumps(receipt, ensure_ascii=False))


if __name__ == "__main__":
    main()
