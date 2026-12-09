/* /widgets — widget templates: list with live tiles, create/edit modal with preview. */
document.addEventListener('alpine:init', () => {
  function defaultConfig(kind) {
    const base = {
      show_title: true,
      title_size: 'sm',
      title_align: 'left',
      title_weight: 'bold',
      title_color: 'default',
      align: 'center',
      vertical_align: 'top',
      value_size: '3xl',
      value_weight: 'bold',
      value_color: 'default',
    };
    if (kind === 'device' || kind === 'group') {
      return { ...base, state_display: 'icon', show_meta: true };
    }
    if (kind === 'sensor') {
      return { ...base, primary: 'temperature', show_meta: true, value_size: '4xl' };
    }
    if (kind === 'chart') {
      return {
        show_title: true, title_size: 'sm', title_align: 'left', title_weight: 'bold', title_color: 'default',
        series: [], range: '24h', show_night: true, night_from: 22, night_to: 6,
        show_band: true, show_stats: true, y_min: null, y_max: null,
      };
    }
    if (kind === 'http') {
      return {
        ...base,
        record_history: true,
        method: 'GET',
        refresh_seconds: 60,
        decimals: 1,
        show_refresh_time: false,
        layout: 'inline',
        show_name: false,
        prefix_size: 'md', prefix_weight: 'normal', prefix_color: 'muted',
        suffix_size: 'md', suffix_weight: 'normal', suffix_color: 'muted',
      };
    }
    if (kind === 'label') {
      return {
        ...base,
        items: [
          { type: 'text', text: t('widgets.sample_text'), size: '2xl', weight: 'bold', align: 'center', color: 'default' },
        ],
      };
    }
    if (kind === 'line') {
      return { ...base, line_color: 'default', line_thickness: 'thin' };
    }
    return base;
  }

  const blank = () => ({ id: 0, kind: 'label', title: '', config: defaultConfig('label'), enabled: 1, on_home: 0 });

  // Device kinds with an on/off state worth charting (share of time switched on).
  const SWITCHABLE = ['plug', 'switch', 'bulb', 'strip', 'fan'];
  const ALL_METRICS = ['temperature', 'humidity', 'energy_w', 'state'];

  Alpine.data('widgetsPage', () => {
    let loader = null;

    return {
      data: pageData(),
      httpData: {},
      editing: false,
      draft: blank(),
      saving: false,

      init() {
        // Live values of the HTTP widgets (from the server-side cache).
        loader = WidgetTile.createHttpLoader(
          this.httpData,
          () => this.data.widgets.filter(w => w.kind === 'http' && w.enabled),
        );
        loader.start();
      },
      destroy() {
        if (loader) loader.stop();
      },

      async refresh() {
        const d = await reloadPage();
        if (d) this.data = d;
        if (loader) loader.sync();
      },

      // ---------------------------------------------------------------- editor
      startCreate() {
        this.draft = blank();
        this.editing = true;
      },
      startEdit(w) {
        const draft = JSON.parse(JSON.stringify(w));
        if (!draft.config || typeof draft.config !== 'object' || Array.isArray(draft.config)) draft.config = {};
        // Fill in defaults (everything already set is kept).
        const def = defaultConfig(w.kind);
        for (const k in def) if (!(k in draft.config)) draft.config[k] = def[k];
        this.draft = draft;
        this.editing = true;
      },
      cancelEdit() {
        this.editing = false;
        this.draft = blank();
      },
      changeKind(k) {
        const c = this.draft.config || {};
        this.draft.kind = k;
        this.draft.config = { ...defaultConfig(k), ...{ device_id: c.device_id, url: c.url, group_id: c.group_id } };
      },

      // A new chart pre-filled with one HTTP widget ("chart this value").
      startChartFor(w) {
        const draft = blank();
        draft.kind = 'chart';
        draft.title = w.title || '';
        draft.config = defaultConfig('chart');
        draft.config.series = [{ source: 'widget', widget_id: w.id, label: '', color: TapoChart.PALETTE[0] }];
        this.draft = draft;
        this.editing = true;
      },

      // Chart widget series.
      get httpWidgets() { return this.data.widgets.filter(w => w.kind === 'http'); },
      get chartDevices() { return this.data.devices.filter(d => this.metricsOf(d).length); },
      get seriesFull() { return (this.draft.config.series || []).length >= TapoChart.MAX_SERIES; },
      metricsOf(d) {
        const out = [];
        if (d.temperature != null || d.kind === 'sensor') out.push('temperature');
        if (d.humidity != null) out.push('humidity');
        if (d.energy_w != null) out.push('energy_w');
        if (SWITCHABLE.includes(d.kind)) out.push('state');
        return out;
      },
      metricsFor(deviceId) {
        const d = this.data.devices.find(x => x.id === Number(deviceId));
        const list = d ? this.metricsOf(d) : [];
        return list.length ? list : ALL_METRICS;
      },
      fixMetric(s) {
        const list = this.metricsFor(s.device_id);
        if (!list.includes(s.metric)) s.metric = list[0];
      },
      seriesPlaceholder(s) {
        if (s.source === 'widget') {
          const w = this.data.widgets.find(x => x.id === Number(s.widget_id));
          return w ? (w.title || `#${w.id}`) : '';
        }
        const d = this.data.devices.find(x => x.id === Number(s.device_id));
        return d ? `${nameOf(d)} · ${t('chart.metric_' + s.metric)}` : '';
      },
      addSeries(source) {
        const list = Array.isArray(this.draft.config.series) ? this.draft.config.series : [];
        if (list.length >= TapoChart.MAX_SERIES) return;
        const used = new Set(list.map(s => String(s.color || '').toLowerCase()));
        const color = TapoChart.PALETTE.find(c => !used.has(c)) || TapoChart.PALETTE[list.length % TapoChart.PALETTE.length];
        const s = source === 'device'
          ? { source: 'device', device_id: '', metric: 'temperature', label: '', color }
          : { source: 'widget', widget_id: '', label: '', color };
        this.draft.config.series = [...list, s];
      },
      removeSeries(idx) {
        this.draft.config.series = this.draft.config.series.filter((_, i) => i !== idx);
      },
      moveSeries(idx, dir) {
        const a = [...this.draft.config.series];
        const j = idx + dir;
        if (j < 0 || j >= a.length) return;
        [a[idx], a[j]] = [a[j], a[idx]];
        this.draft.config.series = a;
      },

      // Label widget items.
      addItem(type) {
        const items = Array.isArray(this.draft.config.items) ? this.draft.config.items : [];
        if (type === 'text') {
          this.draft.config.items = [...items, { type: 'text', text: t('widgets.new_text'), size: 'lg', weight: 'normal', align: 'left', color: 'default' }];
        } else {
          this.draft.config.items = [...items, { type, size: 'sm' }];
        }
      },
      removeItem(idx) {
        this.draft.config.items = this.draft.config.items.filter((_, i) => i !== idx);
      },
      moveItem(idx, dir) {
        const a = [...this.draft.config.items];
        const j = idx + dir;
        if (j < 0 || j >= a.length) return;
        [a[idx], a[j]] = [a[j], a[idx]];
        this.draft.config.items = a;
      },

      async save() {
        if (this.saving) return;
        this.saving = true;
        try {
          const d = this.draft;
          const isNew = !d.id;
          const body = {
            kind: d.kind,
            title: d.title || null,
            config: d.config || {},
            enabled: d.enabled ? 1 : 0,
          };
          const r = isNew
            ? await api.post('/api/widgets', body)
            : await api.patch(`/api/widgets/${d.id}`, body);
          if (!r.ok) { toast.error(r.error); return; }
          const id = isNew ? r.data && r.data.id : d.id;
          const refetch = d.kind === 'http' && d.enabled && id;
          this.cancelEdit();
          await this.refresh();
          // The URL / JSON path may have changed: have the server re-read the source now
          // instead of showing the old cached value until its TTL runs out.
          if (refetch && loader) loader.pull(id, true);
          if (loader) loader.pullAll();
        } finally {
          this.saving = false;
        }
      },

      async del(w) {
        if (!confirm(t('widgets.delete_confirm', { name: w.title || w.kind }))) return;
        const r = await api.del(`/api/widgets/${w.id}`);
        if (!r.ok) { toast.error(r.error); return; }
        await this.refresh();
      },

      async toggleHome(w) {
        const r = await api.patch(`/api/widgets/${w.id}`, { on_home: w.on_home ? 0 : 1 });
        if (!r.ok) { toast.error(r.error); return; }
        await this.refresh();
      },

      // Previews here have no live group state (members are not loaded on this page):
      // a known group shows 0/0, the home page renders the real state.
      previewGroupState(cfg) {
        const gid = Number(cfg && cfg.group_id);
        if (!gid) return undefined;
        if (!this.data.groups.some(g => g.id === gid)) return undefined;
        return { on: 0, total: 0, any_on: false, all_on: false };
      },
      previewGroupConfig(cfg) {
        const gid = Number(cfg && cfg.group_id);
        if (!gid) return null;
        const g = this.data.groups.find(x => x.id === gid);
        return (g && g.config) || null;
      },

      deviceLabel(d) {
        return `${d.room ? `[${d.room}] ` : ''}${d.custom_name || d.tapo_alias || d.device_id} (${d.kind})`;
      },
      groupLabel(g) {
        return `${g.room ? `[${g.room}] ` : ''}${g.name}`;
      },
    };
  });
});
