/*
 * Widget tile: the shared logic behind templates/partials/widget_tile.html
 * (the Alpine port of the old WidgetTile.svelte), used by the home grid and /widgets.
 *
 *   WidgetTile.view(widget, devices, httpValue, groupState, groupConfig)
 *       → plain view model the partial renders (classes, texts, per-kind sub-objects).
 *         Pure function: the partial calls it from a reactive getter, so the tile
 *         follows every change of its inputs.
 *
 *   WidgetTile.createHttpLoader(store, getWidgets) → { start, stop, sync, pull, pullAll }
 *       Keeps `store[widgetId]` filled with GET /api/widgets/{id}/value
 *       ({ok, value, cached_at, error, refreshed}). See createHttpLoader below.
 *
 * Class names are complete literals on purpose: Tailwind finds them by scanning this file.
 */
(() => {
  'use strict';

  // ------------------------------------------------------------------ class maps
  const SIZE = {
    xs: 'text-xs',
    sm: 'text-sm',
    md: 'text-base',
    lg: 'text-lg',
    xl: 'text-xl',
    '2xl': 'text-2xl',
    '3xl': 'text-3xl',
    '4xl': 'text-4xl',
    '5xl': 'text-5xl',
  };
  const ALIGN_TXT = { left: 'text-left', center: 'text-center', right: 'text-right' };
  const ALIGN_ITEMS = { left: 'items-start', center: 'items-center', right: 'items-end' };
  const VALIGN = { top: 'justify-start', middle: 'justify-center', bottom: 'justify-end' };
  const WEIGHT = { normal: 'font-normal', bold: 'font-bold', black: 'font-black' };
  const COLOR = {
    default: '',
    muted: 'text-slate-500 dark:text-slate-400',
    success: 'text-emerald-600 dark:text-emerald-400',
    warn: 'text-amber-600 dark:text-amber-400',
    error: 'text-rose-600 dark:text-rose-400',
  };
  // Pixel size of the state icon, scaled to match the chosen value_size.
  const ICON_PX = { xs: 14, sm: 16, md: 20, lg: 24, xl: 28, '2xl': 32, '3xl': 36, '4xl': 44, '5xl': 56 };

  const sz = (k, fb) => SIZE[String(k || fb)] || SIZE[fb];
  const alignTxt = (k, fb = 'center') => ALIGN_TXT[String(k || fb)] || ALIGN_TXT[fb];
  const alignItems = (k, fb = 'center') => ALIGN_ITEMS[String(k || fb)] || ALIGN_ITEMS[fb];
  const valign = (k, fb = 'top') => VALIGN[String(k || fb)] || VALIGN[fb];
  const wt = (k, fb = 'normal') => WEIGHT[String(k || fb)] || WEIGHT[fb];
  const cl = (k, fb = 'default') => COLOR[String(k || fb)] || '';
  const iconPx = k => ICON_PX[String(k || '3xl')] ?? 36;

  // ------------------------------------------------------------------ lookups / formatting
  function findDevice(devices, id) {
    const n = Number(id);
    return (Array.isArray(devices) ? devices : []).find(d => d && d.id === n);
  }
  const deviceName = d => d.custom_name || d.tapo_alias || d.device_id;

  function deviceMetaParts(d) {
    const parts = [];
    if (d.temperature != null) parts.push(`${fmtNum(d.temperature, 1)} °C`);
    if (d.humidity != null) parts.push(`${fmtNum(d.humidity, 0)} %`);
    if (d.energy_w != null) parts.push(`${fmtNum(d.energy_w, 1)} W`);
    if (d.battery != null) parts.push(`${t('widget_tile.battery')} ${d.battery} %`);
    return parts;
  }

  // What "on" means depends on the sensor (the same words and colours as its own tile).
  const BINARY = {
    motion: { key: 'motion', on: ['alert', 'text-rose-500', 'home.sensor.motion'], off: ['eye', 'text-slate-400', 'home.sensor.calm'] },
    contact: { key: 'state', on: ['door', 'text-amber-500', 'home.sensor.open'], off: ['lock', 'text-emerald-500', 'home.sensor.closed'] },
    leak: { key: 'state', on: ['water', 'text-rose-500', 'home.sensor.leak'], off: ['check', 'text-emerald-500', 'home.sensor.dry'] },
    other: { key: 'state', on: ['bolt', 'text-emerald-500', 'widget_tile.on'], off: ['power', 'text-slate-400', 'widget_tile.off'] },
  };
  function deviceView(d) {
    const b = BINARY[d.kind] || BINARY.other;
    const value = d[b.key];
    const [icon, cls, key] = value ? b.on : b.off;
    const muted = value == null || !d.online;
    return {
      icon,
      iconCls: muted ? 'text-slate-400' : cls,
      text: value == null ? '—' : t(key),
      textCls: muted ? 'text-slate-400' : cls === 'text-slate-400' ? 'text-slate-500' : cls,
      name: deviceName(d),
      offline: !d.online,
      meta: d.online ? deviceMetaParts(d).join(' · ')
        : d.last_seen_at ? t('device_card.last_seen', { ago: fmtAgo(d.last_seen_at) }) : t('device_card.never_seen'),
    };
  }

  /** Main HTTP value: just the number (prefix/suffix are rendered separately). */
  function httpMain(httpValue, cfg) {
    const v = httpValue ? httpValue.value : undefined;
    if (v == null) return '—';
    const num = numberFromText(v);
    if (num !== null) {
      const dec = Number(cfg.decimals ?? 1);
      return fmtNum(num, Number.isFinite(dec) ? Math.min(6, Math.max(0, Math.trunc(dec))) : 0, false);
    }
    if (typeof v === 'object') return JSON.stringify(v).slice(0, 30);
    return String(v);
  }

  function sensorView(d, cfg) {
    const primary = String(cfg.primary || 'temperature');
    let value = null;
    let unit = '';
    if (primary === 'humidity') { value = d.humidity == null ? null : fmtNum(d.humidity, 0); unit = '%'; }
    else if (primary === 'battery') { value = d.battery == null ? null : String(d.battery); unit = '%'; }
    else if (d.temperature != null) { value = fmtNum(d.temperature, 1); unit = '°C'; }
    const meta = [];
    if (primary !== 'temperature' && d.temperature != null) meta.push(`${fmtNum(d.temperature, 1)} °C`);
    if (primary !== 'humidity' && d.humidity != null) meta.push(`${t('widget_tile.humidity')} ${fmtNum(d.humidity, 0)} %`);
    if (primary !== 'battery' && d.battery != null) meta.push(`${t('widget_tile.battery')} ${d.battery} %`);
    return { value, unit, meta: meta.join(' · ') };
  }

  function groupView(widget, cfg, gs, group) {
    const on = !!gs.any_on;
    const conf = (group && group.config) || {};
    // Appearance: the tile's own render_as overrides the group's (app_device_groups.config).
    const renderAs = String(cfg.render_as || conf.render_as || 'default');
    const deviceLike = renderAs === 'bulb' || renderAs === 'plug';
    let icon;
    let iconCls;
    if (deviceLike) {
      icon = renderAs === 'bulb' ? 'bulb' : 'plug';
      iconCls = on ? (renderAs === 'bulb' ? 'text-amber-400' : 'text-emerald-500') : 'text-slate-400';
    } else {
      icon = on ? 'bolt' : 'power';
      iconCls = on ? 'text-emerald-500' : 'text-slate-400';
    }
    return {
      on,
      deviceLike,
      icon,
      iconCls,
      overlay: String(cfg.overlay_icon || conf.overlay_icon || 'layers'),
      label: (group && group.name) || widget.title || t('widget_tile.group_label'),
      count: t('widget_tile.on_count', { on: gs.on, total: gs.total }),
    };
  }

  /** The server stores a short code, optionally with a detail ("http:503"); see net_guard.fetch_error_code. */
  function httpErrorText(error) {
    const [, code, detail] = /^(\w+)(?::(.*))?$/.exec(error) || [];
    const key = `widget_tile.err_${code}`;
    const text = code ? t(key, { detail }) : key;
    return text === key ? error : text;
  }

  function httpView(widget, cfg, httpValue) {
    const layout = String(cfg.layout || 'inline');
    const error = httpValue && httpValue.error ? httpErrorText(String(httpValue.error)) : '';
    let refreshed = '';
    if (httpValue && httpValue.cached_at) {
      // `cached_at` belongs to the shown value: while the source fails, say from when it is.
      if (error) refreshed = t('widget_tile.value_from', { ts: fmtWhen(httpValue.cached_at) });
      else if (cfg.show_refresh_time) refreshed = t('widget_tile.refreshed', { ts: fmtWhen(httpValue.cached_at) });
    }
    return {
      nameShown: layout === 'sensor' && cfg.show_title !== false && !!widget.title,
      prefix: cfg.prefix || '',
      suffix: cfg.suffix || '',
      preCls: `${sz(cfg.prefix_size, 'md')} ${wt(cfg.prefix_weight, 'normal')} ${cl(cfg.prefix_color, 'muted')}`,
      sufCls: `${sz(cfg.suffix_size, 'md')} ${wt(cfg.suffix_weight, 'normal')} ${cl(cfg.suffix_color, 'muted')}`,
      main: httpMain(httpValue, cfg),
      error,
      errorText: error ? t('widget_tile.error', { msg: error.slice(0, 80) }) : '',
      stale: !!error,
      refreshed,
    };
  }

  function labelItemView(it) {
    const item = it && typeof it === 'object' ? it : {};
    if (item.type === 'spacer') {
      return { type: 'spacer', cls: item.size === 'lg' ? 'h-4' : item.size === 'md' ? 'h-2' : 'h-1', text: '' };
    }
    if (item.type === 'divider') {
      // Same look as the old <hr>: zero height + 1px top border.
      return { type: 'divider', cls: 'border-t border-slate-300 dark:border-slate-700', text: '' };
    }
    return {
      type: 'text',
      cls: `${sz(item.size, 'lg')} ${wt(item.weight, 'normal')} ${alignTxt(item.align, 'left')} ${item.italic ? 'italic' : ''} ${cl(item.color)} w-full truncate`,
      text: item.text || '',
    };
  }

  function lineClass(cfg) {
    const lc = String(cfg.line_color || 'default');
    const lt = String(cfg.line_thickness || 'thin');
    const thickness = lt === 'thick' ? 'border-t-4' : lt === 'medium' ? 'border-t-2' : 'border-t';
    const color = lc === 'success' ? 'border-emerald-500'
      : lc === 'warn' ? 'border-amber-500'
      : lc === 'error' ? 'border-rose-500'
      : lc === 'muted' ? 'border-slate-300 dark:border-slate-700'
      : 'border-slate-400 dark:border-slate-500';
    return `${thickness} ${color}`;
  }

  /**
   * View model for one tile.
   *   widget      {id, kind, title, config}
   *   devices     device rows ({id, state, custom_name, tapo_alias, device_id, temperature, humidity, battery, energy_w})
   *   httpValue   {value, cached_at, error} from /api/widgets/{id}/value (http widgets)
   *   groupState  {on, total, any_on, all_on} (group widgets; missing → placeholder)
   *   group       {name, config: {render_as, overlay_icon}} or null
   */
  function view(widget, devices, httpValue, groupState, group) {
    const w = widget && typeof widget === 'object' ? widget : {};
    const cfg = w.config && typeof w.config === 'object' ? w.config : {};
    const v = {
      kind: w.kind,
      title: w.title || '',
      showTitle: cfg.show_title !== false && !!w.title,
      titleCls: `${sz(cfg.title_size, 'sm')} ${wt(cfg.title_weight, 'bold')} ${alignTxt(cfg.title_align, 'left')} ${cl(cfg.title_color, 'default') || 'text-slate-700 dark:text-slate-200'}`,
      hTxt: alignTxt(cfg.align, 'center'),
      hItems: alignItems(cfg.align, 'center'),
      vAlign: valign(cfg.vertical_align, 'top'),
      mainSize: sz(cfg.value_size, '3xl'),
      mainWeight: wt(cfg.value_weight, 'bold'),
      mainColor: cl(cfg.value_color, 'default'),
      mainCls: '',
      iconPx: iconPx(cfg.value_size),
      stateDisplay: String(cfg.state_display || 'icon'),
      showMeta: cfg.show_meta !== false,
      dev: null,       // device + sensor: {on, name, meta}
      sensor: null,    // sensor: {value|null, unit, meta}
      grp: null,       // group: see groupView
      http: null,      // http: see httpView
      items: null,     // label with rich items: [{type, cls, text}]
      labelText: '',   // plain label
      labelStyle: '',
      lineCls: '',
    };
    v.mainCls = `${v.mainSize} ${v.mainWeight} ${v.mainColor}`;

    if (w.kind === 'device' || w.kind === 'sensor') {
      const d = findDevice(devices, cfg.device_id);
      if (d) {
        v.dev = deviceView(d);
        if (w.kind === 'sensor') v.sensor = sensorView(d, cfg);
        if (w.kind === 'sensor' && v.dev.offline) v.sensor.meta = v.dev.meta;
      }
    } else if (w.kind === 'group') {
      if (groupState) v.grp = groupView(w, cfg, groupState, group);
      if (v.grp && v.title === v.grp.label) v.showTitle = false;  // the name is part of the tile
    } else if (w.kind === 'http') {
      v.http = httpView(w, cfg, httpValue);
      if (v.http.nameShown) v.showTitle = false;
    } else if (w.kind === 'label') {
      if (Array.isArray(cfg.items) && cfg.items.length) {
        v.items = cfg.items.map(labelItemView);
      } else {
        v.labelText = String(cfg.text || w.title || '');
        v.labelStyle = cfg.fontSize ? `font-size:${Number(cfg.fontSize)}px;line-height:1.2` : '';
      }
    } else if (w.kind === 'line') {
      v.lineCls = lineClass(cfg);
    }
    return v;
  }

  // ------------------------------------------------------------------ HTTP value loader
  const MIN_PERIOD_S = 5;   // the server never refreshes faster (widget_cache._refresh_secs)
  const MAX_PERIOD_S = 30;  // the old fixed client poll: slow widgets are still re-read this often

  /**
   * Keeps `store[id]` filled with the cached value of every HTTP widget getWidgets() returns.
   *
   *   store       a reactive object: pass the page component's own map from init(),
   *               e.g. `this.httpData` (do not reassign that property afterwards).
   *   getWidgets  () => widget rows ({id, kind, config}); re-read on every tick, so a page
   *               reload or a filter change is picked up automatically. Non-http rows are ignored.
   *
   * Each widget is re-read every clamp(config.refresh_seconds || 60, 5, 30) s; the server
   * itself refreshes the source per refresh_seconds (scheduler + TTL on this endpoint).
   * Polling pauses while the tab is hidden and catches up when it becomes visible.
   * A failed read keeps the last value (as before).
   *
   * Returns { start(), stop(), sync(), pull(id, force), pullAll() }:
   *   start()          first read of everything, then the 1 s scheduler
   *   stop()           stop timers and listeners (call from the component's destroy())
   *   sync()           read widgets that are new since the last tick right away (after a reload)
   *   pull(id, force)  read one widget now; force=true makes the server re-fetch the source
   *   pullAll()        read every widget now
   */
  function createHttpLoader(store, getWidgets) {
    const due = new Map();     // widget id → time (ms) of its next read
    const inflight = new Set();
    const forceQueued = new Set();
    let timer = null;

    function period(w) {
      const n = Number(w.config && w.config.refresh_seconds);
      const secs = Number.isFinite(n) && n > 0 ? n : 60;
      return Math.min(MAX_PERIOD_S, Math.max(MIN_PERIOD_S, secs)) * 1000;
    }

    function list() {
      let rows;
      try { rows = getWidgets(); } catch { rows = null; }
      return (Array.isArray(rows) ? rows : []).filter(w => w && w.id && w.kind === 'http');
    }

    async function pull(id, force = false) {
      if (!id) return;
      if (inflight.has(id)) {
        if (force) forceQueued.add(id);
        return;
      }
      inflight.add(id);
      try {
        const r = await api.get(`/api/widgets/${id}/value${force ? '?force=1' : ''}`);
        if (r.ok && r.data && typeof r.data === 'object') store[id] = r.data;
      } finally {
        inflight.delete(id);
        if (forceQueued.delete(id)) pull(id, true);
      }
    }

    function tick() {
      if (document.hidden) return;
      const now = Date.now();
      for (const w of list()) {
        if (now >= (due.get(w.id) ?? 0)) {
          due.set(w.id, now + period(w));
          pull(w.id);
        }
      }
    }

    function onVisibility() { if (!document.hidden) tick(); }

    return {
      start() {
        if (timer) return;
        tick();
        timer = setInterval(tick, 1000);
        document.addEventListener('visibilitychange', onVisibility);
      },
      stop() {
        if (timer) clearInterval(timer);
        timer = null;
        document.removeEventListener('visibilitychange', onVisibility);
      },
      sync() { tick(); },
      pull(id, force = false) { return pull(id, force); },
      pullAll() { due.clear(); tick(); },
    };
  }

  window.WidgetTile = {
    SIZE, ALIGN_TXT, ALIGN_ITEMS, VALIGN, WEIGHT, COLOR, ICON_PX,
    sz, alignTxt, alignItems, valign, wt, cl, iconPx,
    findDevice, deviceMetaParts, httpMain, httpErrorText,
    view, createHttpLoader,
  };
})();
