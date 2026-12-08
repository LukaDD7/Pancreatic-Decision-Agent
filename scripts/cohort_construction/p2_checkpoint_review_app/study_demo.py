"""Create offline review examples from a fictional two-checkpoint course."""

import argparse
from contextlib import closing
from pathlib import Path

from pancreatic_agent.sequential.contracts import canonical_sha256

from .study_review import ReviewLedger, read, render, write_once

REVIEWER = "DEMO-BLIND"
OUTCOME = "FICTIONAL_LATER_COURSE_2AFB"
STRATEGIES = ("FICTIONAL_FROZEN_EB7A", "FICTIONAL_TRIAL_07A2")


def source(identity, kind, time, text):
    return {"id": identity, "type": kind, "time": time, "text": text, "source": identity}


def checkpoint(number):
    boundary = ("2031-04-02 10:00", "2031-04-09 11:00")[number - 1]
    evidence = [source("DEMO-CT", "影像报告", "2031-04-02 08:30",
                       "虚构影像记录。胰头病灶与邻近血管关系尚待复核。"),
                source("DEMO-NOTE", "门诊记录", "2031-04-02 09:00",
                       "虚构门诊记录。近期食量下降。指定演示原文 <img src=x onerror=alert(1)>。")]
    if number == 2:
        evidence.append(source("DEMO-LATE", "影像复核", "2031-04-09 10:00",
                               "虚构影像复核。补充了邻近血管评估。" + OUTCOME))
    return {"patient": "DEMO-PATIENT", "episode": "DEMO-EPISODE", "checkpoint": f"DEMO-CP{number:02d}",
            "checkpoint_label": f"CP{number:02d}", "revision": "1", "time": boundary,
            "question": "当前资料支持怎样的管理路径？", "evidence": evidence,
            "packet_sha256": canonical_sha256(evidence)}


def target(identity, kind, label, refs=(), **content):
    return {"id": identity, "kind": kind, "label": label, "evidence": list(refs), **content}


def deliver(root, ledger, mode, license, targets=(), *, reviewer=REVIEWER, suffix=None):
    identity = "DEMO-" + (suffix or mode)
    payload = ledger.issue(assignment=identity, reviewer=reviewer, mode=mode,
                           license=license, targets=targets, synthetic=True)
    path = root / ((suffix or mode) + ".html")
    write_once(path, render(payload))
    return path


def setup(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=False)
    first, second = checkpoint(1), checkpoint(2)
    all_sources = [*second["evidence"], source("DEMO-OUTCOME", "后续记录", "2031-05-01 08:00",
                                              "虚构后续记录。" + OUTCOME)]
    course = {**second, "checkpoint": "episode", "checkpoint_label": "全程",
              "question": "重建并核对观察范围内的临床管理事件。", "time": "2031-04-02 至 2031-05-01",
              "evidence": all_sources, "packet_sha256": canonical_sha256(all_sources)}
    targets = [target("DEMO-EPISODE", "episode", "观察范围内的决策完整性"),
               target("DEMO-EVENT01", "management_event", "发现阶段提议的实际管理事件", ["DEMO-NOTE"],
                      text="虚构管理评估。"),
               target("DEMO-EVENT02", "management_event", "发现阶段提议的实际管理事件", ["DEMO-CT"],
                      text="虚构重复事件。"),
               target("DEMO-EVENT03", "management_event", "发现阶段提议的实际管理事件", ["DEMO-LATE"],
                      text="虚构候选事件，独立参考待匹配。"),
               target("DEMO-CP01", "checkpoint", "CP01 · 决策有效性", ["DEMO-NOTE"], time=first["time"]),
               target("DEMO-CP02", "checkpoint", "CP02 · 决策有效性", ["DEMO-LATE"], time=second["time"]),
               target("DEMO-PACKET", "packet", "CP01 · 信息忠实性", ["DEMO-NOTE", "DEMO-CT"],
                      after_evidence=["DEMO-CT", "DEMO-NOTE"]),
               target("DEMO-EVIDENCE", "evidence", "CP01 · 影像原文与来源", ["DEMO-CT"]),
               target("DEMO-LINK", "link", "CP01 → CP02", before_evidence=["DEMO-CT"],
                      after_evidence=["DEMO-CT", "DEMO-LATE"]),
               target("DEMO-CHANGE", "change", "影像复核资料新增", after_evidence=["DEMO-LATE"])]
    with closing(ReviewLedger(root / "review.sqlite3")) as ledger:
        ledger.register_timeline(first["patient"], first["episode"], [
            {"checkpoint": first["checkpoint"], "licensed_sha256": canonical_sha256(first),
             "state_parent": None, "predecessors": []},
            {"checkpoint": second["checkpoint"], "licensed_sha256": canonical_sha256(second),
             "state_parent": first["checkpoint"], "predecessors": [first["checkpoint"]]},
        ])
        deliver(root, ledger, "reference", first, suffix="reference-cp01")
        deliver(root, ledger, "material", course, targets, reviewer="DEMO-MATERIAL")
        deliver(root, ledger, "origin", course, reviewer="DEMO-ORIGIN")


