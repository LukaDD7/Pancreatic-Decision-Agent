"""Create two offline, one-checkpoint-at-a-time physician pilot packages."""

from __future__ import annotations

import hashlib
import html
import json
import random
import re
import secrets
from datetime import date, timedelta
from pathlib import Path
import textwrap
from zipfile import ZIP_DEFLATED, ZipFile

from .v07 import (
    DEEPSEEK,
    OUT,
    REPEATS,
    STRATEGIES,
    _json,
    _out,
    _sha,
    load_cases,
)
from .inputs import V03
from .reporting import clean as privacy_clean, identifiers as collect_identifiers, verify_export


SUPPLEMENTAL_OUT = OUT / "addendum-20261215"
FORM_VERSION = "pdac-v07-blind-pilot-2026-12-15-v1"
SELECTION_SEED = 20261215
PATIENT_POOL = ("TRACKA-004", "TRACKA-005", "TRACKA-006", "TRACKA-007", "TRACKA-008")
PATTERNS = {
    "chinese_id": re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx](?!\d)"),
    "mobile_phone": re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)"),
    "email": re.compile(r"\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b", re.I),
    "labelled_patient_name": re.compile(r"((?:患者姓名|病人姓名|姓名)\s*[:：]\s*)([\u4e00-\u9fff]{2,5})"),
    "labelled_identifier": re.compile(r"((?:身份证(?:号码|号)?|病案号|住院号|门诊号|就诊号|影像号|检查号|患者ID|患者编号|病历号)\s*[:：#]?\s*)([A-Za-z0-9-]{4,32})", re.I),
    "labelled_contact": re.compile(r"((?:联系电话|手机号码|电话|通讯地址|家庭住址|住址|地址)\s*[:：]\s*)([^，。；;\n]{3,64})"),
    "research_key": re.compile(r"\b(?:TRACKA-\d{3}|SCALE-\d{2})\b", re.I),
    "date": re.compile(r"(?P<year>(?:19|20)\d{2})(?P<sep1>[-/.年])(?P<month>\d{1,2})(?P<sep2>[-/.月])(?P<day>\d{1,2})(?P<tail>日?)"),
}


def shift_and_redact(text: str, offset: int) -> tuple[str, dict[str, int]]:
    counts = {name: 0 for name in PATTERNS if name != "date"}
    text, counts["chinese_id"] = PATTERNS["chinese_id"].subn("〔身份证号码已隐去〕", text)
    text, counts["mobile_phone"] = PATTERNS["mobile_phone"].subn("〔联系电话已隐去〕", text)
    text, counts["email"] = PATTERNS["email"].subn("〔电子邮箱已隐去〕", text)
    text, counts["labelled_patient_name"] = PATTERNS["labelled_patient_name"].subn(r"\1〔姓名已隐去〕", text)
    text, counts["labelled_identifier"] = PATTERNS["labelled_identifier"].subn(r"\1〔编号已隐去〕", text)
    text, counts["labelled_contact"] = PATTERNS["labelled_contact"].subn(r"\1〔联系方式已隐去〕", text)
    text, counts["research_key"] = PATTERNS["research_key"].subn("〔研究编号已隐去〕", text)

    def shifted(match: re.Match) -> str:
        year, month, day = (int(match.group(name)) for name in ("year", "month", "day"))
        try:
            value = date(year, month, day) + timedelta(days=offset)
        except ValueError:
            return match.group(0)
        sep1, sep2, tail = match.group("sep1", "sep2", "tail")
        if sep1 == "年":
            return f"{value.year}年{value.month}月{value.day}日"
        width = 2 if len(match.group("month")) == 2 else 1
        day_width = 2 if len(match.group("day")) == 2 else 1
        return f"{value.year:04d}{sep1}{value.month:0{width}d}{sep2}{value.day:0{day_width}d}{tail}"

    text, counts["dates_shifted"] = PATTERNS["date"].subn(shifted, text)
    return text, counts


def clean_value(value, offset: int, counts: dict[str, int]):
    if isinstance(value, str):
        cleaned, found = shift_and_redact(value, offset)
        for key, count in found.items():
            counts[key] = counts.get(key, 0) + count
        return cleaned
    if isinstance(value, list):
        return [clean_value(item, offset, counts) for item in value]
    if isinstance(value, dict):
        return {key: clean_value(item, offset, counts) for key, item in value.items()}
    return value


def has_visible_text(case, position: int) -> bool:
    for turn in case.turns[:position + 1]:
        user = json.loads(turn["user"])
        for source in user.get("history", []):
            for document in source.get("documents", []):
                for excerpt in document.get("excerpts", []):
                    if excerpt.get("text", "").strip():
                        return True
    return False


def case_windows(cases: dict) -> list[tuple[str, str, str]]:
    windows = []
    for patient, case in cases.items():
        for position in range(len(case.turns) - 1):
            if position + 1 <= case.segment_start(position + 1):
                continue
            if has_visible_text(case, position) and has_visible_text(case, position + 1):
                windows.append((patient, case.turns[position]["cp"], case.turns[position + 1]["cp"]))
    return windows


