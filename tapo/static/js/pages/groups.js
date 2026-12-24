document.addEventListener('alpine:init', () => {
  Alpine.data('groupsPage', () => {
    let timer = null;
    let stopReturn = null;

    return {
      data: pageData(),
      editing: null,
      busy: false,
      err: '',
      toggling: {},

      init() {
        // Other people, rules and timers switch the lamps too.
        const refresh = () => { if (!document.hidden && !this.editing) this.refresh(); };
        timer = setInterval(refresh, 60000);
        stopReturn = onReturn(refresh);
      },
      destroy() {
        clearInterval(timer);
        if (stopReturn) stopReturn();
      },
      async refresh() {
        const d = await reloadPage();
        if (d) this.data = d;
      },

      isLit(m) { return m.state === 1 && !!m.online; },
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
          const r = e.id ? await api.patch(`/api/groups/${e.id}`, body) : await api.post('/api/groups', body);
          if (!r.ok) { this.err = r.error; return; }
          this.editing = null;
          await this.refresh();
          toast.success(e.id ? t('groups.saved_toast') : t('groups.created_toast'));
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
          const r = await api.post(`/api/groups/${g.id}/toggle`, { on: !g.counts.any_on });
          if (!r.ok) toast.error(r.error);
          else if (r.data.failed > 0) toast.error(t('errors.group_partial', { failed: r.data.failed, total: r.data.total, names: r.data.failed_names.join(', ') }));
          await this.refresh();
        } finally {
          this.toggling[g.id] = false;
        }
      },
    };
  });
});
