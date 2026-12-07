// 用 jsdom 加载“真实服务渲染出的页面”，执行页面自带 JS，
// 通过点击页面按钮/填写表单驱动与值班员相同的操作，核对 DOM 渲染结果。
let JSDOM;
try { ({ JSDOM } = require('jsdom')); }
catch (_) { ({ JSDOM } = require('/tmp/pagedrive/node_modules/jsdom')); }

const BASE = process.env.TF_BASE || 'http://127.0.0.1:8000';
const log = [];
let failures = 0;
function check(name, cond, detail = '') {
  log.push(`${cond ? 'PASS' : 'FAIL'}  ${name}${detail ? '  | ' + detail : ''}`);
  if (!cond) failures++;
  console.log(`${cond ? 'PASS' : 'FAIL'}  ${name}${detail ? '  | ' + detail : ''}`);
}
const sleep = ms => new Promise(r => setTimeout(r, ms));

async function fetchPage() {
  const resp = await fetch(BASE + '/');
  return await resp.text();
}

function card(doc, name) {
  return [...doc.querySelectorAll('#workers .panel')]
    .find(p => (p.querySelector('h2')?.textContent || '').includes(name));
}
function cardPid(doc, name) {
  const t = card(doc, name)?.textContent || '';
  const m = t.match(/在用 PID\s*(\d+)/);
  return m ? Number(m[1]) : null;
}
function cardFpt(doc, name) {
  const t = card(doc, name)?.textContent || '';
  const m = t.match(/实际每拍帧数\s*(\d+)\s*帧\/拍/);
  return m ? Number(m[1]) : null;
}
function cardBadge(doc, name) {
  return card(doc, name)?.querySelector('.badge')?.textContent?.trim() || '';
}
function clickCardButton(doc, name, label) {
  const btn = [...(card(doc, name)?.querySelectorAll('button') || [])]
    .find(b => b.textContent.trim() === label && !b.disabled);
  if (!btn) return false;
  btn.click();
  return true;
}
async function waitFor(fn, timeout = 15000, interval = 200) {
  const t0 = Date.now();
  let last;
  while (Date.now() - t0 < timeout) {
    try { last = fn(); if (last) return last; } catch (e) { last = e; }
    await sleep(interval);
  }
  throw new Error('waitFor timeout: ' + (last && last.message ? last.message : String(last)));
}
function verdict(doc) {
  const el = doc.querySelector('#replaceReport .verdict');
  return el ? { cls: el.className, text: el.textContent.replace(/\s+/g, ' ').trim() } : null;
}

