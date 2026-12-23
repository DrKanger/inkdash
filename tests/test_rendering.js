const assert = require('node:assert/strict');
const row = (id, status, root_id, extra = {}) => ({
  harness: 'antigravity', id, status, root_id, project: '同一项目', elapsed_s: 2, ...extra
});
const parentID = 'antigravity-live-main-1234abcd';
const main = row(parentID, 'done', parentID, {title: '不要显示标题'});
const child = row('antigravity-live-child-abcdef12', 'running', parentID);
const extra = [row('antigravity-live-child-2', 'done', parentID),
  row('antigravity-live-child-3', 'idle', parentID), row('antigravity-live-child-4', 'stale', parentID)];
const other = row('antigravity-live-other-1234abcd', 'running');
const codex = row(parentID, 'running', null, {harness: 'codex', title: '真实 <标题>'});
const rows = [child, main, ...extra, other, codex];
assert.deepEqual(groups(rows).map(g => [g.main, g.children.length]), [[main, 4], [other, 0], [codex, 0]]);
for (const paint of Object.values(RENDER)) {
  const html = paint(rows);
  assert.equal((html.match(/<article /g) || []).length, 3);
  assert.match(html, /title="main-1234abcd">1234abcd<\/code>/);
  assert.match(html, /title="child-abcdef12">abcdef12<\/code> <span class="child-status"(?: data-state="running")?>运行中/);
  assert.match(html, paint === cards ? /另 2 个/ : /另 1 个/);
  assert.match(html, /真实 &lt;标题&gt;/);
  assert.doesNotMatch(html, /标题未同步|不要显示标题/);
  assert.match(paint([child]), /主会话未上报/);
}
assert.match(paper([row('antigravity-live-"<long-ID', 'done')]), /title="&quot;&lt;long-ID"/);
openGroups.add(sessionKey(main.harness, main.id));
assert.match(paper(rows), /<details [^>]* open>/);


assert.deepEqual(VIEWS.map(([name]) => name), ['cards', 'big', 'paper', 'debug']);
const debugRows = [main, {...child, reported_status: 'running', archive_status: false,
  diagnostics: {step_index: 0, fully_idle: false, model: 'test"<model', tool_name: 'read_file'}}, ...extra, other, codex];
const debugState = {sessions: debugRows, summary: {running: 3, done_today: 1, waiting: 0, stale: 1},
  version: 5, settings: {stale_after_s: 90, session_ttl_s: 21600}};
const debugHTML = debug(debugState);
assert.equal((debugHTML.match(/<article /g) || []).length, debugRows.length);
assert.match(debugHTML, /antigravity-live-child-abcdef12/);
assert.match(debugHTML, /step_index<\/code><\/dt><dd>0<\/dd>/);
assert.match(debugHTML, /fully_idle<\/code><\/dt><dd>false<\/dd>/);
assert.match(debugHTML, /未归档/);
assert.match(debugHTML, /未上报 \/ 不适用/);
assert.match(debugHTML, /test&quot;&lt;model/);
assert.doesNotMatch(debugHTML, /另 1 个/);
assert.match(debug({...debugState, sessions: [child]}), /主会话未上报/);

const codexDebug = {...codex, codex_latest_hook: 'Stop', codex_hooks: {
  Stop: {received_at: '2026-12-22T09:03:12+08:00', count: 3, fields: {stop_hook_active: false}},
  PostModelRequest: {received_at: '2026-12-22T09:03:11+08:00', count: 2,
    fields: {model_request_status: 'failed', request_kind: 'sampling'}}
}};
assert.equal((codexHookOptions().match(/<option/g) || []).length, 15);
assert.match(codexHookDetails(codexDebug), /stop_hook_active<\/code><\/dt><dd>false<\/dd>/);
const root = {before() {}, after() {}, querySelectorAll() { return []; }};
const elements = {nav: {}, root, sum: {}};
let select, onChange;
global.document = {
  getElementById(id) { return elements[id]; },
  querySelector() { return null; },
  createElement() {
    return (select = {querySelector() { return {addEventListener(_, cb) { onChange = cb; }}; }});
  }
};
VIEW = 'debug';
last = JSON.stringify({...debugState, sessions: [codexDebug]});
nav();
assert.match(select.innerHTML, /<option>SessionEnd<\/option>/);
onChange({target: {value: 'PostModelRequest'}});
assert.match(root.innerHTML, /model_request_status<\/code><\/dt><dd>failed<\/dd>/);
assert.doesNotMatch(root.innerHTML, /stop_hook_active/);
render(JSON.parse(last));
assert.match(root.innerHTML, /Codex Hook <code>PostModelRequest<\/code>/);
onChange({target: {value: 'SubagentStart'}});
assert.match(root.innerHTML, /Codex Hook <code>SubagentStart<\/code>.*尚未收到该事件/);
onChange({target: {value: ''}});
assert.match(root.innerHTML, /Codex Hook <code>Stop<\/code>/);
VIEW = 'paper';

