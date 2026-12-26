"""Versioned PDAC Clinical Decision Skill Card Bank (Evolved Playbook M).

Stores discrete, human-auditable clinical decision Skill Cards evolved from
offline Gym (DEV_EVOLUTION) trajectory failures and refined via quantitative
VAL_GATE feedback.

Key design principles:
  - Frozen Base System Prompt: Skill Cards are NEVER concatenated into the
    Proposer's system prompt. Instead, the Proposer sees a compact catalog
    (skill_id + title + when_to_use) and loads relevant Skill Cards on demand.
  - Domain-Grounded (PDAC-Specific Allowed): Skill Cards may encode concrete
    PDAC clinical decision criteria (e.g., vascular contact staging, biliary
    obstruction confounding CA 19-9, post-NAT restaging) while forbidding
    patient-specific memorization.
  - Incremental Lifecycle: Supports ADD, UPDATE, and DISABLE operations plus
    per-card helpful/harmful attribution counters across VAL_GATE evaluations.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

VALID_TARGET_ROLES = ("proposer", "challenger", "verifier")
VALID_ZONES = (
    "ANY",
    "GUIDELINE_DETERMINATE",
    "GUIDELINE_DETERMINATE_BLOCKED",
    "GUIDELINE_DETERMINATE_CLEAR",
    "BEYOND_GUIDELINE_GRAY_ZONE",
)
VALID_RISK_AXES = (
    "ANY",
    "LOCAL_TECHNICAL_FEASIBILITY",
    "SYSTEMIC_BIOLOGICAL_TRAJECTORY",
    "HOST_PHYSIOLOGICAL_RESERVE",
    "LONGITUDINAL_TRANSITION",
)


@dataclass
class SkillCard:
    """Single auditable clinical decision Skill Card for on-demand invocation."""

    principle_id: str
    target_role: str = "proposer"        # Unified deployable role: "proposer"
    trigger_zone: str = "ANY"            # Lineage metadata (NOT used for deployable routing)
    trigger_axes: List[str] = field(default_factory=lambda: ["ANY"])
    failure_codes: List[str] = field(default_factory=list)
    title: str = ""                      # Short scannable skill title
    when_to_use: str = ""                # Concise clinical trigger shown in the Skill Catalog
    anti_pattern: str = ""               # Concrete recurring failure pattern to avoid
    decision_rule: str = ""              # Actionable clinical procedure / checks
    source_bucket: str = ""              # Signature of DEV failure bucket that produced this
    source_episode_count: int = 0        # Number of DEV failures supporting this card
    created_round: int = 1
    updated_round: int = 1
    active: bool = True
    helpful_count: int = 0
    harmful_count: int = 0
    deprecated_reason: str = ""

    @property
    def skill_id(self) -> str:
        return self.principle_id

    def matches(
        self,
        target_role: str,
        broad_zone: str,
        risk_axes: Sequence[str],
    ) -> int:
        """Legacy deterministic tag-based relevance score (kept for backward compatibility)."""
        if not self.active or self.target_role != target_role:
            return 0
        if self.trigger_zone != "ANY" and self.trigger_zone != broad_zone:
            return 0

        score = 1
        if self.trigger_zone == broad_zone:
            score += 2

        if "ANY" in self.trigger_axes:
            score += 1
        else:
            overlap = set(self.trigger_axes).intersection(risk_axes)
            if not overlap:
                return 0
            score += 3 * len(overlap)

        return score

    def effective_when_to_use(self) -> str:
        if self.when_to_use.strip():
            return self.when_to_use.strip()
        if self.anti_pattern.strip():
            return self.anti_pattern.strip()[:120]
        return self.title.strip()

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "SkillCard":
        valid_fields = {f.name for f in cls.__dataclass_fields__.values()}
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        if "principle_id" not in filtered and "skill_id" in data:
            filtered["principle_id"] = data["skill_id"]
        if "updated_round" not in filtered and "created_round" in filtered:
            filtered["updated_round"] = filtered["created_round"]
        return cls(**filtered)


# Backward-compatible alias
Principle = SkillCard


@dataclass
class PrincipleBank:
    """Versioned collection of PDAC clinical Skill Cards with promotion lineage."""

    version: int = 0
    parent_version: Optional[int] = None
    created_at_utc: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    promoted: bool = True
    val_gate_summary: Dict[str, Any] = field(default_factory=dict)
    principles: List[SkillCard] = field(default_factory=list)

    def active_skills(self, target_role: Optional[str] = None) -> List[SkillCard]:
        items = [p for p in self.principles if p.active]
        if target_role is not None:
            items = [p for p in items if p.target_role == target_role]
        return items

    def get_skill(self, skill_id: str) -> Optional[SkillCard]:
        for p in self.principles:
            if p.principle_id == skill_id:
                return p
        return None

    def format_skill_catalog(self, target_role: Optional[str] = "proposer") -> str:
        """Render a compact Skill Catalog (ID + title + when_to_use) for on-demand selection."""
        active = self.active_skills(target_role=target_role)
        if not active:
            return ""
        lines = [
            f"【可用临床决策 Skill 目录（v{self.version}，共 {len(active)} 项，按需调阅）】",
            "仅在当前病历明确命中适用情境时调阅对应 Skill（可不调阅，也可最多调阅 3 项）：",
        ]
        for p in active:
            lines.append(
                f"- {p.principle_id} | {p.title} | 适用情境：{p.effective_when_to_use()}"
            )
        return "\n".join(lines)

    def format_loaded_skills(
        self,
        skill_ids: Sequence[str],
        max_items: int = 3,
    ) -> Tuple[str, List[str]]:
        """Render full body of Proposer-selected Skill Cards (injected into user turn, NOT system prompt)."""
        loaded: List[SkillCard] = []
        seen = set()
        for sid in skill_ids:
            sid_clean = str(sid).strip()
            if not sid_clean or sid_clean in seen:
                continue
            card = self.get_skill(sid_clean)
            if card is not None and card.active:
                loaded.append(card)
                seen.add(sid_clean)
            if len(loaded) >= max_items:
                break

        if not loaded:
            return "", []

        lines = [
            f"【已按需调阅的临床决策 Skill 卡片（v{self.version}，共 {len(loaded)} 张）】",
            "以下卡片仅作为决策核查清单，必须严格基于当前净化病历原文作答，禁止臆造未出现的结果：",
        ]
        ids: List[str] = []
        for idx, p in enumerate(loaded, 1):
            ids.append(p.principle_id)
            lines.append(
                f"{idx}. [{p.principle_id}] {p.title}\n"
                f"   - 适用情境：{p.effective_when_to_use()}\n"
                f"   - 需避免的失效模式：{p.anti_pattern}\n"
                f"   - 执行核查步骤：{p.decision_rule}"
            )
        return "\n".join(lines), ids

    def apply_operations(
        self,
        operations: Sequence[Dict[str, Any]],
        round_num: int,
    ) -> Dict[str, int]:
        """Apply structured ADD / UPDATE / DISABLE operations from Meta-Reflector."""
        counts = {"added": 0, "updated": 0, "disabled": 0}
        existing_ids = {p.principle_id for p in self.principles}
        next_idx = len(self.principles) + 1

        for op in operations:
            action = str(op.get("action", "")).strip().upper()

            if action == "DISABLE":
                sid = str(op.get("skill_id") or op.get("principle_id") or "").strip()
                card = self.get_skill(sid)
                if card is not None and card.active:
                    card.active = False
                    card.updated_round = round_num
                    card.deprecated_reason = str(op.get("reason", "Disabled by Meta-Reflector")).strip()
                    counts["disabled"] += 1

            elif action == "UPDATE":
                sid = str(op.get("skill_id") or op.get("principle_id") or "").strip()
                card = self.get_skill(sid)
                if card is not None:
                    if op.get("title"):
                        card.title = str(op["title"]).strip()
                    if op.get("when_to_use"):
                        card.when_to_use = str(op["when_to_use"]).strip()
                    if op.get("anti_pattern"):
                        card.anti_pattern = str(op["anti_pattern"]).strip()
                    if op.get("decision_rule"):
                        card.decision_rule = str(op["decision_rule"]).strip()
                    card.active = True
                    card.updated_round = round_num
                    counts["updated"] += 1

            elif action == "ADD":
                title = str(op.get("title", "")).strip()
                decision_rule = str(op.get("decision_rule", "")).strip()
                if not title or not decision_rule:
                    continue
                # Deduplicate by active title
                if any(p.active and p.title.strip().lower() == title.lower() for p in self.principles):
                    continue
                sid = str(op.get("skill_id") or f"SK_R{round_num}_{next_idx:02d}").strip()
                while sid in existing_ids:
                    next_idx += 1
                    sid = f"SK_R{round_num}_{next_idx:02d}"
                existing_ids.add(sid)
                next_idx += 1

                failure_codes = op.get("failure_codes") or []
                if isinstance(failure_codes, str):
                    failure_codes = [failure_codes]
                self.principles.append(
                    SkillCard(
                        principle_id=sid,
                        target_role="proposer",
                        trigger_zone=str(op.get("trigger_zone", "ANY")),
                        trigger_axes=list(op.get("trigger_axes", ["ANY"])),
                        failure_codes=[str(x) for x in failure_codes],
                        title=title,
                        when_to_use=str(op.get("when_to_use", "")).strip(),
                        anti_pattern=str(op.get("anti_pattern", "")).strip(),
                        decision_rule=decision_rule,
                        source_bucket=str(op.get("source_bucket", "")).strip(),
                        source_episode_count=int(op.get("source_episode_count", 0)),
                        created_round=round_num,
                        updated_round=round_num,
                        active=True,
                    )
                )
                counts["added"] += 1

        return counts

    def retrieve(
        self,
        target_role: str,
        broad_zone: str,
        risk_axes: Sequence[str],
        max_items: int = 5,
    ) -> List[SkillCard]:
        """Legacy tag-based retrieval (kept for backward compatibility)."""
        scored = []
        for p in self.principles:
            sc = p.matches(target_role=target_role, broad_zone=broad_zone, risk_axes=risk_axes)
            if sc > 0:
                scored.append((sc, p.source_episode_count, p.principle_id, p))
        scored.sort(key=lambda t: (-t[0], -t[1], t[2]))
        return [t[3] for t in scored[:max_items]]

    def format_for_role(
        self,
        target_role: str,
        broad_zone: str,
        risk_axes: Sequence[str],
        max_items: int = 5,
    ) -> Tuple[str, List[str]]:
        """Legacy formatter (kept for backward compatibility)."""
        matched = self.retrieve(
            target_role=target_role,
            broad_zone=broad_zone,
            risk_axes=risk_axes,
            max_items=max_items,
        )
        if not matched:
            return "", []
        return self.format_loaded_skills([p.principle_id for p in matched], max_items=max_items)

    def add_principles(self, new_items: Iterable[SkillCard]) -> int:
        """Append non-duplicate Skill Cards (deduplicated by target_role + source_bucket + title)."""
        existing_keys = {
            (p.target_role, p.source_bucket, p.title.strip().lower())
            for p in self.principles
        }
        added = 0
        for item in new_items:
            key = (item.target_role, item.source_bucket, item.title.strip().lower())
            if key not in existing_keys:
                self.principles.append(item)
                existing_keys.add(key)
                added += 1
        return added

    def sha256(self) -> str:
        payload = json.dumps(self.to_dict(), ensure_ascii=False, sort_keys=True)
        return hashlib.sha256(payload.encode("utf-8")).hexdigest()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "version": self.version,
            "parent_version": self.parent_version,
            "created_at_utc": self.created_at_utc,
            "promoted": self.promoted,
            "val_gate_summary": self.val_gate_summary,
            "principle_count": len(self.principles),
            "active_skill_count": len(self.active_skills()),
            "principles": [p.to_dict() for p in self.principles],
        }

    def save(self, path: Path) -> Path:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(self.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8")
        return path

    @classmethod
    def load(cls, path: Path) -> "PrincipleBank":
        raw = json.loads(path.read_text(encoding="utf-8"))
        return cls(
            version=int(raw.get("version", 0)),
            parent_version=raw.get("parent_version"),
            created_at_utc=str(raw.get("created_at_utc", "")),
            promoted=bool(raw.get("promoted", True)),
            val_gate_summary=dict(raw.get("val_gate_summary", {})),
            principles=[SkillCard.from_dict(p) for p in raw.get("principles", [])],
        )

    @classmethod
    def empty_v0(cls) -> "PrincipleBank":
        """Create the clean Round-0 empty Skill Bank (no hand-engineered clinical rules)."""
        return cls(version=0, parent_version=None, promoted=True, principles=[])


SkillBank = PrincipleBank
