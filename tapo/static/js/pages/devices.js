document.addEventListener('alpine:init', () => {
  const emptyManual = () => ({ name: '', ip: '', username: '', password: '' });

  Alpine.data('devicesPage', () => ({
    data: pageData(),
    saving: null,
    polling: false,
    scanning: false,
    scanResult: null,
    scanErr: null,
    importing: null,
    imported: {},
    manual: emptyManual(),
    manualErr: null,
    manualBusy: false,
    hubBusy: {},         // connection id → a request is running for it
    hubEdit: null,       // {id, name, ip, username, password, poll_interval_seconds}
    hubErr: '',
    search: '',

    async refresh() {
      const d = await reloadPage();
      if (d) this.data = d;
    },

    get filtered() {
      const q = this.search.trim().toLowerCase();
      if (!q) return this.data.devices;
      return this.data.devices.filter(d =>
        [d.custom_name, d.tapo_alias, d.room, d.hub_name, d.device_id, d.model, kindLabel(d.kind)]
          .some(v => String(v || '').toLowerCase().includes(q)));
    },

    // ------------------------------------------------------------ devices
    async save(d, patch) {
      this.saving = d.id;
      try {
        const r = await api.patch(`/api/devices/${d.id}`, patch);
        if (!r.ok) { toast.error(r.error); await this.refresh(); return; }
        // Take over what was stored. Reloading the page data would wipe the field being typed in now.
        for (const k of Object.keys(patch)) d[k] = r.data[k];
      } finally {
        this.saving = null;
      }
    },
    savePollInterval(d, value) {
      const v = String(value).trim();
      return this.save(d, { poll_interval_seconds: v === '' ? null : Number(v) });
    },
    /** What else is lost with it, as a sentence for the confirmation. */
    async usageText(url) {
      const r = await api.get(url);
      if (!r.ok || !r.data) return '';
      const { rules, timers, groups } = r.data;
      const parts = [];
      if (rules.length) parts.push(t('devices.used_rules', { names: rules.join(', ') }));
      if (timers) parts.push(t('devices.used_timers', { n: timers }));
      if (groups.length) parts.push(t('devices.used_groups', { names: groups.join(', ') }));
      return parts.length ? `\n\n${t('devices.used_title')}\n• ${parts.join('\n• ')}` : '';
    },
    reportDeleted(r) {
      const { disabled_rules: off = [], deleted_rules: gone = [] } = r.data || {};
      if (off.length) toast.info(t('devices.rules_switched_off', { names: off.join(', ') }));
      if (gone.length) toast.info(t('devices.rules_deleted', { names: gone.join(', ') }));
    },
    async removeDevice(d) {
      const used = await this.usageText(`/api/devices/${d.id}/usage`);
      const back = d.online && !d.excluded ? `\n\n${t('devices.delete_comes_back')}` : '';
      if (!confirm(t('devices.delete_confirm', { name: nameOf(d) }) + used + back)) return;
      const r = await api.del(`/api/devices/${d.id}`);
      if (!r.ok) { toast.error(r.error); return; }
      this.reportDeleted(r);
      await this.refresh();
    },
    async pollNow() {
      // A full poll of every hub takes a while: keep the button disabled meanwhile.
      if (this.polling) return;
      this.polling = true;
      try {
        const r = await api.post('/api/poll');
        if (!r.ok) { toast.error(r.error); return; }
        await this.refresh();
        const failed = r.data.failed || [];
        if (failed.length) toast.error(t('devices.poll_failed', { n: failed.length, total: r.data.hubs, names: failed.join(', ') }));
        else toast.success(t('devices.poll_ok'));
      } finally {
        this.polling = false;
      }
    },

    // ------------------------------------------------------------ network scan
    async scanNetwork() {
      this.scanning = true;
      this.scanErr = null;
      this.scanResult = null;
      this.imported = {};
      try {
        const r = await api.post('/api/discover');
        if (!r.ok) { this.scanErr = r.error; return; }
        this.scanResult = r.data;
      } finally {
        this.scanning = false;
      }
    },
    scanSummary() {
      const r = this.scanResult || {};
      const found = (r.found || []).length;
      const rec = (r.recovered || []).length;
      return `(${found}${rec ? t('devices.found_count_recovered', { n: rec }) : ''})`;
    },
    /** Shared by the scan and the manual form. Returns the error text, or null when it was added. */
    async importDevice(body) {
      this.importing = body.ip;
      try {
        const r = await api.post('/api/devices/import', body);
        if (!r.ok) return r.error;
        this.imported[body.ip] = true;
        await this.refresh();
        return null;
      } finally {
        this.importing = null;
      }
    },
    async addFound(item) {
      const err = await this.importDevice({ ip: item.ip });
      if (err) toast.error(err);
    },
    async repairIp(item) {
      const msg = t('devices.ip_change_confirm', {
        name: item.tapo_alias || item.device_id, old: item.ip_change.old_ip || '—', new: item.ip,
      });
      if (confirm(msg)) await this.addFound(item);
    },

    // ------------------------------------------------------------ manual add
    async manualAdd() {
      this.manualErr = null;
      const m = this.manual;
      if (!m.ip.trim()) { this.manualErr = t('devices.ip_required'); return; }
      this.manualBusy = true;
      try {
        const body = { ip: m.ip.trim() };
        for (const k of ['name', 'username', 'password']) if (m[k]) body[k] = m[k];
        this.manualErr = await this.importDevice(body);
        if (this.manualErr) return;
        this.manual = emptyManual();
        toast.success(t('devices.added_toast'));
      } finally {
        this.manualBusy = false;
      }
    },

    // ------------------------------------------------------------ hubs
    // Requests for several connections can run at the same time: the messages name theirs.
    async withHub(h, fn) {
      if (this.hubBusy[h.id]) return;
      this.hubBusy[h.id] = true;
      try { await fn(); } finally { this.hubBusy[h.id] = false; }
    },
    toggleHub(h) {
      return this.withHub(h, async () => {
        const r = await api.patch(`/api/hubs/${h.id}`, { enabled: h.enabled ? 0 : 1 });
        if (!r.ok) toast.error(`${h.name}: ${r.error}`);
        await this.refresh();
      });
    },
    async removeHub(h) {
      const cnt = h.child_count ?? 0;
      const used = cnt > 0 ? await this.usageText(`/api/hubs/${h.id}/usage`) : '';
      const msg = cnt > 0 ? t('devices.hub_delete_with_children', { name: h.name, n: cnt }) : t('devices.hub_delete', { name: h.name });
      if (!confirm(msg + used)) return;
      await this.withHub(h, async () => {
        const r = await api.del(`/api/hubs/${h.id}`);
        if (!r.ok) { toast.error(`${h.name}: ${r.error}`); return; }
        this.reportDeleted(r);
        await this.refresh();
      });
    },
    testHub(h) {
      return this.withHub(h, async () => {
        const r = await api.post(`/api/hubs/${h.id}/test`);
        if (!r.ok) toast.error(`${h.name}: ${r.error}`);
        else toast.success(`${h.name}: ${t('devices.hub_test_ok', { n: r.data.devices })}`);
        await this.refresh();
      });
    },
    editHub(h) {
      this.hubErr = '';
      this.hubEdit = { id: h.id, name: h.name, ip: h.ip, username: h.username, password: '', poll_interval_seconds: h.poll_interval_seconds ?? '' };
    },
    saveHub() {
      const e = this.hubEdit;
      return this.withHub(e, async () => {
        this.hubErr = '';
        const body = { name: e.name, ip: e.ip, username: e.username, poll_interval_seconds: e.poll_interval_seconds };
        if (e.password) body.password = e.password;
        const r = await api.patch(`/api/hubs/${e.id}`, body);
        const open = this.hubEdit === e;  // meanwhile the form of another connection may have been opened
        if (!r.ok) { if (open) this.hubErr = r.error; else toast.error(`${e.name}: ${r.error}`); return; }
        if (open) this.hubEdit = null;
        await this.refresh();
      });
    },
  }));
});
