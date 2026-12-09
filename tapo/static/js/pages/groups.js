document.addEventListener('alpine:init', () => {
  Alpine.data('groupsPage', () => ({
    data: pageData(),
    editing: null,
    busy: false,
    err: '',
    toggling: {},

    async refresh() {
      const d = await reloadPage();
      if (d) this.data = d;
    },

    anyOn(g) { return g.members.some(m => m.state === 1); },
    onCount(g) { return g.members.filter(m => m.state === 1).length; },
    memberLabel(m) { return m.custom_name || m.tapo_alias || `#${m.device_id}`; },

    newGroup() {
      this.err = '';
      this.editing = {
        id: null, name: '', icon: 'bulb', room: '', enabled: 1, device_ids: [],
        render_as: 'default', overlay_icon: 'layers',
      };
    },
    edit(g) {
      this.err = '';
      this.editing = {
        id: g.id, name: g.name, icon: g.icon || 'bulb', room: g.room || '', enabled: g.enabled,
        device_ids: g.members.map(m => m.device_id),
        render_as: (g.config && g.config.render_as) || 'default',
        overlay_icon: (g.config && g.config.overlay_icon) || 'layers',
      };
    },
    toggleDevice(id) {
      const ids = this.editing.device_ids;
      const i = ids.indexOf(id);
      if (i >= 0) ids.splice(i, 1);
      else ids.push(id);
    },

    async save() {
      const e = this.editing;
      if (!e || !e.name.trim() || this.busy) return;
      this.busy = true;
      this.err = '';
      try {
        const body = {
          name: e.name.trim(), icon: e.icon, room: e.room || null, enabled: e.enabled, device_ids: e.device_ids,
          config: { render_as: e.render_as || 'default', overlay_icon: e.overlay_icon || 'layers' },
        };
        let id = e.id;
        if (!id) {
          // Create first (name/icon/room/config), then set members and the rest with the update.
          const r = await api.post('/api/groups', body);
          if (!r.ok) { this.err = r.error; return; }
          id = r.data.id;
        }
        const r2 = await api.patch(`/api/groups/${id}`, body);
        if (!r2.ok) { this.err = r2.error; return; }
        const wasNew = !e.id;
        this.editing = null;
        await this.refresh();
        toast.success(wasNew ? t('groups.created_toast') : t('groups.saved_toast'));
      } finally {
        this.busy = false;
      }
    },
    async del(g) {
      if (!confirm(t('groups.delete_confirm', { name: g.name }))) return;
      const r = await api.del(`/api/groups/${g.id}`);
      if (!r.ok) { toast.error(r.error); return; }
      await this.refresh();
    },
    async toggle(g) {
      if (this.toggling[g.id]) return;
      this.toggling[g.id] = true;
      try {
        const r = await api.post(`/api/groups/${g.id}/toggle`, {});
        if (!r.ok) toast.error(r.error);
        await this.refresh();
      } finally {
        this.toggling[g.id] = false;
      }
    },
  }));
});
