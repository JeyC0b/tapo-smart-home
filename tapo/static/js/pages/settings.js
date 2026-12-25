document.addEventListener('alpine:init', () => {
  // [key, minimum, maximum] — the same limits as auth_api.NUMERIC.
  const NUMBERS = [
    ['poll_interval_seconds', 30, 86400], ['offline_after_failures', 1, 100],
    ['task_retry_minutes', 0, 10080], ['task_revert_retry_minutes', 0, 10080],
    ['readings_retention_days', 0, 3650], ['history_retention_days', 0, 3650],
    ['log_retention_days', 0, 3650], ['task_runs_retention_days', 0, 3650],
  ];

  Alpine.data('settingsPage', () => ({
    s: { ...pageData().settings },
    server: pageData().server || {},
    passwordSet: !!APP.passwordSet,
    newPassword: '',
    saving: false,
    saved: false,
    badField: '',
    adminPwd: '',
    adminPwd2: '',
    adminBusy: false,
    adminMsg: '',

    /** Rules and timers follow the clock of the server; say so when it is not the clock on the wall here. */
    get zoneDiffers() {
      return this.server.offset_minutes != null && this.server.offset_minutes !== -new Date(this.server.time).getTimezoneOffset();
    },

    async changeAdminPassword() {
      this.adminMsg = '';
      if (this.adminPwd.length < 8) { this.adminMsg = t('settings.password_min'); return; }
      if (this.adminPwd !== this.adminPwd2) { this.adminMsg = t('settings.password_mismatch'); return; }
      this.adminBusy = true;
      const r = await api.post('/api/auth', { action: this.passwordSet ? 'change' : 'set_initial', password: this.adminPwd });
      this.adminBusy = false;
      if (!r.ok) { this.adminMsg = r.error; return; }
      this.reloadWith(this.passwordSet ? 'settings.password_changed' : 'settings.password_first_set');
    },
    async disableAdminPassword() {
      if (!confirm(t('settings.disable_password_confirm'))) return;
      this.adminBusy = true;
      const r = await api.post('/api/auth', { action: 'disable' });
      this.adminBusy = false;
      if (!r.ok) { this.adminMsg = r.error; return; }
      this.reloadWith('settings.password_disabled');
    },
    /** The header depends on the password as well: draw the page again and show the message there. */
    reloadWith(key) {
      try { sessionStorage.setItem('settings-toast', key); localStorage.setItem('setup-dismissed', '1'); } catch { /* storage blocked */ }
      location.reload();
    },
    init() {
      let key = null;
      try { key = sessionStorage.getItem('settings-toast'); sessionStorage.removeItem('settings-toast'); } catch { /* storage blocked */ }
      if (key) this.$nextTick(() => toast.success(t(key)));
    },

    async save() {
      const s = this.s;
      const body = {
        rules_enabled: !!s.rules_enabled, verify_actions: !!s.verify_actions,
        default_username: s.default_username || '', log_level: s.log_level, default_language: s.default_language,
      };
      this.badField = '';
      for (const [k, lo, hi] of NUMBERS) {
        const n = s[k] === '' || s[k] == null ? NaN : Number(s[k]);
        if (!Number.isFinite(n) || n < lo || n > hi) {
          // Never guess: an emptied field used to be stored as 0, which means "for ever" or "do not retry".
          this.badField = k;
          toast.error(t('settings.number_range', { label: t(`settings.${k === 'poll_interval_seconds' ? 'poll_interval' : k === 'offline_after_failures' ? 'offline_after' : k}`), min: lo, max: hi }));
          return;
        }
        body[k] = Math.round(n);
      }
      if (this.newPassword) body.default_password = this.newPassword;
      this.saving = true;
      this.saved = false;
      const r = await api.patch('/api/settings', body);
      this.saving = false;
      if (!r.ok) { toast.error(r.error); return; }
      const { hubs_updated: hubs, hubs_left: left, ...stored } = r.data;
      this.s = stored;
      this.newPassword = '';
      if (hubs) toast.info(t('settings.hubs_updated', { n: hubs }));
      if (left.length) toast.error(t('settings.hubs_left', { names: left.join(', ') }));
      if (stored.default_language !== APP.lang) { setLang(stored.default_language); return; }  // reloads the page
      this.saved = true;
      setTimeout(() => { this.saved = false; }, 2000);
    },
  }));
});
