"""Select verbatim clinical evidence and retain its currently permitted support."""

from dataclasses import asdict, dataclass, replace

from .clinical_context import UNKNOWN_TIME, render_document, render_time
from .episode_construction.runtime import digest
from .evidence_tools import EvidenceRetrieval
from .natural_decision import _object, _text, write_private_json


@dataclass(frozen=True)
class Evidence:
    id: str
    episode_sha256: str
    source: str
    time: str | None
    quote: str
    # Each archive handle binds one immutable source version.
    anchors: tuple[tuple[str, int, int], ...]


def render_evidence(entries):
    return "\n\n".join(
        f"{entry.source}｜临床观察时间：{entry.time or UNKNOWN_TIME}\n{entry.quote}"
        for entry in entries
    ) or "目前没有已记录的证据。"


def _matches(document, quote):
    for start, _, text in document.passages():
        offset = text.find(quote)
        while offset >= 0:
            yield start + offset, text[max(0, offset - 55) : offset + len(quote) + 55]
            offset = text.find(quote, offset + 1)


def _bind(current, item):
    if not isinstance(item, dict) or not _text(item.get("source")):
        return None, "请照录可读来源的短句柄及一段逐字原文。"
    source, quote = item["source"], item.get("quote")
    if source not in current.sources:
        return None, "当前检查点没有此可读来源。可用短关键词查找原文及其句柄。"
    if not _text(quote) or not any(char.isalpha() for char in quote):
        return None, "请补上临床对象、所见及必要限定，连同数值一起照录。"

    matches = []
    for handles, document in current.documents(source):
        occurrences = list(_matches(document, quote))
        if occurrences:
            matches.append((handles, document, occurrences))
    if not matches:
        return None, (
            "逐字引文在该来源的当前许可区段内没有命中。请读取该来源，"
            "或用原文可能包含的短关键词检索。请勿跨不连续区段拼成一句。"
        )
    chosen_time = item.get("time")
    selected = [
        (handles, doc, occurrences)
        for handles, doc, occurrences in matches
        if chosen_time is None or chosen_time == (doc.observed_at or UNKNOWN_TIME)
    ]
    if len(selected) != 1:
        options = "\n\n".join(
            render_document(source, doc.kind, doc.observed_at, [occurrences[0][1]])
            for _, doc, occurrences in (selected or matches)
        )
        return None, (
            "请根据以下许可原文照录正确的观察时间，或加上能区分文书的逐字上下文。"
            "无法区分时可以略过该条。\n\n" + options
        )

    handles, doc, occurrences = selected[0]
    anchors = tuple(
        (handle, start, start + len(quote))
        for handle in handles
        for start, _ in occurrences
    )
    episode = current.episode_sha256
    return Evidence(digest([episode, source, anchors, quote]), episode, source, doc.observed_at, quote, anchors), None


def _recheck(current, entry):
    times = set()
    for handles, doc in current.documents(entry.source):
        for handle, start, end in entry.anchors:
            if handle in handles and any(lo <= start < end <= hi for lo, hi in doc.ranges()):
                times.add(doc.observed_at)
                break
    if not times:
        return None
    # Current source metadata is authoritative, including a currently unknown time.
    return replace(entry, time=next(iter(times)) if len(times) == 1 else None)


def _bind_candidates(current, candidate):
    if not isinstance((items := (candidate or {}).get("evidence")), list):
        return None, []
    valid, rejected = [], []
    for index, item in enumerate(items, 1):
        entry, error = _bind(current, item)
        if entry is not None:
            valid.append(entry)
        else:
            rejected.append({"item": index, "candidate": item, "reason": error})
    return valid, rejected


def _repair_feedback(valid, rejected):
    if valid is None:
        return '请按约定提交一个 JSON 对象，包含数组 evidence，可以为空。'
    lines = []
    for row in rejected:
        item = row["candidate"]
        if isinstance(item, dict):
            source, quote = item.get("source"), item.get("quote")
            display = " · ".join(value for value in (source, quote) if isinstance(value, str))
        else:
            display = ""
        lines.append(f"第 {row['item']} 条 {display}\n{row['reason']}")
    return (
        "仅订正以下证据，其他已核验的项目由程序保留。"
        "输出同样的 evidence 数组。无法核实时可略过。\n\n" + "\n\n".join(lines)
    )


def collect_evidence(current, previous, *, incremental, prompt, send, directory):
    if any(entry.episode_sha256 != current.episode_sha256 for entry in previous):
        raise ValueError("Evidence memory belongs to a different Episode")
    retained = [entry for original in previous if (entry := _recheck(current, original))]
    retained_by_id = {entry.id: entry for entry in retained}
    withheld = [entry.id for entry in previous if entry.id not in retained_by_id]
    time_changes = [entry.id for entry in previous if entry.id in retained_by_id and entry.time != retained_by_id[entry.id].time]
    write_private_json(directory / "memory-before.json", {
        "previous": [asdict(entry) for entry in previous],
        "currently_permitted": [asdict(entry) for entry in retained],
        "withheld": withheld,
        "observation_time_changed": time_changes,
    })
    if incremental:
        header, evidence = "本次新增许可原文", current.render_delta()
    else:
        header, evidence = "当前许可病历原文", current.render_history()
    user = "\n\n".join((
        render_time(current.decision_time), "已有证据", render_evidence(retained), header, evidence,
    ))
    messages = [{"role": "system", "content": prompt}, {"role": "user", "content": user}]
    retrieval = EvidenceRetrieval(current, ())
    content, error = retrieval.complete(send, messages, directory, "evidence")

    additions, rejected, repair_rejected, repair_error = [], [], [], None
    if error is None:
        valid, rejected = _bind_candidates(current, _object(content))
        if valid is None or rejected:
            correction = messages + [{"role": "user", "content": _repair_feedback(valid, rejected)}]
            repair, repair_error = retrieval.complete(send, correction, directory, "evidence-repair")
            if repair_error is None:
                repaired, repair_rejected = _bind_candidates(current, _object(repair))
                if repaired is None:
                    repair_error = "订正回复缺少 evidence 数组"
                else:
                    valid = (valid or []) + repaired
        if valid is None:
            error = repair_error or "模型回复缺少 evidence 数组"
        else:
            additions = valid

    memory = list(retained)
    seen = {(entry.source, entry.quote, anchor) for entry in memory for anchor in entry.anchors}
    added, duplicates = [], 0
    for entry in additions:
        keys = {(entry.source, entry.quote, anchor) for anchor in entry.anchors}
        if seen & keys:
            duplicates += 1
            continue
        seen.update(keys)
        memory.append(entry)
        added.append(entry.id)
    write_private_json(directory / "memory-after.json", {
        "evidence": [asdict(entry) for entry in memory], "added": added, "withheld": withheld,
        "duplicates": duplicates, "rejected": rejected, "repair_rejected": repair_rejected,
        "repair_error": repair_error, "technical_error": error, "tool_calls": retrieval.calls,
    })
    return memory, error
