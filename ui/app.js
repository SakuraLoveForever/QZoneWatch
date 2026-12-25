/* ============================================================================
   QZoneWatch · Obsidian Telemetry Client Controller
   Communicates exclusively with local Python WebUIBackend via window.pywebview.api
   ============================================================================ */
(() => {
  'use strict';

  const AVATAR_COLORS = ['#4776ca', '#3a8b8c', '#8b5fbf', '#bd744e', '#4c7ca8', '#3c8c64'];
  const RISK_TEXT = '无痕请求边界：仅调用白名单数据接口，不打开对方主页、说说详情页或相册页。\n\n继续将读取当前账号可见的数据，是否开始？';

  const ui = {
    view: 'friends',
    postMode: 'timeline',
    kpiFilter: 'all',
    groupFilter: '',
    onlyStar: false,
    onlyArchived: false,
    query: '',
    authorUin: '',
    page: 1,
    pageSize: 10,
    selectedUins: new Set(),
    inspectedUin: '',
    selectedPostId: '',
    state: null,
    moodTargetRows: [],
    restrictTargetRows: [],
    lbItems: [],
    lbIndex: 0,
    lbScale: 1,
    refreshTimer: null,
    confirmResolve: null,
  };

  const $ = (id) => document.getElementById(id);

  function api() {
    return window.pywebview && window.pywebview.api;
  }

  function escapeHtml(str) {
    return String(str ?? '')
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function avatarColor(uin) {
    let hash = 0;
    const text = String(uin || '');
    for (let i = 0; i < text.length; i++) {
      hash = ((hash << 5) - hash + text.charCodeAt(i)) | 0;
    }
    return AVATAR_COLORS[Math.abs(hash) % AVATAR_COLORS.length];
  }

  function avatarHtml(name, uin, avatarUrl, extraClass = '') {
    const initial = escapeHtml((String(name || uin || '友').trim() || '友')[0]);
    const bg = avatarColor(uin);
    if (avatarUrl) {
      return `<span class="avatar-circle ${extraClass}" style="background:${bg};"><img src="${escapeHtml(avatarUrl)}" alt="${initial}" loading="lazy" /></span>`;
    }
    return `<span class="avatar-circle ${extraClass}" style="background:${bg};">${initial}</span>`;
  }

  function moduleBadge(val) {
    if (val === '开放') return '<span class="badge badge-ok" title="开放">● 开放</span>';
    if (val === '空') return '<span class="badge badge-cyan" title="空列表（可访问）">◦ 空</span>';
    if (val === '拒绝') return '<span class="badge badge-danger" title="明确拒绝">✕ 拒绝</span>';
    if (val === '未知') return '<span class="badge badge-warn" title="未知（建议复查）">? 未知</span>';
    return `<span class="badge badge-muted" title="${escapeHtml(val || '未检测')}">○ ${escapeHtml(val || '未检测')}</span>`;
  }

  function statusBadge(val) {
    if (val === '正常开放') return '<span class="badge badge-ok">● 正常开放</span>';
    if (val === '拒绝访问') return '<span class="badge badge-danger">✕ 拒绝访问</span>';
    if (val === '部分开放') return '<span class="badge badge-warn">◐ 部分开放</span>';
    if (val === '待复查') return '<span class="badge badge-warn">? 待复查</span>';
    return `<span class="badge badge-muted">○ ${escapeHtml(val || '待检测')}</span>`;
  }

  function eventBadge(text) {
    const t = String(text || '');
    if (t.includes('拒绝') || t.includes('禁止访问')) return '<span class="badge badge-danger">权限收紧</span>';
    if (t.includes('限制') || t.includes('所有人可见')) return '<span class="badge badge-warn">对等限制</span>';
    if (t.includes('消失') || t.includes('新增')) return '<span class="badge badge-accent">名单变化</span>';
    if (t.includes('开放')) return '<span class="badge badge-ok">权限开放</span>';
    return '<span class="badge badge-muted">状态记录</span>';
  }

  function showToast(msg) {
    const el = $('toast');
    el.textContent = msg;
    el.classList.remove('hidden');
    clearTimeout(el._timer);
    el._timer = setTimeout(() => el.classList.add('hidden'), 3000);
  }

  function askConfirm(title, message, okLabel = '确认继续', danger = false) {
    return new Promise((resolve) => {
      ui.confirmResolve = resolve;
      $('confirm-title').textContent = title;
      $('confirm-message').textContent = message;
      const okBtn = $('btn-confirm-ok');
      okBtn.textContent = okLabel;
      okBtn.className = danger ? 'btn btn-danger' : 'btn btn-primary';
      $('dialog-confirm').showModal();
    });
  }

  function finishConfirm(accepted) {
    const dlg = $('dialog-confirm');
    if (dlg.open) dlg.close();
    if (ui.confirmResolve) {
      const fn = ui.confirmResolve;
      ui.confirmResolve = null;
      fn(Boolean(accepted));
    }
  }

  // --------------------------------------------------------------------------
  // State Fetching & Push Events from Python
  // --------------------------------------------------------------------------
  async function refreshState() {
    const bridge = api();
    if (!bridge) return;
    try {
      const data = await bridge.get_state(
        ui.query,
        ui.onlyStar,
        ui.kpiFilter,
        ui.authorUin,
        ui.page,
        ui.pageSize,
        ui.onlyArchived,
        ui.groupFilter
      );
      applyState(data);
    } catch (err) {
      showToast('状态刷新失败，请稍后重试');
    }
  }

  function scheduleRefresh(ms = 90) {
    clearTimeout(ui.refreshTimer);
    ui.refreshTimer = setTimeout(refreshState, ms);
  }

  window.__qzwEvent = (type, payload) => {
    payload = payload || {};
    if (type === 'status') {
      updateStatusChrome(payload.text, payload.busy, payload.mood_running, payload.mood_paused);
      if (payload.mood_running) {
        $('mood-status-box').textContent = payload.text || '';
      }
    } else if (type === 'busy') {
      if (ui.state) {
        ui.state.busy = Boolean(payload.busy);
      }
      if (!payload.busy) {
        setProgressBar(null);
      }
      updateControlLocks();
    } else if (type === 'detection') {
      if (typeof payload.percent === 'number') {
        setProgressBar(payload.percent);
      }
      scheduleRefresh(180);
    } else if (type === 'refresh') {
      scheduleRefresh(40);
    } else if (type === 'qr') {
      const img = $('qr-image');
      img.src = payload.data_uri || '';
      img.classList.remove('hidden');
      const ph = document.querySelector('#qr-stage .qr-placeholder');
      if (ph) ph.classList.add('hidden');
      const dlg = $('dialog-login');
      if (!dlg.open) dlg.showModal();
    } else if (type === 'qr_close') {
      const img = $('qr-image');
      img.removeAttribute('src');
      img.classList.add('hidden');
      const ph = document.querySelector('#qr-stage .qr-placeholder');
      if (ph) ph.classList.remove('hidden');
    } else if (type === 'login_success') {
      const dlg = $('dialog-login');
      if (dlg.open) dlg.close();
      showToast(payload.message || '登录成功');
      scheduleRefresh(40);
    } else if (type === 'notice') {
      showToast(payload.message || payload.title || '提示');
    } else if (type === 'mood_status') {
      $('mood-status-box').textContent = payload.text || '';
      updateMoodButtons(true, Boolean(payload.paused));
    } else if (type === 'mood_progress') {
      renderMoodProgress(payload);
    } else if (type === 'mood_done') {
      $('mood-status-box').textContent = payload.status || '抓取结束';
      updateMoodButtons(false, false);
      const fill = $('mood-progress-fill');
      const pct = $('mood-progress-pct');
      if (fill && !$('mood-progress-panel').classList.contains('hidden')) {
        fill.style.width = '100%';
        if (pct) pct.textContent = '100%';
      }
    }
  };

  // --------------------------------------------------------------------------
  // Rendering
  // --------------------------------------------------------------------------
  function applyState(st) {
    const prevAccount = ui.state ? ui.state.account : '';
    ui.state = st;
    if (prevAccount && prevAccount !== st.account) {
      ui.selectedUins.clear();
      ui.inspectedUin = '';
      ui.authorUin = '';
      ui.groupFilter = '';
      ui.page = 1;
    }

    // Keep only still-visible selected uins? Retain by uin if present in account friends
    const visibleSet = new Set(st.friends.map((f) => f.uin));
    for (const uin of [...ui.selectedUins]) {
      if (!visibleSet.has(uin)) ui.selectedUins.delete(uin);
    }
    if (!ui.inspectedUin || !visibleSet.has(ui.inspectedUin)) {
      ui.inspectedUin = st.friends.length ? st.friends[0].uin : '';
    }

    renderSidebar(st);
    renderKPIs(st);
    renderFriends(st);
    renderInspector(st);
    renderPosts(st);
    renderEvents(st);
    updateStatusChrome(st.status, st.busy, st.mood_running, st.mood_paused);
    updateControlLocks();
    updateSelectionDock();
  }

  function renderSidebar(st) {
    const sel = $('account-select');
    const accounts = st.accounts || [];
    if (!accounts.length && !st.account) {
      sel.innerHTML = '<option value="">尚无本地账号</option>';
    } else {
      const all = accounts.includes(st.account) || !st.account ? accounts : [st.account, ...accounts];
      sel.innerHTML = all.map((acc) => `<option value="${escapeHtml(acc)}" ${acc === st.account ? 'selected' : ''}>${escapeHtml(acc)}</option>`).join('');
    }
    const accAvatar = $('account-avatar');
    if (st.account_avatar_url) {
      accAvatar.innerHTML = `<img src="${escapeHtml(st.account_avatar_url)}" alt="" />`;
      accAvatar.title = `QQ ${st.account}`;
    } else {
      accAvatar.innerHTML = '<svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M20 21v-2a4 4 0 0 0-4-4H8a4 4 0 0 0-4 4v2"/><circle cx="12" cy="7" r="4"/></svg>';
      accAvatar.title = st.account ? `QQ ${st.account}（点「提取头像」可显示真实头像）` : '未加载账号';
    }

    const badge = $('online-badge');
    if (st.online) {
      badge.className = 'badge badge-ok badge-clickable';
      badge.textContent = '在线';
      badge.title = '点击检测当前账号 CK 与探测通道是否有效';
      badge.disabled = st.busy;
    } else if (st.has_saved_session) {
      badge.className = 'badge badge-muted badge-clickable';
      badge.textContent = '离线';
      badge.title = '点击验证并恢复本机保存的登录态';
      badge.disabled = st.busy;
    } else {
      badge.className = 'badge badge-muted badge-clickable';
      badge.textContent = '离线';
      badge.title = '当前离线 · 请先授权或扫码登录';
      badge.disabled = true;
    }

    const quickBtn = $('btn-session-quick');
    if (st.online) {
      quickBtn.textContent = '退出登录';
      quickBtn.dataset.mode = 'forget';
      quickBtn.disabled = st.busy;
    } else if (st.has_saved_session) {
      quickBtn.textContent = '恢复登录';
      quickBtn.dataset.mode = 'restore';
      quickBtn.disabled = st.busy;
    } else {
      quickBtn.textContent = '扫码登录';
      quickBtn.dataset.mode = 'qr';
      quickBtn.disabled = st.busy;
    }

    $('chk-save-session').checked = Boolean(st.save_session);
    $('nav-count-friends').textContent = st.stats.friends;
    $('nav-count-posts').textContent = st.stats.posts;
    $('nav-count-events').textContent = st.stats.events;
  }

  function renderKPIs(st) {
    $('kpi-friends').textContent = st.stats.friends;
    $('kpi-accessible').textContent = st.stats.accessible || 0;
    $('kpi-restricted').textContent = st.stats.restricted;
    $('kpi-pending').textContent = st.stats.pending;
    $('kpi-posts').textContent = st.stats.posts;
    $('kpi-events').textContent = st.stats.events;

    document.querySelectorAll('.kpi-card').forEach((btn) => {
      const k = btn.dataset.kpi;
      const isActive = (ui.view === 'friends' && ui.kpiFilter === k)
        || (ui.view === 'posts' && k === 'posts')
        || (ui.view === 'events' && k === 'events');
      btn.classList.toggle('active', isActive);
    });
  }

  function getRestrictRules() {
    const r = ui.state && Array.isArray(ui.state.restrict_rules) && ui.state.restrict_rules.length
      ? ui.state.restrict_rules
      : ['主页', '说说'];
    return r;
  }

  function formatRuleLabel(rules) {
    return (rules && rules.length ? rules : ['主页', '说说']).join('+');
  }

  function renderFriends(st) {
    const tbody = $('friends-tbody');
    const empty = $('friends-empty');
    const isRestricted = ui.kpiFilter === 'restricted';
    const rules = getRestrictRules();
    const eligibleCount = st.friends.filter((f) => f.restrict_eligible).length;
    const partialCount = st.friends.length - eligibleCount;

    const rulesBtn = $('btn-restrict-rules');
    if (rulesBtn) {
      rulesBtn.textContent = `规则：${formatRuleLabel(rules)}`;
    }

    const groupSel = $('group-filter-select');
    if (groupSel) {
      const choices = st.group_choices || [{ value: '', label: '全部分组', count: st.stats.friends || 0 }];
      const validValues = new Set(choices.map((c) => c.value));
      if (ui.groupFilter && !validValues.has(ui.groupFilter)) {
        ui.groupFilter = '';
      }
      groupSel.innerHTML = choices.map((c) => {
        const text = `${c.label} (${c.count})`;
        return `<option value="${escapeHtml(c.value)}" ${c.value === ui.groupFilter ? 'selected' : ''}>${escapeHtml(text)}</option>`;
      }).join('');
    }

    if (isRestricted) {
      let label = `存在明确拒绝 · 符合规则可反制 ${eligibleCount} 人`;
      if (partialCount > 0) label += ` / 其他拒绝 ${partialCount} 人`;
      if (ui.onlyStar) label += ' · 仅关注';
      if (ui.onlyArchived) label += ' · 仅看有归档';
      $('friends-filter-tag').textContent = label;
    } else {
      const filterNames = { all: '显示全部', accessible: '筛选：正常开放（全部可访问）', pending: '筛选：待检测 / 复查' };
      $('friends-filter-tag').textContent = (filterNames[ui.kpiFilter] || '显示全部')
        + (ui.onlyStar ? ' · 仅关注' : '')
        + (ui.onlyArchived ? ' · 仅看有归档' : '');
    }

    // In the "存在明确拒绝" view, promote "一键对等反制" as the primary action button.
    const batchRestrictBtn = $('btn-restrict-batch');
    const probeAllBtn = $('btn-probe-all');
    const moodListBtn = $('btn-mood-list');
    const actionTh = $('th-friend-action');
    if (isRestricted) {
      batchRestrictBtn.classList.remove('hidden');
      batchRestrictBtn.textContent = eligibleCount > 0 ? `一键对等反制 (${eligibleCount})` : '一键对等反制';
      batchRestrictBtn.disabled = !st.online || st.busy || eligibleCount === 0;
      probeAllBtn.className = 'btn btn-secondary btn-sm';
      probeAllBtn.textContent = '复查拒绝列表';
      moodListBtn.classList.add('hidden');
      actionTh.classList.remove('hidden');
    } else {
      batchRestrictBtn.classList.add('hidden');
      probeAllBtn.className = 'btn btn-primary btn-sm';
      probeAllBtn.textContent = '检测当前列表';
      moodListBtn.classList.remove('hidden');
      actionTh.classList.add('hidden');
    }

    if (!st.friends.length) {
      tbody.innerHTML = '';
      empty.classList.remove('hidden');
      $('chk-select-all').checked = false;
      return;
    }
    empty.classList.add('hidden');
    $('chk-select-all').checked = st.friends.length > 0 && st.friends.every((f) => ui.selectedUins.has(f.uin));

    tbody.innerHTML = st.friends.map((f) => {
      const checked = ui.selectedUins.has(f.uin);
      const inspected = ui.inspectedUin === f.uin;
      const actionCell = isRestricted
        ? `<td class="text-center">${
            f.restrict_eligible
              ? `<button type="button" class="btn btn-danger btn-xs" data-restrict-uin="${escapeHtml(f.uin)}" ${(!st.online || st.busy) ? 'disabled' : ''}>反制</button>`
              : '<span class="muted" style="font-size:11px;">未达规则</span>'
          }</td>`
        : '';
      return `
        <tr data-uin="${escapeHtml(f.uin)}" class="${checked ? 'selected' : ''} ${inspected ? 'inspected' : ''}">
          <td class="col-check">
            <input type="checkbox" class="row-check" data-uin="${escapeHtml(f.uin)}" ${checked ? 'checked' : ''} />
          </td>
          <td class="col-star">
            <button type="button" class="star-btn ${f.star ? 'starred' : ''}" data-star-uin="${escapeHtml(f.uin)}" title="关注 / 取消关注">${f.star ? '★' : '☆'}</button>
          </td>
          <td>
            <div class="friend-cell">
              ${avatarHtml(f.name, f.uin, f.avatar_url)}
              <div style="min-width:0;">
                <div class="friend-name">${escapeHtml(f.name)}</div>
                <div class="friend-sub-row">
                  <span class="friend-uin mono">${escapeHtml(f.uin)}</span>
                  ${f.group_name ? `<span class="group-pill" title="QQ 好友分组：${escapeHtml(f.group_name)}">${escapeHtml(f.group_name)}</span>` : ''}
                </div>
              </div>
            </div>
          </td>
          <td class="text-center">${moduleBadge(f['主页'])}</td>
          <td class="text-center">${moduleBadge(f['说说'])}</td>
          <td class="text-center">${moduleBadge(f['留言板'])}</td>
          <td>${statusBadge(f.status)}</td>
          <td>
            <div class="mono">${f.archived_posts} 条归档</div>
            <div class="cell-sub mono">${escapeHtml(f.time || '尚未检测')}</div>
          </td>
          ${actionCell}
        </tr>
      `;
    }).join('');
  }

  function renderInspector(st) {
    const box = $('friend-inspector');
    const f = st.friends.find((x) => x.uin === ui.inspectedUin);
    if (!f) {
      box.innerHTML = `
        <div class="empty-state" style="padding:36px 12px;">
          <div class="empty-icon">◎</div>
          <div class="empty-title">好友检视器</div>
          <div class="empty-sub">点击左侧列表中的任意好友，即可查看其三项权限矩阵、归档概况与单人快捷操作。</div>
        </div>
      `;
      return;
    }

    const recentEv = (st.events || []).find((e) => e.uin === f.uin);
    const rules = getRestrictRules();
    let noteText = '三项数据接口探测不含相册；拒绝访问仅表示当前账号读不到，不代表对方单独屏蔽。';
    if (f.restrict_eligible) {
      noteText = `满足当前反制规则（${rules.join(' + ')}均明确拒绝），可直接执行对等反制（加入本人空间禁止访问名单）。`;
    } else if (f.status === '正常开放') {
      noteText = '三项数据接口均正常可访问，可安全执行好友说说抓取或定期复查。';
    } else if (f.status === '待复查') {
      noteText = '存在「未知」检测项，系统未覆盖上次可比较的权限状态，建议稍后单独复查。';
    }

    box.innerHTML = `
      <div class="inspector-head">
        <div class="inspector-user">
          ${avatarHtml(f.name, f.uin, f.avatar_url, 'inspector-avatar')}
          <div style="min-width:0;">
            <div class="inspector-name">${escapeHtml(f.name)}</div>
            <div class="muted mono" style="font-size:11.5px;">QQ ${escapeHtml(f.uin)}</div>
          </div>
        </div>
        <button type="button" class="btn btn-secondary btn-xs" id="ins-star-btn">${f.star ? '★ 已关注' : '☆ 关注'}</button>
      </div>

      <div>
        <div class="inspector-section-label">三项无痕探测矩阵（不含相册）</div>
        <div class="matrix-3">
          <div class="matrix-cell"><span class="matrix-cell-label">主页</span>${moduleBadge(f['主页'])}</div>
          <div class="matrix-cell"><span class="matrix-cell-label">说说</span>${moduleBadge(f['说说'])}</div>
          <div class="matrix-cell"><span class="matrix-cell-label">留言板</span>${moduleBadge(f['留言板'])}</div>
        </div>
      </div>

      <div class="inspector-note">${escapeHtml(noteText)}</div>

      <div class="kv-list">
        <div class="kv-row"><span class="muted">所属分组</span><span>${f.group_name ? `<span class="group-pill">${escapeHtml(f.group_name)}</span>` : '<span class="muted">未分组（点「更新好友名单」同步）</span>'}</span></div>
        <div class="kv-row"><span class="muted">综合状态</span>${statusBadge(f.status)}</div>
        <div class="kv-row"><span class="muted">最近检测时间</span><span class="mono">${escapeHtml(f.time || '尚未检测')}</span></div>
        <div class="kv-row"><span class="muted">本地归档动态</span><span class="mono">${f.archived_posts} 条</span></div>
        <div class="kv-row"><span class="muted">最新归档时间</span><span class="mono">${escapeHtml(f.last_post_time || '—')}</span></div>
        ${recentEv ? `<div class="kv-row"><span class="muted">最近变化</span><span style="text-align:right;max-width:170px;">${escapeHtml(recentEv.event)}</span></div>` : ''}
      </div>

      <div class="inspector-actions">
        <div class="inspector-actions-row">
          <button type="button" class="btn btn-primary btn-sm" id="ins-probe-btn" ${st.busy ? 'disabled' : ''}>单人复查</button>
          <button type="button" class="btn btn-secondary btn-sm" id="ins-posts-btn">看 TA 动态</button>
        </div>
        <button type="button" class="btn btn-secondary btn-sm full-width" id="ins-mood-btn" ${(!st.online || st.busy) ? 'disabled' : ''}>抓取 TA 的全部说说</button>
        ${f.restrict_eligible ? `<button type="button" class="btn btn-danger-solid btn-sm full-width" id="ins-restrict-btn" ${(!st.online || st.busy) ? 'disabled' : ''}>对等反制（禁止看我空间）</button>` : ''}
      </div>
    `;

    $('ins-star-btn').onclick = () => toggleStarUins([f.uin]);
    $('ins-probe-btn').onclick = () => startProbe([f.uin]);
    $('ins-posts-btn').onclick = () => jumpToAuthor(f.uin);
    $('ins-mood-btn').onclick = () => openMoodDialog([f]);
    const rBtn = $('ins-restrict-btn');
    if (rBtn) rBtn.onclick = () => openRestrictDialog([f.uin]);
  }

  function renderPosts(st) {
    // Author selector (uses friend remark with QQ & post count)
    const authorSel = $('author-select');
    const choices = st.author_choices || [{ label: '全部好友', uin: '', count: 0 }];
    authorSel.innerHTML = choices.map((c) => {
      const text = c.uin ? `${c.name || c.label} · ${c.count} 条` : `全部好友（${c.count} 条）`;
      return `<option value="${escapeHtml(c.uin)}" ${c.uin === ui.authorUin ? 'selected' : ''}>${escapeHtml(text)}</option>`;
    }).join('');
    $('btn-all-authors').classList.toggle('hidden', !ui.authorUin);

    $('posts-summary').textContent = `共 ${st.posts_total} 条 · 从新到旧`;
    $('posts-page-label').textContent = st.posts_total ? `第 ${st.posts_page} / ${st.posts_total_pages} 页` : '第 0 / 0 页';
    $('btn-prev-page').disabled = st.posts_page <= 1;
    $('btn-next-page').disabled = st.posts_page >= st.posts_total_pages;

    $('btn-post-timeline').classList.toggle('active', ui.postMode === 'timeline');
    $('btn-post-list').classList.toggle('active', ui.postMode === 'list');
    $('posts-timeline').classList.toggle('hidden', ui.postMode !== 'timeline');
    $('posts-list-pane').classList.toggle('hidden', ui.postMode !== 'list');

    const posts = st.posts || [];
    const stream = $('posts-timeline');

    if (!posts.length) {
      stream.innerHTML = `
        <div class="panel empty-state">
          <div class="empty-icon">▤</div>
          <div class="empty-title">这里还没有已归档的动态</div>
          <div class="empty-sub">点击右上角「归档个人中心动态」，或在「好友与权限」中选择好友抓取说说，也可以清空搜索条件。</div>
        </div>
      `;
    } else {
      stream.innerHTML = posts.map((p, idx) => renderPostCard(p, idx)).join('');
    }

    // List mode
    const tbody = $('posts-list-tbody');
    if (!posts.length) {
      tbody.innerHTML = '<tr><td colspan="4" class="text-center muted" style="padding:32px;">暂无已归档动态</td></tr>';
      $('post-detail-pane').innerHTML = '<div class="empty-state"><div class="empty-sub">选择左侧动态查看完整正文与本地媒体</div></div>';
      return;
    }

    if (!ui.selectedPostId || !posts.some((p) => p.id === ui.selectedPostId)) {
      ui.selectedPostId = posts[0].id;
    }

    tbody.innerHTML = posts.map((p) => {
      const flat = (p.text || '（无正文）').replace(/\s+/g, ' ').trim();
      const short = flat.length > 64 ? flat.slice(0, 64) : flat;
      const moreTag = flat.length > 64 ? ` <span class="badge badge-muted mono">共 ${flat.length} 字</span>` : '';
      return `
      <tr data-post-id="${escapeHtml(p.id)}" class="${p.id === ui.selectedPostId ? 'selected inspected' : ''}">
        <td style="font-weight:600;white-space:nowrap;">${escapeHtml(p.name)}</td>
        <td class="mono muted">${escapeHtml(p.uin)}</td>
        <td class="mono muted" style="white-space:nowrap;">${escapeHtml(p.time)}</td>
        <td style="max-width:360px;line-height:1.45;word-break:break-word;">${escapeHtml(short)}${moreTag}</td>
      </tr>
    `;
    }).join('');

    const cur = posts.find((p) => p.id === ui.selectedPostId) || posts[0];
    renderPostDetail(cur);
  }

  function renderPostCard(p, postIdx) {
    const text = p.text || '';
    const isLong = text.length > 480 || text.split('\n').length > 8;
    const previewText = isLong ? text.slice(0, 480).split('\n').slice(0, 8).join('\n').trimEnd() : text;

    const media = p.media_items || [];
    const shownMedia = media.slice(0, 9);
    const gridClass = shownMedia.length === 1 ? 'count-1' : (shownMedia.length === 2 || shownMedia.length === 4 ? 'count-2' : 'count-multi');

    const mediaHtml = shownMedia.length ? `
      <div class="media-grid ${gridClass}">
        ${shownMedia.map((m, mi) => {
          if (m.kind === 'image' && m.url) {
            return `<button type="button" class="media-tile" data-lb-post="${postIdx}" data-lb-idx="${mi}"><img src="${escapeHtml(m.url)}" alt="${escapeHtml(m.name)}" loading="lazy" /></button>`;
          }
          if (m.kind === 'video') {
            return `<button type="button" class="media-tile media-video-tile" data-video-path="${escapeHtml(m.path)}"><span class="media-play-circle">▶</span><span>播放本地视频</span></button>`;
          }
          return `<div class="media-tile media-video-tile"><span class="muted">此文件暂不支持预览</span></div>`;
        }).join('')}
      </div>
      ${media.length > 9 ? `<button type="button" class="expand-btn" data-lb-post="${postIdx}" data-lb-idx="9">查看其余 ${media.length - 9} 项本地媒体 ›</button>` : ''}
    ` : '';

    const missingHtml = p.missing_media > 0
      ? `<div class="media-missing-note">${p.missing_media} 项媒体尚未下载或已移走（离线阅读不会自动拉取远程链接）</div>`
      : '';

    const likeCountText = p.like_count !== null && p.like_count !== undefined ? `赞 ${p.like_count}` : '赞 未记录';
    const commentCountText = p.comment_count !== null && p.comment_count !== undefined ? `评论 ${p.comment_count}` : '评论 未记录';

    const likes = p.like_names || [];
    let likesLine = '';
    if (likes.length) {
      const shown = likes.slice(0, 12).join('、') + (likes.length > 12 ? ` 等 ${likes.length} 人` : '');
      likesLine = `<div class="likes-line">♥ ${escapeHtml(shown)} 赞了这条动态</div>`;
    }

    const comments = p.comments || [];
    const initialComments = comments.slice(0, 4);
    const commentItemsHtml = initialComments.map((c) => `
      <div class="comment-item ${c.depth ? 'reply' : ''}">
        <span class="comment-author">${escapeHtml(c.name)}${c.depth ? ' 回复' : ''}：</span>
        <span>${escapeHtml(c.text)}</span>
        ${c.time ? `<span class="comment-time mono">${escapeHtml(c.time)}</span>` : ''}
      </div>
    `).join('');

    const socialHtml = (likes.length || comments.length) ? `
      <div class="social-box">
        ${likesLine}
        ${comments.length ? `
          <div class="comment-list" data-comments-for="${postIdx}">
            ${commentItemsHtml}
          </div>
          ${comments.length > 4 ? `<button type="button" class="expand-btn" data-more-comments="${postIdx}" data-shown="4">查看更多评论（剩余 ${comments.length - 4} 条）</button>` : ''}
        ` : ''}
      </div>
    ` : '';

    return `
      <article class="post-card">
        <div class="post-head">
          <div class="post-author-row">
            ${avatarHtml(p.name, p.uin, p.avatar_url, 'post-avatar')}
            <div style="min-width:0;">
              <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
                <button type="button" class="post-author-btn" data-author-jump="${escapeHtml(p.uin)}">${escapeHtml(p.name)}</button>
                ${p.nickname ? `<span class="muted" style="font-size:11.5px;">昵称 ${escapeHtml(p.nickname)}</span>` : ''}
                ${p.pinned ? '<span class="badge badge-warn">置顶说说</span>' : ''}
              </div>
              <div class="post-meta-line mono">
                <span>${escapeHtml(p.time)}</span>
                <span>·</span>
                <span>QQ ${escapeHtml(p.uin)}</span>
              </div>
            </div>
          </div>
          ${p.files.length ? `<button type="button" class="btn btn-ghost btn-xs" data-open-media="${postIdx}">本地媒体目录</button>` : '<span class="muted mono" style="font-size:11px;">本地归档</span>'}
        </div>

        <div class="post-body" data-post-body="${postIdx}">${escapeHtml(previewText || '分享了一条动态')}</div>
        ${isLong ? `<button type="button" class="expand-btn" data-expand-post="${postIdx}" data-expanded="0">展开全文（共 ${text.length} 字）</button>` : ''}
        ${p.text_truncated ? '<div class="trunc-note">ⓘ 当前正文可能不完整，归档接口仅返回了摘要部分。</div>' : ''}
        ${mediaHtml}
        ${missingHtml}

        <div class="post-stats-row">
          <span>${likeCountText} &nbsp;·&nbsp; ${commentCountText}</span>
          ${media.some((m) => m.kind === 'image') ? '<span class="mono" style="font-size:11px;">点击图片进入暗房灯箱</span>' : ''}
        </div>
        ${socialHtml}
      </article>
    `;
  }

  function renderPostDetail(p) {
    const pane = $('post-detail-pane');
    const likes = (p.like_names || []).join('、');
    pane.innerHTML = `
      <div style="display:flex;align-items:center;justify-content:space-between;gap:8px;">
        <div style="font-weight:700;font-size:14.5px;">${escapeHtml(p.name)} <span class="mono muted" style="font-weight:400;font-size:12px;">(${escapeHtml(p.uin)})</span></div>
        <span class="mono muted" style="font-size:11.5px;">${escapeHtml(p.time)}</span>
      </div>
      <div class="post-body">${escapeHtml(p.text || '（无文字内容）')}</div>
      ${p.text_truncated ? '<div class="trunc-note">ⓘ 说说列表仅返回了部分长文，当前正文可能不完整。</div>' : ''}
      <div class="inspector-note">
        <div><strong>点赞：</strong>${escapeHtml(likes || '无记录')}</div>
        <div style="margin-top:4px;"><strong>评论：</strong>${(p.comments || []).length} 条</div>
        <div style="margin-top:4px;"><strong>本地媒体：</strong>${(p.files || []).length} 项已保存</div>
      </div>
      <div style="display:flex;justify-content:flex-end;">
        <button type="button" class="btn btn-secondary btn-sm" id="btn-detail-open-media" ${p.files.length ? '' : 'disabled'}>打开此动态的本地媒体</button>
      </div>
    `;
    const btn = $('btn-detail-open-media');
    if (btn) btn.onclick = () => openPostMediaDir(p.files);
  }

  function renderEvents(st) {
    const box = $('events-list');
    const list = st.events || [];
    if (!list.length) {
      box.innerHTML = `
        <div class="empty-state">
          <div class="empty-icon">∿</div>
          <div class="empty-title">暂无变化记录</div>
          <div class="empty-sub">当检测到好友权限变更、名单变化或执行对等限制时，系统会按观察时间记录在这里。</div>
        </div>
      `;
      return;
    }
    box.innerHTML = list.map((e) => `
      <div class="event-row">
        <div class="event-main">
          ${eventBadge(e.event)}
          <div style="min-width:0;">
            <div class="event-who">${escapeHtml(e.name || e.uin)} <span class="mono muted" style="font-weight:400;">(${escapeHtml(e.uin)})</span></div>
            <div class="event-detail">${escapeHtml(e.event)}</div>
          </div>
        </div>
        <div class="event-time mono">${escapeHtml(e.time)}</div>
      </div>
    `).join('');
  }

  function setProgressBar(percent) {
    const fill = $('progress-fill');
    if (!fill) return;
    if (typeof percent === 'number' && !Number.isNaN(percent)) {
      fill.className = 'progress-fill-determinate';
      fill.style.width = `${Math.max(2, Math.min(100, percent))}%`;
    } else {
      fill.className = 'progress-runner';
      fill.style.width = '';
    }
  }

  function updateStatusChrome(text, busy, moodRunning, moodPaused) {
    $('status-text').textContent = text || '';
    $('progress-bar').classList.toggle('hidden', !busy);
    if (!busy) setProgressBar(null);
    $('btn-cancel-task').classList.toggle('hidden', !busy);
    const dot = $('status-indicator');
    dot.className = 'status-dot' + (busy ? ' busy' : (ui.state && !ui.state.online ? ' offline' : ''));
    if (moodRunning !== undefined) {
      updateMoodButtons(Boolean(moodRunning), Boolean(moodPaused));
    }
  }

  function updateControlLocks() {
    const st = ui.state;
    if (!st) return;
    const onlineIdle = st.online && !st.busy;
    $('account-select').disabled = st.busy;
    $('btn-open-login').disabled = st.busy;
    const removeAccBtn = $('btn-remove-account');
    if (removeAccBtn) removeAccBtn.disabled = st.busy || !st.account;
    $('btn-sync-friends').disabled = !onlineIdle;
    $('btn-probe-all').disabled = st.busy || !st.friends.length;
    const friendAvatarBtn = $('btn-cache-friend-avatars');
    if (friendAvatarBtn) friendAvatarBtn.disabled = st.busy || !st.account;
    $('btn-mood-list').disabled = !onlineIdle || !st.friends.length;
    $('chk-auto-restrict').disabled = st.busy;
    $('btn-restrict-rules').disabled = st.busy;
    const eligibleCount = st.friends.filter((f) => f.restrict_eligible).length;
    $('btn-restrict-batch').disabled = !onlineIdle || eligibleCount === 0;
    $('btn-archive-now').disabled = !onlineIdle;
    $('chk-timer').disabled = !st.online || st.busy;
    $('chk-timer').checked = Boolean(st.timer && st.timer.enabled);
    $('timer-pill').classList.toggle('hidden', !(st.timer && st.timer.enabled));
    $('btn-cache-avatars').disabled = st.busy || !st.posts_total;
    $('btn-export-csv').disabled = !st.account;
    $('btn-open-export-dir').disabled = !st.account;
    $('btn-quick-moods').disabled = !onlineIdle;
    $('btn-quick-restrict').disabled = !onlineIdle;

    $('btn-login-local').disabled = st.busy;
    $('btn-login-qr').disabled = st.busy;
    $('chk-save-session').disabled = st.busy;
    const verifyBtn = $('btn-verify-session');
    if (verifyBtn) verifyBtn.disabled = st.busy || (!st.online && !st.has_saved_session);
    $('btn-restore-session').disabled = st.busy || !st.has_saved_session;
    $('btn-forget-session').disabled = st.busy || !st.account;
  }

  function updateSelectionDock() {
    const dock = $('selection-dock');
    const st = ui.state;
    const show = ui.view === 'friends' && ui.selectedUins.size > 0;
    dock.classList.toggle('hidden', !show);
    if (show) {
      $('dock-count').textContent = `已选 ${ui.selectedUins.size} 位`;
      const onlineIdle = st && st.online && !st.busy;
      $('btn-probe-selected').disabled = Boolean(st && st.busy);
      $('btn-mood-selected').disabled = !onlineIdle;
      $('btn-star-selected').disabled = Boolean(st && st.busy);
      $('btn-restrict-selected').disabled = !onlineIdle;
    }
  }

  function updateMoodButtons(running, paused) {
    const st = ui.state;
    $('btn-mood-start').disabled = running || !(st && st.online && !st.busy);
    $('btn-mood-pause').disabled = !running;
    $('btn-mood-pause').textContent = paused ? '继续' : '暂停';
    $('btn-mood-skip').disabled = !running;
    $('btn-mood-stop').disabled = !running;
    document.querySelectorAll('#mood-options input').forEach((el) => { el.disabled = running; });
  }

  // --------------------------------------------------------------------------
  // View & Navigation Helpers
  // --------------------------------------------------------------------------
  function setView(view) {
    ui.view = view;
    document.querySelectorAll('.nav-item[data-view]').forEach((b) => {
      b.classList.toggle('active', b.dataset.view === view);
    });
    $('view-friends').classList.toggle('hidden', view !== 'friends');
    $('view-posts').classList.toggle('hidden', view !== 'posts');
    $('view-events').classList.toggle('hidden', view !== 'events');
    if (ui.state) renderKPIs(ui.state);
    updateSelectionDock();
  }

  function jumpToAuthor(uin) {
    ui.authorUin = uin;
    ui.query = '';
    $('search-input').value = '';
    $('btn-clear-search').classList.add('hidden');
    ui.page = 1;
    ui.postMode = 'timeline';
    setView('posts');
    refreshState();
  }

  // --------------------------------------------------------------------------
  // Actions calling Python Backend
  // --------------------------------------------------------------------------
  async function toggleStarUins(uins) {
    const res = await api().toggle_star(uins);
    if (!res.ok && res.error) showToast(res.error);
    await refreshState();
  }

  async function startProbe(uins) {
    if (!ui.state) return;
    if (!ui.state.online) {
      const goLogin = await askConfirm(
        '需要登录当前账号',
        '本地检测记录可以重复复查。请先通过「本机 QQ 授权」或「扫码登录」上线，再执行无痕权限检测。\n\n现在打开授权弹窗？',
        '打开授权登录'
      );
      if (goLogin) $('dialog-login').showModal();
      return;
    }
    if (!uins.length) {
      showToast('请先选择至少一位好友');
      return;
    }
    const delay = parseFloat($('input-probe-delay').value);
    const concurrency = parseInt($('input-probe-concurrency').value, 10);
    const autoRestrict = Boolean($('chk-auto-restrict').checked);
    if (Number.isNaN(delay) || delay < 0.3 || delay > 120) {
      showToast('为避免接口风控，检测间隔需在 0.3 到 120 秒之间');
      return;
    }
    if (Number.isNaN(concurrency) || concurrency < 1 || concurrency > 4) {
      showToast('为保障稳定安全，并发数需在 1 到 4 之间');
      return;
    }
    const ruleText = getRestrictRules().join(' + ');
    const autoLine = autoRestrict
      ? `\n\n【已开启检测后自动反制】检测结束后，将按已保存规则自动把「${ruleText}」均明确拒绝的好友加入本人空间禁止访问名单（若本人空间为所有人可见会自动停止）。`
      : '';
    const ok = await askConfirm(
      autoRestrict ? '确认无痕检测并自动对等反制' : '确认无痕权限检测',
      `即将通过数据接口检测 ${uins.length} 位好友的个人信息、说说和留言板（${concurrency} 并发 · 间隔 ${delay} 秒 + 随机抖动与限流熔断保护），不打开对方主页。${autoLine}\n\n${RISK_TEXT}`,
      autoRestrict ? '开始检测并自动反制' : '开始检测',
      autoRestrict
    );
    if (!ok) return;
    setProgressBar(2);
    const res = await api().probe_friends(uins, delay, concurrency, autoRestrict);
    if (!res.ok && res.error) showToast(res.error);
  }

  function renderMoodProgress(info) {
    const panel = $('mood-progress-panel');
    if (!panel || !info) return;
    panel.classList.remove('hidden');
    const fIdx = info.friend_index || 0;
    const fTotal = info.friend_total || 0;
    const iDone = info.item_done || 0;
    const iTarget = info.item_target || 0;
    const pct = Math.max(0, Math.min(100, Number(info.percent || 0)));

    const who = info.name ? ` · ${info.name}` : '';
    $('mood-progress-friends').textContent = `好友 ${fIdx}/${fTotal}${who}`;
    if (info.stage === 'done') {
      $('mood-progress-items').textContent = `总保存 ${info.total_saved || 0} 条`;
    } else if (iTarget > 0) {
      $('mood-progress-items').textContent = `当前 ${iDone}/${iTarget} 条`;
    } else {
      $('mood-progress-items').textContent = `当前已抓 ${iDone} 条`;
    }
    $('mood-progress-pct').textContent = `${pct}%`;
    $('mood-progress-fill').style.width = `${pct}%`;

    const parts = [`累计保存 ${info.total_saved || 0} 条`, `新增 ${info.total_new || 0} 条`, `已完成 ${info.completed || 0}/${fTotal} 人`];
    if (info.stage === 'media' && info.media_total > 0) {
      parts.unshift(`下载媒体 ${info.media_done}/${info.media_total}`);
    }
    if (info.skipped) parts.push(`跳过 ${info.skipped}`);
    if (info.denied) parts.push(`无权限 ${info.denied}`);
    if (info.failed) parts.push(`失败 ${info.failed}`);
    $('mood-progress-meta').textContent = parts.join(' · ');
  }

  function openMoodDialog(rows) {
    if (!ui.state || !ui.state.online) {
      showToast('请先登录当前账号再抓取说说');
      $('dialog-login').showModal();
      return;
    }
    if (!rows.length) {
      showToast('请先选择至少一位好友');
      return;
    }
    ui.moodTargetRows = rows;
    const names = rows.slice(0, 3).map((r) => r.name || r.uin).join('、') + (rows.length > 3 ? '等' : '');
    $('mood-target-summary').textContent = `本轮 ${rows.length} 位好友 · ${names}`;
    if (!ui.state.mood_running) {
      $('mood-progress-panel').classList.add('hidden');
      $('mood-progress-fill').style.width = '0%';
      $('mood-progress-pct').textContent = '0%';
    }
    $('chk-mood-media').checked = $('chk-save-media').checked;
    $('mood-status-box').textContent = '等待开始 · 每位好友独立分页，历史归档永久保留';
    updateMoodButtons(false, false);
    $('dialog-mood').showModal();
  }

  function openRestrictRulesDialog() {
    const rules = new Set(getRestrictRules());
    document.querySelectorAll('#dialog-restrict-rules .rule-check').forEach((el) => {
      el.checked = rules.has(el.value);
    });
    updateRulePreviewText();
    $('dialog-restrict-rules').showModal();
  }

  function updateRulePreviewText() {
    const chosen = [...document.querySelectorAll('#dialog-restrict-rules .rule-check:checked')].map((el) => el.value);
    $('rule-preview-text').textContent = chosen.length
      ? `当前将保存规则：${chosen.join(' + ')} 均明确拒绝时执行对等反制`
      : '请至少勾选一项明确拒绝条件';
    $('btn-save-restrict-rules').disabled = chosen.length === 0;
  }

  async function openRestrictDialog(uins) {
    if (!ui.state || !ui.state.online) {
      showToast('请先登录当前账号再执行对等反制');
      $('dialog-login').showModal();
      return;
    }
    const scope = uins.length ? uins : ui.state.friends.map((f) => f.uin);
    const res = await api().get_restriction_candidates(scope);
    if (!res.ok) {
      showToast(res.error || '无法读取候选名单');
      return;
    }
    const rules = res.rules && res.rules.length ? res.rules : getRestrictRules();
    const candidates = res.candidates || [];
    if (!candidates.length) {
      showToast(`当前列表中没有满足规则（${rules.join(' + ')}均明确拒绝）的好友`);
      return;
    }
    ui.restrictTargetRows = candidates;
    $('restrict-summary').textContent = `当前账号 ${res.account} · 生效规则「${rules.join(' + ')}均拒绝」 · 共 ${candidates.length} 位好友`;
    $('restrict-rule-notice').textContent = `以下好友满足已保存的反制规则（${rules.join(' + ')}均明确拒绝）。确认后将逐一加入本人空间禁止访问名单，不会设置「仅聊天」或删除好友；本人空间为「所有人可见」时会自动停止。`;
    $('restrict-tbody').innerHTML = candidates.map((r) => `
      <tr>
        <td style="font-weight:600;">${escapeHtml(r.name || r.uin)}</td>
        <td class="mono">${escapeHtml(r.uin)}</td>
        <td class="mono muted">${escapeHtml(r.time || '时间未记录')}</td>
      </tr>
    `).join('');
    $('dialog-restrict').showModal();
  }

  async function openPostMediaDir(files) {
    const res = await api().open_post_media_dir(files || []);
    if (!res.ok && res.error) showToast(res.error);
  }

  // --------------------------------------------------------------------------
  // Lightbox
  // --------------------------------------------------------------------------
  function openLightbox(items, index) {
    const images = items.filter((m) => m.kind === 'image' && m.url);
    if (!images.length) return;
    ui.lbItems = images;
    ui.lbIndex = Math.max(0, Math.min(index, images.length - 1));
    ui.lbScale = 1;
    renderLightbox();
    $('dialog-lightbox').showModal();
  }

  function renderLightbox() {
    const cur = ui.lbItems[ui.lbIndex];
    if (!cur) return;
    $('lb-title').textContent = `本地图片暗房 · ${cur.name}`;
    $('lb-counter').textContent = `${ui.lbIndex + 1} / ${ui.lbItems.length}`;
    $('lb-zoom').textContent = `${Math.round(ui.lbScale * 100)}%`;
    const img = $('lb-img');
    img.src = cur.url;
    img.style.transform = `scale(${ui.lbScale})`;
  }

  function stepLightbox(delta) {
    if (!ui.lbItems.length) return;
    ui.lbIndex = (ui.lbIndex + delta + ui.lbItems.length) % ui.lbItems.length;
    ui.lbScale = 1;
    renderLightbox();
  }

  // --------------------------------------------------------------------------
  // Event Binding
  // --------------------------------------------------------------------------
  function bindEvents() {
    // Sidebar nav
    document.querySelectorAll('.nav-item[data-view]').forEach((btn) => {
      btn.addEventListener('click', () => setView(btn.dataset.view));
    });

    // Account switch
    $('account-select').addEventListener('change', async (e) => {
      if (e.target.value) {
        const res = await api().open_account(e.target.value, true);
        if (res.ok && res.state) applyState(res.state);
        else if (res.error) showToast(res.error);
      }
    });

    const triggerVerifySession = async () => {
      const res = await api().verify_session();
      if (!res.ok && res.error) showToast(res.error);
    };
    $('online-badge').addEventListener('click', triggerVerifySession);
    $('btn-open-login').addEventListener('click', () => $('dialog-login').showModal());
    const syncRemoveAccountModal = () => {
      const mode = document.querySelector('input[name="remove-account-mode"]:checked')?.value || 'session';
      const isAll = mode === 'all';
      $('remove-account-warning').classList.toggle('hidden', !isAll);
      const confirmBtn = $('btn-confirm-remove-account');
      confirmBtn.textContent = isAll ? '确认彻底移除账号' : '确认清除登录信息';
      confirmBtn.className = isAll ? 'btn btn-danger-solid' : 'btn btn-danger';
    };
    document.querySelectorAll('input[name="remove-account-mode"]').forEach((radio) => {
      radio.addEventListener('change', syncRemoveAccountModal);
    });
    $('btn-remove-account').addEventListener('click', () => {
      if (!ui.state || !ui.state.account) return;
      $('remove-account-sub').textContent = `当前账号：QQ ${ui.state.account}` + (ui.state.has_saved_session ? '（已保存本地登录态）' : '（当前无已保存登录态）');
      const defaultRadio = document.querySelector('input[name="remove-account-mode"][value="session"]');
      if (defaultRadio) defaultRadio.checked = true;
      syncRemoveAccountModal();
      $('dialog-remove-account').showModal();
    });
    $('btn-confirm-remove-account').addEventListener('click', async () => {
      if (!ui.state || !ui.state.account) return;
      const account = ui.state.account;
      const mode = document.querySelector('input[name="remove-account-mode"]:checked')?.value || 'session';
      const deleteArchive = mode === 'all';
      $('dialog-remove-account').close();
      const res = await api().remove_account(account, deleteArchive);
      if (res.ok) {
        if (res.state) applyState(res.state);
        showToast(deleteArchive ? `已彻底移除账号 ${account} 及本地归档` : `已清除账号 ${account} 的登录信息`);
      } else if (res.error) {
        showToast(res.error);
      }
    });
    $('btn-session-quick').addEventListener('click', async (e) => {
      const mode = e.currentTarget.dataset.mode;
      if (mode === 'forget') {
        const res = await api().forget_session();
        if (res.ok) showToast('已退出并清除本机保存的登录状态');
      } else if (mode === 'restore') {
        await api().restore_session();
      } else {
        $('dialog-login').showModal();
        await api().login_qr();
      }
    });

    $('btn-traceless-info').addEventListener('click', () => $('dialog-traceless').showModal());

    // Search
    let searchDebounce = null;
    $('search-input').addEventListener('input', (e) => {
      ui.query = e.target.value;
      $('btn-clear-search').classList.toggle('hidden', !ui.query);
      ui.page = 1;
      clearTimeout(searchDebounce);
      searchDebounce = setTimeout(refreshState, 160);
    });
    $('search-input').addEventListener('keydown', (e) => {
      if (e.key === 'Enter') {
        clearTimeout(searchDebounce);
        refreshState();
      }
    });
    $('btn-clear-search').addEventListener('click', () => {
      ui.query = '';
      $('search-input').value = '';
      $('btn-clear-search').classList.add('hidden');
      ui.page = 1;
      refreshState();
    });

    // Topbar actions
    $('btn-sync-friends').addEventListener('click', async () => {
      const res = await api().sync_friends();
      if (!res.ok && res.error) showToast(res.error);
    });
    $('btn-export-csv').addEventListener('click', async () => {
      const res = await api().export_csv(ui.view, ui.query, ui.onlyStar, ui.kpiFilter, ui.authorUin, ui.groupFilter);
      if (res.ok) showToast(`已导出 ${res.count} 条记录为 CSV`);
      else if (!res.cancelled && res.error) showToast(res.error);
    });
    $('btn-open-export-dir').addEventListener('click', async () => {
      const res = await api().open_export_dir();
      if (!res.ok && res.error) showToast(res.error);
    });

    // KPI click filter
    document.querySelectorAll('.kpi-card').forEach((btn) => {
      btn.addEventListener('click', () => {
        const k = btn.dataset.kpi;
        if (k === 'posts') {
          ui.authorUin = '';
          ui.query = '';
          $('search-input').value = '';
          $('btn-clear-search').classList.add('hidden');
          ui.page = 1;
          setView('posts');
          refreshState();
          return;
        }
        if (k === 'events') {
          setView('events');
          refreshState();
          return;
        }
        ui.kpiFilter = k;
        setView('friends');
        refreshState();
      });
    });

    // Friends controls
    const SPEED_MAP = {
      safe: { concurrency: 1, delay: 1.5 },
      balanced: { concurrency: 2, delay: 0.8 },
      fast: { concurrency: 3, delay: 0.4 },
    };
    const syncPresetButtons = () => {
      const c = parseInt($('input-probe-concurrency').value, 10);
      const d = parseFloat($('input-probe-delay').value);
      document.querySelectorAll('#speed-presets .seg-btn').forEach((b) => {
        const cfg = SPEED_MAP[b.dataset.speed];
        b.classList.toggle('active', Boolean(cfg && cfg.concurrency === c && Math.abs(cfg.delay - d) < 1e-6));
      });
    };
    document.querySelectorAll('#speed-presets .seg-btn').forEach((btn) => {
      btn.addEventListener('click', () => {
        const cfg = SPEED_MAP[btn.dataset.speed];
        if (!cfg) return;
        $('input-probe-concurrency').value = String(cfg.concurrency);
        $('input-probe-delay').value = String(cfg.delay);
        syncPresetButtons();
      });
    });
    $('input-probe-concurrency').addEventListener('input', syncPresetButtons);
    $('input-probe-delay').addEventListener('input', syncPresetButtons);

    $('chk-only-star').addEventListener('change', (e) => {
      ui.onlyStar = e.target.checked;
      refreshState();
    });
    $('chk-only-archived').addEventListener('change', (e) => {
      ui.onlyArchived = e.target.checked;
      refreshState();
    });
    $('chk-auto-restrict').addEventListener('change', (e) => {
      $('wrap-auto-restrict').classList.toggle('armed', e.target.checked);
    });
    $('btn-restrict-rules').addEventListener('click', openRestrictRulesDialog);
    $('btn-restrict-open-rules').addEventListener('click', () => {
      $('dialog-restrict').close();
      openRestrictRulesDialog();
    });
    document.querySelectorAll('#dialog-restrict-rules .rule-check').forEach((el) => {
      el.addEventListener('change', updateRulePreviewText);
    });
    $('btn-save-restrict-rules').addEventListener('click', async () => {
      const chosen = [...document.querySelectorAll('#dialog-restrict-rules .rule-check:checked')].map((el) => el.value);
      const res = await api().set_restrict_rules(chosen);
      if (res.ok) {
        $('dialog-restrict-rules').close();
        showToast(`已保存反制规则：${res.rules.join(' + ')} 均明确拒绝`);
        await refreshState();
      } else if (res.error) {
        showToast(res.error);
      }
    });
    $('btn-restrict-batch').addEventListener('click', () => {
      if (!ui.state) return;
      const selected = [...ui.selectedUins];
      openRestrictDialog(selected.length ? selected : ui.state.friends.map((f) => f.uin));
    });
    $('chk-select-all').addEventListener('change', (e) => {
      if (!ui.state) return;
      if (e.target.checked) ui.state.friends.forEach((f) => ui.selectedUins.add(f.uin));
      else ui.selectedUins.clear();
      renderFriends(ui.state);
      updateSelectionDock();
    });
    $('btn-probe-all').addEventListener('click', () => {
      if (!ui.state) return;
      startProbe(ui.state.friends.map((f) => f.uin));
    });
    $('btn-mood-list').addEventListener('click', () => {
      if (!ui.state) return;
      openMoodDialog(ui.state.friends);
    });
    $('btn-quick-moods').addEventListener('click', () => {
      if (!ui.state) return;
      const selected = ui.state.friends.filter((f) => ui.selectedUins.has(f.uin));
      openMoodDialog(selected.length ? selected : ui.state.friends);
    });
    $('btn-quick-restrict').addEventListener('click', () => {
      openRestrictDialog([...ui.selectedUins]);
    });

    // Friends table delegation
    $('friends-tbody').addEventListener('click', (e) => {
      const restrictBtn = e.target.closest('[data-restrict-uin]');
      if (restrictBtn) {
        e.stopPropagation();
        openRestrictDialog([restrictBtn.dataset.restrictUin]);
        return;
      }
      const starBtn = e.target.closest('[data-star-uin]');
      if (starBtn) {
        e.stopPropagation();
        toggleStarUins([starBtn.dataset.starUin]);
        return;
      }
      const check = e.target.closest('.row-check');
      if (check) {
        e.stopPropagation();
        const uin = check.dataset.uin;
        if (check.checked) ui.selectedUins.add(uin);
        else ui.selectedUins.delete(uin);
        renderFriends(ui.state);
        updateSelectionDock();
        return;
      }
      const tr = e.target.closest('tr[data-uin]');
      if (tr) {
        ui.inspectedUin = tr.dataset.uin;
        renderFriends(ui.state);
        renderInspector(ui.state);
      }
    });
    $('friends-tbody').addEventListener('dblclick', (e) => {
      const tr = e.target.closest('tr[data-uin]');
      if (tr) jumpToAuthor(tr.dataset.uin);
    });

    // Selection dock buttons
    $('btn-probe-selected').addEventListener('click', () => startProbe([...ui.selectedUins]));
    $('btn-mood-selected').addEventListener('click', () => {
      if (!ui.state) return;
      openMoodDialog(ui.state.friends.filter((f) => ui.selectedUins.has(f.uin)));
    });
    $('btn-star-selected').addEventListener('click', () => toggleStarUins([...ui.selectedUins]));
    $('btn-restrict-selected').addEventListener('click', () => openRestrictDialog([...ui.selectedUins]));
    $('btn-clear-selection').addEventListener('click', () => {
      ui.selectedUins.clear();
      if (ui.state) renderFriends(ui.state);
      updateSelectionDock();
    });

    // Posts controls
    $('btn-post-timeline').addEventListener('click', () => { ui.postMode = 'timeline'; if (ui.state) renderPosts(ui.state); });
    $('btn-post-list').addEventListener('click', () => { ui.postMode = 'list'; if (ui.state) renderPosts(ui.state); });
    $('author-select').addEventListener('change', (e) => {
      ui.authorUin = e.target.value;
      ui.page = 1;
      refreshState();
    });
    $('btn-all-authors').addEventListener('click', () => {
      ui.authorUin = '';
      ui.query = '';
      $('search-input').value = '';
      $('btn-clear-search').classList.add('hidden');
      ui.page = 1;
      refreshState();
    });
    $('btn-prev-page').addEventListener('click', () => { if (ui.page > 1) { ui.page -= 1; refreshState(); } });
    $('btn-next-page').addEventListener('click', () => {
      if (ui.state && ui.page < ui.state.posts_total_pages) { ui.page += 1; refreshState(); }
    });
    $('btn-scroll-top').addEventListener('click', () => {
      document.querySelector('.content-scroll').scrollTo({ top: 0, behavior: 'smooth' });
    });

    $('btn-archive-now').addEventListener('click', async () => {
      const pages = parseInt($('input-archive-pages').value, 10);
      const media = $('chk-save-media').checked;
      if (Number.isNaN(pages) || pages < 1 || pages > 100) {
        showToast('归档页数需在 1 到 100 之间');
        return;
      }
      const ok = await askConfirm('确认读取个人中心动态', `将读取个人中心最近 ${pages} 页可见动态${media ? '并下载本地媒体' : ''}。\n\n${RISK_TEXT}`, '开始归档');
      if (!ok) return;
      const res = await api().archive_now(pages, media, false);
      if (!res.ok && res.error) showToast(res.error);
    });

    $('chk-timer').addEventListener('change', async (e) => {
      const enabled = e.target.checked;
      const mins = parseInt($('input-timer-minutes').value, 10);
      const pages = parseInt($('input-archive-pages').value, 10);
      const media = $('chk-save-media').checked;
      if (enabled) {
        const ok = await askConfirm(
          '启用定时归档',
          `程序运行期间，每 ${mins} 分钟通过数据接口读取一次个人中心最近 ${pages} 页动态，不打开好友主页。关闭程序后自动停止，不会建立后台计划任务。\n\n是否启用？`,
          '启用定时归档'
        );
        if (!ok) {
          e.target.checked = false;
          return;
        }
      }
      const res = await api().toggle_timer(enabled, mins, pages, media);
      if (!res.ok) {
        e.target.checked = !enabled;
        if (res.error) showToast(res.error);
      }
      await refreshState();
    });

    $('group-filter-select').addEventListener('change', (e) => {
      ui.groupFilter = e.target.value;
      refreshState();
    });
    $('btn-cache-friend-avatars').addEventListener('click', async () => {
      if (!ui.state || !ui.state.account) return;
      const uins = (ui.state.friends || []).map((f) => f.uin).filter(Boolean);
      const countText = uins.length ? `本人及当前列表 ${uins.length} 位好友` : '本人账号';
      const ok = await askConfirm(
        '无凭据批量提取 QQ 头像',
        `将从腾讯公开头像服务提取${countText}的头像并保存到本地（不携带 QQ 空间登录凭据，已有本地头像会自动跳过）。是否开始？`,
        '开始提取'
      );
      if (!ok) return;
      const res = await api().cache_avatars(uins);
      if (!res.ok && res.error) showToast(res.error);
    });
    $('btn-cache-avatars').addEventListener('click', async () => {
      if (!ui.state || !ui.state.author_choices) return;
      const uins = ui.state.author_choices.map((c) => c.uin).filter(Boolean);
      if (!uins.length) { showToast('当前没有可缓存的作者头像'); return; }
      const ok = await askConfirm(
        '无凭据缓存公开头像',
        `将从腾讯公开头像服务读取当前归档中 ${uins.length} 位作者的头像并保存到本地目录（不携带 QQ 空间登录凭据）。是否开始？`,
        '开始缓存'
      );
      if (!ok) return;
      const res = await api().cache_avatars(uins);
      if (!res.ok && res.error) showToast(res.error);
    });

    // Timeline interaction delegation
    $('posts-timeline').addEventListener('click', async (e) => {
      const authorBtn = e.target.closest('[data-author-jump]');
      if (authorBtn) { jumpToAuthor(authorBtn.dataset.authorJump); return; }

      const openMediaBtn = e.target.closest('[data-open-media]');
      if (openMediaBtn) {
        const p = ui.state.posts[Number(openMediaBtn.dataset.openMedia)];
        if (p) openPostMediaDir(p.files);
        return;
      }

      const expBtn = e.target.closest('[data-expand-post]');
      if (expBtn) {
        const idx = Number(expBtn.dataset.expandPost);
        const p = ui.state.posts[idx];
        const body = document.querySelector(`[data-post-body="${idx}"]`);
        const expanded = expBtn.dataset.expanded === '1';
        if (p && body) {
          if (expanded) {
            body.textContent = p.text.slice(0, 480).split('\n').slice(0, 8).join('\n').trimEnd();
            expBtn.textContent = `展开全文（共 ${p.text.length} 字）`;
            expBtn.dataset.expanded = '0';
          } else {
            body.textContent = p.text;
            expBtn.textContent = '收起正文';
            expBtn.dataset.expanded = '1';
          }
        }
        return;
      }

      const moreCommentsBtn = e.target.closest('[data-more-comments]');
      if (moreCommentsBtn) {
        const idx = Number(moreCommentsBtn.dataset.moreComments);
        const p = ui.state.posts[idx];
        const listEl = document.querySelector(`[data-comments-for="${idx}"]`);
        if (p && listEl) {
          const shown = Number(moreCommentsBtn.dataset.shown || 4);
          const next = Math.min(p.comments.length, shown + 12);
          listEl.insertAdjacentHTML('beforeend', p.comments.slice(shown, next).map((c) => `
            <div class="comment-item ${c.depth ? 'reply' : ''}">
              <span class="comment-author">${escapeHtml(c.name)}${c.depth ? ' 回复' : ''}：</span>
              <span>${escapeHtml(c.text)}</span>
              ${c.time ? `<span class="comment-time mono">${escapeHtml(c.time)}</span>` : ''}
            </div>
          `).join(''));
          if (next < p.comments.length) {
            moreCommentsBtn.dataset.shown = String(next);
            moreCommentsBtn.textContent = `查看更多评论（剩余 ${p.comments.length - next} 条）`;
          } else {
            moreCommentsBtn.remove();
          }
        }
        return;
      }

      const lbBtn = e.target.closest('[data-lb-post]');
      if (lbBtn) {
        const p = ui.state.posts[Number(lbBtn.dataset.lbPost)];
        if (p) {
          const clickedItem = p.media_items[Number(lbBtn.dataset.lbIdx)];
          const imgs = p.media_items.filter((m) => m.kind === 'image' && m.url);
          const imgIdx = Math.max(0, imgs.indexOf(clickedItem));
          openLightbox(p.media_items, imgIdx);
        }
        return;
      }

      const vidBtn = e.target.closest('[data-video-path]');
      if (vidBtn) {
        const res = await api().open_local_video(vidBtn.dataset.videoPath);
        if (!res.ok && res.error) showToast(res.error);
      }
    });

    $('posts-list-tbody').addEventListener('click', (e) => {
      const tr = e.target.closest('tr[data-post-id]');
      if (tr) {
        ui.selectedPostId = tr.dataset.postId;
        if (ui.state) renderPosts(ui.state);
      }
    });

    // Statusbar cancel
    $('btn-cancel-task').addEventListener('click', () => api().cancel_task());

    // Login modal buttons
    $('btn-login-local').addEventListener('click', async () => {
      const res = await api().login_local();
      if (!res.ok && res.error) showToast(res.error);
    });
    $('btn-login-qr').addEventListener('click', async () => {
      const res = await api().login_qr();
      if (!res.ok && res.error) showToast(res.error);
    });
    $('chk-save-session').addEventListener('change', async (e) => {
      const res = await api().set_save_session(e.target.checked);
      if (!res.ok) {
        e.target.checked = !e.target.checked;
        if (res.error) showToast(res.error);
      }
    });
    $('btn-verify-session').addEventListener('click', async () => {
      const res = await api().verify_session();
      if (res.ok) $('dialog-login').close();
      else if (res.error) showToast(res.error);
    });
    $('btn-restore-session').addEventListener('click', async () => {
      const res = await api().restore_session();
      if (res.ok) $('dialog-login').close();
      else if (res.error) showToast(res.error);
    });
    $('btn-forget-session').addEventListener('click', async () => {
      const res = await api().forget_session();
      if (res.ok) {
        $('dialog-login').close();
        showToast('已退出并清除当前账号在本机的加密会话');
      } else if (res.error) {
        showToast(res.error);
      }
    });

    // Mood modal buttons
    $('btn-close-mood').addEventListener('click', () => {
      if (ui.state && ui.state.mood_running) {
        api().cancel_task();
        return;
      }
      $('dialog-mood').close();
    });
    $('btn-mood-start').addEventListener('click', async () => {
      const modeEl = document.querySelector('input[name="mood-mode"]:checked');
      const mode = modeEl ? modeEl.value : 'recent';
      const limit = parseInt($('input-mood-limit').value, 10) || 10;
      const media = $('chk-mood-media').checked;
      const uins = ui.moodTargetRows.map((r) => r.uin);
      const ok = await askConfirm(
        '开始无痕好友说说抓取',
        `即将通过说说数据接口按顺序读取 ${uins.length} 位好友对当前账号可见的说说，不打开对方主页或详情页。\n\n是否开始？`,
        '开始抓取'
      );
      if (!ok) return;
      const res = await api().start_moods(uins, mode, limit, media);
      if (!res.ok && res.error) showToast(res.error);
      else updateMoodButtons(true, false);
    });
    $('btn-mood-pause').addEventListener('click', () => api().pause_moods());
    $('btn-mood-skip').addEventListener('click', () => api().skip_moods());
    $('btn-mood-stop').addEventListener('click', () => api().cancel_task());

    // Restrict modal confirm
    $('btn-restrict-confirm').addEventListener('click', async () => {
      const uins = ui.restrictTargetRows.map((r) => r.uin);
      $('dialog-restrict').close();
      const res = await api().apply_restrictions(uins);
      if (!res.ok && res.error) showToast(res.error);
    });

    // Generic confirm modal
    $('btn-confirm-ok').addEventListener('click', () => finishConfirm(true));
    $('btn-confirm-cancel').addEventListener('click', () => finishConfirm(false));

    // Close dialog buttons
    document.querySelectorAll('[data-close-dialog]').forEach((btn) => {
      btn.addEventListener('click', () => {
        const dlg = $(btn.dataset.closeDialog);
        if (dlg && dlg.open) {
          if (dlg.id === 'dialog-confirm') finishConfirm(false);
          else dlg.close();
        }
      });
    });

    // Lightbox events
    $('lb-close').addEventListener('click', () => $('dialog-lightbox').close());
    $('lb-prev').addEventListener('click', () => stepLightbox(-1));
    $('lb-next').addEventListener('click', () => stepLightbox(1));
    $('lb-reset-zoom').addEventListener('click', () => { ui.lbScale = 1; renderLightbox(); });
    $('lb-viewport').addEventListener('click', (e) => {
      if (e.target === $('lb-viewport')) { $('dialog-lightbox').close(); return; }
      ui.lbScale = ui.lbScale > 1.05 ? 1 : 1.75;
      renderLightbox();
    });
    $('lb-viewport').addEventListener('wheel', (e) => {
      e.preventDefault();
      const delta = e.deltaY < 0 ? 0.18 : -0.18;
      ui.lbScale = Math.max(0.5, Math.min(3.0, ui.lbScale + delta));
      renderLightbox();
    }, { passive: false });

    // Global keyboard shortcuts
    document.addEventListener('keydown', (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'f') {
        e.preventDefault();
        const input = $('search-input');
        input.focus();
        input.select();
        return;
      }
      if ($('dialog-lightbox').open) {
        if (e.key === 'ArrowLeft') { e.preventDefault(); stepLightbox(-1); }
        else if (e.key === 'ArrowRight') { e.preventDefault(); stepLightbox(1); }
        return;
      }
      if (e.key === 'Escape' && ui.state && ui.state.busy) {
        if (!$('dialog-confirm').open && !$('dialog-restrict').open) {
          api().cancel_task();
        }
      }
    });
  }

  // --------------------------------------------------------------------------
  // Obsidian Sentinel Boot Sequence Controller
  // --------------------------------------------------------------------------
  const bootCtrl = (() => {
    const REDUCED = window.matchMedia && window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    const MIN_DURATION_MS = REDUCED ? 260 : 2150;
    const EXIT_MS = REDUCED ? 160 : 480;
    let active = true;
    let ready = false;
    let minDone = false;
    let shownTriggered = false;
    let skipped = false;
    let timers = [];

    function clearTimers() {
      timers.forEach((id) => clearTimeout(id));
      timers = [];
    }

    function setStage(step, text, pct) {
      const stepEl = $('boot-status-step');
      const textEl = $('boot-status-text');
      const fillEl = $('boot-progress-fill');
      if (stepEl) stepEl.textContent = step;
      if (textEl) textEl.textContent = text;
      if (fillEl) fillEl.style.width = `${pct}%`;
    }

    function finishNow(userSkipped = false) {
      if (!active) return;
      if (userSkipped) skipped = true;
      active = false;
      clearTimers();
      setStage('04/04', '暗夜哨兵已就绪 · ENTERING WORKSPACE', 100);
      const splash = $('boot-splash');
      document.body.classList.remove('is-booting');
      if (!splash) return;
      splash.classList.add('is-exiting');
      timers.push(setTimeout(() => {
        splash.classList.add('is-gone');
        splash.classList.remove('is-exiting');
      }, EXIT_MS));
    }

    function maybeFinish() {
      if (active && ready && minDone) finishNow(false);
    }

    function restartVisualStage(splash) {
      const stage = splash.querySelector('.boot-stage');
      if (stage) {
        const clone = stage.cloneNode(true);
        stage.replaceWith(clone);
      }
      const scan = splash.querySelector('.boot-scanline');
      if (scan) {
        const cloneScan = scan.cloneNode(true);
        scan.replaceWith(cloneScan);
      }
    }

    function start(isReplay = false) {
      clearTimers();
      const splash = $('boot-splash');
      if (!splash) {
        document.body.classList.remove('is-booting');
        active = false;
        return;
      }
      active = true;
      minDone = false;
      if (isReplay) {
        ready = true;
        skipped = false;
        restartVisualStage(splash);
      }
      document.body.classList.add('is-booting');
      splash.classList.remove('is-gone', 'is-exiting');
      setStage('01/04', '校验无痕白名单护盾 · DPAPI & CSP', 24);

      if (REDUCED) {
        timers.push(setTimeout(() => { minDone = true; maybeFinish(); }, MIN_DURATION_MS));
        return;
      }
      timers.push(setTimeout(() => setStage('02/04', '挂载本地归档与媒体通道 · 127.0.0.1', 56), 540));
      timers.push(setTimeout(() => setStage('03/04', '同步工作区遥测与本地账号', 84), 1120));
      timers.push(setTimeout(() => setStage('04/04', '暗夜哨兵已就绪 · ENTERING WORKSPACE', 100), 1720));
      timers.push(setTimeout(() => {
        minDone = true;
        maybeFinish();
      }, MIN_DURATION_MS));
    }

    function onWindowVisible() {
      if (shownTriggered || skipped) return;
      shownTriggered = true;
      // Ensure the user sees the full shield-trace -> eye-lock sequence once the window is in foreground
      const splash = $('boot-splash');
      if (!splash) return;
      restartVisualStage(splash);
      start(false);
    }

    function markReady() {
      ready = true;
      maybeFinish();
    }

    function bindSkip() {
      const splash = $('boot-splash');
      if (splash) {
        splash.addEventListener('click', () => {
          if (active) finishNow(true);
        });
      }
      document.addEventListener('keydown', (e) => {
        if (!active) return;
        if (e.key === 'Escape' || e.key === ' ' || e.key === 'Enter') {
          e.preventDefault();
          finishNow(true);
        }
      });
      const replayBtn = $('btn-replay-boot');
      if (replayBtn) {
        replayBtn.addEventListener('click', () => start(true));
      }
      window.__qzwWindowVisible = onWindowVisible;
    }

    return { start, markReady, finishNow, bindSkip, onWindowVisible };
  })();

  // --------------------------------------------------------------------------
  // Boot
  // --------------------------------------------------------------------------
  async function boot() {
    bootCtrl.bindSkip();
    bootCtrl.start(false);
    bindEvents();
    const waitReady = () => new Promise((resolve) => {
      if (api()) resolve();
      else window.addEventListener('pywebviewready', resolve, { once: true });
    });
    try {
      await waitReady();
      const initial = await api().bootstrap();
      applyState(initial);
    } finally {
      bootCtrl.markReady();
    }
  }

  boot();
})();
