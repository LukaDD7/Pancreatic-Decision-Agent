"""Regression for excerpts from permission-bounded Track B decision inputs."""

from dataclasses import replace
import json

from scripts.cohort_construction.track_b_observable.evidence import Timeline
from scripts.cohort_construction.track_b_observable.test_pilot import case
from scripts.cohort_construction.track_b_observable.v041_reporting import source_book


def test_tb041_discussion_keeps_scheduled_and_unfilled_operative_fields():
    patient = case()
    first, *later = patient.turns
    user = json.loads(first["user"])
    excerpts = user["history"][0]["documents"][0]["excerpts"]
    planned = "拟手术名称（病房护士填写） 计划胆囊切除"
    unfilled = "手术名称（手术室护士填写）                     "
    unrelated = "影像片（张）"
    excerpts[:] = [{"field": "原文", "text": text} for text in (planned, unrelated, unfilled)]
    current = replace(patient, turns=({**first, "user": json.dumps(user, ensure_ascii=False)}, *later))
    quotes = source_book(Timeline(current), "CP01", ["资料 4", "CP07/资料 7"])
    assert [quote["excerpt"] for quote in quotes] == [planned, unfilled]
    assert all(quote["released_at"] == "CP01" for quote in quotes)
