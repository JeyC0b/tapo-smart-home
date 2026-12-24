/*
 * Shared browser runtime for every page:
 *   - i18n:   t('key.path', {vars})   (dictionary embedded by the server)
 *   - icons:  iconSvg(name, size, cls) and the x-icon Alpine directive
 *   - API:    api.get/post/patch/del → {ok, data, error}; errors are localised
 *   - toasts: toast.error/success/info (Alpine store 'toasts')
 *   - page data: pageData() and reloadPage() (re-fetches ?_data=1)
 *   - layout component: login / logout / theme toggle
 * Page scripts register their Alpine components on 'alpine:init'.
 */
(() => {
  'use strict';

  const readJson = (id, fallback) => {
    const el = document.getElementById(id);
    if (!el) return fallback;
    try { return JSON.parse(el.textContent); } catch { return fallback; }
  };

  const APP = readJson('app-state', {});
  const DICT = readJson('i18n', {});
  const ICONS = readJson('icons', {});

  // ------------------------------------------------------------------ i18n
  function lookup(key) {
    let cur = DICT;
    for (const part of String(key).split('.')) {
      if (cur == null || typeof cur !== 'object') return undefined;
      cur = cur[part];
    }
    return typeof cur === 'string' ? cur : undefined;
  }
  function t(key, vars) {
    const s = lookup(key) ?? key;
    if (!vars) return s;
    return s.replace(/\{(\w+)\}/g, (_, k) => (vars[k] == null ? '' : String(vars[k])));
  }
  function setLang(code) {
    const lang = code === 'cs' ? 'cs' : 'en';
    document.cookie = `lang=${lang}; path=/; max-age=${60 * 60 * 24 * 365}; SameSite=Lax`;
    location.reload();
  }

  // ------------------------------------------------------------------ icons
  function esc(s) {
    return String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
  }
  function iconSvg(name, size = 20, cls = '', stroke = 1.8) {
    const inner = ICONS[name];
    if (!inner) return '';
    return `<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="${stroke}" stroke-linecap="round" stroke-linejoin="round" width="${size}" height="${size}" class="${esc(cls)}" aria-hidden="true">${inner}</svg>`;
  }
  const spinnerSvg = (size = 16, cls = '') =>
    `<svg class="animate-spin shrink-0 ${esc(cls)}" width="${size}" height="${size}" viewBox="0 0 24 24" fill="none" aria-hidden="true"><circle cx="12" cy="12" r="9" stroke="currentColor" stroke-width="3" opacity="0.25"/><path d="M21 12a9 9 0 0 0-9-9" stroke="currentColor" stroke-width="3" stroke-linecap="round"/></svg>`;

  // ------------------------------------------------------------------ toasts
  const DURATION = { error: 9000, success: 3000, info: 5000 };
  let toastSeq = 1;
  function pushToast(kind, text) {
    const message = String(text ?? '').trim();
    if (!message || !window.Alpine) return 0;
    const store = Alpine.store('toasts');
    // Collapse an identical message that is already on screen.
    if (store.items.some(x => x.kind === kind && x.text === message)) return 0;
    const id = toastSeq++;
    store.items.push({ id, kind, text: message });
    setTimeout(() => store.dismiss(id), DURATION[kind] || 5000);
    return id;
  }
  const toast = {
    error: text => pushToast('error', text),
    success: text => pushToast('success', text),
    info: text => pushToast('info', text),
  };

  // ------------------------------------------------------------------ API
  async function apiError(res) {
    let raw = '';
    try { raw = await res.text(); } catch { /* unreadable */ }
    let body = null;
    if (raw.trim().startsWith('{')) { try { body = JSON.parse(raw); } catch { body = null; } }
    if (body && typeof body === 'object') {
      if (typeof body.code === 'string' && body.code) {
        const key = `errors.${body.code}`;
        const translated = t(key, body);
        if (translated !== key) return translated;
      }
      const msg = typeof body.message === 'string' ? body.message : (typeof body.error === 'string' ? body.error : '');
      if (msg) return msg;
    }
    // No JSON: a proxy answers while the server restarts. Its HTML page helps nobody.
    if ([502, 503, 504].includes(res.status)) return t('errors.network');
    if (res.status === 401) return t('errors.unauthorized');
    if (res.status === 403) return t('errors.forbidden');
    if (res.status === 404) return t('errors.not_found');
    return t('errors.request_failed', { status: res.status });
  }

  /** fetch + JSON → {ok, data, error, status}; never throws. */
  async function request(method, url, body) {
    const init = { method, headers: {}, credentials: 'same-origin' };
    if (body !== undefined) {
      init.headers['content-type'] = 'application/json';
      init.body = JSON.stringify(body);
    }
    let res;
    try { res = await fetch(url, init); }
    catch { return { ok: false, error: t('errors.network'), status: 0 }; }
    if (!res.ok) return { ok: false, error: await apiError(res), status: res.status };
    try { return { ok: true, data: await res.json(), status: res.status }; }
    catch { return { ok: true, data: undefined, status: res.status }; }
  }
  const api = {
    get: url => request('GET', url),
    post: (url, body = {}) => request('POST', url, body),
    patch: (url, body = {}) => request('PATCH', url, body),
    del: url => request('DELETE', url),
    /** Same as the above, but shows a toast on failure. Returns the result. */
    async run(method, url, body, successText) {
      const r = await request(method, url, body);
      if (!r.ok) toast.error(r.error);
      else if (successText) toast.success(successText);
      return r;
    },
  };

  // ------------------------------------------------------------------ page data
  const pageData = () => readJson('page-data', {});
  /**
   * Call `fn` when the page is looked at again after more than `ms` in the background (another tab,
   * a locked phone, the back button). Returns a function that stops it.
   */
  function onReturn(fn, ms = 10000) {
    let left = Date.now();
    const visible = () => {
      if (document.hidden) { left = Date.now(); return; }
      if (Date.now() - left > ms) fn();
    };
    const shown = e => { if (e.persisted) fn(); };
    document.addEventListener('visibilitychange', visible);
    window.addEventListener('pageshow', shown);
    return () => {
      document.removeEventListener('visibilitychange', visible);
      window.removeEventListener('pageshow', shown);
    };
  }
  let reloads = 0;
  let newest = null;
  /**
   * Re-fetch the data of the current page. Null when there is nothing to show: it failed (a toast says
   * so), or a newer reload has been started meanwhile, whose answer is the one that counts.
   */
  function reloadPage() { return (newest = fetchPage(++reloads)); }
  async function fetchPage(mine) {
    const url = new URL(location.href);
    url.searchParams.set('_data', '1');
    const r = await api.get(url.pathname + url.search);
    if (mine !== reloads) { await newest; return null; }  // the caller waits until the page shows the newest data
    // 401, or a page redirect (expired admin session) that answered with HTML instead of JSON:
    // reload so the server renders the right page for the current session.
    if (r.status === 401 || (r.ok && (r.data === undefined || r.data === null))) { location.reload(); return null; }
    if (!r.ok) { toast.error(r.error); return null; }
    return r.data;
  }

  // ------------------------------------------------------------------ formatting
  const locale = () => (APP.lang === 'cs' ? 'cs-CZ' : 'en-GB');
  function fmtDateTime(v, opts) {
    if (!v) return '—';
    const d = new Date(v);
    if (isNaN(d.getTime())) return String(v);
    return d.toLocaleString(locale(), opts || { dateStyle: 'short', timeStyle: 'medium' });
  }
  function fmtTime(v) {
    if (!v) return '—';
    const d = new Date(v);
    return isNaN(d.getTime()) ? String(v) : d.toLocaleTimeString(locale(), { hour: '2-digit', minute: '2-digit' });
  }
  function fmtAgo(v) {
    if (!v) return '—';
    const d = new Date(v);
    if (isNaN(d.getTime())) return String(v);
    const s = Math.round((Date.now() - d.getTime()) / 1000);
    const rtf = new Intl.RelativeTimeFormat(locale(), { numeric: 'auto' });
    if (Math.abs(s) < 60) return rtf.format(-s, 'second');
    if (Math.abs(s) < 3600) return rtf.format(-Math.round(s / 60), 'minute');
    if (Math.abs(s) < 86400) return rtf.format(-Math.round(s / 3600), 'hour');
    return rtf.format(-Math.round(s / 86400), 'day');
  }
  function fmtNum(v, digits = 1, useGrouping = true) {
    if (v == null || v === '' || isNaN(Number(v))) return '—';
    return Number(v).toLocaleString(locale(), { minimumFractionDigits: digits, maximumFractionDigits: digits, useGrouping });
  }
  /** A number as it is typed here ("22,5" in Czech), without padding zeros. */
  function numText(v) {
    if (v == null || v === '' || !Number.isFinite(Number(v))) return '';
    return Number(v).toLocaleString(locale(), { maximumFractionDigits: 6, useGrouping: false });
  }
  /** "18:45" today, "24. 12. 18:45" on any other day. */
  function fmtWhen(v) {
    const d = new Date(v);
    if (!v || isNaN(d.getTime())) return '—';
    if (d.toDateString() === new Date().toDateString()) return fmtTime(v);
    return d.toLocaleString(locale(), { day: 'numeric', month: 'numeric', hour: '2-digit', minute: '2-digit' });
  }
  // Same definition as util.number_from_text on the server: "21,5", "1 234.5" and "-3.4 °C" are
  // numbers; times, dates and lists are not.
  const NUMBER_TEXT = /^([+-]?\d[\d\s]*(?:[.,]\d+)?(?:e[+-]?\d+)?)\s*[\p{L}°%]?[^\d:;,\-]{0,10}$/iu;
  function numberFromText(v) {
    if (typeof v === 'number') return Number.isFinite(v) ? v : null;
    if (typeof v !== 'string' || v.length > 64) return null;
    const m = NUMBER_TEXT.exec(v.trim());
    const n = m ? Number(m[1].replace(/\s/g, '').replace(',', '.')) : NaN;
    return Number.isFinite(n) ? n : null;
  }
  /** Local value for <input type="datetime-local">. */
  function toLocalInput(v) {
    const d = v ? new Date(v) : new Date();
    if (isNaN(d.getTime())) return '';
    const p = n => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}T${p(d.getHours())}:${p(d.getMinutes())}`;
  }
  const nameOf = d => (d ? (d.custom_name || d.tapo_alias || d.device_id || (d.id != null ? `#${d.id}` : '')) : '');

  /** Devices to pick from: a hidden one only where it is chosen already. */
  const offered = (devices, ...chosen) => (devices || []).filter(d => !d.excluded || chosen.some(id => Number(id) === d.id));

  const KIND_ICON = {
    sensor: 'thermometer', motion: 'motion', contact: 'door', leak: 'water', switch: 'switch', plug: 'plug',
    bulb: 'bulb', fan: 'fan', strip: 'strip', button: 'button', hub: 'hub',
  };
  const kindIcon = kind => KIND_ICON[kind] || 'devices';
  const labelOr = (key, fallback) => { const s = t(key); return s === key ? fallback : s; };
  const kindLabel = kind => labelOr(`kind.${kind}`, kind);
  const widgetKindLabel = kind => labelOr(`widgets.kind_${kind}`, kind);

  function hsvToHex(h, s, v) {
    const sat = s / 100, val = v / 100;
    const c = val * sat;
    const hh = (((h % 360) + 360) % 360) / 60;
    const x = c * (1 - Math.abs((hh % 2) - 1));
    let r = 0, g = 0, b = 0;
    if (hh < 1) [r, g, b] = [c, x, 0];
    else if (hh < 2) [r, g, b] = [x, c, 0];
    else if (hh < 3) [r, g, b] = [0, c, x];
    else if (hh < 4) [r, g, b] = [0, x, c];
    else if (hh < 5) [r, g, b] = [x, 0, c];
    else [r, g, b] = [c, 0, x];
    const m = val - c;
    const to255 = n => Math.round((n + m) * 255).toString(16).padStart(2, '0');
    return `#${to255(r)}${to255(g)}${to255(b)}`;
  }
  function hexToHsv(hex) {
    const s = String(hex || '#000000').replace('#', '');
    const r = parseInt(s.slice(0, 2), 16) / 255;
    const g = parseInt(s.slice(2, 4), 16) / 255;
    const b = parseInt(s.slice(4, 6), 16) / 255;
    const max = Math.max(r, g, b), min = Math.min(r, g, b);
    const d = max - min;
    let h = 0;
    if (d !== 0) {
      if (max === r) h = ((g - b) / d) % 6;
      else if (max === g) h = (b - r) / d + 2;
      else h = (r - g) / d + 4;
    }
    h = Math.round(h * 60);
    if (h < 0) h += 360;
    return [h, max === 0 ? 0 : Math.round((d / max) * 100), Math.round(max * 100)];
  }
  const parseHsv = v => {
    if (Array.isArray(v)) return v.map(Number);
    if (typeof v === 'string' && v.includes(',')) return v.split(',').map(Number);
    return null;
  };
  const DAYS = ['days.mon', 'days.tue', 'days.wed', 'days.thu', 'days.fri', 'days.sat', 'days.sun'];
  const daysMaskToList = mask => DAYS.map((_, i) => Boolean(Number(mask) & (1 << i)));
  const listToDaysMask = list => list.reduce((a, b, i) => a | (b ? 1 << i : 0), 0);

  // A dialog closes when its backdrop is clicked, but not when a text selection only ends there.
  let pressedOn = null;
  document.addEventListener('mousedown', e => { pressedOn = e.target; }, true);
  const pressedHere = el => pressedOn === el;

  /** Busy-map helper: run `fn` while `obj.busy[key]` is true. */
  async function withBusy(obj, key, fn) {
    if (obj.busy[key]) return undefined;
    obj.busy[key] = true;
    try { return await fn(); } finally { obj.busy[key] = false; }
  }

  // ------------------------------------------------------------------ exports
  Object.assign(window, {
    APP, t, labelOr, setLang, iconSvg, spinnerSvg, esc, toast, api, apiError, pageData, reloadPage, onReturn,
    fmtDateTime, fmtTime, fmtWhen, fmtAgo, fmtNum, numText, numberFromText, toLocalInput, nameOf, offered, kindIcon, kindLabel, widgetKindLabel,
    hsvToHex, hexToHsv, parseHsv,
    DAYS, daysMaskToList, listToDaysMask, withBusy, pressedHere,
  });

  // ------------------------------------------------------------------ Alpine
  document.addEventListener('alpine:init', () => {
    Alpine.store('toasts', {
      items: [],
      dismiss(id) { this.items = this.items.filter(x => x.id !== id); },
    });

    /* x-icon="'bulb'" / x-icon.16="expr" — renders an icon from the shared set. */
    Alpine.directive('icon', (el, { expression, modifiers }, { evaluateLater, effect }) => {
      const get = evaluateLater(expression);
      const size = Number(modifiers.find(m => /^\d+$/.test(m))) || 20;
      effect(() => get(name => { el.innerHTML = iconSvg(name, size); }));
    });

    Alpine.data('layout', () => ({
      theme: APP.theme || 'dark',
      isAdmin: !!APP.isAdmin,
      passwordSet: !!APP.passwordSet,
      loginOpen: false,
      loginPwd: '',
      loginErr: '',
      loginBusy: false,
      get setupMode() { return !this.passwordSet; },
      init() {
        // First run: offer to set a password, until somebody closes the dialog in this browser.
        let dismissed = false;
        try { dismissed = localStorage.getItem('setup-dismissed') === '1'; } catch { /* storage blocked */ }
        if (this.setupMode && !dismissed) this.openLogin();
        // On a phone the bottom menu is wider than the screen: bring the current page into view.
        for (const a of document.querySelectorAll('nav [aria-current]')) a.scrollIntoView({ block: 'nearest', inline: 'center' });
      },
      closeLogin() {
        if (!this.loginOpen) return;
        this.loginOpen = false;
        if (this.setupMode) try { localStorage.setItem('setup-dismissed', '1'); } catch { /* storage blocked */ }
      },
      openLogin() {
        this.loginErr = '';
        this.loginOpen = true;
        this.$nextTick(() => this.$refs.loginInput?.focus());
      },
      toggleTheme() {
        this.theme = this.theme === 'dark' ? 'light' : 'dark';
        document.documentElement.classList.toggle('dark', this.theme === 'dark');
        document.documentElement.style.colorScheme = this.theme;
        document.cookie = `theme=${this.theme}; path=/; max-age=${60 * 60 * 24 * 365}; SameSite=Lax`;
      },
      async doLogin() {
        this.loginErr = '';
        this.loginBusy = true;
        const r = await api.post('/api/auth', {
          password: this.loginPwd, action: this.setupMode ? 'set_initial' : 'login',
        });
        this.loginBusy = false;
        if (!r.ok) { this.loginErr = r.error; return; }
        this.loginPwd = '';
        this.loginOpen = false;
        location.reload();
      },
      async doLogout() {
        await api.post('/api/auth/logout');
        location.href = '/';
      },
    }));
  });
})();
