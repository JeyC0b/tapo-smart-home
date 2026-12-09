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

  /** Timestamp in the browser's default format for the UI language (as the Svelte page showed it). */
  function formatTs(v) {
    if (!v) return '';
    const d = new Date(v);
    return isNaN(d.getTime()) ? String(v) : d.toLocaleString(APP.lang === 'cs' ? 'cs-CZ' : 'en-US');
  }
  /** datetime-local value `plusMin` minutes from now (seconds dropped). */
  const nowLocalISO = (plusMin = 5) => toLocalInput(new Date(Date.now() + plusMin * 60_000));
  /** datetime-local value of a stored datetime; '' when there is none. */
  const localOrEmpty = v => (v ? toLocalInput(v) : '');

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

  function fromTimer(tm, keepId) {
    let ids = parseIds(tm.device_ids);
    if (ids.length === 0 && tm.device_id) ids = [Number(tm.device_id)];
    return {
      id: keepId ? tm.id : 0,
      title: tm.title || '',
      device_ids: ids,
      action: tm.action,
      duration_minutes: tm.duration_minutes ?? 30,
      run_at: localOrEmpty(tm.run_at) || nowLocalISO(),
      repeat_kind: tm.repeat_kind || 'once',
      repeat_interval: tm.repeat_interval || 1,
      repeat_until: localOrEmpty(tm.repeat_until),
      days: daysMaskToList(tm.days_mask ?? 127),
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

    dname(tm) {
      const ids = parseIds(tm.device_ids);
      if (ids.length > 1) {
        const names = ids.map(id => {
          const d = (this.data.devices || []).find(x => x.id === id);
          return d ? (d.custom_name || d.tapo_alias || d.device_id) : `#${id}`;
        });
        return `${names[0]} +${names.length - 1}`;
      }
      return tm.custom_name || tm.tapo_alias || tm.device_uid || `#${tm.device_id}`;
    },
    runDevice(r) { return r.custom_name || r.tapo_alias || r.device_uid || `#${r.device_id}`; },

    repeatText(tm) {
      const kind = tm.repeat_kind || 'once';
      if (kind === 'once') return '—';
      let text = REPEAT_KEYS[kind] ? t(REPEAT_KEYS[kind]) : kind;
      if (tm.repeat_interval > 1) text += ` × ${tm.repeat_interval}`;
      const mask = Number(tm.days_mask ?? 127);
      // 0 and 127 both mean "every day" (see tasks.is_allowed_day).
      if ((kind === 'daily' || kind === 'weekly') && mask !== 127 && mask !== 0) {
        const days = this.dayLabels.filter((_, i) => mask & (1 << i));
        text += ` (${days.join(', ')})`;
      }
      return text;
    },

    get groupedDevices() {
      const m = new Map();
      for (const d of this.data.devices || []) {
        const room = d.room || t('common.unassigned');
        if (!m.has(room)) m.set(room, []);
        m.get(room).push(d);
      }
      return Array.from(m.entries()).sort((a, b) => a[0].localeCompare(b[0]));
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
      this.f = fromTimer(tm, true);
      this.formOpen = true;
    },
    openDuplicate(tm) {
      this.formMode = 'duplicate';
      const f = fromTimer(tm, false);
      f.run_at = nowLocalISO(5);
      this.f = f;
      this.formOpen = true;
    },
    toggleDevice(id) {
      const ids = this.f.device_ids;
      this.f.device_ids = ids.includes(id) ? ids.filter(x => x !== id) : [...ids, id];
    },
    toggleDay(i) { this.f.days[i] = !this.f.days[i]; },

    async submit() {
      const f = this.f;
      if (f.device_ids.length === 0) { toast.error(t('timers.pick_one_device')); return; }
      if (this.busy) return;
      this.busy = true;
      try {
        const isEdit = this.formMode === 'edit' && f.id;
        const body = {
          title: String(f.title || '').trim() || null,
          device_ids: f.device_ids,
          action: f.action,
          repeat_kind: f.repeat_kind,
          repeat_interval: Number(f.repeat_interval) || 1,
          repeat_until: f.repeat_until || null,
          days_mask: listToDaysMask(f.days) || 127,
          is_random: f.is_random ? 1 : 0,
          note: String(f.note || '').trim() || null,
        };
        if (isTimedAction(f.action)) body.duration_minutes = Number(f.duration_minutes);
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
          if (body.repeat_kind === 'once') body.repeat_kind = 'daily';
        } else {
          // An empty/cleared datetime-local gives an invalid date: report it instead of sending.
          const at = new Date(f.run_at);
          if (isNaN(at.getTime())) { toast.error(t('timers.invalid_time')); return; }
          body.run_at = at.toISOString();
        }
        const r = isEdit ? await api.patch(`/api/timers/${f.id}`, body) : await api.post('/api/timers', body);
        if (!r.ok) { toast.error(r.error); return; }
        this.formOpen = false;
        this.f = blank();
        await this.refresh();
      } finally {
        this.busy = false;
      }
    },

    async cancelTimer(tm) {
      if (!confirm(t('timers.cancel_confirm'))) return;
      const r = await api.patch(`/api/timers/${tm.id}`, { status: 'cancelled' });
      if (!r.ok) { toast.error(r.error); return; }
      await this.refresh();
    },
    async delTimer(tm) {
      if (!confirm(t('timers.delete_confirm'))) return;
      const r = await api.del(`/api/timers/${tm.id}`);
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
