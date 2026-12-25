/*
 * Chart widget: a small dependency-free SVG line chart over recorded history.
 *
 * Markup: partials/chart.html (macro chart_body) → x-data="chartWidget(() => widget, preview)".
 * A saved widget reads GET /api/widgets/:id/history; the editor preview (preview = true)
 * posts the unsaved series to POST /api/history/query. Per series the server returns
 * `points` = [time_ms, avg, min, max] per time bucket and `last` = [time_ms, value] (the
 * newest raw value, when the window ends now). Gaps much longer than a bucket break the
 * line instead of bridging hours without data with a straight segment.
 */
(() => {
  'use strict';

  const RANGES = ['6h', '24h', '48h', '7d', '30d', '365d'];
  const HOUR = 3600e3;
  const DAY = 24 * HOUR;
  const SPAN = { '6h': 6 * HOUR, '24h': DAY, '48h': 2 * DAY, '7d': 7 * DAY, '30d': 30 * DAY, '365d': 365 * DAY };
  const PALETTE = ['#3b82f6', '#f97316', '#10b981', '#ef4444', '#8b5cf6', '#eab308'];
  const METRIC_KEYS = {
    temperature: 'chart.metric_temperature',
    humidity: 'chart.metric_humidity',
    energy_w: 'chart.metric_energy_w',
    state: 'chart.metric_state',
  };
  const MAX_SERIES = 6;
  const REFRESH_MS = 5 * 60e3;
  const COLOR_RE = /^#[0-9a-f]{6}$/i;

  const idOf = v => { const n = Math.trunc(Number(v)); return Number.isFinite(n) ? n : 0; };

  /** The series the server will chart, in order (mirrors history.sanitize_series). */
  function validSeries(list) {
    const out = [];
    for (const s of Array.isArray(list) ? list : []) {
      if (!s || typeof s !== 'object') continue;
      const ok = s.source === 'widget' ? idOf(s.widget_id) : s.source === 'device' ? idOf(s.device_id) : 0;
      if (!ok) continue;
      out.push(s);
      if (out.length >= MAX_SERIES) break;
    }
    return out;
  }
  /** Same key the server reports for a series (widget:16, device:26:temperature). */
  function keyOf(s) {
    if (s.source === 'widget') return `widget:${idOf(s.widget_id)}`;
    return `device:${idOf(s.device_id)}:${METRIC_KEYS[s.metric] ? s.metric : 'temperature'}`;
  }

  // ------------------------------------------------------------------ formatting
  const locale = () => (APP.lang === 'cs' ? 'cs-CZ' : 'en-GB');
  const formatters = new Map();
  function fmt(opts, tm) {
    const key = locale() + JSON.stringify(opts);
    let f = formatters.get(key);
    if (!f) { f = new Intl.DateTimeFormat(locale(), opts); formatters.set(key, f); }
    return f.format(new Date(tm));
  }
  const HM = { hour: '2-digit', minute: '2-digit' };
  const DM = { day: 'numeric', month: 'numeric' };
  const DMHM = { day: 'numeric', month: 'numeric', hour: '2-digit', minute: '2-digit' };
  const sameDay = (a, b) => new Date(a).toDateString() === new Date(b).toDateString();
  const f1 = n => (Math.round(n * 10) / 10).toString();

  // ------------------------------------------------------------------ scales
  /** A round step that fits about `count` times into `span`, and the decimals that write its multiples exactly. */
  function niceStep(span, count) {
    const raw = span / Math.max(1, count);
    const exp = Math.floor(Math.log10(raw));
    const n = raw / 10 ** exp;
    // 2.5 takes one decimal more than its power of ten, 10 one less.
    const [size, more] = n <= 1 ? [1, 0] : n <= 2 ? [2, 0] : n <= 2.5 ? [2.5, 1] : n <= 5 ? [5, 0] : [10, -1];
    return { step: size * 10 ** exp, decimals: Math.max(0, more - exp) };
  }

  /** A "nice" axis covering [lo, hi] in about `count` steps. */
  function yAxis(lo, hi, count) {
    if (!isFinite(lo) || !isFinite(hi)) { lo = 0; hi = 1; }
    if (hi - lo < 1e-9) { const pad = Math.max(Math.abs(lo) * 0.05, 0.5); lo -= pad; hi += pad; }
    const { step, decimals } = niceStep(hi - lo, count);
    const start = Math.floor(lo / step + 1e-9) * step;
    const end = Math.ceil(hi / step - 1e-9) * step;
    const ticks = [];
    for (let v = start; v <= end + step / 2; v += step) ticks.push(Math.abs(v) < step / 1e6 ? 0 : v);
    return { lo: start, hi: end, ticks, decimals };
  }

  /**
   * Time ticks in local time: hours for short ranges, days / weeks / months for longer ones.
   * `n` numbers the ticks on their natural grid (midnight, the 1st, January = 0), so thinning
   * the labels to every k-th tick keeps the dates and round hours.
   */
  function xTicks(from, to) {
    const span = to - from;
    const ticks = [];
    const d = new Date(from);
    if (span <= 2 * DAY + 1) {
      const step = span <= 6 * HOUR + 1 ? 1 : span <= DAY + 1 ? 3 : 6;
      d.setMinutes(0, 0, 0);
      while (d.getTime() < from || d.getHours() % step) d.setHours(d.getHours() + 1);
      for (; d.getTime() <= to; d.setHours(d.getHours() + step)) {
        const tm = d.getTime();
        const midnight = d.getHours() === 0;
        ticks.push({ t: tm, n: d.getHours() / step, label: midnight ? fmt(DM, tm) : fmt(HM, tm), major: midnight });
      }
    } else if (span <= 31 * DAY + 1) {
      const weekly = span > 8 * DAY;
      d.setHours(0, 0, 0, 0);
      while (d.getTime() < from || (weekly && d.getDay() !== 1)) d.setDate(d.getDate() + 1);
      for (; d.getTime() <= to; d.setDate(d.getDate() + (weekly ? 7 : 1))) {
        const tm = d.getTime();
        ticks.push({ t: tm, n: weekly ? ticks.length : d.getDate() - 1, label: fmt(weekly ? DM : { weekday: 'short', day: 'numeric' }, tm), major: true });
      }
    } else {
      d.setHours(0, 0, 0, 0);
      d.setDate(1);
      while (d.getTime() < from) d.setMonth(d.getMonth() + 1);
      for (; d.getTime() <= to; d.setMonth(d.getMonth() + 1)) {
        const tm = d.getTime();
        ticks.push({ t: tm, n: d.getMonth(), label: fmt(d.getMonth() === 0 ? { month: 'short', year: 'numeric' } : { month: 'short' }, tm), major: true });
      }
    }
    return ticks;
  }

  /** Night intervals (local hours nf → nt, possibly across midnight) clipped to [from, to]. */
  function nights(from, to, nf, nt) {
    if (nf === nt) return [];
    const out = [];
    const d = new Date(from);
    d.setHours(0, 0, 0, 0);
    d.setDate(d.getDate() - 1);
    while (d.getTime() < to) {
      const s = new Date(d);
      s.setHours(nf, 0, 0, 0);
      const e = new Date(d);
      if (nt <= nf) e.setDate(e.getDate() + 1);
      e.setHours(nt, 0, 0, 0);
      if (e.getTime() > from && s.getTime() < to) out.push([Math.max(from, s.getTime()), Math.min(to, e.getTime())]);
      d.setDate(d.getDate() + 1);
    }
    return out;
  }

  /** Contiguous runs of points: a gap longer than maxGap starts a new run. */
  function runs(points, maxGap) {
    const out = [];
    let cur = [];
    for (const p of points) {
      if (cur.length && p[0] - cur[cur.length - 1][0] > maxGap) { out.push(cur); cur = []; }
      cur.push(p);
    }
    if (cur.length) out.push(cur);
    return out;
  }

  /** Largest gap still drawn as a line: 3 buckets, or 3× the usual spacing of sparse series. */
  function maxGapOf(points, bucketMs) {
    const deltas = [];
    for (let i = 1; i < points.length; i++) deltas.push(points[i][0] - points[i - 1][0]);
    deltas.sort((a, b) => a - b);
    const median = deltas.length ? deltas[Math.floor(deltas.length / 2)] : bucketMs;
    return Math.max(bucketMs * 3, median * 3);
  }

  /** Index of the point nearest to time tm (points are sorted by time). */
  function nearest(points, tm) {
    let lo = 0;
    let hi = points.length - 1;
    if (hi < 0) return -1;
    while (hi - lo > 1) {
      const mid = (lo + hi) >> 1;
      if (points[mid][0] < tm) lo = mid; else hi = mid;
    }
    return Math.abs(points[lo][0] - tm) <= Math.abs(points[hi][0] - tm) ? lo : hi;
  }

  document.addEventListener('alpine:init', () => {
    Alpine.data('chartWidget', (getWidget, preview = false) => {
      let ro = null;
      let timer = null;
      let debounce = null;
      let onVisible = null;
      let seq = 0;

      return {
        RANGES,
        range: '24h',
        endMs: null,      // null = the window ends now
        data: null,       // frozen server response: deliberately not deeply reactive
        loading: false,
        error: null,
        width: 0,
        height: 0,
        hover: null,

        get w() { return getWidget() || {}; },
        get cfg() { const c = this.w.config; return c && typeof c === 'object' ? c : {}; },
        get specs() { return validSeries(this.cfg.series); },
        get hasSeries() { return this.specs.length > 0; },
        get hasWidgetSource() { return this.specs.some(s => s.source === 'widget'); },
        get atNow() { return this.endMs === null; },
        get series() { return this.data ? this.data.series : []; },
        get isEmpty() { return !this.series.some(s => s.points.length); },
        get showStats() { return this.cfg.show_stats !== false; },
        /** What, when changed, needs new data: the series sources and the default period. */
        get dataKey() { return `${this.specs.map(keyOf).join(',')}|${this.cfg.range || ''}`; },
        get periodLabel() {
          if (!this.data || this.atNow) return '';
          const opts = SPAN[this.range] > 2 * DAY ? DM : DMHM;
          return `${fmt(opts, this.data.from)} – ${fmt(opts, this.data.to)}`;
        },
        get ariaLabel() {
          const parts = this.stats.map(st => `${st.label} ${st.lastText}`.trim());
          return [this.w.title, ...parts].filter(Boolean).join(', ');
        },

        init() {
          this.range = RANGES.includes(this.cfg.range) ? this.cfg.range : '24h';
          this.$nextTick(() => {
            const el = this.$refs.plot;
            if (!el) return;
            const measure = () => { this.width = Math.floor(el.clientWidth); this.height = Math.floor(el.clientHeight); };
            measure();
            if (window.ResizeObserver) { ro = new ResizeObserver(measure); ro.observe(el); }
          });
          this.load();
          // New sources or another default period (editor preview, a saved edit, a page
          // reload with a changed config): fetch again. Equal reloads change nothing.
          let lastKey = this.dataKey;
          let lastRange = this.cfg.range;
          this.$watch('dataKey', key => {
            if (key === lastKey) return;
            lastKey = key;
            if (this.cfg.range !== lastRange) {
              lastRange = this.cfg.range;
              if (RANGES.includes(lastRange)) { this.range = lastRange; this.endMs = null; }
            }
            clearTimeout(debounce);
            debounce = setTimeout(() => this.load(), preview ? 400 : 0);
          });
          // As often as the picture can change: a yearly chart has one point per day.
          const stale = () => !this.data || Date.now() - this.data.now > Math.max(REFRESH_MS, this.data.bucket * 250) - 1000;
          timer = setInterval(() => { if (this.atNow && !document.hidden && stale()) this.load(true); }, REFRESH_MS);
          onVisible = () => { if (!document.hidden && this.atNow && this.data && stale()) this.load(true); };
          document.addEventListener('visibilitychange', onVisible);
        },
        destroy() {
          if (ro) ro.disconnect();
          clearInterval(timer);
          clearTimeout(debounce);
          document.removeEventListener('visibilitychange', onVisible);
        },

        async load(quiet = false) {
          const my = ++seq;
          const specs = this.specs;
          if (!specs.length) { this.data = null; this.error = null; this.loading = false; return; }
          if (!quiet) this.loading = true;
          let r;
          if (preview || !this.w.id) {
            r = await api.post('/api/history/query', { series: specs, range: this.range, end: this.endMs });
          } else {
            const qs = new URLSearchParams({ range: this.range });
            if (this.endMs !== null) qs.set('end', String(this.endMs));
            r = await api.get(`/api/widgets/${this.w.id}/history?${qs}`);
          }
          if (my !== seq) return;  // a newer request is on its way
          this.loading = false;
          if (!r.ok) { if (!quiet || !this.data) this.error = r.error || t('common.error'); return; }
          this.error = null;
          this.hover = null;
          this.data = Object.freeze(r.data);
          if (this.endMs !== null && r.data.to >= r.data.now) this.endMs = null;
        },
        setRange(k) {
          if (!RANGES.includes(k)) return;
          this.range = k;
          this.load();
        },
        prev() {
          const end = this.endMs ?? (this.data ? this.data.to : Date.now());
          this.endMs = end - SPAN[this.range];
          this.load();
        },
        next() {
          if (this.atNow) return;
          const end = this.endMs + SPAN[this.range];
          this.endMs = this.data && end >= this.data.now ? null : end;
          this.load();
        },
        toNow() {
          this.endMs = null;
          this.load();
        },

        // ------------------------------------------------------------ labels
        /** The live config of series i, while it still describes the loaded data. */
        specFor(i) {
          const c = this.specs[i];
          const s = this.series[i];
          if (!c || !s) return null;
          return s.key == null || s.key === keyOf(c) ? c : null;
        },
        /** Nothing new is being recorded for any series of this chart: the page says why it stays empty. */
        get notRecording() { return this.series.length > 0 && this.series.every(s => s.missing || s.recording === false); },
        get allMissing() { return this.series.length > 0 && this.series.every(s => s.missing); },
        colorOf(i) {
          const c = this.specFor(i);
          if (c && COLOR_RE.test(c.color || '')) return c.color;
          const s = this.series[i];
          return (s && s.color) || PALETTE[i % PALETTE.length];
        },
        labelOf(i) {
          const c = this.specFor(i);
          const s = this.series[i] || {};
          const label = String((c ? c.label : s.label) || '').trim();
          if (label) return label;
          if (s.missing) return t('chart.missing_series');
          return s.metric ? `${s.name} · ${t(METRIC_KEYS[s.metric] || s.metric)}` : s.name;
        },
        fmtValue(v, s) {
          if (v == null) return '—';
          return fmtNum(v, s.decimals ?? 1) + (s.unit ? ` ${s.unit}` : '');
        },
        fmtWhen(tm) {
          if (this.data && this.data.bucket >= 86400) return fmt(DM, tm);  // a whole day: no invented time
          return this.data && SPAN[this.range] <= 2 * DAY && sameDay(tm, this.data.to) ? fmt(HM, tm) : fmt(DMHM, tm);
        },

        /** Per series: the current value (window ending now), and min / max with their times. */
        get stats() {
          return this.series.map((s, i) => {
            let min = null;
            let max = null;
            for (const p of s.points) {
              if (!min || p[2] < min[1]) min = [p[0], p[2]];
              if (!max || p[3] > max[1]) max = [p[0], p[3]];
            }
            let lastText = '';
            // The newest value is the current one only while new ones keep coming.
            const usual = maxGapOf(s.points, 0);  // three times the usual spacing of its points
            const old = !!s.last && this.data.now - s.last[0] > Math.max(HOUR / 2, Math.min(3 * HOUR, usual));
            if (this.atNow && s.last) {
              lastText = s.metric === 'state' ? (s.last[1] >= 50 ? t('common.on') : t('common.off')) : this.fmtValue(s.last[1], s);
              if (old) lastText = t('chart.last_from', { value: lastText, ts: fmtWhen(s.last[0]) });
            }
            const minMax = s.metric !== 'state';
            return {
              color: this.colorOf(i),
              label: this.labelOf(i),
              lastText,
              old,
              lastTitle: this.atNow && s.last ? `${t('chart.now_value')} · ${fmtDateTime(s.last[0])}` : '',
              minText: minMax && min ? `↓ ${this.fmtValue(min[1], s)} ${this.fmtWhen(min[0])}` : '',
              maxText: minMax && max ? `↑ ${this.fmtValue(max[1], s)} ${this.fmtWhen(max[0])}` : '',
            };
          });
        },

        // ------------------------------------------------------------ drawing
        /** Scales and everything else needed to draw; null when there is nothing to draw. */
        get layout() {
          const W = this.width;
          const H = this.height;
          if (!this.data || this.isEmpty || W < 60 || H < 40) return null;
          const { from, to } = this.data;
          const bucketMs = this.data.bucket * 1000;
          const showBand = this.cfg.show_band !== false && this.data.bucket >= 1800;
          // Every unit has a scale of its own; the first two are labelled, a third one shows its values
          // in the legend and the tooltip.
          const units = [];
          const items = this.series.map((s, i) => {
            if (s.points.length && !units.includes(s.unit)) units.push(s.unit);
            return { s, i, color: this.colorOf(i), maxGap: maxGapOf(s.points, bucketMs) };
          });
          for (const it of items) it.axis = Math.max(0, units.indexOf(it.s.unit));
          // The limits from the settings belong to the unit of the first series, whether it has data here or not.
          const first = this.series.find(s => !s.missing);
          const limited = first ? units.indexOf(first.unit) : -1;
          const yMin = typeof this.cfg.y_min === 'number' ? this.cfg.y_min : null;
          const yMax = typeof this.cfg.y_max === 'number' ? this.cfg.y_max : null;
          const tickCount = Math.max(2, Math.min(6, Math.floor((H - 24) / 28)));
          const axes = Array.from({ length: Math.max(1, units.length) }, (_, a) => {
            let lo = Infinity;
            let hi = -Infinity;
            for (const it of items) {
              if (it.axis !== a) continue;
              for (const p of it.s.points) {
                lo = Math.min(lo, showBand ? p[2] : p[1]);
                hi = Math.max(hi, showBand ? p[3] : p[1]);
              }
            }
            if (a === limited && yMin !== null) lo = Math.min(lo, yMin);
            if (a === limited && yMax !== null) hi = Math.max(hi, yMax);
            const ax = yAxis(lo, hi, tickCount);
            if (a === limited && yMin !== null && yMin < ax.hi) ax.lo = yMin;
            if (a === limited && yMax !== null && yMax > ax.lo) ax.hi = yMax;
            ax.ticks = ax.ticks.filter(v => v >= ax.lo - 1e-9 && v <= ax.hi + 1e-9);
            ax.labels = ax.ticks.map(v => fmtNum(v, ax.decimals));
            // With two units, the top label of each axis names its unit (°C on one side, % on the other).
            if (units.length > 1 && units[a] && ax.labels.length) ax.labels[ax.labels.length - 1] += ` ${units[a]}`;
            ax.width = Math.max(...ax.labels.map(l => l.length), 1) * 6 + 8;
            return ax;
          });
          const padL = Math.round(axes[0].width);
          const padR = axes[1] ? Math.round(axes[1].width) : 6;
          const padT = 6;
          const padB = 16;
          const pw = Math.max(10, W - padL - padR);
          const ph = Math.max(10, H - padT - padB);
          const sx = tm => padL + ((tm - from) / (to - from)) * pw;
          const sy = (v, a = 0) => padT + (1 - (v - axes[a].lo) / ((axes[a].hi - axes[a].lo) || 1)) * ph;
          return { W, H, from, to, bucketMs, padL, padT, pw, ph, sx, sy, axes, items, showBand };
        },

        get svg() {
          const L = this.layout;
          if (!L) return '';
          const { W, H, padL, padT, pw, ph, sx, sy, axes, items, showBand, from, to } = L;
          const parts = [];
          // Night shading (up to a week: longer ranges would only show stripes).
          if (this.cfg.show_night !== false && to - from <= 7 * DAY + 1) {
            const nf = Number.isInteger(this.cfg.night_from) ? this.cfg.night_from : 22;
            const nt = Number.isInteger(this.cfg.night_to) ? this.cfg.night_to : 6;
            for (const [a, b] of nights(from, to, nf, nt)) {
              parts.push(`<rect x="${f1(sx(a))}" y="${padT}" width="${f1(Math.max(0, sx(b) - sx(a)))}" height="${f1(ph)}" class="fill-slate-500/10 dark:fill-slate-400/10"/>`);
            }
          }
          // Horizontal grid and y labels.
          axes.slice(0, 2).forEach((ax, a) => {
            ax.ticks.forEach((v, k) => {
              const y = f1(sy(v, a));
              if (a === 0) parts.push(`<line x1="${padL}" x2="${f1(padL + pw)}" y1="${y}" y2="${y}" class="stroke-slate-400/20" stroke-width="1"/>`);
              const x = a === 0 ? padL - 4 : f1(padL + pw + 4);
              parts.push(`<text x="${x}" y="${y}" dy="0.32em" text-anchor="${a === 0 ? 'end' : 'start'}" class="fill-slate-400" font-size="10">${esc(ax.labels[k])}</text>`);
            });
          });
          // Time axis.
          const ticks = xTicks(from, to);
          const every = Math.max(1, Math.ceil(ticks.length / Math.max(1, Math.floor(pw / 52))));
          ticks.forEach(tk => {
            const x = sx(tk.t);
            if (tk.major) parts.push(`<line x1="${f1(x)}" x2="${f1(x)}" y1="${padT}" y2="${f1(padT + ph)}" class="stroke-slate-400/15" stroke-width="1"/>`);
            if (tk.n % every === 0 && x > padL + 12 && x < padL + pw - 12) {
              parts.push(`<text x="${f1(x)}" y="${H - 3}" text-anchor="middle" class="fill-slate-400" font-size="10">${esc(tk.label)}</text>`);
            }
          });
          // Series: min–max band or a soft area, then the line.
          for (const it of items) {
            const { s, color, maxGap, axis } = it;
            if (!s.points.length) continue;
            const segs = runs(s.points, maxGap);
            const xy = (p, v) => `${f1(sx(p[0]))} ${f1(sy(v, axis))}`;
            if (showBand) {
              const band = segs.filter(r => r.length > 1).map(r =>
                `M${r.map(p => xy(p, p[3])).join('L')}L${r.slice().reverse().map(p => xy(p, p[2])).join('L')}Z`).join('');
              if (band) parts.push(`<path d="${band}" fill="${color}" fill-opacity="0.15" stroke="none"/>`);
            } else if (items.length === 1) {
              const base = f1(padT + ph);
              const area = segs.filter(r => r.length > 1).map(r =>
                `M${f1(sx(r[0][0]))} ${base}L${r.map(p => xy(p, p[1])).join('L')}L${f1(sx(r[r.length - 1][0]))} ${base}Z`).join('');
              if (area) parts.push(`<path d="${area}" fill="${color}" fill-opacity="0.08" stroke="none"/>`);
            }
            const line = segs.map(r => {
              const pts = r.map(p => xy(p, p[1]));
              return r.length === 1 ? `M${pts[0]}l0.01 0` : `M${pts.join('L')}`;
            }).join('');
            parts.push(`<path d="${line}" fill="none" stroke="${color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`);
          }
          return `<svg width="${W}" height="${H}" viewBox="0 0 ${W} ${H}" xmlns="http://www.w3.org/2000/svg" class="block select-none" aria-hidden="true">${parts.join('')}</svg>`;
        },

        // ------------------------------------------------------------ hover
        onMove(e) {
          const L = this.layout;
          if (!L) return;
          const rect = this.$refs.plot.getBoundingClientRect();
          const x = e.clientX - rect.left;
          if (x < L.padL - 4 || x > L.padL + L.pw + 4) { this.hover = null; return; }
          const tm = L.from + ((x - L.padL) / L.pw) * (L.to - L.from);
          // Snap to the nearest bucket of any series (all series share the bucket grid).
          let anchor = null;
          for (const it of L.items) {
            const k = nearest(it.s.points, tm);
            if (k < 0) continue;
            const p0 = it.s.points[k][0];
            if (Math.abs(p0 - tm) > it.maxGap / 2) continue;
            if (anchor === null || Math.abs(p0 - tm) < Math.abs(anchor - tm)) anchor = p0;
          }
          if (anchor === null) { this.hover = null; return; }
          const rows = [];
          const dots = [];
          for (const it of L.items) {
            const k = nearest(it.s.points, anchor);
            if (k < 0) continue;
            const p = it.s.points[k];
            if (Math.abs(p[0] - anchor) > it.maxGap / 2) continue;  // its line has a gap here
            const d = it.s.decimals ?? 1;
            rows.push({
              color: it.color,
              label: this.labelOf(it.i),
              value: this.fmtValue(p[1], it.s),
              range: this.data.bucket >= 1800 && p[2] !== p[3] ? `${fmtNum(p[2], d)} – ${fmtNum(p[3], d)}` : '',
            });
            dots.push(`<circle cx="${f1(L.sx(p[0]))}" cy="${f1(L.sy(p[1], it.axis))}" r="3.5" fill="${it.color}" class="stroke-white dark:stroke-slate-900" stroke-width="1.5"/>`);
          }
          const hx = L.sx(anchor);
          const when = this.data.bucket >= 86400
            ? fmt({ weekday: 'short', day: 'numeric', month: 'numeric', year: 'numeric' }, anchor)
            : fmt({ weekday: 'short', day: 'numeric', month: 'numeric', hour: '2-digit', minute: '2-digit' }, anchor);
          this.hover = {
            x: hx,
            flip: hx > L.padL + L.pw / 2,
            time: when,
            rows,
            svg: `<svg width="${L.W}" height="${L.H}" class="block" aria-hidden="true"><line x1="${f1(hx)}" x2="${f1(hx)}" y1="${L.padT}" y2="${f1(L.padT + L.ph)}" class="stroke-slate-400" stroke-width="1" stroke-dasharray="3 3"/>${dots.join('')}</svg>`,
          };
        },
        get tooltipStyle() {
          if (!this.hover) return '';
          if (this.width < 480) return this.hover.flip ? 'left: 0;' : 'right: 0;';
          return this.hover.flip
            ? `right: ${Math.round(this.width - this.hover.x + 10)}px;`
            : `left: ${Math.round(this.hover.x + 10)}px;`;
        },
      };
    });
  });

  window.TapoChart = { RANGES, SPAN, PALETTE, METRIC_KEYS, MAX_SERIES, validSeries };
})();
