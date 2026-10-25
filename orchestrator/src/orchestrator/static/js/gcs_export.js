// Shared GCS export dialogs: Export (dry-run preview -> Upload now -> live
// progress), Validate transfer, Export history. Used by the Tests page and the
// GCP Data page. Each page may define:
//   window.gcsExportChanged()                -- re-read export status after a change
//   window.gcsExportValidated(kind, id, res) -- a Validate found everything present
// The modal markup is created on first use if the page does not have it.

function _gcsEnsureModal() {
  if (document.getElementById('gcs-modal')) return;
  const el = document.createElement('div');
  el.innerHTML = `<div class="modal fade" id="gcs-modal" tabindex="-1">
    <div class="modal-dialog modal-lg modal-dialog-scrollable"><div class="modal-content">
      <div class="modal-header"><h5 class="modal-title" id="gcs-modal-title"></h5>
        <button type="button" class="btn-close" data-bs-dismiss="modal"></button></div>
      <div class="modal-body" id="gcs-modal-body"></div>
      <div class="modal-footer" id="gcs-modal-footer"></div>
    </div></div></div>`;
  document.body.appendChild(el.firstElementChild);
}

async function _gcsChanged() {
  if (window.gcsExportChanged) await window.gcsExportChanged();
}

function _gcsModal(title, body, footer) {
  _gcsEnsureModal();
  document.getElementById('gcs-modal-title').innerHTML = title;
  document.getElementById('gcs-modal-body').innerHTML = body;
  document.getElementById('gcs-modal-footer').innerHTML = footer || '';
  bootstrap.Modal.getOrCreateInstance(document.getElementById('gcs-modal')).show();
}

function renderRunPreview(r) {
  let h = `<div class="mb-1"><strong>Run ${r.run_id}</strong> (${escHtml(r.kind || '')})</div>`;
  (r.warnings || []).forEach(w => h += `<div class="text-warning small">warn: ${escHtml(w)}</div>`);
  (r.errors || []).forEach(e => h += `<div class="text-danger small">error: ${escHtml(e)}</div>`);
  const ow = {};
  (r.overwrites || []).forEach(o => { ow[o.host] = o; });
  Object.entries(r.hosts || {}).forEach(([host, hp]) => {
    h += `<div class="small ms-2"><i class="bi bi-hdd me-1"></i>${escHtml(host)}: ${hp.files.length} files &rarr; <code>${escHtml(hp.run_root)}</code></div>`;
    const o = ow[host];
    if (o) {
      h += o.level === 'replace'
        ? `<div class="alert alert-warning py-1 px-2 my-1 ms-4 small"><i class="bi bi-exclamation-triangle-fill me-1"></i>${escHtml(o.message)}</div>`
        : `<div class="small text-muted ms-4"><i class="bi bi-info-circle me-1"></i>${escHtml(o.message)}</div>`;
    }
  });
  return h;
}

async function openExportModal(kind, id) {
  _gcsModal(`Export ${kind} #${id}`, '<div class="text-muted">Loading dry-run preview&hellip;</div>');
  let prev;
  try {
    prev = await API.post(`/api/export/${kind}/${id}`, { execute: false });
  } catch (e) {
    document.getElementById('gcs-modal-body').innerHTML = `<div class="alert alert-danger mb-0">${escHtml(e.message)}</div>`;
    document.getElementById('gcs-modal-footer').innerHTML = '<button class="btn btn-secondary" data-bs-dismiss="modal">Close</button>';
    return;
  }
  const subs = kind === 'batch' ? (prev.sub || []) : [prev];
  const planned = subs.some(s => s.planned);
  const replacing = subs.reduce((n, s) => n + (s.overwrites || []).filter(o => o.level === 'replace').length, 0);
  document.getElementById('gcs-modal-body').innerHTML =
    '<div class="mb-2 text-muted small">Dry-run preview &mdash; nothing uploaded yet.</div>'
    + (replacing ? `<div class="alert alert-warning py-2"><i class="bi bi-exclamation-triangle-fill me-1"></i><strong>${replacing} folder(s) already hold another run's data</strong> and will be replaced by this upload (same template, main agent, version, agent set and server). See the yellow notes below.</div>` : '')
    + subs.map(renderRunPreview).join('<hr class="my-2">')
    + ((prev.skipped || []).length ? `<div class="alert alert-secondary py-2 mt-2 mb-0 small"><i class="bi bi-slash-circle me-1"></i><strong>Not exported:</strong> ${prev.skipped.map(s => `run ${s.run_id} (${escHtml(s.reason)})`).join(', ')}</div>` : '');
  document.getElementById('gcs-modal-footer').innerHTML = planned ? `
    <div class="form-check me-auto">
      <input class="form-check-input" type="checkbox" id="gcs-force">
      <label class="form-check-label small" for="gcs-force">Force-replace existing baseline</label>
    </div>
    <button class="btn btn-secondary" data-bs-dismiss="modal">Cancel</button>
    <button class="btn btn-success" onclick="runExport('${kind}', ${id})"><i class="bi bi-cloud-arrow-up me-1"></i>Upload now</button>`
    : '<button class="btn btn-secondary" data-bs-dismiss="modal">Close</button>';
}

