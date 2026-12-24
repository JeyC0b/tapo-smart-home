document.addEventListener('alpine:init', () => {
  let seq = 0;  // number of the newest request; the user's own choice always wins over the timer
  Alpine.data('logsPage', () => ({
    data: pageData(),
    autoRefresh: true,
    loading: false,
    expanded: {},
    level: '',
    source: '',
    qStr: '',
    pageSize: 100,
    _timer: null,
    _onPop: null,

    init() {
      this.syncForm();
      this._timer = setInterval(() => {
        if (this.autoRefresh && !document.hidden && !this.loading) this.refresh();
      }, 5000);
      this._onPop = () => this.refresh(true);
      window.addEventListener('popstate', this._onPop);
    },
    destroy() {
      clearInterval(this._timer);
      window.removeEventListener('popstate', this._onPop);
    },

    syncForm() {
      const f = this.data.filters || {};
      this.level = f.level || '';
      this.source = f.source || '';
      this.qStr = f.q || '';
      this.pageSize = this.data.pageSize || 100;
    },

    async refresh(syncForm = false) {
      const my = ++seq;
      this.loading = true;
      try {
        const d = await reloadPage();
        if (d && my === seq) {
          this.data = d;
          if (syncForm) this.syncForm();
        }
      } finally {
        if (my === seq) this.loading = false;
      }
    },

    levelClass(l) {
      return l === 'error' ? 'badge-err' : l === 'warn' ? 'badge-warn' : l === 'info' ? 'badge-on' : 'badge-off';
    },

    get pages() {
      const { totalPages, page } = this.data;
      const out = [];
      for (let p = 1; p <= totalPages; p++) {
        if (p === 1 || p === totalPages || Math.abs(p - page) <= 2) out.push(p);
      }
      return out;
    },

    buildUrl(page) {
      const u = new URL(location.href);
      u.searchParams.delete('_data');
      const set = (k, v) => (v === '' || v == null ? u.searchParams.delete(k) : u.searchParams.set(k, String(v)));
      set('page', page === 1 ? '' : page);
      set('size', Number(this.pageSize) === 100 ? '' : this.pageSize);
      set('level', this.level);
      set('source', this.source);
      set('q', this.qStr.trim());
      return u.pathname + u.search;
    },
    async navigate(url) {
      history.pushState({}, '', url);
      this.expanded = {};
      await this.refresh();
    },
    applyFilters() { return this.navigate(this.buildUrl(1)); },
    gotoPage(p) { return this.navigate(this.buildUrl(p)); },
    resetFilters() {
      this.level = '';
      this.source = '';
      this.qStr = '';
      this.pageSize = 100;
      return this.navigate('/logs');
    },

    toggleMeta(id) { this.expanded[id] = !this.expanded[id]; },
    fmtMeta(m) {
      if (m == null) return '';
      if (typeof m === 'string') {
        try { return JSON.stringify(JSON.parse(m), null, 2); } catch { return m; }
      }
      try { return JSON.stringify(m, null, 2); } catch { return String(m); }
    },
  }));
});
