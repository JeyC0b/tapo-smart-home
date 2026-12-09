/*
 * Rules page: the rule editor (N conditions with AND/OR combinators, a
 * multi-step action chain with optional "wait" steps, time window, cooldown,
 * priority), the rule list and the device dependencies.
 */
document.addEventListener('alpine:init', () => {
  const OP_LABEL = { lt: '<', lte: '≤', gt: '>', gte: '≥', eq: '=', neq: '≠' };
  // Values are i18n keys.
  const ACTION_LABEL = {
    on: 'action.on',
    off: 'action.off',
    toggle: 'action.toggle',
    on_for: 'action.on_for',
    off_for: 'action.off_for',
    set_brightness: 'action.set_brightness',
    set_color: 'action.set_color',
    set_temp: 'action.set_temp',
    set_effect: 'action.set_effect',
  };
  // Chain steps may also be a 'wait' (an in-process pause, not persisted across restarts).
  const ACTION_KIND_LABEL = { ...ACTION_LABEL, wait: 'rules.wait' };
  const METRIC_LABEL = {
    temperature: 'metric.temperature',
    humidity: 'metric.humidity',
    state: 'metric.state',
    battery: 'metric.battery',
    energy_w: 'metric.energy_w',
    motion: 'metric.motion',
    http_value: 'metric.http_value',
  };
  // Metrics where the user picks 0/1 instead of typing a number.
  const BOOL_METRICS = new Set(['state', 'motion']);
  const isBoolMetric = m => !!m && BOOL_METRICS.has(m);

  const TARGET_KINDS = ['switch', 'plug', 'bulb', 'fan', 'strip'];
  // Devices that can be the source of a condition: sensors expose
  // temperature/humidity/…, controllable devices at least their on/off state.
  const COND_SOURCE_KINDS = ['sensor', 'motion', 'contact', 'leak', 'switch', 'plug', 'bulb', 'fan', 'strip'];

  /** Metrics that make sense for a device (all of them while none is picked). */
  function metricsForDevice(d) {
    if (!d) return ['temperature', 'humidity', 'state', 'battery', 'energy_w', 'motion'];
    switch (d.kind) {
      case 'sensor': return ['temperature', 'humidity', 'battery'];
      case 'motion': return ['motion', 'battery'];
      case 'contact': return ['state', 'battery'];
      case 'leak': return ['state', 'battery'];
      case 'switch':
      case 'plug':
      case 'fan':
      case 'strip':
      case 'bulb': {
        const out = ['state'];
        if (d.capabilities?.energy) out.push('energy_w');
        return out;
      }
      default: return ['state'];
    }
  }

  // Stable x-for keys for editor rows (conditions/actions can be reordered).
  let seq = 1;
  const blankAction = () => ({
    _k: seq++,
    kind: 'on',
    target_device_id: '',
    duration_minutes: 30,   // on_for / off_for
    wait_minutes: 3,        // wait
    wait_seconds: 0,        // wait (added to wait_minutes)
    av_brightness: 80,
    av_color_hex: '#ff8800',
    av_temp: 4000,
    av_effect: '',
  });
  const blankCond = () => ({
    _k: seq++,
    combinator: 'AND',      // ignored on the first condition
    source_type: 'device',
    device_id: '',
    metric: 'temperature',
    operator: 'lt',
    threshold: 22,
    bool_value: 1,          // for boolean metrics (state/motion)
    http_url: '',
    http_method: 'GET',
    http_json_path: '',
    http_cache_seconds: 60,
  });
  const blank = () => ({
    name: '',
    enabled: true,
    trigger_type: 'sensor',
    conditions: [blankCond()],
    actions: [blankAction()],
    cooldown_minutes: 5,
    priority: 0,
    use_window: false,
    start_time: '20:00',
    end_time: '23:00',
    days: [true, true, true, true, true, true, true],
  });
  const blankDep = () => ({ name: '', source_device_id: '', source_state: 1, target_device_id: '', required_state: 1 });

  const byPosition = (a, b) => a.position - b.position;
  /** DB TIME values come as "HH:MM:SS"; the UI works with "HH:MM". */
  const hm = v => (v ? String(v).slice(0, 5) : v);
  const parseAv = v => {
    if (v == null || v === '') return null;
    if (typeof v === 'string') { try { return JSON.parse(v); } catch { return null; } }
    return v;
  };

  /** Copy a stored action_value ({brightness}|{hsv}|{color_temp}|{effect}) into form fields. */
  function applyActionValue(fa, raw) {
    const av = parseAv(raw);
    if (!av || typeof av !== 'object') return;
    if (av.brightness != null) fa.av_brightness = Number(av.brightness);
    if (av.color_temp != null) fa.av_temp = Number(av.color_temp);
    if (av.effect != null) fa.av_effect = String(av.effect);
    if (Array.isArray(av.hsv) && av.hsv.length === 3) {
      const [h, s, v] = av.hsv;
      try { fa.av_color_hex = hsvToHex(Number(h), Number(s), Number(v)); } catch { /* keep the default */ }
      fa.av_brightness = Number(v);
    }
  }

  /** A stored chain step (app_rule_actions row) → editor row. */
  function stepToForm(s) {
    const fa = blankAction();
    fa.kind = s.kind;
    if (s.kind === 'wait') {
      const total = Math.max(0, Number(s.duration_seconds || 0));
      fa.wait_minutes = Math.floor(total / 60);
      fa.wait_seconds = total % 60;
      return fa;
    }
    fa.target_device_id = s.target_device_id ?? '';
    if (s.kind === 'on_for' || s.kind === 'off_for') {
      const sec = Math.max(0, Number(s.duration_seconds || 0));
      fa.duration_minutes = Math.max(1, Math.round(sec / 60));
    }
    applyActionValue(fa, s.action_value);
    return fa;
  }

  const waitSeconds = a => Math.round(Number(a.wait_minutes || 0) * 60 + Number(a.wait_seconds || 0));

  function actionValuePayloadFor(a) {
    switch (a.kind) {
      case 'set_brightness': return { brightness: Number(a.av_brightness) };
      case 'set_color': {
        const [h, s] = hexToHsv(a.av_color_hex);
        return { hsv: [h, s, Number(a.av_brightness)] };
      }
      case 'set_temp': return { color_temp: Number(a.av_temp) };
      case 'set_effect': return { effect: a.av_effect || null };
      default: return null;
    }
  }

  Alpine.data('rulesPage', () => ({
    data: pageData(),
    f: blank(),
    editingId: null,
    busy: false,
    depForm: blankDep(),
    METRIC_LABEL,
    isBoolMetric,
    hm,

    get targets() { return (this.data.devices || []).filter(d => TARGET_KINDS.includes(d.kind)); },
    get condSources() { return (this.data.devices || []).filter(d => COND_SOURCE_KINDS.includes(d.kind)); },

    async refresh() {
      const d = await reloadPage();
      if (d) this.data = d;
    },

    findDevice(id) {
      const n = Number(id);
      if (!n) return null;
      return (this.data.devices || []).find(d => d.id === n) || null;
    },
    dname(id) {
      if (!id) return '—';
      const d = this.findDevice(id);
      return d ? (d.custom_name || d.tapo_alias || d.device_id) : `#${id}`;
    },
    deviceLabel(d) { return `${nameOf(d)} (${d.kind})`; },
    metricsFor(c) { return metricsForDevice(this.findDevice(c.device_id)); },
    effectList(a) {
      const list = this.findDevice(a.target_device_id)?.capabilities?.light_effect?.list;
      return Array.isArray(list) ? list : [];
    },

    // ---------------------------------------------------------------- editor
    /** Load an existing rule into the editor. Unexpected DB values keep the defaults. */
    startEdit(r) {
      const b = blank();
      const mask = (r.days_mask ?? 127) & 127;
      const days = [0, 1, 2, 3, 4, 5, 6].map(i => (mask & (1 << i)) !== 0);

      const conditions = [...(r.conditions || [])].sort(byPosition).map(c => {
        const fc = blankCond();
        fc.combinator = c.combinator || 'AND';
        fc.operator = c.operator;
        if (c.source_type === 'http') {
          fc.source_type = 'http';
          fc.metric = 'http_value';
          fc.threshold = Number(c.threshold);
          fc.http_url = c.http_url || '';
          fc.http_method = c.http_method || 'GET';
          fc.http_json_path = c.http_json_path || '';
          fc.http_cache_seconds = Number(c.http_cache_seconds) || 60;
          return fc;
        }
        const isBool = isBoolMetric(c.metric);
        fc.device_id = c.device_id ?? '';
        fc.metric = c.metric;
        fc.threshold = isBool ? 0 : Number(c.threshold);
        fc.bool_value = isBool ? (Number(c.threshold) === 1 ? 1 : 0) : 1;
        return fc;
      });

      // Prefer the multi-step chain; fall back to the legacy single action on the rule row.
      const chain = [...(r.actions || [])].sort(byPosition);
      let actions;
      if (chain.length) {
        actions = chain.map(stepToForm);
      } else {
        const legacy = blankAction();
        legacy.kind = r.action;
        legacy.target_device_id = r.target_device_id ?? '';
        if (r.duration_minutes) legacy.duration_minutes = r.duration_minutes;
        applyActionValue(legacy, r.action_value);
        actions = [legacy];
      }

      this.f = {
        ...b,
        name: r.name,
        enabled: !!r.enabled,
        trigger_type: r.trigger_type,
        conditions: conditions.length ? conditions : [blankCond()],
        actions: actions.length ? actions : [blankAction()],
        cooldown_minutes: r.cooldown_minutes ?? 0,
        priority: r.priority ?? 0,
        use_window: !!(r.start_time && r.end_time),
        start_time: hm(r.start_time) || '20:00',
        end_time: hm(r.end_time) || '23:00',
        days,
      };
      this.editingId = r.id;
      if (this.$refs.editor) this.$refs.editor.open = true;
      window.scrollTo({ top: 0, behavior: 'smooth' });
    },

    cancelEdit() {
      this.editingId = null;
      this.f = blank();
    },

    addCond() {
      this.f.conditions = [...this.f.conditions, blankCond()];
    },
    /** A newly picked device that cannot expose the current metric falls back to its first valid one. */
    onCondDeviceChange(c) {
      const allowed = metricsForDevice(this.findDevice(c.device_id));
      if (!allowed.includes(c.metric)) {
        c.metric = allowed[0];
        // Reset the value to a sane default when switching domains.
        if (isBoolMetric(c.metric)) c.bool_value = 1;
        else c.threshold = 0;
      }
    },
    removeCond(i) {
      const rest = this.f.conditions.filter((_, idx) => idx !== i);
      this.f.conditions = rest.length ? rest : [blankCond()];
    },
    moveCond(i, dir) {
      const j = i + dir;
      if (j < 0 || j >= this.f.conditions.length) return;
      const arr = [...this.f.conditions];
      [arr[i], arr[j]] = [arr[j], arr[i]];
      this.f.conditions = arr;
    },

    addAction() {
      if (this.f.actions.length >= 20) { toast.error(t('rules.max_actions')); return; }
      this.f.actions = [...this.f.actions, blankAction()];
    },
    removeAction(i) {
      const rest = this.f.actions.filter((_, idx) => idx !== i);
      this.f.actions = rest.length ? rest : [blankAction()];
    },
    moveAction(i, dir) {
      const j = i + dir;
      if (j < 0 || j >= this.f.actions.length) return;
      const arr = [...this.f.actions];
      [arr[i], arr[j]] = [arr[j], arr[i]];
      this.f.actions = arr;
    },

    buildConditionsPayload() {
      return this.f.conditions.map((c, idx) => {
        if (c.source_type === 'http') {
          return {
            position: idx,
            combinator: idx === 0 ? null : c.combinator,
            source_type: 'http',
            device_id: null,
            metric: 'http_value',
            operator: c.operator,
            threshold: Number(c.threshold),
            http_url: String(c.http_url || '').trim(),
            http_method: c.http_method,
            http_json_path: String(c.http_json_path || '').trim() || null,
            http_cache_seconds: Number(c.http_cache_seconds) || 60,
          };
        }
        const isBool = isBoolMetric(c.metric);
        return {
          position: idx,
          combinator: idx === 0 ? null : c.combinator,
          source_type: 'device',
          device_id: Number(c.device_id),
          metric: c.metric,
          operator: isBool ? 'eq' : c.operator,
          threshold: isBool ? Number(c.bool_value) : Number(c.threshold),
        };
      });
    },

    async submit() {
      const f = this.f;
      const name = String(f.name || '').trim();
      if (!name) { toast.error(t('rules.name_required')); return; }
      // The chain needs at least one non-wait step, and every step needs its target/time.
      if (!f.actions.some(a => a.kind !== 'wait')) { toast.error(t('rules.must_have_action')); return; }
      for (let i = 0; i < f.actions.length; i++) {
        const a = f.actions[i];
        if (a.kind === 'wait') {
          if (Math.max(0, waitSeconds(a)) <= 0) { toast.error(t('rules.wait_needs_time', { n: i + 1 })); return; }
        } else if (!a.target_device_id) {
          toast.error(t('rules.action_needs_target', { n: i + 1 }));
          return;
        }
      }

      let conditions = [];
      if (f.trigger_type !== 'time') {
        for (let i = 0; i < f.conditions.length; i++) {
          const c = f.conditions[i];
          if (c.source_type === 'http') {
            const url = String(c.http_url || '').trim();
            if (!url) { toast.error(t('rules.cond_url_required', { n: i + 1 })); return; }
            try { new URL(url); } catch { toast.error(t('rules.cond_url_invalid', { n: i + 1 })); return; }
          } else if (!c.device_id) {
            toast.error(t('rules.cond_device_required', { n: i + 1 }));
            return;
          }
        }
        conditions = this.buildConditionsPayload();
      }

      const actions = f.actions.map((a, idx) => {
        if (a.kind === 'wait') {
          return { position: idx, kind: 'wait', target_device_id: null, action_value: null,
                   duration_seconds: Math.max(1, waitSeconds(a)) };
        }
        const dur = (a.kind === 'on_for' || a.kind === 'off_for') ? Math.max(60, Number(a.duration_minutes) * 60) : null;
        return { position: idx, kind: a.kind, target_device_id: Number(a.target_device_id),
                 action_value: actionValuePayloadFor(a), duration_seconds: dur };
      });

      const body = {
        name,
        enabled: f.enabled,
        trigger_type: f.trigger_type,
        cooldown_minutes: Number(f.cooldown_minutes) || 0,
        priority: Number(f.priority) || 0,
        days_mask: f.use_window ? listToDaysMask(f.days) : 127,
        start_time: f.use_window ? f.start_time : null,
        end_time: f.use_window ? f.end_time : null,
        conditions,
        actions,
      };

      this.busy = true;
      try {
        const r = this.editingId != null
          ? await api.patch(`/api/rules/${this.editingId}`, body)
          : await api.post('/api/rules', body);
        if (!r.ok) { toast.error(r.error); return; }
        this.editingId = null;
        this.f = blank();
        await this.refresh();
      } finally {
        this.busy = false;
      }
    },

    // ---------------------------------------------------------------- rule list
    async patch(id, p) {
      const r = await api.patch(`/api/rules/${id}`, p);
      if (!r.ok) toast.error(r.error);
      await this.refresh();
    },
    async del(id) {
      if (!confirm(t('rules.delete_confirm'))) return;
      const r = await api.del(`/api/rules/${id}`);
      if (!r.ok) { toast.error(r.error); return; }
      if (this.editingId === id) this.cancelEdit();  // its editor would otherwise save into a deleted rule
      await this.refresh();
    },

    condText(c) {
      if (c.source_type === 'http') {
        const path = c.http_json_path ? `.${c.http_json_path}` : '';
        const op = OP_LABEL[c.operator] || c.operator;
        const url = (c.http_url || '').replace(/^https?:\/\//, '').slice(0, 40);
        return `HTTP(${url}${path}) ${op} ${c.threshold}`;
      }
      const dev = this.dname(c.device_id);
      const m = t(METRIC_LABEL[c.metric] || c.metric);
      if (isBoolMetric(c.metric)) {
        const yes = Number(c.threshold) === 1;
        const lbl = c.metric === 'motion'
          ? (yes ? t('rules.motion_detected') : t('rules.motion_none'))
          : (yes ? t('common.on') : t('common.off'));
        return `${dev}.${m} = ${lbl}`;
      }
      const op = OP_LABEL[c.operator] || c.operator;
      return `${dev}.${m} ${op} ${c.threshold}`;
    },

    ruleSummary(r) {
      const conds = r.conditions || [];
      let condStr;
      if (r.trigger_type === 'time') condStr = t('rules.summary_time');
      else if (!conds.length) condStr = t('rules.summary_no_conditions');
      else {
        condStr = [...conds].sort(byPosition)
          .map((c, i) => (i === 0 ? this.condText(c) : `${c.combinator || 'AND'} ${this.condText(c)}`))
          .join(' ');
      }

      // Prefer the multi-step chain summary when present.
      const chain = [...(r.actions || [])].sort(byPosition);
      if (chain.length) {
        const parts = chain.map((s, i) => {
          if (s.kind === 'wait') {
            const sec = Math.max(0, Number(s.duration_seconds || 0));
            const m = Math.floor(sec / 60);
            const sx = sec % 60;
            const minU = t('common.minutes_short');
            const secU = t('common.seconds_short');
            const txt = m && sx ? `${m} ${minU} ${sx} ${secU}` : (m ? `${m} ${minU}` : `${sx} ${secU}`);
            return `⏱ ${txt}`;
          }
          return `${i + 1}. ${this.dname(s.target_device_id)}: ${t(ACTION_KIND_LABEL[s.kind] || s.kind)}`;
        });
        return `${condStr} → ${parts.join(' → ')}`;
      }

      // Legacy single action stored on the rule row.
      let av = '';
      const v = parseAv(r.action_value);
      if (v && typeof v === 'object') {
        if (v.brightness != null) av = ` (${v.brightness}%)`;
        else if (Array.isArray(v.hsv)) av = ` (HSV ${v.hsv.join(',')})`;
        else if (v.color_temp) av = ` (${v.color_temp}K)`;
        else if (v.effect) av = ` (${t('rules.effect_label')}: ${v.effect})`;
      }
      const dur = r.duration_minutes ? ` ${t('rules.on_for_label', { n: r.duration_minutes })}` : '';
      return `${condStr} → ${this.dname(r.target_device_id)}: ${t(ACTION_LABEL[r.action] || r.action)}${av}${dur}`;
    },

    // ---------------------------------------------------------------- dependencies
    depText(d) {
      return `${this.dname(d.source_device_id)} = ${d.source_state ? 'ON' : 'OFF'} ⇒ `
        + `${this.dname(d.target_device_id)} = ${d.required_state ? 'ON' : 'OFF'}`;
    },
    async addDep() {
      const df = this.depForm;
      if (!df.source_device_id || !df.target_device_id) return;
      const r = await api.post('/api/dependencies', {
        name: df.name || `dep-${Date.now()}`,
        enabled: true,
        source_device_id: Number(df.source_device_id),
        source_state: Number(df.source_state),
        target_device_id: Number(df.target_device_id),
        required_state: Number(df.required_state),
      });
      if (!r.ok) { toast.error(r.error); return; }
      this.depForm = blankDep();
      await this.refresh();
    },
    async delDep(id) {
      if (!confirm(t('rules.deps_delete_confirm'))) return;
      const r = await api.del(`/api/dependencies/${id}`);
      if (!r.ok) { toast.error(r.error); return; }
      await this.refresh();
    },
  }));
});