// A real upload runs in the background on the server: the POST returns an
// event id at once and this dialog polls it for live progress. Closing the
// dialog does not stop the upload -- the row chip keeps showing it.
let _progressTimer = null;

async function runExport(kind, id) {
  const force = document.getElementById('gcs-force')?.checked || false;
  document.getElementById('gcs-modal-body').innerHTML = '<div class="text-muted">Starting upload&hellip;</div>';
  document.getElementById('gcs-modal-footer').innerHTML = '';
  let res;
  try {
    res = await API.post(`/api/export/${kind}/${id}`, { execute: true, force });
  } catch (e) {
    document.getElementById('gcs-modal-body').innerHTML = `<div class="alert alert-danger mb-0">${escHtml(e.message)}</div>`;
    document.getElementById('gcs-modal-footer').innerHTML = '<button class="btn btn-secondary" data-bs-dismiss="modal">Close</button>';
    await _gcsChanged();
    return;
  }
  document.getElementById('gcs-modal-footer').innerHTML =
    '<small class="text-muted me-auto">You can close this window &mdash; the upload continues and the row shows its progress.</small>'
    + '<button class="btn btn-secondary" data-bs-dismiss="modal">Close</button>';
  await _gcsChanged();
  watchExport(res.event_id);
}

function _fmtElapsed(fromIso) {
  if (!fromIso) return '';
  const sec = Math.max(0, Math.round((Date.now() - new Date(fromIso + (fromIso.endsWith('Z') ? '' : 'Z')).getTime()) / 1000));
  return sec < 60 ? `${sec}s` : `${Math.floor(sec / 60)}m ${sec % 60}s`;
}

function watchExport(eventId) {
  if (_progressTimer) clearInterval(_progressTimer);
  const modalEl = document.getElementById('gcs-modal');
  const stop = () => { if (_progressTimer) { clearInterval(_progressTimer); _progressTimer = null; } };
  modalEl.addEventListener('hidden.bs.modal', stop, { once: true });
  const tick = async () => {
    let ev;
    try { ev = await API.get(`/api/export/events/${eventId}`); }
    catch (e) {
      document.getElementById('gcs-modal-body').innerHTML = `<div class="alert alert-warning mb-0">Cannot read progress: ${escHtml(e.message)}</div>`;
      return;
    }
    const body = document.getElementById('gcs-modal-body');
    if (ev.status === 'running') {
      const total = ev.progress_total || 0, done = ev.progress_done || 0;
      const pct = total ? Math.floor(done * 100 / total) : 0;
      const stalled = ev.stalled
        ? `<div class="alert alert-warning py-2 mt-2 mb-0"><i class="bi bi-hourglass-split me-1"></i>No progress for over 10 minutes &mdash; the upload may be stuck (a very large file can also take this long). Check the orchestrator log; restarting the orchestrator marks it <em>interrupted</em>.</div>`
        : '';
      body.innerHTML = `
        <div class="d-flex justify-content-between small mb-1"><span><strong>Uploading</strong> &mdash; ${done} of ${total || '?'} objects</span><span class="text-muted">elapsed ${_fmtElapsed(ev.started_at)}</span></div>
        <div class="progress mb-2" style="height:20px"><div class="progress-bar progress-bar-striped progress-bar-animated${ev.stalled ? ' bg-warning' : ''}" style="width:${pct}%">${pct}%</div></div>
        <div class="small text-muted"><i class="bi bi-arrow-right-short"></i>${escHtml(ev.progress_detail || '')}</div>
        <div class="small text-muted">last update ${_fmtElapsed(ev.heartbeat_at)} ago</div>${stalled}`;
      return;
    }
    stop();
    const cls = ev.status === 'success' ? 'success' : ev.status === 'partial' ? 'warning' : 'danger';
    let h = `<div class="alert alert-${cls}">Status: <strong>${escHtml(String(ev.status).toUpperCase())}</strong> &mdash; ${ev.files_uploaded || 0} objects, ${(ev.bytes || 0).toLocaleString()} B</div>`;
    if (ev.error_message) h += `<div class="text-danger small mb-1">${escHtml(ev.error_message)}</div>`;
    (ev.error_detail || []).forEach(d => h += `<div class="small ${d.stage === 'skip' ? 'text-muted' : 'text-danger'}">[${escHtml(d.stage || '?')}] ${d.run_id ? 'run ' + d.run_id + ' ' : ''}${escHtml(d.host || '')}: ${escHtml(d.message || '')}</div>`);
    body.innerHTML = h;
    document.getElementById('gcs-modal-footer').innerHTML = '<button class="btn btn-secondary" data-bs-dismiss="modal">Close</button>';
    await _gcsChanged();
  };
  tick();
  _progressTimer = setInterval(tick, 2000);
}

