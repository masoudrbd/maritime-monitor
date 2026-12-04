/**
 * Canvas radar overlay for OpenLayers.
 * The image stores a linear dB encoding; this layer applies sea-window /
 * highlight roll-off, presets and brightness/contrast, then paints via
 * ImageCanvas (same CRS as the view) or ImageStatic (other CRS, reprojected).
 */
(function (global) {
  "use strict";

  function seaHighlightStretch(db, lo, hi, highlightDb, highlightShare) {
    var span = Math.max(hi - lo, 1e-3);
    var seaTop = 1 - highlightShare;
    var over = db - hi;
    if (over <= 0) {
      var g = seaTop * Math.max(0, Math.min(1, (db - lo) / span));
      return g;
    }
    var t = Math.max(0, Math.min(1, over / Math.max(highlightDb, 1e-3)));
    var rolled = Math.log(1 + 9 * t) / Math.log(10);
    return Math.max(0, Math.min(1, seaTop + highlightShare * rolled));
  }

  function windowFrom(stretch, preset, brightness, contrast) {
    var defaults = (stretch && stretch.preset_defaults) || {};
    var p = defaults[preset] || defaults.sea || {
      lo: stretch.sea_p2,
      hi: stretch.sea_p99_8,
      highlight_share: stretch.highlight_share || 0.1,
      highlight_db: stretch.highlight_db || 15
    };
    if (preset === "targets" && !defaults.targets) {
      p = {
        lo: stretch.sea_p10 != null ? stretch.sea_p10 : stretch.sea_p2,
        hi: stretch.sea_p99 != null ? stretch.sea_p99 : stretch.sea_p99_8,
        highlight_share: 0.22,
        highlight_db: stretch.highlight_db || 15
      };
    }
    var lo = Number(p.lo), hi = Number(p.hi);
    var mid = 0.5 * (lo + hi);
    var half = (0.5 * (hi - lo)) / Math.max(Number(contrast) || 1, 0.15);
    var shift = Number(brightness) || 0;
    return {
      lo: mid - half - shift,
      hi: mid + half - shift,
      highlightDb: Number(p.highlight_db) || 15,
      highlightShare: Number(p.highlight_share) || 0.1
    };
  }

  function buildLUT(stretch, preset, brightness, contrast) {
    var w = windowFrom(stretch, preset, brightness, contrast);
    var dbMin = Number(stretch.db_min);
    var dbMax = Number(stretch.db_max);
    var lut = new Uint8ClampedArray(256);
    for (var i = 0; i < 256; i++) {
      var db = dbMin + (i / 255) * (dbMax - dbMin);
      lut[i] = Math.round(255 * seaHighlightStretch(db, w.lo, w.hi, w.highlightDb, w.highlightShare));
    }
    return lut;
  }

  function readImageData(img) {
    var off = document.createElement("canvas");
    off.width = img.naturalWidth || img.width;
    off.height = img.naturalHeight || img.height;
    var ctx = off.getContext("2d");
    ctx.drawImage(img, 0, 0);
    try {
      return ctx.getImageData(0, 0, off.width, off.height);
    } catch (e) {
      return null;
    }
  }

  function loadImg(url) {
    return new Promise(function (resolve, reject) {
      if (!url) { resolve(null); return; }
      var img = new Image();
      img.crossOrigin = "anonymous";
      img.onload = function () { resolve(img); };
      img.onerror = function () { reject(new Error("Failed to load " + url)); };
      img.src = url;
    });
  }

  /**
   * @param {string} url
   * @param {number[]} imageExtent [minx, miny, maxx, maxy] in `projection`
   * @param {string} projection e.g. EPSG:3857 or EPSG:32640 or EPSG:4326
   * @param {object|null} stretch
   * @param {object} options
   */
  function RadarOverlay(url, imageExtent, projection, stretch, options) {
    options = options || {};
    this._url = url;
    this._extent = imageExtent;
    this._projection = projection || "EPSG:3857";
    this._stretch = stretch || {};
    this._preset = options.preset || "sea";
    this._brightness = options.brightness || 0;
    this._contrast = options.contrast != null ? options.contrast : 1;
    this._seaOnly = options.seaOnly !== false;
    this._opacity = options.opacity != null ? Number(options.opacity) : 0.9;
    this._seaMaskUrl = options.seaMaskUrl || null;
    this._attributions = options.attributions || "Radar image: Sentinel-1 (Copernicus / ESA)";
    this._srcData = null;
    this._maskData = null;
    this._lutCanvas = document.createElement("canvas");
    this._ready = false;
    this._listeners = { error: [], load: [] };

    var self = this;
    this._layer = new ol.layer.Image({
      className: "sar-overlay",
      opacity: this._opacity,
      zIndex: options.zIndex != null ? options.zIndex : 350,
      source: this._makeSource()
    });

    this._load().then(function () {
      self._ready = true;
      self._applyLUT();
      self._fire("load");
    }).catch(function (err) {
      self._fire("error", err);
    });
  }

  RadarOverlay.prototype._makeSource = function () {
    var self = this;
    var proj = this._projection;
    var extent = this._extent;
    /* ImageCanvas is exact when the overlay is already in the view CRS
       (EPSG:3857). Other CRS go through ImageStatic so OL reprojects. */
    if (proj === "EPSG:3857") {
      return new ol.source.ImageCanvas({
        attributions: this._attributions,
        projection: "EPSG:3857",
        ratio: 1.25,
        interpolate: true,
        canvasFunction: function (viewExtent, resolution, pixelRatio, size) {
          var canvas = document.createElement("canvas");
          canvas.width = Math.max(1, Math.round(size[0]));
          canvas.height = Math.max(1, Math.round(size[1]));
          if (!self._ready || !self._lutCanvas.width) return canvas;
          var ctx = canvas.getContext("2d");
          ctx.imageSmoothingEnabled = true;
          ctx.imageSmoothingQuality = "high";
          var ie = extent;
          var x0 = (ie[0] - viewExtent[0]) / (viewExtent[2] - viewExtent[0]) * canvas.width;
          var x1 = (ie[2] - viewExtent[0]) / (viewExtent[2] - viewExtent[0]) * canvas.width;
          var y0 = (viewExtent[3] - ie[3]) / (viewExtent[3] - viewExtent[1]) * canvas.height;
          var y1 = (viewExtent[3] - ie[1]) / (viewExtent[3] - viewExtent[1]) * canvas.height;
          ctx.drawImage(self._lutCanvas, x0, y0, x1 - x0, y1 - y0);
          return canvas;
        }
      });
    }
    /* ImageStatic needs a URL; once the LUT canvas is ready we draw into
       an offscreen image via a blob only when the CRS is not the view CRS. */
    return new ol.source.ImageStatic({
      attributions: this._attributions,
      url: this._url,
      imageExtent: extent,
      projection: proj,
      interpolate: true,
      crossOrigin: "anonymous"
    });
  };

  RadarOverlay.prototype._replaceSource = function () {
    if (!this._layer) return;
    this._layer.setSource(this._makeSource());
  };

  RadarOverlay.prototype._load = function () {
    var self = this;
    var tasks = [loadImg(this._url)];
    if (this._seaMaskUrl) tasks.push(loadImg(this._seaMaskUrl).catch(function () { return null; }));
    return Promise.all(tasks).then(function (imgs) {
      var img = imgs[0];
      if (!img) throw new Error("Radar image missing");
      self._src = img;
      self._srcData = readImageData(img);
      if (imgs[1]) self._maskData = readImageData(imgs[1]);
    });
  };

  RadarOverlay.prototype._applyLUT = function () {
    if (!this._srcData) return;
    var w = this._srcData.width, h = this._srcData.height;
    if (this._lutCanvas.width !== w || this._lutCanvas.height !== h) {
      this._lutCanvas.width = w;
      this._lutCanvas.height = h;
    }
    var ctx = this._lutCanvas.getContext("2d");
    var stretch = this._stretch;
    var hasStretch = stretch && stretch.db_min != null && stretch.db_max != null;
    var out = (this._outData && this._outData.width === w && this._outData.height === h)
      ? this._outData
      : ctx.createImageData(w, h);
    this._outData = out;
    var src = this._srcData.data;
    var dst = out.data;
    var mask = (this._seaOnly && this._maskData && this._maskData.width === w && this._maskData.height === h)
      ? this._maskData.data : null;
    if (hasStretch) {
      var lut = buildLUT(stretch, this._preset, this._brightness, this._contrast);
      for (var i = 0; i < src.length; i += 4) {
        var a = src[i + 3];
        if (a === 0) {
          dst[i] = dst[i + 1] = dst[i + 2] = dst[i + 3] = 0;
          continue;
        }
        if (mask && mask[i] < 128) {
          dst[i] = dst[i + 1] = dst[i + 2] = dst[i + 3] = 0;
          continue;
        }
        var g = lut[src[i]];
        dst[i] = dst[i + 1] = dst[i + 2] = g;
        dst[i + 3] = a;
      }
    } else {
      for (var j = 0; j < src.length; j += 4) {
        if (mask && mask[j] < 128) {
          dst[j] = dst[j + 1] = dst[j + 2] = dst[j + 3] = 0;
          continue;
        }
        dst[j] = src[j];
        dst[j + 1] = src[j + 1];
        dst[j + 2] = src[j + 2];
        dst[j + 3] = src[j + 3];
      }
    }
    ctx.putImageData(out, 0, 0);

    if (this._projection === "EPSG:3857") {
      var srcObj = this._layer && this._layer.getSource();
      if (srcObj && srcObj.changed) srcObj.changed();
    } else if (this._ready) {
      /* Push LUT canvas into ImageStatic via a short-lived blob URL. */
      var self = this;
      if (this._blobUrl) {
        try { URL.revokeObjectURL(this._blobUrl); } catch (e) {}
        this._blobUrl = null;
      }
      this._lutCanvas.toBlob(function (blob) {
        if (!blob) return;
        self._blobUrl = URL.createObjectURL(blob);
        self._layer.setSource(new ol.source.ImageStatic({
          attributions: self._attributions,
          url: self._blobUrl,
          imageExtent: self._extent,
          projection: self._projection,
          interpolate: true,
          crossOrigin: "anonymous"
        }));
      }, "image/png");
    }
  };

  RadarOverlay.prototype.setView = function (opts) {
    if (!opts) return this;
    if (opts.preset) this._preset = opts.preset;
    if (opts.brightness != null) this._brightness = opts.brightness;
    if (opts.contrast != null) this._contrast = opts.contrast;
    if (opts.seaOnly != null) this._seaOnly = !!opts.seaOnly;
    if (opts.opacity != null) this.setOpacity(opts.opacity);
    if (opts.seaMaskUrl && opts.seaMaskUrl !== this._seaMaskUrl) {
      this._seaMaskUrl = opts.seaMaskUrl;
      var self = this;
      loadImg(this._seaMaskUrl).then(function (img) {
        self._maskData = img ? readImageData(img) : null;
        self._applyLUT();
      }).catch(function () { self._maskData = null; self._applyLUT(); });
    }
    if (this._ready) this._applyLUT();
    return this;
  };

  RadarOverlay.prototype.setOpacity = function (value) {
    this._opacity = Number(value);
    if (this._layer) this._layer.setOpacity(this._opacity);
    return this;
  };

  RadarOverlay.prototype.getLayer = function () { return this._layer; };

  RadarOverlay.prototype.addTo = function (map) {
    this._map = map;
    map.addLayer(this._layer);
    return this;
  };

  RadarOverlay.prototype.remove = function () {
    if (this._map && this._layer) this._map.removeLayer(this._layer);
    this._map = null;
    if (this._blobUrl) {
      try { URL.revokeObjectURL(this._blobUrl); } catch (e) {}
      this._blobUrl = null;
    }
    return this;
  };

  RadarOverlay.prototype.on = function (type, fn) {
    if (this._listeners[type]) this._listeners[type].push(fn);
    return this;
  };

  RadarOverlay.prototype._fire = function (type, arg) {
    (this._listeners[type] || []).forEach(function (fn) { try { fn(arg); } catch (e) {} });
  };

  /* Plain (non-LUT) static image, e.g. optical or a legacy radar webp. */
  function StaticImage(url, imageExtent, projection, options) {
    options = options || {};
    this._layer = new ol.layer.Image({
      className: options.className || "",
      opacity: options.opacity != null ? Number(options.opacity) : 1,
      zIndex: options.zIndex != null ? options.zIndex : 351,
      source: new ol.source.ImageStatic({
        url: url,
        imageExtent: imageExtent,
        projection: projection || "EPSG:4326",
        interpolate: true,
        crossOrigin: "anonymous",
        attributions: options.attributions || ""
      })
    });
  }
  StaticImage.prototype.getLayer = function () { return this._layer; };
  StaticImage.prototype.addTo = function (map) { map.addLayer(this._layer); return this; };
  StaticImage.prototype.remove = function (map) { if (map) map.removeLayer(this._layer); return this; };
  StaticImage.prototype.setOpacity = function (v) { this._layer.setOpacity(Number(v)); return this; };
  StaticImage.prototype.on = function (type, fn) {
    if (type === "error") this._layer.getSource().on("error", fn);
    if (type === "prerender") this._layer.on("prerender", fn);
    if (type === "postrender") this._layer.on("postrender", fn);
    return this;
  };

  global.MEMRadar = {
    Overlay: RadarOverlay,
    StaticImage: StaticImage,
    buildLUT: buildLUT,
    windowFrom: windowFrom
  };
})(window);