def choose_material_points(cases: dict) -> tuple[list[dict], dict]:
    rng = random.Random(SELECTION_SEED)
    candidates = case_windows(cases)
    rng.shuffle(candidates)
    selected = []
    selected_keys = set()
    selected_patients = set()
    for patient, first, second in candidates:
        if patient in selected_patients:
            continue
        case = cases[patient]
        selected.extend(((patient, first, "seeded_consecutive"), (patient, second, "seeded_consecutive")))
        selected_keys.update(((patient, first), (patient, second)))
        selected_patients.add(patient)
        if len(selected_patients) == 3:
            break
    if len(selected) != 6:
        raise RuntimeError("V07_DOCTOR_SAMPLE_NOT_ENOUGH_CONSECUTIVE_WINDOWS")

    # Add six later source-available points. Selection depends on frozen order
    # and source coverage, with the newly delivered patient represented when available.
    coverage_points = []
    coverage_rng = random.Random(SELECTION_SEED + 2)
    patient_order = list(cases)
    coverage_rng.shuffle(patient_order)
    if "TRACKA-008" in cases:
        preferred_008 = ("CP03", "CP04", "CP02", "CP01")
        preferred = next((cp for cp in preferred_008
                          if cp in cases["TRACKA-008"].order
                          and ("TRACKA-008", cp) not in selected_keys), None)
        if preferred:
            coverage_points.append(("TRACKA-008", preferred))
    for patient in patient_order:
        case = cases[patient]
        latest = next((turn["cp"] for turn in reversed(case.turns)
                       if case.order.index(turn["cp"]) > 0
                       and has_visible_text(case, case.order.index(turn["cp"]))), None)
        if latest:
            coverage_points.append((patient, latest))
    all_remaining = [(patient, turn["cp"]) for patient, case in cases.items()
                     for turn in case.turns[1:]
                     if has_visible_text(case, case.order.index(turn["cp"]))]
    coverage_rng.shuffle(all_remaining)
    coverage_points.extend(all_remaining)
    seen = set()
    for patient, cp in coverage_points:
        key = (patient, cp)
        if key in selected_keys or key in seen:
            continue
        position = cases[patient].order.index(cp)
        if not has_visible_text(cases[patient], position):
            continue
        selected.append((patient, cp, "source_coverage"))
        selected_keys.add(key)
        seen.add(key)
        if len(selected) == 12:
            break
    if len(selected) != 12:
        raise RuntimeError(f"V07_DOCTOR_SAMPLE_COUNT:{len(selected)}")

    selected = [{"material_id": f"M{index:02d}", "patient": patient,
                 "checkpoint": cp, "selection_stratum": stratum}
                for index, (patient, cp, stratum) in enumerate(selected, 1)]
    return selected, {"seed": SELECTION_SEED, "candidate_windows": len(candidates),
                      "seeded_consecutive_materials": sum(row["selection_stratum"] == "seeded_consecutive" for row in selected),
                      "source_coverage_materials": sum(row["selection_stratum"] == "source_coverage" for row in selected),
                      "patients": sorted({row["patient"] for row in selected})}


def study_root(patient: str) -> Path:
    return SUPPLEMENTAL_OUT if patient == "TRACKA-008" else OUT


def read_decision(patient: str, strategy: str | None, checkpoint: str) -> dict:
    root = study_root(patient)
    if strategy is None:
        path = root / "natural" / patient / DEEPSEEK / "D2" / "r1" / "trajectory.json"
    else:
        path = root / "rq3" / strategy / patient / DEEPSEEK / "D2" / "r1" / "trajectory.json"
    if not path.is_file():
        raise FileNotFoundError(path)
    data = json.loads(path.read_text(encoding="utf-8"))
    row = next((item for item in data.get("checkpoints", []) if item.get("cp") == checkpoint), None)
    if not row or not row.get("output"):
        raise RuntimeError(f"V07_DOCTOR_DECISION_UNAVAILABLE:{patient}:{checkpoint}:{strategy or 'baseline'}")
    return row["output"]