def followups(root):
    first = checkpoint(1)
    plans = [target(identity, "plan", identity, ["DEMO-CT"], mode=mode, text=summary,
                    conditions="影像复核完成后重新评估。", actions=[
                        {"id": identity + "-action", "text": "复核既有影像", "information": True}])
             for identity, mode, summary in zip(STRATEGIES, ("HOLD_FOR_EVIDENCE", "ADVANCE"),
                 ("补充此前缺少的血管关系信息。", "安排后续管理评估。"), strict=True)]
    mechanism = [target("DEMO-E", "E", "证据感知", ["DEMO-CT"], text="影像记载血管关系尚待复核。"),
                 target("DEMO-B", "B", "患者认知", ["DEMO-CT"], text="解剖学判断仍未定。"),
                 target("DEMO-U", "U", "未解决问题", ["DEMO-CT"], text="血管关系是否影响下一步评估？"),
                 target("DEMO-D", "decision", "管理推理", ["DEMO-CT"], text="安排既有影像复核。"),
                 target("DEMO-DU", "update", "对证据的认知更新", ["DEMO-CT"], text="保持该问题待核。"),
                 target("DEMO-MISSING", "coverage", "关键遗漏")]
    rsi = [target("DEMO-PAIR-INTERNAL", "repair", "匿名对照", ["DEMO-CT"],
                  relationship="结合原文评价两份计划是否处理了待复核的血管信息。",
                  left="在现有资料下维持会诊评估。", right="维持会诊评估，并复核既有影像。",
                  lesson="待复核的关键关系需要明确的取证动作。")]
    with closing(ReviewLedger(root / "review.sqlite3")) as ledger:
        deliver(root, ledger, "plans", first, plans)
        deliver(root, ledger, "mechanism", first, mechanism)
        deliver(root, ledger, "rsi", first, rsi)


def next_checkpoint(root):
    with closing(ReviewLedger(root / "review.sqlite3")) as ledger:
        return deliver(root, ledger, "reference", checkpoint(2), suffix="reference-cp02")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    steps = parser.add_mutually_exclusive_group()
    steps.add_argument("--followups", action="store_true")
    steps.add_argument("--next", action="store_true")
    parser.add_argument("--response", type=Path, action="append", default=[])
    args = parser.parse_args(argv)
    if args.response:
        if not (args.followups or args.next):
            parser.error("a follow-up step is required to import responses")
        with closing(ReviewLedger(args.output / "review.sqlite3")) as ledger:
            for path in args.response:
                ledger.receive(read(path))
    if args.followups:
        followups(args.output)
    elif args.next:
        next_checkpoint(args.output)
    else:
        setup(args.output)


if __name__ == "__main__":
    main()