const completed = row('antigravity-live-earlier-a110559a', 'done', null, {detail: '回合结束'});
const activeParent = row('antigravity-live-active-a110559b', 'done', null, {detail: '回合结束'});
const running = row('antigravity-live-running-a110559c', 'running', null, {detail: '正在处理请求'});
const lateWaitingChild = row('antigravity-live-wait-a110559d', 'waiting_input', activeParent.id);
const custom = row('antigravity-live-custom-a110559e', 'done', null, {detail: '保留 <摘要>'});
const boardRows = [completed, activeParent, running, ...extra.map(s => ({...s, root_id: activeParent.id})),
  lateWaitingChild, custom];
const board = cards(boardRows);
assert.match(board, /^<div class="card-sections">/);
assert.match(board, /class="session card" data-attention="waiting_input"/);
assert.match(board, /data-attention="running"/);
assert.match(board, /data-state="running"><span aria-hidden="true">▶<\/span>运行中/);
assert.match(board, /data-state="waiting_input"><span aria-hidden="true">!<\/span>待确认/);
assert.match(board, /class="child-status" data-state="stale">失联/);
assert.match(cards([row('lost', 'stale')]), /data-attention="stale"/);
assert.doesNotMatch(paper(boardRows), /data-state|data-attention/);
const positions = ['a110559b', 'a110559c', 'a110559a', 'a110559e'].map(id => board.indexOf('>' + id + '</code>'));
assert.ok(positions.every((p, i) => p >= 0 && (i === 0 || p > positions[i - 1])));
assert.match(board, /a110559d<\/code> <span class="child-status" data-state="waiting_input">待确认/);
assert.ok(board.indexOf('a110559d</code>') < board.indexOf('<details'));
assert.doesNotMatch(board, /回合结束/);
assert.match(board, /正在处理请求/);
assert.match(board, /保留 &lt;摘要&gt;/);
assert.doesNotMatch(big(boardRows), /card-board/);
assert.match(paper(boardRows), /回合结束/);
assert.doesNotMatch(cards([]), /card-board/);

assert.deepEqual([...board.matchAll(/data-section="([^"]+)"/g)].map(m => m[1]), ['waiting_input', 'running', 'done']);
assert.match(board, /主会话已完成 · 1 个子会话待确认/);
assert.match(cards([main, child]), /主会话已完成 · 1 个子会话运行中/);
const doneOnly = cards([{...completed, elapsed_s: 75}, custom]);
assert.doesNotMatch(doneOnly, /class="card-board"|data-section="running"|data-section="waiting_input"/);
assert.equal((doneOnly.match(/<li>/g) || []).length, 2);
assert.ok(doneOnly.indexOf('a110559e</code>') < doneOnly.indexOf('a110559a</code>'));
assert.match(doneOnly, /<summary class="done-row">[^]*保留 &lt;摘要&gt;/);
const finishedChild = row('antigravity-live-finished-deadbeef', 'done', activeParent.id);
assert.match(cards([activeParent, lateWaitingChild, finishedChild]), /另有 1 个已完成/);
assert.equal((cards([activeParent, finishedChild]).match(/<details /g) || []).length, 1);
assert.match(cards([activeParent, {...finishedChild, status: 'stale'}]), /data-section="stale"/);

// Same ID keeps its call sign as a session moves from active to completed.
const callSign = boardCallSign(running);
assert.match(callSign, /class="session-shape" aria-hidden="true">[◆◀▲■◇▷△□]<\/span>会话 \d{4}<\/span>/);
assert.doesNotMatch(CALL_SHAPES.join(""), /[●○]/);
// 电纸书黑白约束：Antigravity 用单色 PNG，黑底卡头靠白底框衬出轮廓
assert.match(lg("antigravity"), /class="lg" src="\/static\/logo-antigravity\.png\?v=test"/);
assert.doesNotMatch(lg("antigravity"), /lg-agy/);
assert.ok(cards([running]).includes(callSign));
assert.ok(cards([{...running, status: 'done', project: '改名后的项目'}]).includes(callSign));
assert.notEqual(boardCallSign(main), boardCallSign(other)); // same short ID, different full IDs
assert.ok(cards([main, child]).includes(boardCallSign(child)));
assert.doesNotMatch(cards([codex]), /session-call-sign/);
assert.doesNotMatch(paper(rows), /session-call-sign/);
const childRunning = cards([main, child]);
assert.match(childRunning, /card-head[^]*task-state" data-state="running"[^]*主会话已完成 · 1 个子会话运行中/);
assert.doesNotMatch(childRunning, /task-state" data-state="done"/);
assert.match(doneOnly, /class="done-age"><span aria-hidden="true">✓/);