/**
 * Lightweight ERA5 wind-flow overlay. Canvas particles (or static arrows
 * when the user prefers reduced motion). No third-party animation library.
 *
 * Grid convention: u eastward, v northward, m/s. Meteorological 'from'
 * direction is atan2(-u, -v).
 */
(function (global) {
  "use strict";

  var MAX_PARTICLES = 240;
  var SPEED_SCALE = 16; /* pixels per second at 1 m/s, then multiplied by resolution factor */

  function prefersReduced() {
    return !!(window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches);
  }

  function sample(grid, lon, lat) {
    if (!grid) return null;
    var nx = grid.nx, ny = grid.ny;
    if (!nx || !ny) return null;
    var fx = (lon - grid.west) / (grid.east - grid.west) * (nx - 1);
    var fy = (grid.north - lat) / (grid.north - grid.south) * (ny - 1);
    if (!isFinite(fx) || !isFinite(fy)) return null;
    var c0 = Math.floor(fx), r0 = Math.floor(fy);
    if (c0 < 0 || r0 < 0 || c0 >= nx - 1 || r0 >= ny - 1) {
      var ci = Math.max(0, Math.min(nx - 1, Math.round(fx)));
      var ri = Math.max(0, Math.min(ny - 1, Math.round(fy)));
      var u = cell(grid.u, ri, ci, nx), v = cell(grid.v, ri, ci, nx);
      if (u == null || v == null) return null;
      return { u: u, v: v, s: Math.sqrt(u * u + v * v) };
    }
    var a = fx - c0, b = fy - r0;
    function bilinear(key) {
      var q11 = cell(grid[key], r0, c0, nx), q21 = cell(grid[key], r0, c0 + 1, nx);
      var q12 = cell(grid[key], r0 + 1, c0, nx), q22 = cell(grid[key], r0 + 1, c0 + 1, nx);
      if (q11 == null || q21 == null || q12 == null || q22 == null) return null;
      return q11 * (1 - a) * (1 - b) + q21 * a * (1 - b) + q12 * (1 - a) * b + q22 * a * b;
    }
    var u = bilinear("u"), v = bilinear("v");
    if (u == null || v == null) return null;
    return { u: u, v: v, s: Math.sqrt(u * u + v * v) };
  }

  function cell(arr, r, c, nx) {
    if (!arr) return null;
    var v = Array.isArray(arr[0]) ? (arr[r] && arr[r][c]) : arr[r * nx + c];
    if (v == null || v !== v) return null;
    return Number(v);
  }

  function WindFlow(opts) {
    this.map = opts.map;
    this.canvas = opts.canvas;
    this.legend = opts.legend;
    this.grid = null;
    this.meta = null;
    this.enabled = false;
    this.particles = [];
    this._raf = 0;
    this._last = 0;
    this._onView = this.redraw.bind(this, true);
    this._reduced = prefersReduced();
    this.palette = "optical";
    var self = this;
    if (window.matchMedia) {
      var mq = window.matchMedia("(prefers-reduced-motion: reduce)");
      var h = function () { self._reduced = prefersReduced(); if (self.enabled) self.redraw(true); };
      if (mq.addEventListener) mq.addEventListener("change", h);
      else if (mq.addListener) mq.addListener(h);
    }
  }

  WindFlow.prototype.load = function (url) {
    var self = this;
    this.grid = null;
    this.meta = null;
    this.particles = [];
    if (!url) { this.redraw(true); return Promise.resolve(); }
    return fetch(url, { cache: "no-cache" }).then(function (res) {
      if (!res.ok) throw new Error("wind " + res.status);
      return res.json();
    }).then(function (data) {
      self.meta = data;
      self.grid = data.grid || data;
      if (self.enabled) self.seed();
      self.redraw(true);
    }).catch(function () {
      self.grid = null;
      self.redraw(true);
    });
  };

  WindFlow.prototype.setPalette = function (mode) {
    this.palette = mode === "radar" ? "radar" : "optical";
    if (this.enabled) this.redraw(true);
  };

  WindFlow.prototype.setEnabled = function (on) {
    this.enabled = !!on;
    if (this.legend) this.legend.hidden = !this.enabled || !this.grid;
    if (this.enabled && this.grid) {
      this.seed();
      this._last = 0;
      this.loop();
      this.map.getView().on("change:center", this._onView);
      this.map.getView().on("change:resolution", this._onView);
    } else {
      this.stop();
      this.redraw(true);
    }
  };

  WindFlow.prototype.stop = function () {
    if (this._raf) cancelAnimationFrame(this._raf);
    this._raf = 0;
    try {
      this.map.getView().un("change:center", this._onView);
      this.map.getView().un("change:resolution", this._onView);
    } catch (e) {}
  };

  WindFlow.prototype.seed = function () {
    var size = this.map.getSize();
    if (!size) return;
    var n = this._reduced ? 0 : Math.min(MAX_PARTICLES, Math.round((size[0] * size[1]) / 4800));
    this.particles = [];
    for (var i = 0; i < n; i++) this.particles.push(this.spawn(size, true));
  };

  WindFlow.prototype.spawn = function (size, anywhere) {
    var x = Math.random() * size[0];
    var y = anywhere ? Math.random() * size[1] : Math.random() * size[1];
    return { x: x, y: y, age: anywhere ? Math.random() * 80 : 0, life: 80 + Math.random() * 80 };
  };

  WindFlow.prototype.screenToLonLat = function (x, y) {
    var coord = this.map.getCoordinateFromPixel([x, y]);
    if (!coord) return null;
    return ol.proj.toLonLat(coord, "EPSG:3857");
  };

  WindFlow.prototype.loop = function () {
    var self = this;
    if (this._raf) cancelAnimationFrame(this._raf);
    if (this._reduced) { this.redraw(true); return; }
    function frame(t) {
      self._raf = requestAnimationFrame(frame);
      if (!self.enabled) return;
      if (!self.particles.length) self.seed();
      var dt = self._last ? Math.min(0.05, (t - self._last) / 1000) : 0.016;
      self._last = t;
      self.step(dt);
      self.redraw(false);
    }
    this._raf = requestAnimationFrame(frame);
  };

  WindFlow.prototype.step = function (dt) {
    var size = this.map.getSize();
    if (!size || !this.grid) return;
    for (var i = 0; i < this.particles.length; i++) {
      var p = this.particles[i];
      p.age += dt * 30;
      var ll = this.screenToLonLat(p.x, p.y);
      var w = ll && sample(this.grid, ll[0], ll[1]);
      if (!w || p.age > p.life || p.x < -20 || p.y < -20 || p.x > size[0] + 20 || p.y > size[1] + 20) {
        this.particles[i] = this.spawn(size, false);
        continue;
      }
      /* u,v in m/s → screen px. At ~26°N, 1 px at typical view is tens of metres; scale visually. */
      var res = this.map.getView().getResolution() || 200;
      var pxPerMs = SPEED_SCALE * (80 / Math.max(res, 40)); /* was floor 15, which made close zooms extremely fast */
      var dx = w.u * pxPerMs * dt;
      var dy = -w.v * pxPerMs * dt;
      p.x += dx;
      p.y += dy;
    }
  };

  WindFlow.prototype.redraw = function (clear) {
    var ctx = this.canvas.getContext("2d");
    var size = this.map.getSize() || [this.canvas.clientWidth, this.canvas.clientHeight];
    var w = size[0] || 0, h = size[1] || 0;
    if (this.canvas.width !== w || this.canvas.height !== h) {
      this.canvas.width = w;
      this.canvas.height = h;
    }
    if (!this.enabled || !this.grid) {
      ctx.clearRect(0, 0, this.canvas.width, this.canvas.height);
      if (this.legend) this.legend.hidden = true;
      return;
    }
    if (this._reduced) {
      ctx.clearRect(0, 0, w, h);
      this.drawArrows(ctx, w, h);
    } else {
      if (clear) ctx.clearRect(0, 0, w, h);
      else {
        ctx.fillStyle = "rgba(0,0,0,0.06)";
        /* fade trails without painting a veil: clear with destination-out */
        ctx.save();
        ctx.globalCompositeOperation = "destination-out";
        ctx.fillStyle = "rgba(0,0,0,0.28)";
        ctx.fillRect(0, 0, w, h);
        ctx.restore();
      }
      ctx.lineWidth = 1.4;
      for (var i = 0; i < this.particles.length; i++) {
        var p = this.particles[i];
        var ll = this.screenToLonLat(p.x, p.y);
        var wind = ll && sample(this.grid, ll[0], ll[1]);
        if (!wind) continue;
        var a = Math.min(0.85, 0.25 + wind.s / 8);
        var len = Math.max(5, Math.min(12, 5 + wind.s * 2.2));
        var ang = Math.atan2(-wind.v, wind.u);
        var dx = Math.cos(ang) * len, dy = Math.sin(ang) * len;
        ctx.lineWidth = 2.6;
        ctx.strokeStyle = "rgba(8, 15, 28, 0.55)";
        ctx.beginPath(); ctx.moveTo(p.x - dx * 0.2, p.y - dy * 0.2); ctx.lineTo(p.x + dx, p.y + dy); ctx.stroke();
        ctx.lineWidth = 1.5;
        ctx.strokeStyle = "rgba(186, 230, 253, " + a + ")";
        ctx.beginPath(); ctx.moveTo(p.x - dx * 0.2, p.y - dy * 0.2); ctx.lineTo(p.x + dx, p.y + dy); ctx.stroke();
      }
    }
    this.updateLegend();
  };

  WindFlow.prototype.drawArrows = function (ctx, w, h) {
    var step = 56;
    ctx.lineWidth = 1.2;
    var col = this.palette === "radar" ? "226, 232, 240" : "15, 23, 42";
    ctx.strokeStyle = "rgba(" + col + ", 0.8)";
    ctx.fillStyle = "rgba(" + col + ", 0.8)";
    for (var y = step / 2; y < h; y += step) {
      for (var x = step / 2; x < w; x += step) {
        var ll = this.screenToLonLat(x, y);
        var wind = ll && sample(this.grid, ll[0], ll[1]);
        if (!wind || wind.s < 0.05) continue;
        var len = 8 + Math.min(18, wind.s * 4);
        var ang = Math.atan2(-wind.v, wind.u); /* screen: y down, so -v */
        ctx.save();
        ctx.translate(x, y);
        ctx.rotate(ang);
        ctx.beginPath();
        ctx.moveTo(-len / 2, 0);
        ctx.lineTo(len / 2, 0);
        ctx.moveTo(len / 2 - 4, -3);
        ctx.lineTo(len / 2, 0);
        ctx.lineTo(len / 2 - 4, 3);
        ctx.stroke();
        ctx.restore();
      }
    }
  };

  WindFlow.prototype.updateLegend = function () {
    if (!this.legend) return;
    this.legend.hidden = !this.enabled || !this.grid;
    var src = (this.meta && this.meta.model_src) || "ERA5";
    if (this.meta && this.meta.wind_flag === "ECMWF_in_OCN_no_history") src = "model wind";
    var title = this.legend.querySelector(".wind-legend-title");
    if (title) title.textContent = "Wind, " + src + " (m/s)";
  };

  global.MEMWind = { WindFlow: WindFlow, sample: sample };
})(window);
