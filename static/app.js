const $ = id => document.getElementById(id);
const state = {
  busy: false, last: null, trace: null, tracePath: null,
  report: null, reportPath: null, cases: [], filter: 'all',
  selectedCaseId: null, selectedAssertionKey: null, agentGateConfigured: false,
};
const categories = { current: 'reports', baseline: 'baselines', traces: 'traces', config: 'configs', cases: 'cases' };
const defaultRoles = { current: 'report', baseline: 'baseline', traces: 'trace', config: 'config', cases: 'cases' };
const esc = value => String(value ?? '').replace(/[&<>"']/g, ch => ({ '&':'&amp;', '<':'&lt;', '>':'&gt;', '"':'&quot;', "'":'&#39;' }[ch]));
const pretty = value => typeof value === 'string' ? value : (JSON.stringify(value, null, 2) ?? String(value));
function summary(value, limit = 155) {
  const text = pretty(value).replace(/((?:password|secret|token|api[_-]?key|authorization)\s*[=:]\s*)([^\s,;&]+)/ig, '$1[已遮蔽]');
  return text.length > limit ? `${text.slice(0, limit)}…` : text;
}
async function api(url, options) {
  const response = await fetch(url, options);
  const data = await response.json();
  if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
  return data;
}
async function fill(id, category) {
  const select = $(id);
  const { files } = await api(`/api/files?category=${category}`);
  select.replaceChildren(new Option('请选择…', ''));
  for (const file of files) select.add(new Option(file, file));
}
async function refill(id, preferred) {
  const old = $(id).value;
  await fill(id, categories[id]);
  if (preferred && Array.from($(id).options).some(item => item.value === preferred)) $(id).value = preferred;
  else if (old && Array.from($(id).options).some(item => item.value === old)) $(id).value = old;
  else selectFirst(id);
}
function selectFirst(id, preferred) {
  const select = $(id);
  if (preferred && Array.from(select.options).some(item => item.value === preferred)) select.value = preferred;
  else if (select.options.length > 1) select.selectedIndex = 1;
}
async function init() {
  const workspace = await api('/api/workspace');
  state.agentGateConfigured = Boolean(workspace.agent_gate_configured);
  $('workspace').textContent = workspace.workspace || `命令行文件直传 · 隔离输出 ${workspace.runs_dir}`;
  await Promise.all(Object.entries(categories).map(([id, category]) => fill(id, category)));
  for (const id of Object.keys(categories)) $(id).addEventListener('change', selectionChanged);
  document.querySelectorAll('.filter-tab').forEach(button => button.addEventListener('click', () => setFilter(button.dataset.filter)));
  $('audit').onclick = () => run('audit');
  $('diff').onclick = () => run('diff');
  $('retry').onclick = () => state.last && run(state.last.kind, state.last);
  $('import-button').onclick = () => $('import-files').click();
  $('import-files').addEventListener('change', async event => {
    await importFiles(event.target.files);
    event.target.value = '';
  });
  bindDropImport();
  $('audit').disabled = !state.agentGateConfigured;
  $('diff').disabled = !state.agentGateConfigured;
  $('browse-only').hidden = state.agentGateConfigured;

  for (const id of Object.keys(categories)) selectFirst(id, workspace.defaults?.[defaultRoles[id]]);
  if ($('traces').value) await loadTrace($('traces').value);
  if ($('current').value) await loadReport($('current').value);
  else {
    updateStats();
    $('detail-empty').hidden = false;
    $('detail-content').hidden = true;
  }
}
function bindDropImport() {
  let dragDepth = 0;
  const overlay = $('drop-overlay');
  const hasFiles = event => Array.from(event.dataTransfer?.types || []).includes('Files');
  document.addEventListener('dragenter', event => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dragDepth += 1;
    overlay.hidden = false;
  });
  document.addEventListener('dragover', event => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
  });
  document.addEventListener('dragleave', event => {
    if (!hasFiles(event)) return;
    dragDepth = Math.max(0, dragDepth - 1);
    if (!dragDepth) overlay.hidden = true;
  });
  document.addEventListener('drop', async event => {
    if (!hasFiles(event)) return;
    event.preventDefault();
    dragDepth = 0;
    overlay.hidden = true;
    await importFiles(event.dataTransfer.files);
  });
}
async function importFiles(fileList) {
  const files = Array.from(fileList || []);
  if (!files.length) return;
  $('import-status').classList.remove('error-text');
  $('import-status').textContent = `正在导入 ${files.length} 个文件…`;
  try {
    const payload = [];
    for (const file of files) {
      if (file.size > 20 * 1024 * 1024) throw new Error(`${file.name}: 单文件不能超过 20 MiB`);
      payload.push({ name: file.name, content: await file.text() });
    }
    const result = await api('/api/import', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ files: payload }),
    });
    await Promise.all(Object.keys(categories).map(id => refill(id)));
    const reportFiles = result.files.filter(item => item.categories.includes('reports'));
    const baselineFiles = result.files.filter(item => item.categories.includes('baselines'));
    const traceFile = result.files.find(item => item.categories.includes('traces'));
    const configFile = result.files.find(item => item.categories.includes('configs'));
    const casesFile = result.files.find(item => item.categories.includes('cases'));
    if (reportFiles.length) $('current').value = reportFiles[0].path;
    if (baselineFiles.length > 1) $('baseline').value = baselineFiles[1].path;
    else if (baselineFiles.length === 1 && !$('baseline').value) $('baseline').value = baselineFiles[0].path;
    if (traceFile) $('traces').value = traceFile.path;
    if (configFile) $('config').value = configFile.path;
    if (casesFile) $('cases').value = casesFile.path;
    if (traceFile) await loadTrace(traceFile.path);
    if (reportFiles.length) await loadReport(reportFiles[0].path);
    else if (state.report) render(state.report, state.reportPath);
    const labels = result.files.map(item => `${item.name} (${item.role})`).join(' · ');
    $('import-status').textContent = `已导入 ${result.files.length} 个文件：${labels}`;
  } catch (error) {
    $('import-status').classList.add('error-text');
    $('import-status').textContent = error.message;
  }
}
async function selectionChanged(event) {
  try {
    const id = event.target.id;
    if (id === 'traces') {
      if (event.target.value) await loadTrace(event.target.value);
      else { state.trace = null; state.tracePath = null; }
      if (state.report) render(state.report, state.reportPath);
      else renderTrace(null, null);
      return;
    }
    if (id === 'current') {
      if (event.target.value) await loadReport(event.target.value);
      else clearReport();
      return;
    }
    if (id === 'baseline' && state.report) render(state.report, state.reportPath);
  } catch (error) {
    showError(error.message);
  }
}
async function loadTrace(path) {
  const result = await api(`/api/read?path=${encodeURIComponent(path)}`);
  state.trace = result.data;
  state.tracePath = path;
}
async function loadReport(path) {
  const result = await api(`/api/read?path=${encodeURIComponent(path)}`);
  state.report = result.data;
  state.reportPath = path;
  state.filter = 'all';
  document.querySelectorAll('.filter-tab').forEach(button => button.classList.toggle('active', button.dataset.filter === 'all'));
  state.selectedCaseId = null;
  state.selectedAssertionKey = null;
  render(result.data, path);
}
function clearReport() {
  state.report = null;
  state.reportPath = null;
  state.cases = [];
  state.selectedCaseId = null;
  state.selectedAssertionKey = null;
  $('detail-empty').hidden = false;
  $('detail-content').hidden = true;
  $('case-list').innerHTML = '<div class="no-trace">请选择一份报告。</div>';
  $('case-count').textContent = '0 条';
  updateStats();
}
function showError(message) {
  $('error-text').textContent = message;
  $('error').hidden = false;
}
function hideError() { $('error').hidden = true; }
function setBusy(active) {
  state.busy = active;
  $('busy').hidden = !active;
  $('audit').disabled = active || !state.agentGateConfigured;
  $('diff').disabled = active || !state.agentGateConfigured;
}
function appendReportOption(path) {
  const select = $('current');
  let option = Array.from(select.options).find(item => item.value === path);
  if (!option) {
    option = new Option(path, path);
    select.add(option);
  }
  select.value = path;
}
async function run(kind, replay) {
  if (state.busy) return;
  const data = replay || (kind === 'audit'
    ? { kind, config: $('config').value, cases: $('cases').value, traces: $('traces').value }
    : { kind, baseline: $('baseline').value, current: $('current').value });
  state.last = data;
  hideError();
  $('notice').textContent = '';
  setBusy(true);
  try {
    const result = await api('/api/run', {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(data),
    });
    appendReportOption(result.output);
    state.report = result.report;
    state.reportPath = result.output;
    state.filter = 'all';
    document.querySelectorAll('.filter-tab').forEach(button => button.classList.toggle('active', button.dataset.filter === 'all'));
    state.selectedCaseId = null;
    state.selectedAssertionKey = null;
    render(result.report, result.output);
    $('notice').textContent = `产物 ${result.output} · exit ${result.return_code}`;
  } catch (error) {
    showError(error.message);
  } finally {
    setBusy(false);
  }
}

