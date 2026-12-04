/**
 * Maritime Environmental Monitor — simple main view.
 * Default background: nearest-date Sentinel-2 true-colour mosaic, with Esri
 * World Imagery underneath (and as fallback). One-tap Sentinel-1 radar switch.
 * Main layers: slick candidates + attributed sources. Everything else is in
 * More layers.
 */
(function () {
  "use strict";

  var cfg = window.MEM_CONFIG || { dataBase: "./data" };
  var DATA = (cfg.dataBase || "./data").replace(/\/+$/, "");

  var CACHE = window.MEM_CACHE || "r3-20261204";
  function assetUrl(path) {
    if (!path) return path;
    if (/^https?:/i.test(path)) {
      return path + (path.indexOf("?") >= 0 ? "&" : "?") + "v=" + encodeURIComponent(CACHE);
    }
    var rel = path.replace(/^\/+/, "");
    var q = "v=" + encodeURIComponent(CACHE);
    /* The host's edge cache keys on the full URL, so files that are rewritten in place get a changing key:
       index.json a 10-minute bucket, a pass's files the pass revision written by the pipeline. */
    if (rel === "index.json") q += "&t=" + Math.floor(Date.now() / 600000);
    var pid = rel.split("/")[0];
    if (PASS_REV[pid]) q += "&r=" + encodeURIComponent(PASS_REV[pid]);
    return DATA + "/" + rel + (rel.indexOf("?") >= 0 ? "&" : "?") + q;
  }
  var PASS_REV = {};


  var state = {
    index: null,
    runs: [],
    passIndex: 0,
    passData: null,
    map: null,
    base: "optical", /* optical | imagery | radar */
    streets: false,
    showStructures: false,
    showVessels: false,
    showZones: false,
    showCoast: false,
    showWind: false,
    windFlow: null,
    footprintGeom: null,
    allStructures: null,
    baseLayers: {},
    opticalLayer: null,
    radarLayer: null,
    slickLayer: null,
    sourceLayer: null,
    lineLayer: null,
    structureLayer: null,
    vesselLayer: null,
    zoneLayer: null,
    coastLayer: null,
    selected: null,
    popup: null,
    overlay: null,
    staticData: null,
    zoneData: null,
    coastData: null
  };

  var el = {
    passSelect: document.getElementById("pass-select"),
    prev: document.getElementById("pass-prev"),
    next: document.getElementById("pass-next"),
    banner: document.getElementById("preview-banner"),
    opticalChip: document.getElementById("optical-chip"),
    btnSat: document.getElementById("btn-sat"),
    btnRadar: document.getElementById("btn-radar"),
    btnMap: document.getElementById("btn-map"),
    moreToggle: document.getElementById("more-toggle"),
    morePanel: document.getElementById("more-panel"),
    moreClose: document.getElementById("more-close"),
    moreBackdrop: document.getElementById("more-backdrop"),
    moreRadarNote: document.getElementById("more-radar-note"),
    count: document.getElementById("count-chip"),
    popup: document.getElementById("popup"),
    popupCloser: document.getElementById("popup-closer"),
    popupContent: document.getElementById("popup-content"),
    tooltip: document.getElementById("map-tooltip"),
    sheet: document.getElementById("sheet"),
    sheetContent: document.getElementById("sheet-content"),
    sheetClose: document.getElementById("sheet-close"),
    status: document.getElementById("map-status"),
    chkStreets: document.getElementById("chk-streets"),
    chkSlicks: document.getElementById("chk-slicks"),
    chkStructures: document.getElementById("chk-structures"),
    chkVessels: document.getElementById("chk-vessels"),
    chkZones: document.getElementById("chk-zones"),
    chkCoast: document.getElementById("chk-coast"),
    chkWind: document.getElementById("chk-wind"),
    windCanvas: document.getElementById("wind-canvas"),
    windLegend: document.getElementById("wind-legend"),
    zoomIn: document.getElementById("zoom-in"),
    zoomOut: document.getElementById("zoom-out")
  };

  function showStatus(msg, ms) {
    if (!el.status) return;
    el.status.hidden = !msg;
    el.status.textContent = msg || "";
    if (ms) setTimeout(function () {
      if (el.status.textContent === msg) { el.status.hidden = true; el.status.textContent = ""; }
    }, ms);
  }

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;").replace(/"/g, "&quot;");
  }

  function fmtNum(n, d) {
    if (n == null || !isFinite(n)) return "—";
    return Number(n).toFixed(d);
  }

  function isPhone() {
    return window.matchMedia && window.matchMedia("(max-width: 700px)").matches;
  }

  function compass(deg) {
    if (deg == null || !isFinite(deg)) return "";
    var names = ["N","NNE","NE","ENE","E","ESE","SE","SSE","S","SSW","SW","WSW","W","WNW","NW","NNW"];
    return names[Math.round(((Number(deg) % 360) + 360) % 360 / 22.5) % 16];
  }

  function lonLat(c) { return ol.proj.fromLonLat(c); }
  function extentFromBounds(b, b3857) {
    if (b3857 && b3857.length === 4 && isFinite(b3857[0]) && isFinite(b3857[1])) return b3857;
    if (b && b.bounds_3857 && b.bounds_3857.length === 4) return b.bounds_3857;
    return extentFromWgs84(b);
  }

  function extentFromWgs84(b) {
    var west, south, east, north;
    if (!b) return null;
    if (b.west != null) {
      west = b.west; south = b.south; east = b.east; north = b.north;
    } else {
      west = b[0]; south = b[1]; east = b[2]; north = b[3];
    }
    return ol.extent.boundingExtent([lonLat([west, south]), lonLat([east, north])]);
  }

  function makeXyz(url, attributions, maxZoom) {
    return new ol.layer.Tile({
      source: new ol.source.XYZ({
        url: url,
        attributions: attributions,
        maxZoom: maxZoom || 19,
        crossOrigin: "anonymous"
      }),
      visible: false
    });
  }

  function currentRun() { return state.runs[state.passIndex] || null; }

  function opticalMeta(run) {
    return (run && run.optical) || {};
  }

  function hasOptical(run) {
    var o = opticalMeta(run);
    var file = o.file || (run.files && (run.files.optical_overlay || run.files.optical));
    if (!file) return false;
    if (o.status === "fallback_esri" || o.status === "pending" || o.status === "none") return false;
    return !!(o.available || o.status === "ok" || o.status === "exists");
  }

  function hasRadar(run) {
    return !!(run && run.radar_available && run.files && run.files.radar_overlay);
  }

  function initMap() {
    state.baseLayers.imagery = makeXyz(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
      "Tiles © Esri — Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community",
      19
    );
    state.baseLayers.map = makeXyz(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Street_Map/MapServer/tile/{z}/{y}/{x}",
      "Tiles © Esri",
      19
    );
    state.baseLayers.imagery.setVisible(true);

    state.slickLayer = new ol.layer.Vector({
      source: new ol.source.Vector(),
      style: slickStyle,
      zIndex: 20
    });
    state.sourceLayer = new ol.layer.Vector({
      source: new ol.source.Vector(),
      style: sourceStyle,
      zIndex: 22
    });
    state.lineLayer = new ol.layer.Vector({
      source: new ol.source.Vector(),
      style: new ol.style.Style({
        stroke: new ol.style.Stroke({ color: "#1b1f24", width: 1.6, lineDash: [6, 5] })
      }),
      zIndex: 21
    });
    state.structureLayer = new ol.layer.Vector({
      source: new ol.source.Vector(),
      visible: false,
      zIndex: 12,
      style: function (feature, resolution) {
        /* Square-like mark via a short cross + fill circle in amber, distinct from teal vessels.
           Vendor bundle has no RegularShape/Icon. */
        return new ol.style.Style({
          text: new ol.style.Text({
            text: "■",
            font: "11px sans-serif",
            fill: new ol.style.Fill({ color: "#b45309" }),
            stroke: new ol.style.Stroke({ color: "#fff7ed", width: 2 })
          })
        });
      }
    });
    state.vesselLayer = new ol.layer.Vector({
      source: new ol.source.Vector(),
      visible: false,
      zIndex: 13,
      style: vesselStyle
    });
    state.zoneLayer = new ol.layer.Vector({
      source: new ol.source.Vector(),
      visible: false,
      zIndex: 5,
      style: new ol.style.Style({
        stroke: new ol.style.Stroke({ color: "#0f5c61", width: 1.2, lineDash: [6, 4] }),
        fill: new ol.style.Fill({ color: "rgba(15,92,97,0.04)" })
      })
    });
    state.coastLayer = new ol.layer.Vector({
      source: new ol.source.Vector(),
      visible: false,
      zIndex: 6,
      style: new ol.style.Style({
        stroke: new ol.style.Stroke({ color: "#b45309", width: 1 }),
        fill: new ol.style.Fill({ color: "rgba(180,83,9,0.12)" })
      })
    });
    state.footprintLayer = new ol.layer.Vector({
      source: new ol.source.Vector(),
      visible: true,
      zIndex: 7,
      style: new ol.style.Style({
        stroke: new ol.style.Stroke({ color: "rgba(226, 232, 240, 0.55)", width: 1.2, lineDash: [5, 6] }),
        fill: new ol.style.Fill({ color: "rgba(226, 232, 240, 0.03)" })
      })
    });

    state.overlay = new ol.Overlay({
      element: el.popup,
      autoPan: { animation: { duration: 200 }, margin: 88 },
      positioning: "top-center",
      offset: [0, 14]
    });

    state.map = new ol.Map({
      target: "map",
      layers: [
        state.baseLayers.imagery,
        state.baseLayers.map,
        state.zoneLayer,
        state.coastLayer,
        state.footprintLayer,
        state.structureLayer,
        state.vesselLayer,
        state.slickLayer,
        state.lineLayer,
        state.sourceLayer
      ],
      overlays: [state.overlay],
      controls: [
        new ol.control.Attribution({ collapsible: false })
      ],
      view: new ol.View({
        center: lonLat([56.2, 26.5]),
        zoom: 8,
        minZoom: 5,
        maxZoom: 17
      })
    });

    window.MEMMap = state.map;
    window.MEMSetView = function (lon, lat, zoom) {
      var v = state.map.getView();
      v.setCenter(ol.proj.fromLonLat([lon, lat], "EPSG:3857"));
      if (zoom != null) v.setZoom(zoom);
    };
    window.MEMClickFirstVessel = function () {
      var feats = state.vesselLayer && state.vesselLayer.getSource() && state.vesselLayer.getSource().getFeatures();
      if (!feats || !feats.length) return "none";
      var f = feats[0];
      // prefer a vessel near Dubai if present
      for (var i=0;i<feats.length;i++){
        var g=feats[i].getGeometry(); if(!g) continue;
        var c=ol.proj.toLonLat(g.getCoordinates(), "EPSG:3857");
        if (c[0]>54.9 && c[0]<55.6 && c[1]>25.05 && c[1]<25.4){ f=feats[i]; break; }
      }
      if (typeof selectVessel === "function") {}
      // selectVessel is inside the IIFE; fire a click at the feature pixel
      var pix = state.map.getPixelFromCoordinate(f.getGeometry().getCoordinates());
      if (!pix) return "no-pixel";
      state.map.dispatchEvent({type:"singleclick", pixel:pix, coordinate:f.getGeometry().getCoordinates()});
      // call overlay path: reuse internal by clicking
      return "dispatched";
    };
    state.map.on("singleclick", function (evt) {
      var kind = null;
      var hit = state.map.forEachFeatureAtPixel(evt.pixel, function (f, layer) {
        if (layer === state.slickLayer || layer === state.sourceLayer) { kind = "slick"; return f; }
        if (layer === state.vesselLayer) { kind = "vessel"; return f; }
        return null;
      });
      if (hit && kind === "vessel") selectVessel(hit);
      else if (hit) selectFeature(hit);
      else clearSelection();
    });
    state.map.on("pointermove", function (evt) {
      var kind = null;
      var hit = state.map.forEachFeatureAtPixel(evt.pixel, function (f, layer) {
        if (layer === state.slickLayer || layer === state.sourceLayer) { kind = "slick"; return f; }
        if (layer === state.vesselLayer) { kind = "vessel"; return f; }
        return null;
      });
      state.map.getTargetElement().style.cursor = hit ? "pointer" : "";
      if (!el.tooltip) return;
      if (!hit) { el.tooltip.hidden = true; return; }
      el.tooltip.hidden = false;
      el.tooltip.textContent = hit.get("memTip") || (kind === "vessel" ? "Radar vessel (AIS not yet checked)" : "Slick candidate");
      el.tooltip.style.left = (evt.pixel[0] + 12) + "px";
      el.tooltip.style.top = (evt.pixel[1] + 12) + "px";
    });
  }


  function vesselStyle(feature, resolution) {
    var props = feature.getProperties() || {};
    var heading = Number(props.heading_deg);
    var lengthM = Number(props.length_m);
    var styles = [
      new ol.style.Style({
        image: new ol.style.Circle({
          radius: 5,
          fill: new ol.style.Fill({ color: "#0f766e" }),
          stroke: new ol.style.Stroke({ color: "#ecfdf5", width: 1.6 })
        })
      })
    ];
    if (isFinite(heading) && resolution && resolution < 40) {
      var c = feature.getGeometry().getCoordinates();
      var meters = (isFinite(lengthM) && lengthM > 0 ? lengthM : 50);
      var mapLen = meters / Math.cos((26 * Math.PI) / 180);
      var rad = (heading * Math.PI) / 180;
      var dx = Math.sin(rad) * mapLen / 2;
      var dy = Math.cos(rad) * mapLen / 2;
      var line = new ol.geom.LineString([[c[0] - dx, c[1] - dy], [c[0] + dx, c[1] + dy]]);
      styles.push(new ol.style.Style({
        geometry: line,
        stroke: new ol.style.Stroke({ color: "#0f766e", width: 2 })
      }));
    }
    return styles;
  }

  function vesselPopupHtml(props) {
    var len = props.length_m != null ? fmtNum(props.length_m, 0) + " m" : "—";
    var wid = props.width_m != null ? fmtNum(props.width_m, 0) + " m" : "—";
    var heading = (props.heading_deg != null && isFinite(Number(props.heading_deg)))
      ? (fmtNum(props.heading_deg, 0) + "° along the length axis (±180°; bow and stern are not distinguished in a single image)")
      : "—";
    var html = "<div class='kicker'>RADAR VESSEL</div>";
    html += "<h2>Radar vessel (AIS not yet checked)</h2>";
    html += "<dl>";
    html += "<div><dt>Est. length</dt><dd>" + len + "</dd></div>";
    html += "<div><dt>Est. width</dt><dd>" + wid + "</dd></div>";
    html += "<div><dt>Orientation</dt><dd>" + heading + "</dd></div>";
    html += "</dl>";
    html += "<p class='foot-detail'>Size and orientation are estimated from the Sentinel-1 detection. AIS has not been joined; the vessel is not confirmed as broadcasting AIS.</p>";
    html += "<p class='disclaimer'>Automated observation, not a confirmed identification.</p>";
    return html;
  }

  function selectVessel(feature) {
    clearSelection();
    var props = feature.getProperties() || {};
    var html = vesselPopupHtml(props);
    var coord = feature.getGeometry() && feature.getGeometry().getCoordinates();
    if (isPhone()) {
      if (el.popup) el.popup.hidden = true;
      if (state.overlay) state.overlay.setPosition(undefined);
      if (el.sheetContent) el.sheetContent.innerHTML = html;
      if (el.sheet) el.sheet.hidden = false;
      document.body.classList.add("sheet-open");
    } else {
      if (el.popupContent) el.popupContent.innerHTML = html;
      if (el.popup) el.popup.hidden = false;
      if (el.sheet) el.sheet.hidden = true;
      if (coord && state.overlay) state.overlay.setPosition(coord);
    }
  }

  function slickStyle(feature) {
    var on = state.selected && feature.get("detection_id") === state.selected;
    return new ol.style.Style({
      fill: new ol.style.Fill({ color: on ? "rgba(159,29,29,0.55)" : "rgba(194,65,12,0.45)" }),
      stroke: new ol.style.Stroke({ color: on ? "#7f1d1d" : "#9a3412", width: on ? 2.2 : 1.1 })
    });
  }

  function headingTickStyle(feature, color) {
    var heading = Number(feature.get("heading_deg"));
    if (!isFinite(heading)) return null;
    var g = feature.getGeometry();
    if (!g || !g.getCoordinates) return null;
    var c = g.getCoordinates();
    var mapLen = 90; /* short tick in map units (~90 m at equator, a bit less here) */
    var rad = (heading * Math.PI) / 180;
    var dx = Math.sin(rad) * mapLen;
    var dy = Math.cos(rad) * mapLen;
    var line = new ol.geom.LineString([c, [c[0] + dx, c[1] + dy]]);
    return new ol.style.Style({
      geometry: line,
      stroke: new ol.style.Stroke({ color: color, width: 2 })
    });
  }

  function sourceStyle(feature) {
    var kind = feature.get("kind");
    var on = state.selected && feature.get("forSlick") === state.selected;
    var styles;
    if (kind === "radar_vessel") {
      styles = [new ol.style.Style({
        image: new ol.style.Circle({
          radius: on ? 7 : 5,
          fill: new ol.style.Fill({ color: "#0f766e" }),
          stroke: new ol.style.Stroke({ color: "#ecfdf5", width: on ? 2 : 1.4 })
        })
      })];
      var tick = headingTickStyle(feature, "#0f766e");
      if (tick) styles.push(tick);
    } else {
      styles = [new ol.style.Style({
        text: new ol.style.Text({
          text: "■",
          font: on ? "14px sans-serif" : "12px sans-serif",
          fill: new ol.style.Fill({ color: "#b45309" }),
          stroke: new ol.style.Stroke({ color: "#fff7ed", width: 2 })
        })
      })];
    }
    return styles;
  }

  function setBase() {
    var run = currentRun();
    var wantStreets = !!state.streets && state.base !== "radar";
    state.baseLayers.map.setVisible(wantStreets);
    state.baseLayers.imagery.setVisible(!wantStreets);
    if (state.opticalLayer) {
      state.opticalLayer.setVisible(state.base !== "radar" && state.base !== "imagery" && !wantStreets && hasOptical(run));
    }
    if (state.radarLayer) {
      state.radarLayer.setVisible(state.base === "radar");
    }
    var satLabel = hasOptical(run) ? "Optical" : "Satellite";
    el.btnSat.textContent = satLabel;
    el.btnSat.classList.toggle("on", state.base !== "radar" && state.base !== "imagery");
    el.btnSat.setAttribute("aria-pressed", (state.base !== "radar" && state.base !== "imagery") ? "true" : "false");
    el.btnRadar.classList.toggle("on", state.base === "radar");
    el.btnRadar.setAttribute("aria-pressed", state.base === "radar" ? "true" : "false");
    if (el.btnMap) {
      el.btnMap.classList.toggle("on", state.base === "imagery" && !wantStreets);
      el.btnMap.setAttribute("aria-pressed", (state.base === "imagery" && !wantStreets) ? "true" : "false");
    }
    if (state.windFlow && state.windFlow.setPalette) state.windFlow.setPalette(state.base === "radar" ? "radar" : "optical");
    var radarOk = hasRadar(run);
    el.btnRadar.disabled = !radarOk;
    el.btnRadar.title = radarOk
      ? "Sentinel-1 radar for this pass"
      : "Radar overlay is not available for this pass yet";
    if (el.moreRadarNote) el.moreRadarNote.hidden = radarOk;
    updateOpticalChip();
  }

  function updateOpticalChip() {
    var run = currentRun();
    var o = opticalMeta(run);
    if (!el.opticalChip) return;
    if (state.base === "radar" || state.base === "imagery" || state.streets) {
      el.opticalChip.hidden = true;
      return;
    }
    if (hasOptical(run) && o.label) {
      el.opticalChip.hidden = false;
      el.opticalChip.textContent = o.label;
      return;
    }
    /* No Sentinel-2 mosaic: Esri World Imagery is the background. Do not request a mosaic file. */
    el.opticalChip.hidden = false;
    el.opticalChip.textContent = "Satellite: Esri World Imagery";
  }

  function clearOptical() {
    if (state.opticalLayer) {
      state.map.removeLayer(state.opticalLayer);
      state.opticalLayer = null;
    }
  }

  function clearRadar() {
    if (state.radarLayer) {
      state.map.removeLayer(state.radarLayer);
      state.radarLayer = null;
    }
  }

  function loadOptical(run) {
    clearOptical();
    if (!hasOptical(run)) return;
    var o = opticalMeta(run);
    var file = o.file || (run.files && run.files.optical_overlay);
    var b = o.bounds || run.optical_overlay_bounds;
    if (!file || !b) return;
    var west = b.west != null ? b.west : b[0];
    var south = b.south != null ? b.south : b[1];
    var east = b.east != null ? b.east : b[2];
    var north = b.north != null ? b.north : b[3];
    var ext = extentFromBounds([west, south, east, north], o.bounds_3857 || (run && run.optical_bounds_3857));
    var url = assetUrl(file);
    var attr = o.credit || "Contains modified Copernicus Sentinel data";
    state.opticalLayer = new ol.layer.Image({
      source: new ol.source.ImageStatic({
        url: url,
        imageExtent: ext,
        projection: "EPSG:3857",
        attributions: attr
      }),
      zIndex: 2,
      opacity: 1
    });
    state.map.addLayer(state.opticalLayer);
  }

  function loadRadar(run) {
    clearRadar();
    if (!hasRadar(run)) return;
    var file = run.files.radar_overlay;
    var b = run.radar_overlay_bounds;
    if (!file || !b) return;
    var west = b.west != null ? b.west : b[0];
    var south = b.south != null ? b.south : b[1];
    var east = b.east != null ? b.east : b[2];
    var north = b.north != null ? b.north : b[3];
    var ext = extentFromBounds([west, south, east, north], (run && run.radar_bounds_3857) || (b && b.bounds_3857));
    var url = assetUrl(file);
    var layer = new ol.layer.Image({
      source: new ol.source.ImageStatic({
        url: url,
        imageExtent: ext,
        projection: "EPSG:3857",
        attributions: "Contains modified Copernicus Sentinel data"
      }),
      opacity: 1
    });
    layer.setZIndex(8);
    layer.setVisible(false);
    state.radarLayer = layer;
    state.map.addLayer(layer);
  }

  function loadWind(run) {
    if (!state.windFlow) return;
    var file = run && run.files && run.files.wind;
    state.windFlow.load(file ? assetUrl(file) : null);
  }

  function geoJsonFeatures(obj) {
    if (!obj) return [];
    var fmt = new ol.format.GeoJSON();
    return fmt.readFeatures(obj, { dataProjection: "EPSG:4326", featureProjection: "EPSG:3857" });
  }

  function popupHtml(props) {
    var area = props.area_km2 != null ? fmtNum(props.area_km2, 2) + " km²" : "—";
    var wind = props.wind_flag === "ERA5_not_yet_available" ? "ERA5 not yet available (radar-only check)" : "—";
    if (props.wind_ms != null) {
      wind = fmtNum(props.wind_ms, 1) + " m/s";
      var from = compass(props.wind_from_deg);
      if (from) wind += " from " + from;
      if (props.wind_flag !== "ECMWF_in_OCN_no_history") wind += " (ERA5 at pass time)";
      if (props.wind_source && props.wind_source !== "ERA5" && props.wind_flag !== "ECMWF_in_OCN_no_history") {
        wind = wind.replace("ERA5 at pass time", "at pass time");
      }
      if (props.wind_mean6h_ms != null) {
        wind += "<span class='wind-sub'>6 h mean " + fmtNum(props.wind_mean6h_ms, 1) + " m/s</span>";
      }
      if (props.wind_flag === "ECMWF_in_OCN_no_history") {
        wind += "<span class='wind-sub'>(model wind, no history)</span>";
      }
    }
    var radarWind = "";
    if (props.low_model_wind && props.radar_wind_ms != null && props.wind_ms != null) {
      var modelTxt = (props.wind_source === "ERA5" || !props.wind_source)
        ? ("ERA5 " + fmtNum(props.wind_ms, 1) + " m/s")
        : (fmtNum(props.wind_ms, 1) + " m/s");
      radarWind = "<p class='foot-detail'>Low model wind (" + modelTxt + "); radar shows "
        + fmtNum(props.radar_wind_ms, 1) + " m/s locally</p>";
    } else if (props.radar_wind_ms != null) {
      radarWind = "<p class='foot-detail'>Radar-derived wind (CMOD5.n): " + fmtNum(props.radar_wind_ms, 1) + " m/s</p>";
    }
    var ls = props.likely_source || {};
    var src = ls.label || "No nearby source found";
    if (ls.level && ls.level !== "none" && src.indexOf("upwind") === -1 && src.indexOf("nearby") === -1) {
      src += " upwind";
    }
    var ais = props.ais_status_label || "AIS not yet checked";
    return (
      "<div class='popup'>" +
      "<div class='popup-kind'>Slick candidate</div>" +
      "<h3>Possible sea-surface slick</h3>" +
      "<dl>" +
      "<dt>Area</dt><dd>" + escapeHtml(area) + "</dd>" +
      "<dt>Wind</dt><dd>" + wind + "</dd>" +
      "<dt>Likely source</dt><dd>" + escapeHtml(src) + "</dd>" +
      "<dt>AIS</dt><dd>" + escapeHtml(ais) + "</dd>" +
      "</dl>" +
      radarWind +
      "<p class='foot'>Automated observation, not a confirmed identification.</p>" +
      "</div>"
    );
  }

  function clearSelection() {
    state.selected = null;
    state.lineLayer.getSource().clear();
    if (state.slickLayer) state.slickLayer.changed();
    if (state.sourceLayer) state.sourceLayer.changed();
    if (el.popup) el.popup.hidden = true;
    if (state.overlay) state.overlay.setPosition(undefined);
    if (el.sheet) {
      el.sheet.hidden = true;
      document.body.classList.remove("sheet-open");
    }
  }

  function selectFeature(feature) {
    var props = {};
    feature.getKeys().forEach(function (k) {
      if (k !== "geometry") props[k] = feature.get(k);
    });
    if (feature.get("kind") && !props.type) {
      /* clicked a source marker: find its slick if possible */
      var sid = feature.get("forSlick");
      if (sid) {
        var found = null;
        state.slickLayer.getSource().getFeatures().forEach(function (f) {
          if (f.get("detection_id") === sid) found = f;
        });
        if (found) return selectFeature(found);
      }
    }
    var id = props.detection_id;
    state.selected = id;
    state.slickLayer.changed();
    state.sourceLayer.changed();
    state.lineLayer.getSource().clear();
    var ls = props.likely_source || {};
    var geom = feature.getGeometry();
    var coord = geom.getInteriorPoint ? geom.getInteriorPoint().getCoordinates() : ol.extent.getCenter(geom.getExtent());
    if (ls && ls.level !== "none" && ls.lon != null && ls.lat != null) {
      var srcCoord = lonLat([Number(ls.lon), Number(ls.lat)]);
      var line = new ol.Feature({ geometry: new ol.geom.LineString([srcCoord, coord]) });
      state.lineLayer.getSource().addFeature(line);
    }
    var html = popupHtml(props);
    if (isPhone()) {
      if (el.popup) el.popup.hidden = true;
      if (state.overlay) state.overlay.setPosition(undefined);
      el.sheetContent.innerHTML = html;
      el.sheet.hidden = false;
      document.body.classList.add("sheet-open");
    } else {
      el.popupContent.innerHTML = html;
      el.popup.hidden = false;
      state.overlay.setPosition(coord);
    }
  }

  function renderSlicks(fc) {
    state.slickLayer.getSource().clear();
    state.sourceLayer.getSource().clear();
    state.lineLayer.getSource().clear();
    var feats = filterToFootprint(geoJsonFeatures(fc));
    var seen = {};
    feats.forEach(function (f) {
      var p = {};
      f.getKeys().forEach(function (k) { if (k !== "geometry") p[k] = f.get(k); });
      f.set("detection_id", p.detection_id);
      f.set("memTip", "Slick candidate" + (p.area_km2 != null ? " · " + fmtNum(p.area_km2, 2) + " km²" : ""));
      state.slickLayer.getSource().addFeature(f);
      var ls = p.likely_source || {};
      if (ls.level && ls.level !== "none" && ls.lon != null && ls.lat != null) {
        var key = ls.kind + ":" + ls.id;
        if (!seen[key]) {
          seen[key] = true;
          var m = new ol.Feature({ geometry: new ol.geom.Point(lonLat([Number(ls.lon), Number(ls.lat)])) });
          m.set("kind", ls.kind);
          m.set("forSlick", p.detection_id);
          m.set("memTip", ls.label || "Possible source");
          if (ls.heading_deg != null) m.set("heading_deg", ls.heading_deg);
          if (inFootprint(m)) state.sourceLayer.getSource().addFeature(m);
        }
      }
    });
    return feats;
  }

  function fitPass(run, feats) {
    var ext = null;
    if (state.footprintLayer) {
      var fp = state.footprintLayer.getSource().getExtent();
      if (fp && isFinite(fp[0]) && ol.extent.getWidth(fp) > 0) ext = fp.slice();
    }
    if (!ext && feats && feats.length) {
      ext = feats[0].getGeometry().getExtent().slice();
      feats.forEach(function (f) {
        var e = f.getGeometry().getExtent();
        ext[0] = Math.min(ext[0], e[0]);
        ext[1] = Math.min(ext[1], e[1]);
        ext[2] = Math.max(ext[2], e[2]);
        ext[3] = Math.max(ext[3], e[3]);
      });
    } else if (!ext && run && (run.radar_overlay_bounds || run.bbox)) {
      ext = extentFromBounds(run.radar_overlay_bounds || run.bbox, run.radar_bounds_3857);
    }
    if (ext && ol.extent.getWidth(ext) > 0) {
      state.map.getView().fit(ext, { padding: [120, 48, 88, 48], maxZoom: 11, duration: 250 });
    }
  }

  function updateCount(run, feats) {
    var n = feats ? feats.length : 0;
    var withSrc = 0;
    (feats || []).forEach(function (f) {
      var ls = f.get("likely_source") || {};
      if (ls.level && ls.level !== "none") withSrc++;
    });
    if (!n && run && run.data_status === "pending") {
      el.count.hidden = false;
      el.count.textContent = "Data for this pass is not on this computer yet";
      return;
    }
    el.count.hidden = false;
    el.count.textContent = n + " slick candidate" + (n === 1 ? "" : "s") +
      (withSrc ? "  ·  " + withSrc + " with a possible source" : "");
  }

  function updateBanner() {
    var idx = state.index || {};
    var run = currentRun();
    var notes = [];
    if (idx.data_note) notes.push(idx.data_note);
    else if (run && run.data_status === "preview_showcase_masks") {
      notes.push("Preview slicks from coarsened showcase masks — not the final 40 m gate-C product.");
    }
    var show = notes.length > 0;
    el.banner.hidden = !show;
    if (show) el.banner.textContent = notes.join(" ");
    document.body.classList.toggle("has-preview-banner", show);
  }

  function fillSelect() {
    el.passSelect.innerHTML = "";
    state.runs.forEach(function (run, i) {
      var opt = document.createElement("option");
      opt.value = String(i);
      var label = run.date_rome_short || run.date_rome || run.pass_id;
      if (run.data_status === "pending") label += "  (pending)";
      opt.textContent = label;
      el.passSelect.appendChild(opt);
    });
    el.passSelect.value = String(state.passIndex);
  }


  function collectGeom(g, acc) {
    if (!g) return;
    var typ = g.getType ? g.getType() : "";
    if (typ === "Polygon" || typ === "MultiPolygon") acc.push(g);
    else if (typ === "GeometryCollection" && g.getGeometries) g.getGeometries().forEach(function (x) { collectGeom(x, acc); });
  }

  function setFootprintFromFeatures(feats) {
    state.footprintGeom = null;
    if (state.footprintLayer) state.footprintLayer.getSource().clear();
    if (!feats || !feats.length) return;
    if (state.footprintLayer) state.footprintLayer.getSource().addFeatures(feats);
    var geoms = [];
    feats.forEach(function (f) { collectGeom(f.getGeometry(), geoms); });
    state.footprintGeom = geoms;
  }

  function pointInRing(c, ring) {
    var x = c[0], y = c[1], inside = false, i, j, xi, yi, xj, yj;
    for (i = 0, j = ring.length - 1; i < ring.length; j = i++) {
      xi = ring[i][0]; yi = ring[i][1];
      xj = ring[j][0]; yj = ring[j][1];
      if (((yi > y) !== (yj > y)) && (x < (xj - xi) * (y - yi) / ((yj - yi) || 1e-12) + xi)) inside = !inside;
    }
    return inside;
  }

  function coordInPolygonCoords(c, rings) {
    if (!rings || !rings.length || !pointInRing(c, rings[0])) return false;
    for (var i = 1; i < rings.length; i++) {
      if (pointInRing(c, rings[i])) return false;
    }
    return true;
  }

  function coordInGeom(c, geom) {
    if (geom.intersectsCoordinate && geom.intersectsCoordinate(c)) return true;
    var typ = geom.getType ? geom.getType() : "";
    var coords, i;
    if (typ === "Polygon") return coordInPolygonCoords(c, geom.getCoordinates());
    if (typ === "MultiPolygon") {
      coords = geom.getCoordinates();
      for (i = 0; i < coords.length; i++) {
        if (coordInPolygonCoords(c, coords[i])) return true;
      }
    }
    return false;
  }

  function nearGeom(c, geom, mapTol) {
    if (coordInGeom(c, geom)) return true;
    if (geom.getClosestPoint) {
      var cp = geom.getClosestPoint(c);
      var dx = c[0] - cp[0], dy = c[1] - cp[1];
      if (dx * dx + dy * dy <= mapTol * mapTol) return true;
    } else {
      var k, ang, p;
      for (k = 0; k < 8; k++) {
        ang = (k * Math.PI) / 4;
        p = [c[0] + Math.cos(ang) * mapTol, c[1] + Math.sin(ang) * mapTol];
        if (coordInGeom(p, geom)) return true;
      }
    }
    return false;
  }

  function inFootprint(feature) {
    var geoms = state.footprintGeom;
    if (!geoms || !geoms.length) return true;
    var g = feature.getGeometry();
    if (!g) return false;
    var typ = g.getType ? g.getType() : "";
    var i, poly;
    /* 400 m slack: simplified footprint outline can sit just inside valid sea pixels. */
    var mapTol = 400 / Math.cos((26 * Math.PI) / 180);
    if (typ === "Point") {
      var c = g.getCoordinates();
      for (i = 0; i < geoms.length; i++) {
        if (nearGeom(c, geoms[i], mapTol)) return true;
      }
      return false;
    }
    var ext = g.getExtent && g.getExtent();
    if (!ext) return true;
    for (i = 0; i < geoms.length; i++) {
      poly = geoms[i];
      if (poly.intersectsExtent && poly.intersectsExtent(ext)) return true;
      var pext = poly.getExtent && poly.getExtent();
      if (pext && !(ext[2] < pext[0] || ext[0] > pext[2] || ext[3] < pext[1] || ext[1] > pext[3])) return true;
    }
    return false;
  }

  function filterToFootprint(feats) {
    if (!feats) return [];
    if (!state.footprintGeom || !state.footprintGeom.length) return feats;
    return feats.filter(inFootprint);
  }

  function loadFootprint(run) {
    setFootprintFromFeatures([]);
    var file = run && run.files && (run.files.radar_footprint || run.files.footprint);
    if (!file && run && run.pass_id) file = run.pass_id + "/radar_footprint.geojson";
    if (!file) return Promise.resolve();
    return fetchJson(assetUrl(file)).then(function (fc) {
      setFootprintFromFeatures(geoJsonFeatures(fc));
    }).catch(function () {
      setFootprintFromFeatures([]);
    });
  }

  function applyStructureFilter() {
    if (!state.structureLayer) return;
    state.structureLayer.getSource().clear();
    if (!state.allStructures) return;
    state.structureLayer.getSource().addFeatures(filterToFootprint(state.allStructures));
  }

  function notifyPassLoaded(gen) {
    state._loadDoneGen = gen;
    var waiters = state._loadWaiters || [];
    state._loadWaiters = [];
    waiters.forEach(function (fn) { try { fn(); } catch (e) {} });
  }

  function loadPass(index, opts) {
    opts = opts || {};
    if (index < 0 || index >= state.runs.length) return;
    state.passIndex = index;
    el.passSelect.value = String(index);
    clearSelection();
    var run = currentRun();
    updateBanner();
    var hash = "#" + run.pass_id;
    if (!opts.skipHash && location.hash !== hash) {
      try { history.replaceState(null, "", hash); } catch (e) {}
    }
    state._loadGen = (state._loadGen || 0) + 1;
    var myGen = state._loadGen;
    state._loadDoneGen = -1;
    showStatus("Loading pass…");
    loadOptical(run);
    loadRadar(run);
    loadWind(run);
    if (hasOptical(run) && state.base === "imagery") state.base = "optical";
    if (!hasOptical(run) && state.base === "optical") state.base = "imagery";
    setBase();

    var file = run.files && run.files.slicks;
    loadFootprint(run).then(function () {
      applyStructureFilter();
      if (state.showVessels) loadVessels();
      if (!file) {
        state.slickLayer.getSource().clear();
        state.sourceLayer.getSource().clear();
        updateCount(run, []);
        fitPass(run, []);
        showStatus("No slick file for this pass yet.", 4000);
        notifyPassLoaded(myGen);
        return;
      }
      return fetch(assetUrl(file), { cache: "no-cache" }).then(function (res) {
        if (!res.ok) throw new Error("slicks " + res.status);
        return res.json();
      }).then(function (fc) {
        state.passData = fc;
        var feats = renderSlicks(fc);
        updateCount(run, feats);
        fitPass(run, feats);
        showStatus("");
        if (opts.select) autoSelect(feats, opts.select);
        if (opts.after) opts.after(run, feats);
        notifyPassLoaded(myGen);
      });
    }).catch(function (err) {
      showStatus("Could not load slicks for this pass.", 5000);
      console.error(err);
      notifyPassLoaded(myGen);
    });
  }

  function autoSelect(feats, mode) {
    if (!feats || !feats.length) return;
    var pick = null;
    feats.forEach(function (f) {
      var ls = f.get("likely_source") || {};
      if (!pick && ls.level && ls.level !== "none") pick = f;
    });
    if (!pick) {
      pick = feats[0];
      var best = 0;
      feats.forEach(function (f) {
        var a = Number(f.get("area_km2") || 0);
        if (a > best) { best = a; pick = f; }
      });
    }
    if (pick) selectFeature(pick);
  }

  function openMore(open) {
    el.morePanel.hidden = !open;
    if (el.moreBackdrop) el.moreBackdrop.hidden = !open;
    el.moreToggle.setAttribute("aria-expanded", open ? "true" : "false");
  }

  function bindUi() {
    el.prev.addEventListener("click", function () {
      if (state.passIndex > 0) loadPass(state.passIndex - 1);
    });
    el.next.addEventListener("click", function () {
      if (state.passIndex < state.runs.length - 1) loadPass(state.passIndex + 1);
    });
    el.passSelect.addEventListener("change", function () {
      loadPass(Number(el.passSelect.value));
    });
    el.btnSat.addEventListener("click", function () {
      state.base = hasOptical(currentRun()) ? "optical" : "imagery";
      setBase();
    });
    if (el.btnMap) el.btnMap.addEventListener("click", function () {
      state.streets = false;
      if (el.chkStreets) el.chkStreets.checked = false;
      state.base = "imagery";
      setBase();
    });
    el.btnRadar.addEventListener("click", function () {
      if (!hasRadar(currentRun())) return;
      state.base = "radar";
      setBase();
    });
    el.moreToggle.addEventListener("click", function () { openMore(el.morePanel.hidden); });
    if (el.moreClose) el.moreClose.addEventListener("click", function () { openMore(false); });
    if (el.moreBackdrop) el.moreBackdrop.addEventListener("click", function () { openMore(false); });
    el.chkStreets.addEventListener("change", function () {
      state.streets = el.chkStreets.checked;
      if (state.streets && state.base === "radar") state.base = hasOptical(currentRun()) ? "optical" : "imagery";
      setBase();
    });
    if (el.chkSlicks) el.chkSlicks.addEventListener("change", function () {
      var on = !!el.chkSlicks.checked;
      if (state.slickLayer) state.slickLayer.setVisible(on);
      if (state.sourceLayer) state.sourceLayer.setVisible(on);
      if (state.lineLayer) state.lineLayer.setVisible(on);
    });
    el.chkStructures.addEventListener("change", function () {
      state.showStructures = el.chkStructures.checked;
      ensureStructures().then(function () {
        state.structureLayer.setVisible(state.showStructures);
      });
    });
    el.chkVessels.addEventListener("change", function () {
      state.showVessels = el.chkVessels.checked;
      loadVessels().then(function () {
        state.vesselLayer.setVisible(state.showVessels);
      });
    });
    el.chkZones.addEventListener("change", function () {
      state.showZones = el.chkZones.checked;
      ensureZones().then(function () { state.zoneLayer.setVisible(state.showZones); });
    });
    el.chkCoast.addEventListener("change", function () {
      state.showCoast = el.chkCoast.checked;
      ensureCoast().then(function () { state.coastLayer.setVisible(state.showCoast); });
    });
    if (el.chkWind) el.chkWind.addEventListener("change", function () {
      state.showWind = !!el.chkWind.checked;
      if (state.windFlow) state.windFlow.setEnabled(state.showWind);
    });
    el.zoomIn.addEventListener("click", function () {
      var v = state.map.getView();
      v.animate({ zoom: v.getZoom() + 1, duration: 150 });
    });
    el.zoomOut.addEventListener("click", function () {
      var v = state.map.getView();
      v.animate({ zoom: v.getZoom() - 1, duration: 150 });
    });
    if (el.popupCloser) el.popupCloser.addEventListener("click", function (e) {
      e.preventDefault();
      clearSelection();
    });
    if (el.sheetClose) el.sheetClose.addEventListener("click", clearSelection);
    window.addEventListener("hashchange", function () {
      var i = indexFromHash();
      if (i != null && i !== state.passIndex) loadPass(i, { skipHash: true });
    });
    window.addEventListener("resize", function () {
      if (state.map) state.map.updateSize();
      if (state.selected) {
        var feats = state.slickLayer.getSource().getFeatures();
        var f = null;
        feats.forEach(function (x) { if (x.get("detection_id") === state.selected) f = x; });
        if (f) selectFeature(f);
      }
    });
  }

  function fetchJson(url) {
    return fetch(url, { cache: "no-cache" }).then(function (res) {
      if (!res.ok) throw new Error(url + " " + res.status);
      return res.json();
    });
  }

  function ensureStructures() {
    if (state.staticData) return Promise.resolve();
    return fetchJson(assetUrl("static_structures_v1.geojson")).then(function (fc) {
      state.staticData = fc;
      state.allStructures = geoJsonFeatures(fc);
      applyStructureFilter();
    }).catch(function () {});
  }

  function ensureZones() {
    if (state.zoneData) return Promise.resolve();
    return fetchJson(assetUrl("zones.geojson")).then(function (fc) {
      state.zoneData = fc;
      state.zoneLayer.getSource().addFeatures(geoJsonFeatures(fc));
    }).catch(function () {});
  }

  function ensureCoast() {
    if (state.coastData) return Promise.resolve();
    return fetchJson(assetUrl("coast_mask.geojson")).then(function (fc) {
      state.coastData = fc;
      state.coastLayer.getSource().addFeatures(geoJsonFeatures(fc));
    }).catch(function () {});
  }

  function loadVessels() {
    var run = currentRun();
    var file = run && run.files && run.files.vessels;
    state.vesselLayer.getSource().clear();
    if (!file) return Promise.resolve();
    return fetchJson(assetUrl(file)).then(function (fc) {
      state.vesselLayer.getSource().addFeatures(filterToFootprint(geoJsonFeatures(fc)));
    }).catch(function () {});
  }

  function indexFromHash() {
    var h = (location.hash || "").replace(/^#/, "");
    if (!h) return null;
    for (var i = 0; i < state.runs.length; i++) {
      if (state.runs[i].pass_id === h) return i;
    }
    return null;
  }

  function defaultIndex() {
    var fromHash = indexFromHash();
    if (fromHash != null) return fromHash;
    var pref = state.index && state.index.default_pass;
    if (pref) {
      for (var i = 0; i < state.runs.length; i++) {
        if (state.runs[i].pass_id === pref) return i;
      }
    }
    for (var j = state.runs.length - 1; j >= 0; j--) {
      if (state.runs[j].data_status && state.runs[j].data_status !== "pending") return j;
    }
    return state.runs.length - 1;
  }


  window.MEMSelectFirstVessel = function () {
    var feats = state.vesselLayer && state.vesselLayer.getSource() && state.vesselLayer.getSource().getFeatures();
    if (!feats || !feats.length) return "none";
    var f = feats[0];
    for (var i = 0; i < feats.length; i++) {
      var g = feats[i].getGeometry(); if (!g) continue;
      var c = ol.proj.toLonLat(g.getCoordinates(), "EPSG:3857");
      if (c[0] > 54.9 && c[0] < 55.6 && c[1] > 25.05 && c[1] < 25.4) { f = feats[i]; break; }
    }
    selectVessel(f);
    return "ok";
  };

  function boot() {
    initMap();
    if (el.windCanvas && window.MEMWind && MEMWind.WindFlow) {
      state.windFlow = new MEMWind.WindFlow({
        map: state.map,
        canvas: el.windCanvas,
        legend: el.windLegend
      });
    }
    bindUi();
    fetchJson(assetUrl("index.json")).then(function (idx) {
      state.index = idx;
      state.runs = idx.passes || [];
      state.runs.forEach(function (r) { if (r.rev) PASS_REV[r.pass_id] = r.rev; });
      fillSelect();
      var i = defaultIndex();
      var params = new URLSearchParams(location.search);
      var shot = params.get("shot") || "";
      var select = params.get("select") || (shot === "1" || shot === "slick" ? "1" : null);
      if (shot === "radar") state.base = "radar";
      if (shot === "map" || shot === "imagery") { state.base = "imagery"; state.streets = false; }
      if (shot === "optical" || shot === "sat") state.base = hasOptical(state.runs[i]) ? "optical" : "imagery";
      if (params.get("slicks") === "off" && el.chkSlicks) {
        el.chkSlicks.checked = false;
      }
      if (shot === "wind") {
        state.showWind = true;
        if (el.chkWind) el.chkWind.checked = true;
      }
      var after = null;
      if (params.get("slicks") === "off") {
        after = function () {
          if (state.slickLayer) state.slickLayer.setVisible(false);
          if (state.sourceLayer) state.sourceLayer.setVisible(false);
          if (state.lineLayer) state.lineLayer.setVisible(false);
        };
      }
      loadPass(i, { select: select, after: after });
      if (state.showWind && state.windFlow) state.windFlow.setEnabled(true);
      /* Enable vessels checkbox if any pass lists a file (or current will). */
      var anyV = state.runs.some(function (r) { return r.files && r.files.vessels; });
      el.chkVessels.disabled = !anyV;
    }).catch(function (err) {
      showStatus("Could not load the observation index.");
      console.error(err);
    });
  }

  window.MEM_VIEWER = {
    getMap: function () { return state.map; },
    getState: function () { return state; },
    whenLoaded: function () {
      return new Promise(function (resolve) {
        if (state._loadDoneGen === state._loadGen && state._loadGen) resolve();
        else {
          state._loadWaiters = state._loadWaiters || [];
          state._loadWaiters.push(resolve);
        }
      });
    },
    setBase: function (mode) {
      if (mode === "map" || mode === "imagery") { state.base = "imagery"; state.streets = false; }
      else if (mode === "radar") state.base = "radar";
      else state.base = hasOptical(currentRun()) ? "optical" : "imagery";
      setBase();
    },
    setSlicks: function (on) {
      if (el.chkSlicks) el.chkSlicks.checked = !!on;
      if (state.slickLayer) state.slickLayer.setVisible(!!on);
      if (state.sourceLayer) state.sourceLayer.setVisible(!!on);
      if (state.lineLayer) state.lineLayer.setVisible(!!on);
    },
    showVessels: function (on) {
      state.showVessels = !!on;
      if (el.chkVessels) { el.chkVessels.disabled = false; el.chkVessels.checked = !!on; }
      if (!on) { state.vesselLayer.setVisible(false); return Promise.resolve(); }
      return loadVessels().then(function () { state.vesselLayer.setVisible(true); });
    },
    selectVesselById: function (id) {
      var feats = state.vesselLayer ? state.vesselLayer.getSource().getFeatures() : [];
      var hit = null;
      feats.forEach(function (f) {
        var p = f.getProperties() || {};
        if (!hit && (p.id === id || p.vessel_id === id)) hit = f;
      });
      if (hit) selectVessel(hit);
      return !!hit;
    },
    loadPassId: function (pid) {
      for (var i = 0; i < state.runs.length; i++) {
        if (state.runs[i].pass_id === pid) { loadPass(i); return true; }
      }
      return false;
    }
  };

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
