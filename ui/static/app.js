/* QA Harness UI — plain JS, no framework, no build step. */

const state = {
  health: null,
  settings: null,
  integrations: null,
  projects: null,
  projectId: '',
  editingProject: null,
  ticket: null,
  evidence: [],
  runs: [],
  current: null,
  currentRun: null,
  kind: 'url',
  mode: 'ai',
  device: 'desktop',
  platform: 'web',
  native: null,
  openStage: null,
  openArtifact: null,
  pollTimer: null,
};

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

const esc = (value) => String(value ?? '')
  .replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')
  .replace(/"/g, '&quot;').replace(/'/g, '&#39;');

async function api(path, options = {}) {
  const response = await fetch(path, {
    headers: { 'Content-Type': 'application/json' },
    ...options,
  });
  const data = await response.json().catch(() => ({}));
  if (!response.ok) throw new Error(data.error || `request failed (${response.status})`);
  return data;
}

/* ── boot ─────────────────────────────────────────────────────────────── */

async function boot() {
  const params = new URLSearchParams(location.search);
  applyTheme(params.get('theme') || localStorage.getItem('qa-theme') || 'dark');
  wire();
  try {
    state.health = await api('/api/health');
    state.settings = await api('/api/settings');
  } catch (error) {
    console.error(error);
  }
  state.integrations = (state.health && state.health.integrations)
    || await api('/api/integrations').catch(() => null);
  state.projects = await api('/api/projects').catch(() => null);
  renderHealth();
  renderSettings();
  renderIntegrations();
  renderProjects();
  renderTicketTab();
  renderDevices();
  await loadRuns();
  const deep = location.hash.match(/^#\/run\/([\w.-]+)(?:\/([\w-]+))?/);
  if (deep) {
    await selectRun(deep[1]);
    if (deep[2]) await toggleStage(deep[2]);
  }
  if (location.hash === '#settings') openDrawer(true);
}

function syncHash() {
  const stage = state.openStage ? `/${state.openStage}` : '';
  const next = state.current ? `#/run/${state.current}${stage}` : '';
  if (next && location.hash !== next) history.replaceState(null, '', next);
}

function wire() {
  $$('.tab').forEach((tab) => tab.addEventListener('click', () => switchKind(tab.dataset.kind)));

  $$('.seg').forEach((seg) => seg.addEventListener('click', () => {
    state.mode = seg.dataset.mode;
    $$('.seg').forEach((s) => s.classList.toggle('active', s === seg));
    $('#modeHint').textContent = state.mode === 'ai'
      ? 'Each stage runs its built-in rules, then the configured model reasons over it.'
      : 'Only the harness rules run — no model calls. Useful to see the raw pipeline.';
  }));

  $('#runForm').addEventListener('submit', startRun);
  $('#themeBtn').addEventListener('click', () => {
    const next = document.documentElement.dataset.theme === 'dark' ? 'light' : 'dark';
    applyTheme(next);
    localStorage.setItem('qa-theme', next);
  });
  $('#settingsBtn').addEventListener('click', () => openDrawer(true));
  $('#drawerClose').addEventListener('click', () => openDrawer(false));
  $('#drawerBackdrop').addEventListener('click', () => openDrawer(false));
  $('#settingsForm').addEventListener('submit', saveSettings);
  $('#providerSelect').addEventListener('change', showProviderFields);
  $('#clickupConnect').addEventListener('click', () => connectIntegration('clickup'));
  $('#jiraConnect').addEventListener('click', () => connectIntegration('jira'));
  $('#clickupRevoke').addEventListener('click', () => revokeIntegration('clickup'));
  $('#jiraRevoke').addEventListener('click', () => revokeIntegration('jira'));
  $('#fetchTicketBtn').addEventListener('click', fetchTicket);
  $('#projSave').addEventListener('click', saveProject);
  $('#projReset').addEventListener('click', () => resetProjectForm());
  $('#projectSelect').addEventListener('change', () => {
    state.projectId = $('#projectSelect').value;
  });
  $('#deviceSelect').addEventListener('change', () => {
    state.device = $('#deviceSelect').value;
    renderDevices();
  });
  $$('#platformSwitch .seg').forEach((seg) => seg.addEventListener('click', () => {
    if (seg.dataset.platform === 'android' && !(state.native && state.native.ready)) return;
    state.platform = seg.dataset.platform;
    renderDevices();
  }));
  $('#ticketProvider').addEventListener('change', () => {
    state.ticket = null;
    renderTicketPreview();
  });
}

function switchKind(kind) {
  if (kind === 'ticket' && !(state.integrations && state.integrations.any_connected)) return;
  state.kind = kind;
  $$('.tab').forEach((tab) => tab.classList.toggle('active', tab.dataset.kind === kind));
  $$('.field[data-kind]').forEach((field) => {
    field.hidden = field.dataset.kind !== kind;
  });
}

function applyTheme(theme) {
  document.documentElement.dataset.theme = theme;
}

function openDrawer(open) {
  $('#drawer').hidden = !open;
  $('#drawerBackdrop').hidden = !open;
}

/* ── health + settings ────────────────────────────────────────────────── */

function renderHealth() {
  const h = state.health;
  if (!h) return;
  const chips = [];
  let label = 'no model (demo)';
  let cls = 'warn';
  if (h.provider === 'openrouter') {
    const chain = (state.settings && state.settings.chain && state.settings.chain.models) || [];
    label = 'openrouter · ' + (chain[0] || h.model || 'free models') + (chain.length > 1 ? ` +${chain.length - 1}` : '');
    cls = 'ok';
  } else if (h.provider === 'openai-compatible') {
    label = h.model || 'custom endpoint';
    cls = 'ok';
  } else if (h.provider_reason === 'no_key') {
    label = 'no OpenRouter key yet';
  }
  chips.push(`<span class="chip ${cls}"><span class="dot"></span>${esc(label)}</span>`);
  chips.push(`<span class="chip ${h.execution_ready ? 'ok' : 'warn'}"><span class="dot"></span>${
    h.execution_ready ? 'playwright ready' : 'playwright not installed'}</span>`);
  if (h.browser) chips.push(`<span class="chip ok"><span class="dot"></span>${esc(h.browser)}</span>`);
  chips.push(`<span class="chip ${h.k6 ? 'ok' : ''}"><span class="dot"></span>${h.k6 ? 'k6' : 'no k6'}</span>`);
  const tls = h.tls || {};
  if (tls.ok === false) {
    chips.push(`<span class="chip bad" title="${esc(tls.fix || '')}">⚠ no CA certificates</span>`);
  }
  renderTlsBanner(tls);
  const native = h.native || { ready: false, reason: '' };
  chips.push(`<span class="chip ${native.ready ? 'ok' : 'muted'}" title="${esc(native.reason || '')}">${
    native.ready ? '<span class="dot"></span>android device ready' : '<span class="dot"></span>no android device'}</span>`);
  const providers = (state.integrations && state.integrations.providers)
    || (h.integrations && h.integrations.providers) || {};
  Object.keys(providers).forEach((name) => {
    const info = providers[name];
    chips.push(`<span class="chip ${info.connected ? 'ok' : 'muted'}" title="${
      esc(info.connected ? (info.account || 'connected') : 'not connected')}"><span class="dot"></span>${
      esc(info.label || name)} ${info.connected ? 'connected' : 'not connected'}</span>`);
  });
  $('#healthChips').innerHTML = chips.join('');
}

function renderTlsBanner(tls) {
  const banner = document.getElementById('tlsBanner');
  if (!banner) return;
  if (tls && tls.ok === false) {
    banner.hidden = false;
    const fix = String(tls.fix || '').replace(/^This Python has no CA certificates\.\s*/, '');
    banner.innerHTML = `<strong>This Python has no CA certificates.</strong>
      Every https request fails with CERTIFICATE_VERIFY_FAILED, so site intake, the model
      calls and the execution stage all fail and a run finishes with nothing usable.
      <span class="tls-fix">${esc(fix)}</span>`;
  } else {
    banner.hidden = true;
  }
}

function renderSettings() {
  const s = state.settings || {};
  $('#providerSelect').value = s.provider || 'openrouter';
  $('#baseUrlInput').value = s.base_url || '';
  $('#modelInput').value = s.model || '';
  $('#pinnedInput').value = s.model || '';
  $('#localBaseInput').value = s.local_base_url || '';
  $('#localModelInput').value = s.local_model || '';
  $('#tempInput').value = s.temperature ?? 0.3;
  $('#apiKeyInput').value = '';
  const source = s.api_key_source || 'none';
  $('#keyState').textContent = s.api_key_set
    ? `set · from ${source}`
    : 'not set — runs use the noop model until it is';
  const chain = (s.chain && s.chain.models) || [];
  const local = (s.chain && s.chain.local) || '';
  $('#chainState').textContent = chain.length ? `${chain.length} models` : 'not resolved yet';
  $('#chainList').innerHTML = chain.map((m) => `<li>${esc(m)}</li>`).join('')
    + (local ? `<li class="local">${esc(local)} <span class="opt">local fallback</span></li>` : '');
  showProviderFields();
}

function showProviderFields() {
  const provider = $('#providerSelect').value;
  $$('.group[data-provider]').forEach((group) => {
    group.hidden = group.dataset.provider !== provider;
  });
}

function integrationError(message) {
  const error = $('#intError');
  if (!error) return;
  error.textContent = message || '';
  error.hidden = !message;
}

function renderIntegrations() {
  const ints = state.integrations || { providers: {}, active: '', any_connected: false };
  const providers = ints.providers || {};

  const paint = (name) => {
    const info = providers[name] || { connected: false, label: name };
    const badge = $(`#${name}State`);
    if (badge) {
      badge.className = `int-state ${info.connected ? 'ok' : ''}`;
      const detail = [info.account, info.site].filter(Boolean).join(' · ');
      badge.innerHTML = `<span class="dot"></span>${info.connected ? 'connected' : 'not connected'}${
        info.connected && detail ? ` <span class="int-account">${esc(detail)}</span>` : ''}`;
    }
    const revoke = $(`#${name}Revoke`);
    if (revoke) revoke.hidden = !info.connected;
    const connect = $(`#${name}Connect`);
    if (connect) connect.textContent = info.connected ? 'Replace token' : 'Connect';
    return info;
  };

  const clickup = paint('clickup');
  const jira = paint('jira');
  const summary = [];
  if (clickup.connected) summary.push('ClickUp connected');
  if (jira.connected) summary.push('Jira connected');
  $('#intSummary').textContent = summary.length ? summary.join(' · ') : 'nothing connected';

  if (jira.connected) {
    if (!$('#jiraSite').value) $('#jiraSite').value = jira.site || '';
    if (!$('#jiraEmail').value) $('#jiraEmail').value = jira.email || '';
  }

  const connected = ['clickup', 'jira'].filter((name) => (providers[name] || {}).connected);
  $('#activeProviderField').hidden = connected.length < 2;
  $('#activeSwitch').innerHTML = connected.map((name) => `
    <button type="button" class="seg ${ints.active === name ? 'active' : ''}" data-active="${esc(name)}">
      ${esc((providers[name] || {}).label || name)}</button>`).join('');
  $$('#activeSwitch .seg').forEach((seg) => seg.addEventListener('click', () => setActiveProvider(seg.dataset.active)));
}

async function connectIntegration(provider) {
  integrationError('');
  const button = $(`#${provider}Connect`);
  const label = button.textContent;
  button.disabled = true;
  button.textContent = 'Checking…';
  try {
    const payload = provider === 'clickup'
      ? { token: $('#clickupToken').value.trim() }
      : {
        site: $('#jiraSite').value.trim(),
        email: $('#jiraEmail').value.trim(),
        token: $('#jiraToken').value.trim(),
      };
    state.integrations = await api(`/api/integrations/${provider}`, {
      method: 'POST', body: JSON.stringify(payload),
    });
    if (provider === 'clickup') $('#clickupToken').value = '';
    else $('#jiraToken').value = '';
    renderIntegrations();
    renderTicketTab();
    renderHealth();
  } catch (error) {
    integrationError(error.message);
  } finally {
    button.disabled = false;
    button.textContent = $(`#${provider}Revoke`).hidden ? 'Connect' : 'Replace token';
  }
}

async function revokeIntegration(provider) {
  integrationError('');
  const name = provider === 'clickup' ? 'ClickUp' : 'Jira';
  if (!confirm(`Revoke ${name}? The token is deleted from this machine.`)) return;
  try {
    state.integrations = await api('/api/integrations/revoke', {
      method: 'POST', body: JSON.stringify({ provider }),
    });
    renderIntegrations();
    renderTicketTab();
    renderHealth();
    if (state.kind === 'ticket' && !state.integrations.any_connected) switchKind('url');
  } catch (error) {
    integrationError(error.message);
  }
}

async function setActiveProvider(provider) {
  integrationError('');
  try {
    state.integrations = await api('/api/integrations/active', {
      method: 'POST', body: JSON.stringify({ provider }),
    });
    renderIntegrations();
    renderTicketTab();
  } catch (error) {
    integrationError(error.message);
  }
}

function projectError(message) {
  const error = $('#projError');
  if (!error) return;
  error.textContent = message || '';
  error.hidden = !message;
}

function renderProjects() {
  const data = state.projects || { projects: [], active: '', encryption: '' };
  const projects = data.projects || [];
  const select = $('#projectSelect');
  if (select) {
    select.innerHTML = '<option value="">No project — ad-hoc run</option>'
      + projects.map((p) => `<option value="${esc(p.id)}">${esc(p.name)}</option>`).join('');
    select.value = state.projectId || data.active || '';
    state.projectId = select.value;
  }
  const list = $('#projectList');
  if (list) {
    list.innerHTML = projects.length ? projects.map((p) => `
      <div class="project-row ${data.active === p.id ? 'active' : ''}">
        <div class="project-main">
          <span class="project-name">${esc(p.name)}</span>
          <span class="project-url">${esc(p.base_url || 'no base URL')}</span>
          <span class="project-badges">
            <span class="chip ${p.has_credentials ? 'ok' : 'muted'}"><span class="dot"></span>${
              p.has_credentials ? 'credentials saved' : 'no credentials'}</span>
            ${p.needs_login ? '<span class="chip warn"><span class="dot"></span>login required</span>' : ''}
          </span>
        </div>
        <div class="project-actions">
          <button class="ghost small" data-use="${esc(p.id)}">${data.active === p.id ? 'in use' : 'use'}</button>
          <button class="ghost small" data-edit="${esc(p.id)}">edit</button>
          <button class="ghost small" data-del="${esc(p.id)}">delete</button>
        </div>
      </div>`).join('') : '<p class="hint">No projects yet. A run without one works, it just has no saved login.</p>';
    $$('#projectList [data-use]').forEach((b) => b.addEventListener('click', () => setActiveProject(b.dataset.use)));
    $$('#projectList [data-del]').forEach((b) => b.addEventListener('click', () => deleteProject(b.dataset.del)));
    $$('#projectList [data-edit]').forEach((b) => b.addEventListener('click', () => editProject(b.dataset.edit)));
  }
  $('#projSummary').textContent = projects.length
    ? `${projects.length} project${projects.length === 1 ? '' : 's'} · encrypted with ${data.encryption || 'unknown'}`
    : 'none yet';
}

function resetProjectForm() {
  state.editingProject = null;
  $('#projName').value = '';
  $('#projBase').value = '';
  $('#projUser').value = '';
  $('#projSecret').value = '';
  $('#projAuth').value = 'password';
  $('#projectFormTitle').textContent = 'Add a project';
  $('#projReset').hidden = true;
  projectError('');
}

function editProject(id) {
  const project = ((state.projects || {}).projects || []).find((p) => p.id === id);
  if (!project) return;
  state.editingProject = id;
  $('#projName').value = project.name || '';
  $('#projBase').value = project.base_url || '';
  $('#projUser').value = '';
  $('#projSecret').value = '';
  $('#projAuth').value = project.auth || 'password';
  $('#projectFormTitle').textContent = `Edit ${project.name}`;
  $('#projReset').hidden = false;
  projectError('');
}

async function saveProject() {
  projectError('');
  const payload = {
    name: $('#projName').value.trim(),
    base_url: $('#projBase').value.trim(),
    username: $('#projUser').value.trim(),
    secret: $('#projSecret').value,
    auth: $('#projAuth').value,
  };
  if (state.editingProject) payload.id = state.editingProject;
  try {
    state.projects = await api('/api/projects/create', { method: 'POST', body: JSON.stringify(payload) });
    resetProjectForm();
    renderProjects();
  } catch (error) {
    projectError(error.message);
  }
}

async function deleteProject(id) {
  if (!confirm('Delete this project? Its saved credentials are deleted with it.')) return;
  try {
    state.projects = await api('/api/projects/delete', { method: 'POST', body: JSON.stringify({ id }) });
    renderProjects();
  } catch (error) {
    projectError(error.message);
  }
}

async function setActiveProject(id) {
  try {
    state.projects = await api('/api/projects/active', { method: 'POST', body: JSON.stringify({ id }) });
    state.projectId = (state.projects || {}).active || '';
    renderProjects();
  } catch (error) {
    projectError(error.message);
  }
}

function renderDevices() {
  const settings = state.settings || {};
  const devices = settings.devices || [{ id: 'desktop', label: 'Desktop (1280x720)' }];
  const native = (state.health && state.health.native) || state.native || { ready: false, reason: '' };
  state.native = native;

  const select = $('#deviceSelect');
  if (select && !select.options.length) {
    select.innerHTML = devices.map((d) => `<option value="${esc(d.id)}">${esc(d.label)}</option>`).join('');
    select.value = state.device;
  }
  if (select) {
    select.disabled = state.platform === 'android';
    select.value = state.device;
  }

  const nativeBtn = $('#nativeBtn');
  if (nativeBtn) {
    nativeBtn.disabled = !native.ready;
    nativeBtn.title = native.ready ? 'Run on the Android device adb can see' : (native.reason || '');
  }
  $$('#platformSwitch .seg').forEach((seg) => {
    seg.classList.toggle('active', seg.dataset.platform === state.platform);
  });
  const hint = $('#deviceHint');
  if (hint) {
    if (state.platform === 'android') {
      hint.textContent = native.ready
        ? `Native run on the Android device adb can see (${(native.devices || []).join(', ')}).`
        : `Android native is not available here: ${native.reason}`;
    } else if (state.device !== 'desktop') {
      hint.textContent = 'Mobile web: same Playwright engine, a phone viewport and user agent. '
        + 'The intake reads the page the way the phone would.';
    } else {
      hint.textContent = 'The same engine with a phone viewport and a phone user agent.';
    }
  }
}

function renderTicketTab() {
  const ints = state.integrations || {};
  const providers = ints.providers || {};
  const connected = ['clickup', 'jira'].filter((name) => (providers[name] || {}).connected);
  const tab = $('#ticketTab');
  tab.hidden = connected.length === 0;
  if (!connected.length) {
    if (state.kind === 'ticket') switchKind('url');
    state.ticket = null;
    renderTicketPreview();
    return;
  }
  $('#ticketProvider').innerHTML = connected.map((name) => `
    <option value="${esc(name)}" ${ints.active === name ? 'selected' : ''}>${
      esc((providers[name] || {}).label || name)}</option>`).join('');
  $('#ticketProvider').hidden = connected.length < 2;
  if (!['url', 'story', 'ticket'].includes(state.kind)) switchKind('url');
}

async function fetchTicket() {
  const error = $('#formError');
  error.hidden = true;
  const provider = $('#ticketProvider').value || 'clickup';
  const id = $('#ticketIdInput').value.trim();
  if (!id) {
    error.textContent = 'Paste a ticket id first.';
    error.hidden = false;
    return;
  }
  const button = $('#fetchTicketBtn');
  button.disabled = true;
  button.textContent = 'Fetching…';
  try {
    const data = await api(`/api/ticket?provider=${encodeURIComponent(provider)}&id=${encodeURIComponent(id)}`);
    state.ticket = data.ticket;
    renderTicketPreview();
  } catch (err) {
    state.ticket = null;
    renderTicketPreview();
    error.textContent = err.message;
    error.hidden = false;
  } finally {
    button.disabled = false;
    button.textContent = 'Fetch ticket';
  }
}

function renderTicketPreview() {
  const box = $('#ticketPreview');
  const ticket = state.ticket;
  if (!ticket) {
    box.hidden = true;
    box.innerHTML = '';
    return;
  }
  const source = ticket.provider === 'jira' ? 'Jira' : 'ClickUp';
  box.hidden = false;
  box.innerHTML = `
    <div class="ticket-head">
      <span class="ticket-id">${esc(source)} ${esc(ticket.id)}</span>
      ${ticket.status ? `<span class="pill">${esc(ticket.status)}</span>` : ''}
      ${ticket.list ? `<span class="ticket-where">${esc(ticket.list)}</span>` : ''}
    </div>
    <p class="ticket-title">${esc(ticket.title)}</p>
    ${ticket.description ? `<pre class="ticket-body">${esc(ticket.description.slice(0, 900))}</pre>` : ''}
    ${ticket.acceptance
      ? `<div class="ticket-ac"><b>Acceptance criteria</b><pre>${esc(ticket.acceptance.slice(0, 700))}</pre></div>`
      : '<p class="hint">This ticket carries no acceptance criteria — the harness will write them from the description.</p>'}
    ${ticket.url ? `<a class="ticket-link" href="${esc(ticket.url)}" target="_blank" rel="noopener">Open in ${esc(source)}</a>` : ''}
  `;
}

async function saveSettings(event) {
  event.preventDefault();
  const payload = {
    provider: $('#providerSelect').value,
    base_url: $('#baseUrlInput').value,
    model: $('#pinnedInput').value || $('#modelInput').value,
    local_base_url: $('#localBaseInput').value,
    local_model: $('#localModelInput').value,
    temperature: Number($('#tempInput').value || 0.3),
  };
  const key = $('#apiKeyInput').value.trim();
  if (key) payload.api_key = key;
  try {
    state.settings = await api('/api/settings', { method: 'POST', body: JSON.stringify(payload) });
    state.health = await api('/api/health');
    renderSettings();
    renderHealth();
    openDrawer(false);
  } catch (error) {
    alert(error.message);
  }
}

/* ── runs ─────────────────────────────────────────────────────────────── */

async function loadRuns() {
  try {
    const data = await api('/api/runs');
    state.runs = data.runs || [];
  } catch (error) {
    state.runs = [];
  }
  renderRunList();
}

function renderRunList() {
  const list = $('#runList');
  if (!state.runs.length) {
    list.innerHTML = '<li class="empty">No runs yet.</li>';
    return;
  }
  list.innerHTML = state.runs.map((run) => `
    <li>
      <button data-id="${esc(run.id)}" class="${run.id === state.current ? 'active' : ''}">
        <span class="label">${esc(run.label)}</span>
        <span class="meta">
          <span>${esc(run.mode === 'ai' ? 'AI-assisted' : 'deterministic')}</span>
          <span>${esc(statusWord(run.status))}</span>
          <span>${esc((run.created_at || '').replace('T', ' ').replace('Z', ''))}</span>
        </span>
      </button>
    </li>`).join('');
  $$('#runList button').forEach((button) => button.addEventListener('click', () => selectRun(button.dataset.id)));
}

async function startRun(event) {
  event.preventDefault();
  const error = $('#formError');
  error.hidden = true;
  const payload = { kind: state.kind, mode: state.mode,
    device: state.device, platform: state.platform,
    project_id: $('#projectSelect') ? $('#projectSelect').value : '' };

  if (state.kind === 'ticket') {
    payload.provider = $('#ticketProvider').value;
    payload.ticket_id = $('#ticketIdInput').value.trim();
    payload.url = $('#ticketUrlInput').value.trim();
    if (!payload.ticket_id) {
      error.textContent = 'Paste a ticket id first.';
      error.hidden = false;
      return;
    }
  } else if (state.kind === 'url') {
    payload.url = $('#urlInput').value.trim();
  } else {
    payload.title = $('#titleInput').value.trim();
    payload.story = $('#storyInput').value.trim();
    payload.acceptance = $('#acceptanceInput').value.trim();
    payload.url = $('#storyUrlInput').value.trim();
  }

  const button = $('#startBtn');
  button.disabled = true;
  button.textContent = 'Starting…';
  try {
    const data = await api('/api/runs', { method: 'POST', body: JSON.stringify(payload) });
    state.current = data.id;
    state.currentRun = data.run;
    state.openStage = null;
    await loadRuns();
    renderRun();
    poll();
  } catch (err) {
    error.textContent = err.message;
    error.hidden = false;
  } finally {
    button.disabled = false;
    button.textContent = 'Run the harness';
  }
}

async function loadEvidence(runId) {
  try {
    const data = await api(`/api/runs/${runId}/evidence`);
    state.evidence = data.items || [];
  } catch (error) {
    state.evidence = [];
  }
}

async function selectRun(id) {
  state.current = id;
  state.openStage = null;
  state.openArtifact = null;
  try {
    state.currentRun = await api(`/api/runs/${id}`);
  } catch (error) {
    state.currentRun = null;
  }
  await loadEvidence(id);
  renderRunList();
  renderRun();
  syncHash();
  poll();
}

function poll() {
  clearInterval(state.pollTimer);
  const status = state.currentRun?.status;
  if (!['queued', 'intake', 'exploring', 'running', 'awaiting_credentials'].includes(status)) return;
  state.pollTimer = setInterval(async () => {
    if (!state.current) return;
    try {
      state.currentRun = await api(`/api/runs/${state.current}`);
    } catch (error) {
      return;
    }
    await loadEvidence(state.current);
    // A panel he is typing into must not be rebuilt under him: while the run waits
    // for a sign-in, only a change of status is worth a re-render.
    const waiting = state.currentRun && state.currentRun.status === 'awaiting_credentials';
    if (waiting && state.lastPolledStatus === 'awaiting_credentials') {
      state.lastPolledStatus = 'awaiting_credentials';
      return;
    }
    state.lastPolledStatus = state.currentRun ? state.currentRun.status : '';
    renderRun();
    if (!['queued', 'intake', 'exploring', 'running', 'awaiting_credentials'].includes(state.currentRun.status)) {
      clearInterval(state.pollTimer);
      loadRuns();
    }
  }, 1200);
}

/* ── render the run ───────────────────────────────────────────────────── */

function statusWord(status) {
  return ({
    queued: 'queued', intake: 'reading site', exploring: 'exploring the site', running: 'running',
    awaiting_confirmation: 'waiting on you',
    awaiting_credentials: 'waiting on a sign-in', interrupted: 'interrupted', done: 'done',
    stopped: 'stopped',
    failed: 'failed', completed: 'completed', blocked: 'blocked',
    skipped: 'skipped', pending: 'pending', in_progress: 'running',
  })[status] || status || '';
}

function renderRun() {
  const run = state.currentRun;
  if (!run) return;
  $('#placeholder').hidden = true;
  const view = $('#runView');
  view.hidden = false;

  const title = run.kind === 'url' ? run.input.url : (run.input.title || 'User story run');
  const sub = run.kind === 'url'
    ? `${run.story_id} · project ${run.project}`
    : `${run.story_id} · project ${run.project}`;

  const provider = run.provider || {};
  let providerText = 'no model (demo)';
  if (provider.provider === 'openrouter') {
    const chain = (provider.models || []).slice();
    if (provider.local) chain.push(provider.local + ' (local)');
    providerText = chain.length
      ? `chain: ${chain.slice(0, 3).join(' → ')}${chain.length > 3 ? ` → +${chain.length - 3}` : ''}`
      : 'openrouter';
  } else if (provider.provider === 'openai-compatible') {
    providerText = provider.model || 'custom endpoint';
  }

  const project = run.project_ref || null;
  const login = run.login || null;
  const loginNotice = login && login.reason
    ? `<div class="notice ${login.ok ? 'ok' : 'warn'}">Sign-in: ${esc(login.reason)}</div>`
    : (run.needs_login && !(project && project.secret)
      ? `<div class="notice warn">This site has a login form and the run has no credentials for it,
         so anything behind the login is out of reach. Add the project's test credentials and run again.</div>`
      : '');
  const notice = provider.reason === 'no_key'
    ? `<div class="notice">No OpenRouter key yet — this run used the built-in noop model.
         Add the key in Settings (or drop it in <code>ui/openrouter.key</code>) and run again.</div>`
    : (provider.reason === 'no_models'
      ? `<div class="notice">OpenRouter's free model list could not be read — this run used the noop model.</div>`
      : '');

  const parts = [];
  parts.push(`
    <header class="runhead">
      <div class="runhead-top">
        <div>
          <h2>${esc(title)}</h2>
          <p class="sub">${esc(sub)}</p>
        </div>
        <div class="runhead-actions">
          <button class="ghost" id="downloadBtn">Download artifacts</button>
          ${['queued', 'intake', 'running'].includes(run.status)
            ? '<button class="ghost" id="stopBtn">Stop</button>' : ''}
          ${run.status === 'interrupted'
            ? '<button class="primary small" id="resumeBtn">Resume this run</button>' : ''}
        </div>
      </div>
      <div class="meta-row">
        <span class="pill ${esc(run.status)}"><span class="dot"></span>${esc(statusWord(run.status))}</span>
        <span class="pill">${esc(run.mode === 'ai' ? 'AI-assisted' : 'deterministic')}</span>
        <span class="pill" title="${esc(providerText)}">${esc(providerText)}</span>
        ${run.input && run.input.ticket ? `<span class="pill ticket" title="${esc(run.input.ticket.title || '')}">${
          esc((run.input.ticket.provider === 'jira' ? 'Jira' : 'ClickUp') + ' ' + run.input.ticket.id)}</span>` : ''}
        ${project ? `<span class="pill ticket">${esc(project.name)}</span>` : ''}
        ${integrationPills(run)}
        ${run.input && run.input.device && run.input.device !== 'desktop'
          ? `<span class="pill">${esc(((state.settings && state.settings.devices) || [])
              .find((d) => d.id === run.input.device)?.label || run.input.device)}</span>` : ''}
        ${run.input && run.input.platform === 'android' ? '<span class="pill">android native</span>' : ''}
        <span class="pill">${esc(run.stages.filter((s) => s.status === 'completed').length)}/${esc(run.stages.length || 14)} stages</span>
      </div>
      ${notice}
      ${loginNotice}
    </header>`);

  if (run.credential_request && run.status === 'awaiting_credentials') {
    parts.push(renderCredentialRequest(run));
  }
  if (run.intake) parts.push(renderIntake(run));
  if (run.crawl) parts.push(renderExploration(run));
  if (run.coverage) parts.push(renderCoverage(run));
  if (run.stages?.length) parts.push(renderStages(run));
  parts.push(renderEvidence());
  if (run.final_report) parts.push(renderReport(run));
  if (run.log?.length) parts.push(`
    <details class="log">
      <summary>Run log</summary>
      <pre>${esc(run.log.join('\n'))}</pre>
    </details>`);

  view.innerHTML = `<div class="runview">${parts.join('')}</div>`;

  $('#downloadBtn').addEventListener('click', () => {
    window.location.href = `/api/runs/${run.id}/download`;
  });
  const resume = $('#resumeBtn');
  if (resume) resume.addEventListener('click', async () => {
    await api(`/api/runs/${run.id}/resume`, { method: 'POST' }).catch(() => {});
    state.currentRun = await api(`/api/runs/${run.id}`);
    renderRun();
    poll();
  });
  const stop = $('#stopBtn');
  if (stop) stop.addEventListener('click', async () => {
    await api(`/api/runs/${run.id}/stop`, { method: 'POST' }).catch(() => {});
  });
  const cont = $('#continueBtn');
  if (cont) cont.addEventListener('click', async () => {
    await api(`/api/runs/${run.id}/continue`, { method: 'POST' }).catch(() => {});
    poll();
  });
  const credAdd = $('#credAddField');
  if (credAdd) credAdd.addEventListener('click', () => {
    const holder = document.querySelector('.cred-fields');
    if (!holder) return;
    const index = holder.querySelectorAll('.cred-row').length;
    holder.insertAdjacentHTML('beforeend', credRow({ key: '', label: '', widget: 'text' }, index));
    const added = holder.querySelector('.cred-row:last-child .cred-label');
    if (added) added.focus();
  });
  const credGo = $('#credGo');
  if (credGo) credGo.addEventListener('click', async () => {
    const error = $('#credError');
    error.hidden = true;
    const fields = collectCredFields();
    if (!Object.keys(fields).length) {
      error.textContent = 'Fill in at least one field.';
      error.hidden = false;
      return;
    }
    credGo.disabled = true;
    credGo.textContent = 'Signing in…';
    const payload = { fields, screen_code: true };
    try {
      const result = await api(`/api/runs/${run.id}/credentials`, {
        method: 'POST', body: JSON.stringify(payload),
      });
      if (!result.ok) {
        error.textContent = result.reason || 'the sign-in did not take';
        error.hidden = false;
        credGo.disabled = false;
        credGo.textContent = 'Sign in and continue';
        return;
      }
      state.currentRun = await api(`/api/runs/${run.id}`);
      renderRun();
      poll();
    } catch (err) {
      error.textContent = err.message;
      error.hidden = false;
      credGo.disabled = false;
      credGo.textContent = 'Sign in and continue';
    }
  });
  const credSkip = $('#credSkip');
  if (credSkip) credSkip.addEventListener('click', async () => {
    await api(`/api/runs/${run.id}/continue`, { method: 'POST' }).catch(() => {});
    state.currentRun = await api(`/api/runs/${run.id}`);
    renderRun();
    poll();
  });
  $$('.stage-row').forEach((row) => row.addEventListener('click', () => toggleStage(row.dataset.stage)));
}

function integrationPills(run) {
  const live = (state.integrations && state.integrations.providers) || {};
  const recorded = (run.integrations && run.integrations.providers) || {};
  const names = Object.keys(live).length ? Object.keys(live) : Object.keys(recorded);
  return names.map((name) => {
    const info = live[name] || recorded[name] || {};
    return `<span class="pill ${info.connected ? 'int-ok' : 'int-off'}">${
      esc(info.label || name)} ${info.connected ? 'connected' : 'not connected'}</span>`;
  }).join('');
}

function renderIntake(run) {
  const snap = run.intake;
  const ok = snap.ok;
  const headings = (snap.headings || []).slice(0, 6)
    .map((h) => `<li><b>${esc(h.level)}</b> ${esc(h.text)}</li>`).join('');
  return `
    <section class="intake ${ok ? '' : 'bad'}">
      <div class="intake-head">
        <h3>Site intake</h3>
        <span class="status-code">${snap.status_code ? 'HTTP ' + esc(snap.status_code) : 'no response'}</span>
      </div>
      ${ok ? `
        <p class="site-title">${esc(snap.title || '(no title)')}</p>
        ${snap.description ? `<p class="site-desc">${esc(snap.description)}</p>` : ''}
        <div class="facts">
          <span><b>${esc(snap.headings.length)}</b> headings</span>
          <span><b>${esc(snap.links.length)}</b> links</span>
          <span><b>${esc(snap.forms.length)}</b> forms</span>
          <span><b>${esc(snap.images)}</b> images</span>
          <span><b>${esc(snap.elapsed_ms)}</b> ms</span>
          <span>${esc(snap.final_url || snap.url)}</span>
        </div>
        ${headings ? `<ul class="headings">${headings}</ul>` : ''}
      ` : `
        <p class="error-line">${esc(snap.error || 'The site could not be read.')}</p>
        <p class="hint">The story can still be written from the URL alone, but the intake facts will be missing.</p>
        ${run.status === 'awaiting_confirmation'
          ? '<div class="intake-actions"><button class="primary" id="continueBtn" style="width:auto">Continue anyway</button></div>'
          : ''}
      `}
    </section>`;
}

function renderExploration(run) {
  const crawl = run.crawl || {};
  const stories = run.stories || [];
  const pages = crawl.pages || [];
  const rows = pages.map((page) => `
    <tr>
      <td class="mono">${esc(String(page.status ?? ''))}</td>
      <td><span class="page-url">${esc(page.url || '')}</span></td>
      <td>${esc(page.title || '(no title)')}</td>
      <td class="num">${esc(String(page.forms ?? 0))}</td>
      <td class="num">${esc(String(page.links ?? 0))}</td>
    </tr>`).join('');
  const cards = stories.map((story) => `
    <article class="story">
      <div class="story-head">
        <span class="story-id">${esc(story.id)}</span>
        <span class="prio ${esc((story.priority || '').toLowerCase())}">${esc(story.priority)}</span>
        <span class="story-title">${esc(story.title)}</span>
      </div>
      <p class="story-body">${esc(story.story)}</p>
      <ul class="story-ac">${(story.criteria || []).map((c) => `<li>${esc(c)}</li>`).join('')}</ul>
      <p class="story-evidence">Evidence: ${esc(story.evidence)}</p>
    </article>`).join('');
  return `
    <section class="exploration">
      <div class="stages-head">
        <h3>Exploration</h3>
        <span class="count">${pages.length} pages · ${stories.length} derived stories</span>
      </div>
      <p class="hint">A link was enough: the harness followed the site's own links, read the
        forms, and wrote the stories and their criteria from what the pages actually show.</p>
      <table class="pages">
        <thead><tr><th>HTTP</th><th>Page</th><th>Title</th><th>Forms</th><th>Links</th></tr></thead>
        <tbody>${rows}</tbody>
      </table>
      <div class="stories">${cards}</div>
    </section>`;
}

function credFieldRows(req) {
  const fields = ((req && req.form_fields) || []).slice();
  const hasCode = fields.some((field) => field.widget === 'code');
  // A code page usually comes after the identifier, so it is not on this page. Offer
  // it only when the flow says a code is part of it, and say that plainly.
  if (!hasCode && req && /code/i.test(req.asks_for || '')) {
    fields.push({ key: 'code', label: 'One-time code', widget: 'code', placeholder: '' });
  }
  if (fields.length) return fields;
  // Nothing readable on the page: the plainest pair that works anywhere.
  return [
    { key: 'username', label: 'Username or email', widget: 'text', placeholder: '' },
    { key: 'password', label: 'Password', widget: 'password', placeholder: '' },
  ];
}

function credRow(field, index) {
  const widget = field.widget === 'password' ? 'password'
    : field.widget === 'email' ? 'email'
      : field.widget === 'tel' ? 'tel' : 'text';
  const mode = field.widget === 'code' ? ' inputmode="numeric" autocomplete="one-time-code"' : '';
  return `
    <div class="cred-row" data-key="${esc(field.key || 'field-' + index)}">
      <input class="cred-label" type="text" value="${esc(field.label || '')}"
             aria-label="label for this field" spellcheck="false">
      <input class="cred-value" type="${widget}"${mode} autocomplete="off" spellcheck="false"
             placeholder="${esc(field.placeholder || '')}">
    </div>`;
}

function renderCredentialRequest(run) {
  const req = run.credential_request;
  if (!req || run.status !== 'awaiting_credentials') return '';
  const rows = credFieldRows(req);
  return `
    <section class="cred-panel">
      <h3>This site wants a sign-in</h3>
      <p>
        The run found a sign-in page at <code>${esc(req.login_page || req.site)}</code>.
        These are the fields that page renders, labelled the way it labels them. Correct a
        label or add a field if the page needs one we could not read.
      </p>
      <div class="cred-fields">
        ${rows.map(credRow).join('')}
      </div>
      <div class="cred-actions">
        <button class="ghost small" type="button" id="credAddField">Add a field</button>
      </div>
      <p class="cred-note">
        Stored encrypted with this site's project, the same place the harness keeps any other
        test credentials. Never written to the run log, never sent back to this page.
        ${req.asks_for ? `The page asks for ${esc(req.asks_for)}.` : ''}
      </p>
      <div class="cred-actions">
        <button class="primary small" type="button" id="credGo">Sign in and continue</button>
        <button class="ghost small" type="button" id="credSkip">Continue without signing in</button>
      </div>
      <p class="form-error" id="credError" hidden></p>
    </section>`;
}

function collectCredFields() {
  const fields = {};
  $$('.cred-row').forEach((row, index) => {
    const label = (row.querySelector('.cred-label') || {}).value || '';
    const value = (row.querySelector('.cred-value') || {}).value || '';
    if (!String(value).trim()) return;
    const key = row.dataset.key && !row.dataset.key.startsWith('field-')
      ? row.dataset.key : (label || `field-${index + 1}`);
    fields[key] = value;
  });
  return fields;
}

function renderCoverage(run) {
  const c = run.coverage;
  if (!c) return '';
  const limits = (c.limited_by || []).map((line) => `<li>${esc(line)}</li>`).join('');
  return `
    <section class="coverage">
      <div class="coverage-head">
        <h3>How many tests, and why</h3>
        <span class="count">${esc(c.stories)} scenario${c.stories === 1 ? '' : 's'} derived</span>
      </div>
      <div class="coverage-facts">
        <span><strong>${esc(c.pages_found)}</strong> pages found</span>
        <span><strong>${esc(c.pages_ok)}</strong> answered</span>
        <span><strong>${esc(c.forms_found)}</strong> form(s)</span>
        <span><strong>${esc(c.stories)}</strong> scenarios</span>
        <span><strong>${esc(c.scenarios || c.stories)}</strong> written</span>
        <span><strong>${esc(c.scenario_source === 'model' ? (c.model_scenarios || c.scenarios || 0)
          : (c.added_by_rules || 0))}</strong> ${c.scenario_source === 'model' ? 'from the model' : 'added by rules'}</span>
      </div>
      ${limits ? `<div class="coverage-limits"><span>What limited it</span><ul>${limits}</ul></div>` : ''}
    </section>`;
}

function renderEvidence() {
  const items = state.evidence || [];
  if (!items.length) return '';
  return `
    <section class="evidence">
      <div class="evidence-head">
        <h3>Screenshots from this run</h3>
        <span class="count">${items.length} picture${items.length === 1 ? '' : 's'}, taken when the test failed</span>
      </div>
      <div class="evidence-grid">
        ${items.map((item) => `
          <figure class="shot">
            <a href="${esc(item.url)}" target="_blank" rel="noopener">
              <img src="${esc(item.url)}" alt="${esc(item.test_id ? item.test_id + ' ' + item.label : item.label)}" loading="lazy">
            </a>
            <figcaption><strong>${esc(item.test_id || 'evidence')}</strong> ${esc(item.label)}</figcaption>
          </figure>`).join('')}
      </div>
    </section>`;
}

function renderStages(run) {
  const completed = run.stages.filter((s) => s.status === 'completed').length;
  const rows = run.stages.map((stage, index) => {
    const open = state.openStage === stage.name;
    const artifacts = stage.artifacts || [];
    const aiArtifacts = stage.ai_artifacts || [];
    return `
      <div class="stage">
        <div class="stage-row" data-stage="${esc(stage.name)}">
          <span class="stage-index">${String(index + 1).padStart(2, '0')}</span>
          <span class="stage-name">
            ${esc(stage.name)}
            ${aiArtifacts.length ? '<span class="ai-tag">ai</span>' : ''}
          </span>
          <span class="stage-status ${esc(stage.status)}"><span class="dot"></span>${esc(statusWord(stage.status))}</span>
          <span class="stage-toggle">${open ? '▾' : '▸'}</span>
          ${stage.model ? `<span class="stage-model" title="model that answered">${esc(stage.model)}</span>` : ''}
          ${stage.preview && !open ? `<span class="stage-preview">${esc(stage.preview)}</span>` : ''}
          ${stage.name === 'execution' && (state.evidence || []).length
            ? `<span class="stage-ev">${(state.evidence || []).length} pictures</span>` : ''}
          ${stage.reason ? `<span class="stage-reason">${esc(stage.reason)}</span>` : ''}
        </div>
        ${open ? `<div class="stage-detail" id="detail-${esc(stage.name)}">
          <div class="artifact-tabs">
            ${artifacts.map((a) => `<button data-path="${esc(a.path)}">${esc(a.name)}</button>`).join('')}
            ${aiArtifacts.map((a) => `<button data-path="${esc(a.path)}">ai · ${esc(a.name)}</button>`).join('')}
          </div>
          <pre>${esc(stage.detail || 'Loading…')}</pre>
        </div>` : ''}
      </div>`;
  }).join('');

  return `
    <section class="stages">
      <div class="stages-head">
        <h3>Stages</h3>
        <span class="count">${completed} / ${run.stages.length} completed</span>
      </div>
      ${rows}
    </section>`;
}

async function toggleStage(name) {
  const run = state.currentRun;
  if (!run) return;
  if (state.openStage === name) {
    state.openStage = null;
    renderRun();
    syncHash();
    return;
  }
  state.openStage = name;
  const stage = run.stages.find((s) => s.name === name);
  const first = (stage.artifacts || [])[0] || (stage.ai_artifacts || [])[0];
  if (first) {
    stage.detail = await fetchArtifact(run.id, first.path);
  } else {
    stage.detail = stage.reason || 'No artifact was written for this stage.';
  }
  renderRun();
  syncHash();
  const detail = $(`#detail-${CSS.escape(name)}`);
  if (detail) {
    $$('.artifact-tabs button', detail).forEach((button) => button.addEventListener('click', async (event) => {
      event.stopPropagation();
      const pre = detail.querySelector('pre');
      pre.textContent = 'Loading…';
      pre.textContent = await fetchArtifact(run.id, button.dataset.path);
    }));
  }
}

async function fetchArtifact(runId, path) {
  try {
    const data = await api(`/api/runs/${runId}/artifact?path=${encodeURIComponent(path)}`);
    return data.content;
  } catch (error) {
    return `Could not read ${path}: ${error.message}`;
  }
}

function renderReport(run) {
  return `
    <section class="report">
      <div class="report-head">
        <h3>Final report</h3>
        <button class="ghost" id="copyReport">Copy markdown</button>
      </div>
      <div class="report-body">${markdown(run.final_report)}</div>
    </section>`;
}

/* ── start clean ─────────────────────────────────────────────────────── */

function resetError(message) {
  const box = document.getElementById('resetError');
  if (!box) return;
  box.textContent = message || '';
  box.hidden = !message;
}

async function openReset() {
  resetError('');
  const confirm = document.getElementById('resetConfirm');
  const lead = document.getElementById('resetLead');
  const list = document.getElementById('resetList');
  confirm.hidden = false;
  lead.textContent = 'Reading what would be deleted…';
  list.innerHTML = '';
  let preview;
  try {
    preview = await api('/api/reset/preview');
  } catch (error) {
    lead.textContent = '';
    confirm.hidden = true;
    resetError(`Could not read the run folders: ${error.message}`);
    return;
  }
  const counts = preview.counts || {};
  lead.textContent = `This deletes ${counts.runs} run(s), ${counts.stories} story folder(s) and `
    + `${counts.generated_projects} generated project folder(s). It cannot be undone.`;
  const rows = [
    ['runs/', preview.runs],
    ['shared-state/', preview.stories],
    ['projects/ui-*', preview.generated_projects],
  ];
  list.innerHTML = rows.map(([label, items]) => `
    <li><strong>${esc(label)}</strong> ${items.length ? esc(items.slice(0, 6).join(', '))
      + (items.length > 6 ? ` and ${items.length - 6} more` : '') : '<span class="muted">nothing</span>'}</li>`).join('')
    + `<li><strong>kept:</strong> settings, model key, integrations and tokens, `
    + `saved projects and their credentials${counts.saved_projects ? ` (${counts.saved_projects})` : ''}</li>`;
  document.getElementById('resetSavedProjects').checked = false;
}

async function doReset() {
  const button = document.getElementById('resetGo');
  const includeSaved = document.getElementById('resetSavedProjects').checked;
  button.disabled = true;
  button.textContent = 'Deleting…';
  try {
    await api('/api/reset', {
      method: 'POST',
      body: JSON.stringify({ confirm: true, include_saved_projects: includeSaved }),
    });
    state.current = null;
    state.currentRun = null;
    state.evidence = [];
    window.location.href = '/';
  } catch (error) {
    resetError(`Nothing was deleted: ${error.message}`);
    button.disabled = false;
    button.textContent = 'Delete and start clean';
  }
}

document.addEventListener('click', async (event) => {
  if (event.target.id === 'resetBtn') {
    await openReset();
    return;
  }
  if (event.target.id === 'resetCancel') {
    document.getElementById('resetConfirm').hidden = true;
    return;
  }
  if (event.target.id === 'resetGo') {
    await doReset();
    return;
  }
  if (event.target.id === 'copyReport') {
    try {
      await navigator.clipboard.writeText(state.currentRun.final_report);
      event.target.textContent = 'Copied';
      setTimeout(() => { event.target.textContent = 'Copy markdown'; }, 1600);
    } catch (error) {
      event.target.textContent = 'Copy failed';
    }
  }
});

/* ── a very small markdown renderer ───────────────────────────────────── */

function markdown(source) {
  const lines = String(source || '').split('\n');
  const out = [];
  let inList = false;
  let inCode = false;
  let table = null;

  const closeList = () => { if (inList) { out.push('</ul>'); inList = false; } };
  const closeTable = () => {
    if (table) {
      out.push('</tbody></table>');
      table = null;
    }
  };

  const inline = (text) => esc(text)
    .replace(/`([^`]+)`/g, '<code>$1</code>')
    .replace(/\*\*([^*]+)\*\*/g, '<strong>$1</strong>')
    .replace(/(^|\s)\*([^*]+)\*/g, '$1<em>$2</em>')
    .replace(/\[([^\]]+)\]\(([^)]+)\)/g, '<a href="$2" target="_blank" rel="noreferrer">$1</a>');

  for (const raw of lines) {
    const line = raw.replace(/\s+$/, '');
    if (line.startsWith('```')) {
      closeList(); closeTable();
      out.push(inCode ? '</pre>' : '<pre>');
      inCode = !inCode;
      continue;
    }
    if (inCode) { out.push(esc(raw)); continue; }

    const heading = line.match(/^(#{1,4})\s+(.*)$/);
    if (heading) {
      closeList(); closeTable();
      const level = heading[1].length;
      out.push(`<h${level}>${inline(heading[2])}</h${level}>`);
      continue;
    }
    if (/^\s*(---|\*\*\*)\s*$/.test(line)) { closeList(); closeTable(); out.push('<hr>'); continue; }

    if (line.startsWith('|') && line.endsWith('|')) {
      const cells = line.slice(1, -1).split('|').map((c) => c.trim());
      if (/^[\s|:-]+$/.test(line)) continue;
      if (!table) {
        closeList();
        table = true;
        out.push('<table><thead><tr>' + cells.map((c) => `<th>${inline(c)}</th>`).join('') + '</tr></thead><tbody>');
      } else {
        out.push('<tr>' + cells.map((c) => `<td>${inline(c)}</td>`).join('') + '</tr>');
      }
      continue;
    }
    closeTable();

    const bullet = line.match(/^\s*[-*+]\s+(.*)$/);
    if (bullet) {
      if (!inList) { out.push('<ul>'); inList = true; }
      out.push(`<li>${inline(bullet[1])}</li>`);
      continue;
    }
    if (!line.trim()) { closeList(); continue; }
    closeList();
    out.push(`<p>${inline(line)}</p>`);
  }
  closeList(); closeTable();
  if (inCode) out.push('</pre>');
  return out.join('\n');
}

boot();
