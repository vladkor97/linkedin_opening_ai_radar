"""Клиентский JS-скрипт интерактивного дашборда (фильтры свежести, локаций, RU-авторов и модальное окно)."""

from __future__ import annotations

from radar.dashboard_styles import DASHBOARD_CSS

__all__ = ["DASHBOARD_CSS", "DASHBOARD_CLIENT_JS"]

DASHBOARD_CLIENT_JS = """
(() => {
  const bootstrapEl = document.getElementById('radar-bootstrap');
  const initialPayload = bootstrapEl
    ? JSON.parse(bootstrapEl.textContent)
    : { matches: [], stats: {}, profileTitle: 'LinkedIn Job Radar', liveServer: false };

  let allMatches = initialPayload.matches || [];
  let stats = initialPayload.stats || {};
  const isLiveServer = Boolean(initialPayload.liveServer);

  let statusFilter = 'new';
  let tierFilter = 'all';
  let originFilter = 'balanced_50_50';
  let ageFilter = 'up_to_35d';
  let geoFilter = 'all';
  let formatFilter = 'all';
  let focusFilter = 'all';
  let searchQuery = '';

  const listEl = document.getElementById('cards-container');
  const statsEl = document.getElementById('stats-bar');
  const bannerEl = document.getElementById('activity-banner');
  const titleEl = document.getElementById('radar-title');
  const searchInput = document.getElementById('search-input');
  const tierSelect = document.getElementById('tier-select');
  const originSelect = document.getElementById('origin-select');
  const ageSelect = document.getElementById('age-select');
  const geoSelect = document.getElementById('geo-select');
  const formatSelect = document.getElementById('format-select');
  const focusSelect = document.getElementById('focus-select');
  const refreshBtn = document.getElementById('refresh-btn');
  const openSettingsBtn = document.getElementById('open-settings-btn');
  const settingsDialog = document.getElementById('settings-dialog');
  const closeSettingsBtn = document.getElementById('close-settings-btn');
  const saveSettingsBtn = document.getElementById('save-settings-btn');
  const openCalibrateBtn = document.getElementById('open-calibrate-btn');
  const calibrateDialog = document.getElementById('calibrate-dialog');
  const closeCalibrateBtn = document.getElementById('close-calibrate-btn');
  const runCalibrateBtn = document.getElementById('run-calibrate-btn');
  const armCalSweepBtn = document.getElementById('arm-cal-sweep-btn');

  const AUTHOR_LABELS = {
    founder: 'Founder / C-Level',
    hiring_manager: 'Hiring Manager',
    executive_peer: 'Executive / Лид',
    inhouse_recruiter: 'In-house HR',
    agency_recruiter: 'Агентство'
  };

  function el(tag, className, text) {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function renderBanner() {
    if (!bannerEl) return;
    bannerEl.replaceChildren();
    const rt = stats.runtime || {};

    if (rt.sweep_running) {
      bannerEl.className = 'activity-banner active';
      bannerEl.appendChild(
        el(
          'span',
          null,
          `🔄 Идёт фоновый обход в Chrome: шаг ${rt.step_index || 1}/${rt.total_steps || '?'} (${rt.step_id || 'лента'}) • новых постов: ${rt.sweep_unseen_collected || 0}, кандидатов: ${rt.sweep_signals_collected || 0}`
        )
      );
      return;
    }

    if (rt.analysis_running) {
      bannerEl.className = 'activity-banner active';
      bannerEl.appendChild(
        el('span', null, `🧠 ${rt.analysis_stage || 'Идёт AI-анализ кандидатов через Google Antigravity…'}`)
      );
      return;
    }

    if (rt.seen_extension_version && rt.expected_extension_version && rt.seen_extension_version !== rt.expected_extension_version) {
      bannerEl.className = 'activity-banner warn';
      bannerEl.appendChild(
        el(
          'span',
          null,
          `⚠️ В памяти Chrome крутится старая версия расширения (${rt.seen_extension_version} вместо ${rt.expected_extension_version}) — без перезагрузки она берёт только 3 карточки без скролла! Открой chrome://extensions и нажми ↻ у LinkedIn Job Radar один раз (дальше обновления будут подхватываться сами).`
        )
      );
      return;
    }

    if (rt.last_analysis_error) {
      bannerEl.className = 'activity-banner warn';
      bannerEl.appendChild(el('span', null, `⚠️ Ошибка вызова agy: ${rt.last_analysis_error}`));
      return;
    }

    if (stats.profile_ui && stats.profile_ui.onboarded === false) {
      bannerEl.className = 'activity-banner warn';
      bannerEl.appendChild(
        el('span', null, '👋 Профиль ещё не настроен. Запусти в терминале «python3 -m radar.cli init» — агент прочитает резюме и настроит поиск под тебя.')
      );
      return;
    }

    if (rt.last_sweep_reason === 'auth_wall') {
      bannerEl.className = 'activity-banner warn';
      bannerEl.appendChild(
        el('span', null, '⚠️ В этом профиле Chrome не открыта сессия LinkedIn (редирект на /login). Войди в LinkedIn и запусти обход заново.')
      );
      return;
    }

    bannerEl.className = 'activity-banner';
    const summaryText = stats.last_sweep_at
      ? `✅ Готов • Просмотрено ${stats.total_posts_seen || 0} постов • От русскоязычных авторов (новые): ${stats.leads_cis_new || 0}`
      : '⏳ Ожидание первого обхода из расширения Chrome (или нажми «⚙️ Настроить под себя» для смены резюме и ролей).';
    bannerEl.appendChild(el('span', null, summaryText));

    if (isLiveServer && (stats.pending_analysis || 0) > 0) {
      const analyzeBtn = el('button', 'action-btn primary', `Разобрать очередь AI (${stats.pending_analysis})`);
      analyzeBtn.type = 'button';
      analyzeBtn.addEventListener('click', async () => {
        analyzeBtn.disabled = true;
        await fetch('/api/analyze', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: '{}' });
        await reloadFromServer();
      });
      bannerEl.appendChild(analyzeBtn);
    }
  }

  function renderStats() {
    statsEl.replaceChildren();
    const pills = [
      `Новые: ${stats.leads_new ?? 0}`,
      `RU-комьюнити: ${stats.leads_cis_new ?? 0}`,
      `Отписал: ${stats.leads_contacted ?? 0}`,
      `В очереди LLM: ${stats.pending_analysis ?? 0}`,
      `База: ${stats.total_posts_seen ?? 0}`
    ];
    if (stats.last_sweep_at) {
      const dt = new Date(stats.last_sweep_at * 1000);
      pills.push(`Обход: ${dt.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`);
    }
    for (const label of pills) {
      statsEl.appendChild(el('span', 'stat-pill', label));
    }
    renderBanner();
  }

  async function copyText(btn, text) {
    const prev = btn.textContent;
    await navigator.clipboard.writeText(text);
    btn.textContent = 'Скопировано ✓';
    setTimeout(() => { btn.textContent = prev; }, 1600);
  }

  async function changeLeadStatus(urn, newStatus) {
    if (!isLiveServer) return;
    const resp = await fetch('/api/leads/status', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ original_urn: urn, status: newStatus })
    });
    if (resp.ok) {
      const item = allMatches.find((m) => m.original_urn === urn);
      if (item) item.lead_status = newStatus;
      await reloadFromServer();
    }
  }

  async function sendLeadFeedback(urn, verdict, roleTitle = '', refreshModal = false) {
    if (!isLiveServer) return;
    const resp = await fetch('/api/leads/feedback', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ original_urn: urn, verdict, role_title: roleTitle })
    });
    if (resp.ok) {
      await reloadFromServer();
      if (refreshModal) {
        await loadCalibrationReport();
      }
    }
  }

  async function trainNotMyRole(urn, roleTitle) {
    await sendLeadFeedback(urn, 'not_fit', roleTitle, false);
  }

  function isAuthorFeedFallbackUrl(url) {
    if (!url) return false;
    return url.includes('/recent-activity/') || (url.includes('/company/') && url.endsWith('/posts/'));
  }

  function buildCard(item) {
    const card = el('article', 'card');

    const header = el('header');
    const badges = el('div', 'badges');

    const tierLabel = item.role_tier === 'tier_1' ? 'Tier 1 • Приоритет 1' : (item.role_tier === 'tier_2' ? 'Tier 2 • Приоритет 2' : 'Other');
    badges.appendChild(el('span', item.role_tier === 'tier_1' ? 'badge tier1' : 'badge', tierLabel));

    const agePrefix = (item.freshness_band === 'hot' || item.freshness_band === 'fresh') ? '🔥 ' : '⏳ ';
    badges.appendChild(el('span', `badge ${item.freshness_band || 'warm'}`, `${agePrefix}${item.age_label}`));

    // Бейдж языка поста и русскоязычности автора
    if (item.language === 'ru') {
      badges.appendChild(el('span', 'badge cis', '🇷🇺 Пост на RU'));
    } else if (item.is_cis_author) {
      badges.appendChild(el('span', 'badge cis', '🌐 RU-автор (EN пост)'));
    } else {
      badges.appendChild(el('span', 'badge', 'EN пост'));
    }

    // Бейдж фокуса роли: подписи задаются профилем пользователя (profile.focus_labels)
    const focusLabels = (stats.profile_ui && stats.profile_ui.focus_labels) || {};
    if (item.role_focus === 'pure_ml_eng') {
      badges.appendChild(el('span', 'badge warm', focusLabels.off_profile || '⚙️ Узкая специализация'));
    } else if (item.role_focus === 'hybrid_tech') {
      badges.appendChild(el('span', 'badge warm', focusLabels.hybrid || '🔧 Частично в профиль'));
    } else {
      badges.appendChild(el('span', 'badge hot', focusLabels.primary || '🎯 Точно в профиль'));
    }

    // Бейдж локации и страны ремоута
    const locIcon = item.location_mode === 'remote' ? '📍 ' : '🏢 ';
    badges.appendChild(el('span', 'badge', `${locIcon}${item.location_label || item.location_mode || 'Локация не указана'}`));

    badges.appendChild(el('span', 'badge', `Приоритет: ${item.priority_score} • Fit: ${item.fit_score}`));
    badges.appendChild(el('span', 'badge', AUTHOR_LABELS[item.author_type] || item.author_type));
    header.appendChild(badges);

    const h2 = el('h2');
    const postLink = el('a', null, `${item.role_title} — ${item.company}`);
    postLink.href = item.post_url;
    postLink.target = '_blank';
    postLink.rel = 'noopener noreferrer';
    h2.appendChild(postLink);
    header.appendChild(h2);

    const meta = el('div', 'meta-line');
    if (item.author_url) {
      const authorLink = el('a', null, `👤 ${item.author_name || 'Профиль автора в LinkedIn'}`);
      authorLink.href = item.author_url;
      authorLink.target = '_blank';
      authorLink.rel = 'noopener noreferrer';
      meta.appendChild(authorLink);
    } else if (item.author_name) {
      meta.appendChild(el('span', null, `👤 ${item.author_name}`));
    }
    if (item.author_headline) {
      meta.appendChild(el('span', null, item.author_headline));
    }
    header.appendChild(meta);
    card.appendChild(header);

    const content = el('div', 'card-content');
    if (item.caveat_note) {
      content.appendChild(el('p', 'reason-box', `⚠️ Нюанс по требованиям: ${item.caveat_note}`));
    }
    content.appendChild(el('p', 'reason-box', `🎯 ${item.match_reason}`));

    const pitchGrid = el('div', 'pitch-grid');

    const notePanel = el('div', 'pitch-panel');
    const noteTop = el('div');
    const noteHdr = el('div', 'pitch-header');
    noteHdr.appendChild(el('span', null, 'Connection Note'));
    noteHdr.appendChild(el('span', null, `${(item.connect_note_200 || '').length}/200 симв.`));
    noteTop.appendChild(noteHdr);
    noteTop.appendChild(el('p', 'pitch-text', item.connect_note_200));
    notePanel.appendChild(noteTop);
    const copyNoteBtn = el('button', 'action-btn primary', 'Скопировать Note (≤200)');
    copyNoteBtn.type = 'button';
    copyNoteBtn.addEventListener('click', () => copyText(copyNoteBtn, item.connect_note_200));
    notePanel.appendChild(copyNoteBtn);

    const dmPanel = el('div', 'pitch-panel');
    const dmTop = el('div');
    const dmHdr = el('div', 'pitch-header');
    dmHdr.appendChild(el('span', null, 'Полное сообщение в ЛС (DM)'));
    dmHdr.appendChild(el('span', null, item.language === 'ru' ? 'RU CV' : 'EN CV'));
    dmTop.appendChild(dmHdr);
    dmTop.appendChild(el('p', 'pitch-text', item.full_dm));
    dmPanel.appendChild(dmTop);
    const copyDmBtn = el('button', 'action-btn', 'Скопировать DM');
    copyDmBtn.type = 'button';
    copyDmBtn.addEventListener('click', () => copyText(copyDmBtn, item.full_dm));
    dmPanel.appendChild(copyDmBtn);

    pitchGrid.appendChild(notePanel);
    pitchGrid.appendChild(dmPanel);
    content.appendChild(pitchGrid);

    const details = el('details', 'raw-post');
    details.appendChild(el('summary', null, 'Показать исходный текст поста'));
    details.appendChild(el('p', null, item.post_text));
    content.appendChild(details);
    card.appendChild(content);

    const footer = el('footer');
    const linksGroup = el('div', 'btn-group');
    if (item.author_url) {
      const writeAuthor = el('a', 'action-btn', 'Открыть профиль автора ↗');
      writeAuthor.href = item.author_url;
      writeAuthor.target = '_blank';
      writeAuthor.rel = 'noopener noreferrer';
      linksGroup.appendChild(writeAuthor);
    }
    const postBtnLabel = isAuthorFeedFallbackUrl(item.post_url)
      ? 'Лента постов автора ↗'
      : 'Открыть пост ↗';
    const openPost = el('a', 'action-btn', postBtnLabel);
    openPost.href = item.post_url;
    openPost.target = '_blank';
    openPost.rel = 'noopener noreferrer';
    linksGroup.appendChild(openPost);
    footer.appendChild(linksGroup);

    if (isLiveServer) {
      const statusGroup = el('div', 'btn-group');
      if (item.lead_status !== 'contacted') {
        const markContacted = el('button', 'action-btn', '✓ Отписал');
        markContacted.type = 'button';
        markContacted.addEventListener('click', () => changeLeadStatus(item.original_urn, 'contacted'));
        statusGroup.appendChild(markContacted);
      }
      if (item.lead_status !== 'hidden') {
        const fitLabel = item.user_feedback === 'fit' ? '👍 Подходит ✓' : '👍 Подходит';
        const goodRoleBtn = el('button', item.user_feedback === 'fit' ? 'action-btn primary' : 'action-btn', fitLabel);
        goodRoleBtn.type = 'button';
        goodRoleBtn.title = 'Отметить как целевую вакансию для обучения агента калибровки';
        goodRoleBtn.addEventListener('click', () => sendLeadFeedback(item.original_urn, 'fit', item.role_title));
        statusGroup.appendChild(goodRoleBtn);

        const notMyRoleBtn = el('button', 'action-btn', '🚫 Не моя роль');
        notMyRoleBtn.type = 'button';
        notMyRoleBtn.title = 'Скрыть и запомнить роль как нерелевантную для будущих обходов';
        notMyRoleBtn.addEventListener('click', () => trainNotMyRole(item.original_urn, item.role_title));
        statusGroup.appendChild(notMyRoleBtn);

        const markHidden = el('button', 'action-btn', '✕ Скрыть');
        markHidden.type = 'button';
        markHidden.addEventListener('click', () => changeLeadStatus(item.original_urn, 'hidden'));
        statusGroup.appendChild(markHidden);
      }
      if (item.lead_status !== 'new') {
        const restoreNew = el('button', 'action-btn', '↺ Вернуть в Новые');
        restoreNew.type = 'button';
        restoreNew.addEventListener('click', () => changeLeadStatus(item.original_urn, 'new'));
        statusGroup.appendChild(restoreNew);
      }
      footer.appendChild(statusGroup);
    }

    card.appendChild(footer);
    return card;
  }

  function matchesOriginFilter(m) {
    const isCis = Boolean(m.is_cis_author) || m.language === 'ru';
    if (originFilter === 'all' || originFilter === 'balanced_50_50') return true;
    if (originFilter === 'cis_any') return isCis;
    if (originFilter === 'ru_post') return m.language === 'ru';
    if (originFilter === 'cis_en_post') return Boolean(m.is_cis_author) && m.language !== 'ru';
    if (originFilter === 'en_post') return m.language === 'en';
    if (originFilter === 'intl_only') return !isCis;
    return true;
  }

  function interleaveBalanced5050(items) {
    const cisBucket = [];
    const intlBucket = [];
    for (const m of items) {
      if (Boolean(m.is_cis_author) || m.language === 'ru') {
        cisBucket.push(m);
      } else {
        intlBucket.push(m);
      }
    }
    if (cisBucket.length === 0) {
      return intlBucket;
    }
    // Чередуем 1:1 лучшие RU/СНГ и лучшие зарубежные вакансии, ограничивая длинный хвост EN для равной пропорции (~50/50)
    const intlCap = Math.max(6, Math.ceil(cisBucket.length * 1.25));
    const cappedIntl = intlBucket.slice(0, intlCap);
    const balanced = [];
    const maxLen = Math.max(cisBucket.length, cappedIntl.length);
    for (let i = 0; i < maxLen; i++) {
      if (i < cisBucket.length) balanced.push(cisBucket[i]);
      if (i < cappedIntl.length) balanced.push(cappedIntl[i]);
    }
    return balanced;
  }

  function matchesAgeFilter(m) {
    const hrs = typeof m.age_hours === 'number' ? m.age_hours : 0;
    if (ageFilter === 'all') return true;
    if (ageFilter === '24h') return hrs <= 24;
    if (ageFilter === '3d') return hrs <= 76;
    if (ageFilter === '7d') return hrs <= 172;
    if (ageFilter === '14d') return hrs <= 348;
    if (ageFilter === 'up_to_35d') return statusFilter !== 'new' ? true : hrs <= 852;
    return true;
  }

  function matchesGeoFilter(m) {
    if (geoFilter === 'all') return true;
    const reg = m.geo_region || 'unknown';
    if (geoFilter === 'apac_latam') return reg === 'apac' || reg === 'latam';
    return reg === geoFilter;
  }

  function matchesFormatFilter(m) {
    if (formatFilter === 'all') return true;
    if (formatFilter === 'remote') return m.location_mode === 'remote';
    if (formatFilter === 'onsite_hybrid') return m.location_mode === 'hybrid' || m.location_mode === 'onsite';
    return true;
  }

  function matchesFocusFilter(m) {
    const f = m.role_focus || 'product_strategy';
    if (focusFilter === 'all') return true;
    if (focusFilter === 'no_pure_ml') return f !== 'pure_ml_eng';
    if (focusFilter === 'product_only') return f === 'product_strategy';
    return true;
  }

  function renderList() {
    listEl.replaceChildren();
    const q = searchQuery.trim().toLowerCase();

    const baseFiltered = allMatches.filter((m) => {
      if (statusFilter !== 'all' && m.lead_status !== statusFilter) return false;
      if (tierFilter !== 'all' && m.role_tier !== tierFilter) return false;
      if (!matchesOriginFilter(m)) return false;
      if (!matchesAgeFilter(m)) return false;
      if (!matchesGeoFilter(m)) return false;
      if (!matchesFormatFilter(m)) return false;
      if (!matchesFocusFilter(m)) return false;
      if (q) {
        const hay = `${m.role_title} ${m.company} ${m.location_label || ''} ${m.author_name || ''} ${m.post_text || ''}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    }).sort((a, b) => {
      // При прочих равных карточки с прямой ссылкой на конкретный пост всегда идут выше архивных фолбэков на ленту автора
      const aDirect = isAuthorFeedFallbackUrl(a.post_url) ? 0 : 1;
      const bDirect = isAuthorFeedFallbackUrl(b.post_url) ? 0 : 1;
      if (aDirect !== bDirect) return bDirect - aDirect;
      return (b.priority_score || 0) - (a.priority_score || 0);
    });

    const filtered = originFilter === 'balanced_50_50' ? interleaveBalanced5050(baseFiltered) : baseFiltered;

    if (filtered.length === 0) {
      listEl.appendChild(
        el('div', 'empty-state', 'По выбранным фильтрам свежих вакансий пока нет — перезагрузи расширение в chrome://extensions и запусти обход или ослабь фильтр свежести.')
      );
      return;
    }

    for (const item of filtered) {
      listEl.appendChild(buildCard(item));
    }
  }

  async function reloadFromServer() {
    if (!isLiveServer) return;
    const resp = await fetch('/api/leads');
    if (!resp.ok) return;
    const data = await resp.json();
    allMatches = data.matches || [];
    stats = data.stats || {};
    if (data.profileTitle && titleEl) {
      titleEl.textContent = data.profileTitle;
    }
    renderStats();
    renderList();
  }

  async function openSettingsModal() {
    if (!isLiveServer || !settingsDialog) return;
    const resp = await fetch('/api/settings');
    if (!resp.ok) return;
    const s = await resp.json();

    document.getElementById('cfg-title').value = s.title || '';
    document.getElementById('cfg-tier1').value = (s.tier_1_titles || []).join(', ');
    document.getElementById('cfg-tier2').value = (s.tier_2_titles || []).join(', ');
    document.getElementById('cfg-excluded').value = (s.excluded_keywords || []).join(', ');
    document.getElementById('cfg-prefer-cis').checked = Boolean(s.prefer_cis_authors);
    document.getElementById('cfg-regen-queries').checked = false;
    document.getElementById('cfg-resume-ru').value = s.resume_ru || '';
    document.getElementById('cfg-resume-en').value = s.resume_en || '';

    settingsDialog.showModal();
  }

  async function saveSettingsFromModal() {
    if (!isLiveServer || !settingsDialog) return;
    saveSettingsBtn.disabled = true;
    const splitCsv = (val) => val.split(',').map((x) => x.trim()).filter(Boolean);

    const payload = {
      title: document.getElementById('cfg-title').value.trim(),
      tier_1_titles: splitCsv(document.getElementById('cfg-tier1').value),
      tier_2_titles: splitCsv(document.getElementById('cfg-tier2').value),
      excluded_keywords: splitCsv(document.getElementById('cfg-excluded').value),
      prefer_cis_authors: document.getElementById('cfg-prefer-cis').checked,
      regenerate_queries_now: document.getElementById('cfg-regen-queries').checked,
      resume_ru: document.getElementById('cfg-resume-ru').value,
      resume_en: document.getElementById('cfg-resume-en').value,
    };

    try {
      const resp = await fetch('/api/settings', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      if (resp.ok) {
        settingsDialog.close();
        await reloadFromServer();
      }
    } finally {
      saveSettingsBtn.disabled = false;
    }
  }

  document.querySelectorAll('.tab-btn[data-status]').forEach((btn) => {
    btn.addEventListener('click', () => {
      statusFilter = btn.dataset.status;
      document.querySelectorAll('.tab-btn[data-status]').forEach((b) => {
        b.setAttribute('aria-pressed', String(b === btn));
      });
      renderList();
    });
  });

  tierSelect?.addEventListener('change', () => { tierFilter = tierSelect.value; renderList(); });
  originSelect?.addEventListener('change', () => { originFilter = originSelect.value; renderList(); });
  ageSelect?.addEventListener('change', () => { ageFilter = ageSelect.value; renderList(); });
  geoSelect?.addEventListener('change', () => { geoFilter = geoSelect.value; renderList(); });
  formatSelect?.addEventListener('change', () => { formatFilter = formatSelect.value; renderList(); });
  focusSelect?.addEventListener('change', () => { focusFilter = focusSelect.value; renderList(); });
  searchInput?.addEventListener('input', () => { searchQuery = searchInput.value; renderList(); });

  async function loadCalibrationReport() {
    if (!isLiveServer || !calibrateDialog) return;
    const resp = await fetch('/api/calibration');
    if (!resp.ok) return;
    const rep = await resp.json();

    const metaEl = document.getElementById('cal-meta');
    if (metaEl) {
      metaEl.textContent = `Итерация: ${rep.iteration || 0} • Одобрено (👍 / Отписал): ${rep.approved_count || 0} • Отклонено (🚫): ${rep.rejected_count || 0}`;
    }
    if (armCalSweepBtn) {
      armCalSweepBtn.textContent = stats.calibration_armed
        ? '✅ Калибровочный обход включён (запусти из иконки Chrome)'
        : '📡 Включить глубокий обход для Chrome';
    }

    const reviewBox = document.getElementById('cal-review-box');
    if (reviewBox) {
      reviewBox.replaceChildren();
      const queue = rep.review_queue || [];
      if (queue.length === 0) {
        reviewBox.appendChild(el('div', null, 'Все текущие карточки уже размечены — можно запускать оптимизацию или новый обход.'));
      } else {
        for (const item of queue.slice(0, 12)) {
          const row = el('div', 'cal-review-item');
          const info = el('div');
          info.appendChild(el('strong', null, `${item.role_title} — ${item.company}`));
          info.appendChild(el('div', null, `${item.author_name || 'Автор'} • ${item.location_label || ''} • fit ${item.fit_score}`));
          if (item.post_url) {
            const link = el('a', null, 'Открыть пост ↗');
            link.href = item.post_url;
            link.target = '_blank';
            link.rel = 'noopener noreferrer';
            info.appendChild(link);
          }
          const btns = el('div', 'btn-group');
          const okB = el('button', 'action-btn', '👍 Подходит');
          okB.type = 'button';
          okB.addEventListener('click', () => sendLeadFeedback(item.original_urn, 'fit', item.role_title, true));
          const noB = el('button', 'action-btn', '🚫 Не то');
          noB.type = 'button';
          noB.addEventListener('click', () => sendLeadFeedback(item.original_urn, 'not_fit', item.role_title, true));
          btns.appendChild(okB);
          btns.appendChild(noB);
          row.appendChild(info);
          row.appendChild(btns);
          reviewBox.appendChild(row);
        }
      }
    }

    const qBox = document.getElementById('cal-queries-box');
    if (qBox) {
      qBox.replaceChildren();
      const tbl = el('table', 'cal-table');
      const thead = el('thead');
      const hr = el('tr');
      for (const col of ['Запрос', 'Скролл', 'Мэтчи', '👍 / 🚫']) {
        hr.appendChild(el('th', null, col));
      }
      thead.appendChild(hr);
      tbl.appendChild(thead);
      const tbody = el('tbody');
      for (const q of rep.queries || []) {
        const tr = el('tr');
        tr.appendChild(el('td', null, q.query));
        tr.appendChild(el('td', null, `${q.cards_scanned} (${q.runs_count} прог.)`));
        tr.appendChild(el('td', null, String(q.matches_total)));
        tr.appendChild(el('td', null, `${q.approved_fit} / ${q.rejected_not_fit}`));
        tbody.appendChild(tr);
      }
      tbl.appendChild(tbody);
      qBox.appendChild(tbl);
    }
  }

  async function openCalibrateModal() {
    if (!isLiveServer || !calibrateDialog) return;
    const diagEl = document.getElementById('cal-diagnosis');
    if (diagEl) diagEl.style.display = 'none';
    await loadCalibrationReport();
    calibrateDialog.showModal();
  }

  async function armCalibrationSweep() {
    if (!isLiveServer) return;
    const resp = await fetch('/api/calibration/arm', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ armed: true })
    });
    if (resp.ok) {
      await reloadFromServer();
      await loadCalibrationReport();
    }
  }

  async function runCalibrationFromModal() {
    if (!isLiveServer || !runCalibrateBtn) return;
    const diagEl = document.getElementById('cal-diagnosis');
    const notes = document.getElementById('cal-notes')?.value || '';
    runCalibrateBtn.disabled = true;
    const prevText = runCalibrateBtn.textContent;
    runCalibrateBtn.textContent = '🧠 Идёт анализ и мутация запросов (до 1–2 мин)…';
    try {
      const resp = await fetch('/api/calibration/run', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ notes })
      });
      const data = await resp.json();
      if (diagEl) {
        diagEl.style.display = 'block';
        if (!resp.ok) {
          diagEl.textContent = `Ошибка калибровки: ${data.error || resp.status}`;
        } else {
          const s = data.summary || {};
          const added = (s.added_queries || []).length;
          const removed = (s.removed_queries || []).length;
          const cleaned = data.saved?.hidden_stale_or_rejected || 0;
          diagEl.textContent = `Итерация #${s.iteration} завершена (${s.converged ? 'выдача стабилизировалась' : 'рекомендуется ещё прогон'}).\n${s.diagnosis_summary || ''}\nОбновлено запросов: +${added} новых / -${removed} слабых (всего ${s.queries_total}). Отфильтровано старых карточек: ${cleaned}.`;
        }
      }
      await reloadFromServer();
      await loadCalibrationReport();
    } finally {
      runCalibrateBtn.disabled = false;
      runCalibrateBtn.textContent = prevText;
    }
  }

  if (!isLiveServer) {
    if (refreshBtn) refreshBtn.style.display = 'none';
    if (openSettingsBtn) openSettingsBtn.style.display = 'none';
    if (openCalibrateBtn) openCalibrateBtn.style.display = 'none';
  } else {
    refreshBtn?.addEventListener('click', () => reloadFromServer());
    openSettingsBtn?.addEventListener('click', () => openSettingsModal());
    closeSettingsBtn?.addEventListener('click', () => settingsDialog?.close());
    saveSettingsBtn?.addEventListener('click', () => saveSettingsFromModal());
    openCalibrateBtn?.addEventListener('click', () => openCalibrateModal());
    closeCalibrateBtn?.addEventListener('click', () => calibrateDialog?.close());
    armCalSweepBtn?.addEventListener('click', () => armCalibrationSweep());
    runCalibrateBtn?.addEventListener('click', () => runCalibrationFromModal());

    setInterval(() => {
      if (!settingsDialog?.open && !calibrateDialog?.open) {
        reloadFromServer().catch(() => {});
      }
    }, 4000);
  }

  renderStats();
  renderList();
})();
"""
