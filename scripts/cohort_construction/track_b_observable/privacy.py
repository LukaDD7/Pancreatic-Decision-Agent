"""Discussion exports keep scoped clinical excerpts and replace personal identifiers."""

import json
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
FACILITY_ALIAS = re.compile(
    r"(?<![\u4e00-\u9fff])[\u4e00-\u9fff]{1,5}大[一二三四五六七八九十]院"
    r"(?:[\u4e00-\u9fff]{1,8}(?:分院|院区))?")
SERIAL = re.compile(r"(?<![A-Za-z0-9.+-])(?:[A-Za-z]{1,5}-?)?\d{7,}(?![A-Za-z0-9.])|"
                    r"((?:流水|检查|登记|标本|病理|住院|门诊|病案|影像|报告|检验)(?:号|编号))"
                    r"\s*[:：]\s*[A-Za-z0-9-]{4,}")
PLACE_OF_ORIGIN = re.compile(
    r"(?<=[，,。；\s])[\u4e00-\u9fff]{2,16}(?:省|市|县|区)人(?=[，,。；\s]|$)")
RESIDENCE_PREFIX = re.compile(
    r"(?<=[，,])\s*([\u4e00-\u9fff]{2,16}(?:市|县|区))\s*(?=[，,]\s*(?:家住|现住|居住))")
SIGNED_NAME = (r"[王李张刘陈杨黄赵吴周徐孙马朱胡郭何高林郑谢宋唐许韩曹邓程袁邵苏金沈陆钱吕蒋冯顾"
               r"于潘杜戴梁曾叶罗秦魏田任孟汪姜姚董][\u4e00-\u9fff]{1,2}")
SIGNATURE_ENTRY = rf"(?:{SIGNED_NAME}|\[姓名已去标识化\])"
SIGNATURE_PAIR = re.compile(
    rf"^[ \t　]*({SIGNATURE_ENTRY})[ \t　]*[/／][ \t　]*({SIGNATURE_ENTRY})[ \t　]*$",
    re.MULTILINE,
)
NUMBERED_AFFILIATION = re.compile(
    r"(?:[\u4e00-\u9fff]{0,16}(?:大学|医学院))?附属第[一二三四五六七八九十百〇零0-9]{1,4}医院"
)
ABSOLUTE = re.compile(r"(?<!\d)(?:19|20)\d{2}[-/.年 ](?:0?[1-9]|1[0-2])(?:[-/.月 ](?:0?[1-9]|[12]\d|3[01]))?"
                      r"(?!\d)|(?<!\d)(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])(?!\d)"
                      r"|(?<!\d)(?:19|20)\d{2}年(?!\d)")


def identifiers(cases, v03):
    old = v03 / "discussion-redactions.json"
    old_value = load(old) if old.is_file() else {}
    raw = [excerpt["text"] for case in cases.values() for turn in case.turns
           for item in json.loads(turn["user"])["history"] for doc in item["documents"] for excerpt in doc["excerpts"]]
    values = collect_identifier_values([{"text": user} for user in raw])
    names = set(old_value.get("staff_name_fragments", []))
    facilities = set(old_value.get("facilities", []))
    for user in raw:
        names.update(match[2].strip() for match in SIGNATURE.finditer(user))
        names.update(name for match in SIGNATURE_PAIR.finditer(user) for name in match.groups()
                     if not name.startswith("["))
        facilities.update(match[0] for match in FACILITY_ALIAS.finditer(user))
        facilities.update(match[0] for match in NUMBERED_AFFILIATION.finditer(user))
        names.update(match[1] for match in STAFF_TITLE.finditer(user)
                     if not match[1].endswith(("医师", "主任", "主治", "住院", "主诊", "主刀")))
        values["address"].update(match[1] for match in RESIDENCE_PREFIX.finditer(user))
    values["name"] |= names
    return values, facilities


def clean(value, origin, values, facilities):
    if isinstance(value, str):
        value = SIGNATURE.sub(r"\1 [姓名已去标识化]", value)
        value = SIGNATURE_PAIR.sub("[医务人员签名已去标识化]", value)
        value = deidentify_text(value, values)
        value = redact(value, origin, (), facilities, values["address"])
        value = FACILITY.sub("[机构已去标识化]", value)
        value = FACILITY_ALIAS.sub("[机构已去标识化]", value)
        value = NUMBERED_AFFILIATION.sub("[机构已去标识化]", value)
        value = PLACE_OF_ORIGIN.sub("[籍贯已去标识化]", value)
        value = RESIDENCE_PREFIX.sub("[居住地已去标识化]", value)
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
    require(not any(pattern.search(text) for pattern in (
        DATE, ABSOLUTE, SERIAL, SIGNATURE, SIGNATURE_PAIR, HOSPITAL, FACILITY_ALIAS, NUMBERED_AFFILIATION,
        PLACE_OF_ORIGIN, RESIDENCE_PREFIX)),
            "DISCUSSION_IDENTIFIER_PATTERN")
