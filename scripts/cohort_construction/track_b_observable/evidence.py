"""Bind optional locations without assigning clinical truth to a reference."""

import re
from dataclasses import dataclass

from .contracts import compact
from .inputs import require
from .solver import source_resolution

CP_REF = re.compile(r"(CP\d+)\s*/\s*(.+)")


@dataclass(frozen=True)
class Timeline:
    case: object

    @property
    def order(self):
        return self.case.order

    def turn(self, cp):
        return self.case.turns[self.order.index(cp)]

    def prefix(self, cp):
        position = self.order.index(cp)
        return self.order[self.case.segment_start(position):position + 1]

    def packet(self, cp):
        """Past User increments appear once. Source-audit and raw future Users stay private."""
        from pancreatic_agent.sequential.contracts import parse_json_bytes

        return {
            "固定临床任务": self.case.system.partition("## 输出\n")[0],
            "证据使用": "每个时点只能使用该时点及之前列出的临床原文。相同资料号可能在后续补入片段。"
                        "已计划和有记录证明已实施或已有结果分别判断。可用资料短号定位所述事实。",
            "时点": [{key: value for key, value in parse_json_bytes(self.turn(point)["user"].encode("utf-8")).items()
                      if key in {"checkpoint", "decision_time", "decision_question", "history", "evidence_changes", "availability"}}
                     for point in self.prefix(cp)],
        }

    def bridge(self, cp, refs):
        at = self.turn(cp)["source_index"]
        latest = self.case.turns[-1]["source_index"]
        prefix = self.prefix(cp)
        rows, seen = [], set()
        for raw in refs:
            match = CP_REF.fullmatch(raw.strip())
            claimed, ref = (match[1], match[2]) if match else (cp, raw)
            if claimed not in self.order:
                rows.append({"raw": raw, "status": "UNKNOWN_CP", "bindings": []})
                continue
            if claimed not in prefix:
                status = "FUTURE_CP" if self.order.index(claimed) > self.order.index(cp) else "OUTSIDE_SEGMENT"
                rows.append({"raw": raw, "status": status, "bindings": []})
                continue
            row = source_resolution([ref], self.turn(claimed)["source_index"], latest)[0]
            identity = (claimed, row["reference"])
            if identity in seen:
                row.update(status="DUPLICATE", bindings=[])
            elif row["status"] == "BOUND" and row["reference"] not in at:
                row.update(status="WITHDRAWN", bindings=[])
            seen.add(identity)
            rows.append({**row, "raw": raw, "citation_cp": claimed, "claim_cp": cp,
                         "permission_sha256": self.case.scope["checkpoint_permissions"][claimed]})
        return rows

    def locations(self, cp, text, raw_refs):
        """Prefer a concrete request-local quote; suggestions never imply support."""
        scoped = self.turn(cp)["source_index"]
        refs = [row["reference"] for row in self.bridge(cp, raw_refs) if row["status"] == "BOUND"]
        for point in self.packet(cp)["时点"]:
            for source in point["history"]:
                if any(excerpt["text"].strip() in text for document in source["documents"]
                       for excerpt in document["excerpts"] if len(excerpt["text"].strip()) >= 12):
                    refs.append(source["source"])
        return [ref for ref in dict.fromkeys(refs) if ref in scoped]

    def assert_prefix(self, cp, packet):
        require(compact(packet) == compact(self.packet(cp)), "REVIEW_PREFIX")


def locator_problems(rows):
    return [row for row in rows if row["status"] not in {"BOUND", "DUPLICATE"}]
