// Скрипт в MAIN world: перехватывает fetch, XHR, RSC-потоки и SSR-блоки LinkedIn для извлечения точных URN постов
(() => {
  if (window.__linkedinRadarMainHooked) return;
  window.__linkedinRadarMainHooked = true;

  const ORIGIN = window.location.origin;
  const URN_REGEX = /urn:li:(?:activity|ugcPost|share):\d{18,20}/g;
  const POST_SLUG_ID_REGEX = /-(activity|ugcPost|share)-(\d{18,20})\b/;
  const PERMALINK_REGEX = /(?:https:\/\/www\.linkedin\.com)?\/(?:posts\/[a-zA-Z0-9_%-]+-(?:activity|ugcPost|share)-\d{18,20}-[a-zA-Z0-9_-]+|feed\/update\/urn:li:(?:activity|ugcPost|share):\d{18,20}\/?)/;
  const SHORTLINK_OR_POST_REGEX = /https:\/\/(?:lnkd\.in\/p\/[A-Za-z0-9_-]+|www\.linkedin\.com\/(?:posts\/[A-Za-z0-9_%-]+|feed\/update\/urn:li:(?:activity|ugcPost|share):\d{18,20}\/?))/;
  let clipboardCaptureActive = false;

  // Безопасно перехватывает navigator.clipboard.writeText при извлечении ссылки Copy link to post, не затирая системный буфер обмена macOS
  if (navigator.clipboard && typeof navigator.clipboard.writeText === 'function') {
    const nativeWriteText = navigator.clipboard.writeText.bind(navigator.clipboard);
    navigator.clipboard.writeText = async function (text) {
      if (clipboardCaptureActive && typeof text === 'string') {
        const hit = text.match(SHORTLINK_OR_POST_REGEX);
        if (hit) {
          emitToIsolated('SHORTLINK_CAPTURED', { url: hit[0] });
          return;
        }
      }
      return nativeWriteText(text);
    };
  }

  // Ищет URN и прямую ссылку на пост внутри React Fiber props элемента карточки (SDUI 2026)
  function extractUrnAndLinkFromProps(obj, seen, depth = 0) {
    if (!obj || depth > 5) return null;
    if (typeof obj === 'string') {
      const linkMatch = obj.match(PERMALINK_REGEX);
      const urnMatch = obj.match(URN_REGEX);
      if (linkMatch || urnMatch) {
        let link = linkMatch ? linkMatch[0] : null;
        if (link && link.startsWith('/')) link = `https://www.linkedin.com${link}`;
        const urn = urnMatch ? urnMatch[0] : null;
        return { urn, link };
      }
      return null;
    }
    if (typeof obj !== 'object') return null;
    if (seen.has(obj)) return null;
    seen.add(obj);

    if (Array.isArray(obj)) {
      for (let i = 0; i < Math.min(obj.length, 25); i++) {
        const res = extractUrnAndLinkFromProps(obj[i], seen, depth + 1);
        if (res) return res;
      }
      return null;
    }

    for (const key of Object.keys(obj)) {
      if (key === 'children' || key.startsWith('_')) continue;
      let val;
      try {
        val = obj[key];
      } catch {
        continue;
      }
      const res = extractUrnAndLinkFromProps(val, seen, depth + 1);
      if (res) return res;
    }
    return null;
  }

  function tryStampElementFromFiber(el) {
    if (!el || el.hasAttribute?.('data-radar-urn')) return false;
    const fiberKey = Object.keys(el).find(
      (k) => k.startsWith('__reactFiber$') || k.startsWith('__reactProps$')
    );
    if (!fiberKey) return false;

    let fiber = el[fiberKey];
    const seen = new WeakSet();
    for (let up = 0; up < 22 && fiber; up++) {
      const props = fiber.memoizedProps || fiber;
      const hit = extractUrnAndLinkFromProps(props, seen, 0);
      if (hit && (hit.urn || hit.link)) {
        if (hit.urn) el.setAttribute('data-radar-urn', hit.urn);
        const finalUrl = hit.link || (hit.urn ? `https://www.linkedin.com/feed/update/${hit.urn}/` : '');
        if (finalUrl) el.setAttribute('data-radar-permalink', finalUrl);
        return true;
      }
      fiber = fiber.return;
    }
    return false;
  }

  function stampReactFiberUrns() {
    const root = document.querySelector('main') || document.body;
    if (!root) return;

    const candidates = new Set(
      root.querySelectorAll(
        '[data-view-name*="feed"], [data-view-name*="search-entity"], [role="listitem"], article, div.feed-shared-update-v2, li.reusable-search__result-container'
      )
    );

    // В SDUI 2026 карточки не имеют role="listitem" или article — поднимаемся от каждой ссылки на автора (/in/, /company/)
    const authorLinks = root.querySelectorAll('a[href*="/in/"], a[href*="/company/"]');
    for (const link of authorLinks) {
      let cur = link.parentElement;
      for (let d = 0; d < 10 && cur && cur !== root; d++) {
        candidates.add(cur);
        cur = cur.parentElement;
      }
    }

    for (const el of candidates) {
      tryStampElementFromFiber(el);
    }
  }

  // Поддержка работы requestAnimationFrame в скрытой вкладке (active: false)
  const nativeRaf = window.requestAnimationFrame.bind(window);
  const nativeCaf = window.cancelAnimationFrame.bind(window);
  const hiddenRafTimers = new Map();
  let syntheticRafId = 900_000_000;

  window.requestAnimationFrame = function (callback) {
    if (!document.hidden) {
      return nativeRaf(callback);
    }
    const id = ++syntheticRafId;
    const timer = setTimeout(() => {
      hiddenRafTimers.delete(id);
      try {
        callback(performance.now());
      } catch {
        // Ошибки рендера страницы не должны прерывать цикл
      }
    }, 32);
    hiddenRafTimers.set(id, timer);
    return id;
  };

  window.cancelAnimationFrame = function (id) {
    if (hiddenRafTimers.has(id)) {
      clearTimeout(hiddenRafTimers.get(id));
      hiddenRafTimers.delete(id);
      return;
    }
    nativeCaf(id);
  };

  // Пробуждение IntersectionObserver сентинелов бесконечного скролла в скрытой вкладке
  const NativeIO = window.IntersectionObserver;
  const trackedObservers = new Set();

  if (typeof NativeIO === 'function') {
    window.IntersectionObserver = function (callback, options) {
      const instance = new NativeIO(callback, options);
      const targets = new Set();
      const record = { instance, callback, targets };
      trackedObservers.add(record);

      const origObserve = instance.observe.bind(instance);
      const origUnobserve = instance.unobserve.bind(instance);
      const origDisconnect = instance.disconnect.bind(instance);

      instance.observe = function (el) {
        if (el instanceof Element) targets.add(el);
        return origObserve(el);
      };
      instance.unobserve = function (el) {
        targets.delete(el);
        return origUnobserve(el);
      };
      instance.disconnect = function () {
        targets.clear();
        trackedObservers.delete(record);
        return origDisconnect();
      };
      return instance;
    };
    window.IntersectionObserver.prototype = NativeIO.prototype;
  }

  function nudgeHiddenIntersectionObservers() {
    // Вызываем IntersectionObserver даже в нефокусном popup-окне (macOS App Nap / Window Occlusion подавляет нативный тик)
    const now = performance.now();
    const mainEl = document.querySelector('main');
    for (const rec of trackedObservers) {
      if (rec.targets.size === 0) continue;
      const entries = [];
      for (const el of rec.targets) {
        if (!el.isConnected) {
          rec.targets.delete(el);
          continue;
        }
        if (mainEl && !mainEl.contains(el)) continue;
        const rect = el.getBoundingClientRect();
        if (rect.top <= (window.innerHeight || 900) + 2400 && rect.bottom >= -400) {
          entries.push({
            target: el,
            isIntersecting: true,
            intersectionRatio: 1,
            boundingClientRect: rect,
            intersectionRect: rect,
            rootBounds: null,
            time: now,
          });
        }
      }
      if (entries.length > 0) {
        try {
          rec.callback(entries, rec.instance);
        } catch {
          // Игнорируем внутренние исключения обработчика страницы
        }
      }
    }
  }

  function emitToIsolated(type, payload) {
    window.postMessage(
      {
        source: 'LINKEDIN_RADAR_MAIN',
        type,
        payload,
      },
      ORIGIN
    );
  }

  function extractTextFromCommentary(node) {
    if (!node || typeof node !== 'object') return null;
    const direct =
      node?.commentary?.text?.text ||
      node?.commentary?.text ||
      node?.specificContent?.['com.linkedin.ugc.ShareContent']?.shareCommentary?.text ||
      node?.summary?.text?.text ||
      null;
    return typeof direct === 'string' && direct.trim().length > 30 ? direct.trim() : null;
  }

  function extractAuthorFromEntity(node) {
    const actor = node?.actor || node?.header || null;
    if (!actor || typeof actor !== 'object') return {};

    const authorName =
      actor?.name?.text ||
      actor?.title?.text ||
      (typeof actor?.name === 'string' ? actor.name : null);

    const authorHeadline =
      actor?.description?.text ||
      actor?.primarySubtitle?.text ||
      (typeof actor?.description === 'string' ? actor.description : null);

    const rawUrl =
      actor?.navigationContext?.actionTarget ||
      actor?.navigationUrl ||
      actor?.image?.attributes?.[0]?.miniProfile?.publicIdentifier ||
      '';

    let authorUrl = null;
    if (typeof rawUrl === 'string' && rawUrl.includes('/in/')) {
      authorUrl = rawUrl.split('?')[0].replace(/\/$/, '');
      if (authorUrl.startsWith('/')) {
        authorUrl = `https://www.linkedin.com${authorUrl}`;
      }
    } else if (typeof rawUrl === 'string' && /^[a-zA-Z0-9-]+$/.test(rawUrl) && rawUrl.length > 2) {
      authorUrl = `https://www.linkedin.com/in/${rawUrl}`;
    }

    return { authorName, authorHeadline, authorUrl };
  }

  function harvestVoyagerPayload(node, textsMap, postsMap, depth = 0) {
    if (!node || typeof node !== 'object' || depth > 16) return;

    if (Array.isArray(node)) {
      for (const item of node) {
        harvestVoyagerPayload(item, textsMap, postsMap, depth + 1);
      }
      return;
    }

    const urnCandidates = [
      node.urn,
      node.entityUrn,
      node.updateUrn,
      node.backendUrn,
      node?.metadata?.backendUrn,
      node?.updateMetadata?.urn,
      node?.socialDetail?.urn,
      node?.permalink,
    ]
      .filter((v) => typeof v === 'string')
      .join(' ');

    const matchedUrns = urnCandidates.match(URN_REGEX) || [];
    if (matchedUrns.length === 0 && typeof node?.permalink === 'string') {
      const slugMatch = node.permalink.match(POST_SLUG_ID_REGEX);
      if (slugMatch) {
        matchedUrns.push(`urn:li:${slugMatch[1]}:${slugMatch[2]}`);
      }
    }

    const commentaryText = extractTextFromCommentary(node);
    if (matchedUrns.length > 0 && commentaryText) {
      const primaryUrn = matchedUrns[0];
      const prevText = textsMap[primaryUrn] || '';
      if (commentaryText.length > prevText.length) {
        textsMap[primaryUrn] = commentaryText;
      }

      const { authorName, authorHeadline, authorUrl } = extractAuthorFromEntity(node);
      const prevPost = postsMap[primaryUrn];
      if (!prevPost || commentaryText.length >= prevPost.text.length) {
        postsMap[primaryUrn] = {
          urn: primaryUrn,
          nested_urns: [...new Set(matchedUrns)],
          author_name: authorName || prevPost?.author_name || null,
          author_headline: authorHeadline || prevPost?.author_headline || null,
          author_url: authorUrl || prevPost?.author_url || null,
          text: commentaryText,
        };
      }
    }

    for (const key of Object.keys(node)) {
      const val = node[key];
      if (val && typeof val === 'object') {
        harvestVoyagerPayload(val, textsMap, postsMap, depth + 1);
      }
    }
  }

  // Извлекает связки «URN поста -> окружающий фрагмент текста / профиль» из потоковых ответов RSC SDUI (где JSON.parse неприменим)
  function harvestRawStreamSnippets(rawText) {
    const hints = [];
    for (const match of rawText.matchAll(URN_REGEX)) {
      const urn = match[0];
      const idx = match.index || 0;
      const windowSlice = rawText.slice(Math.max(0, idx - 900), Math.min(rawText.length, idx + 1800));
      const unescaped = windowSlice
        .replace(/\\n/g, ' ')
        .replace(/\\"/g, '"')
        .replace(/\\u0026/g, '&');
      const inMatch = unescaped.match(/\/in\/([a-zA-Z0-9_-]{3,80})/);
      hints.push({
        urn,
        authorSlug: inMatch ? inMatch[1].toLowerCase() : null,
        contextSlice: unescaped.slice(0, 2000),
      });
    }
    return hints;
  }

  function inspectRawPayload(rawText) {
    if (!rawText || rawText.length < 20) return;
    // Перехватываем прямую короткую ссылку на пост из SDUI-ответа createUpdateShareShortlink
    const shortHit = rawText.match(/https:\/\/lnkd\.in\/p\/[A-Za-z0-9_-]+/);
    if (shortHit) {
      emitToIsolated('SHORTLINK_CAPTURED', { url: shortHit[0] });
    }
    if (rawText.length < 40) return;
    const hasUrn = rawText.includes('urn:li:activity:') || rawText.includes('urn:li:ugcPost:') || rawText.includes('urn:li:share:');
    if (!hasUrn && !rawText.includes('commentary')) return;

    const textsMap = {};
    const postsMap = {};
    let parsedOk = false;

    try {
      const parsed = JSON.parse(rawText);
      harvestVoyagerPayload(parsed, textsMap, postsMap);
      parsedOk = true;
    } catch {
      // Поток React Server Components (RSC Flight) состоит из нескольких строк — пробуем разобрать построчно
      const lines = rawText.split('\n');
      for (const ln of lines) {
        const colonIdx = ln.indexOf(':');
        const candidateJson = colonIdx > 0 && colonIdx < 8 ? ln.slice(colonIdx + 1) : ln;
        if (candidateJson.startsWith('{') || candidateJson.startsWith('[')) {
          try {
            harvestVoyagerPayload(JSON.parse(candidateJson), textsMap, postsMap);
          } catch {
            // Пропускаем не-JSON строки RSC
          }
        }
      }
    }

    const streamHints = hasUrn ? harvestRawStreamSnippets(rawText) : [];
    if (Object.keys(textsMap).length > 0 || Object.keys(postsMap).length > 0 || streamHints.length > 0) {
      emitToIsolated('VOYAGER_DATA', {
        texts: textsMap,
        posts: Object.values(postsMap),
        hints: streamHints,
        parsedOk,
      });
    }
  }

  function scanInitialSsrBlocks() {
    const nodes = document.querySelectorAll('code, script:not([src])');
    for (const node of nodes) {
      const txt = node.textContent || '';
      if (
        txt.length > 120 &&
        (txt.includes('urn:li:activity:') || txt.includes('urn:li:ugcPost:') || txt.includes('urn:li:share:'))
      ) {
        inspectRawPayload(txt);
      }
    }
  }

  function shouldInspectNetworkResponse(reqUrl, contentType = '') {
    if (!reqUrl || reqUrl.includes('/li/track') || /\.(?:png|jpe?g|gif|webp|svg|woff2?|ttf|css|js)(?:\?|$)/i.test(reqUrl)) {
      return false;
    }
    if (
      reqUrl.includes('/voyager/') ||
      reqUrl.includes('/graphql') ||
      reqUrl.includes('/rsc') ||
      reqUrl.includes('/sdui') ||
      reqUrl.includes('/flagship-web/') ||
      reqUrl.includes('/search/') ||
      reqUrl.includes('/feed/')
    ) {
      return true;
    }
    return /(?:json|x-component|text\/plain|graphql)/i.test(contentType);
  }

  const nativeFetch = window.fetch;
  window.fetch = async function (...args) {
    const response = await nativeFetch.apply(this, args);
    try {
      const reqUrl = typeof args[0] === 'string' ? args[0] : (args[0]?.url || '');
      const ct = response.headers?.get?.('content-type') || '';
      if (response.status === 429 && (reqUrl.includes('/voyager/') || reqUrl.includes('/rsc') || reqUrl.includes('/sdui'))) {
        emitToIsolated('RATE_LIMIT_DETECTED', { status: 429, url: reqUrl });
      } else if (response.ok && shouldInspectNetworkResponse(reqUrl, ct)) {
        response
          .clone()
          .text()
          .then((txt) => inspectRawPayload(txt))
          .catch(() => {});
      }
    } catch {
      // Не нарушаем штатную работу LinkedIn
    }
    return response;
  };

  const nativeXhrOpen = XMLHttpRequest.prototype.open;
  const nativeXhrSend = XMLHttpRequest.prototype.send;

  XMLHttpRequest.prototype.open = function (method, url, ...rest) {
    this.__radarUrl = typeof url === 'string' ? url : String(url || '');
    return nativeXhrOpen.call(this, method, url, ...rest);
  };

  XMLHttpRequest.prototype.send = function (...args) {
    this.addEventListener('load', function () {
      try {
        const reqUrl = this.__radarUrl || '';
        if (this.status === 429 && (reqUrl.includes('/voyager/') || reqUrl.includes('/rsc-action/'))) {
          emitToIsolated('RATE_LIMIT_DETECTED', { status: 429, url: reqUrl });
          return;
        }
        if (
          this.status >= 200 &&
          this.status < 300 &&
          (reqUrl.includes('/voyager/') || reqUrl.includes('/graphql') || reqUrl.includes('/rsc-action/'))
        ) {
          if (typeof this.responseText === 'string') {
            inspectRawPayload(this.responseText);
          } else if (this.response instanceof ArrayBuffer) {
            inspectRawPayload(new TextDecoder('utf-8').decode(this.response));
          }
        }
      } catch {
        // Игнорируем бинарные ответы
      }
    });
    return nativeXhrSend.apply(this, args);
  };

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', scanInitialSsrBlocks, { once: true });
  } else {
    scanInitialSsrBlocks();
  }

  window.addEventListener('message', (event) => {
    if (event.source !== window || event.origin !== ORIGIN) return;
    if (event.data?.type === 'RADAR_RESCAN_SSR') {
      scanInitialSsrBlocks();
      stampReactFiberUrns();
    } else if (event.data?.type === 'RADAR_NUDGE_SCROLL') {
      nudgeHiddenIntersectionObservers();
      stampReactFiberUrns();
    } else if (event.data?.type === 'RADAR_STAMP_FIBERS') {
      stampReactFiberUrns();
    } else if (event.data?.type === 'RADAR_CLIPBOARD_CAPTURE') {
      clipboardCaptureActive = Boolean(event.data?.active);
    }
  });
})();