async function openValidateModal(kind, id) {
  _gcsModal(`Validate transfer &mdash; ${kind} #${id}`,
            '<div class="text-muted">Checking bucket contents&hellip;</div>',
            '<button class="btn btn-secondary" data-bs-dismiss="modal">Close</button>');
  let res;
  try {
    res = await API.post('/api/export/validate', kind === 'batch' ? { batch_id: id } : { run_id: id });
  } catch (e) {
    document.getElementById('gcs-modal-body').innerHTML = `<div class="alert alert-danger mb-0">${escHtml(e.message)}</div>`;
    return;
  }
  let h = res.ok
    ? '<div class="alert alert-success"><i class="bi bi-patch-check me-1"></i>Everything accounted for &mdash; all expected files, manifests and completion markers are in the bucket.</div>'
    : '<div class="alert alert-warning">Problems found &mdash; see below.</div>';
  (res.runs || []).forEach(r => {
    h += `<div class="mt-2"><strong>Run ${r.run_id}</strong> ${r.ok ? '<span class="badge bg-success">ok</span>' : '<span class="badge bg-danger">issues</span>'}</div>`;
    (r.plan_warnings || []).forEach(w => h += `<div class="text-warning small">warn: ${escHtml(w)}</div>`);
    (r.plan_errors || []).forEach(e => h += `<div class="text-danger small">error: ${escHtml(e)}</div>`);
    if ((r.hosts || []).length) {
      h += '<table class="table table-sm small mb-1"><thead><tr><th>host</th><th>expected</th><th>in bucket</th><th>missing</th><th>manifest</th><th>complete</th></tr></thead><tbody>';
      r.hosts.forEach(hh => {
        h += `<tr class="${hh.ok ? '' : 'table-warning'}"><td>${escHtml(hh.host)}</td><td>${hh.expected}</td><td>${hh.present}</td><td>${hh.missing_count}</td><td>${hh.manifest_ok ? 'ok' : 'MISSING'}</td><td>${hh.complete_marker_ok ? 'ok' : 'MISSING'}</td></tr>`;
        (hh.missing || []).forEach(m => h += `<tr class="table-danger"><td colspan="6" class="small">missing: <code>${escHtml(m)}</code></td></tr>`);
      });
      h += '</tbody></table>';
    }
  });
  document.getElementById('gcs-modal-body').innerHTML = h;
  if (res.ok && window.gcsExportValidated) window.gcsExportValidated(kind, id, res);
}

async function openHistoryModal(kind, id) {
  _gcsModal(`Export history &mdash; ${kind} #${id}`,
            '<div class="text-muted">Loading&hellip;</div>',
            '<button class="btn btn-secondary" data-bs-dismiss="modal">Close</button>');
  let rows;
  try {
    rows = await API.get(`/api/export/events?${kind === 'batch' ? 'batch_id' : 'run_id'}=${id}`);
  } catch (e) {
    document.getElementById('gcs-modal-body').innerHTML = `<div class="alert alert-danger mb-0">${escHtml(e.message)}</div>`;
    return;
  }
  if (!rows.length) {
    document.getElementById('gcs-modal-body').innerHTML = '<div class="text-muted">No export attempts recorded yet.</div>';
    return;
  }
  let h = '';
  rows.forEach(ev => {
    const cls = ev.status === 'success' ? 'success' : ['partial', 'interrupted'].includes(ev.status) ? 'warning text-dark' : ev.status === 'dry_run' ? 'info text-dark' : ev.status === 'running' ? 'primary' : 'danger';
    const prog = ev.status === 'running' ? ` <small>${ev.progress_done || 0}/${ev.progress_total || '?'}${ev.stalled ? ' &mdash; <strong>stalled</strong>' : ''} &middot; ${escHtml(ev.progress_detail || '')}</small>` : '';
    h += `<div class="border-bottom py-2">
      <span class="badge bg-${cls}">${escHtml(ev.status)}</span>${prog}
      ${ev.forced ? '<span class="badge bg-dark ms-1">forced</span>' : ''}
      <small class="text-muted ms-2">${fmtDate(ev.completed_at)} &middot; by ${escHtml(ev.triggered_by || '?')}</small>
      <small class="ms-2">${ev.files_uploaded} objects, ${(ev.bytes || 0).toLocaleString()} B</small>
      ${ev.error_message ? `<div class="text-danger small mt-1">${escHtml(ev.error_message)}</div>` : ''}
      ${(ev.error_detail || []).map(d => `<div class="small ${d.stage === 'skip' ? 'text-muted' : 'text-danger'}">[${escHtml(d.stage || '?')}] ${d.run_id ? 'run ' + d.run_id + ' ' : ''}${escHtml(d.host || '')}: ${escHtml(d.message || '')}</div>`).join('')}
    </div>`;
  });
  document.getElementById('gcs-modal-body').innerHTML = h;
}
