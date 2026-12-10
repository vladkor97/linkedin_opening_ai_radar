// Фоновый Service Worker (Manifest V3): планирование с джиттером, управление неактивной вкладкой и связь с демоном
import { RADAR_CONFIG } from './config.generated.js';

const EXTENSION_VERSION = '1.6.0';
const SWEEP_ALARM = 'radar-scheduled-sweep';
const STEP_WATCHDOG_ALARM = 'radar-step-watchdog';

async function apiRequest(path, method = 'GET', body = null) {
  const opts = {
    method,
    headers: {
      'Content-Type': 'application/json',
      'X-Radar-Token': RADAR_CONFIG.authToken,
    },
  };
  if (body !== null) {
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(`${RADAR_CONFIG.apiBase}${path}`, opts);
  if (!resp.ok) {
    throw new Error(`HTTP ${resp.status} on ${path}`);
  }
  return await resp.json();
}

function randomIntervalMinutes() {
  const minM = RADAR_CONFIG.minIntervalMinutes || 130;
  const maxM = RADAR_CONFIG.maxIntervalMinutes || 180;
  return minM + Math.floor(Math.random() * (maxM - minM + 1));
}

function isWithinActiveHours() {
  const hour = new Date().getHours();
  const start = RADAR_CONFIG.activeStartHour ?? 9;
  const end = RADAR_CONFIG.activeEndHour ?? 23;
  return hour >= start && hour < end;
}

async function ensureScheduledAlarm(delayMinutes = null) {
  const delay = delayMinutes ?? randomIntervalMinutes();
  await chrome.alarms.create(SWEEP_ALARM, { delayInMinutes: delay });
  const nextRunAt = Date.now() + delay * 60_000;
  await chrome.storage.local.set({ nextScheduledAt: nextRunAt });
}

async function cleanupSweep(reason = 'completed') {
  const { sweepSession } = await chrome.storage.session.get('sweepSession');
  if (!sweepSession) return;

  // Удаляем сессию до закрытия вкладки, чтобы обработчик tabs.onRemoved не вызвал повторный cleanup
  await chrome.storage.session.remove('sweepSession');
  await chrome.alarms.clear(STEP_WATCHDOG_ALARM);

  if (sweepSession.workerWindowId) {
    await chrome.windows.remove(sweepSession.workerWindowId).catch(() => {});
  } else if (sweepSession.workerTabId) {
    await chrome.tabs.remove(sweepSession.workerTabId).catch(() => {});
  }

  if (reason !== 'daemon_offline') {
    await apiRequest('/api/sweep-complete', 'POST', {
      extensionVersion: EXTENSION_VERSION,
      weeklyBackfill: Boolean(sweepSession.weeklyBackfill),
      reason,
      unseenCollected: sweepSession.unseenCollected || 0,
      signalsCollected: sweepSession.signalsCollected || 0,
    }).catch(() => {});
  }

  await chrome.storage.local.set({
    lastSweepFinishedAt: Date.now(),
    lastSweepReason: reason,
  });
  await chrome.action.setBadgeText({ text: '' });
}

async function reportSweepTelemetry(session, extra = {}) {
  if (!session) return;
  const step = session.plan[session.stepIndex] || {};
  await apiRequest('/api/telemetry', 'POST', {
    extensionVersion: EXTENSION_VERSION,
    sweepRunning: true,
    stepIndex: session.stepIndex + 1,
    totalSteps: session.plan.length,
    stepId: step.id || step.source || 'step',
    unseenCollected: session.unseenCollected || 0,
    signalsCollected: session.signalsCollected || 0,
    ...extra,
  }).catch(() => {});
}

async function advanceSweepStep() {
  const { sweepSession } = await chrome.storage.session.get('sweepSession');
  if (!sweepSession) return;

  const nextIdx = sweepSession.stepIndex + 1;
  if (nextIdx >= sweepSession.plan.length) {
    await cleanupSweep('completed');
    return;
  }

  const nextStep = sweepSession.plan[nextIdx];
  const updated = {
    ...sweepSession,
    stepIndex: nextIdx,
    stepDispatched: false,
  };
  await chrome.storage.session.set({ sweepSession: updated });
  await chrome.alarms.create(STEP_WATCHDOG_ALARM, { delayInMinutes: 3.5 });

  await chrome.action.setBadgeText({
    text: `${nextIdx + 1}/${sweepSession.plan.length}`,
  });
  await reportSweepTelemetry(updated);

  try {
    await chrome.tabs.update(sweepSession.workerTabId, { url: nextStep.url });
  } catch {
    await cleanupSweep('worker_tab_closed');
  }
}

async function startBackgroundSweep(forceManual = false, calibrationMode = false) {
  if (!forceManual && !isWithinActiveHours()) {
    return { started: false, reason: 'outside_active_hours' };
  }

  const { sweepSession } = await chrome.storage.session.get('sweepSession');
  if (sweepSession?.status === 'running') {
    return { started: false, reason: 'already_running' };
  }

  let planData;
  try {
    const planPath = calibrationMode ? '/api/sweep-plan?mode=calibration' : '/api/sweep-plan';
    planData = await apiRequest(planPath, 'GET');
  } catch {
    await chrome.storage.local.set({ lastSweepReason: 'daemon_offline' });
    return { started: false, reason: 'daemon_offline' };
  }

  if (planData.expectedExtensionVersion && planData.expectedExtensionVersion !== EXTENSION_VERSION) {
    // Автоматически перезагружаем распакованное расширение с диска при выходе новой версии кода
    await chrome.storage.local.set({
      autoReloadResumeSweep: true,
      autoReloadForceManual: Boolean(forceManual),
    });
    chrome.runtime.reload();
    return { started: false, reason: 'reloading_extension' };
  }

  if (planData.inCooldown || !planData.plan || planData.plan.length === 0) {
    return { started: false, reason: 'in_cooldown' };
  }

  const firstStep = planData.plan[0];
  let workerTabId = null;
  let workerWindowId = null;

  // Открываем отдельное нефокусное окно (focused: false), чтобы вкладка имела активный рендерер и прокручивала 100+ карточек без кражи фокуса
  try {
    const bgWin = await chrome.windows.create({
      url: firstStep.url,
      focused: false,
      type: 'popup',
      width: 980,
      height: 780,
    });
    workerWindowId = bgWin.id;
    workerTabId = bgWin.tabs?.[0]?.id ?? null;
  } catch {
    const workerTab = await chrome.tabs.create({
      url: firstStep.url,
      active: false,
      pinned: true,
    });
    workerTabId = workerTab.id;
  }

  const newSession = {
    status: 'running',
    workerTabId,
    workerWindowId,
    plan: planData.plan,
    stepIndex: 0,
    stepDispatched: false,
    weeklyBackfill: Boolean(planData.weeklyBackfill),
    unseenCollected: 0,
    signalsCollected: 0,
    startedAt: Date.now(),
  };

  await chrome.storage.session.set({ sweepSession: newSession });
  await chrome.alarms.create(STEP_WATCHDOG_ALARM, { delayInMinutes: 3.5 });
  await chrome.action.setBadgeBackgroundColor({ color: '#0969DA' });
  await chrome.action.setBadgeText({ text: `1/${planData.plan.length}` });
  await reportSweepTelemetry(newSession);

  return { started: true, steps: planData.plan.length };
}

// Все обработчики событий регистрируются синхронно на верхнем уровне Service Worker
chrome.runtime.onInstalled.addListener(async (details) => {
  const existing = await chrome.alarms.get(SWEEP_ALARM);
  if (!existing) {
    // Первый автоматический фоновый обход запускается через 2 минуты после установки расширения
    const firstDelay = details.reason === 'install' ? 2 : randomIntervalMinutes();
    await ensureScheduledAlarm(firstDelay);
  }
  // Отправляем актуальную версию расширения демону сразу после перезагрузки в chrome://extensions
  await apiRequest('/api/telemetry', 'POST', {
    extensionVersion: EXTENSION_VERSION,
    sweepRunning: false,
  }).catch(() => {});

  const { autoReloadResumeSweep, autoReloadForceManual } = await chrome.storage.local.get([
    'autoReloadResumeSweep',
    'autoReloadForceManual',
  ]);
  if (autoReloadResumeSweep) {
    await chrome.storage.local.remove(['autoReloadResumeSweep', 'autoReloadForceManual']);
    await startBackgroundSweep(Boolean(autoReloadForceManual));
  }
});

chrome.runtime.onStartup.addListener(async () => {
  const existing = await chrome.alarms.get(SWEEP_ALARM);
  if (!existing) {
    await ensureScheduledAlarm(5);
  }
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === SWEEP_ALARM) {
    await ensureScheduledAlarm();
    await startBackgroundSweep(false);
    return;
  }

  if (alarm.name === STEP_WATCHDOG_ALARM) {
    // Если отдельная вкладка зависла на подгрузке дольше 3.5 минут — переключаемся дальше
    await advanceSweepStep();
  }
});

