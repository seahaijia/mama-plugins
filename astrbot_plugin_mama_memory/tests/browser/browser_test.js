/* v0.3.2 真实浏览器验收：AstrBot 4.29.3 插件管理页面（隔离实例 :6195）
 * 覆盖：TXT 上传（UTF-8/BOM/GB18030/空/非TXT/超大）、预览、取消、
 *       页内确认弹窗（整篇设为已知 / 整篇收回）、取消不产生授权、
 *       控制台不得再出现 confirm()/alert()/prompt() sandbox 报错。
 */
const { chromium } = require('playwright-core');
const fs = require('fs');
const path = require('path');

const BASE = process.env.SZW_BROWSER_BASE || 'http://127.0.0.1:6195';
const PLUGIN = 'astrbot_plugin_mama_memory';
const FIX = path.join(__dirname, 'fixtures');
const SHOTS = path.join(__dirname, 'shots');
fs.mkdirSync(SHOTS, { recursive: true });

const results = [];
let PAGE = null;
function check(name, ok, detail = '') {
  results.push({ name, ok: Boolean(ok), detail });
  console.log(`${ok ? 'PASS' : 'FAIL'} | ${name}${detail ? ' | ' + detail : ''}`);
  if (!ok) process.exitCode = 1;
}

async function modalVisible(frame) {
  return frame.locator('#szw-dialog').evaluate((el) => el && !el.classList.contains('hidden')).catch(() => false);
}
async function modalTitle(frame) {
  await frame.locator('#szw-dialog:not(.hidden)').waitFor({ state: 'visible', timeout: 5000 });
  return (await frame.locator('#szw-dialog-title').innerText()).trim();
}
async function modalBody(frame) {
  return (await frame.locator('#szw-dialog-body').innerText()).trim();
}
async function modalClick(frame, which) {
  await frame.locator(which === 'ok' ? '#szw-dialog-ok' : '#szw-dialog-cancel').click();
  await frame.locator('#szw-dialog.hidden').waitFor({ state: 'attached', timeout: 5000 });
}

async function api(frame, method, route, payload) {
  const real = PAGE.frames()
    .find((f) => f !== PAGE.mainFrame() && f.url().includes('astrbot_plugin_mama_memory'));
  if (!real) throw new Error('plugin iframe not found: ' + PAGE.frames().map((f) => f.url()).join(' | '));
  return real.evaluate(
    async ({ method, route, payload }) => {
      const b = window.AstrBotPluginView || window.AstrBotPluginPage;
      if (!b) throw new Error('bridge missing');
      await b.ready();
      return method === 'GET'
        ? await b.apiGet('page/' + route, payload || {})
        : await b.apiPost('page/' + route, payload || {});
    },
    { method, route, payload }
  );
}

async function docInfo(frame, title) {
  const data = await api(frame, 'GET', 'settings/index');
  return (data.documents || []).find((d) => d.title === title) || null;
}

function breakdownText(info) {
  const b = (info && info.chunk_breakdown) || {};
  return `known=${b.known || 0},gated=${b.gated || 0},cues=${b.cues || 0},inherit=${b.inherit || 0}`;
}

