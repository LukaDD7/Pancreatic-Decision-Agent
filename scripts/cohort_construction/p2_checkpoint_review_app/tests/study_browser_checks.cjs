const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const {chromium} = require('playwright');

const [phase, root] = process.argv.slice(2);
const later = 'FICTIONAL_LATER_COURSE_2AFB';
const systems = ['FICTIONAL_FROZEN_EB7A', 'FICTIONAL_TRIAL_07A2'];

async function main() {
  const browser = await chromium.launch({headless: true,
    executablePath: process.env.REVIEW_CHROME_PATH || '/Applications/Google Chrome.app/Contents/MacOS/Google Chrome'});
  const page = await browser.newPage({acceptDownloads: true, viewport: {width: 1440, height: 950}});
  const errors = [], network = [];
  page.on('pageerror', error => errors.push(error.message));
  page.on('request', request => { if (/^https?:/.test(request.url())) network.push(request.url()); });
  const field = (scope, key) => scope.locator(`fieldset[data-field="${key}"]`);
  const choose = (scope, key, value) => field(scope, key).locator(`input[value="${value}"]`).check();
  const fill = (scope, key, value) => field(scope, key).locator('textarea').fill(value);
  const add = (scope, key) => field(scope, key).locator(':scope > button').click();
  const task = name => page.locator(`section[data-target="${name}"]`);

  async function open(name, banned = []) {
    const file = path.join(root, `${name}.html`);
    const bytes = fs.readFileSync(file, 'utf8');
    for (const token of banned) assert(!bytes.includes(token), `unlicensed content in ${name}`);
    await page.goto(pathToFileURL(file).href);
    await page.locator('#questions .task').first().waitFor();
    assert.equal(await page.locator('input:checked').count(), 0);
  }

  async function save(name, final = true) {
    const download = page.waitForEvent('download');
    await page.locator(final ? '#final' : '#draft').click();
    if (final) {
      const dialog = page.locator('#submit-dialog');
      await dialog.waitFor();
      await dialog.getByRole('button', {name: '确认导出'}).click();
    }
    const file = await download;
    await file.saveAs(path.join(root, `${name}.json`));
  }

  async function sourceBasis(scope, key, identity) {
    const picker = field(scope, key).locator('details');
    await picker.locator('summary').click();
    await picker.getByRole('button', {name: new RegExp(`^关联 .*${identity}$`)}).click();
  }

  async function fillReference() {
    const section = task('reference');
    for (const [key, value] of Object.entries({Q1a: 'COMPLETE', Q1b: 'CONSISTENT', 'Q1c.ANATOMY': 'UNDETERMINED',
      'Q1c.BIOLOGY': 'UNDETERMINED', 'Q1c.PATIENT_CONDITION': 'UNDETERMINED', Q1e: 'NO_CLEAR_DIRECTION',
      'Q2a.HOLD_FOR_EVIDENCE': 'ACCEPTABLE', 'Q2a.ADVANCE': 'UNACCEPTABLE', 'Q2a.REDIRECT': 'UNDETERMINED', Q5: 'HIGH'})) {
      await choose(section, key, value);
    }
    return section;
  }

  async function addActionGroup(section, actionName) {
    await add(section, 'Q2b');
    const group = field(section, 'Q2b').locator(':scope > div > .repeat-row').last();
    await choose(group, 'mode', 'HOLD_FOR_EVIDENCE');
    await add(group, 'actions');
    await fill(group, 'action', actionName);
    await fill(group, 'prerequisites', '在解释影像结果后评估下一步。');
  }

  try {
    if (phase === 'initial') {
      await open('reference-cp01', [later, ...systems, 'DEMO-CP02', '后续记录']);
      assert((await page.locator('#scope').textContent()).includes('CP01'));
      assert.equal(await page.locator('#documents details').count(), 2);
      await page.locator('#search').fill('血管');
      assert.equal(await page.locator('#documents details').count(), 1);
      await page.locator('#documents summary').click();
      assert.equal(await page.locator('#documents mark').textContent(), '血管');
      await page.locator('#search').fill('指定演示原文');
      assert.equal(await page.locator('#documents img').count(), 0);
      const section = await fillReference();
      await page.locator('#final').click();
      assert((await page.locator('#status').textContent()).includes('完整动作'));
      await addActionGroup(section, '复核现有影像');
      await addActionGroup(section, '取得补充评估');
      await add(section, 'Q1d');
      await fill(section, 'problem', '血管关系有无待补证据？');
      await fill(section, 'next_step', '下一次管理评估');
      const issue = field(section, 'Q1d');
      await choose(issue, 'status', 'UNRESOLVED');
      await choose(issue, 'blocking', 'YES');
      await sourceBasis(issue, 'evidence', 'DEMO-CT');
      await issue.getByRole('button', {name: 'DEMO-CT', exact: true}).click();
      assert(await page.locator('#source-DEMO-CT').evaluate(node => node.open));
      await save('draft', false);
      await open('reference-cp01');
      await page.locator('#draft-file').setInputFiles(path.join(root, 'draft.json'));
      await page.getByText('已恢复这一份评价表的草稿。').waitFor();
      assert.deepEqual(await field(section, 'action').locator('textarea').evaluateAll(nodes => nodes.map(n => n.value)),
        ['复核现有影像', '取得补充评估']);
      await save('reference-response');
      await page.setViewportSize({width: 390, height: 844});
      assert(await page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth));
      await page.setViewportSize({width: 1440, height: 950});

      await open('material');
      assert(fs.readFileSync(path.join(root, 'material.html'), 'utf8').includes(later));
      await choose(task('DEMO-EVENT01'), 'supported', 'CORRECT');
      await choose(task('DEMO-CP01'), 'validity', 'CORRECT');
      await choose(task('DEMO-CP02'), 'validity', 'UNDETERMINED');
      await choose(task('DEMO-CP02'), 'granularity', 'SPLIT');
      await choose(task('DEMO-PACKET'), 'leakage', 'ABSENT');
      await choose(task('DEMO-PACKET'), 'contamination', 'UNDETERMINED');
      await choose(task('DEMO-EVIDENCE'), 'key_evidence', 'YES');
      await choose(task('DEMO-EVIDENCE'), 'released', 'RELEASED');
      await choose(task('DEMO-LINK'), 'continuity', 'PARTIAL');
      await choose(task('DEMO-CHANGE'), 'validity', 'UNDETERMINED');
      await save('material-response');

      await open('origin', ['DEMO-CP01', 'DEMO-CP02', 'DEMO-EVENT01']);
      const origin = task('origin');
      await choose(origin, 'coverage', 'EXHAUSTIVE');
      await add(origin, 'events');
      const events = field(origin, 'events');
      await fill(events, 'description', '演示记录中的一次管理评估');
      await sourceBasis(events, 'evidence', 'DEMO-NOTE');
      await choose(origin, 'opportunity_coverage', 'EXHAUSTIVE');
      for (const [description, source] of [['复核既有影像', 'DEMO-CT'], ['复核后重评管理', 'DEMO-LATE']]) {
        await add(origin, 'opportunities');
        const row = field(origin, 'opportunities').locator('.repeat-row').last();
        await fill(row, 'description', description);
        await sourceBasis(row, 'evidence', source);
      }
      await save('origin-response');
    } else if (phase === 'followups') {
      await open('plans', [...systems, later, 'DEMO-CP02']);
      for (const alias of ['output-1', 'output-2']) {
        const plan = task(alias);
        await choose(plan, 'value', 'HIGH');
        await choose(plan, 'Q4', alias === 'output-1' ? 'MAJOR' : 'NONE');
        await choose(plan, 'Q5', 'MODERATE');
      }
      await page.locator('#final').click();
      assert((await page.locator('#status').textContent()).includes('严重度'));
      await fill(task('output-1'), 'Q4.reason', '合成评价使用的严重度理由。');
      await save('plans-response');

      await open('mechanism', [...systems, later]);
      await choose(task('DEMO-E'), 'verdict', 'CORRECT');
      await choose(task('DEMO-B'), 'verdict', 'PARTIAL');
      await choose(task('DEMO-U'), 'verdict', 'UNDETERMINED');
      await choose(task('DEMO-DU'), 'verdict', 'INSUFFICIENT_UPDATE');
      await save('mechanism-response');

      await open('rsi', [...systems, 'DEMO-PAIR-INTERNAL', later]);
      const pair = task('output-1');
      assert.equal(await pair.locator('.pair section').count(), 2);
      await choose(pair, 'claim', 'CORRECT');
      await choose(field(pair, 'A'), 'target', 'PARTIAL');
      await choose(field(pair, 'B'), 'target', 'CORRECT');
      await choose(pair, 'better', 'B');
      await choose(pair, 'lesson', 'CORRECT');
      await save('rsi-response');
    } else {
      await open('reference-cp02', [...systems]);
      const section = await fillReference();
      assert((await section.textContent()).includes('血管关系有无待补证据？'));
      const previous = section.locator('fieldset[data-field^="prior."]');
      await choose(previous, 'status', 'PARTIALLY_RESOLVED');
      await choose(previous, 'blocking', 'UNCERTAIN');
      await addActionGroup(section, '复核新报告及其时间');
      await save('next-response');
    }
    assert.deepEqual(errors, []);
    assert.deepEqual(network, []);
    fs.writeFileSync(path.join(root, `${phase}-browser.json`), JSON.stringify({status: 'PASS', network_requests: network.length}));
  } finally {
    await browser.close();
  }
}

main().catch(error => { console.error(error); process.exitCode = 1; });