chrome.tabs.onRemoved.addListener(async (tabId) => {
  const { sweepSession } = await chrome.storage.session.get('sweepSession');
  if (sweepSession?.workerTabId === tabId) {
    await cleanupSweep('tab_closed');
  }
});

chrome.runtime.onMessage.addListener((message, sender, sendResponse) => {
  (async () => {
    if (message?.type === 'LINKEDIN_TAB_READY') {
      const { sweepSession } = await chrome.storage.session.get('sweepSession');
      if (
        !sweepSession ||
        sweepSession.status !== 'running' ||
        sender.tab?.id !== sweepSession.workerTabId ||
        sweepSession.stepDispatched
      ) {
        sendResponse({ shouldCollect: false });
        return;
      }

      const stepConfig = sweepSession.plan[sweepSession.stepIndex];
      await chrome.storage.session.set({
        sweepSession: { ...sweepSession, stepDispatched: true },
      });
      sendResponse({ shouldCollect: true, stepConfig });
      return;
    }

    if (message?.type === 'INGEST_BATCH') {
      try {
        const res = await apiRequest('/api/ingest', 'POST', {
          sourceId: message.sourceId,
          items: message.items || [],
        });
        const { sweepSession } = await chrome.storage.session.get('sweepSession');
        if (sweepSession) {
          const updated = {
            ...sweepSession,
            unseenCollected: (sweepSession.unseenCollected || 0) + (res.newlyInserted || 0),
            signalsCollected: (sweepSession.signalsCollected || 0) + (res.candidateSignals || 0),
          };
          await chrome.storage.session.set({ sweepSession: updated });
          await reportSweepTelemetry(updated);
        }
        sendResponse(res);
      } catch {
        sendResponse({ abortSweep: true });
      }
      return;
    }

    if (message?.type === 'RATE_LIMIT_HIT') {
      await apiRequest('/api/rate-limit', 'POST', {}).catch(() => {});
      await cleanupSweep('rate_limited');
      sendResponse({ ok: true });
      return;
    }

    if (message?.type === 'STEP_DONE') {
      const { sweepSession } = await chrome.storage.session.get('sweepSession');
      if (!sweepSession || sender.tab?.id !== sweepSession.workerTabId) {
        sendResponse({ ok: false });
        return;
      }
      await reportSweepTelemetry(sweepSession, { lastStepResult: message.result || null });
      const stopReason = message.result?.stopReason;
      if (stopReason === 'auth_wall' || stopReason === 'rate_limited' || stopReason === 'aborted_by_daemon') {
        await cleanupSweep(stopReason);
      } else {
        await advanceSweepStep();
      }
      sendResponse({ ok: true });
      return;
    }

    if (message?.type === 'TRIGGER_MANUAL_SWEEP') {
      const out = await startBackgroundSweep(true, false);
      sendResponse(out);
      return;
    }

    if (message?.type === 'TRIGGER_CALIBRATION_SWEEP') {
      const out = await startBackgroundSweep(true, true);
      sendResponse(out);
      return;
    }

    if (message?.type === 'GET_POPUP_STATUS') {
      const [{ sweepSession }, localData] = await Promise.all([
        chrome.storage.session.get('sweepSession'),
        chrome.storage.local.get(['nextScheduledAt', 'lastSweepFinishedAt', 'lastSweepReason']),
      ]);

      let daemonStats = null;
      try {
        const data = await apiRequest('/api/leads', 'GET');
        daemonStats = data.stats;
      } catch {
        daemonStats = null;
      }

      sendResponse({
        apiBase: RADAR_CONFIG.apiBase,
        isRunning: Boolean(sweepSession?.status === 'running'),
        stepProgress: sweepSession
          ? `${sweepSession.stepIndex + 1} / ${sweepSession.plan.length}`
          : null,
        daemonStats,
        ...localData,
      });
      return;
    }

    sendResponse({ ok: false });
  })();

  return true;
});
