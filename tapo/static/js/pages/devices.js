document.addEventListener('alpine:init', () => {
  const KIND_LABEL = {
    sensor: 'kind.sensor', motion: 'kind.motion', contact: 'kind.contact', leak: 'kind.leak',
    switch: 'kind.switch', plug: 'kind.plug', bulb: 'kind.bulb', fan: 'kind.fan', strip: 'kind.strip',
    hub: 'kind.hub', button: 'kind.button', unknown: 'kind.unknown',
  };
  const emptyManual = () => ({ name: '', ip: '', username: '', password: '', kind: 'single' });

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
    testingHub: null,
    search: '',

    async refresh() {
      const d = await reloadPage();
      if (d) this.data = d;
    },

    kindLabel(k) { return KIND_LABEL[k] ? t(KIND_LABEL[k]) : k; },

    get filtered() {
      const q = this.search.trim().toLowerCase();
      if (!q) return this.data.devices;
      return this.data.devices.filter(d =>
        [d.custom_name, d.tapo_alias, d.room, d.hub_name, d.device_id]
          .some(v => String(v || '').toLowerCase().includes(q)));
    },

    // ------------------------------------------------------------ devices
    async save(d, patch) {
      this.saving = d.id;
      try {
        const r = await api.patch(`/api/devices/${d.id}`, patch);
        if (!r.ok) toast.error(r.error);
        await this.refresh();
      } finally {
        this.saving = null;
      }
    },
    savePollInterval(d, value) {
      const v = String(value).trim();
      return this.save(d, { poll_interval_seconds: v === '' ? null : Math.max(30, Number(v) || 30) });
    },
    async removeDevice(d) {
      if (!confirm(t('devices.delete_confirm', { name: nameOf(d) }))) return;
      const r = await api.del(`/api/devices/${d.id}`);
      if (!r.ok) { toast.error(r.error); return; }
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
        const r = await api.post('/api/discover', { timeout: 8 });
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
    async importDevice(body) {
      this.importing = body.ip;
      try {
        const r = await api.post('/api/devices/import', body);
        if (!r.ok) { toast.error(r.error); return; }
        this.imported[body.ip] = true;
        setTimeout(() => this.refresh(), 1200);
      } finally {
        this.importing = null;
      }
    },
    addFound(item) {
      if (!item.ip) { toast.error(t('devices.add_failed_no_ip')); return; }
      const body = { ip: item.ip, alias: item.tapo_alias || item.model, kind_hint: item.kind === 'hub' ? 'hub' : 'single' };
      if (item.device_id) body.device_id = item.device_id;
      return this.importDevice(body);
    },
    repairIp(item) {
      if (!item.device_id || !item.ip) return;
      const msg = t('devices.ip_change_confirm', {
        name: item.tapo_alias || item.device_id, old: item.ip_change.old_ip, new: item.ip,
      });
      if (!confirm(msg)) return;
      return this.importDevice({ ip: item.ip, device_id: item.device_id, alias: item.tapo_alias || item.model });
    },

    // ------------------------------------------------------------ manual add
    async manualAdd() {
      this.manualErr = null;
      if (!this.manual.ip.trim()) { this.manualErr = t('devices.ip_required'); return; }
      this.manualBusy = true;
      try {
        const m = this.manual;
        const body = { ip: m.ip.trim(), alias: m.name || undefined, kind_hint: m.kind };
        if (m.username) body.username = m.username;
        if (m.password) body.password = m.password;
        const r = await api.post('/api/devices/import', body);
        if (!r.ok) { this.manualErr = r.error; return; }
        this.manual = emptyManual();
        await this.refresh();
      } finally {
        this.manualBusy = false;
      }
    },

    // ------------------------------------------------------------ hubs
    async toggleHub(h) {
      const r = await api.patch(`/api/hubs/${h.id}`, { enabled: h.enabled ? 0 : 1 });
      if (!r.ok) toast.error(r.error);
      await this.refresh();
    },
    async removeHub(h) {
      const cnt = h.child_count ?? 0;
      const msg = cnt > 0
        ? t('devices.hub_delete_with_children', {
          kind: h.kind === 'hub' ? t('devices.hub_label') : t('devices.device_label'), name: h.name, n: cnt,
        })
        : t('devices.hub_delete', { name: h.name });
      if (!confirm(msg)) return;
      const r = await api.del(`/api/hubs/${h.id}`);
      if (!r.ok) { toast.error(r.error); return; }
      await this.refresh();
    },
    async testHub(h) {
      this.testingHub = h.id;
      try {
        const r = await api.post('/api/discover', { ip: h.ip });
        if (!r.ok) toast.error(r.error);
        else toast.success(h.kind === 'hub' ? t('devices.hub_test_ok_hub') : t('devices.hub_test_ok_device'));
      } finally {
        this.testingHub = null;
      }
    },
  }));
});
