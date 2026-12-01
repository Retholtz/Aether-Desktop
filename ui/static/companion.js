(() => {
  'use strict';

  const STATE_LABELS = {
    standby: 'STANDBY',
    listening: 'LISTENING',
    hearing: 'HEARING',
    transcribing: 'TRANSCRIBING',
    speaking: 'SPEAKING',
  };

  const UNIVERSAL_HUD_TAB = {
    id: 'hud',
    label: 'HUD',
    icon: '🎙️',
    widget: 'hud',
    source: 'live_hud',
  };

  const WIDGET_PANES = {
    hud: 'pane-hud',
    inventory: 'pane-widget-inventory',
    plotter: 'pane-widget-plotter',
    projects: 'pane-widget-projects',
    objectives: 'pane-widget-objectives',
    ttrpg_party: 'pane-widget-ttrpg-party',
    ttrpg_inventory: 'pane-widget-ttrpg-inventory',
    ttrpg_journal: 'pane-widget-ttrpg-journal',
  };

  const state = {
    snapshot: null,
    activeGame: null,
    companionTabs: [UNIVERSAL_HUD_TAB],
    tabData: {},
    activeTabId: 'hud',
    selectedRouteType: 'neutron',
    selectedTtrpgCharId: '',
    ttrpgInvSearch: '',
    invSortByCount: true,
    invSearch: '',
    ws: null,
    reconnectDelayMs: 1000,
    reconnectTimer: null,
    pingTimer: null,
    wakeLock: null,
    wakeEnabled: false,
  };

  function escapeHtml(str) {
    return String(str == null ? '' : str)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function showToast(msg) {
    const el = document.getElementById('toastBanner');
    if (!el) return;
    el.textContent = msg;
    el.classList.remove('hidden');
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.add('hidden'), 2400);
  }

  function setConnectionStatus(status) {
    const dot = document.getElementById('connDot');
    const lbl = document.getElementById('connLabel');
    if (!dot || !lbl) return;
    dot.className = 'conn-dot ' + status;
    if (status === 'connected') lbl.textContent = 'Connected';
    else if (status === 'reconnecting') lbl.textContent = 'Reconnecting';
    else lbl.textContent = 'Disconnected';
  }

  function showPinModal(show, errorMsg = '') {
    const modal = document.getElementById('pinModal');
    const errEl = document.getElementById('pinError');
    if (!modal) return;
    modal.classList.toggle('hidden', !show);
    if (errEl) {
      errEl.textContent = errorMsg;
      errEl.classList.toggle('hidden', !errorMsg);
    }
    if (show) {
      const inp = document.getElementById('pinInput');
      if (inp) inp.focus();
    }
  }

  function cleanUrlToken() {
    try {
      const url = new URL(window.location.href);
      if (url.searchParams.has('token')) {
        url.searchParams.delete('token');
        window.history.replaceState({}, document.title, url.pathname + url.search);
      }
    } catch (_) {}
  }

  async function apiFetch(path, options = {}) {
    const resp = await fetch(path, {
      credentials: 'same-origin',
      headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
      ...options,
    });
    if (resp.status === 401) {
      showPinModal(true);
      throw new Error('Unauthorized');
    }
    return resp;
  }

  async function postAction(action, payload = {}) {
    try {
      const resp = await apiFetch('/api/companion/action', {
        method: 'POST',
        body: JSON.stringify({ action, payload }),
      });
      const data = await resp.json();
      if (!resp.ok || data.ok === false) {
        showToast(data.error || 'Action failed');
      }
      return data;
    } catch (err) {
      if (err.message !== 'Unauthorized') {
        showToast('Connection error');
      }
      return null;
    }
  }

  // Wake Lock
  async function requestWakeLock() {
    if (!('wakeLock' in navigator)) {
      showToast('Screen Wake Lock not supported on this browser');
      return false;
    }
    try {
      state.wakeLock = await navigator.wakeLock.request('screen');
      state.wakeLock.addEventListener('release', () => {
        if (!state.wakeEnabled) updateWakeButton();
      });
      state.wakeEnabled = true;
      updateWakeButton();
      return true;
    } catch (_) {
      state.wakeEnabled = false;
      updateWakeButton();
      return false;
    }
  }

  async function releaseWakeLock() {
    state.wakeEnabled = false;
    if (state.wakeLock) {
      try {
        await state.wakeLock.release();
      } catch (_) {}
      state.wakeLock = null;
    }
    updateWakeButton();
  }

  function updateWakeButton() {
    const btn = document.getElementById('wakeLockBtn');
    const txt = document.getElementById('wakeText');
    if (!btn || !txt) return;
    btn.classList.toggle('active', state.wakeEnabled);
    btn.setAttribute('aria-pressed', state.wakeEnabled ? 'true' : 'false');
    txt.textContent = state.wakeEnabled ? 'Awake: On' : 'Awake: Off';
  }

  document.addEventListener('visibilitychange', () => {
    if (document.visibilityState === 'visible' && state.wakeEnabled && !state.wakeLock) {
      requestWakeLock();
    }
  });

  // Dynamic Tab Bar Rendering
  function normalizeTabs(rawTabs) {
    const list = Array.isArray(rawTabs) ? rawTabs.filter((t) => t && t.id) : [];
    const withoutHud = list.filter((t) => t.id !== 'hud');
    const hud = list.find((t) => t.id === 'hud') || UNIVERSAL_HUD_TAB;
    return [hud, ...withoutHud];
  }

  function renderTabBar() {
    const nav = document.getElementById('companion-tab-bar');
    if (!nav) return;

    const tabs = state.companionTabs;
    nav.innerHTML = tabs
      .map((t) => {
        const activeCls = t.id === state.activeTabId ? 'active' : '';
        return `
          <button type="button" class="nav-tab ${activeCls}" data-tab-id="${escapeHtml(t.id)}">
            <span class="nav-icon">${escapeHtml(t.icon || '📋')}</span>
            <span class="nav-label">${escapeHtml(t.label || t.id)}</span>
          </button>`;
      })
      .join('');

    nav.querySelectorAll('.nav-tab').forEach((btn) => {
      btn.addEventListener('click', () => switchTab(btn.getAttribute('data-tab-id')));
    });
  }

  function getActiveTabObj() {
    return state.companionTabs.find((t) => t.id === state.activeTabId) || state.companionTabs[0] || UNIVERSAL_HUD_TAB;
  }

  function renderActiveTabWidget() {
    const tab = getActiveTabObj();
    const data = state.tabData[tab.id];
    if (tab.widget === 'inventory') {
      renderInventoryWidget(data);
    } else if (tab.widget === 'plotter') {
      renderPlotterWidget(data);
    } else if (tab.widget === 'projects') {
      renderProjectsWidget(data);
    } else if (tab.widget === 'objectives') {
      renderObjectivesWidget(data);
    } else if (tab.widget === 'ttrpg_party') {
      renderTtrpgPartyWidget(data);
    } else if (tab.widget === 'ttrpg_inventory') {
      renderTtrpgInventoryWidget(data);
    } else if (tab.widget === 'ttrpg_journal') {
      renderTtrpgJournalWidget(data);
    }
  }

  function switchTab(tabId) {
    const found = state.companionTabs.find((t) => t.id === tabId);
    const target = found || state.companionTabs[0] || UNIVERSAL_HUD_TAB;
    state.activeTabId = target.id;

    const activePaneId = WIDGET_PANES[target.widget] || 'pane-hud';
    Object.values(WIDGET_PANES).forEach((paneId) => {
      const el = document.getElementById(paneId);
      if (el) {
        el.classList.toggle('active', paneId === activePaneId);
        el.classList.toggle('hidden', paneId !== activePaneId);
      }
    });

    document.querySelectorAll('#companion-tab-bar .nav-tab').forEach((btn) => {
      btn.classList.toggle('active', btn.getAttribute('data-tab-id') === state.activeTabId);
    });

    renderActiveTabWidget();
  }

  // Renderers
  function renderStatus(statusObj) {
    const st = String((statusObj && statusObj.state) || 'standby').toLowerCase();
    const msg = String((statusObj && statusObj.message) || '');
    const ring = document.getElementById('hudStateRing');
    const lbl = document.getElementById('hudStateLabel');
    const sub = document.getElementById('hudStateSub');
    if (ring) ring.className = 'hud-state-ring ' + st;
    if (lbl) lbl.textContent = STATE_LABELS[st] || st.toUpperCase();
    if (sub) sub.textContent = msg || (st === 'standby' ? 'Ready' : st);
  }

  function formatSpeakerBadge(item) {
    const name = String(item.speaker_name || '').trim();
    const pos = String(item.speaker_position || '').trim();
    if (name && pos && name.toLowerCase() !== pos.toLowerCase()) {
      return `${name} • ${pos}`;
    }
    if (name || pos) return name || pos;
    if (item.agent_name) return String(item.agent_name);
    return item.type === 'user' ? 'You' : 'Aether';
  }

  function renderTranscript(items) {
    const liveEl = document.getElementById('liveSpeechText');
    const badgeEl = document.getElementById('liveSpeakerBadge');
    const listEl = document.getElementById('transcriptList');
    if (!Array.isArray(items) || items.length === 0) {
      if (liveEl) {
        liveEl.textContent = 'Waiting for Aether…';
        liveEl.classList.add('muted');
      }
      if (badgeEl) badgeEl.classList.add('hidden');
      if (listEl) listEl.innerHTML = '<div class="empty-state">No recent utterances yet.</div>';
      return;
    }

    const latestSpoken = [...items].reverse().find((x) => x.type === 'assistant' && x.text) || items[items.length - 1];
    if (latestSpoken && liveEl) {
      liveEl.textContent = latestSpoken.text || '';
      liveEl.classList.remove('muted');
      if (badgeEl) {
        badgeEl.textContent = formatSpeakerBadge(latestSpoken);
        badgeEl.classList.remove('hidden');
      }
    }

    if (listEl) {
      const ordered = [...items].reverse();
      listEl.innerHTML = ordered
        .map((it) => {
          const kind = it.type === 'user' ? 'user' : 'assistant';
          const speaker = escapeHtml(formatSpeakerBadge(it));
          const text = escapeHtml(it.text || '');
          return `
            <div class="transcript-item ${kind}">
              <div class="transcript-meta">
                <span class="transcript-speaker">${speaker}</span>
                <span>${kind === 'user' ? 'Voice' : 'Spoken'}</span>
              </div>
              <div class="transcript-body">${text}</div>
            </div>`;
        })
        .join('');
    }
  }

  function renderActiveGameHeader(gameObj) {
    const badge = document.getElementById('activeGameBadge');
    if (badge) {
      badge.textContent = (gameObj && gameObj.title) || 'No Active Game';
    }
  }

  function renderInventoryWidget(inv) {
    const titleEl = document.getElementById('invTitle');
    const capEl = document.getElementById('invCapacityText');
    const barWrap = document.getElementById('invBarWrap');
    const barFill = document.getElementById('invBarFill');
    const listEl = document.getElementById('inventoryList');
    if (!inv || typeof inv !== 'object') {
      if (listEl) listEl.innerHTML = '<div class="empty-state">Inventory is empty.</div>';
      return;
    }

    const count = Number(inv.used != null ? inv.used : inv.count || 0);
    const cap = Number(inv.max != null ? inv.max : inv.capacity || 0);
    if (titleEl) {
      titleEl.textContent = inv.source === 'ttrpg' && inv.character_name
        ? `${inv.character_name} — Inventory`
        : 'Ship Cargo / Inventory';
    }
    if (capEl) {
      capEl.textContent = cap > 0 ? `Cargo: ${count} / ${cap} t` : `${count} items`;
    }
    if (barWrap && barFill) {
      if (cap > 0) {
        barWrap.classList.remove('hidden');
        const pct = Math.min(100, Math.round((count / cap) * 100));
        barFill.style.width = `${pct}%`;
      } else {
        barWrap.classList.add('hidden');
      }
    }

    let items = Array.isArray(inv.items) ? [...inv.items] : [];
    const q = state.invSearch.trim().toLowerCase();
    if (q) {
      items = items.filter((it) => String(it.name || '').toLowerCase().includes(q));
    }
    if (state.invSortByCount) {
      items.sort((a, b) => Number(b.count || 0) - Number(a.count || 0) || String(a.name).localeCompare(String(b.name)));
    } else {
      items.sort((a, b) => String(a.name || '').localeCompare(String(b.name || '')));
    }

    if (listEl) {
      if (!items.length) {
        listEl.innerHTML = `<div class="empty-state">${q ? 'No matching items.' : 'Inventory is empty.'}</div>`;
      } else {
        listEl.innerHTML = items
          .map((it) => `
            <div class="item-row">
              <span class="item-name">${escapeHtml(it.name)}</span>
              <span class="item-count">${Number(it.count || 0)}</span>
            </div>`)
          .join('');
      }
    }
  }

  function renderPlotterWidget(plotter) {
    const nextCard = document.getElementById('routeNextHopCard');
    const hopsEl = document.getElementById('routeHopsList');
    const sumEl = document.getElementById('routeSummaryBadge');
    const routes = (plotter && plotter.routes) || {};

    document.querySelectorAll('.route-pill').forEach((btn) => {
      const rt = btn.getAttribute('data-route');
      btn.classList.toggle('active', rt === state.selectedRouteType);
    });

    const route = routes[state.selectedRouteType];
    if (!route || !Array.isArray(route.hops) || route.hops.length === 0) {
      if (nextCard) nextCard.innerHTML = '<div class="empty-state">No plotted route in this mode.</div>';
      if (hopsEl) hopsEl.innerHTML = '';
      if (sumEl) sumEl.textContent = '';
      return;
    }

    const hops = route.hops;
    const curIdx = Number(route.current_hop_index || 0);
    const nextHop = hops[curIdx] || null;
    const isActive = plotter.active_route_type === state.selectedRouteType;
    const remainingHops = Math.max(0, hops.length - curIdx);

    if (sumEl) {
      sumEl.textContent = `${remainingHops} / ${hops.length} hops left`;
    }

    if (nextCard) {
      if (nextHop) {
        const sysName = String(nextHop.system || 'Unknown');
        const dist = nextHop.distance_ly != null ? `${Number(nextHop.distance_ly).toFixed(1)} ly` : '';
        const remDist = nextHop.remaining_ly != null ? `${Number(nextHop.remaining_ly).toFixed(1)} ly rem` : '';
        const metaParts = [
          nextHop.star_class || (nextHop.neutron ? 'Neutron' : ''),
          dist,
          remDist,
          `${remainingHops} jumps left`,
        ].filter(Boolean);

        nextCard.innerHTML = `
          <div class="next-hop-kicker">NEXT HOP ${isActive ? '• ACTIVE ROUTE' : ''}</div>
          <div class="next-hop-system">${escapeHtml(sysName)}</div>
          <div class="next-hop-meta">${metaParts.map((m) => `<span>${escapeHtml(m)}</span>`).join(' • ')}</div>
          <div class="next-hop-actions">
            <button type="button" id="btnCopyNextHop" class="btn-secondary">Copy System</button>
            <button type="button" id="btnSetActiveRoute" class="btn-primary">${isActive ? 'Active Route' : 'Set Active'}</button>
          </div>`;

        document.getElementById('btnCopyNextHop').onclick = async () => {
          try {
            if (navigator.clipboard && navigator.clipboard.writeText) {
              await navigator.clipboard.writeText(sysName);
            }
          } catch (_) {}
          await postAction('copy_next_system', { system_name: sysName, route_type: state.selectedRouteType });
          showToast(`Copied ${sysName}`);
        };

        document.getElementById('btnSetActiveRoute').onclick = async () => {
          await postAction('set_active_plotter_route', { route_type: state.selectedRouteType });
          showToast(`Active route: ${state.selectedRouteType}`);
        };
      } else {
        nextCard.innerHTML = '<div class="empty-state">Route complete!</div>';
      }
    }

    if (hopsEl) {
      hopsEl.innerHTML = hops
        .map((h, idx) => {
          const cls = idx < curIdx ? 'passed' : idx === curIdx ? 'current' : '';
          const detail = h.station ? `${h.station}` : h.body ? `${h.body}` : (h.neutron ? 'Neutron boost' : '');
          const dist = h.distance_ly != null ? `${Number(h.distance_ly).toFixed(1)} ly` : '';
          return `
            <div class="hop-row ${cls}">
              <div>
                <div style="font-weight:700">${idx + 1}. ${escapeHtml(h.system || '')}</div>
                ${detail ? `<div style="font-size:0.78rem;color:var(--text-dim)">${escapeHtml(detail)}</div>` : ''}
              </div>
              <span class="badge-muted">${escapeHtml(dist)}</span>
            </div>`;
        })
        .join('');
    }
  }

  function renderProjectsWidget(projData) {
    const listEl = document.getElementById('constructionList');
    if (!listEl) return;
    const projects = Array.isArray(projData) ? projData : (projData && Array.isArray(projData.projects) ? projData.projects : []);
    if (projects.length === 0) {
      listEl.innerHTML = '<div class="empty-state">No active construction projects detected.</div>';
      return;
    }

    listEl.innerHTML = projects
      .map((proj) => {
        const pct = Number(proj.progress_pct || 0).toFixed(1);
        const siteTitle = proj.site_number ? `${proj.label || 'Construction Site'} #${proj.site_number}` : (proj.label || 'Construction Site');
        const resources = Array.isArray(proj.resources) ? [...proj.resources] : [];
        resources.sort((a, b) => {
          const aDone = Number(a.remaining || 0) <= 0 ? 1 : 0;
          const bDone = Number(b.remaining || 0) <= 0 ? 1 : 0;
          if (aDone !== bDone) return aDone - bDone;
          return Number(b.remaining || 0) - Number(a.remaining || 0);
        });

        const rowsHtml = resources
          .map((r) => {
            const done = Number(r.remaining || 0) <= 0;
            return `
              <div class="commodity-row ${done ? 'done' : ''}">
                <span>${escapeHtml(r.name)}</span>
                <span class="badge-muted">${Number(r.delivered || 0)} / ${Number(r.required || 0)}</span>
                <span class="commodity-rem">${done ? 'Done' : `${Number(r.remaining || 0)} t`}</span>
              </div>`;
          })
          .join('');

        return `
          <div class="project-card">
            <div class="project-head">
              <div>
                <div class="project-title">${escapeHtml(siteTitle)}: ${escapeHtml(proj.name || '')}</div>
                <div class="project-sub">${escapeHtml(proj.system || '')} • ${Number(proj.remaining_total || 0)} t remaining</div>
              </div>
              <span class="project-pct">${pct}%</span>
            </div>
            <div class="progress-track">
              <div class="progress-fill" style="width:${Math.min(100, Number(proj.progress_pct || 0))}%"></div>
            </div>
            <div class="commodity-table">${rowsHtml}</div>
          </div>`;
      })
      .join('');
  }

  function renderObjectivesWidget(objData) {
    const container = document.getElementById('objectivesContainer');
    if (!container) return;

    const d = objData && typeof objData === 'object' ? objData : {};
    const activeQuest = String(d.active_quest || '').trim();
    const objectives = Array.isArray(d.objectives) ? d.objectives.filter(Boolean) : [];
    const notes = Array.isArray(d.notes) ? d.notes.filter(Boolean) : [];
    const updatedAt = d.updated_at ? new Date(Number(d.updated_at) * 1000).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' }) : '';

    if (!activeQuest && objectives.length === 0 && notes.length === 0) {
      container.innerHTML = `
        <div class="card">
          <div class="empty-state">No active quest tracked yet. Ask Aether: 'Track my current quest' or check your quest log.</div>
        </div>`;
      return;
    }

    const headerHtml = `
      <div class="quest-header-card">
        <div class="quest-kicker">ACTIVE QUEST / GOAL</div>
        <div class="quest-title">${escapeHtml(activeQuest || 'Current Objectives')}</div>
        ${updatedAt ? `<div class="updated-ts">Last updated: ${escapeHtml(updatedAt)}</div>` : ''}
      </div>`;

    const objectivesHtml = objectives.length
      ? `<div class="card">
           <div class="card-title">Objective Steps</div>
           <ul class="objective-list">
             ${objectives.map((step) => `<li class="objective-item">${escapeHtml(step)}</li>`).join('')}
           </ul>
         </div>`
      : '';

    const notesHtml = notes.length
      ? `<div class="card">
           <div class="card-title">Recent Vision &amp; Scratchpad Notes</div>
           <ul class="notes-list">
             ${notes.map((n) => `<li class="note-item">${escapeHtml(n)}</li>`).join('')}
           </ul>
         </div>`
      : '';

    container.innerHTML = headerHtml + objectivesHtml + notesHtml;
  }

  function renderTtrpgPartyWidget(data) {
    const initCard = document.getElementById('ttrpgInitiativeCard');
    const listEl = document.getElementById('ttrpgPartyList');
    const d = data && typeof data === 'object' ? data : {};
    const chars = Array.isArray(d.characters) ? d.characters : [];
    const initOrder = Array.isArray(d.initiative_order) ? d.initiative_order : [];
    const activeIdx = Number(d.active_turn_index || 0);

    if (initCard) {
      if (initOrder.length > 0) {
        initCard.classList.remove('hidden');
        const rows = initOrder.map((entry, idx) => {
          const nm = typeof entry === 'string' ? entry : (entry && (entry.name || entry.id)) || 'Combatant';
          const roll = entry && typeof entry === 'object' && entry.initiative != null ? entry.initiative : '';
          return `
            <div class="init-row ${idx === activeIdx ? 'active-turn' : ''}">
              <span>${idx === activeIdx ? '▶ ' : ''}${escapeHtml(nm)}</span>
              <span class="badge-muted">${roll !== '' ? escapeHtml(roll) : ''}</span>
            </div>`;
        }).join('');
        initCard.innerHTML = `
          <div class="capacity-row">
            <span class="card-title">Combat Initiative</span>
            <span class="capacity-text">Round ${Number(d.current_round || 1)}</span>
          </div>
          ${rows}`;
      } else {
        initCard.classList.add('hidden');
        initCard.innerHTML = '';
      }
    }

    if (!listEl) return;
    if (chars.length === 0) {
      listEl.innerHTML = '<div class="empty-state">No party characters loaded in this campaign yet.</div>';
      return;
    }

    listEl.innerHTML = chars.map((c) => {
      const cur = Number(c.current_health || 0);
      const mx = Math.max(1, Number(c.max_health || 1));
      const pct = Math.max(0, Math.min(100, Math.round((cur / mx) * 100)));
      const conds = Array.isArray(c.conditions) ? c.conditions : [];
      const slots = Array.isArray(c.spell_slots) ? c.spell_slots : [];
      return `
        <div class="ttrpg-char-card ${c.is_focused ? 'focused' : ''}">
          <div class="ttrpg-char-head">
            <div>
              <div class="ttrpg-char-name">${escapeHtml(c.name)}</div>
              <div class="ttrpg-char-sub">${escapeHtml([c.species, c.class_and_level].filter(Boolean).join(' • ') || 'Adventurer')}</div>
            </div>
            <span class="capacity-text">${cur} / ${mx} HP${c.temp_hp ? ` (+${Number(c.temp_hp)})` : ''}</span>
          </div>
          <div class="progress-track">
            <div class="progress-fill" style="width:${pct}%"></div>
          </div>
          <div class="ttrpg-stats-row">
            <span class="ttrpg-stat-pill">AC ${Number(c.armor_class || 10)}</span>
            ${c.speed ? `<span class="ttrpg-stat-pill">Speed ${escapeHtml(c.speed)}</span>` : ''}
            ${c.initiative ? `<span class="ttrpg-stat-pill">Init ${escapeHtml(c.initiative)}</span>` : ''}
            ${slots.map((s) => `<span class="ttrpg-stat-pill">${escapeHtml(s)}</span>`).join('')}
            ${conds.map((cd) => `<span class="ttrpg-cond-pill">${escapeHtml(cd)}</span>`).join('')}
          </div>
        </div>`;
    }).join('');
  }

  function renderTtrpgInventoryWidget(data) {
    const pillsEl = document.getElementById('ttrpgCharPills');
    const titleEl = document.getElementById('ttrpgInvTitle');
    const currEl = document.getElementById('ttrpgCurrencyText');
    const listEl = document.getElementById('ttrpgInventoryList');
    const d = data && typeof data === 'object' ? data : {};
    const chars = Array.isArray(d.characters) ? d.characters : [];

    if (!chars.length) {
      if (pillsEl) pillsEl.innerHTML = '';
      if (titleEl) titleEl.textContent = 'Character Gear';
      if (currEl) currEl.textContent = '';
      if (listEl) listEl.innerHTML = '<div class="empty-state">No party characters loaded yet.</div>';
      return;
    }

    if (!chars.some((c) => c.id === state.selectedTtrpgCharId)) {
      state.selectedTtrpgCharId = d.focused_character_id || chars[0].id;
    }
    const activeChar = chars.find((c) => c.id === state.selectedTtrpgCharId) || chars[0];

    if (pillsEl) {
      pillsEl.innerHTML = chars.map((c) => `
        <button type="button" class="ttrpg-char-pill ${c.id === activeChar.id ? 'active' : ''}" data-char-id="${escapeHtml(c.id)}">
          ${escapeHtml(c.name)}
        </button>`).join('');
      pillsEl.querySelectorAll('.ttrpg-char-pill').forEach((btn) => {
        btn.addEventListener('click', () => {
          state.selectedTtrpgCharId = btn.getAttribute('data-char-id') || '';
          renderTtrpgInventoryWidget(d);
        });
      });
    }

    if (titleEl) titleEl.textContent = `${activeChar.name} — Gear`;
    if (currEl) {
      const curObj = activeChar.currency && typeof activeChar.currency === 'object' ? activeChar.currency : {};
      const parts = ['pp', 'gp', 'ep', 'sp', 'cp']
        .filter((k) => Number(curObj[k] || 0) > 0)
        .map((k) => `${Number(curObj[k])} ${k.toUpperCase()}`);
      currEl.textContent = parts.join(' • ') || `${(activeChar.items || []).length} items`;
    }

    let items = Array.isArray(activeChar.items) ? [...activeChar.items] : [];
    const q = state.ttrpgInvSearch.trim().toLowerCase();
    if (q) {
      items = items.filter((it) => String(it.name || '').toLowerCase().includes(q));
    }

    if (listEl) {
      if (!items.length) {
        listEl.innerHTML = `<div class="empty-state">${q ? 'No matching gear.' : 'Backpack is empty.'}</div>`;
      } else {
        listEl.innerHTML = items.map((it) => `
          <div class="item-row">
            <span class="item-name">${escapeHtml(it.name)}</span>
            <span class="item-count">${Number(it.count || 1)}</span>
          </div>`).join('');
      }
    }
  }

  function renderTtrpgJournalWidget(data) {
    const container = document.getElementById('ttrpgJournalContainer');
    if (!container) return;
    const d = data && typeof data === 'object' ? data : {};
    const quest = String(d.active_quest || '').trim();
    const loc = String(d.current_location || '').trim();
    const recap = String(d.latest_recap || '').trim();
    const clues = Array.isArray(d.clues) ? d.clues.filter(Boolean) : [];
    const journal = Array.isArray(d.journal) ? d.journal : [];

    if (!quest && !loc && !recap && clues.length === 0 && journal.length === 0) {
      container.innerHTML = '<div class="card"><div class="empty-state">No campaign quest or journal entries yet.</div></div>';
      return;
    }

    let html = `
      <div class="quest-header-card">
        <div class="quest-kicker">${escapeHtml(d.campaign_title || 'TTRPG CAMPAIGN')}</div>
        <div class="quest-title">${escapeHtml(quest || 'Current Adventure')}</div>
        ${loc ? `<div class="updated-ts">Location: ${escapeHtml(loc)}</div>` : ''}
      </div>`;

    if (recap) {
      html += `
        <div class="card">
          <div class="card-title">Latest Recap</div>
          <p class="hint-text" style="color:var(--text);line-height:1.45">${escapeHtml(recap)}</p>
        </div>`;
    }
    if (clues.length) {
      html += `
        <div class="card">
          <div class="card-title">Discovered Clues</div>
          <ul class="objective-list">${clues.map((c) => `<li class="objective-item">${escapeHtml(c)}</li>`).join('')}</ul>
        </div>`;
    }
    if (journal.length) {
      html += `
        <div class="card">
          <div class="card-title">Campaign Journal</div>
          <ul class="notes-list">${journal.map((j) => `<li class="note-item"><strong>${escapeHtml(j.title)}:</strong> ${escapeHtml(j.text)}</li>`).join('')}</ul>
        </div>`;
    }
    container.innerHTML = html;
  }

  function applyTabsPayload(payload) {
    if (!payload || typeof payload !== 'object') return;
    if (payload.active_game) {
      state.activeGame = payload.active_game;
      renderActiveGameHeader(state.activeGame);
    }
    state.companionTabs = normalizeTabs(payload.companion_tabs);
    state.tabData = payload.tab_data && typeof payload.tab_data === 'object' ? { ...payload.tab_data } : {};

    // Check active plotter route selection if plotter tab is present
    const plotterTab = state.companionTabs.find((t) => t.widget === 'plotter');
    if (plotterTab && state.tabData[plotterTab.id] && state.tabData[plotterTab.id].active_route_type) {
      state.selectedRouteType = state.tabData[plotterTab.id].active_route_type;
    }

    // Fall back to 'hud' if currently selected tab no longer exists in the new game
    if (!state.companionTabs.some((t) => t.id === state.activeTabId)) {
      state.activeTabId = 'hud';
    }

    renderTabBar();
    switchTab(state.activeTabId);
  }

  function applySnapshot(snap) {
    if (!snap || typeof snap !== 'object') return;
    state.snapshot = snap;
    renderStatus(snap.engine_status);
    renderTranscript(snap.recent_transcript);
    applyTabsPayload({
      active_game: snap.active_game,
      companion_tabs: snap.companion_tabs,
      tab_data: snap.tab_data,
    });
  }

  function handleWsEvent(msg) {
    if (!msg || typeof msg !== 'object') return;
    const type = msg.type;
    const data = msg.data || {};
    if (type === 'full_snapshot') {
      applySnapshot(data);
    } else if (type === 'tabs_updated') {
      applyTabsPayload(data);
    } else if (type === 'status') {
      renderStatus(data);
    } else if (type === 'chat_event') {
      if (!state.snapshot) state.snapshot = {};
      const list = Array.isArray(state.snapshot.recent_transcript) ? state.snapshot.recent_transcript : [];
      list.push(data);
      if (list.length > 20) list.shift();
      state.snapshot.recent_transcript = list;
      renderTranscript(list);
    } else if (type === 'game_telemetry_update' || type === 'project_update') {
      if (data.tab_data && typeof data.tab_data === 'object') {
        Object.assign(state.tabData, data.tab_data);
        renderActiveTabWidget();
      }
    } else if (type === 'ed_plotter_update') {
      const plotterTab = state.companionTabs.find((t) => t.widget === 'plotter');
      if (plotterTab) {
        state.tabData[plotterTab.id] = data;
        if (getActiveTabObj().id === plotterTab.id) {
          renderPlotterWidget(data);
        }
      }
    } else if (type === 'ttrpg_update') {
      if (data.tab_data && typeof data.tab_data === 'object') {
        Object.assign(state.tabData, data.tab_data);
        renderActiveTabWidget();
      }
      if (data.dice_roll) {
        const dr = data.dice_roll;
        const summary = dr.summary || (dr.total != null ? `Rolled ${dr.total}` : 'Dice rolled');
        showToast(summary);
      }
    }
  }

  function connectWebSocket() {
    clearTimeout(state.reconnectTimer);
    clearInterval(state.pingTimer);
    if (state.ws) {
      try {
        state.ws.close();
      } catch (_) {}
    }

    const proto = window.location.protocol === 'https:' ? 'wss:' : 'ws:';
    const wsUrl = `${proto}//${window.location.host}/ws/companion`;
    setConnectionStatus('reconnecting');

    const ws = new WebSocket(wsUrl);
    state.ws = ws;

    ws.onopen = () => {
      state.reconnectDelayMs = 1000;
      setConnectionStatus('connected');
      state.pingTimer = setInterval(() => {
        if (ws.readyState === WebSocket.OPEN) {
          ws.send(JSON.stringify({ type: 'ping' }));
        }
      }, 20000);
    };

    ws.onmessage = (evt) => {
      try {
        const parsed = JSON.parse(evt.data);
        handleWsEvent(parsed);
      } catch (_) {}
    };

    ws.onclose = () => {
      clearInterval(state.pingTimer);
      setConnectionStatus('reconnecting');
      const delay = state.reconnectDelayMs;
      state.reconnectDelayMs = Math.min(15000, Math.round(delay * 1.6));
      state.reconnectTimer = setTimeout(connectWebSocket, delay);
    };

    ws.onerror = () => {
      setConnectionStatus('reconnecting');
    };
  }

  async function bootstrap() {
    cleanUrlToken();
    renderTabBar();
    try {
      const resp = await apiFetch('/api/companion/snapshot');
      if (resp.ok) {
        const snap = await resp.json();
        showPinModal(false);
        applySnapshot(snap);
        connectWebSocket();
      }
    } catch (_) {
      // 401 opens PIN modal
    }
  }

  document.addEventListener('DOMContentLoaded', () => {
    document.querySelectorAll('.route-pill').forEach((btn) => {
      btn.addEventListener('click', () => {
        state.selectedRouteType = btn.getAttribute('data-route') || 'neutron';
        const plotterTab = state.companionTabs.find((t) => t.widget === 'plotter');
        if (plotterTab) {
          renderPlotterWidget(state.tabData[plotterTab.id]);
        }
      });
    });

    const wakeBtn = document.getElementById('wakeLockBtn');
    if (wakeBtn) {
      wakeBtn.addEventListener('click', () => {
        if (state.wakeEnabled) releaseWakeLock();
        else requestWakeLock();
      });
    }

    const invSearch = document.getElementById('invSearchInput');
    if (invSearch) {
      invSearch.addEventListener('input', () => {
        state.invSearch = invSearch.value || '';
        const invTab = state.companionTabs.find((t) => t.widget === 'inventory');
        if (invTab) renderInventoryWidget(state.tabData[invTab.id]);
      });
    }

    const ttrpgSearch = document.getElementById('ttrpgInvSearch');
    if (ttrpgSearch) {
      ttrpgSearch.addEventListener('input', () => {
        state.ttrpgInvSearch = ttrpgSearch.value || '';
        const tTab = state.companionTabs.find((t) => t.widget === 'ttrpg_inventory');
        if (tTab) renderTtrpgInventoryWidget(state.tabData[tTab.id]);
      });
    }

    const invSortBtn = document.getElementById('invSortBtn');
    if (invSortBtn) {
      invSortBtn.addEventListener('click', () => {
        state.invSortByCount = !state.invSortByCount;
        invSortBtn.textContent = state.invSortByCount ? 'Sort: Count' : 'Sort: A-Z';
        const invTab = state.companionTabs.find((t) => t.widget === 'inventory');
        if (invTab) renderInventoryWidget(state.tabData[invTab.id]);
      });
    }

    const refreshBtn = document.getElementById('refreshBtn');
    if (refreshBtn) {
      refreshBtn.addEventListener('click', async () => {
        const res = await postAction('refresh_snapshot');
        if (res && res.snapshot) {
          applySnapshot(res.snapshot);
          showToast('Refreshed');
        }
      });
    }

    const pinForm = document.getElementById('pinForm');
    if (pinForm) {
      pinForm.addEventListener('submit', async (e) => {
        e.preventDefault();
        const pinVal = (document.getElementById('pinInput').value || '').trim();
        try {
          const resp = await fetch('/api/companion/auth', {
            method: 'POST',
            credentials: 'same-origin',
            headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ pin: pinVal }),
          });
          const data = await resp.json();
          if (resp.ok && data.ok) {
            showPinModal(false);
            await bootstrap();
          } else {
            showPinModal(true, data.error || 'Invalid PIN');
          }
        } catch (_) {
          showPinModal(true, 'Unable to reach Aether Desktop');
        }
      });
    }

    bootstrap();
  });
})();
