"use strict";

const byId = id => document.getElementById(id);
const assignment = JSON.parse(byId("assignment").textContent);
const targets = new Map(assignment.targets.map(row => [row.id, row]));
const evidence = new Map(assignment.evidence.map(row => [row.id, row]));
const boundKeys = ["version", "assignment", "reviewer", "mode", "checkpoint", "revision", "packet_sha256",
  "licensed_sha256", "form_sha256", "delivery_sha256"];
const binding = Object.fromEntries(boundKeys.map(key => [key, assignment[key]]));
const controls = new Map();
const openDocuments = new Set();

function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(text, action, className) {
  const node = element("button", text, className);
  node.type = "button";
  node.addEventListener("click", action);
  return node;
}

function status(text, error = false) {
  byId("status").textContent = text;
  byId("status").dataset.error = error;
}

function highlighted(text, search) {
  const result = element("p", undefined, "source-body");
  if (!search) {
    result.textContent = text;
    return result;
  }
  const escaped = search.replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  let after = 0;
  for (const match of text.matchAll(new RegExp(escaped, "giu"))) {
    result.append(text.slice(after, match.index), element("mark", match[0]));
    after = match.index + match[0].length;
  }
  result.append(text.slice(after));
  return result;
}

function renderDocuments() {
  const query = byId("search").value.trim();
  const type = byId("types").value;
  const container = byId("documents");
  container.replaceChildren();
  const selected = assignment.evidence.filter(row =>
    (!type || row.type === type) &&
    (!query || [row.type, row.time, row.source, row.text].join(" ").toLowerCase().includes(query.toLowerCase())));
  for (const row of selected) {
    const detail = element("details");
    detail.id = "source-" + row.id;
    detail.append(element("summary", [row.time || "时间未定", row.type, row.source].join(" · ")),
      highlighted(row.text, query));
    detail.open = openDocuments.has(row.id);
    detail.addEventListener("toggle", () => {
      if (detail.open) openDocuments.add(row.id);
      else openDocuments.delete(row.id);
    });
    container.append(detail);
  }
  if (!selected.length) container.append(element("p", "没有匹配的文书。", "hint"));
  byId("evidence-count").textContent = `· ${selected.length} / ${evidence.size}`;
}

function jumpToSource(id) {
  if (!byId("source-" + id)) {
    byId("search").value = "";
    byId("types").value = "";
    renderDocuments();
  }
  const detail = byId("source-" + id);
  detail.open = true;
  detail.querySelector("summary").focus({preventScroll: true});
  detail.scrollIntoView({block: "nearest"});
}

function showLinks(parent, ids, label) {
  if (!ids?.length) return;
  const links = element("div");
  links.append(element("span", label + " ", "meta"));
  for (const id of ids) links.append(button(evidence.get(id).source, () => jumpToSource(id), "source-link"));
  parent.append(links);
}

function optionsFor(spec, target) {
  if (spec.kind === "actions") return Object.fromEntries(target.actions.map(row => [row.id, row.text]));
  return spec.options;
}

