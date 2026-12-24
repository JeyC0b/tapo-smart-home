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
  // What decides where an HTTP value comes from (widget_cache.SOURCE_KEYS).
  const SOURCE_KEYS = ['url', 'method', 'post_body', 'post_content_type', 'json_path'];
  const sourceOf = cfg => JSON.stringify(SOURCE_KEYS.map(k => (cfg && cfg[k]) || null));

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
      test: null,          // result of "Try the source": {value, error, cached_at}
      testing: false,

      init() {
        Object.assign(this.httpData, this.data.httpValues || {});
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
        this.test = null;
        this.editing = true;
      },
      startEdit(w) {
        const draft = JSON.parse(JSON.stringify(w));
        if (!draft.config || typeof draft.config !== 'object' || Array.isArray(draft.config)) draft.config = {};
        // Fill in defaults (everything already set is kept).
        const def = defaultConfig(w.kind);
        if (w.kind === 'label' && !Array.isArray(draft.config.items)) {
          // A label of the older format: take its text over instead of the sample.
          def.items = [{ type: 'text', text: String(draft.config.text || w.title || ''), size: '2xl', weight: 'bold', align: 'center', color: 'default' }];
        }
        this.test = null;
        for (const k in def) if (!(k in draft.config)) draft.config[k] = def[k];
        this.draft = draft;
        this.editing = true;
      },
      cancelEdit() {
        this.editing = false;
        this.draft = blank();
        this.test = null;
      },

      // ---- HTTP source
      get draftValue() { return this.test || (this.draft.id ? this.httpData[this.draft.id] : null); },
      async trySource() {
        if (this.testing) return;
        this.testing = true;
        const draft = this.draft;
        try {
          const r = await api.post('/api/widgets/test', { config: draft.config });
          if (this.draft !== draft) return;  // another widget is being edited by now
          if (!r.ok) { toast.error(r.error); return; }
          this.test = { value: r.data.value, error: r.data.error, cached_at: null };
        } finally {
          this.testing = false;
        }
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
        this.test = null;
        this.draft = draft;
        this.editing = true;
      },

      // Chart widget series.
      get httpWidgets() { return this.data.widgets.filter(w => w.kind === 'http'); },
      sourceLabel(w) {
        const name = w.title || `#${w.id}`;
        return w.enabled && w.config.record_history !== false ? name : `${name} — ${t('widgets.not_recording')}`;
      },
      /** Charts that draw the values of an HTTP widget. */
      chartsOf(w) {
        return this.data.widgets.filter(c => c.kind === 'chart'
          && ((c.config && c.config.series) || []).some(s => s.source === 'widget' && Number(s.widget_id) === w.id));
      },
      chartDevicesFor(s) { return offered(this.data.devices, s.device_id).filter(d => this.metricsOf(d).length); },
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
          if (d.kind === 'label') { delete body.config.text; delete body.config.fontSize; }  // older format, now in the items
          const old = isNew ? null : this.data.widgets.find(w => w.id === d.id);
          if (d.kind === 'http' && old && sourceOf(old.config) !== sourceOf(d.config) && this.chartsOf(old).length) {
            // One chart line made of two different sources makes no sense.
            body.reset_history = confirm(t('widgets.source_changed_confirm'));
          }
          const r = isNew
            ? await api.post('/api/widgets', body)
            : await api.patch(`/api/widgets/${d.id}`, body);
          if (!r.ok) { toast.error(r.error); return; }
          const id = isNew ? r.data && r.data.id : d.id;
          const refetch = d.kind === 'http' && d.enabled && id;
          this.cancelEdit();
          if (refetch) delete this.httpData[id];
          await this.refresh();
          // The source may have changed: have the server read it now.
          if (refetch && loader) loader.pull(id, true);
        } finally {
          this.saving = false;
        }
      },

      async del(w) {
        let msg = t('widgets.delete_confirm', { name: w.title || widgetKindLabel(w.kind) });
        if (w.kind === 'http') {
          const charts = this.chartsOf(w).map(c => c.title || `#${c.id}`);
          msg += `\n\n${t('widgets.delete_history')}`;
          if (charts.length) msg += ` ${t('widgets.delete_charts', { names: charts.join(', ') })}`;
        }
        if (!confirm(msg)) return;
        const r = await api.del(`/api/widgets/${w.id}`);
        if (!r.ok) { toast.error(r.error); return; }
        await this.refresh();
      },

      async toggleHome(w) {
        const r = await api.patch(`/api/widgets/${w.id}`, { on_home: w.on_home ? 0 : 1 });
        if (!r.ok) { toast.error(r.error); return; }
        await this.refresh();
      },

      groupStateOf(cfg) { return this.data.groupStates[Number(cfg && cfg.group_id)]; },
      groupOf(cfg) { return this.data.groups.find(g => g.id === Number(cfg && cfg.group_id)) || null; },

      deviceLabel(d) {
        return `${d.room ? `[${d.room}] ` : ''}${nameOf(d)} (${kindLabel(d.kind)})`;
      },
      groupLabel(g) {
        return `${g.room ? `[${g.room}] ` : ''}${g.name}`;
      },
    };
  });
});
