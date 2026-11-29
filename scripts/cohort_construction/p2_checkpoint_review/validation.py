"""Fail-closed validator for a documented subset, not a complete FHIR validator.

FHIR R4 resource definitions: https://hl7.org/fhir/R4/questionnaire-definitions.html
and https://hl7.org/fhir/R4/questionnaireresponse-definitions.html.
Clinical form content is supplied by the study; this module supplies no modes,
actions, defaults, or clinical judgement.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime
import math
import re

VALIDATOR_VERSION = "0.2.0"
SUPPORTED_TYPES = frozenset({"group", "display", "choice", "string", "text", "boolean", "integer", "decimal", "date"})
Q_FIELDS = frozenset({"resourceType", "id", "url", "version", "status", "experimental", "name", "title", "description", "purpose", "publisher", "date", "language", "item"})
ITEM_FIELDS = frozenset({"linkId", "prefix", "text", "type", "required", "repeats", "readOnly", "maxLength", "answerOption", "enableWhen", "enableBehavior", "item"})
R_FIELDS = frozenset({"resourceType", "id", "questionnaire", "status", "authored", "item"})
R_ITEM_FIELDS = frozenset({"linkId", "id", "text", "answer", "item"})
CODING_FIELDS = frozenset({"system", "version", "code", "display"})
VALUE_FIELDS = {"boolean": "valueBoolean", "integer": "valueInteger", "decimal": "valueDecimal", "date": "valueDate", "string": "valueString", "text": "valueString"}
OPERATORS = frozenset({"exists", "=", "!=", ">", "<", ">=", "<="})
ORDER_OPERATORS = frozenset({">", "<", ">=", "<="})
# Explicit cross-runtime blank set: Python Unicode isspace() plus BOM/FEFF.
# Native JavaScript trim() has a different set; the browser mirrors this list.
BLANK_CHARACTERS = frozenset(chr(cp) for cp in (
    *range(0x0009, 0x000E), *range(0x001C, 0x0021), 0x0085, 0x00A0, 0x1680,
    *range(0x2000, 0x200B), 0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF,
))


class ReviewValidationError(ValueError):
    """Stable error code and JSON-style path; no raw clinical values in errors."""

    def __init__(self, code: str, path: str):
        self.code, self.path = code, path
        super().__init__(f"{code}:{path}")


def _fail(code, path):
    raise ReviewValidationError(code, path)


def _object(value, path, allowed=None):
    if not isinstance(value, dict):
        _fail("OBJECT_REQUIRED", path)
    if allowed is not None and set(value) - allowed:
        _fail("UNSUPPORTED_FIELD", path + "." + sorted(set(value) - allowed)[0])


def _string(value, path):
    if not isinstance(value, str) or not value or all(char in BLANK_CHARACTERS for char in value):
        _fail("NONEMPTY_STRING_REQUIRED", path)
    try:
        value.encode("utf-8", errors="strict")
    except UnicodeEncodeError:
        _fail("INVALID_UNICODE_STRING", path)
    return value


def _array(value, path, *, nonempty=True):
    if not isinstance(value, list) or (nonempty and not value):
        _fail("NONEMPTY_ARRAY_REQUIRED", path)
    return value


def _bool(value, path):
    if type(value) is not bool:
        _fail("BOOLEAN_REQUIRED", path)


def _uri(value, path):
    _string(value, path)
    if not re.fullmatch(r"[A-Za-z][A-Za-z0-9+.-]*:[^\s|\ufeff]+", value):
        _fail("ABSOLUTE_URI_REQUIRED", path)


def _full_date(value, path):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
        _fail("FULL_DATE_REQUIRED", path)
    try:
        date.fromisoformat(value)
    except ValueError:
        _fail("INVALID_DATE", path)


def _date_time(value, path):
    # Restriction to complete, timezone-bearing instants makes browser/receiver
    # handling deterministic; partial FHIR dateTime values are unsupported.
    # Python 3.14 accepts 24:00 as ISO 8601 midnight; the supported FHIR
    # dateTime subset does not. Check clock fields after lexical validation.
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})", value):
        _fail("FULL_DATETIME_REQUIRED", path)
    hour, minute, second = (int(value[offset:offset + 2]) for offset in (11, 14, 17))
    if hour > 23 or minute > 59 or second > 59:
        _fail("INVALID_DATETIME", path)
    if value[-1] != "Z":
        offset_hours, offset_minutes = int(value[-5:-3]), int(value[-2:])
        if offset_hours > 14 or offset_minutes > 59 or (offset_hours == 14 and offset_minutes != 0):
            _fail("INVALID_DATETIME", path)
    try:
        datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        _fail("INVALID_DATETIME", path)


def _coding(value, path):
    _object(value, path, CODING_FIELDS)
    _uri(value.get("system"), path + ".system")
    _string(value.get("code"), path + ".code")
    for key in ("version", "display"):
        if key in value:
            _string(value[key], path + "." + key)
    # display is presentation, never the identity of a permitted code.
    return (value["system"], value["code"], value.get("version"))


def _primitive(kind, value, path):
    if kind == "valueCoding":
        return _coding(value, path)
    if kind == "valueBoolean":
        _bool(value, path)
    elif kind == "valueInteger":
        if type(value) is not int or not -(2**31) <= value < 2**31:
            _fail("FHIR_INTEGER_REQUIRED", path)
    elif kind == "valueDecimal":
        if type(value) not in (int, float) or abs(value) > 9007199254740991 or not math.isfinite(value):
            _fail("FINITE_JSON_DECIMAL_REQUIRED", path)
    elif kind == "valueDate":
        _full_date(value, path)
    elif kind == "valueString":
        _string(value, path)
    else:
        _fail("UNSUPPORTED_ANSWER_TYPE", path)
    return value


@dataclass
class _Model:
    q: dict
    by_id: dict
    order: list
    parents: dict
    option_kinds: dict
    option_values: dict
    repeat_scopes: dict


def _compile(q):
    _object(q, "$", Q_FIELDS)
    if q.get("resourceType") != "Questionnaire":
        _fail("QUESTIONNAIRE_RESOURCE_REQUIRED", "$.resourceType")
    if q.get("status") != "active":
        _fail("ACTIVE_QUESTIONNAIRE_REQUIRED", "$.status")
    _uri(q.get("url"), "$.url")
    _string(q.get("version"), "$.version")
    if "|" in q["version"]:
        _fail("INVALID_QUESTIONNAIRE_VERSION", "$.version")
    for key in Q_FIELDS - {"resourceType", "url", "version", "status", "experimental", "item", "date"}:
        if key in q:
            _string(q[key], "$." + key)
    if "experimental" in q:
        _bool(q["experimental"], "$.experimental")
    if "date" in q:
        _date_time(q["date"], "$.date")
    model = _Model(q=q, by_id={}, order=[], parents={}, option_kinds={}, option_values={}, repeat_scopes={})

    def walk(items, parent, path):
        _array(items, path)
        for index, item in enumerate(items):
            p = f"{path}[{index}]"
            _object(item, p, ITEM_FIELDS)
            link = _string(item.get("linkId"), p + ".linkId")
            if link in model.by_id:
                _fail("DUPLICATE_QUESTIONNAIRE_LINK_ID", p + ".linkId")
            kind = item.get("type")
            if not isinstance(kind, str) or kind not in SUPPORTED_TYPES:
                _fail("UNSUPPORTED_ITEM_TYPE", p + ".type")
            for key in ("prefix", "text"):
                if key in item:
                    _string(item[key], p + "." + key)
            for key in ("required", "repeats", "readOnly"):
                if key in item:
                    _bool(item[key], p + "." + key)
            if item.get("readOnly"):
                _fail("READ_ONLY_UNSUPPORTED", p + ".readOnly")
            if kind == "display" and any(key in item for key in ("required", "repeats", "readOnly")):
                _fail("DISPLAY_CANNOT_HAVE_QUESTION_FLAGS", p)
            if item.get("repeats") and kind not in ("choice", "group"):
                _fail("ONLY_CHOICE_REPETITION_SUPPORTED", p + ".repeats")
            repeat_scope = [] if parent is None else list(model.repeat_scopes[parent])
            if parent is not None and model.by_id[parent].get("repeats"):
                repeat_scope.append(parent)
            model.repeat_scopes[link] = repeat_scope
            if "maxLength" in item:
                if kind not in ("string", "text") or type(item["maxLength"]) is not int or item["maxLength"] <= 0:
                    _fail("UNSUPPORTED_MAX_LENGTH", p + ".maxLength")
            if kind == "choice":
                options = _array(item.get("answerOption"), p + ".answerOption")
                values, option_kind = [], None
                for oi, option in enumerate(options):
                    op = f"{p}.answerOption[{oi}]"
                    _object(option, op, {"valueCoding", "valueString"})
                    if len(option) != 1:
                        _fail("SINGLE_OPTION_VALUE_REQUIRED", op)
                    key = next(iter(option))
                    if option_kind is not None and key != option_kind:
                        _fail("MIXED_CHOICE_OPTION_TYPES_UNSUPPORTED", op)
                    option_kind = key
                    value = _primitive(key, option[key], op + "." + key)
                    if value in values:
                        _fail("DUPLICATE_CHOICE_OPTION", op)
                    values.append(value)
                model.option_kinds[link], model.option_values[link] = option_kind, values
            elif "answerOption" in item:
                _fail("ANSWER_OPTIONS_ONLY_FOR_CHOICE", p + ".answerOption")
            conditions = item.get("enableWhen", [])
            if "enableWhen" in item:
                _array(conditions, p + ".enableWhen")
            if "enableBehavior" in item and (item["enableBehavior"] not in ("all", "any") or not conditions):
                _fail("INVALID_ENABLE_BEHAVIOR", p + ".enableBehavior")
            if len(conditions) > 1 and "enableBehavior" not in item:
                _fail("MULTIPLE_CONDITIONS_REQUIRE_BEHAVIOR", p + ".enableBehavior")
            for ci, condition in enumerate(conditions):
                cp = f"{p}.enableWhen[{ci}]"
                _object(condition, cp, {"question", "operator", "answerBoolean", "answerInteger", "answerDecimal", "answerDate", "answerString", "answerCoding"})
                source = condition.get("question")
                if not isinstance(source, str) or source not in model.by_id or model.by_id[source]["type"] in ("group", "display"):
                    _fail("CONDITION_REQUIRES_PRECEDING_QUESTION", cp + ".question")
                if model.repeat_scopes[source] != repeat_scope:
                    _fail("CONDITION_CROSS_REPEAT_SCOPE_UNSUPPORTED", cp + ".question")
                operator = condition.get("operator")
                if not isinstance(operator, str) or operator not in OPERATORS:
                    _fail("UNSUPPORTED_CONDITION_OPERATOR", cp + ".operator")
                keys = [key for key in condition if key.startswith("answer")]
                if len(keys) != 1:
                    _fail("SINGLE_CONDITION_VALUE_REQUIRED", cp)
                key = keys[0]
                if operator == "exists":
                    if key != "answerBoolean":
                        _fail("EXISTS_REQUIRES_BOOLEAN", cp)
                    _bool(condition[key], cp + "." + key)
                else:
                    source_type = model.by_id[source]["type"]
                    expected = model.option_kinds[source] if source_type == "choice" else VALUE_FIELDS[source_type]
                    if key != "answer" + expected[5:]:
                        _fail("CONDITION_TYPE_MISMATCH", cp + "." + key)
                    value = _primitive(expected, condition[key], cp + "." + key)
                    if source_type == "choice" and value not in model.option_values[source]:
                        _fail("CONDITION_CHOICE_NOT_PERMITTED", cp + "." + key)
                    if operator in ORDER_OPERATORS and source_type not in ("integer", "decimal", "date"):
                        _fail("ORDER_CONDITION_TYPE_UNSUPPORTED", cp + ".operator")
            model.by_id[link], model.parents[link] = item, parent
            model.order.append(link)
            if kind == "group":
                walk(item.get("item"), link, p + ".item")
            elif "item" in item:
                _fail("ONLY_GROUP_CHILDREN_SUPPORTED", p + ".item")

    walk(q.get("item"), None, "$.item")
    def has_answerable_descendant(item):
        return any(child["type"] not in ("group", "display")
                   or (child["type"] == "group" and has_answerable_descendant(child))
                   for child in item["item"])

    for link, item in model.by_id.items():
        if item["type"] == "group" and item.get("required") and not has_answerable_descendant(item):
            _fail("REQUIRED_GROUP_HAS_NO_ANSWERABLE_ITEM", f"$.linkId[{link}]")
    return model


def validate_questionnaire(q: dict) -> dict:
    """Accept a raw active Questionnaire only if every used feature is supported."""
    model = _compile(q)
    return {"status": "PASS", "validator_version": VALIDATOR_VERSION,
            "questionnaire": f"{q['url']}|{q['version']}", "item_count": len(model.order)}


def validate_questionnaire_response(q: dict, response: dict, *, require_completed: bool = True) -> dict:
    """Validate form binding, instance identity, tree, types and enabled requirements."""
    model = _compile(q)
    _object(response, "$response", R_FIELDS)
    if response.get("resourceType") != "QuestionnaireResponse":
        _fail("QUESTIONNAIRE_RESPONSE_REQUIRED", "$response.resourceType")
    canonical = f"{q['url']}|{q['version']}"
    if response.get("questionnaire") != canonical:
        _fail("RESPONSE_QUESTIONNAIRE_MISMATCH", "$response.questionnaire")
    status = response.get("status")
    if status not in ("in-progress", "completed", "amended", "entered-in-error", "stopped"):
        _fail("INVALID_RESPONSE_STATUS", "$response.status")
    if require_completed and status != "completed":
        _fail("COMPLETED_RESPONSE_REQUIRED", "$response.status")
    if "authored" in response:
        _date_time(response["authored"], "$response.authored")
    if "id" in response:
        _string(response["id"], "$response.id")

    scopes = {}
    answers_by_node, children_by_node = {}, {}
    instance_ids, instance_order = set(), []

    def scope_data(scope_key):
        return scopes.setdefault(scope_key, {"answers": {}, "enabled": {}})

    def parse(items, expected, parent, scope_key, container_key, path):
        _array(items, path)
        siblings = {item["linkId"]: index for index, item in enumerate(expected)}
        grouped, seen, last_position = {}, set(), -1
        for index, ritem in enumerate(items):
            p = f"{path}[{index}]"
            _object(ritem, p, R_ITEM_FIELDS)
            link = _string(ritem.get("linkId"), p + ".linkId")
            if link not in model.by_id:
                _fail("UNKNOWN_RESPONSE_LINK_ID", p + ".linkId")
            if link not in siblings or model.parents[link] != parent:
                _fail("RESPONSE_HIERARCHY_MISMATCH", p + ".linkId")
            if link in seen:
                _fail("DUPLICATE_RESPONSE_ITEM", p + ".linkId")
            if siblings[link] < last_position:
                _fail("RESPONSE_ORDER_MISMATCH", p + ".linkId")
            last_position = siblings[link]
            item = model.by_id[link]
            repeating_group = item["type"] == "group" and item.get("repeats", False)
            if repeating_group:
                instance_id = ritem.get("id")
                if not isinstance(instance_id, str) or not re.fullmatch(r"[A-Za-z0-9\-.]{1,64}", instance_id):
                    _fail("ITEM_INSTANCE_ID_REQUIRED", p + ".id")
                if instance_id in instance_ids:
                    _fail("DUPLICATE_ITEM_INSTANCE_ID", p + ".id")
                instance_ids.add(instance_id)
                instance_order.append(instance_id)
            else:
                if "id" in ritem:
                    _fail("UNEXPECTED_ITEM_INSTANCE_ID", p + ".id")
                if link in seen:
                    _fail("DUPLICATE_RESPONSE_ITEM", p + ".linkId")
                seen.add(link)
            grouped.setdefault(link, []).append((ritem, p))
            if "text" in ritem and ritem["text"] != item.get("text"):
                _fail("RESPONSE_TEXT_MISMATCH", p + ".text")
            kind = item["type"]
            if kind in ("group", "display"):
                if "answer" in ritem:
                    _fail("NONQUESTION_CANNOT_HAVE_ANSWERS", p + ".answer")
                if kind == "group":
                    child_scope = scope_key
                    child_container = container_key + "/" + link
                    if repeating_group:
                        child_scope = scope_key + "/" + link + ":" + ritem["id"]
                        child_container += ":" + ritem["id"]
                    children_by_node[id(ritem)] = parse(
                        ritem["item"], item["item"], link, child_scope, child_container, p + ".item",
                    ) if "item" in ritem else {}
                elif "item" in ritem:
                    _fail("DISPLAY_CANNOT_HAVE_CHILDREN", p + ".item")
                continue
            if "item" in ritem:
                _fail("QUESTION_CHILDREN_UNSUPPORTED", p + ".item")
            values = []
            if "answer" in ritem:
                raw_answers = _array(ritem["answer"], p + ".answer")
                if len(raw_answers) > 1 and not item.get("repeats", False):
                    _fail("MULTIPLE_ANSWERS_NOT_ALLOWED", p + ".answer")
                expected_key = model.option_kinds[link] if kind == "choice" else VALUE_FIELDS[kind]
                for ai, answer in enumerate(raw_answers):
                    ap = f"{p}.answer[{ai}]"
                    _object(answer, ap, {expected_key})
                    if len(answer) != 1 or expected_key not in answer:
                        _fail("SINGLE_TYPED_ANSWER_REQUIRED", ap)
                    value = _primitive(expected_key, answer[expected_key], ap + "." + expected_key)
                    if kind == "choice" and value not in model.option_values[link]:
                        _fail("ANSWER_CHOICE_NOT_PERMITTED", ap)
                    if kind in ("string", "text") and "maxLength" in item and len(value) > item["maxLength"]:
                        _fail("ANSWER_EXCEEDS_MAX_LENGTH", ap)
                    if value in values:
                        _fail("DUPLICATE_ANSWER", ap)
                    values.append(value)
            answers_by_node[id(ritem)] = values
            scope_data(scope_key)["answers"][link] = values
        return grouped

    root = parse(response["item"], q["item"], None, "", "$response", "$response.item") if "item" in response else {}
    required_check = require_completed or status in ("completed", "amended")
    enabled_links, answered_count = set(), 0

    def condition_met(condition, data):
        source = condition["question"]
        values = data["answers"].get(source, []) if data["enabled"].get(source, False) else []
        operator = condition["operator"]
        if operator == "exists":
            return bool(values) == condition["answerBoolean"]
        key = next(key for key in condition if key.startswith("answer"))
        value = _primitive("value" + key[6:], condition[key], "$condition")
        if operator == "!=":
            return not any(answer == value for answer in values)
        checks = {"=": lambda a: a == value,
                  ">": lambda a: a > value, "<": lambda a: a < value,
                  ">=": lambda a: a >= value, "<=": lambda a: a <= value}
        return any(checks[operator](answer) for answer in values)

    def evaluate(expected, grouped, scope_key, parent_enabled):
        nonlocal answered_count
        data = scope_data(scope_key)
        subtree_answered = False
        for item in expected:
            link = item["linkId"]
            repeating_group = item["type"] == "group" and item.get("repeats", False)
            entries = grouped.get(link, [])
            implicit_repeat = repeating_group and not entries
            if not entries:
                entries = [(None, f"$.linkId[{link}]")]
            for ritem, path in entries:
                conditions = item.get("enableWhen", [])
                results = [condition_met(condition, data) for condition in conditions]
                own_enabled = (all(results) if item.get("enableBehavior") == "all" else any(results)) if results else True
                enabled = parent_enabled and own_enabled
                data["enabled"][link] = enabled
                if enabled:
                    enabled_links.add(link)
                if ritem is not None and not enabled:
                    _fail("DISABLED_ITEM_PRESENT", path)
                values = answers_by_node.get(id(ritem), []) if ritem is not None else []
                if enabled and values:
                    answered_count += 1
                    subtree_answered = True
                child_answered = False
                if item["type"] == "group" and not implicit_repeat:
                    child_scope = scope_key
                    if repeating_group:
                        child_scope = scope_key + "/" + link + ":" + ritem["id"]
                    child_answered = evaluate(
                        item["item"], children_by_node.get(id(ritem), {}) if ritem is not None else {},
                        child_scope, enabled,
                    )
                if required_check and enabled and item.get("required"):
                    if item["type"] == "group":
                        if ritem is None or not child_answered:
                            _fail("REQUIRED_GROUP_MISSING", path)
                    elif not values:
                        _fail("REQUIRED_ANSWER_MISSING", path)
                subtree_answered = subtree_answered or child_answered
        return subtree_answered

    evaluate(q["item"], root, "", True)
    return {"status": "PASS", "validator_version": VALIDATOR_VERSION,
            "questionnaire": canonical, "response_status": status,
            "answered_item_count": answered_count,
            "enabled_link_ids": [link for link in model.order if link in enabled_links],
            "item_instance_ids": instance_order}


def validate_submission(submission: dict, packet: dict) -> dict:
    """First verify existing packet/binding hashes, then verify actual answers."""
    from ..p2_checkpoint_packet import validate_review_submission

    validate_review_submission(submission, packet)
    return validate_questionnaire_response(packet["questionnaire"]["resource"],
                                           submission["questionnaire_response"], require_completed=True)