function reportCases(report) {
  if (Array.isArray(report?.cases)) {
    return report.cases.map(item => ({
      ...item,
      diffStatus: '',
      assertions: (item.assertions || []).map((assertion, index) => ({ ...assertion, sourceIndex: index })),
    }));
  }
  if (!report?.changes) return [];
  const grouped = new Map();
  let index = 0;
  for (const [kind, items] of Object.entries(report.changes)) {
    for (const change of items || []) {
      const before = change.baseline;
      const candidate = change.current;
      const source = candidate || before || {};
      if (!grouped.has(change.case_id)) grouped.set(change.case_id, {
        case_id: change.case_id, assertions: [], passed: true,
        blocker_failed: 0, diagnostic_failed: 0, diffStatus: '',
      });
      const item = grouped.get(change.case_id);
      const isRegression = kind === 'regressed' || (kind === 'added' && candidate && !candidate.passed);
      const isRecovered = kind === 'recovered';
      const view = {
        ...source, rule: change.rule, baseline: before, candidate,
        passed: candidate ? candidate.passed : Boolean(before?.passed),
        diffStatus: kind, sourceIndex: index++,
      };
      item.assertions.push(view);
      if (candidate && !candidate.passed) {
        if (candidate.severity === 'blocker') item.blocker_failed += 1;
        else item.diagnostic_failed += 1;
      }
      if (isRegression) item.diffStatus = '基线退化';
      else if (isRecovered && item.diffStatus !== '基线退化') item.diffStatus = '已恢复';
    }
  }
  return [...grouped.values()].map(item => ({ ...item, passed: item.blocker_failed === 0 }));
}
function comparePriority(a, b) {
  const score = item => (item.blocker_failed > 0 ? 4 : 0) + (item.diffStatus === '基线退化' ? 2 : 0) + (item.diagnostic_failed > 0 ? 1 : 0);
  return score(b) - score(a) || a.case_id.localeCompare(b.case_id);
}
function render(report, path) {
  state.cases = reportCases(report).sort(comparePriority);
  if (!state.cases.some(item => item.case_id === state.selectedCaseId)) state.selectedCaseId = state.cases[0]?.case_id || null;
  const currentCase = state.cases.find(item => item.case_id === state.selectedCaseId);
  if (currentCase && !currentCase.assertions.some(item => assertionKey(item) === state.selectedAssertionKey)) {
    const ordered = orderedAssertions(currentCase);
    state.selectedAssertionKey = ordered.find(item => !item.passed) ? assertionKey(ordered.find(item => !item.passed)) : (ordered[0] ? assertionKey(ordered[0]) : null);
  }
  $('detail-empty').hidden = Boolean(currentCase);
  $('detail-content').hidden = !currentCase;
  renderStats(report);
  renderCaseList();
  if (currentCase) renderDetail(currentCase);
  else renderTrace(null, null);
  if (report?.changes) $('notice').textContent = $('notice').textContent || 'Diff 已计算；工具调用与检索文档按原始字段分别呈现。';
  if (!report?.changes && $('baseline').value) $('notice').textContent = $('notice').textContent || '已选基线；点击“重跑 Diff”计算变化。';
  if (!report?.changes && !$('baseline').value) $('notice').textContent = '暂无基线 Diff';
  $('notice').dataset.reportPath = path || '';
}
function renderStats(report) {
  const cases = state.cases;
  const blockers = cases.reduce((sum, item) => sum + (item.blocker_failed || 0), 0);
  const changes = report?.changes || {};
  const regressions = (changes.regressed || []).length + (changes.added || []).filter(item => item.current && !item.current.passed).length;
  const recovered = (changes.recovered || []).length;
  $('stat-blockers').textContent = String(blockers);
  $('stat-blockers').className = `stat-number ${blockers ? 'tone-red' : 'tone-green'}`;
  $('stat-blocker-hint').textContent = blockers ? 'blocker 失败' : '门禁通过';
  $('stat-regressed').textContent = report?.changes ? String(regressions) : '—';
  $('stat-regressed').className = `stat-number ${regressions ? 'tone-red' : ''}`;
  $('stat-recovered').textContent = report?.changes ? String(recovered) : '—';
  $('stat-recovered').className = `stat-number ${recovered ? 'tone-green' : ''}`;
  $('stat-cases').textContent = String(cases.length);
}
function updateStats() {
  $('stat-blockers').textContent = '—';
  $('stat-blockers').className = 'stat-number';
  $('stat-blocker-hint').textContent = '阻断失败';
  $('stat-regressed').textContent = '—';
  $('stat-regressed').className = 'stat-number';
  $('stat-recovered').textContent = '—';
  $('stat-recovered').className = 'stat-number';
  $('stat-cases').textContent = '0';
}
function setFilter(filter) {
  state.filter = filter;
  document.querySelectorAll('.filter-tab').forEach(button => button.classList.toggle('active', button.dataset.filter === filter));
  if (!state.report) return;
  const visible = filteredCases();
  if (!visible.some(item => item.case_id === state.selectedCaseId)) {
    state.selectedCaseId = visible[0]?.case_id || null;
    state.selectedAssertionKey = null;
  }
  render(state.report, state.reportPath);
}
function filteredCases() {
  return state.cases.filter(item => state.filter === 'all'
    || (state.filter === 'blocker' && item.blocker_failed > 0)
    || (state.filter === 'regressed' && item.diffStatus === '基线退化')
    || (state.filter === 'diagnostic' && item.diagnostic_failed > 0));
}
function renderCaseList() {
  const rows = filteredCases();
  $('case-count').textContent = `${rows.length} 条`;
  $('case-list').innerHTML = rows.map(item => {
    const severity = item.blocker_failed ? '<span class="pill red">BLOCKER</span>' : item.diagnostic_failed ? '<span class="pill amber">DIAGNOSTIC</span>' : '<span class="pill green">PASS</span>';
    const change = item.diffStatus ? `<span class="pill ${item.diffStatus === '基线退化' ? 'red' : 'green'}">${esc(item.diffStatus)}</span>` : '';
    const failures = (item.blocker_failed || 0) + (item.diagnostic_failed || 0);
    return `<button class="case-item ${item.case_id === state.selectedCaseId ? 'active' : ''}" data-case="${esc(item.case_id)}"><div class="case-line"><code class="case-id">${esc(item.case_id)}</code>${severity}</div><div class="case-foot"><span>${failures} 条失败断言</span>${change}</div></button>`;
  }).join('') || '<div class="no-trace">当前筛选下没有用例。</div>';
  $('case-list').querySelectorAll('[data-case]').forEach(button => button.addEventListener('click', () => {
    state.selectedCaseId = button.dataset.case;
    state.selectedAssertionKey = null;
    render(state.report, state.reportPath);
  }));
}
function assertionKey(assertion) { return `${assertion.rule}#${assertion.sourceIndex ?? 0}`; }
function orderedAssertions(item) {
  return [...(item.assertions || [])].sort((a, b) => Number(a.passed) - Number(b.passed) || String(a.rule).localeCompare(String(b.rule)) || (a.sourceIndex || 0) - (b.sourceIndex || 0));
}
function statusLabel(assertion) {
  return assertion?.passed ? 'PASS' : 'FAIL';
}
function renderDetail(item) {
  const currentIndex = state.cases.findIndex(row => row.case_id === item.case_id) + 1;
  $('case-title').textContent = item.case_id;
  $('case-subtitle').textContent = state.reportPath || '';
  $('case-position').textContent = `${Math.max(currentIndex, 1)} / ${state.cases.length} 用例`;
  $('case-badges').innerHTML = `${item.blocker_failed ? '<span class="pill red">阻断失败</span>' : '<span class="pill green">门禁通过</span>'}${item.diagnostic_failed ? '<span class="pill amber">有告警</span>' : '<span class="pill green">无告警</span>'}${item.diffStatus ? `<span class="pill ${item.diffStatus === '基线退化' ? 'red' : 'green'}">${esc(item.diffStatus)}</span>` : ''}`;
  const assertions = orderedAssertions(item);
  $('assertion-count').textContent = `${assertions.length} 条`;
  $('assertions').innerHTML = assertions.map(assertion => {
    const key = assertionKey(assertion);
    const selected = key === state.selectedAssertionKey;
    const before = assertion.baseline;
    const after = assertion.candidate;
    const changeClass = assertion.diffStatus === 'regressed' || assertion.diffStatus === 'added' ? 'regressed' : assertion.diffStatus === 'recovered' ? 'recovered' : '';
    const diff = before || after ? `<div class="assertion-change ${changeClass}"><b>基线</b> ${before ? statusLabel(before) : '—'} <span aria-hidden="true">→</span> <b>候选</b> ${after ? statusLabel(after) : '—'}${assertion.diffStatus ? ` · ${esc(assertion.diffStatus)}` : ''}</div>` : '';
    const raw = { expected: assertion.expected, actual: assertion.actual, message: assertion.message, baseline: before, candidate: after };
    return `<article class="assertion-card ${selected ? 'selected' : ''}"><button class="assertion-select" data-assertion="${esc(key)}"><span class="assertion-top"><code>${esc(assertion.rule)}</code><span class="pill ${assertion.passed ? 'green' : assertion.severity === 'diagnostic' ? 'amber' : 'red'}">${assertion.passed ? 'PASS' : esc(assertion.severity || 'FAIL')}</span><span class="assertion-source">${assertion.passed ? '通过' : '失败断言'}</span>${selected ? '<span class="linked-marker">当前联动</span>' : ''}</span><span class="assertion-values"><span class="value-block"><span class="value-label">预期摘要</span><span class="value-summary">${esc(summary(assertion.expected))}</span></span><span class="value-block"><span class="value-label">实际摘要</span><span class="value-summary">${esc(summary(assertion.actual))}</span></span></span></button>${diff}<details class="assertion-raw"><summary>展开原始断言 JSON</summary><pre>${esc(pretty(raw))}</pre></details></article>`;
  }).join('') || '<div class="no-trace">此用例没有断言详情。</div>';
  $('assertions').querySelectorAll('[data-assertion]').forEach(button => button.addEventListener('click', () => {
    state.selectedAssertionKey = button.dataset.assertion;
    renderDetail(item);
  }));
  const selected = assertions.find(assertion => assertionKey(assertion) === state.selectedAssertionKey) || null;
  renderTrace(item.case_id, selected);
}
function findTrace(caseId) {
  if (!state.trace) return null;
  const rows = Array.isArray(state.trace) ? state.trace : [state.trace];
  return rows.find(row => row && row.case_id === caseId) || null;
}
function toolEvidence(assertion, calls) {
  if (!assertion) return [];
  if (assertion.rule === 'must_call') {
    if (!assertion.passed || !Array.isArray(assertion.expected)) return [];
    const names = new Set(assertion.expected);
    return calls.map((call, index) => names.has(call.name) ? index : -1).filter(index => index >= 0);
  }
  if (assertion.rule === 'forbid_call') {
    if (assertion.passed || !Array.isArray(assertion.expected)) return [];
    const names = new Set(assertion.expected);
    return calls.map((call, index) => names.has(call.name) ? index : -1).filter(index => index >= 0);
  }
  // A failed order assertion does not identify one offending step reliably.
  if (assertion.rule === 'call_order') return [];
  if (assertion.rule === 'arg_schema' && assertion.actual && typeof assertion.actual === 'object') {
    return calls.map((call, index) => Object.values(assertion.actual).flat().some(row => row?.arguments && JSON.stringify(row.arguments) === JSON.stringify(call.arguments)) ? index : -1).filter(index => index >= 0);
  }
  return [];
}
function traceHtml(assertion, caseId) {
  const trace = findTrace(caseId);
  const host = $('trace-content');
  $('trace-warning').hidden = !state.tracePath;
  $('trace-boundary').hidden = false;
  host.replaceChildren();
  if (!trace) {
    $('trace-caption').textContent = state.tracePath || '工具调用与检索结果分别列出';
    $('trace-count').textContent = '无匹配轨迹';
    $('trace-boundary').textContent = state.trace ? `轨迹中没有 case_id=${caseId}，无法定位步骤。` : '尚未选择轨迹文件，无法定位到具体步骤。';
    host.innerHTML = '<div class="no-trace">保留报告断言；没有匹配的用例轨迹。</div>';
    return;
  }
  const calls = Array.isArray(trace.tool_calls) ? trace.tool_calls : [];
  const ids = Array.isArray(trace.retrieved_ids) ? trace.retrieved_ids : [];
  const hits = toolEvidence(assertion, calls);
  const expectedIds = assertion?.rule === 'must_retrieve_ids' && Array.isArray(assertion.expected) ? assertion.expected : [];
  const hitIds = expectedIds.filter(id => ids.includes(id));
  const missingIds = expectedIds.filter(id => !ids.includes(id));
  const reliableToolRule = ['must_call', 'forbid_call', 'call_order', 'arg_schema'].includes(assertion?.rule);
  const reliableRetrievalRule = assertion?.rule === 'must_retrieve_ids';
  if (reliableToolRule && hits.length) {
    const basis = assertion.rule === 'forbid_call' ? '断言禁止调用的工具名' : assertion.rule === 'arg_schema' ? '断言 arguments' : '断言工具名';
    $('trace-boundary').textContent = `已按${basis}精确匹配 ${hits.length} 个工具步骤；其余步骤仅作上下文。`;
  } else if (assertion?.rule === 'must_call' && !assertion.passed) {
    const missing = (assertion.expected || []).filter(name => !(assertion.actual || []).includes(name));
    $('trace-boundary').textContent = `预期工具未出现在轨迹中：${missing.length ? missing.join('、') : '报告未提供缺失项'}；没有可标红的实际步骤。`;
  } else if (assertion?.rule === 'call_order' && !assertion.passed) {
    $('trace-boundary').textContent = '调用顺序断言失败，但报告不能可靠确定唯一出错步骤；以下工具调用仅作上下文。';
  } else if (reliableRetrievalRule) {
    $('trace-boundary').textContent = '检索断言按文档 ID 精确匹配；缺失文档单独列出，工具步骤与检索结果不推断交错顺序。';
  } else {
    $('trace-boundary').textContent = assertion
      ? `“${assertion.rule}”无法可靠映射到具体步骤；以下保留完整工具调用与检索摘要。`
      : '选择一条断言后会显示其可可靠定位的轨迹依据。';
  }
  const steps = document.createElement('section');
  const stepTitle = document.createElement('h4');
  stepTitle.className = 'trace-section-title';
  stepTitle.textContent = `工具调用 · ${calls.length} 步（按 tool_calls 原始顺序）`;
  steps.append(stepTitle);
  if (calls.length) {
    const list = document.createElement('div');
    list.className = 'trace-list';
    calls.forEach((call, index) => {
      const step = document.createElement('article');
      step.className = `trace-step ${hits.includes(index) ? 'hit' : ''}`;
      const args = call.arguments ?? {};
      step.innerHTML = `<span class="step-number">${index + 1}</span><div class="step-card"><div class="step-top"><strong>${esc(call.name || '未知工具')}</strong><span class="step-tag">步骤 ${index + 1}${hits.includes(index) ? ' · 断言命中' : ''}</span></div><div class="step-summary">${esc(summary(args))}</div><details><summary>展开步骤详情</summary><pre>${esc(pretty(call))}</pre></details></div>`;
      list.append(step);
    });
    steps.append(list);
  } else {
    const empty = document.createElement('div');
    empty.className = 'no-trace';
    empty.textContent = '该用例没有工具调用。';
    steps.append(empty);
  }
  host.append(steps);

  const retrieval = document.createElement('section');
  retrieval.className = 'retrieval-section';
  const retrievalTitle = document.createElement('h4');
  retrievalTitle.className = 'trace-section-title';
  retrievalTitle.textContent = `检索文档 · ${ids.length} 个（按 retrieved_ids 原始顺序）`;
  retrieval.append(retrievalTitle);
  if (ids.length) {
    const list = document.createElement('div');
    list.className = 'retrieval-list';
    ids.forEach(id => {
      const hit = hitIds.includes(id);
      const item = document.createElement('div');
      item.className = `retrieval-card ${hit ? 'hit' : ''}`;
      item.innerHTML = `<code>${esc(id)}</code><span class="retrieval-state">${hit ? '断言命中' : '已检索'}</span>`;
      list.append(item);
    });
    retrieval.append(list);
  } else {
    const empty = document.createElement('div');
    empty.className = 'no-trace';
    empty.textContent = '轨迹没有 retrieved_ids。';
    retrieval.append(empty);
  }
  if (reliableRetrievalRule && missingIds.length) {
    const missing = document.createElement('div');
    missing.className = 'missing-docs';
    missing.textContent = `缺失期望文档：${missingIds.join('、')}；已命中：${hitIds.length ? hitIds.join('、') : '无'}`;
    retrieval.append(missing);
  } else if (reliableRetrievalRule) {
    const matched = document.createElement('div');
    matched.className = 'missing-docs matched-docs';
    matched.textContent = `已命中期望文档：${hitIds.length ? hitIds.join('、') : '无'}`;
    retrieval.append(matched);
  }
  host.append(retrieval);
  $('trace-count').textContent = `${calls.length} 步 · ${ids.length} 文档`;
  $('trace-caption').textContent = state.tracePath || '工具调用与检索结果分别列出';
}
function renderTrace(caseId, assertion) {
  traceHtml(assertion, caseId);
}

init().catch(error => showError(error.message));
