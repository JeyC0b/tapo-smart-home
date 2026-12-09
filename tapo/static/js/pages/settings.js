document.addEventListener('alpine:init', () => {
  Alpine.data('settingsPage', () => ({
    s: { ...pageData().settings },
    passwordSet: !!APP.passwordSet,
    newPassword: '',
    saving: false,
    saved: false,
    adminPwd: '',
    adminPwd2: '',
    adminBusy: false,
    adminMsg: '',

    async changeAdminPassword() {
      this.adminMsg = '';
      if (this.adminPwd.length < 8) { this.adminMsg = t('settings.password_min'); return; }
      if (this.adminPwd !== this.adminPwd2) { this.adminMsg = t('settings.password_mismatch'); return; }
      this.adminBusy = true;
      const r = await api.post('/api/auth', { action: 'change', password: this.adminPwd });
      this.adminBusy = false;
      if (!r.ok) { this.adminMsg = r.error; return; }
      this.adminPwd = '';
      this.adminPwd2 = '';
      this.passwordSet = true;
      this.adminMsg = t('settings.password_changed');
    },

    async disableAdminPassword() {
      if (!confirm(t('settings.disable_password_confirm'))) return;
      this.adminBusy = true;
      const r = await api.post('/api/auth', { action: 'disable' });
      this.adminBusy = false;
      if (!r.ok) { this.adminMsg = r.error; return; }
      this.passwordSet = false;
      this.adminMsg = t('settings.password_disabled');
    },

    async save() {
      this.saving = true;
      this.saved = false;
      const s = this.s;
      const lang = s.default_language === 'cs' ? 'cs' : 'en';
      const body = {
        poll_interval_seconds: Math.max(60, Number(s.poll_interval_seconds) || 60),
        rules_enabled: !!s.rules_enabled,
        offline_after_failures: Math.max(1, Number(s.offline_after_failures) || 1),
        verify_actions: !!s.verify_actions,
        default_username: s.default_username || '',
        log_level: s.log_level || 'info',
        default_language: lang,
        task_retry_minutes: Math.max(0, Number(s.task_retry_minutes) || 0),
        task_revert_retry_minutes: Math.max(0, Number(s.task_revert_retry_minutes) || 0),
        readings_retention_days: Math.min(3650, Math.max(0, Math.round(Number(s.readings_retention_days) || 0))),
        history_retention_days: Math.min(3650, Math.max(0, Math.round(Number(s.history_retention_days) || 0))),
      };
      if (this.newPassword) body.default_password = this.newPassword;
      const r = await api.patch('/api/settings', body);
      this.saving = false;
      if (!r.ok) { toast.error(r.error); return; }
      if (this.newPassword) s.has_default_password = true;
      this.newPassword = '';
      if (lang !== APP.lang) { setLang(lang); return; }  // reloads in the new language
      this.saved = true;
      setTimeout(() => { this.saved = false; }, 2000);
    },
  }));
});