function evidencePicker(value, target) {
  const selected = new Set(Array.isArray(value) ? value.filter(id => evidence.has(id)) : []);
  const details = element("details");
  const heading = element("summary");
  const search = element("input");
  search.type = "search";
  search.placeholder = "输入关键词或日期检索原文";
  search.setAttribute("aria-label", "检索可引用的原文");
  const chosen = element("div", undefined, "choices");
  const matches = element("div", undefined, "choices");
  const order = Array.from(new Set([...(target?.evidence || []), ...evidence.keys()]), id => evidence.get(id));
  let limit = 12;

  function update() {
    heading.textContent = "关联原文 · " + selected.size + " 条";
    chosen.replaceChildren();
    for (const id of selected) {
      chosen.append(button(evidence.get(id).source, () => jumpToSource(id), "source-link"),
        button("移除", () => { selected.delete(id); update(); }, "source-link"));
    }
    matches.replaceChildren();
    if (!details.open) return;
    const query = search.value.trim().toLowerCase();
    const result = order.filter(row => !selected.has(row.id) &&
      (!query || [row.time, row.type, row.source, row.text].join(" ").toLowerCase().includes(query)));
    for (const row of result.slice(0, limit)) {
      const label = [row.time, row.type, row.source].filter(Boolean).join(" · ");
      matches.append(button("关联 " + label, () => { selected.add(row.id); update(); }),
        button("查看", () => jumpToSource(row.id), "source-link"));
    }
    if (result.length > limit) matches.append(button("更多原文", () => { limit += 12; update(); }));
    if (!result.length) matches.append(element("p", "没有其他匹配的文书。", "hint"));
  }

  details.append(heading, chosen, search, matches);
  details.addEventListener("toggle", update);
  search.addEventListener("input", () => { limit = 12; update(); });
  update();
  return {details, value: () => Array.from(selected)};
}

function collect(entries) {
  return Object.fromEntries(entries.map(([spec, control]) => [spec.id, control.value()])
    .filter(([, value]) => value !== undefined));
}

function questions(specs, target, values = {}, path) {
  const content = document.createDocumentFragment();
  const entries = [];
  for (const spec of specs) {
    const control = field(spec, target, values[spec.id], path + "/" + spec.id);
    entries.push([spec, control]);
    content.append(control.container);
  }
  return {content, value: () => collect(entries)};
}

function field(spec, target, value, path) {
  const container = element("fieldset");
  container.dataset.kind = spec.kind;
  container.dataset.field = spec.id;
  container.append(element("legend", spec.label + (spec.required ? " *" : "")));
  if (spec.id.startsWith("prior.")) {
    const prior = assignment.prior_questions.find(row => "prior." + row.id === spec.id);
    container.append(element("p", prior.problem + " · 下一步骤 " + prior.next_step, "hint"));
  }
  if (spec.kind === "group") {
    const group = questions(spec.children, target, value, path);
    container.append(group.content);
    return {container, value: group.value};
  }
  if (spec.kind === "repeat") {
    const holder = element("div");
    const rows = new Map();
    function add(initial = {}) {
      const id = initial.id || "item-" + crypto.randomUUID();
      const row = element("div", undefined, "repeat-row");
      const nested = questions(spec.children, target, initial, path + "/" + id);
      rows.set(id, nested);
      row.append(nested.content, button("移除本条", () => {
        rows.delete(id);
        row.remove();
      }));
      holder.append(row);
    }
    for (const row of value || []) add(row);
    container.append(holder, button("添加一条", () => add()));
    return {container, value: () => Array.from(rows, ([id, group]) => ({id, ...group.value()}))};
  }
  if (spec.kind === "text") {
    const input = element("textarea");
    input.value = value || "";
    input.maxLength = 8000;
    input.required = spec.required;
    input.setAttribute("aria-label", spec.label);
    container.append(input);
    return {container, value: () => input.value.trim() || undefined};
  }
  if (spec.kind === "evidence") {
    const picker = evidencePicker(value, target);
    container.append(picker.details);
    return {container, value: picker.value};
  }
  const choices = element("div", undefined, "choices");
  const inputs = [];
  if (spec.kind === "choice" && !spec.required) {
    const clear = button("清除", () => inputs.forEach(input => { input.checked = false; }));
    choices.append(clear);
  }
  for (const [id, label] of Object.entries(optionsFor(spec, target))) {
    const input = element("input");
    input.type = spec.kind === "choice" ? "radio" : "checkbox";
    input.name = path;
    input.value = id;
    input.required = spec.kind === "choice" && spec.required;
    input.checked = spec.kind === "choice" ? value === id : (value || []).includes(id);
    inputs.push(input);
    const option = element("label", undefined, "option");
    option.append(input, label);
    choices.append(option);
  }
  container.append(choices);
  return {container, value: () => spec.kind === "choice"
    ? inputs.find(input => input.checked)?.value
    : inputs.filter(input => input.checked).map(input => input.value)};
}

