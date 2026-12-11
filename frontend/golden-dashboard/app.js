'use strict';
const $ = id => document.getElementById(id);
const state = { overview: null, evaluation: null, scene: null, data: null, category: '', checkpoint: '', offset: 0, request: 0, runId: '', datasetId: new URLSearchParams(location.search).get('dataset_id') || 'golden', datasets: [], kind: 'golden', caseId: '' };
function element(tag, text, className) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (className) node.className = className;
  return node;
}
async function api(path, params = {}) {
  const response = await fetch(path + '?' + new URLSearchParams(params));
  const value = await response.json();
  if (!response.ok) throw new Error(value.error || '读取失败');
  return value;
}
function error(exc) { $('error').textContent = exc.message; $('error').hidden = false; }
function caseGroup(item) {
  if (item.source_case) return 'lifecycle';
  if (item.kind?.startsWith('calibration_')) return 'calibration';
  if (item.kind === 'display_probe') return 'probe';
  return 'basic';
}
function visibleCases() {
  const group = $('case-group').value;
  return (state.overview.cases || []).filter(item => group === 'all' || caseGroup(item) === group);
}
function selectTab(name) {
  for (const tab of document.querySelectorAll('[data-tab]')) {
    const selected = tab.dataset.tab === name;
    tab.classList.toggle('selected', selected);
    tab.setAttribute('aria-selected', String(selected));
    $(tab.dataset.tab).hidden = !selected;
  }
}
function dataBlock(title, value, note = '此阶段未运行或未保存，无法从其他内容推断。') {
  const section = element('article', null, 'question stage');
  section.append(element('h3', title));
  if (value == null || (Array.isArray(value) && !value.length)) section.append(element('p', note, 'muted'));
  else section.append(element('pre', typeof value === 'string' ? value : JSON.stringify(value, null, 2)));
  return section;
}
function metricBlock(title, value) {
  let rows = Array.isArray(value) ? value : null;
  if (value && !rows && Object.values(value).some(item => item && typeof item === 'object' && 'used_count' in item)) {
    rows = Object.entries(value).map(([card_id, item]) => ({card_id, ...item}));
  }
  if (!rows?.length || rows.some(row => !row || typeof row !== 'object' || Array.isArray(row))) return dataBlock(title, value);
  const preferred = ['rank', 'card_id', 'item_id', 'title', 'base_score', 'maturity', 'score', 'selected', 'used_count', 'judge_count', 'effective_count', 'helpful_count', 'harmful_count', 'status'];
  const columns = preferred.filter(key => rows.some(row => key in row));
  if (!columns.length) return dataBlock(title, value);
  const section = element('article', null, 'question stage');
  section.append(element('h3', title));
  const wrap = element('div', null, 'table-scroll');
  const table = element('table');
  const head = element('tr');
  for (const key of columns) head.append(element('th', key));
  table.append(head);
  for (const value of rows) {
    const row = element('tr');
    for (const key of columns) row.append(element('td', value[key] == null ? '—' : String(value[key])));
    table.append(row);
  }
  wrap.append(table);
  const raw = element('details');
  raw.append(element('summary', '完整字段'), element('pre', JSON.stringify(value, null, 2)));
  section.append(wrap, raw);
  return section;
}
function renderStages(detail) {
  const task = detail.task || {};
  const result = detail.result || {};
  const builds = detail.builds || [];
  $('stage-hint').textContent = `${task.task_id || ''} · ${task.suite || task.condition || ''} · ${task.arm || ''} · ${task.status || ''}${task.reused_from ? ' · 复用相同输入结果：' + task.reused_from : ''}`;
  $('stage-list').replaceChildren();
  const fields = [
    ['模型回答', task.answer],
    ['实际输入上下文', result.context ?? result.messages ?? (builds.length ? builds.map(item => ({iteration: item.iteration, messages: item.messages, records: item.records})) : null)],
    ['Anchor', result.anchor ?? (builds.some(item => item.anchor) ? builds.map(item => ({iteration: item.iteration, anchor: item.anchor})) : null)],
    ['上下文 JEV', result.context_jev ?? detail.decisions],
    ['展示的 Memory cards', result.cards],
    ['实际动作与工具结果', result.events],
    ['卡片使用 JEV', result.card_jev ?? result.prediction ?? result.feedback?.decisions],
    ['验收依据与评分', result.score ?? result.oracle ?? detail.scores],
    ['必要事实覆盖审计（仅测评）', result.extraction_coverage],
    ['失败位置', result.failure_classification],
    ['结果证据与反馈', result.feedback],
  ];
  for (const [label, value] of fields) $('stage-list').append(dataBlock(label, value));
  for (const card of result.cards || []) {
    if (card.payload) {
      const body = card.payload.content || ['applicability','action','outcome','limitations'].map(key => card.payload[key] || '').filter(Boolean).join('\n');
      $('stage-list').append(dataBlock(card.payload.subject || body.slice(0,40), body));
    }
  }
  if (state.kind === 'daily') {
    const refs = new Map();
    function collect(value) {
      if (!value || typeof value !== 'object') return;
      const card = value.card_content || value.card_snapshot || value;
      const cardId = card.item_id || value.card_id;
      if (cardId && Array.isArray(card.source_refs ?? card.evidence)) for (const ref of (card.source_refs ?? card.evidence)) {
        refs.set(`${cardId}:${ref.source_type}:${ref.source_id}`, {card_id: cardId, source_type: ref.source_type, source_id: ref.source_id});
      }
      for (const child of Object.values(value)) if (child && typeof child === 'object') collect(child);
    }
    collect(result.cards);
    collect(result.counts_after);
    if (refs.size) {
      const section = element('article', null, 'question stage');
      section.append(element('h3', '卡片来源原文'));
      for (const ref of refs.values()) {
        const button = element('button', `${ref.source_type} · ${ref.source_id}`);
        button.onclick = async () => {
          try {
            const source = await api('/api/daily-source', {dataset_id: state.datasetId, ...ref});
            $('message-content').textContent = JSON.stringify(source, null, 2);
            $('message-dialog').showModal();
          } catch (exc) { error(exc); }
        };
        section.append(button);
      }
      $('stage-list').append(section);
    }
  }
  for (const [label, value] of [['召回排名与得分', result.rankings ?? result.ranking?.candidates ?? result.ranking], ['反馈后召回排名', result.ranking_after?.candidates], ['判定前计数', result.counts_before], ['判定后计数', result.counts_after]]) {
    $('stage-list').append(metricBlock(label, value));
  }
  for (const [index, call] of (detail.calls || []).entries()) {
    const phase = call.phase || call.purpose;
    const section = dataBlock(`${index + 1}. ${phase} · ${call.status} · ${call.provider || ''}/${call.model || ''}`, {
      input_tokens: call.input_tokens ?? '未知', output_tokens: call.output_tokens ?? '未知',
      request: call.request, response: call.response ?? call.response_json, usage: call.usage ?? call.usage_json,
      error: call.error, started_at: call.started_at, finished_at: call.finished_at,
    });
    $('stage-list').append(section);
  }
  if (detail.preparation_calls?.length) $('stage-list').append(dataBlock('同案例建卡阶段请求与响应', detail.preparation_calls));
  const raw = element('details');
  raw.append(element('summary', '完整原始任务记录'), element('pre', JSON.stringify(detail, null, 2)));
  $('stage-list').append(raw);
  selectTab('stages');
}
async function loadDatasets() {
  const result = await api('/api/datasets');
  state.datasets = result.datasets;
  if (!state.datasets.some(item => item.dataset_id === state.datasetId)) state.datasetId = 'golden';
  $('dataset-select').replaceChildren(...state.datasets.map(item => {
    const option = element('option', `${item.title}${item.version ? ' · ' + item.version : ''}`);
    option.value = item.dataset_id;
    return option;
  }));
  $('dataset-select').value = state.datasetId;
  state.kind = state.datasets.find(item => item.dataset_id === state.datasetId).kind;
  $('case-group-label').hidden = state.kind !== 'daily';
}
function renderCatalog() {
  $('categories').replaceChildren();
  for (const category of [{ name: '', scenes: state.overview.scenarios.length }, ...state.overview.categories]) {
    const button = element('button', `${category.name || '全部'} · ${category.scenes}`, category.name === state.category ? 'selected' : '');
    button.onclick = () => { state.category = category.name; renderCatalog(); };
    $('categories').append(button);
  }
  $('scenes').replaceChildren();
  for (const scene of state.overview.scenarios.filter(s => !state.category || s.category === state.category)) {
    const visibleCount = state.kind === 'daily' ? visibleCases().filter(item => item.scenario_id === scene.scenario_id).length : null;
    if (visibleCount === 0) continue;
    const button = element('button', null, 'scene');
    button.append(element('small', scene.category), element('h3', scene.title), element('p', state.kind === 'daily' ? `${scene.scenario_id} · ${visibleCount} 个案例` : `${scene.scenario_id} · 长 / 短两版 · ${scene.question_count}道黄金题`));
    button.onclick = () => { state.scene = scene.scenario_id; state.checkpoint = ''; state.caseId = ''; state.offset = 0; selectTab('messages'); loadScene().catch(error); };
    $('scenes').append(button);
  }
}
async function loadOverview() {
  $('error').hidden = true;
  await loadDatasets();
  if (state.kind === 'daily') return loadDailyOverview();
  state.overview = await api('/api/overview');
  $('dataset-description').textContent = '原文与标准答案保持冻结。长短上下文分别对比原文组与正式压缩组，每份答案保存后立即评分。';
  await loadEvaluation();
  $('dataset').textContent = `${state.overview.dataset.name} · 数据版本 ${state.overview.dataset.version}`;
  $('counts').replaceChildren();
  for (const [key, name] of [['scenarios', '场景'], ['raw_versions', '长短原文'], ['questions', '黄金题'], ['checkpoints', '原文检查点']]) {
    const card = element('div', null, 'count');
    card.append(element('strong', state.overview.counts[key]), element('span', name));
    $('counts').append(card);
  }
  renderCatalog();
  if (state.scene) await loadScene();
}
async function loadDailyOverview() {
  state.overview = await api('/api/daily-overview', {dataset_id: state.datasetId});
  state.evaluation = null;
  const data = state.overview;
  $('dataset-description').textContent = '以完整日常执行轮次提取记忆，再比较不同卡数的回答。连续任务另行记录 JEV 结果、卡片计数与排名变化；缺少效果证据保持未知。';
  $('dataset').textContent = `${data.dataset.title || data.dataset.dataset_id} · 数据版本 ${data.dataset.version} · ${data.run.status}`;
  document.querySelector('.badge').textContent = `日常评测 · ${data.run.status}`;
  $('counts').replaceChildren();
  const counts = {...data.counts, basic_cases: data.dataset.basic_case_count ?? data.counts.cases};
  for (const [key, label] of [['scenarios', '场景'], ['basic_cases', '基础对话'], ['tasks', '测评任务'], ['answered', '已结束任务']]) {
    const card = element('div', null, 'count');
    card.append(element('strong', counts[key]), element('span', label));
    $('counts').append(card);
  }
  $('evaluation').hidden = false;
  $('eval-run').replaceChildren(element('option', data.run.run_id || state.datasetId));
  $('eval-run').disabled = true;
  $('run-state').textContent = `${data.run.run_id || state.datasetId} · ${data.run.status}`;
  const grouped = new Map();
  for (const task of data.tasks) {
    const key = `${task.suite} / ${task.arm} / K=${task.requested_k ?? '—'}`;
    if (!grouped.has(key)) grouped.set(key, {total: 0, completed: 0, failed: 0, reused: 0, correct: 0, unknown: 0, graded: ['basic', 'calibration'].includes(task.suite), actual: new Map()});
    const value = grouped.get(key);
    value.total++;
    value.completed += ['answered', 'completed', 'passed'].includes(task.status);
    value.failed += task.status === 'failed';
    value.reused += Boolean(task.reused_from);
    const judged = task.suite === 'calibration' ? task.passed : task.correct;
    value.correct += judged === 1;
    value.unknown += judged == null;
    if (task.requested_k != null) value.actual.set(task.actual_k, (value.actual.get(task.actual_k) || 0) + 1);
  }
  const table = element('table');
  const head = element('tr');
  for (const label of ['组别', '任务', '已完成', '执行失败', '正确／通过', '未知', '实际卡数：案例数', '复用输入']) head.append(element('th', label));
  table.append(head);
  for (const [key, value] of grouped) {
    const row = element('tr');
    for (const text of [key, value.total, value.completed, value.failed, value.graded ? value.correct : '—', value.graded ? value.unknown : '—', [...value.actual].map(([k, n]) => `${k ?? '未知'}:${n}`).join(' / ') || '—', value.reused]) row.append(element('td', text));
    table.append(row);
  }
  $('eval-groups').replaceChildren(table);
  $('eval-savings').textContent = '各档实际卡数在任务详情中记录；相同输入复用结果，不能将复用任务计作独立回答。';
  $('eval-usage').textContent = JSON.stringify(data.calls, null, 2);
  renderCatalog();
  if (state.scene) await loadScene();
}
async function loadEvaluation() {
  state.evaluation = await api('/api/evaluation', state.runId ? {run_id: state.runId} : {});
  renderEvaluation();
}
function renderEvaluation() {
  const ev = state.evaluation;
  const select = $('eval-run');
  select.disabled = false;
  $('evaluation').hidden = !ev.run;
  select.replaceChildren(...(ev.runs || []).map(run => {
    const option = element('option', `${run.label} · ${run.status}`);
    option.value = run.run_id;
    return option;
  }));
  if (!ev.run) return;
  select.value = ev.run.run_id;
  state.runId = ev.run.run_id;
  document.querySelector('.badge').textContent = `评测 · ${ev.run.status}`;
  $('run-state').textContent = `${ev.run.label} · ${ev.run.run_id} · ${ev.run.status}${ev.run.stop_reason ? ' · ' + ev.run.stop_reason : ''}`;
  const table = element('table');
  const head = element('tr');
  for (const name of ['上下文', '条件', '计划', '已回答', '执行失败', '正确', '未知', '当前正确率']) head.append(element('th', name));
  table.append(head);
  for (const group of ev.groups) {
    const row = element('tr');
    const attempted = (group.answered || 0) + (group.failed || 0);
    const values = [group.variant === 'long' ? '长版' : '短版', group.condition === 'raw' ? '完整原文' : '正式压缩', group.planned, group.answered || 0, group.failed || 0, group.correct || 0, group.unknown || 0, attempted ? `${(100 * (group.correct || 0) / attempted).toFixed(1)}%` : '—'];
    for (const value of values) row.append(element('td', value));
    table.append(row);
  }
  $('eval-groups').replaceChildren(table);
  $('eval-savings').textContent = (ev.paired || []).filter(p => p.pairs).map(p => `${p.variant === 'long' ? '长版' : '短版'}：${p.measurable_pairs}/${p.pairs} 组完整usage配对，整轮主输入${p.input_saving == null ? '待统计' : p.input_saving >= 0 ? '节省 ' + (100 * p.input_saving).toFixed(1) + '%' : '增加 ' + (-100 * p.input_saving).toFixed(1) + '%'}`).join('；');
  $('eval-usage').textContent = JSON.stringify(ev.calls, null, 2);
}
async function loadScene() {
  $('golden-controls').hidden = state.kind === 'daily';
  $('daily-controls').hidden = state.kind !== 'daily';
  if (state.kind === 'daily') return loadDailyScene();
  const request = ++state.request;
  const params = { scenario_id: state.scene, variant: $('variant').value, offset: state.offset };
  if (state.checkpoint) params.checkpoint_id = state.checkpoint;
  const data = await api('/api/scenario', params);
  if (request !== state.request) return;
  state.data = data;
  state.checkpoint = data.checkpoint.checkpoint_id;
  $('catalog').hidden = true;
  $('detail').hidden = false;
  $('scene-title').textContent = data.scenario.title;
  $('raw-version').textContent = `原文 ${data.raw.version} · ${data.raw.raw_hash.slice(0, 12)}`;
  $('checkpoint').replaceChildren(...data.checkpoints.map(cp => {
    const option = element('option', `${cp.checkpoint_id} · 截止 ${cp.end_message_id}`);
    option.value = cp.checkpoint_id;
    return option;
  }));
  $('checkpoint').value = state.checkpoint;
  $('page-label').textContent = `消息 ${state.offset + 1}–${state.offset + data.messages.length} / ${data.total}`;
  $('previous').disabled = state.offset === 0;
  $('next').disabled = data.next_offset == null;
  $('message-list').replaceChildren();
  for (const message of data.messages) {
    const card = element('article', null, 'message');
    const header = element('div', null, 'message-head');
    const open = element('button', '完整消息');
    open.onclick = async () => {
      try {
        const value = await api('/api/message', { raw_hash: data.raw.raw_hash, message_id: message.message_id, checkpoint_id: data.checkpoint.checkpoint_id });
        $('message-content').textContent = JSON.stringify(value.message, null, 2);
        $('message-dialog').showModal();
      } catch (exc) { error(exc); }
    };
    header.append(element('strong', `${message.seq} · ${message.role}`), element('small', message.message_id), open);
    card.append(header, element('pre', message.preview || '（空内容）'));
    if (message.tool_calls.length) card.append(element('pre', JSON.stringify(message.tool_calls, null, 2), 'tool-pair'));
    if (message.tool_call_id) card.append(element('small', `对应调用：${message.tool_call_id}`, 'muted'));
    $('message-list').append(card);
  }
  $('questions').replaceChildren();
  for (const question of data.questions) {
    const card = element('article', null, 'question');
    card.append(element('small', `${question.question_id} · ${question.version}`), element('h3', question.text), element('h4', '标准答案'), element('p', question.reference_answer), element('h4', '证据消息'), element('p', question.evidence_message_ids.join(' / '), 'evidence'));
    const details = element('details');
    details.append(element('summary', '完整黄金题字段与判定规则'), element('pre', JSON.stringify(question, null, 2)));
    card.append(details);
    const answers = (state.evaluation?.tasks || []).filter(task => task.question_id === question.question_id && task.variant === data.raw.variant);
    for (const task of answers) {
      const button = element('button', `${task.condition === 'raw' ? '原文组' : '压缩组'} · ${task.status} · ${task.correct === 1 ? '正确' : task.correct === 0 ? '未通过' : '尚无确定评分'}`);
      button.onclick = async () => {
        try {
          const answer = await api('/api/eval-answer', {task_id: task.task_id});
          renderStages(answer);
        } catch (exc) { error(exc); }
      };
      card.append(button);
    }
    $('questions').append(card);
  }
}
async function loadDailyScene() {
  const request = ++state.request;
  const scene = state.overview.scenarios.find(item => item.scenario_id === state.scene);
  const cases = visibleCases().filter(item => item.scenario_id === state.scene);
  if (!cases.some(item => item.case_id === state.caseId)) state.caseId = cases[0]?.case_id || '';
  if (!state.caseId) throw new Error('该场景尚无日常案例');
  const data = await api('/api/daily-case', {dataset_id: state.datasetId, case_id: state.caseId});
  if (request !== state.request) return;
  state.data = data;
  $('catalog').hidden = true;
  $('detail').hidden = false;
  $('scene-title').textContent = scene.title;
  $('daily-case').replaceChildren(...cases.map(item => {
    const option = element('option', `${item.title || item.case_id} · ${item.kind || '基础'}`);
    option.value = item.case_id;
    return option;
  }));
  $('daily-case').value = state.caseId;
  $('daily-kind').textContent = `${data.case.case_id} · ${data.case.kind || 'basic'} · 不使用 checkpoint`;
  $('message-list').replaceChildren();
  const turns = data.source_turns?.length ? data.source_turns : data.case.turns || data.case.history || [];
  $('page-label').textContent = `${turns.length} 个完整来源轮次`;
  $('previous').disabled = true;
  $('next').disabled = true;
  for (const [index, turn] of turns.entries()) {
    const card = element('article', null, 'message');
    card.append(element('h3', `轮次 ${index + 1} · ${turn.turn_id || turn.message_id || ''}`));
    if (typeof turn === 'string') card.append(element('pre', turn));
    else {
      if (turn.user_text != null) card.append(element('small', '用户输入'), element('pre', turn.user_text));
      if (turn.assistant_text != null) card.append(element('small', '历史执行或回复'), element('pre', turn.assistant_text));
      if (turn.tool_results?.length) card.append(element('small', '对应工具结果'), element('pre', JSON.stringify(turn.tool_results, null, 2)));
      const details = element('details');
      details.append(element('summary', '完整输入轮次与证据'), element('pre', JSON.stringify(turn, null, 2)));
      card.append(details);
    }
    $('message-list').append(card);
  }
  const question = element('article', null, 'question');
  const text = typeof data.case.question === 'string' ? data.case.question : data.case.question?.text;
  question.append(element('h3', text || '连续决策与反馈案例'), element('p', data.case.description || '按来源轮次生成记忆，观察新会话回答及后续卡片变化。', 'muted'));
  const definition = element('details');
  definition.append(element('summary', '冻结案例及评分依据'), element('pre', JSON.stringify(data.case, null, 2)));
  question.append(definition);
  question.append(element('h4', '逐阶段任务：输入上下文、提取、判定、回答及计数'));
  for (const task of data.tasks) {
    const score = task.suite === 'basic' ? task.result?.score?.complete_correct : task.suite === 'calibration' ? task.result?.passed : undefined;
    const judgement = score === true ? ' · 完整正确／通过' : score === false ? ' · 未通过' : score === null ? ' · 评分不确定' : '';
    const button = element('button', `${task.suite} · ${task.arm} · 步骤 ${task.step} · ${task.status}${task.requested_k != null ? ' · 卡片 ' + task.actual_k + '/' + task.requested_k : ''}${judgement}${task.reused_from ? ' · 复用' : ''}`);
    button.onclick = async () => {
      try {
        const detail = await api('/api/daily-task', {dataset_id: state.datasetId, task_id: task.task_id});
        renderStages(detail);
      } catch (exc) { error(exc); }
    };
    question.append(button);
  }
  if (!data.tasks.length) question.append(element('p', '尚未运行，未产生请求或结果。', 'muted'));
  $('questions').replaceChildren(question);
  $('stage-list').replaceChildren();
  $('stage-hint').textContent = '在“黄金问题与标准答案”中选择阶段任务，查看实际输入和记忆变化。';
}
$('refresh').onclick = () => loadOverview().catch(error);
$('case-group').onchange = () => {
  state.scene = null; state.caseId = ''; state.category = '';
  $('detail').hidden = true; $('catalog').hidden = false; renderCatalog();
};
$('dataset-select').onchange = () => {
  state.request++;
  state.datasetId = $('dataset-select').value;
  state.scene = null;
  state.caseId = '';
  state.category = '';
  $('detail').hidden = true;
  $('catalog').hidden = false;
  loadOverview().catch(error);
};
$('daily-case').onchange = () => { state.caseId = $('daily-case').value; selectTab('messages'); loadScene().catch(error); };
$('eval-run').onchange = () => {
  state.runId = $('eval-run').value;
  loadEvaluation().then(() => { if (state.scene) return loadScene(); }).catch(error);
};
$('back').onclick = () => { state.request++; state.scene = null; $('detail').hidden = true; $('catalog').hidden = false; };
$('variant').onchange = () => { state.offset = 0; loadScene().catch(error); };
$('checkpoint').onchange = () => { state.offset = 0; state.checkpoint = $('checkpoint').value; loadScene().catch(error); };
$('previous').onclick = () => { state.offset -= 25; loadScene().catch(error); };
$('next').onclick = () => { state.offset = state.data.next_offset; loadScene().catch(error); };
$('close-dialog').onclick = () => $('message-dialog').close();
for (const button of document.querySelectorAll('[data-tab]')) button.onclick = () => selectTab(button.dataset.tab);
loadOverview().catch(error);