(async () => {
  const html = await fetchPage();
  check('服务返回页面含换新表单', html.includes('id="replStartBtn"') && html.includes('每拍帧数'));

  const dom = new JSDOM(html, {
    runScripts: 'dangerously',
    pretendToBeVisual: true,
    beforeParse(window) {
      window.fetch = (url, opts) => globalThis.fetch(
        typeof url === 'string' ? new URL(url, BASE).toString() : url, opts);
      window.confirm = () => true; // 模拟退出按钮的确认框
    },
  });
  const doc = dom.window.document;

  await sleep(1800); // 等首次 refresh 与 700ms 轮询
  check('页面渲染两张通道卡片', doc.querySelectorAll('#workers .panel').length === 2);
  const opts = [...doc.getElementById('replChannel').options].map(o => o.textContent.trim());
  check('通道下拉列出两路且标注 PID/每拍', opts.length === 2 && opts.every(o => /pid=/.test(o) && /每拍=/.test(o)),
    opts.join(' || '));
  check('实例计数显示 x/3', /样例实例\s*\d+\/3/.test(doc.getElementById('instanceCount').textContent),
    doc.getElementById('instanceCount').textContent);

  // ---- 步骤 1：在网页上把另一路 worker2 预暂停 ---------------------------
  check('点击 worker2 卡片“暂停”按钮', clickCardButton(doc, 'worker2', '暂停'));
  await waitFor(() => cardBadge(doc, 'worker2') === '已暂停', 6000);
  check('worker2 卡片徽标变为“已暂停”', cardBadge(doc, 'worker2') === '已暂停');

  // 选目标路 worker1；UI 应禁用“先停旧再拉新”并给出保护提示
  const sel = doc.getElementById('replChannel');
  sel.value = 'worker1';
  sel.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
  await sleep(900); // 等一轮 refresh 的 updateReplFormState
  const stopFirst = doc.getElementById('strategyStopFirst');
  check('另一路预暂停时“先停旧再拉新”单选被禁用', stopFirst.disabled === true);
  check('提示要求使用并行试跑', /并行试跑/.test(doc.getElementById('replChannelHint').textContent),
    doc.getElementById('replChannelHint').textContent);
  check('并行单选仍可用', doc.querySelector('input[name=replStrategy][value=parallel]').disabled === false);

  const w1PidBefore = cardPid(doc, 'worker1');
  const w1FptBefore = cardFpt(doc, 'worker1');
  check('记录 worker1 换新前在用实例', w1PidBefore != null && w1FptBefore != null,
    `pid=${w1PidBefore} fpt=${w1FptBefore}`);

  // ---- 步骤 2：候选首帧前退出演练（页面表单 + 点击发起）------------------
  doc.getElementById('replFpt').value = '4';
  doc.getElementById('replWait').value = '5';
  doc.getElementById('replDrill').value = 'exit_before_first';
  doc.querySelector('input[name=replStrategy][value=parallel]').checked = true;
  doc.getElementById('replStartBtn').click();
  check('点击“发起换新”后按钮在进行中禁用', doc.getElementById('replStartBtn').disabled === true);

  const vFail = await waitFor(() => {
    const v = verdict(doc);
    return v && v.cls.includes('failed') && /首帧前退出/.test(v.text) ? v : null;
  }, 20000);
  check('页面换新结果显示失败：候选首帧前退出', /首帧前退出/.test(vFail.text), vFail.text.slice(0, 160));
  await sleep(1200); // 等收敛与轮询渲染
  check('失败后 worker1 在用 PID 未被改写', cardPid(doc, 'worker1') === w1PidBefore,
    `before=${w1PidBefore} after=${cardPid(doc, 'worker1')}`);
  check('失败后 worker1 实际每拍参数保持原值', cardFpt(doc, 'worker1') === w1FptBefore,
    `before=${w1FptBefore} after=${cardFpt(doc, 'worker1')}`);
  const eventCount = doc.querySelectorAll('#replaceReport .events div').length;
  check('换新事件流已渲染（>=6 条）', eventCount >= 6, `events=${eventCount}`);

  // ---- 步骤 3：正常候选成功换新（每拍 8），页面切换在用实例 --------------
  doc.getElementById('replFpt').value = '8';
  doc.getElementById('replWait').value = '5';
  doc.getElementById('replDrill').value = 'none';
  doc.getElementById('replStartBtn').click();
  const vOk = await waitFor(() => {
    const v = verdict(doc);
    return v && v.cls.includes('success') && /接管/.test(v.text) ? v : null;
  }, 20000);
  check('页面换新结果显示成功并接管', /成功/.test(vOk.text), vOk.text.slice(0, 160));
  await waitFor(() => cardFpt(doc, 'worker1') === 8 && cardPid(doc, 'worker1') !== w1PidBefore, 8000);
  const w1NewPid = cardPid(doc, 'worker1');
  check('成功后页面 worker1 在用 PID 切换为候选', w1NewPid !== w1PidBefore,
    `old=${w1PidBefore} new=${w1NewPid}`);
  check('成功后页面显示实际每拍帧数=8', cardFpt(doc, 'worker1') === 8, `fpt=${cardFpt(doc, 'worker1')}`);

  // ---- 步骤 4：在网页点“模拟进程退出”杀掉新实例，看护按新参数重拉 --------
  check('点击 worker1 卡片“模拟进程退出”按钮', clickCardButton(doc, 'worker1', '模拟进程退出'));
  const respawnPid = await waitFor(() => {
    const p = cardPid(doc, 'worker1');
    const f = cardFpt(doc, 'worker1');
    return p && p !== w1NewPid && f === 8 ? p : null;
  }, 25000);
  check('成功后退出：页面轮询到看护重拉的新 PID 且每拍仍为 8', respawnPid != null,
    `candidate=${w1NewPid} respawn=${respawnPid} fpt=${cardFpt(doc, 'worker1')}`);
  const badge1 = cardBadge(doc, 'worker1');
  check('重拉后 worker1 徽标恢复“运行中”', badge1 === '运行中', badge1);

  // ---- 步骤 5：换新进行中页面控件互斥（超时演练，短上限）-----------------
  doc.getElementById('replFpt').value = '2';
  doc.getElementById('replWait').value = '3';
  doc.getElementById('replDrill').value = 'no_first_frame';
  doc.getElementById('replStartBtn').click();
  await sleep(400);
  check('换新进行中：发起按钮禁用', doc.getElementById('replStartBtn').disabled === true);
  const pauseBtn = [...card(doc, 'worker1').querySelectorAll('button')]
    .find(b => b.textContent.trim() === '暂停');
  check('换新进行中：卡片暂停按钮禁用', pauseBtn && pauseBtn.disabled === true);
  await waitFor(() => {
    const v = verdict(doc);
    return v && v.cls.includes('failed') && /超时|上限/.test(v.text) ? v : null;
  }, 15000);
  check('超时演练在页面呈现失败结果', true);

  // 收尾：恢复 worker2，避免遗留预暂停
  clickCardButton(doc, 'worker2', '恢复');
  await sleep(800);
  check('收尾：worker2 已恢复运行', cardBadge(doc, 'worker2') === '运行中', cardBadge(doc, 'worker2'));

  log.push(`\nPAGE DRIVE SUMMARY: ${log.filter(l => l.startsWith('PASS')).length} passed, ${failures} failed`);
  require('fs').writeFileSync(require('path').join(require('os').tmpdir(), 'page_drive_output.txt'), log.join('\n') + '\n');
  console.log('\n' + log.filter(l => l.startsWith('PAGE DRIVE')).join('\n'));
  dom.window.close();
  process.exit(failures ? 1 : 0);
})().catch(e => { console.error('HARNESS ERROR', e); process.exit(2); });