function renderForm(answers = {}) {
  const form = byId("questions");
  form.replaceChildren();
  controls.clear();
  for (const task of assignment.form) {
    const target = targets.get(task.id);
    const section = element("section", undefined, "task");
    section.id = "task-" + task.id;
    section.dataset.target = task.id;
    section.append(element("h2", task.label));
    if (target?.time) section.append(element("p", target.time, "meta"));
    if (target?.text) section.append(element("p", target.text));
    if (target?.after_text) {
      const comparison = element("div", undefined, "pair");
      if (target.before_text) {
        const earlier = element("section");
        earlier.append(element("h3", "既往认知 · 当前许可"), element("p", target.before_text));
        comparison.append(earlier);
      }
      const latest = element("section");
      latest.append(element("h3", "当前认知"), element("p", target.after_text));
      comparison.append(latest);
      section.append(comparison);
    }
    if (target?.mode) {
      section.append(element("h3", target.mode));
      const actions = element("ul");
      for (const action of target.actions) actions.append(element("li", action.text));
      section.append(actions);
      if (target.conditions) section.append(element("p", target.conditions));
    }
    if (target?.lesson) {
      const lesson = element("details");
      lesson.append(element("summary", "拟迁移的临床推理经验"), element("p", target.lesson));
      section.append(lesson);
    }
    if (target?.pair) {
      const pair = element("div", undefined, "pair");
      for (const [index, text] of target.pair.entries()) {
        const block = element("section");
        block.append(element("h3", index === 0 ? "方案甲" : "方案乙"), element("p", text));
        pair.append(block);
      }
      section.append(pair);
    }
    showLinks(section, target?.evidence, "相关原文");
    showLinks(section, target?.before_evidence, "较早 CP 许可");
    showLinks(section, target?.after_evidence, "当前 CP 许可");
    const group = questions(task.questions, target, answers[task.id], task.id);
    controls.set(task.id, group);
    section.append(group.content);
    form.append(section);
  }
}

function exportResponse(final) {
  const format = final ? "FINAL" : "DRAFT";
  const answers = Object.fromEntries(Array.from(controls, ([id, group]) => [id, group.value()]));
  const response = {...binding, authored: new Date().toISOString(), status: format, answers};
  const url = URL.createObjectURL(new Blob([JSON.stringify(response, null, 2)], {type: "application/json"}));
  const link = element("a");
  link.href = url;
  link.download = assignment.assignment + "-" + format.toLowerCase() + ".json";
  link.click();
  setTimeout(() => URL.revokeObjectURL(url), 2000);
  status(final ? "最终文件已导出，请交给研究协调员。" : "草稿文件已导出。");
}

function validateForm() {
  if (!byId("questions").reportValidity()) return false;
  const values = controls.get("reference")?.value();
  if (values) {
    const modes = Object.keys(values).filter(key => key.startsWith("Q2a.") && values[key] === "ACCEPTABLE")
      .map(key => key.slice(4));
    const groups = values.Q2b || [];
    if (modes.some(mode => !groups.some(row => row.mode === mode)) ||
      groups.some(row => !modes.includes(row.mode) || !row.actions?.length)) {
      status("请为每种认可模式提供至少一组完整动作，并检查组合中的动作。", true);
      return false;
    }
    if ((values.Q1a === "SUBSTANTIAL_MISSING" && !values["Q1a.missing"]) ||
      (values.Q1b === "CONFLICT" && !values["Q1b.evidence"]?.length)) {
      status("请填写重要缺失资料，或关联相互冲突的原文。", true);
      return false;
    }
  }
  if (assignment.mode === "uncertainty") {
    for (const group of controls.values()) {
      const answers = group.value();
      const fields = [answers.status, answers.blocking];
      if ((answers.existence === "ABSENT" && fields.some(x => x !== "NOT_APPLICABLE")) ||
          (answers.existence === "PRESENT" && fields.includes("NOT_APPLICABLE"))) {
        status("请按问题是否存在填写状态及阻断性。", true);
        return false;
      }
    }
  }
  if (assignment.mode === "plans") {
    for (const group of controls.values()) {
      const answers = group.value();
      if (answers.Q4 !== "NONE" && !answers["Q4.reason"]) {
        status("请说明 Q4 严重度或无法判断的理由。", true);
        return false;
      }
    }
  }
  if (assignment.mode === "origin" && ["events", "opportunities"].some(key =>
    (controls.get("origin").value()[key] || []).some(row => !row.evidence.length))) {
    status("请为每个管理事件关联原文。", true);
    return false;
  }
  return true;
}

