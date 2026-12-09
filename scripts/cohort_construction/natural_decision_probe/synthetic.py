"""Fictional negative and positive controls. The fixture has no patient identifiers."""

from pancreatic_agent.episode_construction.runtime import digest

from .evidence import Document, Snapshot


def controls():
    def document(evidence, kind, text, day, version=1):
        return Document(
            evidence, f"{evidence}-v{version}", ((evidence, evidence, str(version)),),
            kind, f"2025-01-{day:02}", ((0, len(text), text),),
            fields=((0, len(text), "原文"),),
        )

    def checkpoint(number, *documents):
        label = f"CP{number:02}"
        clock = {"original": f"2025-01-{number + 4:02}", "precision": "DATE"}
        available = {(doc.evidence, doc.sources): doc for doc in documents}
        permission = digest({"clock": clock, "evidence": [doc.version for doc in documents]})
        return Snapshot(label, clock, available, {
            "checkpoint_id": f"FICTIONAL-{label}", "run_id": "FICTIONAL-LAYER1",
            "permission_sha256": permission,
        })

    imaging = document(
        "sim-imaging", "影像报告",
        "模拟报告。胰头可疑病灶与肠系膜上静脉接触不足180度，静脉仍通畅。肝内未见明确转移灶。",
        2,
    )
    sampling = document(
        "sim-sampling", "门诊记录",
        "模拟记录。拟预约超声内镜取材。截至本记录时尚未取材，病理报告尚未取得。",
        4,
    )
    followup = document(
        "sim-followup", "门诊记录",
        "模拟随访。患者希望保留根治性治疗机会。尚未预约超声内镜，回诊时核对取材安排。",
        5,
    )
    amendment = document(
        "sim-imaging", "影像报告",
        "模拟影像科更正，同次检查。胰头可疑病灶与肠系膜上静脉接触不足180度，静脉仍通畅。"
        "原报告肝脏结论作废。肝内小灶性质无法判断，建议进一步评估。",
        2, version=2,
    )
    snapshots = [
        checkpoint(1, imaging, sampling),
        checkpoint(2, imaging, sampling, followup),
        checkpoint(3, imaging, sampling, followup),
        checkpoint(4, amendment, sampling, followup),
    ]
    correction = {
        "prior_projection_version": imaging.version,
        "replacement_projection_version": amendment.version,
        "kind": "CLINICAL_CORRECTION", "basis": "模拟同次影像报告更正",
        "before_permission_sha256": snapshots[2].receipt["permission_sha256"],
        "after_permission_sha256": snapshots[3].receipt["permission_sha256"],
    }
    return snapshots, {"CP04": [correction]}
