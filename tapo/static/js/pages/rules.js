/*
 * Rules page: the rule editor (N conditions with AND/OR combinators, a
 * multi-step action chain with optional "wait" steps, time window, cooldown,
 * priority), the rule list and the device dependencies.
 */
document.addEventListener('alpine:init', () => {
  const OP_LABEL = { lt: '<', lte: '≤', gt: '>', gte: '≥', eq: '=', neq: '≠' };
  const OPS = { lt: (a, b) => a < b, lte: (a, b) => a <= b, gt: (a, b) => a > b, gte: (a, b) => a >= b, eq: (a, b) => a === b, neq: (a, b) => a !== b };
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
  // Light settings make sense only for lamps that have them (key of device.capabilities).
  const NEEDS_CAP = { set_brightness: 'brightness', set_color: 'color', set_temp: 'color_temp', set_effect: 'light_effect' };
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
  // The two states of a binary condition by the kind of its device: [value 1, value 0].
  const BOOL_TEXT = {
    motion: ['rules.motion_detected', 'rules.motion_none'],
    contact: ['devices.contact_open', 'devices.contact_closed'],
    leak: ['devices.leak_label', 'devices.leak_dry'],
    other: ['common.on', 'common.off'],
  };
  /** Which of the two states a stored binary condition means, whatever operator it uses ("state > 0" is "on"). */
  const boolOf = c => (OPS[c.operator] && OPS[c.operator](1, Number(c.threshold)) ? 1 : 0);
  const isNumber = v => v !== '' && v != null && Number.isFinite(Number(v));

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
    threshold: '22',        // as typed: a decimal comma or point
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
  const { httpErrorText } = window.WidgetTile;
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
      // Brightness has its own slider; in the picker a dark colour could not be told from another one.
      fa.av_color_hex = hsvToHex(Number(h), Number(s), 100);
      fa.av_hsv = [Number(h), Number(s)];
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
      fa.duration_minutes = Number((Number(s.duration_seconds || 0) / 60).toFixed(4));  // exact to the second
    }
    applyActionValue(fa, s.action_value);
    return fa;
  }

  const waitSeconds = a => Math.round(Number(a.wait_minutes || 0) * 60 + Number(a.wait_seconds || 0));

  function actionValuePayloadFor(a) {
    switch (a.kind) {
      case 'set_brightness': return { brightness: Number(a.av_brightness) };
      case 'set_color': {
        // An untouched colour keeps its stored numbers (hex → HSV rounds).
        const kept = a.av_hsv && hsvToHex(a.av_hsv[0], a.av_hsv[1], 100) === a.av_color_hex;
        const [h, s] = kept ? a.av_hsv : hexToHsv(a.av_color_hex);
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
    httpTest: {},          // condition row key → {busy, text, ok}
    depForm: blankDep(),
    METRIC_LABEL,
    isBoolMetric,
    hm,

    get targets() { return offered(this.data.devices).filter(d => TARGET_KINDS.includes(d.kind)); },
    condSourcesFor(c) { return offered(this.data.devices, c.device_id).filter(d => COND_SOURCE_KINDS.includes(d.kind)); },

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
    deviceLabel(d) { return `${nameOf(d)} (${kindLabel(d.kind)})${d.online ? '' : ` — ${t('common.offline')}`}`; },
    /** Devices a step can control; the stored one stays selectable even if it lacks the function. */
    targetsFor(a) {
      const cap = NEEDS_CAP[a.kind];
      return offered(this.data.devices, a.target_device_id).filter(d => TARGET_KINDS.includes(d.kind)
        && (!cap || (d.capabilities && d.capabilities[cap]) || d.id === Number(a.target_device_id)));
    },
    onActionKindChange(a) {
      const cap = NEEDS_CAP[a.kind];
      const d = this.findDevice(a.target_device_id);
      if (cap && d && !(d.capabilities && d.capabilities[cap])) a.target_device_id = '';
      this.onTargetChange(a);
    },
    /** Another lamp may have another range of white and other effects than the values chosen so far. */
    onTargetChange(a) {
      const [lo, hi] = this.tempRange(a);
      a.av_temp = Math.min(hi, Math.max(lo, Number(a.av_temp) || lo));
      if (a.target_device_id && a.av_effect && a.av_effect !== 'Off' && !this.effectList(a).includes(a.av_effect)) a.av_effect = '';
    },
    tempRange(a) {
      const ct = this.findDevice(a.target_device_id)?.capabilities?.color_temp;
      return (ct && ct.range) || [2500, 6500];
    },
    boolTexts(c) {
      const d = this.findDevice(c.device_id);
      const [on, off] = BOOL_TEXT[c.metric === 'motion' ? 'motion' : d && BOOL_TEXT[d.kind] ? d.kind : 'other'];
      return [t(on), t(off)];
    },
    async testHttp(c) {
      if (this.httpTest[c._k]?.busy) return;
      this.httpTest[c._k] = { busy: true, text: '', ok: true };
      const r = await api.post('/api/widgets/test', { config: { url: c.http_url, method: c.http_method, json_path: c.http_json_path } });
      const n = r.ok && r.data.ok ? numberFromText(r.data.value) : null;
      const text = !r.ok ? r.error : !r.data.ok ? httpErrorText(r.data.error) : n === null ? t('rules.http_not_number') : t('rules.http_value', { value: numText(n) });
      this.httpTest[c._k] = { busy: false, text, ok: n !== null };
    },
    metricsFor(c) { return metricsForDevice(this.findDevice(c.device_id)); },
    effectList(a) {
      const list = this.findDevice(a.target_device_id)?.capabilities?.light_effect?.list;
      return Array.isArray(list) ? list.filter(e => e !== 'Off') : [];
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
          fc.threshold = numText(c.threshold);
          fc.http_url = c.http_url || '';
          fc.http_method = c.http_method || 'GET';
          fc.http_json_path = c.http_json_path || '';
          fc.http_cache_seconds = c.http_cache_seconds ?? 60;
          return fc;
        }
        const isBool = isBoolMetric(c.metric);
        fc.device_id = c.device_id ?? '';
        fc.metric = c.metric;
        fc.threshold = isBool ? '0' : numText(c.threshold);
        fc.bool_value = isBool ? boolOf(c) : 1;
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
        trigger_type: r.trigger_type === 'time' ? 'time' : 'sensor',
        conditions: conditions.length ? conditions : [blankCond()],
        actions: actions.length ? actions : [blankAction()],
        cooldown_minutes: r.cooldown_minutes ?? 0,
        priority: r.priority ?? 0,
        use_window: !!(r.start_time || r.end_time || mask !== 127),
        start_time: r.start_time || r.end_time || mask !== 127 ? hm(r.start_time) || '' : b.start_time,
        end_time: r.start_time || r.end_time || mask !== 127 ? hm(r.end_time) || '' : b.end_time,
        days,
      };
      this.editingId = r.id;
      if (this.$refs.editor) this.$refs.editor.open = true;
      window.scrollTo({ top: 0, behavior: 'smooth' });
    },

    cancelEdit() {
      this.editingId = null;
      this.f = blank();
      this.foldEditor();
    },
    /** The empty form is open only while there is no rule; otherwise it would push the list off the screen. */
    foldEditor() { this.$refs.editor.open = !this.data.rules.length; },

    addCond() {
      if (this.f.conditions.length >= 20) { toast.error(t('errors.rule_too_many_conditions')); return; }
      this.f.conditions = [...this.f.conditions, blankCond()];
    },
    /** A newly picked device that cannot expose the current metric falls back to its first valid one. */
    onCondDeviceChange(c) {
      const allowed = metricsForDevice(this.findDevice(c.device_id));
      if (!allowed.includes(c.metric)) {
        c.metric = allowed[0];
        // Reset the value to a sane default when switching domains.
        if (isBoolMetric(c.metric)) c.bool_value = 1;
        else c.threshold = '0';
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
      // AND/OR joins two places in the list, it does not travel with a condition.
      [arr[i].combinator, arr[j].combinator] = [arr[j].combinator, arr[i].combinator];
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
            threshold: numberFromText(c.threshold),
            http_url: String(c.http_url || '').trim(),
            http_method: c.http_method,
            http_json_path: String(c.http_json_path || '').trim() || null,
            http_cache_seconds: isNumber(c.http_cache_seconds) ? Number(c.http_cache_seconds) : 60,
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
          threshold: isBool ? Number(c.bool_value) : numberFromText(c.threshold),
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
        } else if ((a.kind === 'on_for' || a.kind === 'off_for') && !(Number(a.duration_minutes) > 0)) {
          toast.error(t('errors.rule_action_duration', { n: i + 1 }));
          return;
        } else if (a.kind === 'set_effect' && !a.av_effect) {
          toast.error(t('errors.rule_action_value', { n: i + 1 }));
          return;
        }
      }
      const windowOn = f.use_window || f.trigger_type === 'time';
      if (windowOn && !f.days.some(Boolean)) { toast.error(t('errors.rule_no_day')); return; }
      if (f.trigger_type === 'time' && !f.start_time && !f.end_time && f.days.every(Boolean)) { toast.error(t('errors.rule_needs_window')); return; }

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
          if ((c.source_type === 'http' || !isBoolMetric(c.metric)) && numberFromText(c.threshold) === null) {
            toast.error(t('errors.rule_cond_value', { n: i + 1 }));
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
        const dur = (a.kind === 'on_for' || a.kind === 'off_for') ? Math.max(1, Math.round(Number(a.duration_minutes) * 60)) : null;
        return { position: idx, kind: a.kind, target_device_id: Number(a.target_device_id),
                 action_value: actionValuePayloadFor(a), duration_seconds: dur };
      });

      const body = {
        name,
        enabled: f.enabled,
        trigger_type: f.trigger_type,
        cooldown_minutes: Number(f.cooldown_minutes) || 0,
        priority: Number(f.priority) || 0,
        days_mask: windowOn ? listToDaysMask(f.days) : 127,
        start_time: (windowOn && f.start_time) || null,
        end_time: (windowOn && f.end_time) || null,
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
        this.foldEditor();
        toast.success(t('common.saved'));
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
        return `HTTP(${url}${path}) ${op} ${numText(c.threshold)}`;
      }
      const dev = this.dname(c.device_id);
      const m = t(METRIC_LABEL[c.metric] || c.metric);
      if (isBoolMetric(c.metric)) return `${dev} = ${this.boolTexts(c)[boolOf(c) ? 0 : 1]}`;
      const op = OP_LABEL[c.operator] || c.operator;
      return `${dev} · ${m} ${op} ${numText(c.threshold)}`;
    },
    /** Conditions are evaluated from left to right: brackets show it where AND and OR are mixed. */
    condsText(conds) {
      let out = '';
      let last = null;
      [...conds].sort(byPosition).forEach((c, i) => {
        if (i === 0) { out = this.condText(c); return; }
        const word = c.combinator || 'AND';
        if (last && word !== last) out = `(${out})`;
        out += ` ${t(word === 'OR' ? 'rules.or' : 'rules.and')} ${this.condText(c)}`;
        last = word;
      });
      return out;
    },
    /** "Heating: turn on for 30 min", "Lamp: brightness 40 %" … */
    stepText(s) {
      const secs = Number(s.duration_seconds || 0);
      const m = Math.floor(secs / 60);
      const rest = secs % 60;
      const time = [m || !rest ? `${m} ${t('common.minutes_short')}` : '', rest ? `${rest} ${t('common.seconds_short')}` : ''].filter(Boolean).join(' ');
      if (s.kind === 'wait') return `⏱ ${time}`;
      const v = parseAv(s.action_value) || {};
      const what = {
        on_for: () => t('rules.step_on_for', { time }),
        off_for: () => t('rules.step_off_for', { time }),
        set_brightness: () => `${t('rules.brightness_label')} ${v.brightness} %`,
        set_color: () => `${t('rules.color_label')} ${(v.hsv || []).join('/')}`,
        set_temp: () => `${v.color_temp} K`,
        set_effect: () => `${t('rules.effect_label')} ${v.effect || '—'}`,
      }[s.kind];
      return `${this.dname(s.target_device_id)}: ${what ? what() : t(ACTION_LABEL[s.kind] || s.kind)}`;
    },
    /** "22:00–06:00 · Po, Út" of a rule limited to some hours or days; '' otherwise. */
    windowText(r) {
      const mask = (r.days_mask ?? 127) & 127;
      const time = r.start_time || r.end_time ? `${hm(r.start_time) || '00:00'}–${hm(r.end_time) || '24:00'}` : '';
      const days = mask !== 127 && mask !== 0 ? DAYS.filter((_, i) => mask & (1 << i)).map(k => t(k)).join(', ') : '';
      return [time, days].filter(Boolean).join(' · ');
    },

    ruleSummary(r) {
      const conds = r.conditions || [];
      const when = r.trigger_type === 'time' ? t('rules.summary_time') : conds.length ? this.condsText(conds) : t('rules.summary_no_conditions');
      // The multi-step chain, or the legacy single action stored on the rule row.
      const chain = (r.actions || []).length ? [...r.actions].sort(byPosition)
        : [{ kind: r.action, target_device_id: r.target_device_id, action_value: r.action_value, duration_seconds: (r.duration_minutes || 0) * 60 }];
      return `${when} → ${chain.map(x => this.stepText(x)).join(' → ')}`;
    },

    // ---------------------------------------------------------------- dependencies
    depText(d) {
      const word = v => t(v ? 'common.on_short' : 'common.off_short');
      return `${this.dname(d.source_device_id)} = ${word(d.source_state)} ⇒ ${this.dname(d.target_device_id)} = ${word(d.required_state)}`;
    },
    async toggleDep(d) {
      const r = await api.patch(`/api/dependencies/${d.id}`, { enabled: d.enabled ? 0 : 1 });
      if (!r.ok) toast.error(r.error);
      await this.refresh();
    },
    async addDep() {
      const df = this.depForm;
      if (!df.source_device_id || !df.target_device_id) { toast.error(t('errors.dep_devices')); return; }
      if (Number(df.source_device_id) === Number(df.target_device_id)) { toast.error(t('errors.dep_same_device')); return; }
      if (this.busy) return;
      this.busy = true;
      try {
        const r = await api.post('/api/dependencies', {
          name: df.name,
          source_device_id: Number(df.source_device_id),
          source_state: Number(df.source_state),
          target_device_id: Number(df.target_device_id),
          required_state: Number(df.required_state),
        });
        if (!r.ok) { toast.error(r.error); return; }
        this.depForm = blankDep();
        await this.refresh();
      } finally {
        this.busy = false;
      }
    },
    async delDep(id) {
      if (!confirm(t('rules.deps_delete_confirm'))) return;
      const r = await api.del(`/api/dependencies/${id}`);
      if (!r.ok) { toast.error(r.error); return; }
      await this.refresh();
    },
  }));
});
