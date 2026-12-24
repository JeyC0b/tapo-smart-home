/*
 * Device and group cards (home page). Each card is a small Alpine component
 * that receives *getter functions* for its data, so it always reads the
 * latest page data after a refresh while keeping its own UI state (open
 * panel, slider values).
 *
 * Both dispatch a bubbling `changed` event after a command; the page reloads its
 * data and passes the promise to `detail.wait`, so the control stays busy until it
 * shows the new state.
 */
(() => {
  'use strict';

  const PALETTE = [
    '#ff0000', '#ff7f00', '#ffff00', '#7fff00', '#00ff00', '#00ff7f',
    '#00ffff', '#007fff', '#0000ff', '#7f00ff', '#ff00ff', '#ff007f',
    '#ffffff', '#ffd6a5', '#ffadad',
  ];
  // A lamp shows a colour, a white temperature or an effect: the newest choice replaces the others.
  const MODES = ['hsv', 'color_temp', 'effect'];

  const validHsv = v => {
    const p = parseHsv(v);
    return p && p.length === 3 && p.every(n => !isNaN(n)) ? p : null;
  };

  /** Merge objects keeping getters live (object spread would copy their current values). */
  const mix = (...parts) =>
    Object.defineProperties({}, Object.assign({}, ...parts.map(p => Object.getOwnPropertyDescriptors(p))));

  /** What device and group cards share. The card provides `base` (its API URL), `lightCaps`, `countdowns` and `seed()`. */
  const cardMixin = () => ({
    busyKind: null,
    queued: null,
    panel: 'none',
    PALETTE,
    bri: 80,
    ctemp: 4000,
    pickerHex: '#ffffff',
    effect: 'Off',
    cdMins: 15,
    cdAction: 'off',

    get busy() { return this.busyKind !== null; },
    get hasLight() { const c = this.lightCaps; return !!(c.brightness || c.color || c.color_temp); },
    get ctRange() { return (this.lightCaps.color_temp && this.lightCaps.color_temp.range) || [2500, 6500]; },
    get effects() { return ((this.lightCaps.light_effect && this.lightCaps.light_effect.list) || []).filter(e => e !== 'Off'); },

    init() { this.seed(); },
    /** Panels open with the current values; while one is open a refresh never moves its sliders. */
    togglePanel(p) {
      if (this.panel !== p) this.seed();
      this.panel = this.panel === p ? 'none' : p;
    },
    seedLight(brightness, colorTemp, hsv, effect) {
      this.bri = brightness || 80;
      const [lo, hi] = this.ctRange;
      // A coloured lamp reports white temperature 0.
      this.ctemp = colorTemp ? Math.min(hi, Math.max(lo, colorTemp)) : Math.round((lo + hi) / 200) * 100;
      this.pickerHex = hsv ? hsvToHex(hsv[0], hsv[1], 100) : '#ffffff';
      this.effect = this.effects.includes(effect) ? effect : 'Off';
    },

    async call(url, body, kind, method = 'post') {
      if (this.busyKind) {
        // The slider went on while its last value is still being sent: the newest one follows.
        if (kind === 'light' || kind === 'fan') {
          const merged = { ...(this.queued ? this.queued.body : {}), ...body };
          const mode = MODES.find(m => m in body);
          if (mode) for (const m of MODES) if (m !== mode) delete merged[m];
          this.queued = { url, body: merged, kind };
        }
        return null;
      }
      this.busyKind = kind;
      let r;
      try {
        r = await api[method](url, body);
        if (!r.ok) toast.error(r.error);
        else if (r.data && r.data.failed > 0) {
          toast.error(t('errors.group_partial', { failed: r.data.failed, total: r.data.total, names: (r.data.failed_names || []).join(', ') }));
        }
        const waits = [];
        this.$dispatch('changed', { wait: p => waits.push(p) });
        await Promise.all(waits);
        if (!r.ok && !this.queued) this.seed();  // show what is really set
      } finally {
        this.busyKind = null;
      }
      const next = this.queued;
      this.queued = null;
      return next ? this.call(next.url, next.body, next.kind) : r;
    },

    applyLight(p) { return this.call(`${this.base}/light`, p, 'light'); },
    applyColorFromPicker() {
      const [h, s] = hexToHsv(this.pickerHex);
      return this.applyLight({ hsv: [h, s, Number(this.bri)] });  // V = brightness slider
    },
    pickColor(col) {
      this.pickerHex = col;
      return this.applyColorFromPicker();
    },

    // ---- countdown
    countdownShort(c) {
      const action = c.action === 'toggle' ? t('device_card.act_toggle') : t(`common.${c.action}_short`);
      return t('device_card.countdown', { action, time: fmtWhen(c.run_at) });
    },
    countdownText(c) { return t('device_card.countdown', { action: t(`device_card.act_${c.action}`), time: fmtWhen(c.run_at) }); },
    async startCountdown(extra) {
      const mins = Number(this.cdMins);
      if (!(mins > 0)) { toast.error(t('errors.countdown_minutes')); return; }
      const r = await this.call(`${this.base}/countdown`, { seconds: mins * 60, action: this.cdAction, ...extra }, 'countdown');
      if (!r || !r.ok) return;  // the panel stays open
      toast.success(t('device_card.countdown_set', { action: t(`device_card.act_${r.data.action}`), time: fmtWhen(r.data.run_at) }));
      this.panel = 'none';
    },
    cancelCountdown(c) { return this.call(`${this.base}/countdown?task=${c.id}`, undefined, 'cancel', 'del'); },
  });

  document.addEventListener('alpine:init', () => {
    Alpine.data('deviceCard', getDevice => mix(cardMixin(), {
      cdNative: false,
      fanSpeed: 1,

      get device() { return getDevice() || {}; },
      get base() { return `/api/devices/${this.device.id}`; },
      get caps() { return this.device.capabilities || {}; },
      get lightCaps() { return this.caps; },
      get countdowns() { return this.device.countdowns || []; },
      get name() { return nameOf(this.device); },
      get isMomentary() { return !!this.device.is_momentary || !!this.caps.is_momentary; },
      // Per-device gate: guests can be locked out of a device in /devices.
      get canControl() { return !!APP.isAdmin || this.device.guest_control !== 0; },

      seed() {
        const d = this.device;
        this.seedLight(d.brightness, d.color_temp, validHsv(d.hsv), this.caps.light_effect && this.caps.light_effect.current);
        this.fanSpeed = d.fan_speed ?? 1;
      },
      toggle() { return this.call(`${this.base}/state`, { on: !this.device.state }, 'toggle'); },
      applyCountdown() { return this.startCountdown({ native: this.cdNative }); },
      applyFan() { return this.call(`${this.base}/fan`, { speed: Number(this.fanSpeed) }, 'fan'); },
    }));

    /*
     * A device group shown as one device (group config render_as = bulb/plug).
     * Actions fan out to the members through /api/groups/:id/*.
     */
    Alpine.data('groupCard', (getGroup, getDevices, getState, getAppearance) => mix(cardMixin(), {
      get group() { return getGroup() || { members: [] }; },
      get base() { return `/api/groups/${this.group.id}`; },
      get appearance() { return getAppearance() === 'plug' ? 'plug' : 'bulb'; },
      get groupState() { return getState() || null; },
      get countdowns() { return this.group.countdowns || []; },
      get members() {
        const ids = this.group.members || [];
        return (getDevices() || []).filter(d => ids.includes(d.id));
      },
      get anyOnline() { return this.members.some(m => m.online); },
      get offlineCount() { return this.members.filter(m => !m.online).length; },
      // Guests can control the group only if every member allows it (groups_api._members).
      get canControl() { return !!APP.isAdmin || this.members.every(m => m.guest_control !== 0); },
      get isOn() { return !!(this.groupState && this.groupState.any_on); },
      get lightCaps() {
        const out = { brightness: false, color: false, color_temp: false, light_effect: null };
        for (const m of this.members) {
          const c = m.capabilities || {};
          for (const k of Object.keys(out)) if (c[k]) out[k] = c[k];
        }
        return out;
      },
      get iconClass() {
        if (!this.isOn) return 'text-slate-500';
        return this.appearance === 'bulb' ? 'text-amber-400' : 'text-emerald-500';
      },
      get overlay() { return (this.group.config && this.group.config.overlay_icon) || 'layers'; },

      seed() {
        const avg = key => {
          const v = this.members.map(m => m[key]).filter(x => typeof x === 'number' && x > 0);
          return v.length ? Math.round(v.reduce((a, c) => a + c, 0) / v.length) : null;
        };
        const coloured = this.members.find(m => validHsv(m.hsv));
        const running = new Set(this.members.map(m => m.capabilities && m.capabilities.light_effect && m.capabilities.light_effect.current).filter(Boolean));
        // Lamps that do not know the effect (or did not take it) say "Off"; it must be possible to end it here all the same.
        this.seedLight(avg('brightness'), avg('color_temp'), coloured ? validHsv(coloured.hsv) : null,
          [...running].find(e => this.effects.includes(e)));
      },
      /** If anything is on, everything goes off; otherwise everything goes on. The server gets what the card shows. */
      toggle() { return this.call(`${this.base}/toggle`, { on: !this.isOn }, 'toggle'); },
      applyCountdown() { return this.startCountdown({}); },
    }));
  });
})();
