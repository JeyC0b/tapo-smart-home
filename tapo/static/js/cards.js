/*
 * Device and group cards (home page). Each card is a small Alpine component
 * that receives *getter functions* for its data, so it always reads the
 * latest page data after a refresh while keeping its own UI state (open
 * panel, slider values) like the Svelte components did.
 *
 * Both dispatch a bubbling `changed` event after a command; the page listens
 * for it and reloads its data.
 */
(() => {
  'use strict';

  const PALETTE = [
    '#ff0000', '#ff7f00', '#ffff00', '#7fff00', '#00ff00', '#00ff7f',
    '#00ffff', '#007fff', '#0000ff', '#7f00ff', '#ff00ff', '#ff007f',
    '#ffffff', '#ffd6a5', '#ffadad',
  ];

  const validHsv = v => {
    const p = parseHsv(v);
    return p && p.length === 3 && p.every(n => !isNaN(n)) ? p : null;
  };

  /** Merge objects keeping getters live (object spread would copy their current values). */
  const mix = (...parts) =>
    Object.defineProperties({}, Object.assign({}, ...parts.map(p => Object.getOwnPropertyDescriptors(p))));

  /** Shared command plumbing: one busy marker at the control that was clicked. */
  const commandMixin = () => ({
    busyKind: null,
    panel: 'none',
    PALETTE,
    get busy() { return this.busyKind !== null; },
    togglePanel(p) { this.panel = this.panel === p ? 'none' : p; },
    async call(url, body, kind) {
      if (this.busyKind) return;
      this.busyKind = kind;
      try {
        const r = await api.post(url, body);
        if (!r.ok) toast.error(r.error);
        this.$dispatch('changed');
      } finally {
        this.busyKind = null;
      }
    },
  });

  document.addEventListener('alpine:init', () => {
    Alpine.data('deviceCard', getDevice => mix(commandMixin(), {
      bri: 80,
      ctemp: 4000,
      pickerHex: '#ff0000',
      cdMins: 15,
      cdAction: 'off',
      cdNative: false,
      fanSpeed: 1,

      get device() { return getDevice() || {}; },
      get caps() { return this.device.capabilities || {}; },
      get name() { return nameOf(this.device); },
      get isMomentary() { return !!this.device.is_momentary || !!this.caps.is_momentary; },
      // Per-device gate: guests can be locked out of a device in /devices.
      get canControl() { return !!APP.isAdmin || this.device.guest_control !== 0; },
      get lightCaps() { return this.caps; },
      get hasLight() { return !!(this.caps.brightness || this.caps.color || this.caps.color_temp); },
      get ctRange() { return (this.caps.color_temp && this.caps.color_temp.range) || [2500, 6500]; },
      get effects() { return (this.caps.light_effect && this.caps.light_effect.list) || []; },

      init() {
        // Seed the controls once; later refreshes must not reset a slider mid-adjustment.
        const d = this.device;
        this.bri = d.brightness ?? 80;
        this.ctemp = d.color_temp ?? 4000;
        const hsv = validHsv(d.hsv) || [0, 100, 100];
        this.pickerHex = hsvToHex(hsv[0], hsv[1], hsv[2]);
        this.fanSpeed = d.fan_speed ?? 1;
      },

      toggle() {
        return this.call(`/api/devices/${this.device.id}/state`, { on: !this.device.state }, 'toggle');
      },
      applyLight(p) { return this.call(`/api/devices/${this.device.id}/light`, p, 'light'); },
      applyColorFromPicker() {
        const [h, s] = hexToHsv(this.pickerHex);
        return this.applyLight({ hsv: [h, s, Number(this.bri)] });  // V = current brightness
      },
      pickColor(col) {
        this.pickerHex = col;
        return this.applyColorFromPicker();
      },
      async applyCountdown() {
        await this.call(`/api/devices/${this.device.id}/countdown`, {
          seconds: Number(this.cdMins) * 60, action: this.cdAction, native: this.cdNative,
        }, 'countdown');
        this.panel = 'none';
      },
      applyFan() { return this.call(`/api/devices/${this.device.id}/fan`, { speed: Number(this.fanSpeed) }, 'fan'); },
    }));

    /*
     * A device group shown as one device (group config render_as = bulb/plug).
     * Actions fan out to the members through /api/groups/:id/*.
     */
    Alpine.data('groupCard', (getGroup, getDevices, getState, getAppearance) => mix(commandMixin(), {
      bri: 80,
      ctemp: 4000,
      pickerHex: '#ffffff',
      cdMins: 15,
      cdAction: 'off',

      get group() { return getGroup() || { members: [] }; },
      get appearance() { return getAppearance() === 'plug' ? 'plug' : 'bulb'; },
      get groupState() { return getState() || null; },
      get members() {
        const ids = this.group.members || [];
        return (getDevices() || []).filter(d => ids.includes(d.id));
      },
      get anyOnline() { return this.members.some(m => m.online); },
      // Guests can control the group only if every member allows guest control.
      get canControl() { return !!APP.isAdmin || this.members.every(m => m.guest_control !== 0); },
      get isOn() { return !!(this.groupState && this.groupState.any_on); },
      get capsUnion() {
        let brightness = false, color = false, color_temp = false, light_effect = null;
        for (const m of this.members) {
          const c = m.capabilities || {};
          if (c.brightness) brightness = c.brightness;
          if (c.color) color = c.color;
          if (c.color_temp) color_temp = c.color_temp;
          if (c.light_effect) light_effect = c.light_effect;
        }
        return { brightness, color, color_temp, light_effect };
      },
      get lightCaps() { return this.capsUnion; },
      get hasLight() { const c = this.capsUnion; return !!(c.brightness || c.color || c.color_temp); },
      get ctRange() { return (this.capsUnion.color_temp && this.capsUnion.color_temp.range) || [2500, 6500]; },
      get effects() { return (this.capsUnion.light_effect && this.capsUnion.light_effect.list) || []; },
      get iconClass() {
        if (!this.isOn) return 'text-slate-500';
        return this.appearance === 'bulb' ? 'text-amber-400' : 'text-emerald-500';
      },

      init() {
        // Seed once from the members' average (see deviceCard.init).
        const avg = key => {
          const v = this.members.map(m => m[key]).filter(x => typeof x === 'number');
          return v.length ? Math.round(v.reduce((a, c) => a + c, 0) / v.length) : null;
        };
        this.bri = avg('brightness') ?? 80;
        this.ctemp = avg('color_temp') ?? 4000;
        const m0 = this.members.find(m => validHsv(m.hsv));
        const hsv = m0 ? validHsv(m0.hsv) : null;
        this.pickerHex = hsv ? hsvToHex(hsv[0], hsv[1], hsv[2]) : '#ffffff';
      },

      toggle() {
        // If anything is on, turn everything off; otherwise turn everything on.
        return this.call(`/api/groups/${this.group.id}/toggle`, { on: !this.isOn }, 'toggle');
      },
      applyLight(p) { return this.call(`/api/groups/${this.group.id}/light`, p, 'light'); },
      applyColorFromPicker() {
        const [h, s] = hexToHsv(this.pickerHex);
        return this.applyLight({ hsv: [h, s, Number(this.bri)] });
      },
      pickColor(col) {
        this.pickerHex = col;
        return this.applyColorFromPicker();
      },
      async applyCountdown() {
        await this.call(`/api/groups/${this.group.id}/countdown`, {
          seconds: Number(this.cdMins) * 60, action: this.cdAction,
        }, 'countdown');
        this.panel = 'none';
      },
    }));
  });
})();
