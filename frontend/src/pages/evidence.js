import {heading, panel} from '../components/common/heading.js';
import {entries, records} from '../components/common/records.js';
import {topic} from '../constants/project.js';
import {ticketSourceLabels, ticketStatusLabels} from '../constants/workflow.js';
import {date, el, esc} from '../utils/dom.js';
import {submit} from '../hooks/submit.js';

function ticketRows(items) {
  return items.map(row=>[
    `<a href="#" data-ticket="${row.ticket_id}">${esc(row.ticket_no)}</a>`,
    esc(row.batch),
    `<span class="status" data-state="${esc(row.status)}">${esc(ticketStatusLabels[row.status] || row.status)}</span>`,
    esc(ticketSourceLabels[row.source] || row.source),
    row.case ? esc(row.case.title) : '—',
    row.run ? esc(row.run.id) : '—',
    esc(row.signature.reviewer),
    esc(date(row.signature.signed_at)),
  ]);
}

function ticketTable(items, empty) {
  return records(['原单号','签发批次','状态','来源','原档案','原执行','签署人','签署时间'], ticketRows(items), empty);
}

function ticketList(items) {
  return `<div id="ticket-results">${ticketTable(items, '没有匹配的缺口单副本。')}</div>`;
}

function restoreDetails(state) {
  if (state.session.role!=='operator') return '';
  return `<details><summary>恢复备份后补回已签缺口单</summary>
    <form id="restore-form"><label>副本 JSON<textarea name="copies" rows="6" spellcheck="false" placeholder='{"copies": [ ... ]}' required></textarea></label>
    <button>补回副本</button></form><p class="note" id="restore-result">校验不符或找不到原档案的副本会先搁置。</p></details>`;
}

function ticketPanel(state) {
  return `<section class="panel"><h2>缺口单副本</h2>
    <form id="ticket-filter" class="actions"><label>签发批次<input name="batch" maxlength="64" placeholder="全部批次"></label><label>原单号<input name="ticket_no" maxlength="64" placeholder="全部单号"></label><button class="secondary">查询</button></form>
    ${ticketList(state.tickets || [])}${restoreDetails(state)}</section>`;
}

function badgeCount(counts) {
  const parts = [`补回 ${counts.restored}`];
  if (counts.held) parts.push(`搁置 ${counts.held}`);
  if (counts.duplicates) parts.push(`重复 ${counts.duplicates}`);
  if (counts.failed) parts.push(`失败 ${counts.failed}`);
  return parts.join(' · ');
}

export function evidencePage(state, identity) {
  const current = state.evidence.find(row=>row.id===identity) || state.evidence[0];
  const tickets = state.tickets || [];
  if (!current) {
    return heading(topic.modules[3], '执行完成后，可查看、复核和导出证据。') + ticketPanel(state);
  }
  const {report} = current;
  const signed = tickets.filter(row=>row.evidence && row.evidence.id===current.id);
  const metrics = Object.entries(report.metrics).map(([label,value])=>`<div><dt>${esc(label)}</dt><dd>${esc(value)}</dd></div>`).join('');
  const sections = report.sections.map(x=>panel(x.title, entries(x.rows))).join('');
  const isReviewer = state.session.role==='reviewer';
  const canSign = isReviewer && !current.reviewer;
  const review = current.reviewer
    ? `<p data-testid="reviewed">${esc(current.reviewer)} · ${esc(date(current.reviewed_at))}</p><p>${esc(current.review_note)}</p>`
    : canSign
      ? `<form id="review-form"><label>复核意见<textarea name="note" maxlength="500" required></textarea></label>
          <label>缺口单号<input name="ticket_no" maxlength="64" value="${esc(`GT-${String(current.id).padStart(6, '0')}`)}" required></label>
          <label>签发批次<input name="batch" maxlength="64" placeholder="留空按当天生成" /></label>
          <button>签署并留副本</button></form>`
      : isReviewer ? '<p class="note">该证据已复核，可在下方查询缺口单副本。</p>' : '<p class="note">待复核员签署</p>';
  const copies = signed.length
    ? `<div class="copies">${signed.map(row=>`<p><strong>${esc(row.ticket_no)}</strong> · ${esc(row.batch)} · ${esc(row.signature.reviewer)}<br><button class="secondary" data-download="${row.ticket_id}">导出副本</button></p>`).join('')}</div>`
    : '';
  const history = state.evidence.map(row=>[`<a href="#evidence/${row.id}">执行 ${row.run_id}</a>`, esc(row.report.summary), esc(row.reviewer || '待复核')]);
  return `${heading(topic.modules[3], report.summary, `<button id="download" data-id="${current.id}">导出证据</button>`)}
    <div class="spread evidence-top"><dl class="metrics">${metrics}</dl><aside class="brief"><h2>复核签署</h2>${review}${copies}<details><summary>结果校验码</summary><code class="digest">${esc(current.digest)}</code></details></aside></div>
    ${sections}
    ${ticketPanel(state)}
    <details><summary>历史证据</summary>${records(['执行','结论','复核'], history)}</details>`;
}