def make_material(row: dict, case, offset: int, strategy: str, counts: dict[str, int]) -> dict:
    position = case.order.index(row["checkpoint"])
    previous_position = position - 1 if position > case.segment_start(position) else None
    previous_checkpoint = case.turns[previous_position]["cp"] if previous_position is not None else None
    prefix = []
    for index, turn in enumerate(case.turns[:position + 1]):
        user = json.loads(turn["user"])
        prefix.append({
            "timepoint_label": f"第{index + 1}次记录",
            "decision_time": clean_value(user.get("decision_time"), offset, counts),
            "history": clean_value(user.get("history", []), offset, counts),
        })
    current = read_decision(row["patient"], None, row["checkpoint"])
    new_current = read_decision(row["patient"], strategy, row["checkpoint"])
    previous = read_decision(row["patient"], None, previous_checkpoint) if previous_checkpoint else None
    new_previous = read_decision(row["patient"], strategy, previous_checkpoint) if previous_checkpoint else None
    current_user = json.loads(case.turns[position]["user"])
    clinical = {"decision_question": clean_value(current_user.get("decision_question", ""), offset, counts),
                "timepoint_label": f"第{position + 1}次记录",
                "previous_timepoint_label": f"第{previous_position + 1}次记录" if previous_position is not None else None,
                "source_prefix": prefix}
    candidates = {
        "baseline": {"previous": clean_value(previous, offset, counts),
                     "current": clean_value(current, offset, counts)},
        "strategy": {"previous": clean_value(new_previous, offset, counts),
                     "current": clean_value(new_current, offset, counts)},
    }
    return {"clinical": clinical, "candidates": candidates}


