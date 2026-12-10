// Логика всплывающего окна статуса расширения
(() => {
  const pillEl = document.getElementById('daemon-pill');
  const metricsEl = document.getElementById('metrics');
  const openBtn = document.getElementById('open-dashboard-btn');
  const runBtn = document.getElementById('run-now-btn');
  const calBtn = document.getElementById('run-cal-btn');
  const hintEl = document.getElementById('hint');

  let dashboardUrl = 'http://127.0.0.1:18765';

  function addMetricRow(label, value) {
    const row = document.createElement('div');
    row.className = 'row';
    const left = document.createElement('span');
    left.textContent = label;
    const right = document.createElement('span');
    right.textContent = String(value);
    row.appendChild(left);
    row.appendChild(right);
    metricsEl.appendChild(row);
  }

  function formatTime(epochMs) {
    if (!epochMs) return '—';
    return new Date(epochMs).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
  }

  async function refreshStatus() {
    const status = await chrome.runtime.sendMessage({ type: 'GET_POPUP_STATUS' });
    if (!status) return;

    dashboardUrl = status.apiBase || dashboardUrl;
    metricsEl.replaceChildren();

    if (status.daemonStats) {
      pillEl.textContent = status.isRunning ? `Обход ${status.stepProgress}` : 'Демон активен';
      addMetricRow('Новые вакансии', status.daemonStats.leads_new ?? 0);
      addMetricRow('В очереди agy', status.daemonStats.pending_analysis ?? 0);
      addMetricRow('Всего в базе', status.daemonStats.total_posts_seen ?? 0);
    } else {
      pillEl.textContent = 'Демон недоступен';
      addMetricRow('Статус сервера', 'Оффлайн (127.0.0.1:18765)');
    }

    addMetricRow('Прошлый обход', formatTime(status.lastSweepFinishedAt));
    addMetricRow('Следующий автообход', formatTime(status.nextScheduledAt));

    runBtn.disabled = Boolean(status.isRunning);
    if (calBtn) calBtn.disabled = Boolean(status.isRunning);
    if (status.lastSweepReason === 'auth_wall') {
      hintEl.textContent = 'Требуется активная сессия LinkedIn в этом профиле Chrome.';
    } else {
      hintEl.textContent = 'Обход работает в фоне без переключения активной вкладки.';
    }
  }

  openBtn.addEventListener('click', async () => {
    await chrome.tabs.create({ url: dashboardUrl, active: true });
  });

  runBtn.addEventListener('click', async () => {
    runBtn.disabled = true;
    if (calBtn) calBtn.disabled = true;
    const res = await chrome.runtime.sendMessage({ type: 'TRIGGER_MANUAL_SWEEP' });
    hintEl.textContent = res?.started
      ? `Запущен фоновый обход (${res.steps} шагов)…`
      : `Не запущено: ${res?.reason || 'неизвестно'}`;
    await refreshStatus();
  });

  calBtn?.addEventListener('click', async () => {
    runBtn.disabled = true;
    calBtn.disabled = true;
    const res = await chrome.runtime.sendMessage({ type: 'TRIGGER_CALIBRATION_SWEEP' });
    hintEl.textContent = res?.started
      ? `Запущен глубокий калибровочный прогон (${res.steps} запросов)…`
      : `Не запущено: ${res?.reason || 'неизвестно'}`;
    await refreshStatus();
  });

  refreshStatus().catch(() => {});
})();