(async () => {
  const browser = await chromium.launch({ channel: 'msedge', headless: true });
  const page = await browser.newPage({ viewport: { width: 1500, height: 1100 } });
  PAGE = page;
  const consoleLines = [];
  page.on('console', (m) => consoleLines.push(`[${m.type()}] ${m.text()}`));
  page.on('pageerror', (e) => consoleLines.push(`[pageerror] ${e.message}`));

  // ---------- 登录 ----------
  await page.goto(BASE + '/', { waitUntil: 'networkidle' });
  await page.locator('input[name="username"]').fill('dafeiyu');
  await page.locator('input[name="password"]').fill(process.env.SZW_DASHBOARD_PASSWORD || 'SzwTest#2026');
  await page.locator('button', { hasText: '登录' }).first().click();
  await page.waitForTimeout(2500);
  check('登录 AstrBot 管理面板', !page.url().includes('/auth/login'), page.url());

  // 关闭首次使用欢迎弹窗（AstrBot 自身遮罩，会拦截 iframe 点击）
  const closeFirstRun = page.locator('.v-overlay-container button', { hasText: '关闭' }).first();
  if (await closeFirstRun.count()) {
    await closeFirstRun.click({ force: true });
    await page.waitForTimeout(800);
  }
  await page.keyboard.press('Escape');
  await page.waitForTimeout(500);

  // ---------- 打开插件页面 ----------
  await page.goto(`${BASE}/#/plugin-view/${PLUGIN}/memory`, { waitUntil: 'networkidle' });
  const frame = page.frameLocator('iframe');
  await frame.locator('#page-title').waitFor({ state: 'visible', timeout: 20000 });
  check('真实插件管理页面加载（iframe 内）', (await frame.locator('#page-title').innerText()).includes('总览'));
  await page.screenshot({ path: path.join(SHOTS, '01_plugin_page.png') });

  // 记录 iframe sandbox 属性，证明未通过放宽权限解决
  const sandbox = await page.locator('iframe').first().getAttribute('sandbox');
  check('iframe 仍为受限 sandbox（未添加 allow-modals）', !!sandbox && !sandbox.includes('allow-modals'), String(sandbox));

  // ---------- 人格设定 / 导入 ----------
  await frame.locator('.nav-item[data-page="persona"]').click();
  await frame.locator('#btn-new-doc').click();
  await frame.locator('#import-box').waitFor({ state: 'visible' });

  const upload = async (file) => {
    await frame.locator('#import-file').setInputFiles(path.join(FIX, file));
    await page.waitForTimeout(600);
  };

  // 非 TXT 拒绝
  await upload('not_txt.md');
  let title = await modalTitle(frame);
  check('非 TXT 文件被拒绝（页内提示弹窗）', title.includes('文件类型不支持'), title);
  await modalClick(frame, 'ok');
  check('非 TXT 后无预览/无导入', !(await frame.locator('#import-file-preview').isVisible()));

  // 空文件
  await upload('empty.txt');
  title = await modalTitle(frame);
  check('空文件明确提示', title.includes('空文件'), title);
  await modalClick(frame, 'ok');

  // 超大文件
  await upload('large.txt');
  title = await modalTitle(frame);
  check('超大文件明确提示且不卡死', title.includes('文件过大'), title);
  await modalClick(frame, 'ok');

  // UTF-8 BOM 预览
  await upload('utf8_bom.txt');
  await frame.locator('#import-file-preview').waitFor({ state: 'visible' });
  const previewText = await frame.locator('#import-file-preview').innerText();
  check('BOM 文件显示文件名', previewText.includes('utf8_bom.txt'), '');
  check('BOM 文件显示字符数量（127）', previewText.includes('127 字符'), '');
  check('BOM 文件显示完整内容预览', previewText.includes('幼儿园汇演') && previewText.includes('小米粥'), '');
  check('BOM 被识别并剥离', previewText.includes('UTF-8 BOM'), '');
  await page.screenshot({ path: path.join(SHOTS, '02_txt_preview.png') });

  // 取消上传预览：不得产生任何数据变更
  const titlesBefore = (await api(frame, 'GET', 'settings/index')).documents.map((d) => d.title).sort();
  await frame.locator('#btn-import-file-cancel').click();
  await frame.locator('#import-file-preview.hidden').waitFor({ state: 'attached' });
  const titlesAfterCancel = (await api(frame, 'GET', 'settings/index')).documents.map((d) => d.title).sort();
  check('取消上传不产生任何文档变更', JSON.stringify(titlesBefore) === JSON.stringify(titlesAfterCancel), '');

  // 重新上传 -> 确认弹窗 -> 取消
  await upload('utf8_bom.txt');
  await frame.locator('#btn-import-file-confirm').click();
  title = await modalTitle(frame);
  check('导入前出现页内确认弹窗', title.includes('确认导入 TXT'), title);
  await page.screenshot({ path: path.join(SHOTS, '03_import_confirm.png') });
  await modalClick(frame, 'cancel');
  const titlesAfterImportCancel = (await api(frame, 'GET', 'settings/index')).documents.map((d) => d.title).sort();
  check('确认弹窗取消 → 不导入', JSON.stringify(titlesBefore) === JSON.stringify(titlesAfterImportCancel), '');

  // 再次上传 -> 确认导入
  await upload('utf8_bom.txt');
  await frame.locator('#btn-import-file-confirm').click();
  await modalTitle(frame);
  await modalClick(frame, 'ok');
  await frame.locator('#doc-title').waitFor({ state: 'visible' });
  await page.waitForTimeout(2500);
  const importedTitle = (await frame.locator('#doc-title').inputValue()).trim();
  check('确认后创建新档案', importedTitle.length > 0, importedTitle);

  const info = await docInfo(frame, importedTitle);
  check('导入档案已建立索引片段', !!info && info.chunk_count >= 3, info ? String(info.chunk_count) : 'null');

  // 原文逐字校验（BOM 剥离、CRLF 保留）
  const expected = fs.readFileSync(path.join(FIX, 'utf8_bom.txt'), 'utf8').replace(/^\uFEFF/, '');
  const stored = await api(frame, 'GET', 'persona/get', { id: info.id });
  check('上传原文逐字一致（含 CRLF）', stored.content === expected, `len ${stored.content.length}/${expected.length}`);

  // GB18030
  await frame.locator('#btn-new-doc').click();
  await upload('gb18030.txt');
  await frame.locator('#import-file-preview').waitFor({ state: 'visible' });
  const gbPreview = await frame.locator('#import-file-preview').innerText();
  check('GB18030 识别与内容正确', gbPreview.includes('GB18030') && gbPreview.includes('幼儿园汇演'), '');
  await frame.locator('#btn-import-file-cancel').click();

  // ---------- 整篇设为已知 / 整篇收回 ----------
  await frame.locator('#btn-doc-grant').waitFor({ state: 'visible', timeout: 15000 });
  let current = await docInfo(frame, importedTitle);
  const before = breakdownText(current);
  const n = current.chunk_count;

  await frame.locator('#btn-doc-grant').click();
  title = await modalTitle(frame);
  check('「整篇设为已知」使用页内弹窗', title.includes('整篇设为已知'), title);
  await page.screenshot({ path: path.join(SHOTS, '04_grant_modal.png') });
  await modalClick(frame, 'cancel');
  await page.waitForTimeout(800);
  current = await docInfo(frame, importedTitle);
  check('取消「整篇设为已知」不改变片段状态', breakdownText(current) === before, breakdownText(current));

  await frame.locator('#btn-doc-grant').click();
  await modalTitle(frame);
  await modalClick(frame, 'ok');
  await page.waitForTimeout(2000);
  current = await docInfo(frame, importedTitle);
  check('确认「整篇设为已知」全部片段 known', current.chunk_breakdown.known === n, breakdownText(current));
  await page.screenshot({ path: path.join(SHOTS, '05_granted.png') });

  await frame.locator('#btn-doc-revoke').click();
  title = await modalTitle(frame);
  check('「整篇收回」使用页内弹窗', title.includes('整篇收回'), title);
  await modalClick(frame, 'cancel');
  await page.waitForTimeout(800);
  current = await docInfo(frame, importedTitle);
  check('取消「整篇收回」不改变片段状态', current.chunk_breakdown.known === n, breakdownText(current));

  await frame.locator('#btn-doc-revoke').click();
  await modalTitle(frame);
  await modalClick(frame, 'ok');
  await page.waitForTimeout(2000);
  current = await docInfo(frame, importedTitle);
  check('确认「整篇收回」全部片段 gated', current.chunk_breakdown.gated === n, breakdownText(current));
  await page.screenshot({ path: path.join(SHOTS, '06_revoked.png') });

  // ---------- 控制台断言 ----------
  const bad = consoleLines.filter((l) => /Ignored call to '(confirm|alert|prompt)\(\)'|sandboxed, and the 'allow-modals'/.test(l));
  check('控制台无 confirm()/alert()/prompt() sandbox 报错', bad.length === 0, bad.join(' || '));

  const pageErrors = consoleLines.filter((l) => l.startsWith('[pageerror]'));
  check('无未捕获页面异常', pageErrors.length === 0, pageErrors.join(' || '));

  fs.writeFileSync(path.join(__dirname, 'browser_results.json'), JSON.stringify({
    results,
    console: consoleLines,
    importedTitle,
    chunkCount: n,
    chunkUid: current ? undefined : undefined,
  }, null, 2), 'utf8');

  const failed = results.filter((r) => !r.ok);
  console.log(`\nSUMMARY: ${results.length - failed.length}/${results.length} passed`);
  await browser.close();
  process.exit(failed.length ? 1 : 0);
})().catch(async (err) => {
  console.error('BROWSER TEST ERROR:', err);
  process.exit(2);
});
