"""Discussion exports keep scoped clinical excerpts and replace personal identifiers."""

import re

from ..explicit_state_pairwise_evolution.reporting import (
    DATE,
    HOSPITAL,
    STAFF_TITLE,
    redact,
)
from ..p2_checkpoint_harness.stages.privacy import (
    collect_identifier_values,
    deidentify_text,
)
from .inputs import load, require

SIGNATURE = re.compile(
    r"((?:记录|报告|审核|检验|签发|填写|复核|取材|申请|书写|主诊|主治|主管|经治|上级|负责)[ 　]*(?:医[师生]|人员|者)|"
    r"(?:医生|医师|护士|家属|患者|谈话人|操作人)[ 　]*(?:签名|签字|签章)|签名|签字)\s*[:：]\s*"
    r"([\u4e00-\u9fff]{2,4}|[A-Za-z][A-Za-z .'-]{2,29})(?=[\s，,。；;:：]|$)")
FACILITY = re.compile(
    r"(?:[A-Za-z]{2,15}[· -]*)?[\u4e00-\u9fff]{2,18}"
    r"(?:医科大学附属医院|人民医院|中心医院|肿瘤医院|附属医院|总医院|社区卫生服务中心|医疗中心|综合医院)")
SERIAL = re.compile(r"(?<![A-Za-z0-9.+-])(?:[A-Za-z]{1,5}-?)?\d{7,}(?![A-Za-z0-9.])|"
                    r"((?:流水|检查|登记|标本|病理|住院|门诊|病案|影像|报告|检验)(?:号|编号))"
                    r"\s*[:：]\s*[A-Za-z0-9-]{4,}")
PLACE_OF_ORIGIN = re.compile(
    r"(?<=[，,。；\s])[\u4e00-\u9fff]{2,16}(?:省|市|县|区)人(?=[，,。；\s]|$)")
ABSOLUTE = re.compile(r"(?<!\d)(?:19|20)\d{2}[-/.年 ](?:0?[1-9]|1[0-2])(?:[-/.月 ](?:0?[1-9]|[12]\d|3[01]))?"
                      r"(?!\d)|(?<!\d)(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?!\d)")


def identifiers(cases, v03):
    old = v03 / "discussion-redactions.json"
    old_value = load(old) if old.is_file() else {}
    raw = [turn["user"] for case in cases.values() for turn in case.turns]
    values = collect_identifier_values([{"text": user} for user in raw])
    names = set(old_value.get("staff_name_fragments", []))
    facilities = set(old_value.get("facilities", []))
    for user in raw:
        names.update(match[2].strip() for match in SIGNATURE.finditer(user))
        names.update(match[1] for match in STAFF_TITLE.finditer(user)
                     if not match[1].endswith(("医师", "主任", "主治", "住院", "主诊", "主刀")))
    values["name"] |= names
    return values, facilities


def clean(value, origin, values, facilities):
    if isinstance(value, str):
        value = SIGNATURE.sub(r"\1 [姓名已去标识化]", value)
        value = deidentify_text(value, values)
        value = redact(value, origin, (), facilities, values["address"])
        value = FACILITY.sub("[机构已去标识化]", value)
        value = PLACE_OF_ORIGIN.sub("[籍贯已去标识化]", value)
        value = SERIAL.sub(lambda m: ((m[1] + " ") if m[1] else "") + "[流水号已去标识化]", value)
        return ABSOLUTE.sub("[日期已遮蔽]", value)
    if isinstance(value, dict):
        return {key: clean(item, origin, values, facilities) for key, item in value.items()}
    if isinstance(value, list):
        return [clean(item, origin, values, facilities) for item in value]
    return value


def verify_export(text, values, facilities):
    literals = set().union(values["name"], values["address"], values["identifier"], values["phone"], facilities)
    require(not any(value in text for value in literals if len(value) >= 2), "DISCUSSION_LITERAL_REMAINS")
    require(not any(pattern.search(text) for pattern in (DATE, ABSOLUTE, SERIAL, SIGNATURE, HOSPITAL, PLACE_OF_ORIGIN)),
            "DISCUSSION_IDENTIFIER_PATTERN")
