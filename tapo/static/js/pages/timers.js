/*
 * Timers page: the list (pending / history / all, paged — view and page live in
 * the URL), the create / edit / duplicate form and the per-timer run log.
 */
document.addEventListener('alpine:init', () => {
  const ACTION_KEYS = {
    on: 'timers.act_on', off: 'timers.act_off', toggle: 'timers.act_toggle',
    on_for: 'timers.act_on_for', off_for: 'timers.act_off_for',
  };
  const REPEAT_KEYS = {
    once: 'timers.repeat_once', minutely: 'timers.repeat_minutely', hourly: 'timers.repeat_hourly',
    daily: 'timers.repeat_daily', weekly: 'timers.repeat_weekly', monthly: 'timers.repeat_monthly',
  };
  const isTimedAction = a => a === 'on_for' || a === 'off_for';

  const formatTs = v => (v ? fmtDateTime(v) : '');
  /** datetime-local value `plusMin` minutes from now (seconds dropped). */
  const nowLocalISO = (plusMin = 5) => toLocalInput(new Date(Date.now() + plusMin * 60_000));
  /** datetime-local value of a stored datetime; '' when there is none. */
  const localOrEmpty = v => (v ? toLocalInput(v) : '');

  /** Only the weekday of a datetime-local value: "weekly" means this day until the user picks others. */
  const onlyDayOf = local => {
    const d = new Date(local);
    const day = isNaN(d.getTime()) ? 0 : (d.getDay() + 6) % 7;
    return [0, 1, 2, 3, 4, 5, 6].map(i => i === day);
  };
  /** The next time in the future with the same time of day. */
  function nextSameTime(v) {
    const from = new Date(v);
    const d = new Date();
    d.setHours(from.getHours(), from.getMinutes(), 0, 0);
    if (d <= new Date()) d.setDate(d.getDate() + 1);
    return toLocalInput(d);
  }

  /** device_ids column (JSON text, or already an array) → list of ids. */
  function parseIds(v) {
    let a = v;
    if (typeof v === 'string') { try { a = JSON.parse(v); } catch { a = null; } }
    return Array.isArray(a) ? a.map(Number).filter(Boolean) : [];
  }

  function blank() {
    return {
      id: 0,
      title: '',
      device_ids: [],
      action: 'on',
      duration_minutes: 30,
      run_at: nowLocalISO(),
      repeat_kind: 'once',
      repeat_interval: 1,
      repeat_until: '',
      days: [true, true, true, true, true, true, true],
      is_random: false,
      random_window_start: '18:00',
      random_window_end: '23:00',
      random_min_minutes: 5,
      random_max_minutes: 30,
      // Vacation / presence simulation
      vacation_min_per_day: 2,
      vacation_max_per_day: 5,
      vacation_min_duration_min: 8,
      vacation_max_duration_min: 35,
      vacation_pick_one: true,
      vacation_dim_chance: 30,
      note: '',
    };
  }

  function fromTimer(tm, keepId, devices) {
    let ids = parseIds(tm.device_ids);
    if (ids.length === 0 && tm.device_id) ids = [Number(tm.device_id)];
    ids = ids.filter(id => devices.some(d => d.id === id));  // deleted meanwhile
    const everyDay = (Number(tm.days_mask ?? 127) & 127) === 127;
    return {
      id: keepId ? tm.id : 0,
      title: tm.title || '',
      device_ids: ids,
      chosen: [...ids],  // stay on offer when hidden, also after they are unticked
      action: tm.action,
      duration_minutes: tm.duration_minutes ?? 30,
      run_at: localOrEmpty(tm.run_at) || nowLocalISO(),
      repeat_kind: tm.repeat_kind || 'once',
      repeat_interval: tm.repeat_interval || 1,
      repeat_until: localOrEmpty(tm.repeat_until),
      days: tm.repeat_kind === 'weekly' && everyDay && !tm.is_random ? onlyDayOf(tm.run_at) : daysMaskToList(tm.days_mask ?? 127),
      is_random: !!tm.is_random,
      random_window_start: (tm.random_window_start || '18:00').slice(0, 5),
      random_window_end: (tm.random_window_end || '23:00').slice(0, 5),
      random_min_minutes: tm.random_min_minutes ?? 5,
      random_max_minutes: tm.random_max_minutes ?? 30,
      vacation_min_per_day: tm.vacation_min_per_day ?? 2,
      vacation_max_per_day: tm.vacation_max_per_day ?? 5,
      vacation_min_duration_min: tm.vacation_min_duration_min ?? 8,
      vacation_max_duration_min: tm.vacation_max_duration_min ?? 35,
      vacation_pick_one: !!tm.vacation_pick_one,
      vacation_dim_chance: tm.vacation_dim_chance ?? 30,
      note: tm.note || '',
    };
  }

  Alpine.data('timersPage', () => ({
    data: pageData(),
    formMode: 'create',            // 'create' | 'edit' | 'duplicate'
    f: blank(),
    formOpen: false,
    busy: false,
    runsTimer: null,
    runs: [],
    runsLoading: false,
    chipOn: 'border-brand-500 bg-brand-50 text-brand-700 dark:border-brand-400 dark:bg-brand-900/30 dark:text-brand-200',
    chipOff: 'border-slate-200 bg-white text-slate-700 dark:border-slate-700 dark:bg-slate-900 dark:text-slate-200',

    init() {
      // Back / forward between views and pages: load the data for the URL now shown.
      window.addEventListener('popstate', () => this.refresh());
      // Timers run while the page is open; an old list would offer rows that are already done.
      const refresh = () => { if (!document.hidden && !this.formOpen && !this.runsTimer) this.refresh(); };
      setInterval(refresh, 30000);
      onReturn(refresh);
    },

    async refresh() {
      const d = await reloadPage();
      if (d) this.data = d;
    },

    // ---- display helpers ----
    stamp(v) { return formatTs(v); },
    actionLabel(a) { return ACTION_KEYS[a] ? t(ACTION_KEYS[a]) : a; },
    statusLabel(s) {
      const key = `timers.status_${s}`;
      const label = t(key);
      return label === key ? s : label;
    },
    statusBadge(s, retrying) {
      if (s === 'pending' && retrying) return 'badge-warn';
      return s === 'pending' ? 'badge-on'
        : s === 'done' ? 'badge-off'
          : s === 'failed' ? 'badge-err'
            : 'badge-warn';
    },
    get dayLabels() { return DAYS.map(k => t(k)); },

    names(tm) {
      const ids = parseIds(tm.device_ids);
      if (ids.length < 2) return [tm.custom_name || tm.tapo_alias || tm.device_uid || `#${tm.device_id}`];
      return ids.map(id => {
        const d = (this.data.devices || []).find(x => x.id === id);
        return d ? nameOf(d) : `#${id}`;
      });
    },
    dname(tm) {
      const names = this.names(tm);
      return names.length > 3 ? `${names.slice(0, 2).join(', ')} +${names.length - 2}` : names.join(', ');
    },
    runDevice(r) { return r.custom_name || r.tapo_alias || r.device_uid || `#${r.device_id}`; },
    /** Rows nobody typed a note for: say where they come from. */
    noteText(tm) {
      if (tm.note) return tm.note;
      if (tm.rule_id) return t('timers.from_rule', { id: tm.rule_id });
      return tm.origin ? t('timers.from_card') : '';
    },
    /** Why a timer failed or was cancelled. The reasons the app writes itself are translated. */
    reasonText(tm) {
      const key = {
        'superseded by a newer command': 'reason_newer_command',
        'the device stays as it was before': 'reason_stays',
        'superseded by the next run of the same timer': 'reason_next_run',
        'replaced by a newer countdown': 'reason_newer_countdown',
        'replaced by the same rule': 'reason_same_rule',
        'the rule was switched off': 'reason_rule_off',
        'overruled by another rule': 'reason_overruled',
        'not allowed by a dependency': 'reason_dependency',
        'cancelled on the card': 'reason_card',
        'outside the time window': 'reason_window',
        'the device no longer exists': 'reason_no_device',
        'no duration is set': 'reason_no_duration',
      }[tm.error_message];
      return key ? t(`timers.${key}`) : `${t('timers.error_prefix')} ${(tm.error_message || '').slice(0, 80)}`;
    },
    executedText(tm) {
      const key = { done: 'timers.executed_short', cancelled: 'timers.cancelled_short', failed: 'timers.failed_short' }[tm.status];
      return key ? `${t(key)} ${formatTs(tm.executed_at)}` : '';
    },

    repeatText(tm) {
      const kind = tm.repeat_kind || 'once';
      const n = tm.repeat_interval || 1;
      const mask = Number(tm.days_mask ?? 127);
      // 0 and 127 both mean "every day" (see tasks.is_allowed_day).
      const days = mask !== 127 && mask !== 0 ? ` (${this.dayLabels.filter((_, i) => mask & (1 << i)).join(', ')})` : '';
      if (tm.is_random) return `${(tm.random_window_start || '').slice(0, 5)}–${(tm.random_window_end || '').slice(0, 5)}${days}`;
      if (kind === 'once') return '—';
      if (kind === 'minutely' || kind === 'hourly') return t(`timers.every_${kind}`, { n });
      let text = REPEAT_KEYS[kind] ? t(REPEAT_KEYS[kind]) : kind;
      if (n > 1) text += ` × ${n}`;
      return kind === 'daily' || kind === 'weekly' ? text + days : text;
    },

    get groupedDevices() {
      const m = new Map();
      for (const d of offered(this.data.devices, ...(this.f.chosen || []))) {
        const room = d.room || t('common.unassigned');
        if (!m.has(room)) m.set(room, []);
        m.get(room).push(d);
      }
      const groups = Array.from(m.entries()).sort((a, b) => a[0].localeCompare(b[0]));
      // Nobody uses rooms: a single heading "unassigned" says nothing.
      return groups.length === 1 && groups[0][0] === t('common.unassigned') ? [['', groups[0][1]]] : groups;
    },

    get pageItems() {
      const total = this.data.totalPages, cur = this.data.page;
      const pages = Array.from({ length: total }, (_, i) => i + 1)
        .filter(p => p === 1 || p === total || Math.abs(p - cur) <= 2);
      return pages.map((p, idx) => ({ p, gap: idx > 0 && p - pages[idx - 1] > 1 }));
    },

    // ---- view + paging (kept in the URL) ----
    async navigate(mutate) {
      const u = new URL(location.href);
      mutate(u.searchParams);
      u.searchParams.delete('_data');
      history.pushState(null, '', u.pathname + u.search);
      await this.refresh();
    },
    changeView(v) { return this.navigate(sp => { sp.set('view', v); sp.delete('page'); }); },
    gotoPage(p) { return this.navigate(sp => sp.set('page', String(p))); },

    // ---- form: create / edit / duplicate ----
    get formTitle() {
      return this.formMode === 'edit' ? t('timers.edit_timer')
        : this.formMode === 'duplicate' ? t('timers.duplicate_timer')
          : t('timers.new_timer');
    },
    get submitLabel() {
      if (this.busy) return t('timers.saving_dots');
      return this.formMode === 'edit' ? t('timers.saving_changes')
        : this.formMode === 'duplicate' ? t('timers.creating_copy')
          : t('timers.creating_save');
    },
    get isTimed() { return isTimedAction(this.f.action); },

    openCreate() {
      this.formMode = 'create';
      this.f = blank();
      this.formOpen = true;
    },
    openEdit(tm) {
      this.formMode = 'edit';
      this.f = fromTimer(tm, true, this.data.devices);
      this.formOpen = true;
    },
    openDuplicate(tm) {
      this.formMode = 'duplicate';
      const f = fromTimer(tm, false, this.data.devices);
      f.run_at = f.repeat_kind === 'once' ? nowLocalISO(5) : nextSameTime(tm.run_at);
      this.f = f;
      this.formOpen = true;
    },
    toggleDevice(id) {
      const ids = this.f.device_ids;
      this.f.device_ids = ids.includes(id) ? ids.filter(x => x !== id) : [...ids, id];
    },
    toggleDay(i) { this.f.days[i] = !this.f.days[i]; },
    onRepeatChange() {
      const oneDay = JSON.stringify(this.f.days) === JSON.stringify(onlyDayOf(this.f.run_at));
      if (this.f.repeat_kind === 'weekly' && this.f.days.every(Boolean)) this.f.days = onlyDayOf(this.f.run_at);
      // Back from "weekly", which has picked the day of the date by itself.
      if (this.f.repeat_kind === 'daily' && (oneDay || !this.f.days.some(Boolean))) this.f.days = this.f.days.map(() => true);
    },
    onRunAtChange(before) {
      // Weekly on "the day of the date": the day follows when the date changes.
      const day = JSON.stringify(onlyDayOf(before));
      if (this.f.repeat_kind === 'weekly' && JSON.stringify(this.f.days) === day) this.f.days = onlyDayOf(this.f.run_at);
    },

    async submit() {
      const f = this.f;
      if (f.device_ids.length === 0) { toast.error(t('timers.pick_one_device')); return; }
      const byDay = f.is_random || f.repeat_kind === 'daily' || f.repeat_kind === 'weekly';
      if (byDay && !f.days.some(Boolean)) { toast.error(t('errors.rule_no_day')); return; }
      if (!f.is_random && f.repeat_kind === 'weekly' && Number(f.repeat_interval) > 1 && f.days.every(Boolean)) { toast.error(t('timers.weekly_all_days')); return; }
      if (!f.is_random && isTimedAction(f.action) && !(Number(f.duration_minutes) >= 1)) { toast.error(t('errors.timer_duration')); return; }
      if (this.busy) return;
      this.busy = true;
      try {
        const isEdit = this.formMode === 'edit' && f.id;
        const body = {
          title: String(f.title || '').trim() || null,
          device_ids: f.device_ids,
          // Vacation mode switches lamps on for a while, every allowed day.
          action: f.is_random ? 'on' : f.action,
          repeat_kind: f.is_random ? 'daily' : f.repeat_kind,
          repeat_interval: f.is_random ? 1 : Number(f.repeat_interval) || 1,
          repeat_until: f.repeat_until && (f.is_random || f.repeat_kind !== 'once') ? new Date(f.repeat_until).toISOString() : null,
          days_mask: byDay ? listToDaysMask(f.days) : 127,
          is_random: f.is_random ? 1 : 0,
          note: String(f.note || '').trim() || null,
        };
        // "Weekly" on all seven days is every day; the server takes a full mask as "the day of the date".
        if (body.repeat_kind === 'weekly' && body.repeat_interval === 1 && body.days_mask === 127) body.repeat_kind = 'daily';
        if (isTimedAction(body.action)) body.duration_minutes = Number(f.duration_minutes);
        if (f.is_random) {
          body.random_window_start = f.random_window_start;
          body.random_window_end = f.random_window_end;
          body.random_min_minutes = Number(f.random_min_minutes);
          body.random_max_minutes = Number(f.random_max_minutes);
          body.vacation_min_per_day = Number(f.vacation_min_per_day) || 1;
          body.vacation_max_per_day = Math.max(
            Number(f.vacation_max_per_day) || 1,
            Number(f.vacation_min_per_day) || 1,
          );
          body.vacation_min_duration_min = Number(f.vacation_min_duration_min) || 1;
          body.vacation_max_duration_min = Math.max(
            Number(f.vacation_max_duration_min) || 1,
            Number(f.vacation_min_duration_min) || 1,
          );
          body.vacation_pick_one = f.vacation_pick_one ? 1 : 0;
          body.vacation_dim_chance = Math.min(100, Math.max(0, Number(f.vacation_dim_chance) || 0));
        } else {
          // An empty/cleared datetime-local gives an invalid date: report it instead of sending.
          const at = new Date(f.run_at);
          if (isNaN(at.getTime())) { toast.error(t('timers.invalid_time')); return; }
          body.run_at = at.toISOString();
        }
        const r = isEdit ? await api.patch(`/api/timers/${f.id}`, body) : await api.post('/api/timers', body);
        if (!r.ok) {
          toast.error(r.error);
          if (r.status === 409) { this.formOpen = false; await this.refresh(); }  // it has run meanwhile
          return;
        }
        this.formOpen = false;
        this.f = blank();
        await this.refresh();
        toast.success(t('timers.next_run', { ts: formatTs(r.data.run_at) }));
      } finally {
        this.busy = false;
      }
    },

    /** A repeating timer as such. A row that is being retried is only one run of it: the next one is another row. */
    isWhole(tm) { return tm.status === 'pending' && !tm.next_created && (tm.repeat_kind !== 'once' || !!tm.is_random); },
    async skipTimer(tm) {
      if (!confirm(t('timers.skip_confirm', { ts: formatTs(tm.run_at) }))) return;
      const r = await api.post(`/api/timers/${tm.id}/skip`);
      if (!r.ok) toast.error(r.error);
      else toast.success(t('timers.next_run', { ts: formatTs(r.data.run_at) }));
      await this.refresh();
    },
    async cancelTimer(tm) {
      const whole = this.isWhole(tm);
      if (!confirm(t(whole ? 'timers.cancel_repeat_confirm' : 'timers.cancel_confirm'))) return;
      const r = await api.patch(`/api/timers/${tm.id}`, { status: 'cancelled', whole });
      if (!r.ok) toast.error(r.error);
      await this.refresh();
    },
    async delTimer(tm) {
      const whole = this.isWhole(tm);
      if (!confirm(t(whole ? 'timers.delete_confirm' : 'timers.delete_run_confirm'))) return;
      const r = await api.del(`/api/timers/${tm.id}${whole ? '?whole=1' : ''}`);
      if (!r.ok) { toast.error(r.error); return; }
      await this.refresh();
    },

    // ---- run log ----
    async showRuns(tm) {
      this.runsTimer = tm;
      this.runs = [];
      this.runsLoading = true;
      const r = await api.get(`/api/timers/${tm.id}/runs`);
      if (!this.runsTimer || this.runsTimer.id !== tm.id) return;   // closed or switched meanwhile
      this.runsLoading = false;
      if (!r.ok) { toast.error(r.error); return; }
      this.runs = (r.data && r.data.runs) || [];
    },
    closeRuns() {
      this.runsTimer = null;
      this.runsLoading = false;
    },
  }));
});
