import { createRequire } from 'node:module';
import { Downloader } from '../../_leadgen/tcloud-collect/src/downloader.mjs';

const require = createRequire('file:///D:/工作/work Buddy/WorkBuddy空间/2026-10-21-17-11-36/_leadgen/tcloud-collect/package.json');
const { chromium } = require('playwright-core');
const BASE = process.env.WORKBENCH_URL || 'http://127.0.0.1:8765';
const browser = await chromium.launch({ channel: 'msedge', headless: true });
const page = await browser.newPage({ viewport: { width: 1440, height: 900 } });
const errors = [];
const checks = [];
page.on('pageerror', error => errors.push(error.message));

function check(name, pass, detail = '') {
  checks.push({ name, pass, detail });
  if (!pass) throw new Error(`${name}: ${detail}`);
}

try {
  await page.goto(`${BASE}/#collect`, { waitUntil: 'domcontentloaded' });
  await page.waitForFunction(() => document.querySelector('#collectPage')?.classList.contains('show'));
  for (const view of ['overview', 'filter', 'mai', 'lib', 'cset']) {
    await page.click(`.cnav button[data-cv="${view}"]`);
    await page.waitForTimeout(250);
    const state = await page.evaluate(() => ({
      visible: [...document.querySelectorAll('.cview')].filter(x => getComputedStyle(x).display !== 'none').map(x => x.id),
      cards: [...document.querySelectorAll('#cv-overview .mcard')].filter(x => x.getBoundingClientRect().height > 0).length,
      cardsInside: [...document.querySelectorAll('.mcard')].every(x => x.closest('#cv-overview') !== null),
    }));
    check(`navigation-${view}`, state.visible.length === 1 && state.visible[0] === `cv-${view}`
      && state.cards === (view === 'overview' ? 3 : 0) && state.cardsInside, JSON.stringify(state));
  }

  for (const view of ['filter', 'mai', 'lib', 'cset']) {
    await page.goto('about:blank');
    await page.goto(`${BASE}/#collect/${view}`, { waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => document.querySelector('#collectPage')?.classList.contains('show'));
    await page.reload({ waitUntil: 'domcontentloaded' });
    await page.waitForFunction(() => document.querySelector('#collectPage')?.classList.contains('show'));
    const visible = await page.evaluate(() => [...document.querySelectorAll('.cview')]
      .filter(x => getComputedStyle(x).display !== 'none').map(x => x.id));
    check(`refresh-${view}`, visible.length === 1 && visible[0] === `cv-${view}`, visible.join(','));
  }

  await page.click('.cnav button[data-cv="overview"]');
  const progressUi = await page.evaluate(() => {
    eval("cTasks = [{ id: 'mock-small', status: 'running', done: 1, total: 5245, current: 'UI TEST' }]");
    window.cRenderMission();
    const bar = document.querySelector('#msFill').parentElement;
    return {
      pct: document.querySelector('#msPct').textContent,
      active: bar.classList.contains('is-active'),
      minWidth: getComputedStyle(document.querySelector('#msFill')).minWidth,
      aria: bar.getAttribute('aria-valuetext'),
      glass: getComputedStyle(document.querySelector('#cv-overview .mcard')).backdropFilter,
      overviewBg: getComputedStyle(document.querySelector('#cv-overview')).backgroundImage,
      tiny: window.cFormatPct(1 / 20000 * 100),
    };
  });
  check('small-progress-visible', progressUi.pct === '0.02' && progressUi.aria === '0.02%'
    && progressUi.minWidth === '6px' && progressUi.tiny === '<0.01', JSON.stringify(progressUi));
  check('running-progress-flow-and-glass', progressUi.active && progressUi.glass.includes('blur'), JSON.stringify(progressUi));
  check('visible-glass-backdrop', progressUi.overviewBg.includes('radial-gradient'), progressUi.overviewBg);

  const trackAnimation = await page.evaluate(() => getComputedStyle(document.querySelector('#msFill').parentElement, '::before').animationName);
  check('whole-track-fluid-enabled', trackAnimation === 'trackFluid', trackAnimation);
  const trackFlowStart = await page.evaluate(() => getComputedStyle(document.querySelector('#msFill').parentElement, '::before').transform);
  await page.waitForTimeout(180);
  const trackFlowEnd = await page.evaluate(() => getComputedStyle(document.querySelector('#msFill').parentElement, '::before').transform);
  check('whole-track-fluid-moves', trackFlowStart !== trackFlowEnd, `${trackFlowStart} -> ${trackFlowEnd}`);

  const flowStart = await page.evaluate(() => getComputedStyle(document.querySelector('#msFill'), '::before').transform);
  await page.waitForTimeout(180);
  const flowEnd = await page.evaluate(() => getComputedStyle(document.querySelector('#msFill'), '::before').transform);
  check('fluid-animation-moves', flowStart !== flowEnd, `${flowStart} -> ${flowEnd}`);

  const pausedUi = await page.evaluate(() => {
    eval("cTasks = [{ id: 'mock-paused', status: 'paused', done: 20, total: 5245 }]");
    window.cRenderMission();
    const bar = document.querySelector('#msFill').parentElement;
    return { pct: document.querySelector('#msPct').textContent, active: bar.classList.contains('is-active') };
  });
  check('paused-progress-stops-flow', pausedUi.pct === '0.38' && !pausedUi.active, JSON.stringify(pausedUi));

  const independentCards = await page.evaluate(() => {
    window.cRenderFilterCard({ running: true, phase: 'reading', files: 1, total_files: 2 });
    const before = document.querySelector('#flPctNum').textContent;
    eval("dlState = { running: true, phase: 'downloading', total: 100, done: 20, batches: [] }");
    window.cRenderDownload();
    return { before, after: document.querySelector('#flPctNum').textContent };
  });
  check('download-filter-progress-independent', independentCards.before === '23'
    && independentCards.after === '23', JSON.stringify(independentCards));

  await page.emulateMedia({ reducedMotion: 'reduce' });
  const reducedMotion = await page.evaluate(() => {
    eval("cTasks = [{ id: 'mock-motion', status: 'running', done: 20, total: 100 }]");
    window.cRenderMission();
    return {
      fill: getComputedStyle(document.querySelector('#msFill'), '::before').animationName,
      track: getComputedStyle(document.querySelector('#msFill').parentElement, '::before').animationName,
    };
  });
  check('reduced-motion-supported', reducedMotion.fill === 'none' && reducedMotion.track === 'none', JSON.stringify(reducedMotion));
  await page.emulateMedia({ reducedMotion: 'no-preference' });

  const sourceGuard = await page.evaluate(async () => {
    const alerts = [];
    window.alert = message => alerts.push(String(message));
    window.confirm = () => false;
    eval("maiSourceFile = 'C:/data/source.xlsx'; maiSourceName = 'source.xlsx'; cTasks = [{ id: 'wrong', status: 'completed', source: 'D:/other.xlsx', title: 'wrong' }]");
    await window.maiMergeResult();
    const mismatchBlocked = alerts.some(x => x.includes('避免跨源误合并'));
    eval("cTasks = [{ id: 'right', status: 'completed', source: 'c:\\\\data\\\\source.xlsx', title: 'right' }]");
    await window.maiMergeResult();
    return { mismatchBlocked, matchPassed: alerts.length === 1 };
  });
  check('cross-source-merge-guard', sourceGuard.mismatchBlocked && sourceGuard.matchPassed, JSON.stringify(sourceGuard));

  const queue = await page.evaluate(async () => {
    const d = await fetch('/api/send/status').then(r => r.json());
    return { queued: d.counts.queued, failed: d.counts.failed, sending: d.counts.sending };
  });
  check('queue-state-readable', Number.isInteger(queue.queued) && queue.queued >= 0 && queue.failed >= 0, JSON.stringify(queue));
  check('retry-entry-exists', await page.evaluate(() => typeof window.retryOne === 'function'));
  const service = await page.evaluate(async () => {
    const ok = await window.cServiceCheck();
    return { ok, label: document.querySelector('#cSvc')?.textContent, state: document.querySelector('#cState')?.textContent };
  });
  check('tcloud-service-connected', service.ok && service.label === '已连接', JSON.stringify(service));
  const classification = await page.evaluate(async () => {
    const status = await fetch('/api/collect/classify_status').then(r => r.json());
    const scan = await fetch('/api/collect/scan').then(r => r.json());
    return {
      statusError: status.error,
      second: scan.layers.second.files.length,
      third: scan.layers.third.files.length,
      autoHint: document.body.textContent.includes('完成后自动分类进入线索库'),
      retryName: document.querySelector('button[onclick="maiMergeResult()"]').textContent,
    };
  });
  check('auto-classify-ui', classification.autoHint && classification.retryName === '重新分类入库', JSON.stringify(classification));
  check('classified-library-files', classification.second >= 1 && classification.third >= 1, JSON.stringify(classification));
  check('classification-sync-healthy', !classification.statusError, classification.statusError);

  // 采集方案按客户项目隔离：接口只能返回当前项目的方案。
  const schemeScope = await page.evaluate(async () => {
    const d = await fetch('/api/collect/schemes').then(r => r.json());
    return {
      active: eval('OV.project?.id || ""'),
      ids: (d.schemes || []).map(x => x.project_id || ''),
      names: (d.schemes || []).map(x => x.name || ''),
    };
  });
  check('schemes-scoped-to-project',
    schemeScope.ids.length >= 1 && schemeScope.ids.every(id => id === schemeScope.active),
    JSON.stringify(schemeScope));

  const schemeForm = await page.evaluate(async () => {
    window.flEdit(null);
    const defaults = {
      hs: document.querySelector('#fsHsCode')?.value,
      year: document.querySelector('#fsYearPeriod')?.value,
      yearOptions: [...document.querySelectorAll('#fsYearPeriod option')].map(x => x.value),
    };
    const originalFetch = window.fetch;
    const originalLoad = window.dlLoadSchemes;
    const originalOpen = window.dlOpenSchemes;
    let payload = null;
    window.fetch = async (url, opt) => {
      if (String(url) === '/api/collect/schemes' && opt?.method === 'POST') {
        payload = JSON.parse(opt.body);
        return { json: async () => ({ ok: true }) };
      }
      return originalFetch(url, opt);
    };
    window.dlLoadSchemes = async () => {};
    window.dlOpenSchemes = () => {};
    document.querySelector('#fsName').value = 'UI TEST';
    document.querySelector('#fsProduct').value = '医疗器械';
    document.querySelector('#fsHsCode').value = '300510';
    document.querySelector('#fsYearPeriod').value = '二年';
    await window.flSaveScheme(null);
    window.fetch = originalFetch;
    window.dlLoadSchemes = originalLoad;
    window.dlOpenSchemes = originalOpen;
    return { defaults, payload };
  });
  check('scheme-hs-year-default-empty', schemeForm.defaults.hs === '' && schemeForm.defaults.year === ''
    && schemeForm.defaults.yearOptions.join(',') === ',一年,二年,三年', JSON.stringify(schemeForm));
  check('scheme-hs-year-save-payload', schemeForm.payload?.hs_code === '300510'
    && schemeForm.payload?.year_period === '二年', JSON.stringify(schemeForm.payload));

  const fixture = await browser.newPage();
  await fixture.setContent(`<!doctype html><html><body>
    <input id="hs" placeholder="请选择HS编码"><ul id="hsOptions"></ul>
    <div><span>本年度</span><button onclick="pickedYear.textContent='一年'">一年</button>
    <button onclick="pickedYear.textContent='二年'">二年</button>
    <button onclick="pickedYear.textContent='三年'">三年</button></div>
    <output id="pickedYear"></output>
    <script>
      hs.addEventListener('input', () => {
        hsOptions.innerHTML = ['30051090\\n其他', '30051010\\n橡皮膏']
          .map(x => '<li role="option" onclick="hs.value=this.dataset.code" data-code="'+x.slice(0,8)+'">'+x+'</li>').join('');
      });
    </script></body></html>`);
  const downloader = new Downloader({}, { sleep: async () => {} });
  check('hs-real-dom-nearest-option', await downloader._fillHsCode(fixture, '30051011')
    && await fixture.locator('#hs').inputValue() === '30051010');
  check('year-real-dom-direct-select', await downloader._selectYearPeriod(fixture, '二年')
    && await fixture.locator('#pickedYear').textContent() === '二年');
  await fixture.close();

  await page.evaluate(() => window.closeCollect());
  await page.click('.nav button[data-page="setup"]');

  // 设置首页先展示客户项目列表，不直接进入某个项目的表单。
  const setupHomeUi = await page.evaluate(() => {
    window.syncSetup();
    window.showSetupHome();
    const rows = [...document.querySelectorAll('#projectList .project-row')];
    const firstRow = rows[0];
    return {
      homeVisible: getComputedStyle(document.querySelector('#setupHome')).display !== 'none',
      detailHidden: getComputedStyle(document.querySelector('#setupDetail')).display === 'none',
      rows: rows.length,
      firstName: firstRow?.querySelector('.pname')?.textContent.trim() || '',
      firstMeta: firstRow?.querySelector('.pmeta')?.textContent.replace(/\s+/g, ' ').trim() || '',
      names: rows.map(r => r.querySelector('.pname')?.textContent.trim() || ''),
      hasEnterButton: !!firstRow?.querySelector('.pact button'),
      hasDeleteButton: !!firstRow?.querySelector('.pact button[style*="fail"]'),
      activeId: eval("OV?.project?.id || ''"),
      activeName: eval("OV?.project?.name || ''"),
    };
  });
  check('setup-shows-project-list', setupHomeUi.homeVisible && setupHomeUi.detailHidden
    && setupHomeUi.rows >= 1 && setupHomeUi.hasEnterButton && setupHomeUi.hasDeleteButton
    && setupHomeUi.names.some(n => n.includes(setupHomeUi.activeName)), JSON.stringify(setupHomeUi));
  check('project-row-shows-key-info', setupHomeUi.firstMeta.includes('条线索')
    && setupHomeUi.firstMeta.includes('条待发'), JSON.stringify(setupHomeUi));

  // 点进某个项目才显示项目详情。
  const detailUi = await page.evaluate(async (id) => {
    await window.openProjectSetup(id);
    return {
      detailVisible: getComputedStyle(document.querySelector('#setupDetail')).display !== 'none',
      homeHidden: getComputedStyle(document.querySelector('#setupHome')).display === 'none',
      title: document.querySelector('#setupDetailName').textContent.trim(),
      formName: document.querySelector('#prName').value.trim(),
    };
  }, setupHomeUi.activeId);
  check('project-opens-settings-detail', detailUi.detailVisible && detailUi.homeHidden
    && detailUi.title === detailUi.formName && !!detailUi.formName, JSON.stringify(detailUi));

  const projectUi = await page.evaluate(() => {
    window.syncSetup();
    const options = [...document.querySelectorAll('#projectSwitch option')].map(x => ({value: x.value, text: x.textContent}));
    return {
      options,
      selected: document.querySelector('#projectSwitch').value,
      formId: document.querySelector('#prId').value,
      formName: document.querySelector('#prName').value,
      account: document.querySelector('#prAccount').value,
      allowUnbound: !!document.querySelector('#prAccount option[value=""]'),
      nameVisible: getComputedStyle(document.querySelector('#prName')).display !== 'none',
      active: eval("OV?.project?.id || ''"),
      preview: eval("OV?.preview === true"),
      sendLocked: document.querySelector('#mainBtn').disabled
        && document.querySelector('#mainBtn').textContent.includes('预览版'),
    };
  });
  check('preview-real-send-disabled', !projectUi.preview || projectUi.sendLocked,
    JSON.stringify(projectUi));
  check('project-switcher-visible', projectUi.options.length >= 1
    && projectUi.selected === projectUi.active && projectUi.options[0].text.length > 0,
  JSON.stringify(projectUi));
  check('project-form-scoped', projectUi.formId === projectUi.active
    && projectUi.formName === projectUi.options.find(x => x.value === projectUi.active)?.text
    && projectUi.nameVisible
    && (!!projectUi.account || projectUi.allowUnbound), JSON.stringify(projectUi));

  // 客户项目是顶层：新建项目时不能借用别的项目邮箱，先保存再配邮箱。
  const newProjectUi = await page.evaluate(() => {
    window.newCustomerProject();
    const result = {
      disabled: document.querySelector('#prAccount').disabled,
      options: [...document.querySelectorAll('#prAccount option')].map(o => o.value),
      hint: document.querySelector('#prAccountHint').textContent,
    };
    window.fillProjectForm(eval('OV.project'));
    window.renderProjectPanel();
    return result;
  });
  check('new-project-locks-mailbox-until-saved', newProjectUi.disabled
    && newProjectUi.options.length === 1 && newProjectUi.options[0] === ''
    && newProjectUi.hint.includes('先保存项目'), JSON.stringify(newProjectUi));

  // 新建项目时邮箱区必须为空：不能显示上一个项目的邮箱，也不能点添加。
  const newProjectMail = await page.evaluate(() => {
    window.newCustomerProject();
    window.syncSetup();
    const result = {
      cards: document.querySelectorAll('#mailAccountList .mail-account').length,
      emptyVisible: getComputedStyle(document.querySelector('#mailAccountEmpty')).display !== 'none',
      emptyText: document.querySelector('#mailAccountEmpty').textContent.trim(),
      addDisabled: document.querySelector('#mailAddBtn').disabled,
      editorHidden: getComputedStyle(document.querySelector('#mailAccountEditor')).display === 'none',
    };
    window.fillProjectForm(eval('OV.project'));
    window.renderProjectPanel();
    return result;
  });
  check('new-project-has-no-borrowed-mailbox', newProjectMail.cards === 0
    && newProjectMail.emptyVisible && newProjectMail.emptyText.includes('保存后')
    && newProjectMail.addDisabled && newProjectMail.editorHidden,
  JSON.stringify(newProjectMail));

  const accountScope = await page.evaluate(() => {
    window.syncSetup();
    const projectName = document.querySelector('#mailAccountProjectName').textContent;
    window.newMailAccount();
    const before = {
      id: document.querySelector('#maId').value,
      title: document.querySelector('#mailAccountTitle').textContent,
      scope: document.querySelector('#mailAccountScope').textContent,
    };
    window.syncSetup();  // 模拟定时刷新：新增模式不能被回填成编辑
    const after = {
      id: document.querySelector('#maId').value,
      title: document.querySelector('#mailAccountTitle').textContent,
    };
    window.hideMailAccountEditor();
    return { projectName, activeProject: eval('(OV.project||{}).name||""'), before, after };
  });
  check('mail-accounts-scoped-to-project',
    accountScope.projectName === accountScope.activeProject, JSON.stringify(accountScope));
  check('add-account-survives-timer-refresh',
    accountScope.before.id === '' && accountScope.after.id === ''
    && accountScope.after.title.includes('添加'), JSON.stringify(accountScope));

  const accountUi = await page.evaluate(async () => {
    const state = await fetch('/api/accounts').then(r => r.json());
    const rendered = JSON.stringify(state);
    window.syncSetup();
    const initial = {
      page: document.querySelector('#page-setup')?.classList.contains('on'),
      cards: document.querySelectorAll('#mailAccountList .mail-account').length,
      stateCount: (state.accounts || []).length,
      activeChip: [...document.querySelectorAll('#mailAccountList .chip')].some(x => x.textContent === '当前使用'),
      names: [...document.querySelectorAll('#mailAccountList .aname')].map(x => x.textContent),
      hasProviderSelect: [...document.querySelectorAll('#maProvider option')].map(x => x.value).join(','),
    };
    window.newMailAccount();
    const select = document.querySelector('#maProvider');
    const selectStyle = {
      background: getComputedStyle(select).backgroundColor,
      color: getComputedStyle(select).color,
      scheme: getComputedStyle(select).colorScheme,
      optionBackground: getComputedStyle(select.querySelector('option')).backgroundColor,
      optionColor: getComputedStyle(select.querySelector('option')).color,
    };
    select.value = 'aliyun';
    window.onMailProviderChange();
    const ali = {
      host: document.querySelector('#maSmtpHost').value,
      port: document.querySelector('#maSmtpPort').value,
      smtpVisible: getComputedStyle(document.querySelector('#maSmtpFields')).display !== 'none',
      gmailHidden: getComputedStyle(document.querySelector('#maGmailFields')).display === 'none',
      label: document.querySelector('#maPasswordLabel').textContent,
    };
    select.value = 'tencent';
    window.onMailProviderChange();
    const tencent = {
      host: document.querySelector('#maSmtpHost').value,
      port: document.querySelector('#maSmtpPort').value,
    };
    window.syncSetup();
    return { initial, ali, tencent, selectStyle, leaksSecret: /refresh_token|client_secret|app_password/.test(rendered) };
  });
  // 项目可能尚未绑定邮箱：此时列表应为空，而不是渲染出别的项目的账户。
  check('account-settings-visible', accountUi.initial.page
    && accountUi.initial.cards === accountUi.initial.stateCount
    && (accountUi.initial.stateCount === 0 || accountUi.initial.activeChip),
  JSON.stringify(accountUi.initial));
  check('account-provider-options', accountUi.initial.hasProviderSelect === 'gmail,aliyun,tencent',
    accountUi.initial.hasProviderSelect);
  check('account-aliyun-preset', accountUi.ali.host === 'smtp.qiye.aliyun.com' && accountUi.ali.port === '465'
    && accountUi.ali.smtpVisible && accountUi.ali.gmailHidden && accountUi.ali.label.includes('阿里'),
  JSON.stringify(accountUi.ali));
  check('account-tencent-preset', accountUi.tencent.host === 'smtp.exmail.qq.com'
    && accountUi.tencent.port === '465', JSON.stringify(accountUi.tencent));
  check('account-select-dark-readable', accountUi.selectStyle.scheme === 'dark'
    && accountUi.selectStyle.background === 'rgb(12, 20, 34)'
    && accountUi.selectStyle.optionBackground === 'rgb(12, 20, 34)'
    && accountUi.selectStyle.optionColor === 'rgb(242, 247, 255)',
  JSON.stringify(accountUi.selectStyle));
  check('account-api-no-secrets', !accountUi.leaksSecret, JSON.stringify(accountUi.initial));
  const backUi = await page.evaluate(() => {
    window.showSetupHome();
    return {
      home: getComputedStyle(document.querySelector('#setupHome')).display !== 'none',
      detail: getComputedStyle(document.querySelector('#setupDetail')).display === 'none',
    };
  });
  check('setup-back-to-list', backUi.home && backUi.detail, JSON.stringify(backUi));

  // 系统设置里的 AI 接入：字段齐全、保存后 API Key 不回显。
  const aiUi = await page.evaluate(async () => {
    const exists = {
      block: !!document.querySelector('.ai-block'),
      keyType: document.querySelector('#aiApiKey')?.type,
      enabledType: document.querySelector('#aiEnabled')?.type,
      projectToggle: !!document.querySelector('#prAiEnabled'),
      projectAvoid: !!document.querySelector('#prAiAvoid'),
    };
    const orig = window.fetch;
    window.fetch = async (url, opt) => {
      if (String(url) === '/api/ai/config') {
        return { ok: true, json: async () => ({ ok: true, enabled: true, key_set: true,
          base_url: 'https://api.deepseek.com', model: 'deepseek-flash',
          timeout_seconds: 45 }) };
      }
      return orig(url, opt);
    };
    document.querySelector('#aiEnabled').checked = true;
    document.querySelector('#aiApiKey').value = 'sk-ui-test';
    await window.saveAiConfig();
    window.fetch = orig;
    return {
      exists,
      keyCleared: document.querySelector('#aiApiKey').value === '',
      tip: document.querySelector('#aiKeyTip').textContent,
      msg: document.querySelector('#aiMsg').textContent,
    };
  });
  check('ai-settings-panel', aiUi.exists.block && aiUi.exists.keyType === 'password'
    && aiUi.exists.enabledType === 'checkbox' && aiUi.exists.projectToggle
    && aiUi.exists.projectAvoid, JSON.stringify(aiUi.exists));
  check('ai-save-masks-key', aiUi.keyCleared && aiUi.tip.includes('已设置')
    && aiUi.msg.includes('已保存'), JSON.stringify(aiUi));

  // 批次详情：居中弹窗（不是右侧抽屉），左侧列表 + 右侧单封详情。
  await page.click('.nav button[data-page="result"]');
  await page.waitForTimeout(400);
  const batchUi = await page.evaluate(async () => {
    const list = await fetch('/api/batches').then(r => r.json());
    const first = (list.batches || [])[0];
    if (!first) return { empty: true };
    await window.openBatch(first.id);
    await new Promise(r => setTimeout(r, 500));
    const modal = document.querySelector('#batchModal');
    const style = getComputedStyle(modal);
    const result = {
      empty: false,
      open: modal.classList.contains('on'),
      centered: style.position === 'fixed' && style.transform !== 'none',
      rows: document.querySelectorAll('#bmRows .bm-row').length,
      metrics: document.querySelectorAll('#bmMetrics .bm-metric').length,
      hasDetail: document.querySelector('#bmDetail').textContent.trim().length > 0,
      drawerClosed: !document.querySelector('#drawer').classList.contains('on'),
      hasSnapshot: eval('(bmState.leads||[]).filter(x=>x.has_snapshot).length') >= 0,
    };
    window.closeBatchModal();
    result.modalClosed = !modal.classList.contains('on');
    return result;
  });
  check('batch-detail-modal', !batchUi.empty && batchUi.open && batchUi.centered
    && batchUi.rows >= 1 && batchUi.metrics === 5 && batchUi.hasDetail
    && batchUi.drawerClosed && batchUi.modalClosed, JSON.stringify(batchUi));

  // 快照详情渲染：主题、正文、发件人、未追踪状态都要出现。
  const mailDetail = await page.evaluate(() => {
    const html = window.batchMailDetail(
      {id: 'L1', company: 'ACME', email: 'a@example.com', status: 'sent', sent_at: '2026-11-05 10:00'},
      {subject: 'Hello there', body: 'Body text here', sender_name: 'Yao',
       sender_email: 's@example.com', account_label: '健力自行车',
       message_id: '<m1@example.com>', template_name: '模板A'});
    return {
      subject: html.includes('Hello there'),
      body: html.includes('Body text here'),
      account: html.includes('健力自行车'),
      untracked: html.includes('未追踪'),
    };
  });
  check('batch-mail-detail-renders-snapshot', mailDetail.subject && mailDetail.body
    && mailDetail.account && mailDetail.untracked, JSON.stringify(mailDetail));

  // Esc 必须能关闭批次弹窗，遮罩随之失效。
  await page.click('.nav button[data-page="result"]');
  await page.waitForTimeout(600);
  await page.evaluate(() => {
    const el = document.querySelector('#page-result [onclick*="openBatch"]');
    if (el) el.click();
  });
  await page.waitForTimeout(800);
  const escTest = await page.evaluate(async () => {
    const open = document.querySelector('#batchModal').classList.contains('on');
    document.dispatchEvent(new KeyboardEvent('keydown', {key: 'Escape', bubbles: true}));
    await new Promise(r => setTimeout(r, 200));
    return {
      open,
      closedAfterEsc: !document.querySelector('#batchModal').classList.contains('on'),
      maskOff: !document.querySelector('#bmask').classList.contains('on'),
    };
  });
  check('batch-modal-esc-closes', escTest.open && escTest.closedAfterEsc && escTest.maskOff,
    JSON.stringify(escTest));

  // 邮件内容页：只做写作约束配置，无手动生成入口。
  await page.click('.nav button[data-page="mail"]');
  await page.waitForTimeout(700);
  const rulesUi = await page.evaluate(async () => {
    const state = await window.fetch('/api/writing-rules').then(r => r.json());
    const structures = await window.fetch('/api/structures').then(r => r.json());
    return {
      hasRules: !!document.querySelector('#grRules') && !!document.querySelector('#grAvoid'),
      structureRetired: !document.querySelector('#grStructure') && !document.querySelector('#prStructure'),
      hasProject: !!document.querySelector('#prRules') && !!document.querySelector('#prRuleMode'),
      noGenerate: typeof window.previewAiMail !== 'function'
        && !document.querySelector('#aiPreviewLead'),
      globalFilled: !!state.global.rules,
      effectiveMode: state.effective.mode,
      fallback: !!document.querySelector('.tpl-fallback'),
      scopeName: document.querySelector('#prScopeName')?.textContent || '',
      structureItems: (structures.items || []).length,
      structureActive: structures.active_name || '',
      structurePanel: !!document.querySelector('#structureList'),
    };
  });
  check('mail-page-writing-rules-only', rulesUi.hasRules && rulesUi.structureRetired
    && rulesUi.hasProject && rulesUi.noGenerate && rulesUi.globalFilled && rulesUi.fallback
    && rulesUi.scopeName && rulesUi.scopeName !== '未选择项目', JSON.stringify(rulesUi));
  check('structure-library-ready', rulesUi.structurePanel && rulesUi.structureItems >= 5
    && !!rulesUi.structureActive, JSON.stringify({
      items: rulesUi.structureItems, active: rulesUi.structureActive,
      panel: rulesUi.structurePanel,
    }));

  check('no-javascript-errors', errors.length === 0, errors.join('; '));
  console.log(JSON.stringify({ passed: checks.length, failed: 0, checks, errors }, null, 2));
} catch (error) {
  console.error(JSON.stringify({ passed: checks.filter(x => x.pass).length, failed: 1, checks, errors, error: error.message }, null, 2));
  process.exitCode = 1;
} finally {
  await browser.close();
}