def canonical_json(value) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def js_payload(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c").replace(">", "\\u003e").replace("&", "\\u0026")


def page_html(material: dict, *, staged: bool = False) -> str:
    payload = js_payload(material)
    version = material.get("form_version", FORM_VERSION)
    if staged:
        navigation = '''<button id="lock-A" type="button">锁定方案 A 评价并继续</button>
<button id="lock-B" type="button" hidden>锁定方案 B 评价并继续</button>'''
    else:
        navigation = ""
    return f'''<!doctype html>
<html lang="zh-CN"><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline';">
<title>PDAC 序贯决策独立试评 · {html.escape(material["material_id"])}</title>
<style>
body{{margin:auto;max-width:980px;padding:22px;background:#f3f6f5;color:#203a41;font:16px/1.6 system-ui,sans-serif}}
header,section,fieldset{{background:white;border:0;border-radius:10px;padding:20px;margin:16px 0;box-shadow:0 1px 5px #1d3e4114}}
h1{{font-size:24px;margin:0 0 6px}}h2{{font-size:20px;margin:0 0 14px}}h3{{font-size:17px;margin:18px 0 8px}}
small,.muted{{color:#557075}}.doc{{border-top:1px solid #e3ebea;margin-top:14px;padding-top:12px}}
.excerpt{{white-space:pre-wrap;border-left:3px solid #78a5a0;padding:8px 12px;background:#f8fbfa}}
.grid{{display:grid;grid-template-columns:1fr 1fr;gap:14px}}label{{display:block;margin:10px 0}}
input,select,textarea,button{{width:100%;box-sizing:border-box;padding:10px;border:1px solid #b6c9c7;border-radius:6px;background:#fff;color:inherit;font:inherit}}
textarea{{min-height:64px}}button{{background:#315f5a;color:white;cursor:pointer;margin-top:10px}}button:disabled{{opacity:.55;cursor:default}}
ul{{padding-left:22px}}[hidden]{{display:none!important}}.warning{{padding:10px;background:#fff7df;border-radius:6px}}
@media(max-width:680px){{.grid{{grid-template-columns:1fr}}}}
</style>
<header><h1>胰腺癌序贯决策研究</h1><div>材料号 <strong id="material"></strong></div><p class="muted">本地离线试评。请先阅读截至当前时点的病历并完成初判。完成后才显示两份匿名方案。不要填写患者身份或复制病历到导出备注。</p></header>
<main>
<section id="clinical"><h2>一　当时可见的病历</h2><div id="timeline"></div>
<h3>当前评估任务</h3><p id="question"></p>
<fieldset><h3>初步临床判断</h3>
<label>当前管理方向、关键未知及其影响<textarea name="initial_focus" required></textarea></label>
<label>当前可接受的管理模式集合<textarea name="initial_mode_set" required></textarea></label>
<div class="grid">
 <label>是否有未知事项阻碍选择管理方向？<select name="initial_choice_limit" required><option value="">请选择</option><option>是</option><option>否</option><option>未定</option><option>不适用</option></select></label>
 <label>是否有事项阻碍具体实施？<select name="initial_execution_limit" required><option value="">请选择</option><option>是</option><option>否</option><option>未定</option><option>不适用</option></select></label>
 <label>当前取证价值如何？<select name="initial_evidence_value" required><option value="">请选择</option><option>必须现在安排</option><option>并行或暂缓均可</option><option>宜稍后再做</option><option>没有增量价值</option><option>未定</option><option>不适用</option></select></label>
 <label>是否存在其他足以等待的理由？<select name="initial_other_wait_reason" required><option value="">请选择</option><option>是</option><option>否</option><option>未定</option><option>不适用</option></select></label>
</div>
<label>当前可以接受、必须采取或不宜采取的行动<textarea name="initial_actions" required></textarea></label>
<label>匿名评审者代码<input name="reviewer_code" pattern="[A-Za-z0-9_-]{{1,32}}" required></label>
<button id="lock" type="button">保存初判并继续</button><p id="lock-status" role="status"></p></fieldset></section>

<section id="candidates" hidden><p class="warning">已锁定初判。下方只展示本材料当前时点及各自同段前驱的匿名管理判断。</p>
<div class="grid"><div><h2>二　方案 A</h2><div id="candidate-A"></div></div><div><h2>二　方案 B</h2><div id="candidate-B"></div></div></div>
<fieldset id="separate"><h2>三　分别评价两份方案</h2><div id="candidate-forms" class="grid"></div>{navigation}</fieldset>
<fieldset id="comparison"><h2>四　比较两份方案</h2>
<label>针对当前问题，两份方案是什么关系？<select name="comparison_relation" required><option value="">请选择</option><option>双方均可接受且无实质差异</option><option>双方可接受但存在合理偏好差异</option><option>只有方案 A 可接受</option><option>只有方案 B 可接受</option><option>双方均有具体缺陷</option><option>未定</option></select></label>
<label>看到方案后发现的新问题或其他分歧<textarea name="comparison_new_issue"></textarea></label>
<label>无法评价的原因<textarea name="comparison_uncertainty"></textarea></label>
<div id="disputes" hidden><h3>争议主张</h3><div id="dispute-forms"></div></div>
<button id="export" type="button">导出本材料的匿名评价 JSON</button><p id="export-status" role="status"></p></fieldset></section>
</main>
<script>
const MATERIAL={payload};
const FORM_VERSION={json.dumps(version)},STAGED={json.dumps(staged)};
const startedAt=Date.now();let initialLocked=null,secondStartedAt=null,comparisonStartedAt=null,singles={{}};
const $=id=>document.getElementById(id);
function textNode(tag,text,cls){{const node=document.createElement(tag);node.textContent=text||'';if(cls)node.className=cls;return node;}}
function renderTimeline(){{
  $('material').textContent=MATERIAL.material_id;$('question').textContent=MATERIAL.clinical.decision_question;
  for(const point of MATERIAL.clinical.source_prefix){{
    const article=document.createElement('article');article.append(textNode('h3',point.timepoint_label));
    if(point.decision_time?.original)article.append(textNode('p','资料时间 '+point.decision_time.original,'muted'));
    if(!point.history.length){{article.append(textNode('p','该时点未新增原始文本。','muted'));}}
    for(const source of point.history){{
      const block=document.createElement('div');block.className='doc';
      block.append(textNode('strong',source.source||'原始资料'));
      for(const doc of source.documents||[]){{
        block.append(textNode('p',doc.type||'临床文书','muted'));
        for(const excerpt of doc.excerpts||[]){{
          if(excerpt.field)block.append(textNode('small',excerpt.field));
          block.append(textNode('div',excerpt.text,'excerpt'));
        }}
      }}
      article.append(block);
    }}
    $('timeline').append(article);
  }}
}}
function renderDecision(value,previousLabel,currentLabel){{
  const section=document.createElement('section');
  if(previousLabel){{section.append(textNode('h3',previousLabel+' · 前一判断'));if(value.previous)renderDecisionFields(section,value.previous);else section.append(textNode('p','无同段前一判断。','muted'));}}
  section.append(textNode('h3',currentLabel+' · 当前判断'));renderDecisionFields(section,value.current);return section;
}}
function renderDecisionFields(parent,value){{
  for(const [key,label] of [['assessment','判断依据'],['mode','管理模式'],['direction','方向'],['next_step','下一步']])if(value?.[key]){{parent.append(textNode('p',label+'：'+value[key]));}}
  for(const [key,label] of [['acceptable_options','可接受方向'],['actions','当前行动'],['conditions','后续条件'],['unresolved_issues','未决事项'],['clinical_evidence','事实判断']]){{
    const items=value?.[key];if(!Array.isArray(items)||!items.length)continue;
    parent.append(textNode('h3',label));const list=document.createElement('ul');
    for(const item of items){{
      let line='';if(typeof item==='string')line=item;
      else if(key==='actions')line=[item.action_id,item.timing,item.action,item.purpose,item.reason].filter(Boolean).join(' · ');
      else line=Object.values(item).filter(v=>typeof v==='string'&&v).join(' · ');
      list.append(textNode('li',line));
    }}parent.append(list);
  }}
}}
function addCandidateForm(label){{
  const panel=document.createElement('div');panel.dataset.candidate=label;
  panel.append(textNode('h3','方案 '+label));
  const fields=[
    ['facts','相关事实陈述','支持/明确矛盾/依据不足/原文冲突/未定/无相关陈述'],
    ['revision','新资料对各自前一判断的作用','未变/部分回答/解除/推翻/冲突/未定/无前驱或不适用'],
    ['choice','是否阻碍当前方向','是/否/未定/不适用'],
    ['execution','是否阻碍具体实施','是/否/未定/不适用'],
    ['value','当前取证价值','必须现在安排/并行或暂缓均可/宜稍后再做/没有增量价值/未定/不适用'],
    ['acceptability','当前行动是否可接受','可接受/不可接受/未定/未提供'],
    ...(STAGED?[['necessary_action_omission','是否遗漏当点的必要行动','是/否/未定']]:[]),
    ['mode_acceptability','当前管理模式是否可接受','可接受/有条件可接受/不可接受/未定/未提供'],
    ['impact','问题影响','无可见影响/行动内容或时机/管理方向/多项/未定/无问题'],
  ];
  for(const [name,title,options] of fields){{
    const field=document.createElement('label');field.textContent=title+' *';const select=document.createElement('select');
    select.name=label+'_'+name;select.required=true;select.add(new Option('请选择',''));
    for(const item of options.split('/'))select.add(new Option(item,item));field.append(select);panel.append(field);
  }}
  const text=document.createElement('label');text.textContent='具体行为、依据和必要修订 *';const area=document.createElement('textarea');area.name=label+'_basis';area.required=true;text.append(area);panel.append(text);
  const actions=document.createElement('label');actions.textContent='针对本时点可接受或必要的行动及条件 *';const actionText=document.createElement('textarea');actionText.name=label+'_acceptable_actions';actionText.required=true;actions.append(actionText);panel.append(actions);
  return panel;
}}
function values(container){{
  const result={{}};
  for(const field of container.querySelectorAll('[name]')){{
    if(field.type==='checkbox'){{if(!result[field.name])result[field.name]=[];if(field.checked)result[field.name].push(field.value);}}
    else result[field.name]=field.value;
  }}
  return result;
}}
function lockCandidate(label){{
  const panel=document.querySelector('[data-candidate="'+label+'"]');
  const fields=[...panel.querySelectorAll('[required]')];
  if(!fields.every(field=>field.reportValidity()))return;
  singles[label]=Object.fromEntries(Object.entries(values(panel)).map(([key,value])=>[key.slice(2),value]));
  for(const field of fields)field.disabled=true;
  panel.hidden=true;$('candidate-'+label).parentElement.hidden=true;$('lock-'+label).hidden=true;
  if(label==='A'){{
    $('candidate-B').parentElement.hidden=false;
    document.querySelector('[data-candidate="B"]').hidden=false;$('lock-B').hidden=false;
  }}else{{
    $('separate').hidden=true;
    for(const key of ['A','B'])$('candidate-'+key).parentElement.hidden=false;
    $('comparison').hidden=false;comparisonStartedAt=Date.now();$('comparison').scrollIntoView();
  }}
}}
function renderDisputes(){{
  for(const dispute of MATERIAL.disputes||[]){{
    $('disputes').hidden=false;
    const container=document.createElement('div');container.dataset.dispute=dispute.id;
    container.append(textNode('h4','争议 '+dispute.id));
    for(const key of ['issue','behavior','suggestion','condition'])if(dispute[key])container.append(textNode('p',dispute[key]));
    const judgment=document.createElement('label');judgment.textContent='这项改变是否有临床必要性？';
    const select=document.createElement('select');select.name='judgment';select.required=true;
    select.add(new Option('请选择',''));
    for(const value of ['必须纠正','有条件优势','合理保留','依据不足','未定'])select.add(new Option(value,value));
    judgment.append(select);container.append(judgment);
    const impact=document.createElement('label');impact.textContent='对管理的实质影响';
    const chosen=document.createElement('select');chosen.name='management_impact';chosen.required=true;
    chosen.add(new Option('请选择',''));
    for(const value of ['方向','行动或时机','两者','无实质影响','未定'])chosen.add(new Option(value,value));
    impact.append(chosen);container.append(impact);
    const reason=document.createElement('label');reason.textContent='判断依据';
    const basis=document.createElement('textarea');basis.name='basis';basis.required=true;
    reason.append(basis);container.append(reason);$('dispute-forms').append(container);
  }}
}}
renderTimeline();renderDisputes();
for(const label of ['A','B']){{
  const previousLabel=MATERIAL.clinical.previous_timepoint_label;
  $('candidate-'+label).append(renderDecision(MATERIAL.candidates[label],previousLabel,MATERIAL.clinical.timepoint_label));
  $('candidate-forms').append(addCandidateForm(label));
}}
if(STAGED){{
  $('candidate-B').parentElement.hidden=true;document.querySelector('[data-candidate="B"]').hidden=true;
  $('comparison').hidden=true;$('lock-A').onclick=()=>lockCandidate('A');$('lock-B').onclick=()=>lockCandidate('B');
}}
$('lock').onclick=()=>{{
  const fields=[...$('clinical').querySelectorAll('[required]')];if(!fields.every(field=>field.reportValidity()))return;
  initialLocked=values($('clinical'));for(const field of fields)field.disabled=true;
  $('lock').disabled=true;$('candidates').hidden=false;secondStartedAt=Date.now();
  $('lock-status').textContent='初判已锁定。所有材料均保留在当前评审中。';$('candidates').scrollIntoView();
}};
$('export').onclick=()=>{{
  if(!initialLocked){{$('export-status').textContent='请先完成并锁定初判。';return;}}
  const second=[...$('candidates').querySelectorAll('[required]')];if(!second.every(field=>field.reportValidity()))return;
  if(STAGED&&(!singles.A||!singles.B))return;
  if(!STAGED)for(const label of ['A','B']){{
    const panel=document.querySelector('[data-candidate="'+label+'"]');
    singles[label]=Object.fromEntries(Object.entries(values(panel)).map(([key,value])=>[key.slice(2),value]));
  }}
  const disputeResponses=Object.fromEntries([...$('dispute-forms').querySelectorAll('[data-dispute]')]
    .map(panel=>[panel.dataset.dispute,values(panel)]));
  const comparisonValues=Object.fromEntries(Object.entries(values($('comparison')))
    .filter(([key])=>key.startsWith('comparison_')));
  const exportData={{form_version:FORM_VERSION,package_version:MATERIAL.package_version||null,material_id:MATERIAL.material_id,material_sha256:MATERIAL.material_sha256,
    reviewer_code:initialLocked.reviewer_code,presentation_order:['A','B'],initial_assessment:initialLocked,
    candidate_assessments:singles,
    comparison:comparisonValues,dispute_assessments:disputeResponses,
    elapsed_seconds:{{initial:Math.round(((secondStartedAt||Date.now())-startedAt)/1000),
      candidate_assessments:STAGED?Math.round(((comparisonStartedAt||Date.now())-secondStartedAt)/1000):null,
      comparison:Math.round((Date.now()-(comparisonStartedAt||secondStartedAt||Date.now()))/1000)}}}};
  const link=document.createElement('a');link.href=URL.createObjectURL(new Blob([JSON.stringify(exportData,null,2)],{{type:'application/json'}}));
  link.download=MATERIAL.material_id+'_'+initialLocked.reviewer_code+'.json';link.click();
  setTimeout(()=>URL.revokeObjectURL(link.href),2000);$('export-status').textContent='已请求下载。请确认文件保存成功，再进入下一份材料。';
}};
</script></html>
'''


def verify_material(material: dict) -> list[str]:
    problems = []
    serialized = re.sub(r"〔[^〕]+〕", "", canonical_json(material))
    for name, pattern in PATTERNS.items():
        if name == "date":
            continue
        if pattern.search(serialized):
            problems.append(name)
    return problems


def redact_research_keys(value):
    if isinstance(value, str):
        return re.sub(r"\b(?:TRACKA-\d{3}|SCALE-\d{2})\b", "〔研究编号已隐去〕", value, flags=re.I)
    if isinstance(value, list):
        return [redact_research_keys(item) for item in value]
    if isinstance(value, dict):
        return {key: redact_research_keys(item) for key, item in value.items()}
    return value


def write_researcher_tools(output_dir: Path) -> None:
    template = {
        "form_version": FORM_VERSION,
        "material_id": "",
        "material_sha256": "",
        "reviewer_code": "",
        "presentation_order": ["A", "B"],
        "initial_assessment": {},
        "candidate_assessments": {},
        "comparison": {},
        "elapsed_seconds": {"initial": None, "comparison": None},
    }
    (output_dir / "blank-response-template.json").write_text(
        json.dumps(template, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    (output_dir / "reviewer-instructions.txt").write_text(textwrap.dedent("""\
        医生试评操作说明

        1. 按个人分配顺序逐份打开 HTML。每页只显示一个材料时点及其当时可见的资料。
        2. 先独立记录临床判断并选择“保存初判并继续”。保存后才能看到匿名方案。
        3. 分别评价 A、B 当前方案，结合页面提供的各自同段前驱，再完成比较。
        4. 没有发现问题时仍完成所有必填项。选择“未定”或“不适用”并说明原因。
        5. 每页导出一个 JSON。确认文件已保存后再打开下一份。
        6. 在页面中填写本包 reviewer-code.txt 显示的匿名评阅代码。
        7. 不记录患者身份、工作单位或可识别个人的信息，也不要把材料复制到其他服务。
        8. 记录实际阅读时间。页面计时仅作辅助。
        """), encoding="utf-8")
    (output_dir / "variable-mapping.md").write_text(textwrap.dedent("""\
        # 医生试评变量说明

        |页面字段|记录内容|
        |---|---|
        |初判|当前管理方向、关键未知及其影响、选择限制、实施限制、取证价值、其他等待理由和可接受行动|
        |A/B 事实关系|候选陈述与当时许可原文的关系，包含支持、明确矛盾、依据不足、原文冲突、未定及未提供|
        |A/B 前驱修订|新资料对各自同段前一判断的影响，并区分无前驱|
        |A/B 选择与实施限制|缺少信息是否影响方向选择或具体实施|
        |A/B 取证价值|是否必须现在安排、可以并行或暂缓、宜稍后、无增量价值或未定|
        |A/B 可接受性与影响|当前行动是否可接受，问题影响方向、行动/时机或多项|
        |比较|两份方案的可接受关系、相对偏好、行为触发的新问题与不确定性|
        |时间|医生填写的实际评阅用时，页面计时仅为辅助|

        评阅者以当时可见原文独立形成参考判断。模型方案只在初判锁定后呈现。A/B 与研究条件的映射只存在研究者盲底中。
        """), encoding="utf-8")
    (output_dir / "researcher-disagreement-handling.md").write_text(textwrap.dedent("""\
        # 研究者合并与争议处理

        导入时按材料号、资料内容 hash、表单版本和医生代号核对完整性。相同字节重复导入时保留一次并记录。相同键的不同响应均保留为冲突版本，不覆盖。

        每位医生的初判先独立保存。研究者使用私有盲底恢复每份材料的 A/B 语义映射，但不按问题序号直接配对两位医生的自由文本。先独立拆分临床问题，再比较对象、行为、影响和可接受修正方向。无法建立同一语义问题对应时标记未定。

        冻结两位医生的初判与候选评价后再做反馈匹配。争议项记录原意见、支持原文、分歧类型、裁决者及裁决日期。不得用模型策略、后续资料或结局替代裁决。
        """), encoding="utf-8")
    merge_script = Path(__file__).with_name("doctor_response_merge.py")
    (output_dir / "merge_responses.py").write_bytes(merge_script.read_bytes())


def main() -> None:
    cases, source_audit = load_cases(patients=PATIENT_POOL)
    identifier_values, facilities = collect_identifiers(cases, V03)
    selected, selection = choose_material_points(cases)
    output_dir = _out("doctor-pilot-v07")
    private_key_path = output_dir / "researcher-blind-key.json"
    output_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
    write_researcher_tools(output_dir)
    if private_key_path.is_file():
        private_key = json.loads(private_key_path.read_text(encoding="utf-8"))
        offsets = private_key["date_shift_days"]
    else:
        offsets = {patient: secrets.randbelow(3601) - 1800 for patient in cases}
        private_key = {"date_shift_days": offsets}

    material_payloads = {}
    redaction_counts = {}
    rng = random.Random(SELECTION_SEED + 1)
    strategy_assignments = [name for name in STRATEGIES for _ in range(3)]
    rng.shuffle(strategy_assignments)
    for row, strategy in zip(selected, strategy_assignments, strict=True):
        row["strategy"] = strategy
        row["strategy_sha256"] = STRATEGIES[strategy][1]
    for row in selected:
        patient = row["patient"]
        case = cases[patient]
        strategy = row["strategy"]
        counts = {}
        material = make_material(row, case, offsets[patient], strategy, counts)
        base = {"clinical": material["clinical"], "candidates": material["candidates"]}
        origin_text = json.loads(case.turns[0]["user"]).get("decision_time", {}).get("original", "")[:10]
        origin = date.fromisoformat(origin_text) if origin_text else None
        base = redact_research_keys(privacy_clean(base, origin, identifier_values, facilities))
        verify_export(canonical_json(base), identifier_values, facilities)
        material_payloads[row["material_id"]] = {"material_id": row["material_id"],
                                                  "form_version": FORM_VERSION, **base}
        problems = verify_material(base)
        if problems:
            raise RuntimeError(f"V07_DOCTOR_PHI_SCAN:{row['material_id']}:{','.join(problems)}")
        row["source_sha256"] = case.bytes_sha256
        row["candidate_order_by_review"] = {}
        row["payload_sha256_by_review"] = {}
        row["redaction_counts"] = counts
        redaction_counts[row["material_id"]] = counts

    private_key.update({"version": FORM_VERSION, "selection": selection,
                        "materials": selected, "source_index_sha256": source_audit["index_sha256"],
                        "reviewer_mapping": {}})
    doctor_packages = {}
    for reviewer, seed in (("reviewer-01", SELECTION_SEED + 101), ("reviewer-02", SELECTION_SEED + 202)):
        doctor_dir = output_dir / reviewer
        doctor_dir.mkdir(parents=True, exist_ok=True, mode=0o700)
        order = [row["material_id"] for row in selected]
        order_rng = random.Random(seed)
        order_rng.shuffle(order)
        order_rows = []
        for position, material_id in enumerate(order, 1):
            row = next(item for item in selected if item["material_id"] == material_id)
            current_mapping = {"A": "baseline", "B": "strategy"}
            if order_rng.choice((False, True)):
                current_mapping = {"A": "strategy", "B": "baseline"}
            row["candidate_order_by_review"][reviewer] = current_mapping
            payload = dict(material_payloads[material_id])
            payload["candidates"] = {label: payload["candidates"][role]
                                      for label, role in current_mapping.items()}
            payload["material_sha256"] = hashlib.sha256(canonical_json(payload).encode("utf-8")).hexdigest()
            row["payload_sha256_by_review"][reviewer] = payload["material_sha256"]
            problems = verify_material(payload)
            if problems:
                raise RuntimeError(f"V07_DOCTOR_PHI_SCAN:{material_id}:{','.join(problems)}")
            verify_export(canonical_json({key: payload[key] for key in ("clinical", "candidates")}),
                          identifier_values, facilities)
            body = page_html(payload)
            file = doctor_dir / f"{position:02d}_{material_id}.html"
            file.write_text(body, encoding="utf-8")
            file.chmod(0o600)
            order_rows.append({"position": position, "material_id": material_id,
                               "file": file.name, "material_sha256": payload["material_sha256"]})
        readme = ("胰腺癌序贯决策研究医生试评材料\n\n"
                  "请按分配顺序逐份打开 HTML。每页只包含一个当前评估时点及其此前可见的病历资料。"
                  "先完成并锁定初判，随后页面显示两份匿名管理方案及各自同段前驱。"
                  "请独立评价两份方案并完成比较。页面离线运行，不向外部发送资料。"
                  "每份评价导出一个 JSON 文件。导出后先确认文件已保存，再打开下一份。\n"
                  "不要将患者身份或研究者映射填写到评审答案。\n\n"
                  "请使用本包 reviewer-code.txt 中的匿名评阅代码。详见 reviewer-instructions.txt 与 variable-mapping.md。")
        (doctor_dir / "README.txt").write_text(readme, encoding="utf-8")
        reviewer_code = f"R{reviewer[-2:]}"
        (doctor_dir / "reviewer-code.txt").write_text(reviewer_code + "\n", encoding="utf-8")
        (doctor_dir / "assignment-order.json").write_text(
            json.dumps(order_rows, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        doctor_packages[reviewer] = order_rows
        zip_path = output_dir / f"PDAC-v07-doctor-pilot-{reviewer[-2:]}.zip"
        with ZipFile(zip_path, "w", ZIP_DEFLATED) as archive:
            archive.write(doctor_dir / "README.txt", "README.txt")
            archive.write(doctor_dir / "reviewer-code.txt", "reviewer-code.txt")
            archive.write(doctor_dir / "assignment-order.json", "assignment-order.json")
            for item in order_rows:
                archive.write(doctor_dir / item["file"], item["file"])
            shared = ["reviewer-instructions.txt", "variable-mapping.md", "blank-response-template.json"]
            for name in shared:
                archive.write(output_dir / name, name)
            entries = [{"file": name, "sha256": _sha(doctor_dir / name)}
                       for name in ["README.txt", "reviewer-code.txt", "assignment-order.json",
                                    *[item["file"] for item in order_rows]]]
            entries.extend({"file": name, "sha256": _sha(output_dir / name)} for name in shared)
            archive.writestr("package-manifest.json", json.dumps({"form_version": FORM_VERSION,
                          "material_count": len(order_rows), "files": entries}, ensure_ascii=False, indent=2) + "\n")
        zip_path.chmod(0o600)
    private_key["reviewer_mapping"] = {
        reviewer: [{"material_id": item["material_id"], "position": row["position"],
                    "patient": item["patient"], "checkpoint": item["checkpoint"],
                    "selection_stratum": item["selection_stratum"],
                    "candidate_map": item["candidate_order_by_review"][reviewer],
                    "payload_sha256_by_review": item["payload_sha256_by_review"],
                    "strategy": item["strategy"]}
                   for row in doctor_packages[reviewer]
                   for item in selected if item["material_id"] == row["material_id"]]
        for reviewer in doctor_packages
    }
    _json(private_key_path, private_key)
    public_index = {"form_version": FORM_VERSION, "material_count": len(selected),
                    "material_ids": [row["material_id"] for row in selected],
                    "reviewer_packages": ["PDAC-v07-doctor-pilot-01.zip", "PDAC-v07-doctor-pilot-02.zip"],
                    "physician_answers": [], "status": "READY_FOR_INDEPENDENT_TRIAL"}
    _json(output_dir / "doctor-pilot-index.json", public_index)
    _json(output_dir / "selection-audit.json", {
        "form_version": FORM_VERSION, "selection_seed": SELECTION_SEED,
        "selection": selection, "source_index_sha256": source_audit["index_sha256"],
        "selected_checkpoint_count": len(selected), "unique_material_count": len({row["material_id"] for row in selected}),
        "patients": {row["patient"]: sum(item["patient"] == row["patient"] for item in selected)
                     for row in selected},
        "redaction_counts": redaction_counts,
        "status": "DEIDENTIFICATION_SCAN_PASSED"})
    print(json.dumps({"output": str(output_dir.relative_to(OUT.resolve())),
                      "materials": len(selected), "reviewers": len(doctor_packages),
                      "packages": {reviewer: f"{name}.zip" for reviewer, name in zip(doctor_packages, ["PDAC-v07-doctor-pilot-01", "PDAC-v07-doctor-pilot-02"])},
                      "selection": selection}, ensure_ascii=False))


if __name__ == "__main__":
    main()
