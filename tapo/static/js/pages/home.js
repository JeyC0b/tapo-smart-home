/*
 * Home dashboard: a 12-column grid of device cards, group cards and widgets.
 * Admins can add tiles, drag them around and resize them (desktop); phones get
 * a single column ordered by the desktop layout (top-to-bottom, left-to-right).
 */
document.addEventListener('alpine:init', () => {
  const COLS = 12;
  const ROW_PX = 40;
  const GAP_PX = 8;
  const SENSOR_KINDS = new Set(['sensor', 'motion', 'contact', 'leak']);
  // Spacer and line widgets are slim by design: they may shrink to one row.
  const minHForKind = kind => (kind === 'spacer' || kind === 'line' ? 1 : 2);
  const keyOf = t => `${t.type}:${t.id}`;
  const overlap = (a, b) => !(a.x + a.w <= b.x || b.x + b.w <= a.x || a.y + a.h <= b.y || b.y + b.h <= a.y);
  const GROUP_WIDGET_DEFAULTS = {
    show_title: true, state_display: 'icon', show_meta: true,
    title_size: 'sm', title_align: 'left', title_weight: 'bold', title_color: 'default',
    align: 'center', vertical_align: 'top',
    value_size: '3xl', value_weight: 'bold', value_color: 'default',
  };

  Alpine.data('homePage', () => {
    // Tiles with a position PATCH in flight: a background reload must not snap them back.
    const savingKeys = new Set();
    let timers = [];
    let onResize = null;
    let httpLoader = null;

    return {
      data: pageData(),
      isAdmin: !!APP.isAdmin,
      tiles: [],
      busyGroups: [],
      refreshing: false,
      pickerBusy: false,
      pickerOpen: null,
      editMode: false,
      isMobile: window.innerWidth < 640,
      httpData: {},
      gridEl: null,
      dragKey: null,
      dragOffset: { dx: 0, dy: 0 },
      ghost: { x: 0, y: 0, w: 1, h: 1, visible: false, valid: true },
      resizeKey: null,
      resizeStart: { sx: 0, sy: 0, w: 2, h: 2, x: 0, y: 0, minH: 2 },
      resizeGhost: { x: 0, y: 0, w: 1, h: 1, visible: false, valid: true },

      init() {
        this.rebuildTiles();
        httpLoader = window.WidgetTile && WidgetTile.createHttpLoader
          ? WidgetTile.createHttpLoader(this.httpData, () => this.data.widgets.filter(w => w.on_home && w.kind === 'http'))
          : null;
        if (httpLoader) httpLoader.start();
        // Devices are refreshed by the server poller; the page just re-reads its data.
        timers.push(setInterval(() => {
          if (!document.hidden && !this.dragKey && !this.resizeKey) this.refresh();
        }, 60000));
        onResize = () => { this.isMobile = window.innerWidth < 640; };
        window.addEventListener('resize', onResize);
      },
      destroy() {
        timers.forEach(clearInterval);
        timers = [];
        if (httpLoader) httpLoader.stop();
        window.removeEventListener('resize', onResize);
      },

      async refresh() {
        const d = await reloadPage();
        if (!d) return;
        this.data = d;
        this.rebuildTiles();
        if (httpLoader) httpLoader.sync();
      },
      async refreshNow() {
        if (this.refreshing) return;
        this.refreshing = true;
        try { await this.refresh(); } finally { this.refreshing = false; }
      },

      // ------------------------------------------------------------ tiles
      rebuildTiles() {
        const prev = new Map(this.tiles.map(t => [keyOf(t), t]));
        const ts = [];
        const place = (type, item, minH) => {
          const key = `${type}:${item.id}`;
          const keep = savingKeys.has(key) ? prev.get(key) : undefined;
          ts.push({
            type, id: item.id,
            x: keep ? keep.x : (item.home_x ?? 0),
            y: keep ? keep.y : (item.home_y ?? 0),
            w: keep ? keep.w : Math.max(2, Math.min(COLS, item.home_width ?? 4)),
            h: keep ? keep.h : Math.max(minH, item.home_height ?? (type === 'device' ? 4 : Math.max(minH, 2))),
            device: type === 'device' ? item : undefined,
            widget: type === 'widget' ? item : undefined,
          });
        };
        for (const d of this.data.devices) if ((d.on_home ?? 1) === 1) place('device', d, 2);
        for (const w of this.data.widgets) if (w.on_home) place('widget', w, minHForKind(w.kind));
        this.tiles = ts;
      },
      tileKey: keyOf,
      get mobileTiles() { return [...this.tiles].sort((a, b) => (a.y - b.y) || (a.x - b.x)); },
      isSensor(d) { return !!d && SENSOR_KINDS.has(d.kind); },
      tileStyle(t) { return `grid-column: ${t.x + 1} / span ${t.w}; grid-row: ${t.y + 1} / span ${t.h};`; },
      get gridRows() {
        let maxY = 6;
        for (const t of this.tiles) maxY = Math.max(maxY, t.y + t.h);
        return Math.max(maxY + (this.editMode ? 4 : 0), 6);
      },
      get gridStyle() {
        let s = `grid-template-columns: repeat(${COLS}, minmax(0, 1fr)); grid-auto-rows: ${ROW_PX}px; gap: ${GAP_PX}px;`;
        if (this.editMode) {
          s += ` min-height: ${this.gridRows * (ROW_PX + GAP_PX)}px;`
            + ' background-image: linear-gradient(to right, rgb(148 163 184 / .15) 1px, transparent 1px),'
            + ' linear-gradient(to bottom, rgb(148 163 184 / .15) 1px, transparent 1px);'
            + ` background-size: calc((100% + ${GAP_PX}px) / ${COLS}) ${ROW_PX + GAP_PX}px;`;
        }
        return s;
      },
      ghostStyle(g, x, y) { return `grid-column: ${x + 1} / span ${g.w}; grid-row: ${y + 1} / span ${g.h};`; },

      // ------------------------------------------------------------ groups
      gid(t) { return Number(t.widget && t.widget.config ? t.widget.config.group_id : NaN); },
      groupOf(t) { const id = this.gid(t); return this.data.groups.find(g => g.id === id) || null; },
      groupState(t) { return this.data.groupStates[this.gid(t)] || null; },
      renderAs(t) {
        const g = this.groupOf(t);
        return String((t.widget && t.widget.config && t.widget.config.render_as) || (g && g.config && g.config.render_as) || 'default');
      },
      isCardGroup(t) { const r = this.renderAs(t); return !!this.groupOf(t) && (r === 'bulb' || r === 'plug'); },
      groupBusy(id) { return this.busyGroups.includes(id); },
      async toggleGroup(id) {
        if (this.groupBusy(id)) return;
        this.busyGroups.push(id);
        try {
          const r = await api.post(`/api/groups/${id}/toggle`, {});
          if (!r.ok) toast.error(r.error);
          await this.refresh();
        } finally {
          this.busyGroups = this.busyGroups.filter(x => x !== id);
        }
      },

      // ------------------------------------------------------------ layout helpers
      isPositionFree(x, y, w, h, ignoreKey) {
        const cand = { x, y, w, h };
        return !this.tiles.some(t => keyOf(t) !== ignoreKey && overlap(cand, t));
      },
      findFreeSlot(w, h, ignoreKey) {
        for (let y = 0; y < 200; y++) {
          for (let x = 0; x <= COLS - w; x++) {
            if (this.isPositionFree(x, y, w, h, ignoreKey)) return { x, y };
          }
        }
        return { x: 0, y: 999 };
      },
      async persistPosition(t) {
        const key = keyOf(t);
        savingKeys.add(key);
        const url = t.type === 'device' ? `/api/devices/${t.id}` : `/api/widgets/${t.id}`;
        try {
          const r = await api.patch(url, { home_x: t.x, home_y: t.y, home_width: t.w, home_height: t.h });
          if (!r.ok) toast.error(r.error);
        } finally {
          savingKeys.delete(key);
        }
      },
      async resize(t, dw, dh) {
        const minH = minHForKind(t.widget && t.widget.kind);
        const newW = Math.max(2, Math.min(COLS - t.x, t.w + dw));
        const newH = Math.max(minH, t.h + dh);
        if (newW === t.w && newH === t.h) return;
        if (!this.isPositionFree(t.x, t.y, newW, newH, keyOf(t))) {
          // Would overlap: move the tile to the first slot that fits the new size.
          const slot = this.findFreeSlot(newW, newH, keyOf(t));
          t.x = slot.x;
          t.y = slot.y;
        }
        t.w = newW;
        t.h = newH;
        await this.persistPosition(t);
      },
      async removeFromHome(t) {
        const url = t.type === 'device' ? `/api/devices/${t.id}` : `/api/widgets/${t.id}`;
        const r = await api.patch(url, { on_home: 0 });
        if (!r.ok) toast.error(r.error);
        await this.refresh();
      },
      onTileKey(e, t) {
        if (e.target !== e.currentTarget) return;  // typing in a field inside the tile
        if (e.key === 'Delete' || e.key === 'Backspace') this.removeFromHome(t);
      },

      // ------------------------------------------------------------ drag & drop
      onPointerDown(e, t) {
        if (!this.editMode || this.isMobile || e.button !== 0) return;
        const el = e.currentTarget;
        el.setPointerCapture(e.pointerId);
        const rect = el.getBoundingClientRect();
        this.dragOffset = { dx: e.clientX - rect.left, dy: e.clientY - rect.top };
        this.dragKey = keyOf(t);
        this.ghost = { x: t.x, y: t.y, w: t.w, h: t.h, visible: true, valid: true };
        e.preventDefault();
      },
      onPointerMove(e) {
        if (this.dragKey && this.gridEl) {
          const grid = this.gridEl.getBoundingClientRect();
          const colW = grid.width / COLS;
          let nx = Math.round((e.clientX - grid.left - this.dragOffset.dx) / colW);
          let ny = Math.round((e.clientY - grid.top - this.dragOffset.dy) / (ROW_PX + GAP_PX));
          nx = Math.max(0, Math.min(COLS - this.ghost.w, nx));
          ny = Math.max(0, ny);
          this.ghost.x = nx;
          this.ghost.y = ny;
          this.ghost.valid = this.isPositionFree(nx, ny, this.ghost.w, this.ghost.h, this.dragKey);
        }
        if (this.resizeKey && this.gridEl) {
          const grid = this.gridEl.getBoundingClientRect();
          const colW = grid.width / COLS;
          const s = this.resizeStart;
          const dxCells = Math.round((e.clientX - s.sx) / colW);
          const dyCells = Math.round((e.clientY - s.sy) / (ROW_PX + GAP_PX));
          const newW = Math.max(2, Math.min(COLS - s.x, s.w + dxCells));
          const newH = Math.max(s.minH, s.h + dyCells);
          this.resizeGhost.w = newW;
          this.resizeGhost.h = newH;
          this.resizeGhost.valid = this.isPositionFree(s.x, s.y, newW, newH, this.resizeKey);
        }
      },
      async onPointerUp() {
        if (this.dragKey) {
          const key = this.dragKey;
          const t = this.tiles.find(x => keyOf(x) === key);
          const { valid, x, y } = this.ghost;
          this.dragKey = null;
          this.ghost.visible = false;
          if (t && valid && (t.x !== x || t.y !== y)) {
            t.x = x;
            t.y = y;
            await this.persistPosition(t);
          }
        }
        if (this.resizeKey) {
          const key = this.resizeKey;
          const t = this.tiles.find(x => keyOf(x) === key);
          const { valid, w, h } = this.resizeGhost;
          this.resizeKey = null;
          this.resizeGhost.visible = false;
          if (t && valid && (t.w !== w || t.h !== h)) {
            t.w = w;
            t.h = h;
            await this.persistPosition(t);
          }
        }
      },
      onResizePointerDown(e, t) {
        if (!this.editMode || this.isMobile || e.button !== 0) return;
        e.currentTarget.setPointerCapture(e.pointerId);
        this.resizeKey = keyOf(t);
        this.resizeStart = {
          sx: e.clientX, sy: e.clientY, w: t.w, h: t.h, x: t.x, y: t.y,
          minH: minHForKind(t.widget && t.widget.kind),
        };
        this.resizeGhost = { x: t.x, y: t.y, w: t.w, h: t.h, visible: true, valid: true };
      },

      // ------------------------------------------------------------ pickers
      get availableDevices() { return this.data.devices.filter(d => (d.on_home ?? 1) === 0); },
      get availableWidgets() { return this.data.widgets.filter(w => !w.on_home); },
      get availableGroups() {
        // Groups that do not have their own widget on the home screen yet.
        const onHome = new Set(this.data.widgets
          .filter(w => w.on_home && w.kind === 'group' && w.config && w.config.group_id)
          .map(w => Number(w.config.group_id)));
        return this.data.groups.filter(g => !onHome.has(g.id));
      },
      async addToHome(fn) {
        if (this.pickerBusy) return;
        this.pickerBusy = true;
        try {
          if (await fn()) {
            this.pickerOpen = null;
            await this.refresh();
          }
        } finally {
          this.pickerBusy = false;
        }
      },
      addDeviceToHome(d) {
        return this.addToHome(async () => {
          const slot = this.findFreeSlot(4, 4);
          const r = await api.patch(`/api/devices/${d.id}`, { on_home: 1, home_x: slot.x, home_y: slot.y, home_width: 4, home_height: 4 });
          if (!r.ok) { toast.error(r.error); return false; }
          return true;
        });
      },
      addWidgetToHome(w) {
        return this.addToHome(async () => {
          // A chart needs room for its axes and legend: 6×6 (half the width, ~280 px tall).
          const [cw, ch] = w.kind === 'chart' ? [6, 6] : [4, 4];
          const slot = this.findFreeSlot(cw, ch);
          const r = await api.patch(`/api/widgets/${w.id}`, { on_home: 1, home_x: slot.x, home_y: slot.y, home_width: cw, home_height: ch });
          if (!r.ok) { toast.error(r.error); return false; }
          return true;
        });
      },
      // Adds a group as a pre-filled "group" widget; an existing (hidden) widget
      // for the same group is reused, so no duplicates are created.
      addGroupToHome(g) {
        return this.addToHome(async () => {
          const slot = this.findFreeSlot(4, 4);
          const pos = { home_x: slot.x, home_y: slot.y, home_width: 4, home_height: 4 };
          const existing = this.data.widgets.find(w => w.kind === 'group' && Number(w.config && w.config.group_id) === g.id);
          if (existing) {
            const r = await api.patch(`/api/widgets/${existing.id}`, { on_home: 1, enabled: 1, ...pos });
            if (!r.ok) { toast.error(r.error); return false; }
            return true;
          }
          const r = await api.post('/api/widgets', {
            kind: 'group', title: g.name, config: { group_id: g.id, ...GROUP_WIDGET_DEFAULTS }, enabled: 1, on_home: 1,
          });
          if (!r.ok) { toast.error(r.error); return false; }
          const p = await api.patch(`/api/widgets/${r.data.id}`, pos);
          if (!p.ok) toast.error(p.error);
          return true;
        });
      },
    };
  });
});