function downloadCopy(api, fail, identity) {
  return async()=>{
    try {
      const response = await api(`/tickets/${identity}/download`, {response:true});
      const url = URL.createObjectURL(await response.blob());
      const link = el('a');
      link.href = url;
      link.download = `ticket-copy-${identity}.json`;
      link.click();
      setTimeout(()=>URL.revokeObjectURL(url), 1000);
    } catch (error) { fail(error); }
  };
}

export function bindEvidence(api, update, fail) {
  const button = document.getElementById('download');
  if (button) {
    const identity = button.dataset.id;
    button.addEventListener('click', async()=>{
      try {
        const response = await api(`/evidence/${identity}/download`, {response:true});
        const url = URL.createObjectURL(await response.blob());
        const link = el('a');
        link.href = url;
        link.download = `evidence-${identity}.json`;
        link.click();
        setTimeout(()=>URL.revokeObjectURL(url), 1000);
      } catch (error) { fail(error); }
    });
    submit('review-form', async data=>{
      await api(`/evidence/${identity}/review`, {method:'POST', data:{
        note:data.get('note'), ticket_no:data.get('ticket_no') || null, batch:data.get('batch') || null}});
      await update();
    }, fail);
  }
  const filter = document.getElementById('ticket-filter');
  if (filter) {
    filter.addEventListener('submit', async event=>{
      event.preventDefault();
      const data = new FormData(filter);
      const params = new URLSearchParams();
      for (const key of ['batch','ticket_no']) {
        const value = (data.get(key) || '').trim();
        if (value) params.set(key, value);
      }
      try {
        const result = await api(`/tickets?${params.toString()}`);
        const target = document.getElementById('ticket-results');
        if (target) target.innerHTML = ticketTable(result.items, '没有匹配的缺口单副本。');
      } catch (error) { fail(error); }
    });
  }
  document.querySelectorAll('[data-download]').forEach(item=>{
    item.addEventListener('click', downloadCopy(api, fail, item.dataset.download));
  });
  document.querySelectorAll('[data-ticket]').forEach(item=>{
    item.addEventListener('click', event=>{
      event.preventDefault();
      downloadCopy(api, fail, item.dataset.ticket)();
    });
  });
  submit('restore-form', async data=>{
    let payload;
    try {
      payload = JSON.parse(data.get('copies'));
    } catch {
      throw new Error('副本 JSON 格式不正确。');
    }
    const result = await api('/tickets/restore', {method:'POST', data:payload});
    await update();
    const note = document.getElementById('restore-result');
    if (note) {
      note.textContent = `本次${badgeCount(result)}。`;
      note.closest('details')?.setAttribute('open', '');
    }
  }, fail);
}
