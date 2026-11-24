(function () {
  "use strict";

  var cfg = window.MEM_CONFIG || { dataBase: "./data" };
  var Loader = window.MEMLoader;

  var AIS_LABEL = {
    ais_matched: "AIS matched",
    no_ais_broadcast_observed: "No AIS broadcast observed",
    ais_only: "AIS only (no radar detection)",
    unverified: "Not checked against AIS"
  };

  var state = {
    index: null,
    runs: [],
    passIndex: 0,
    passData: null,
    zones: null,
    map: null,
    basemap: cfg.defaultBasemap || "optical",
    radarOn: false,
    layers: {
      slickHigh: true,
      slickMedium: true,
      slickLow: false,
      shipMatched: true,
      shipNoBroadcast: true,
      shipAisOnly: true,
      shipUnverified: true,
      aisTracks: true,
      zones: true
    },
    layerGroups: {},
    radarOverlay: null,
    baseLayers: {},
    blankBase: null,
    numbers: []
  };

  var el = {
    panelBody: document.getElementById("panel-body"),
    passSelect: document.getElementById("pass-select"),
    prev: document.getElementById("pass-prev"),
    next: document.getElementById("pass-next"),
    toggle: document.getElementById("panel-toggle"),
    status: document.getElementById("map-status"),
    panel: document.getElementById("panel")
  };

  function showStatus(msg, ms) {
    if (!msg) {
      el.status.hidden = true;
      el.status.textContent = "";
      return;
    }
    el.status.hidden = false;
    el.status.textContent = msg;
    if (ms) setTimeout(function () { if (el.status.textContent === msg) showStatus(""); }, ms);
  }

  function escapeHtml(s) {
    return String(s == null ? "" : s)
      .replace(/&/g, "&amp;").replace(/</g, "&lt;").replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function fmtNum(n, d) {
    if (n == null || !isFinite(n)) return "—";
    return Number(n).toLocaleString(undefined, { maximumFractionDigits: d == null ? 1 : d });
  }

  function parseRome(acqRome, acqUtc) {
    if (acqRome) return acqRome.replace(/\s+/g, " ").trim();
    if (!acqUtc) return "—";
    try {
      var dt = new Date(acqUtc);
      return dt.toISOString().replace("T", " ").replace(/\.\d+Z$/, " UTC");
    } catch (e) { return acqUtc; }
  }

  function formatUtc(acqUtc) {
    if (!acqUtc) return "";
    try {
      var d = new Date(acqUtc);
      var pad = function (n) { return String(n).padStart(2, "0"); };
      return pad(d.getUTCDate()) + " " +
        ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"][d.getUTCMonth()] +
        " " + d.getUTCFullYear() + ", " + pad(d.getUTCHours()) + ":" + pad(d.getUTCMinutes()) + " UTC";
    } catch (e) { return String(acqUtc); }
  }

  function passLabel(run) {
    var when = parseRome(run.acq_rome, run.acq_utc);
    var plat = (run.platform || "").replace(/^S1/, "Sentinel-1");
    var orbit = run.relative_orbit != null ? "R" + run.relative_orbit : "";
    var dir = (run.orbit_direction || "").toLowerCase();
    if (dir.indexOf("asc") === 0) dir = "ascending";
    else if (dir.indexOf("des") === 0) dir = "descending";
    var bits = [when];
    var right = [plat, orbit, dir].filter(Boolean).join(" · ");
    if (right) bits.push(right);
    return bits.join("  ·  ");
  }

  function niceRome(acqRome, acqUtc) {
    var m = String(acqRome || "").match(/(\d{4})-(\d{2})-(\d{2})\s+(\d{2}:\d{2})\s+(\S+)/);
    if (m) {
      var months = ["Jan","Feb","Mar","Apr","May","Jun","Jul","Aug","Sep","Oct","Nov","Dec"];
      return parseInt(m[3], 10) + " " + months[parseInt(m[2], 10) - 1] + " " + m[1] + ", " + m[4] + " " + m[5];
    }
    return parseRome(acqRome, acqUtc);
  }

  function shortLabel(run) {
    var when = niceRome(run.acq_rome, run.acq_utc);
    return when + (run.platform ? "  ·  " + run.platform : "");
  }

  function mergeSiteConfig(site) {
    if (!site) return;
    if (site.ntfy) cfg.ntfy = Object.assign({}, cfg.ntfy, site.ntfy);
    if (site.email) cfg.email = Object.assign({}, cfg.email, site.email);
    if (site.publicSiteUrl) cfg.publicSiteUrl = site.publicSiteUrl;
    if (site.dataBase) cfg.dataBase = site.dataBase;
  }

  /* ---------- map ---------- */

  function initMap() {
    var map = L.map("map", {
      zoomControl: true,
      attributionControl: true,
      minZoom: 5,
      maxZoom: 16,
      worldCopyJump: false
    });
    map.zoomControl.setPosition("topright");
    L.control.scale({ imperial: false, metric: true, position: "bottomleft" }).addTo(map);
    L.Icon.Default.imagePath = "vendor/images/";

    state.baseLayers.imagery = L.tileLayer(
      "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
      {
        attribution: "Tiles © Esri — Source: Esri, Maxar, Earthstar Geographics, and the GIS User Community",
        maxZoom: 19
      }
    );
    state.baseLayers.optical = L.tileLayer(
      "https://tiles.maps.eox.at/wmts/1.0.0/s2cloudless-2024_3857/default/GoogleMapsCompatible/{z}/{y}/{x}.jpg",
      {
        attribution: '<a href="https://s2maps.eu" target="_blank" rel="noopener">Sentinel-2 cloudless</a> by EOX · modified Copernicus Sentinel data (ESA)',
        maxZoom: 16
      }
    );
    state.baseLayers.map = L.tileLayer(
      "https://{s}.basemaps.cartocdn.com/rastertiles/voyager/{z}/{x}/{y}{r}.png",
      {
        attribution: '© <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors © <a href="https://carto.com/attributions">CARTO</a>',
        subdomains: "abcd",
        maxZoom: 20
      }
    );
    state.blankBase = L.tileLayer("", { attribution: "Radar image: Sentinel-1 (Copernicus / ESA)" });

    map.createPane("radarPane");
    map.getPane("radarPane").style.zIndex = 350;
    map.createPane("zonePane");
    map.getPane("zonePane").style.zIndex = 360;
    map.createPane("slickPane");
    map.getPane("slickPane").style.zIndex = 410;
    map.createPane("trackPane");
    map.getPane("trackPane").style.zIndex = 420;
    map.createPane("shipPane");
    map.getPane("shipPane").style.zIndex = 440;
    map.createPane("labelPane");
    map.getPane("labelPane").style.zIndex = 450;

    state.map = map;
    applyBasemap();
    map.setView([26.4, 56.1], 8);
  }

  function applyBasemap() {
    var map = state.map;
    Object.keys(state.baseLayers).forEach(function (k) {
      if (map.hasLayer(state.baseLayers[k])) map.removeLayer(state.baseLayers[k]);
    });
    if (state.basemap === "radar") {
      /* Dark empty canvas under the radar image; attribution still shown. */
      if (!map.getPane("radarBg")) {
        /* no-op, just do not add a street map */
      }
      map.attributionControl.setPrefix('<a href="https://leafletjs.com">Leaflet</a>');
    } else if (state.baseLayers[state.basemap]) {
      state.baseLayers[state.basemap].addTo(map);
    } else {
      state.baseLayers.map.addTo(map);
    }
    /* Radar mode forces the overlay on. Other modes honour the checkbox. */
    if (state.basemap === "radar") state.radarOn = true;
    updateRadarOverlay();
    document.querySelectorAll(".basemap").forEach(function (btn) {
      var on = btn.getAttribute("data-basemap") === state.basemap;
      btn.classList.toggle("active", on);
      btn.setAttribute("aria-pressed", on ? "true" : "false");
    });
    var chk = document.getElementById("radar-overlay-toggle");
    if (chk) {
      chk.checked = state.radarOn;
      chk.disabled = state.basemap === "radar";
    }
    if (state.map && state.map.getContainer()) {
      state.map.getContainer().style.background = state.basemap === "radar" ? "#1a1e22" : "#cfd8df";
    }
  }

  function updateRadarOverlay() {
    if (state.radarOverlay) {
      state.map.removeLayer(state.radarOverlay);
      state.radarOverlay = null;
    }
    var data = state.passData;
    if (!state.radarOn || !data || !data.bounds) return;
    var b = data.bounds;
    var southWest = L.latLng(b[1], b[0]);
    var northEast = L.latLng(b[3], b[2]);
    var opacity = state.basemap === "radar" ? 1 : 0.72;
    state.radarOverlay = L.imageOverlay(data.radarUrl, L.latLngBounds(southWest, northEast), {
      pane: "radarPane",
      opacity: opacity,
      interactive: false,
      crossOrigin: true
    });
    state.radarOverlay.on("error", function () {
      showStatus("Radar image not available for this pass", 4000);
    });
    state.radarOverlay.addTo(state.map);
  }

  function slickStyle(props) {
    var c = props.confidence;
    if (c === "high") return { color: "#9f1d1d", weight: 1.4, fillColor: "#dc2626", fillOpacity: 0.38, pane: "slickPane" };
    if (c === "medium") return { color: "#9a3412", weight: 1.1, fillColor: "#ea580c", fillOpacity: 0.28, pane: "slickPane" };
    return { color: "#64748b", weight: 0.8, fillColor: "#94a3b8", fillOpacity: 0.16, pane: "slickPane" };
  }

  function shipColor(status) {
    if (status === "ais_matched") return "#0f766e";
    if (status === "no_ais_broadcast_observed") return "#a16207";
    if (status === "ais_only") return "#1d4ed8";
    return "#475569";
  }

  function popupHtml(props) {
    var type = props.type;
    var kind, title;
    if (type === "slick") {
      kind = "Sea-surface feature";
      title = "Slick candidate · " + (props.confidence ? capitalize(props.confidence) + " confidence" : "Candidate");
    } else if (type === "ship") {
      kind = "Vessel detection";
      title = props.name ? escapeHtml(props.name) : "Radar vessel detection";
    } else if (type === "ais_track") {
      kind = "AIS track";
      title = props.name || (props.mmsi ? "MMSI " + props.mmsi : "Broadcast track");
    } else {
      kind = "Observation";
      title = props.id || "Feature";
    }
    var rows = [];
    if (props.map_no) rows.push(["Map ID", String(props.map_no)]);
    if (type === "slick" && props.area_km2 != null) rows.push(["Area", fmtNum(props.area_km2, 2) + " km²"]);
    if (props.wind != null) rows.push(["Local wind", fmtNum(props.wind, 1) + " m/s"]);
    if (type === "ship") {
      rows.push(["AIS status", AIS_LABEL[props.ais_status] || props.ais_status || "Not checked"]);
      if (props.mmsi) rows.push(["MMSI", String(props.mmsi)]);
      if (props.length_m) rows.push(["Est. length", fmtNum(props.length_m, 0) + " m (radar)"]);
      if (props.heading_deg != null) rows.push(["Heading (ambiguous)", fmtNum(props.heading_deg, 0) + "°"]);
    }
    if (props.lon != null && props.lat != null) {
      rows.push(["Position", fmtNum(props.lat, 4) + "° N, " + fmtNum(props.lon, 4) + "° E"]);
    }
    if (props.id) rows.push(["Record ID", '<span style="font-size:11px;word-break:break-all">' + escapeHtml(props.id) + "</span>"]);
    var dl = rows.map(function (r) {
      return "<dt>" + r[0] + "</dt><dd>" + r[1] + "</dd>";
    }).join("");
    var note = props.note ? "<p class='foot'>" + escapeHtml(props.note) + "</p>" : "";
    return (
      "<div class='popup'>" +
      "<div class='kind'>" + kind + "</div>" +
      "<h3>" + title + "</h3>" +
      "<dl>" + dl + "</dl>" +
      note +
      "<p class='foot'>Automated observation, not a confirmed identification. Look-alikes can occur, especially in low wind.</p>" +
      "</div>"
    );
  }

  function capitalize(s) { return s ? s.charAt(0).toUpperCase() + s.slice(1) : ""; }

  function layerKeyFor(props) {
    if (props.type === "slick") {
      if (props.confidence === "high") return "slickHigh";
      if (props.confidence === "medium") return "slickMedium";
      return "slickLow";
    }
    if (props.type === "ais_track") return "aisTracks";
    if (props.type === "ship") {
      if (props.ais_status === "ais_matched") return "shipMatched";
      if (props.ais_status === "no_ais_broadcast_observed") return "shipNoBroadcast";
      if (props.ais_status === "ais_only") return "shipAisOnly";
      return "shipUnverified";
    }
    return null;
  }

  function clearObsLayers() {
    Object.keys(state.layerGroups).forEach(function (k) {
      if (k === "zones") return;
      var g = state.layerGroups[k];
      if (g && state.map.hasLayer(g)) state.map.removeLayer(g);
    });
    state.numbers.forEach(function (m) { state.map.removeLayer(m); });
    state.numbers = [];
    ["slickHigh","slickMedium","slickLow","shipMatched","shipNoBroadcast","shipAisOnly","shipUnverified","aisTracks"].forEach(function (k) {
      state.layerGroups[k] = L.layerGroup();
    });
  }

  function addFeatureToLayers(feat) {
    var props = feat.properties || {};
    var key = layerKeyFor(props);
    if (!key || !feat.geometry) return;
    var group = state.layerGroups[key];
    var layer;
    if (props.type === "ship") {
      var coords = feat.geometry.coordinates;
      if (!coords) return;
      layer = L.circleMarker([coords[1], coords[0]], {
        radius: 4,
        color: "#fff",
        weight: 1,
        fillColor: shipColor(props.ais_status),
        fillOpacity: 0.95,
        pane: "shipPane"
      });
    } else if (props.type === "ais_track") {
      layer = L.geoJSON(feat, {
        pane: "trackPane",
        style: { color: "#2563eb", weight: 2, opacity: 0.85, dashArray: "4 3" }
      });
    } else {
      layer = L.geoJSON(feat, {
        pane: "slickPane",
        style: function () { return slickStyle(props); }
      });
    }
    layer.bindPopup(function () { return popupHtml(props); }, { maxWidth: 300 });
    var tip = props.type === "slick"
      ? (props.map_no ? "#" + props.map_no + " · " : "") + capitalize(props.confidence || "") + (props.area_km2 != null ? " · " + fmtNum(props.area_km2, 2) + " km²" : "")
      : (AIS_LABEL[props.ais_status] || "Vessel");
    layer.bindTooltip(tip, { sticky: true, className: "mem-tip", opacity: 0.95 });
    layer.memProps = props;
    layer.addTo(group);
    return layer;
  }


  function numberHighSlicks(features) {
    var highs = features.filter(function (f) {
      return f.properties && f.properties.type === "slick" && f.properties.confidence === "high";
    }).sort(function (a, b) {
      return (b.properties.area_km2 || 0) - (a.properties.area_km2 || 0);
    });
    features.forEach(function (f) {
      if (f.properties) delete f.properties.map_no;
    });
    highs.forEach(function (f, i) { f.properties.map_no = i + 1; });
    return highs;
  }

  function addNumberMarkers(features) {
    features.forEach(function (f) {
      var p = f.properties;
      if (p.type !== "slick" || !p.map_no || p.confidence !== "high") return;
      var lat = p.lat, lon = p.lon;
      if (lat == null || lon == null) {
        var c = centroid(f.geometry);
        if (!c) return;
        lon = c[0]; lat = c[1];
      }
      var icon = L.divIcon({
        className: "",
        html: "<div class='slick-num'>" + p.map_no + "</div>",
        iconSize: [22, 22],
        iconAnchor: [11, 11]
      });
      var m = L.marker([lat, lon], { icon: icon, pane: "labelPane", interactive: false });
      state.numbers.push(m);
      if (state.layers.slickHigh) m.addTo(state.map);
    });
  }

  function centroid(geom) {
    if (!geom) return null;
    if (geom.type === "Point") return geom.coordinates;
    var ring;
    if (geom.type === "Polygon") ring = geom.coordinates[0];
    else if (geom.type === "MultiPolygon") ring = geom.coordinates[0] && geom.coordinates[0][0];
    if (!ring || !ring.length) return null;
    var x = 0, y = 0, n = 0;
    for (var i = 0; i < ring.length; i++) {
      x += ring[i][0]; y += ring[i][1]; n++;
    }
    return n ? [x / n, y / n] : null;
  }

  function applyLayerVisibility() {
    Object.keys(state.layerGroups).forEach(function (k) {
      var g = state.layerGroups[k];
      if (!g) return;
      var on = k === "zones" ? state.layers.zones : !!state.layers[k];
      if (on) {
        if (!state.map.hasLayer(g)) g.addTo(state.map);
      } else if (state.map.hasLayer(g)) {
        state.map.removeLayer(g);
      }
    });
    state.numbers.forEach(function (m) {
      if (state.layers.slickHigh) {
        if (!state.map.hasLayer(m)) m.addTo(state.map);
      } else if (state.map.hasLayer(m)) {
        state.map.removeLayer(m);
      }
    });
  }

  function renderZones() {
    if (state.layerGroups.zones && state.map.hasLayer(state.layerGroups.zones)) {
      state.map.removeLayer(state.layerGroups.zones);
    }
    if (!state.zones) return;
    state.layerGroups.zones = L.geoJSON(state.zones, {
      pane: "zonePane",
      style: function () {
        return { color: "#0f5c61", weight: 1.6, dashArray: "6 4", fill: false, opacity: 0.85 };
      },
      onEachFeature: function (feat, layer) {
        var p = feat.properties || {};
        var name = p.name || p.zone_id || "Monitored zone";
        layer.bindPopup("<div class='popup'><div class='kind'>Monitored zone</div><h3>" + escapeHtml(name) + "</h3></div>");
      }
    });
    if (state.layers.zones) state.layerGroups.zones.addTo(state.map);
  }

  /* ---------- panel ---------- */

  function countsOf(features) {
    var c = {
      slickHigh: 0, slickMedium: 0, slickLow: 0,
      shipMatched: 0, shipNoBroadcast: 0, shipAisOnly: 0, shipUnverified: 0,
      aisTracks: 0
    };
    features.forEach(function (f) {
      var k = layerKeyFor(f.properties || {});
      if (k && c[k] != null) c[k]++;
    });
    return c;
  }

  function isLowWind(run, summary) {
    var src = Object.assign({}, summary || {}, run || {});
    if (src.low_wind === true) return true;
    var ms = src.wind_ms;
    if (typeof ms === "number" && ms < (cfg.lowWindThresholdMs || 3)) return true;
    var text = src.wind_summary || "";
    return /LOW WIND/i.test(text);
  }

  function windText(run, summary) {
    var src = Object.assign({}, summary || {}, run || {});
    if (typeof src.wind_ms === "number") return fmtNum(src.wind_ms, 1) + " m/s";
    var t = src.wind_summary || "";
    var m = t.match(/(\d+(?:\.\d+)?)\s*m\/s/);
    return m ? m[1] + " m/s" : (t || "—");
  }

  function buildPanel() {
    var run = state.runs[state.passIndex];
    var data = state.passData;
    if (!run || !data) return;
    var summary = data.summary || {};
    var features = data.features || [];
    var c = countsOf(features);
    var low = isLowWind(run, summary);

    var highList = numberHighSlicks(features);
    var slicks = features.filter(function (f) { return f.properties.type === "slick"; });

    var whenRome = niceRome(run.acq_rome || summary.acq_rome, run.acq_utc);
    var whenUtc = formatUtc(run.acq_utc || summary.acq_utc);
    var plat = (run.platform || summary.platform || "Sentinel-1").replace(/^S1/, "Sentinel-1");
    var orbit = run.relative_orbit != null ? run.relative_orbit : summary.relative_orbit;
    var dir = (run.orbit_direction || summary.orbit_direction || "").toLowerCase();
    if (dir.indexOf("asc") === 0) dir = "ascending";
    else if (dir.indexOf("des") === 0) dir = "descending";
    var aoi = run.aoi_name || summary.aoi_name || "Monitored area";

    var shipTotal = (run.ship_count != null ? run.ship_count : (c.shipMatched + c.shipNoBroadcast + c.shipAisOnly + c.shipUnverified));
    var highN = run.high_conf_spills != null ? run.high_conf_spills : c.slickHigh;
    var medN = run.med_conf_spills != null ? run.med_conf_spills : c.slickMedium;
    var lowN = run.low_conf_spills;

    var html = "";
    html += "<div class='section'><p class='kicker'>Current pass</p>";
    html += "<h2 class='pass-title' style='text-transform:none;letter-spacing:-0.015em;font-size:17px;color:var(--ink)'>" + escapeHtml(aoi) + "</h2>";
    html += "<ul class='facts'>";
    html += "<li><span class='k'>Acquired</span><span class='v'>" + escapeHtml(whenRome) + (whenUtc ? "<br><span style='color:var(--muted);font-size:12px'>" + escapeHtml(whenUtc) + "</span>" : "") + "</span></li>";
    html += "<li><span class='k'>Sensor</span><span class='v'>" + escapeHtml([plat, orbit != null ? "orbit " + orbit : "", dir, (run.resolution_m || summary.resolution_m || 20) + " m"].filter(Boolean).join(" · ")) + "</span></li>";
    html += "<li><span class='k'>Wind</span><span class='v'>" + escapeHtml(windText(run, summary)) + "</span></li>";
    html += "</ul>";
    html += "<div class='counts'>";
    html += "<div class='count-card'><span class='n'>" + fmtNum(highN, 0) + "</span><span class='l'>High-confidence slicks</span></div>";
    html += "<div class='count-card'><span class='n'>" + fmtNum(medN, 0) + "</span><span class='l'>Medium-confidence slicks</span></div>";
    html += "<div class='count-card'><span class='n'>" + fmtNum(shipTotal, 0) + "</span><span class='l'>Vessels detected</span></div>";
    html += "<div class='count-card'><span class='n'>" + fmtNum(run.ais_matched != null ? run.ais_matched : c.shipMatched, 0) + "</span><span class='l'>Matched to AIS</span></div>";
    html += "</div>";
    if (lowN) {
      html += "<p class='hint' style='margin:8px 0 0;font-size:12px;color:var(--muted)'>" + fmtNum(lowN, 0) + " low-confidence patches were recorded but are hidden on the map (often calm-sea look-alikes).</p>";
    }
    html += "</div>";

    if (low) {
      html += "<div class='banner warn' role='status'><strong>Low wind — slick detection unreliable</strong>Sea surface is unusually dark on radar below about 3 m/s, so most dark patches are look-alikes, not oil. Treat slick candidates with caution.</div>";
    }

    html += "<div class='section'><h2>Background</h2><div class='basemaps'>";
    [["optical","Optical (Sentinel-2)"],["imagery","Satellite (Esri)"],["radar","Radar (this pass)"],["map","Map"]].forEach(function (pair) {
      var on = state.basemap === pair[0];
      html += "<button type='button' class='basemap" + (on ? " active" : "") + "' data-basemap='" + pair[0] + "' aria-pressed='" + on + "'>" + pair[1] + "</button>";
    });
    html += "</div>";
    html += "<label class='layer overlay-opt'><input type='checkbox' id='radar-overlay-toggle'" + (state.radarOn ? " checked" : "") + (state.basemap === "radar" ? " disabled" : "") + "> Show radar overlay on this background</label>";
    html += "</div>";

    html += "<div class='section'><h2>Layers</h2><div class='layers'>";
    html += "<p class='layer-group-title'>Slick candidates</p>";
    html += layerRow("slickHigh", "High confidence", c.slickHigh, "slick", "#b91c1c");
    html += layerRow("slickMedium", "Medium confidence", c.slickMedium, "slick", "#c2410c");
    if (c.slickLow) html += layerRow("slickLow", "Low confidence", c.slickLow, "slick", "#64748b");
    html += "<p class='layer-group-title'>Vessels</p>";
    [
      ["shipUnverified", "Not checked against AIS", c.shipUnverified, "point", "#475569"],
      ["shipMatched", "AIS matched", c.shipMatched, "point", "#0f766e"],
      ["shipNoBroadcast", "No AIS broadcast observed", c.shipNoBroadcast, "point", "#a16207"],
      ["shipAisOnly", "AIS only", c.shipAisOnly, "point", "#1d4ed8"]
    ].forEach(function (row) {
      if (row[2] > 0) html += layerRow(row[0], row[1], row[2], row[3], row[4]);
    });
    if (c.aisTracks) html += "<p class='layer-group-title'>Other</p>" + layerRow("aisTracks", "AIS tracks", c.aisTracks, "line", "#2563eb");
    html += layerRow("zones", "Monitored zones", "", "line", "#0f5c61");
    html += "</div></div>";

    if (highList.length) {
      html += "<div class='section'><h2>High-confidence candidates</h2><ul class='slick-list'>";
      highList.forEach(function (f) {
        var p = f.properties;
        html += "<li><button type='button' data-slick-id='" + escapeHtml(p.id || "") + "' data-no='" + p.map_no + "'>";
        html += "<span class='num'>" + p.map_no + "</span>";
        html += "<span>" + fmtNum(p.area_km2, 2) + " km²</span>";
        if (p.wind != null) html += "<span class='meta'>" + fmtNum(p.wind, 1) + " m/s</span>";
        html += "</button></li>";
      });
      html += "</ul><p class='hint' style='margin:6px 0 0;font-size:12px;color:var(--muted)'>Numbers on the map match this list. Click a row to zoom.</p></div>";
    }

    html += buildSubscribe();
    html += "<p class='disclaimer'>These layers are automated Sentinel-1 observations for environmental and shipping-safety awareness. They are not legal findings and do not identify a source or intent. Dark patches on radar have many natural causes, especially in low wind or near shallow water and coastlines.</p>";

    el.panelBody.innerHTML = html;
    bindPanelEvents(slicks);
  }

  function layerRow(key, label, count, swatch, color) {
    var checked = state.layers[key] ? " checked" : "";
    var cls = "swatch" + (swatch === "point" ? " point" : swatch === "line" ? " line" : "");
    var n = (count === "" || count == null) ? "" : "<span class='count'>" + count + "</span>";
    return "<label class='layer'><input type='checkbox' data-layer='" + key + "'" + checked + "> <span class='" + cls + "' style='color:" + color + ";background:" + (swatch === "slick" ? color : "transparent") + ";opacity:" + (swatch === "slick" ? "0.85" : "1") + "'></span> " + escapeHtml(label) + n + "</label>";
  }

  function ntfyReady() {
    return cfg.ntfy && cfg.ntfy.topic && !/^YOUR_|^\s*$/i.test(cfg.ntfy.topic);
  }

  function buildSubscribe() {
    var server = (cfg.ntfy && cfg.ntfy.server) || "https://ntfy.sh";
    server = String(server).replace(/\/+$/, "");
    var topic = (cfg.ntfy && cfg.ntfy.topic) || "";
    var subUrl = ntfyReady() ? server + "/" + encodeURIComponent(topic) : "";
    var qr = subUrl ? "https://api.qrserver.com/v1/create-qr-code/?size=160x160&data=" + encodeURIComponent(subUrl) : "";

    var html = "<div class='section'><h2>Get anomaly alerts</h2><div class='subscribe'>";
    html += "<div class='sub-tabs' role='tablist'>";
    html += "<button type='button' role='tab' aria-selected='true' data-subtab='push'>Phone push (free)</button>";
    html += "<button type='button' role='tab' aria-selected='false' data-subtab='email'>Email</button>";
    html += "</div>";

    html += "<div class='sub-panel' data-subpanel='push'>";
    html += "<p>High-confidence detections can be sent as a free push notification through <a href='https://ntfy.sh' target='_blank' rel='noopener'>ntfy</a>. No account is required.</p>";
    if (ntfyReady()) {
      html += "<div class='qr-wrap'><img alt='QR code to subscribe' src='" + qr + "' width='108' height='108'>";
      html += "<div><ol class='steps'>";
      html += "<li>Install the <strong>ntfy</strong> app (iOS or Android), or open the topic in a browser.</li>";
      html += "<li>Subscribe to topic <code class='topic-code'>" + escapeHtml(topic) + "</code>.</li>";
      html += "<li>Or scan the QR code, or <a href='" + escapeHtml(subUrl) + "' target='_blank' rel='noopener'>open the topic</a>.</li>";
      html += "</ol></div></div>";
    } else {
      html += "<p class='hint'>The public ntfy topic has not been set on this site yet. The operator should put the topic name in <code>data/site-config.json</code> (the same topic the pipeline already posts to). Until then, you can still install ntfy and wait for the topic to be published here.</p>";
      html += "<ol class='steps'><li>Install the ntfy app from the App Store or Google Play.</li><li>Return here after the topic is listed, or ask the site owner for the topic name.</li></ol>";
    }
    html += "</div>";

    html += "<div class='sub-panel' data-subpanel='email' hidden>";
    html += "<p>New high-confidence bulletins can be published on this website. Subscribe and you will receive an email when a bulletin post goes out — a free option on WordPress (MailPoet or Jetpack Subscriptions).</p>";
    html += emailFormHtml();
    html += "</div></div></div>";
    return html;
  }

  function emailFormHtml() {
    var email = cfg.email || {};
    if (email.iframeSrc) {
      return "<iframe title='Email subscription' src='" + escapeHtml(email.iframeSrc) + "' style='width:100%;min-height:180px;border:0'></iframe>";
    }
    if (email.formAction) {
      var hidden = "";
      var fields = email.hiddenFields || {};
      Object.keys(fields).forEach(function (k) {
        hidden += "<input type='hidden' name='" + escapeHtml(k) + "' value='" + escapeHtml(fields[k]) + "'>";
      });
      var name = email.formEmailField || "email";
      return (
        "<form class='email-form' method='post' action='" + escapeHtml(email.formAction) + "' target='_blank'>" +
        hidden +
        "<label class='sr-only' for='sub-email'>Email address</label>" +
        "<input id='sub-email' type='email' name='" + escapeHtml(name) + "' required placeholder='you@example.com' autocomplete='email'>" +
        "<button class='btn' type='submit'>Subscribe by email</button>" +
        "</form>"
      );
    }
    if (email.subscribePage) {
      return "<a class='btn' href='" + escapeHtml(email.subscribePage) + "' target='_blank' rel='noopener'>Open email subscription</a>";
    }
    return "<p class='hint'>Email signup is not connected yet. Once the site owner enables MailPoet or Jetpack Subscriptions and adds the form address in <code>data/site-config.json</code>, a sign-up field will appear here. You can also follow posts on the host website.</p>";
  }

  function bindPanelEvents(slicks) {
    document.querySelectorAll(".basemap").forEach(function (btn) {
      btn.addEventListener("click", function () {
        state.basemap = btn.getAttribute("data-basemap");
        if (state.basemap === "radar") state.radarOn = true;
        applyBasemap();
      });
    });
    var radarChk = document.getElementById("radar-overlay-toggle");
    if (radarChk) {
      radarChk.addEventListener("change", function () {
        state.radarOn = radarChk.checked;
        updateRadarOverlay();
      });
    }
    document.querySelectorAll("input[data-layer]").forEach(function (inp) {
      inp.addEventListener("change", function () {
        state.layers[inp.getAttribute("data-layer")] = inp.checked;
        applyLayerVisibility();
      });
    });
    document.querySelectorAll("[data-slick-id], [data-no]").forEach(function (btn) {
      btn.addEventListener("click", function () {
        var no = Number(btn.getAttribute("data-no"));
        var feat = slicks.filter(function (f) { return f.properties.map_no === no; })[0];
        if (!feat) return;
        zoomToFeature(feat);
      });
    });
    document.querySelectorAll("[data-subtab]").forEach(function (tab) {
      tab.addEventListener("click", function () {
        var id = tab.getAttribute("data-subtab");
        document.querySelectorAll("[data-subtab]").forEach(function (t) {
          t.setAttribute("aria-selected", t === tab ? "true" : "false");
        });
        document.querySelectorAll("[data-subpanel]").forEach(function (p) {
          p.hidden = p.getAttribute("data-subpanel") !== id;
        });
      });
    });
  }

  function zoomToFeature(feat) {
    var layer = L.geoJSON(feat);
    var b = layer.getBounds();
    if (b.isValid()) {
      state.map.fitBounds(b.pad(0.6), { maxZoom: 13 });
    }
    /* Open a temporary popup at the centroid */
    var c = centroid(feat.geometry);
    if (c) {
      L.popup({ maxWidth: 300 }).setLatLng([c[1], c[0]]).setContent(popupHtml(feat.properties)).openOn(state.map);
    }
  }

  /* ---------- pass loading ---------- */

  function fillPassSelect() {
    el.passSelect.innerHTML = state.runs.map(function (r, i) {
      return "<option value='" + i + "'" + (i === state.passIndex ? " selected" : "") + ">" + escapeHtml(shortLabel(r)) + "</option>";
    }).join("");
    el.prev.disabled = state.passIndex >= state.runs.length - 1;
    el.next.disabled = state.passIndex <= 0;
  }

  /* Runs are newest-first, so "next" is a more recent pass (smaller index)
     and "previous" is an older pass (larger index). */
  function setPassIndex(i, opts) {
    if (i < 0 || i >= state.runs.length) return;
    state.passIndex = i;
    fillPassSelect();
    var run = state.runs[i];
    if (!opts || !opts.skipHash) {
      try { history.replaceState(null, "", "#p=" + encodeURIComponent(run.pass_id)); } catch (e) {}
    }
    showStatus("Loading " + shortLabel(run) + "…");
    Loader.loadPass(cfg, run).then(function (data) {
      state.passData = data;
      numberHighSlicks(data.features);

      clearObsLayers();
      data.features.forEach(addFeatureToLayers);
      addNumberMarkers(data.features);
      applyLayerVisibility();
      updateRadarOverlay();
      buildPanel();

      var b = data.bounds;
      if (b) {
        state.map.fitBounds([[b[1], b[0]], [b[3], b[2]]], { padding: [20, 20], maxZoom: 11 });
      }
      showStatus("");
    }).catch(function (err) {
      showStatus("");
      el.panelBody.innerHTML = "<p class='error-msg'>Could not load this pass. " + escapeHtml(err.message || err) + "</p>";
    });
  }

  function passIndexFromHash() {
    var m = (location.hash || "").match(/[#&]p=([^&]+)/);
    if (!m) return 0;
    var id = decodeURIComponent(m[1]);
    for (var i = 0; i < state.runs.length; i++) {
      if (state.runs[i].pass_id === id) return i;
    }
    return 0;
  }

  function bindChrome() {
    el.passSelect.addEventListener("change", function () {
      setPassIndex(Number(el.passSelect.value));
    });
    el.prev.addEventListener("click", function () { setPassIndex(state.passIndex + 1); });
    el.next.addEventListener("click", function () { setPassIndex(state.passIndex - 1); });
    el.toggle.addEventListener("click", function () {
      var collapsed = document.body.classList.toggle("panel-collapsed");
      el.panel.classList.toggle("collapsed", collapsed);
      el.toggle.setAttribute("aria-expanded", collapsed ? "false" : "true");
      setTimeout(function () { state.map.invalidateSize(); }, 200);
    });
    window.addEventListener("hashchange", function () {
      var i = passIndexFromHash();
      if (i !== state.passIndex) setPassIndex(i, { skipHash: true });
    });
    window.addEventListener("resize", function () { state.map.invalidateSize(); });
  }

  /* ---------- boot ---------- */

  function boot() {
    var params = new URLSearchParams(location.search);
    if (params.get("embed") === "1") document.body.classList.add("embed");
    if (params.get("data")) cfg.dataBase = params.get("data");

    initMap();
    bindChrome();

    Loader.loadSiteConfig(cfg).then(function (site) {
      mergeSiteConfig(site);
      return Promise.all([Loader.loadIndex(cfg), Loader.loadZones(cfg, { raw: {} })]);
    }).then(function (parts) {
      state.index = parts[0];
      state.runs = parts[0].runs;
      state.zones = parts[1];
      if (!state.runs.length) {
        el.panelBody.innerHTML = "<p class='error-msg'>No passes found in the data index. Check that index.json is published next to this app.</p>";
        return;
      }
      renderZones();
      setPassIndex(passIndexFromHash());
    }).catch(function (err) {
      el.panelBody.innerHTML = "<p class='error-msg'>Could not load the observation catalogue. " + escapeHtml(err.message || err) + "</p>";
    });
  }

  if (document.readyState === "loading") document.addEventListener("DOMContentLoaded", boot);
  else boot();
})();
