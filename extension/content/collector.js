// Контент-скрипт (ISOLATED world): мультистратегический сборщик карточек ленты и поиска LinkedIn (SDUI + Voyager + DOM)
(() => {
  if (window.__linkedinRadarCollectorLoaded) return;
  window.__linkedinRadarCollectorLoaded = true;

  const GENERIC_HIRING_RE =
    /(\bwe['’]?re\s+hiring\b|\bhiring\b|\blooking\s+for\b|\bopen\s+role\b|\bopen\s+position\b|\bjoin\s+(?:our|my)\s+team\b|\bdm\s+me\b|\bsend\s+(?:your\s+)?(?:cv|resume)\b|\bjob\s+opening\b|#hiring\b|#headofai\b|ищем|ищет|ищут|ищу\s+в\s+команду|нужен\s+|ваканси[яиюй]|нанимаем|нанимает|в\s+поиске|в\s+команду|присылайте\s+резюме|пишите\s+(?:мне\s+)?в\s+(?:лс|тг|личку))/i;

  const PROMOTED_RE = /\b(Promoted|Продвигается|Реклама)\b/i;
  const COMPOSE_BOX_RE = /^(?:Start a post|Начать публикацию|Share an article)\b/i;
  const SOCIAL_HEADER_RE = /\b(likes\s+this|liked\s+this|commented|reposted\s+this|finds\s+this|celebrates\s+this|supports\s+this|нравится\s+это|прокомментировал|поделился)\b/i;
  const HEADER_NOISE_RE = /^(?:feed\s+post|публикация\s+в\s+ленте|•\s*(?:1st|2nd|3rd\+?|\d-й)|(?:now|\d{1,2}\s*(?:m|min|h|hr|d|w|mo|мин|ч|д|дн|нед|мес)\.?)[\s•]*(?:edited|изменено)?[\s•]*|follow|connect|отслеживать|visit\s+website|visit\s+my\s+website|learn\s+more)$/i;
  const URN_ALL_RE = /urn:li:(?:activity|ugcPost|share):\d{18,20}/g;
  const ENCODED_URN_RE = /urn%3Ali%3A(activity|ugcPost|share)%3A(\d{18,20})/gi;
  const SLUG_ACTIVITY_RE = /-(activity|ugcPost|share)-(\d{18,20})\b/g;
  const SNOWFLAKE_19_RE = /\b(7[2-9]\d{17})\b/g;

  // Набор селекторов карточек для классического Ember, поиска и новой SDUI-ленты LinkedIn
  const CARD_SELECTORS = [
    '[data-urn*="urn:li:activity:"]',
    '[data-urn*="urn:li:ugcPost:"]',
    '[data-urn*="urn:li:share:"]',
    '[data-id*="urn:li:activity:"]',
    '[data-id*="urn:li:ugcPost:"]',
    '[data-id*="urn:li:share:"]',
    '[data-chameleon-result-urn*="urn:li:"]',
    '[data-entity-urn*="urn:li:"]',
    '[data-view-name="feed-full-update"]',
    '[data-view-name*="feed-update"]',
    '[data-view-name="search-entity-result-universal-template"]',
    '[componentkey*="FeedType"]',
    'div.feed-shared-update-v2',
    'div.occludable-update',
    'li.reusable-search__result-container',
    'main div[role="listitem"]',
    'main article',
  ].join(', ');

  const voyagerFullTextByUrn = new Map();
  const voyagerPostsQueue = new Map();
  const streamUrnHints = [];
  let latestCapturedShortlink = null;
  let rateLimited = false;
  let activeRunInProgress = false;

  const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

  window.addEventListener('message', (event) => {
    if (event.source !== window || event.origin !== window.location.origin) return;
    const msg = event.data;
    if (!msg || msg.source !== 'LINKEDIN_RADAR_MAIN') return;

    if (msg.type === 'RATE_LIMIT_DETECTED') {
      rateLimited = true;
      chrome.runtime.sendMessage({ type: 'RATE_LIMIT_HIT' }).catch(() => {});
    } else if (msg.type === 'SHORTLINK_CAPTURED' && msg.payload?.url) {
      latestCapturedShortlink = msg.payload.url;
    } else if (msg.type === 'VOYAGER_DATA' && msg.payload) {
      const { texts = {}, posts = [], hints = [] } = msg.payload;
      for (const [urn, fullText] of Object.entries(texts)) {
        const existing = voyagerFullTextByUrn.get(urn) || '';
        if (typeof fullText === 'string' && fullText.length > existing.length) {
          voyagerFullTextByUrn.set(urn, fullText);
        }
      }
      for (const p of posts) {
        if (p?.urn && p?.text) {
          voyagerPostsQueue.set(p.urn, p);
        }
      }
      for (const h of hints) {
        if (h?.urn && streamUrnHints.length < 600) {
          streamUrnHints.push(h);
        }
      }
    }
  });

  function isBlockedOrAuthWall() {
    const path = window.location.pathname;
    return (
      path.startsWith('/login') ||
      path.startsWith('/uas/') ||
      path.startsWith('/checkpoint/') ||
      path.startsWith('/authwall')
    );
  }

  // Простой детерминированный хеш для карточек SDUI, где LinkedIn скрыл числовой URN из DOM
  function quickHashHex(input) {
    let h1 = 0xdeadbeef ^ input.length;
    let h2 = 0x41c6ce57 ^ input.length;
    for (let i = 0; i < input.length; i++) {
      const ch = input.charCodeAt(i);
      h1 = Math.imul(h1 ^ ch, 2654435761);
      h2 = Math.imul(h2 ^ ch, 1597334677);
    }
    h1 = Math.imul(h1 ^ (h1 >>> 16), 2246822507) ^ Math.imul(h2 ^ (h2 >>> 13), 3266489909);
    h2 = Math.imul(h2 ^ (h2 >>> 16), 2246822507) ^ Math.imul(h1 ^ (h1 >>> 13), 3266489909);
    return (h2 >>> 0).toString(16).padStart(8, '0') + (h1 >>> 0).toString(16).padStart(8, '0');
  }

  // Вычисляет Unix-время (сек) из 64-битного Snowflake URN LinkedIn
  function extractSnowflakeSecFromUrn(urn) {
    const m = urn?.match(/:(\d{18,20})$/);
    if (!m) return null;
    try {
      return Number(BigInt(m[1]) >> 22n) / 1000;
    } catch {
      return null;
    }
  }

  // На карточках SDUI 2026 извлекает официальный shortlink поста (lnkd.in/p/...) через меню «Copy link to post» без касания системного буфера обмена
  async function resolveSduiDirectPermalink(card) {
    const menuBtn = card.querySelector(
      'button[aria-label*="control menu" i], button[aria-label*="меню управления" i], button[aria-label*="More actions" i], button[aria-haspopup="menu"]'
    );
    if (!menuBtn) return null;

    try {
      card.scrollIntoView({ block: 'center', behavior: 'instant' });
    } catch {
      // Игнорируем ошибку прокрутки
    }
    await sleep(80);

    // Помечаем старые тосты от предыдущих карточек, чтобы никогда не прочитать чужую ссылку
    for (const oldToast of document.querySelectorAll('a[href*="lnkd.in/p/"], a[href*="url=https%3A%2F%2Flnkd.in%2Fp%2F"]')) {
      oldToast.dataset.radarConsumed = '1';
    }

    latestCapturedShortlink = null;
    window.postMessage({ source: 'LINKEDIN_RADAR_ISO', type: 'RADAR_CLIPBOARD_CAPTURE', active: true }, window.location.origin);

    try {
      menuBtn.click();
      let copyItem = null;
      for (let i = 0; i < 10; i++) {
        await sleep(70);
        const items = document.querySelectorAll('[role="menuitem"], [role="button"], button, div[tabindex]');
        for (const it of items) {
          const txt = (it.innerText || '').trim();
          if (/^(?:copy\s+link\s+to\s+post|копировать\s+ссылку(?:\s+на\s+публикацию)?)$/i.test(txt)) {
            copyItem = it;
            break;
          }
        }
        if (copyItem) break;
      }

      if (!copyItem) {
        document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
        return null;
      }

      copyItem.click();
      for (let i = 0; i < 16; i++) {
        await sleep(80);
        if (latestCapturedShortlink) {
          card.setAttribute('data-radar-permalink', latestCapturedShortlink);
          return latestCapturedShortlink;
        }
        const toastLink = document.querySelector(
          'a[href*="lnkd.in/p/"]:not([data-radar-consumed]), a[href*="url=https%3A%2F%2Flnkd.in%2Fp%2F"]:not([data-radar-consumed])'
        );
        if (toastLink?.href) {
          toastLink.dataset.radarConsumed = '1';
          let resolved = toastLink.href;
          if (resolved.includes('/safety/go/')) {
            try {
              resolved = new URL(resolved).searchParams.get('url') || resolved;
            } catch {
              // Оставляем исходный href
            }
          }
          if (resolved.startsWith('https://lnkd.in/p/')) {
            card.setAttribute('data-radar-permalink', resolved);
            return resolved;
          }
        }
      }
      return null;
    } catch {
      return null;
    } finally {
      window.postMessage({ source: 'LINKEDIN_RADAR_ISO', type: 'RADAR_CLIPBOARD_CAPTURE', active: false }, window.location.origin);
      document.dispatchEvent(new KeyboardEvent('keydown', { key: 'Escape', bubbles: true }));
      await sleep(70);
    }
  }

  // Извлекает точный таймстемп из 19-значного Snowflake ID в атрибутах карточки (без синтеза фальшивого urn:li:activity:, который даёт 404 на share/ugcPost)
  function extractSnowflakeTimestampFromAttrs(card) {
    const nowMs = BigInt(Date.now());
    const minMs = nowMs - 90n * 86400n * 1000n;
    const maxMs = nowMs + 86400n * 1000n;
    for (const el of [card, ...card.querySelectorAll('[componentkey], [data-id], [id]')]) {
      const attrBlob = `${el.getAttribute('componentkey') || ''} ${el.getAttribute('data-id') || ''} ${el.id || ''}`;
      for (const m of attrBlob.matchAll(SNOWFLAKE_19_RE)) {
        try {
          const tsMs = BigInt(m[1]) >> 22n;
          if (tsMs >= minMs && tsMs <= maxMs) {
            return Number(tsMs) / 1000;
          }
        } catch {
          // Невалидный BigInt
        }
      }
    }
    return null;
  }

  // Оценка возраста поста по тексту шапки («2h», «5 дн.», «1w»), если в карточке нет Snowflake ID
  function estimateRelativeAgeSec(cardText) {
    const headerSlice = cardText.slice(0, 320);
    const rules = [
      { re: /\b(\d{1,2})\s*(?:m|min|мин)\b/i, mult: 60 },
      { re: /\b(\d{1,2})\s*(?:h|hr|hrs|ч|час)\b/i, mult: 3600 },
      { re: /\b(\d{1,2})\s*(?:d|д|дн)\b/i, mult: 86400 },
      { re: /\b(\d{1,2})\s*(?:w|wk|нед)\b/i, mult: 7 * 86400 },
      { re: /\b(\d{1,2})\s*(?:mo|мес)\b/i, mult: 30 * 86400 },
    ];
    for (const { re, mult } of rules) {
      const m = headerSlice.match(re);
      if (m) {
        return Math.floor(Date.now() / 1000) - parseInt(m[1], 10) * mult;
      }
    }
    return null;
  }

  // Рекурсивно декодирует строки (включая base64 Protobuf) и байтовые массивы внутри data-view-tracking-scope
  function scanTrackingNodeValue(val, foundSet, depth = 0) {
    if (!val || depth > 8) return;
    if (typeof val === 'string') {
      for (const m of val.matchAll(URN_ALL_RE)) {
        foundSet.add(m[0]);
      }
      if (val.length >= 24 && val.length <= 4096 && /^[A-Za-z0-9+/=_-]+$/.test(val)) {
        try {
          const normalizedB64 = val.replace(/-/g, '+').replace(/_/g, '/');
          const bin = atob(normalizedB64);
          for (const m of bin.matchAll(URN_ALL_RE)) {
            foundSet.add(m[0]);
          }
        } catch {
          // Строка не являлась base64
        }
      }
      return;
    }
    if (Array.isArray(val)) {
      if (val.length > 12 && val.length < 8000 && typeof val[0] === 'number') {
        try {
          const decoded = new TextDecoder('utf-8').decode(new Uint8Array(val));
          for (const m of decoded.matchAll(URN_ALL_RE)) {
            foundSet.add(m[0]);
          }
        } catch {
          // Игнорируем ошибку декодирования
        }
        return;
      }
      for (const item of val) {
        scanTrackingNodeValue(item, foundSet, depth + 1);
      }
      return;
    }
    if (typeof val === 'object') {
      for (const k of Object.keys(val)) {
        scanTrackingNodeValue(val[k], foundSet, depth + 1);
      }
    }
  }

  // Сопоставляет карточку без DOM-атрибута URN с перехваченным потоком RSC/Voyager по фрагменту текста или автору
  function matchUrnFromStreamHints(bodyText, authorUrl) {
    const cleanBody = extractCanonicalBodyForHash(bodyText);
    const probe = cleanBody.slice(0, 55).trim();
    const authorSlug = authorUrl?.includes('/in/')
      ? authorUrl.split('/in/')[1].split('/')[0].toLowerCase()
      : null;

    if (probe.length >= 25) {
      for (const h of streamUrnHints) {
        if (h.contextSlice && h.contextSlice.includes(probe)) {
          return h.urn;
        }
      }
    }
    if (authorSlug) {
      const slugMatches = streamUrnHints.filter((h) => h.authorSlug === authorSlug);
      if (slugMatches.length === 1) {
        return slugMatches[0].urn;
      }
    }
    return null;
  }

  // Извлекает все Snowflake URN из React Fiber атрибутов, base64 tracking-scope, componentkey и ссылок карточки
  function extractUrnsFromCard(card, domText = '', authorUrl = null) {
    const found = new Set();

    const stampedUrn =
      card.getAttribute('data-radar-urn') ||
      card.querySelector('[data-radar-urn]')?.getAttribute('data-radar-urn');
    if (stampedUrn) {
      found.add(stampedUrn);
    }

    const html = card.outerHTML || '';

    for (const m of html.matchAll(URN_ALL_RE)) {
      found.add(m[0]);
    }
    for (const m of html.matchAll(ENCODED_URN_RE)) {
      const rawType = m[1].toLowerCase() === 'ugcpost' ? 'ugcPost' : m[1].toLowerCase();
      found.add(`urn:li:${rawType}:${m[2]}`);
    }
    for (const m of html.matchAll(SLUG_ACTIVITY_RE)) {
      const rawType = m[1].toLowerCase() === 'ugcpost' ? 'ugcPost' : m[1].toLowerCase();
      found.add(`urn:li:${rawType}:${m[2]}`);
    }

    const trackingNodes = [card, ...card.querySelectorAll('[data-view-tracking-scope]')];
    for (const tn of trackingNodes) {
      const rawScope = tn.getAttribute?.('data-view-tracking-scope');
      if (!rawScope) continue;
      try {
        scanTrackingNodeValue(JSON.parse(rawScope), found);
      } catch {
        scanTrackingNodeValue(rawScope, found);
      }
    }

    if (found.size === 0 && domText) {
      const streamMatched = matchUrnFromStreamHints(domText, authorUrl);
      if (streamMatched) {
        found.add(streamMatched);
      }
    }

    return [...found];
  }

  const LOAD_MORE_LABEL_RE =
    /^(?:show\s+more(?:\s+results|\s+feed\s+updates|\s+posts|\s+updates)?|see\s+more\s+results|load\s+more(?:\s+results)?|more\s+results|показать\s+(?:еще|ещё|больше)(?:\s+результат\w*|\s+публикац\w*)?|загрузить\s+(?:еще|ещё))$/i;

  // Объединяет селекторный поиск и структурный обход вокруг ссылок /in/ и /company/, чтобы SDUI-подгрузка не теряла карточки
  function findDomPostCards() {
    const rawMatched = [...document.querySelectorAll(CARD_SELECTORS)];
    const root = document.querySelector('main') || document.body;
    const authorLinks = [...root.querySelectorAll('a[href*="/in/"], a[href*="/company/"]')];
    const discovered = new Set(rawMatched);

    for (const link of authorLinks) {
      let cur = link.parentElement;
      let bestCard = null;
      for (let depth = 0; depth < 9 && cur && cur !== root; depth++) {
        const textLen = (cur.innerText || '').trim().length;
        const siblingCount = cur.parentElement ? cur.parentElement.children.length : 0;
        if (textLen >= 75 && textLen <= 7500 && siblingCount >= 2) {
          bestCard = cur;
        }
        cur = cur.parentElement;
      }
      if (bestCard) {
        discovered.add(bestCard);
      }
    }

    const combined = [...discovered].filter((el) => {
      const len = (el.innerText || '').trim().length;
      return len >= 40 && len <= 9500;
    });
    // Оставляем только верхнеуровневые карточки без вложенных дублей
    return combined.filter(
      (el) => !combined.some((other) => other !== el && other.contains(el))
    );
  }

  async function expandTruncatedPosts(rootCards) {
    const buttons = [];
    for (const card of rootCards) {
      const btn = card.querySelector(
        'button.feed-shared-inline-show-more-text__see-more-less-toggle, button[aria-label*="see more"], button[aria-label*="ещё"], button[data-testid*="expand"]'
      );
      if (btn && !btn.dataset.radarClicked) {
        buttons.push(btn);
      }
    }
    const BATCH = 10;
    for (let i = 0; i < buttons.length; i += BATCH) {
      for (const btn of buttons.slice(i, i + BATCH)) {
        btn.dataset.radarClicked = '1';
        try {
          btn.click();
        } catch {
          // Узел мог перерисоваться
        }
      }
      await sleep(100);
    }
  }

  // Очищает шапку карточки от «Feed post», лайкнувших людей и плавающего времени «39m •», чтобы хеш оставался неизменным
  function extractCanonicalBodyForHash(rawText) {
    const lines = rawText.split('\n').map((s) => s.trim()).filter(Boolean);
    const kept = [];
    for (let i = 0; i < lines.length; i++) {
      const ln = lines[i];
      if (i < 9 && (SOCIAL_HEADER_RE.test(ln) || HEADER_NOISE_RE.test(ln))) continue;
      kept.push(ln);
    }
    return kept.join(' ').slice(0, 360);
  }

  function matchesHiringOrCustomRoles(text, roleKeywords) {
    if (GENERIC_HIRING_RE.test(text)) return true;
    if (Array.isArray(roleKeywords) && roleKeywords.length > 0) {
      const low = text.toLowerCase();
      for (const kw of roleKeywords) {
        if (typeof kw === 'string' && kw.trim().length >= 3 && low.includes(kw.trim().toLowerCase())) {
          return true;
        }
      }
    }
    return false;
  }

  function isSocialHeaderAnchor(anchor, card) {
    if (anchor.closest('.update-components-header, .feed-shared-header')) return true;
    let parent = anchor.parentElement;
    for (let d = 0; d < 3 && parent && parent !== card; d++) {
      const pText = (parent.innerText || '').trim();
      if (pText.length < 140 && SOCIAL_HEADER_RE.test(pText)) return true;
      parent = parent.parentElement;
    }
    return false;
  }

  function extractAuthorMeta(card) {
    const profileAnchors = [...card.querySelectorAll('a[href*="/in/"]')];
    let authorUrl = null;
    let authorName = null;
    let authorHeadline = null;

    for (const anchor of profileAnchors) {
      if (isSocialHeaderAnchor(anchor, card)) continue;
      const cleanHref = anchor.href.split('?')[0].replace(/\/$/, '');
      if (!cleanHref.includes('/in/')) continue;
      if (!authorUrl) authorUrl = cleanHref;

      const rawLabel = (anchor.innerText || '').trim();
      if (rawLabel && !authorName) {
        const lines = rawLabel
          .split('\n')
          .map((s) => s.trim())
          .filter((s) => s && !/^•\s*(?:1st|2nd|3rd\+|\d-й)$/i.test(s));
        if (lines.length > 0) {
          authorName = lines[0];
          if (lines.length > 1 && !HEADER_NOISE_RE.test(lines[1])) {
            authorHeadline = lines.slice(1).join(' • ').slice(0, 220);
          }
        }
      }
      if (authorUrl && authorName) break;
    }

    // Фолбэк для корпоративных страниц компаний (a[href*="/company/"])
    if (!authorUrl) {
      const compAnchor = card.querySelector('a[href*="/company/"]');
      if (compAnchor && !isSocialHeaderAnchor(compAnchor, card)) {
        authorUrl = compAnchor.href.split('?')[0].replace(/\/$/, '');
        const label = (compAnchor.innerText || '').split('\n')[0].trim();
        if (label) authorName = label;
      }
    }

    if (!authorHeadline) {
      const subEl = card.querySelector(
        '.update-components-actor__description, .feed-shared-actor__description'
      );
      if (subEl) {
        authorHeadline = (subEl.innerText || '').split('\n')[0].trim().slice(0, 220);
      }
    }

    const stampedPermalink =
      card.getAttribute('data-radar-permalink') ||
      card.querySelector('[data-radar-permalink]')?.getAttribute('data-radar-permalink');
    const permalinkEl = card.querySelector('a[href*="/feed/update/"], a[href*="/posts/"]');
    const postUrl = stampedPermalink || (permalinkEl ? permalinkEl.href.split('?')[0] : null);

    return { authorUrl, authorName, authorHeadline, postUrl };
  }

  // Находит и кликает кнопки подгрузки следующей пачки («Show more results» / «Показать еще») в SDUI и классической разметке
  async function clickLoadMoreIfPresent() {
    const legacyBtn = document.querySelector(
      'button.scaffold-finite-scroll__load-button, button.artdeco-button[aria-label*="результат"], button.artdeco-button[aria-label*="result"]'
    );
    if (legacyBtn && !legacyBtn.disabled) {
      try {
        legacyBtn.scrollIntoView({ block: 'center', behavior: 'instant' });
        legacyBtn.click();
        await sleep(1400);
        return true;
      } catch {
        // Узел перерисовался
      }
    }

    const root = document.querySelector('main') || document.body;
    const buttons = root.querySelectorAll('button, [role="button"]');
    for (const btn of buttons) {
      if (btn.disabled || btn.getAttribute('aria-disabled') === 'true') continue;
      const label = ((btn.innerText || btn.getAttribute('aria-label') || '') + '').replace(/\s+/g, ' ').trim();
      if (label.length >= 7 && label.length <= 48 && LOAD_MORE_LABEL_RE.test(label)) {
        try {
          btn.scrollIntoView({ block: 'center', behavior: 'instant' });
          btn.click();
          await sleep(1500);
          return true;
        } catch {
          // Игнорируем перерисовку кнопки
        }
      }
    }
    return false;
  }

  // Находит реальные скролл-контейнеры SDUI через getComputedStyle(el).overflowY + нативный scrollIntoView последней карточки
  function discoverScrollContainers(cards = []) {
    const containers = new Set();
    if (document.scrollingElement) containers.add(document.scrollingElement);
    if (document.documentElement) containers.add(document.documentElement);

    const lastCard = cards.length > 0 ? cards[cards.length - 1] : null;
    for (const seed of [lastCard, document.querySelector('main'), document.querySelector('.scaffold-layout__main')]) {
      let cur = seed;
      while (cur && cur !== document.documentElement) {
        if (cur.scrollHeight > cur.clientHeight + 30) {
          containers.add(cur);
        }
        cur = cur.parentElement;
      }
    }

    const blocks = document.querySelectorAll('div, main, section, ul');
    for (const el of blocks) {
      if (el.clientHeight >= 160 && el.scrollHeight > el.clientHeight + 60) {
        const oy = window.getComputedStyle(el).overflowY;
        if (oy === 'auto' || oy === 'scroll' || oy === 'overlay') {
          containers.add(el);
        }
      }
    }
    return [...containers];
  }

  function scrollAllContainers(deltaPx, cards = []) {
    const lastCard = cards.length > 0 ? cards[cards.length - 1] : null;
    if (deltaPx > 0 && lastCard) {
      try {
        lastCard.scrollIntoView({ block: 'start', behavior: 'instant' });
      } catch {
        // Элемент мог удалиться при виртуализации
      }
      const mainEl = document.querySelector('main');
      const tailEl = mainEl?.lastElementChild;
      if (tailEl) {
        try {
          tailEl.scrollIntoView({ block: 'end', behavior: 'instant' });
        } catch {
          // Игнорируем
        }
      }
    }

    const candidates = discoverScrollContainers(cards);
    for (const el of candidates) {
      if (el.scrollHeight > el.clientHeight + 30) {
        if (deltaPx > 0) {
          const targetTop = Math.max(el.scrollTop + deltaPx, el.scrollHeight - el.clientHeight - 40);
          el.scrollTo({ top: targetTop, behavior: 'instant' });
        } else {
          el.scrollBy({ top: deltaPx, behavior: 'instant' });
        }
        el.dispatchEvent(new Event('scroll', { bubbles: true }));
        el.dispatchEvent(new WheelEvent('wheel', { deltaY: deltaPx, bubbles: true }));
      }
    }

    window.scrollTo({
      top:
        deltaPx > 0
          ? Math.max(window.scrollY + deltaPx, document.documentElement.scrollHeight - window.innerHeight - 40)
          : Math.max(0, window.scrollY + deltaPx),
      behavior: 'instant',
    });
    window.dispatchEvent(new Event('scroll'));
    window.dispatchEvent(new WheelEvent('wheel', { deltaY: deltaPx, bubbles: true }));
    // Пробуждаем IntersectionObserver сентинелы бесконечного скролла и размечаем React Fiber
    window.postMessage({ source: 'LINKEDIN_RADAR_ISO', type: 'RADAR_NUDGE_SCROLL' }, window.location.origin);
  }

  // Ждём появления первых постов в DOM или в перехвате Voyager до 8 секунд (актуально для неактивных вкладок)
  async function waitForInitialHydration() {
    window.postMessage({ source: 'LINKEDIN_RADAR_ISO', type: 'RADAR_RESCAN_SSR' }, window.location.origin);
    for (let i = 0; i < 16; i++) {
      if (isBlockedOrAuthWall()) return;
      if (voyagerPostsQueue.size > 0 || findDomPostCards().length > 0) {
        await sleep(500);
        return;
      }
      await sleep(500);
    }
  }

  async function collectStep(stepConfig) {
    if (activeRunInProgress) return;
    activeRunInProgress = true;

    const targetUnseen = stepConfig.target_unseen ?? 100;
    const targetSignals = stepConfig.target_signals ?? 20;
    const maxSeenStreak = stepConfig.max_seen_streak ?? 15;
    const hardCapClean = stepConfig.hard_cap_clean ?? 240;
    const sourceType = stepConfig.source || 'feed_top';
    const sourceId = stepConfig.id || sourceType;
    const roleKeywords = stepConfig.role_keywords || [];
    const maxAgeHours = stepConfig.max_age_hours ?? 264;
    const isChronological = Boolean(stepConfig.chronological);

    const visitedKeys = new Set();
    let cleanCaptured = 0;
    let unseenTotal = 0;
    let signalHits = 0;
    let consecutiveSeen = 0;
    let consecutiveStale = 0;
    let shortlinksResolved = 0;
    let emptyRounds = 0;
    let stopReason = 'hard_cap';

    try {
      await waitForInitialHydration();

      if (isBlockedOrAuthWall()) {
        await chrome.runtime.sendMessage({
          type: 'STEP_DONE',
          result: { stopReason: 'auth_wall', sourceId, cleanCaptured: 0, unseenTotal: 0 },
        });
        return;
      }

      while (cleanCaptured < hardCapClean && !rateLimited) {
        await clickLoadMoreIfPresent();

        window.postMessage({ source: 'LINKEDIN_RADAR_ISO', type: 'RADAR_STAMP_FIBERS' }, window.location.origin);
        await sleep(90);
        const cards = findDomPostCards();
        await expandTruncatedPosts(cards);

        const batch = [];

        // 1. Собираем посты из DOM-карточек (с обогащением полным текстом из Voyager кэша)
        for (const card of cards) {
          const domText = (card.innerText || '').trim();
          if (domText.length < 40 || PROMOTED_RE.test(domText) || COMPOSE_BOX_RE.test(domText)) continue;
          if (domText.includes('Profile viewers') && (domText.includes('Post impressions') || domText.includes('Analytics'))) {
            continue;
          }

          const { authorUrl, authorName, authorHeadline, postUrl } = extractAuthorMeta(card);
          const allUrns = extractUrnsFromCard(card, domText, authorUrl);

          let primaryUrn = allUrns[0] || null;
          let fallbackCreatedAt = null;
          const cleanBodyForHash = extractCanonicalBodyForHash(domText);
          if (!primaryUrn) {
            const fingerprintSeed = `${authorUrl || ''}|${cleanBodyForHash}`;
            primaryUrn = `urn:li:sdui:${quickHashHex(fingerprintSeed)}`;
            fallbackCreatedAt = extractSnowflakeTimestampFromAttrs(card) || estimateRelativeAgeSec(domText);
          }

          if (visitedKeys.has(primaryUrn)) continue;
          visitedKeys.add(primaryUrn);

          let bestText = domText;
          for (const u of allUrns) {
            const vTxt = voyagerFullTextByUrn.get(u);
            if (vTxt && vTxt.length > bestText.length * 0.7) {
              bestText = `${vTxt}\n${domText}`.slice(0, 4800);
              break;
            }
          }

          const signal = matchesHiringOrCustomRoles(bestText, roleKeywords);
          cleanCaptured += 1;
          if (signal) signalHits += 1;

          const cardCreatedSec = extractSnowflakeSecFromUrn(primaryUrn) || fallbackCreatedAt;
          const isStaleCard =
            cardCreatedSec !== null && (Date.now() / 1000 - cardCreatedSec) / 3600 > maxAgeHours;
          if (isChronological && cardCreatedSec !== null) {
            consecutiveStale = isStaleCard ? consecutiveStale + 1 : 0;
          }

          let directUrl = postUrl;
          const hasTrustedEntityUrn =
            primaryUrn.startsWith('urn:li:share:') || primaryUrn.startsWith('urn:li:ugcPost:');
          if (!directUrl && !hasTrustedEntityUrn && signal && !isStaleCard && shortlinksResolved < 60) {
            shortlinksResolved += 1;
            directUrl = await resolveSduiDirectPermalink(card);
          }

          // Никогда не формируем пустые /search/results/content/?keywords=... (в LinkedIn они возвращают 0 результатов):
          // если нет shortlink и точного share/ugcPost URN, ведём на живую ленту постов автора
          const authorActivityFallback = authorUrl
            ? authorUrl.includes('/company/')
              ? `${authorUrl.replace(/\/$/, '')}/posts/`
              : `${authorUrl.replace(/\/$/, '')}/recent-activity/all/`
            : window.location.href;

          const resolvedPostUrl =
            directUrl ||
            (hasTrustedEntityUrn || primaryUrn.startsWith('urn:li:activity:')
              ? `https://www.linkedin.com/feed/update/${primaryUrn}/`
              : authorActivityFallback);

          batch.push({
            urn: primaryUrn,
            nested_urns: allUrns,
            fallback_created_at: fallbackCreatedAt,
            source: sourceType,
            author_name: authorName,
            author_headline: authorHeadline,
            author_url: authorUrl,
            post_url: resolvedPostUrl,
            text: bestText,
            has_hiring_signal: signal,
          });
        }

        // 2. Добираем посты напрямую из перехваченных ответов Voyager/XHR (даже если DOM виртуализирован в фоне)
        for (const [vUrn, vPost] of voyagerPostsQueue.entries()) {
          voyagerPostsQueue.delete(vUrn);
          if (visitedKeys.has(vUrn)) continue;
          visitedKeys.add(vUrn);

          const signal = matchesHiringOrCustomRoles(vPost.text, roleKeywords);
          cleanCaptured += 1;
          if (signal) signalHits += 1;

          batch.push({
            urn: vUrn,
            nested_urns: vPost.nested_urns || [vUrn],
            source: sourceType,
            author_name: vPost.author_name,
            author_headline: vPost.author_headline,
            author_url: vPost.author_url,
            post_url: `https://www.linkedin.com/feed/update/${vUrn}/`,
            text: vPost.text.slice(0, 4800),
            has_hiring_signal: signal,
          });
        }

        if (batch.length === 0) {
          emptyRounds += 1;
          const noResultsBanner = document.querySelector('.search-reusable-search-no-results');
          if (
            cleanCaptured === 0 &&
            (noResultsBanner || /Ничего не найдено|No results found/i.test(document.body?.innerText || ''))
          ) {
            stopReason = 'empty_search';
            break;
          }
          if (emptyRounds === 2 || emptyRounds === 4) {
            // Качаем скролл вверх-вниз, чтобы повторно пересечь порог IntersectionObserver сентинела
            scrollAllContainers(-550, cards);
            await sleep(450);
            scrollAllContainers(1400, cards);
            await sleep(750);
          }
          if (emptyRounds >= 7) {
            stopReason = 'end_of_feed';
            break;
          }
        } else {
          emptyRounds = 0;

          const stats = await chrome.runtime.sendMessage({
            type: 'INGEST_BATCH',
            sourceId,
            items: batch,
          });

          if (!stats || stats.abortSweep) {
            stopReason = 'aborted_by_daemon';
            break;
          }

          unseenTotal += stats.newlyInserted || 0;
          consecutiveSeen = stats.tailConsecutiveSeen || 0;

          if (unseenTotal >= targetUnseen) {
            stopReason = 'target_unseen_reached';
            break;
          }
          if (isChronological && consecutiveStale >= 4) {
            // На хронологической выдаче (Latest) дальше идут только устаревшие посты (2w–4w) — сразу переходим к следующему запросу
            stopReason = 'age_cutoff_reached';
            break;
          }
          if (
            !sourceType.includes('search') &&
            signalHits >= targetSignals &&
            unseenTotal >= 45
          ) {
            stopReason = 'target_signals_reached';
            break;
          }
          if (sourceType !== 'feed_top' && consecutiveSeen >= maxSeenStreak) {
            stopReason = 'seen_streak_reached';
            break;
          }
        }

        const stepPx = 1050 + Math.floor(Math.random() * 600);
        scrollAllContainers(stepPx, cards);
        await sleep(1750 + Math.floor(Math.random() * 1150));
      }

      await chrome.runtime.sendMessage({
        type: 'STEP_DONE',
        result: {
          sourceId,
          stopReason: rateLimited ? 'rate_limited' : stopReason,
          cleanCaptured,
          unseenTotal,
          signalHits,
          domCardsNow: findDomPostCards().length,
        },
      });
    } finally {
      activeRunInProgress = false;
    }
  }

  chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
    if (message?.type === 'START_COLLECTION_STEP') {
      collectStep(message.stepConfig).catch(() => {});
      sendResponse({ started: true });
      return false;
    }
    return false;
  });

  (async () => {
    try {
      const reply = await chrome.runtime.sendMessage({
        type: 'LINKEDIN_TAB_READY',
        url: window.location.href,
      });
      if (reply?.shouldCollect && reply.stepConfig) {
        await collectStep(reply.stepConfig);
      }
    } catch {
      // Обычная пользовательская вкладка вне фонового обхода
    }
  })();
})();