byId("title").textContent = assignment.title;
document.title = assignment.title + " · PDAC";
const reviewStatus = assignment.engineering_qa ? "工程回收测试" : assignment.synthetic ? "合成示例" :
  assignment.clinical_status === "DEVELOPMENT_PROVISIONAL" ? "开发期材料，临床核验待完成" : "开发评价";
byId("scope").textContent = [reviewStatus, assignment.checkpoint_label,
  assignment.time, "评价者 " + assignment.reviewer].filter(Boolean).join(" · ");
byId("question").textContent = assignment.question;
const notices = {
  origin: "依据观察范围内的原文，分别记录临床团队作出的管理判断和具有独立临床意义的决策机会。",
  material: "原文与实际交付的许可片段均可查看。请在涉及的评价对象下记录发现及出处。",
  reference: "请依据此时点资料填写独立意见。最终文件交回并锁定后，研究协调员可发放下一阶段资料。",
  confirmation: "按完整组合评价。每组动作、依赖和条件共同成立。",
  uncertainty: "逐项确认临床问题的存在性、状态与阻断性。",
  plans: "分别评价匿名计划中的取证增量价值和不可接受问题。",
  mechanism: "逐项核对原文与认知或管理输出。可跳过分配范围内暂未评价的条目。",
  rsi: "对照两份匿名输出，记录临床差异及其原文依据。",
};
byId("notice").textContent = notices[assignment.mode] || "";
const typeSelector = byId("types");
for (const type of ["", ...new Set(assignment.evidence.map(row => row.type))]) {
  const option = element("option", type || "全部文书");
  option.value = type;
  typeSelector.append(option);
}
for (const task of assignment.form.length > 1 ? assignment.form : []) {
  const link = element("a", task.label);
  link.href = "#task-" + task.id;
  byId("task-index").append(link);
}
byId("search").addEventListener("input", renderDocuments);
typeSelector.addEventListener("change", renderDocuments);
byId("draft").addEventListener("click", () => exportResponse(false));
byId("restore").addEventListener("click", () => byId("draft-file").click());
byId("draft-file").addEventListener("change", async event => {
  const [file] = event.target.files;
  if (!file) return;
  const before = Object.fromEntries(Array.from(controls, ([id, group]) => [id, group.value()]));
  try {
    const response = JSON.parse(await file.text());
    if (response.status !== "DRAFT" ||
        boundKeys.some(key => response[key] !== binding[key]) ||
        typeof response.answers !== "object" || !response.answers || Array.isArray(response.answers)) {
      throw new Error("DRAFT_MISMATCH");
    }
    renderForm(response.answers);
    status("已恢复这一份评价表的草稿。");
  } catch {
    renderForm(before);
    status("无法恢复此草稿。请检查分配和表单版本。", true);
  } finally {
    event.target.value = "";
  }
});
byId("final").addEventListener("click", () => {
  if (validateForm()) byId("submit-dialog").showModal();
});
byId("submit-dialog").addEventListener("close", event => {
  if (event.target.returnValue === "final") exportResponse(true);
  event.target.returnValue = "";
});
renderDocuments();
renderForm();
