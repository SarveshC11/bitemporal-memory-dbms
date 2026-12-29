// Results card. Uses the page's own esc() helper, colours and table styles.
(() => {
const box = document.getElementById('results'), card = box.closest('details');
const style = document.createElement('style');
style.textContent = `
.res-tabs{display:flex;gap:4px;overflow-x:auto;border-bottom:1px solid var(--line);margin-bottom:16px}
.res-tabs button{flex:none;background:none;border:0;border-bottom:2px solid transparent;border-radius:0;color:var(--muted);padding:10px 12px}
.res-tabs button[aria-selected=true]{color:var(--accent);border-bottom-color:var(--accent)}
.res-tabs button:focus-visible{outline:2px solid var(--accent);outline-offset:-2px}
.res h3{font-size:15px;margin:20px 0 6px}.res h3:first-child{margin-top:0}.res p{max-width:75ch;margin:0 0 12px}
.res .stats{margin:0 0 14px}.res .stat{box-shadow:none;background:var(--surface2)}
.res td code{font-size:12px;color:var(--muted);overflow-wrap:anywhere}.res td.num,.res th.num{text-align:right;font-variant-numeric:tabular-nums}
.res-bar{display:grid;grid-template-columns:minmax(110px,230px) 1fr 74px;gap:10px;align-items:center;margin:5px 0;font-size:12px}
.res-bar i{display:block;height:14px;border-radius:4px;background:var(--old);min-width:2px}.res-bar.best i{background:var(--accent)}
.res-bar b{text-align:right;font-variant-numeric:tabular-nums}
@media(max-width:640px){.res-bar{grid-template-columns:96px 1fr 64px}}`;
document.head.append(style);

const n = v => Number(v).toLocaleString('en-IN');
const ms = v => (v < 10 ? v.toFixed(2) : v.toFixed(1)) + ' ms';
const badge = (ok, yes, no) => `<span class="badge ${ok ? 'ok' : 'warn'}">${ok ? yes : no}</span>`;
const stats = items => '<div class="stats">' + items.map(([v, l]) => `<div class="stat"><b>${esc(v)}</b><span>${esc(l)}</span></div>`).join('') + '</div>';
const grid = (heads, rows) => '<div class="table-wrap"><table><thead><tr>' + heads.map(h => `<th>${h}</th>`).join('') + '</tr></thead><tbody>' +
  rows.map(r => '<tr>' + r.map(c => `<td>${c}</td>`).join('') + '</tr>').join('') + '</tbody></table></div>';
const again = '<div class="actions row-gap"><button type="button" class="ghost small" data-rerun>Run again</button><span class="muted">Runs on this database now, then rolls back. Nothing is changed.</span></div>';
const CODES = {commit: 'saved', '23000': 'stopped by the update trigger', '23P01': 'stopped by the exclusion constraint', '40001': 'aborted by SERIALIZABLE'};
const outcome = o => Object.entries(o).map(([k, v]) => `${v} ${CODES[k] || 'failed (' + esc(k) + ')'}`).join('<br>');

const TABS = {
  Overview: (r, c) => {
    const w = r.performance.write, good = c.attacks.filter(a => a.ok).length, right = c.questions.filter(q => q.ok).length;
    const guarded = r.concurrency.rows.slice(1).reduce((s, x) => s + x.anomalies, 0), q = r.performance.queries[0];
    return stats([[`${right} of ${c.questions.length}`, 'time questions answered as expected, live'], [`${good} of ${c.attacks.length}`, 'bad writes blocked, live'],
      [n(c.overlaps), 'contradictions in this database, live'], [`${r.concurrency.rows[0].anomalies} → ${guarded}`, 'broken races, rules off → on'],
      [ms(q.ms[q.ms.length - 1]), 'to find a current fact, benchmark'], [ms(w.with), 'to save a changed fact, benchmark']]) +
    `<p>The first three are checked on this database each time you open this card. The rest were measured on a separate test database of ${n(r.dataset.rows)} fact rows.</p>
     <p class="muted">Not measured: how accurately the language model extracts facts, and how this compares with vector or full-history memory. The database guarantees that facts are consistent, not that they are true.</p>`;
  },
  Questions: (r, c) => '<p>One story, asked five ways. Priya said the Zeta Labs job began on 15 August, then corrected it to 1 August on 5 September. The answer depends on when you ask.</p>' +
    grid(['Question', 'Answer', 'Expected', 'Result'], c.questions.map(q => [`${esc(q.question)}<br><code>${esc(q.sql)}</code>`, `<b>${esc(q.answer)}</b>`, esc(q.expected), badge(q.ok, 'match', 'differs')])) +
    (c.questions.every(q => q.ok) ? '' : '<p class="muted row-gap">“Differs” means Priya’s seed facts have been edited or erased in this database.</p>') + again,
  Integrity: (r, c) => '<p>Each row tries to break a rule with direct SQL, bypassing the app. The database itself has to refuse.</p>' +
    (c.attacks.length ? grid(['Attempt', 'What PostgreSQL did', 'Code', 'Result'], c.attacks.map(a => [esc(a.action), esc(a.result), a.code ? `<code>${esc(a.code)}</code>` : '—', badge(a.ok, 'blocked', 'not blocked')])) : '<p class="muted">Store a fact first, then run these checks.</p>') + again,
  Concurrency: r => `<p>Two writers change the same person’s employer at almost the same moment. Each setup ran ${r.concurrency.trials} times. A race is broken if the person ends up with two current employers.</p>` +
    grid(['Setup', 'Isolation', `${2 * r.concurrency.trials} writes`, 'Tries per write', 'Broken races'], r.concurrency.rows.map(x => [esc(x.label), esc(x.isolation), outcome(x.outcomes), x.attempts.toFixed(2),
      `<span class="badge ${x.anomalies ? 'warn' : 'ok'}">${x.anomalies} of ${r.concurrency.trials}</span>`])) +
    '<p class="muted row-gap">This app uses the READ COMMITTED setup without retry, so the slower of two clashing writes gets an error and must be sent again.</p>',
  Performance: r => {
    const p = r.performance, d = r.dataset, max = Math.max(...p.queries.flatMap(q => q.ms)), lo = Math.min(...p.queries.flatMap(q => q.ms)) / 2;
    const width = v => (Math.log(v / lo) / Math.log(max / lo) * 100).toFixed(1), extra = (p.write.with / p.write.without - 1) * 100;
    return `<h3>Average time per query</h3><p class="muted">One client, random people and dates. Bars use a log scale, so read the numbers.</p>` +
      p.queries.map(q => `<h3>${esc(q.name)}</h3>` + q.ms.map((v, i) => `<div class="res-bar${i === q.ms.length - 1 ? ' best' : ''}"><span>${esc(p.configs[i])}</span><i style="width:${width(v)}%"></i><b>${ms(v)}</b></div>`).join('')).join('') +
      `<h3>Cost of the contradiction rule on writes</h3><p>Saving a changed employer took ${ms(p.write.with)} with the exclusion constraint and ${ms(p.write.without)} without it, a difference of ${extra.toFixed(0)}%.</p>` +
      '<h3>Test data</h3>' + stats([[n(d.people), 'people'], [n(d.rows), 'fact rows'], [n(d.believed), 'still believed'], [n(d.current), 'true now'], [n(d.sources), 'source messages'], [d.table_mb + ' / ' + d.total_mb + ' MB', 'table / with indexes'], [n(d.violations), 'contradictions']]) +
      `<p class="muted">Made-up data on PostgreSQL ${esc(r.postgres)}, ${esc(r.machine)}, measured ${esc(r.measured_on)}. Repeat with <code>python benchmarks/run_results.py</code>.</p>`;
  }
};
let tab = 'Overview', recorded, live;
function render(focus) {
  const names = Object.keys(TABS);
  box.innerHTML = '<div class="res"><div class="res-tabs" role="tablist" aria-label="Results">' + names.map(t =>
    `<button type="button" role="tab" id="res-tab-${t}" aria-controls="res-panel" aria-selected="${t === tab}" tabindex="${t === tab ? 0 : -1}">${t}</button>`).join('') +
    `</div><div id="res-panel" role="tabpanel" aria-labelledby="res-tab-${tab}">${TABS[tab](recorded, live)}</div></div>`;
  if (focus) document.getElementById('res-tab-' + tab).focus();
}
async function get(url, options) {
  const r = await fetch(url, options), d = await r.json();
  if (!r.ok) throw new Error(d.detail || 'request failed');
  return d;
}
async function load() {
  if (!recorded) box.innerHTML = '<p class="muted">Running checks…</p>';
  try {
    [recorded, live] = await Promise.all([recorded || get('/api/results'), get('/api/results/checks', {method: 'POST'})]);
    render();
  } catch (exc) { box.innerHTML = '<p class="error">Could not load results: ' + esc(exc.message) + '</p>'; }
}
card.addEventListener('toggle', () => { if (card.open) load(); });
box.addEventListener('click', e => {
  const t = e.target.closest('[role=tab]');
  if (t) { tab = t.textContent; render(true); }
  const again = e.target.closest('[data-rerun]');
  if (again) { again.disabled = true; again.textContent = 'Running…'; load(); }
});
box.addEventListener('keydown', e => {
  if (!e.target.closest('[role=tab]') || !['ArrowLeft', 'ArrowRight'].includes(e.key)) return;
  const names = Object.keys(TABS), step = e.key === 'ArrowRight' ? 1 : -1;
  tab = names[(names.indexOf(tab) + step + names.length) % names.length]; render(true);
});
})();
