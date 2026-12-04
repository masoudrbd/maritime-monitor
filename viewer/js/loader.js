/**
 * Data loader for the Maritime Environmental Monitor.
 *
 * Designed against docs/data_schema.md (pipeline public layout).
 * Older aliases are still accepted so a later field rename is a one-line map.
 *
 *   {dataBase}/index.json                 — { product, generated_utc, passes: [...] }
 *   {dataBase}/zones.geojson
 *   {dataBase}/{pass_id}/detections_web.geojson
 *   {dataBase}/{pass_id}/radar_overlay.png   — north-up, EPSG:4326
 *   {dataBase}/{pass_id}/summary.json        — optional
 *   {dataBase}/{pass_id}/ais_tracks.geojson  — optional
 *
 * Feature properties (schema):
 *   id, type (slick|ship|ais_only), confidence, area_km2,
 *   wind (m/s), ais_status, mmsi, low_wind_unreliable, nearest_ship_km
 *
 * Pass record (schema): pass_id, date_utc, date_rome, files.detections_web,
 *   files.radar_overlay, radar_overlay_bounds {west,south,east,north,crs},
 *   bbox, counts.*, wind_ms, low_wind, wind_summary
 */
(function (global) {
  "use strict";

  var AIS_ALIAS = {
    ais_matched: "ais_matched",
    matched: "ais_matched",
    no_ais_broadcast_observed: "no_ais_broadcast_observed",
    ais_unmatched_vessel: "no_ais_broadcast_observed",
    ais_unmatched_vessel_candidate: "no_ais_broadcast_observed",
    ais_only: "ais_only",
    unverified_no_ais_traffic: "unverified",
    unverified: "unverified",
    ais_unverified: "unverified",
    not_checked: "unverified"
  };

  function join(base, path) {
    if (!path) return base;
    if (/^https?:\/\//i.test(path)) return path;
    if (!base) return path;
    return String(base).replace(/\/+$/, "") + "/" + String(path).replace(/^\/+/, "");
  }

  function fetchJson(url) {
    return fetch(url, { cache: "no-cache" }).then(function (res) {
      if (!res.ok) throw new Error("Failed to load " + url + " (" + res.status + ")");
      return res.json();
    });
  }

  function fetchJsonOptional(url) {
    return fetch(url, { cache: "no-cache" }).then(function (res) {
      if (res.status === 404) return null;
      if (!res.ok) throw new Error("Failed to load " + url + " (" + res.status + ")");
      return res.json();
    }).catch(function () { return null; });
  }

  function firstNum(obj, keys) {
    if (!obj) return null;
    for (var i = 0; i < keys.length; i++) {
      var v = obj[keys[i]];
      if (typeof v === "number" && isFinite(v)) return v;
    }
    return null;
  }

  function firstStr(obj, keys) {
    if (!obj) return null;
    for (var i = 0; i < keys.length; i++) {
      var v = obj[keys[i]];
      if (v !== undefined && v !== null && v !== "") return v;
    }
    return null;
  }

  function parseBbox(b) {
    if (Array.isArray(b) && b.length === 4) return b.map(Number);
    if (b && typeof b === "object") {
      var w = firstNum(b, ["west", "minx", "min_lon", "lon_min", "left"]);
      var s = firstNum(b, ["south", "miny", "min_lat", "lat_min", "bottom"]);
      var e = firstNum(b, ["east", "maxx", "max_lon", "lon_max", "right"]);
      var n = firstNum(b, ["north", "maxy", "max_lat", "lat_max", "top"]);
      if ([w, s, e, n].every(function (x) { return x !== null; })) return [w, s, e, n];
    }
    return null;
  }

  function boundsFrom(run) {
    /* Prefer the radar image extent (used by the overlay). */
    return parseBbox(run.radar_overlay_bounds || run.radar_bounds || run.bounds || run.image_bounds || run.extent);
  }

  function viewBoundsFrom(run, index) {
    /* Fit the pass footprint (full swath ∩ processing region), not the dashed reference AOI. */
    return parseBbox(
      (run && (run.footprint_bbox || run.radar_overlay_bounds || run.radar_bounds || run.view_bbox || run.bbox)) ||
      (index && index.processing_bbox) ||
      (index && index.aoi && index.aoi.bbox)
    );
  }

  function fileMap(run) {
    return run.files || {};
  }

  function radarFile(run) {
    var f = fileMap(run);
    return firstStr(f, ["radar_overlay"]) || firstStr(run, ["radar_overlay", "radar_png", "radar", "radar_image", "quicklook", "quicklook_file"]) || "radar_overlay.png";
  }

  function opticalFile(run) {
    var f = fileMap(run);
    return firstStr(f, ["optical_overlay"]) || firstStr(run, ["optical_overlay"]) || null;
  }

  function dtBadge(dtHours) {
    if (dtHours == null || !isFinite(Number(dtHours))) return null;
    var adt = Math.abs(Number(dtHours));
    if (adt <= 6) return "green";
    if (adt <= 24) return "amber";
    return "red";
  }

  function formatDtHours(dtHours) {
    if (dtHours == null || !isFinite(Number(dtHours))) return "";
    var n = Number(dtHours);
    var sign = n >= 0 ? "+" : "−";
    return "Δt = " + sign + Math.abs(n).toFixed(1) + " h";
  }

  function opticalModeFromDt(dtHours, maxCompare, maxOptical) {
    if (dtHours == null || !isFinite(Number(dtHours))) return "none";
    var adt = Math.abs(Number(dtHours));
    if (adt > (maxOptical != null ? maxOptical : 72)) return "none";
    if (adt > (maxCompare != null ? maxCompare : 24)) return "view_only";
    return "compare";
  }

  function opticalMeta(run, index) {
    if (!run) return null;
    var idx = index && (index.raw || index) || {};
    var dt = run.s2_dt_hours;
    if (dt == null) dt = run.dt_hours;
    var maxCompare = run.max_compare_gap_h != null ? run.max_compare_gap_h : (idx.max_compare_gap_h != null ? idx.max_compare_gap_h : 24);
    var maxOptical = run.max_optical_gap_h != null ? run.max_optical_gap_h : (idx.max_optical_gap_h != null ? idx.max_optical_gap_h : 72);
    var mode = run.optical_mode || opticalModeFromDt(dt, maxCompare, maxOptical);
    var file = opticalFile(run);
    if (mode === "none" || (!file && (run.optical_overlay == null))) {
      /* Still return a stub so the UI can show "no optical within 3 days". */
      if (!file && mode !== "none" && dt == null) {
        return { mode: "none", warning: "no optical within 3 days", compare_ok: false };
      }
      if (mode === "none") {
        return {
          mode: "none",
          warning: run.optical_warning || "no optical within 3 days",
          compare_ok: false,
          dt_hours: dt,
          dt_label: run.s2_dt_label || formatDtHours(dt),
          badge: run.s2_dt_badge || dtBadge(dt)
        };
      }
    }
    var warning = run.optical_warning;
    if (mode === "view_only" && !warning) warning = "ships move; slicks drift — not directly comparable";
    return {
      mode: mode,
      warning: warning,
      compare_ok: mode === "compare" && !!file,
      dt_hours: dt,
      dt_label: run.s2_dt_label || formatDtHours(dt),
      badge: run.s2_dt_badge || dtBadge(dt),
      datetime_utc: run.s2_datetime_utc,
      datetime_utc_label: run.s2_datetime_utc_label,
      datetime_rome: run.s2_datetime_rome,
      cloud_pct: run.s2_cloud_pct,
      file: file,
      bounds: parseBbox(run.optical_overlay_bounds)
    };
  }

  function detectionsFile(run) {
    var f = fileMap(run);
    return firstStr(f, ["detections_web"]) || firstStr(run, ["detections_web", "detections", "detections_file", "geojson"]) || "detections_web.geojson";
  }

  function summaryFile(run) {
    var f = fileMap(run);
    return firstStr(f, ["summary"]) || firstStr(run, ["summary", "summary_file"]) || "summary.json";
  }

  /* Flatten docs/data_schema.md pass records onto the aliases the UI already reads. */
  function normalizePass(raw) {
    var counts = raw.counts || {};
    var bounds = boundsFrom(raw);
    return Object.assign({}, raw, {
      acq_utc: raw.acq_utc || raw.date_utc,
      acq_rome: raw.acq_rome || raw.date_rome,
      dir: raw.dir || raw.pass_id,
      radar_bounds: bounds,
      high_conf_spills: raw.high_conf_spills != null ? raw.high_conf_spills : counts.slicks_high,
      med_conf_spills: raw.med_conf_spills != null ? raw.med_conf_spills : counts.slicks_medium,
      low_conf_spills: raw.low_conf_spills != null ? raw.low_conf_spills : counts.slicks_low,
      spill_count: raw.spill_count != null ? raw.spill_count : counts.slicks_total,
      ship_count: raw.ship_count != null ? raw.ship_count : counts.ships,
      ais_matched: raw.ais_matched != null ? raw.ais_matched : counts.ais_matched,
      no_ais_broadcast_observed: raw.no_ais_broadcast_observed != null ? raw.no_ais_broadcast_observed : counts.no_ais_broadcast_observed
    });
  }

  function extractWind(props) {
    if (typeof props.wind === "number") return props.wind;
    var lf = props.lookalike_factors;
    if (lf && lf.wind) {
      return firstNum(lf.wind, ["wind_speed_ms", "ocn_wind_ms", "cmod5n_wind_ms"]);
    }
    return firstNum(props, ["wind_ms", "wind_speed_ms"]);
  }

  function normalizeType(props, geomType) {
    var t = String(props.type || props.feature_type || "").toLowerCase();
    if (t === "slick" || t === "oil_spill_candidate" || t === "spill" || t === "slick_candidate") return "slick";
    if (t === "ship" || t === "vessel_detection" || t === "vessel" || t === "ais_only") return t === "ais_only" ? "ais_only" : "ship";
    if (t === "ais_track" || t === "ais" || t === "track") return "ais_track";
    if (geomType === "LineString" || geomType === "MultiLineString") return "ais_track";
    if (geomType === "Point") return "ship";
    if (geomType === "Polygon" || geomType === "MultiPolygon") return "slick";
    return t || "unknown";
  }

  function normalizeFeature(feat) {
    var props = Object.assign({}, feat.properties || {});
    var geomType = feat.geometry && feat.geometry.type;
    var type = normalizeType(props, geomType);
    var ais = props.ais_status ? String(props.ais_status).toLowerCase() : null;
    props.id = firstStr(props, ["id", "detection_id"]);
    props.type = type;
    props.mmsi = firstStr(props, ["mmsi", "matched_mmsi"]);
    props.name = firstStr(props, ["name", "matched_ship_name", "ship_name"]);
    props.length_m = firstNum(props, ["length_m", "estimated_length_m"]);
    props.width_m = firstNum(props, ["width_m", "estimated_width_m"]);
    props.heading_deg = firstNum(props, ["heading_deg", "heading_deg_180"]);
    props.note = firstStr(props, ["note", "caveat_note"]);
    props.score = firstNum(props, ["score", "confidence_score"]);
    var w = extractWind(props);
    if (w !== null) props.wind = w;
    if (ais) props.ais_status = AIS_ALIAS[ais] || ais;
    return { type: "Feature", geometry: feat.geometry, properties: props };
  }

  function extendBounds(acc, geom) {
    if (!geom || !geom.coordinates) return acc;
    function walk(c) {
      if (!c) return;
      if (typeof c[0] === "number") {
        acc[0] = Math.min(acc[0], c[0]);
        acc[1] = Math.min(acc[1], c[1]);
        acc[2] = Math.max(acc[2], c[0]);
        acc[3] = Math.max(acc[3], c[1]);
      } else {
        for (var i = 0; i < c.length; i++) walk(c[i]);
      }
    }
    walk(geom.coordinates);
    return acc;
  }

  function loadIndex(cfg) {
    return fetchJson(join(cfg.dataBase, "index.json")).then(function (idx) {
      cfg._index = idx;
      var runs = (idx.passes || idx.runs || idx.items || []).slice().map(normalizePass);
      runs.sort(function (a, b) {
        return String(b.acq_utc || b.date_utc || b.date || "").localeCompare(String(a.acq_utc || a.date_utc || a.date || ""));
      });
      return { raw: idx, runs: runs };
    });
  }

  function loadSiteConfig(cfg) {
    return fetchJsonOptional(cfg.siteConfigUrl || join(cfg.dataBase, "site-config.json"));
  }

  function loadZones(cfg, index) {
    var url = cfg.zonesUrl || (index.raw && index.raw.zones && join(cfg.dataBase, index.raw.zones)) || join(cfg.dataBase, "zones.geojson");
    return fetchJsonOptional(url);
  }

  function loadCoastMask(cfg, index) {
    var url = cfg.coastMaskUrl || (index.raw && index.raw.coast_mask && join(cfg.dataBase, index.raw.coast_mask)) || join(cfg.dataBase, "coast_mask.geojson");
    return fetchJsonOptional(url);
  }

  function resolveUnderData(cfg, run, relOrName, fallbackName) {
    /* Schema paths are relative to output/ (i.e. dataBase): "<pass_id>/file".
       Legacy layouts are "<dataBase>/<dir>/<file>". */
    if (relOrName && String(relOrName).indexOf("/") !== -1) return join(cfg.dataBase, relOrName);
    var dir = run.dir || run.pass_id;
    return join(join(cfg.dataBase, dir), relOrName || fallbackName);
  }

  function loadPass(cfg, run) {
    var dir = run.dir || run.pass_id;
    var base = join(cfg.dataBase, dir);
    var detRel = detectionsFile(run);
    var sumRel = summaryFile(run);
    var radarRel = radarFile(run);
    var detUrl = resolveUnderData(cfg, run, detRel, "detections_web.geojson");
    var sumUrl = resolveUnderData(cfg, run, sumRel, "summary.json");
    var tracksUrl = join(base, firstStr(run, ["ais_tracks", "tracks"]) || "ais_tracks.geojson");
    var radarName = radarRel;
    var radarUrl = resolveUnderData(cfg, run, radarRel, "radar_overlay.png");

    return Promise.all([
      fetchJson(detUrl).catch(function () {
        return fetchJson(join(base, "detections.geojson"));
      }),
      fetchJsonOptional(sumUrl),
      fetchJsonOptional(tracksUrl)
    ]).then(function (parts) {
      var fc = parts[0] || { type: "FeatureCollection", features: [] };
      var summary = parts[1] || {};
      var tracks = parts[2];
      var features = (fc.features || []).map(normalizeFeature);

      if (tracks && tracks.features) {
        tracks.features.forEach(function (f) {
          var n = normalizeFeature(f);
          n.properties.type = n.properties.type || "ais_track";
          features.push(n);
        });
      }

      var computed = [180, 90, -180, -90];
      features.forEach(function (f) { extendBounds(computed, f.geometry); });
      var hasComputed = computed[0] < computed[2];
      var radarBounds = boundsFrom(run) || boundsFrom(summary);
      var viewBounds = viewBoundsFrom(run, cfg._index) || viewBoundsFrom(run, null) || (hasComputed ? computed : null);
      var optMeta = opticalMeta(run, cfg._index);
      var optFile = optMeta && optMeta.file;
      var opticalUrl = optFile ? resolveUnderData(cfg, run, optFile, "optical_overlay.webp") : null;
      var opticalBounds = (optMeta && optMeta.bounds) || parseBbox(run.optical_overlay_bounds);

      var seaMaskRel = (run.files && (run.files.radar_sea_mask || run.files.radar_land_mask))
        || run.radar_sea_mask || null;
      var radarSeaMaskUrl = seaMaskRel ? resolveUnderData(cfg, run, seaMaskRel, "radar_sea_mask.png") : null;
      var tilesMeta = (run && (run.radar_tiles || (run.files && run.files.radar_tiles_meta))) || null;
      var radarTiles = null;
      if (tilesMeta && (tilesMeta.tileurl || tilesMeta.url)) {
        var tpl = tilesMeta.tileurl || tilesMeta.url;
        var maskTpl = tilesMeta.maskurl || tilesMeta.maskUrl || null;
        radarTiles = {
          url: resolveUnderData(cfg, run, tpl, tpl),
          maskUrl: maskTpl ? resolveUnderData(cfg, run, maskTpl, maskTpl) : null,
          minzoom: tilesMeta.minzoom || 6,
          maxzoom: tilesMeta.maxzoom || 14,
          stretch: tilesMeta.stretch || null,
          bounds: tilesMeta.bounds_4326 || null,
          crs: "EPSG:3857"
        };
      }
      var radarCrs = run.radar_overlay_crs || (summary && summary.radar_overlay_crs) || null;
      var radarExtent = run.radar_overlay_extent || (summary && summary.radar_overlay_extent) || null;
      var metaRel = null;
      if (radarRel && /\.(webp|png)$/i.test(String(radarRel))) {
        metaRel = String(radarRel).replace(/\.(webp|png)$/i, ".json");
      } else if (run.files && run.files.radar_overlay) {
        var fo = String(run.files.radar_overlay);
        if (/\.(webp|png)$/i.test(fo)) metaRel = fo.replace(/\.(webp|png)$/i, ".json");
      }
      var metaUrl = metaRel ? resolveUnderData(cfg, run, metaRel, "radar_overlay.json") : join(base, "radar_overlay.json");
      return fetchJsonOptional(metaUrl).then(function (sidecar) {
        sidecar = sidecar || {};
        if (!radarCrs && sidecar.crs) radarCrs = sidecar.crs;
        if (!radarExtent) {
          radarExtent = sidecar.bounds_3857 || sidecar.bounds_32640 || sidecar.image_extent || sidecar.extent || null;
          if (radarExtent && sidecar.crs) radarCrs = sidecar.crs;
        }
        if (!radarCrs) radarCrs = "EPSG:4326";
        if (sidecar.stretch && !((run && run.radar_stretch) || (summary && summary.radar_stretch))) {
          /* sidecar may carry the linear-dB stretch used to encode this image */
        }
        var stretch = (run && run.radar_stretch) || (summary && summary.radar_stretch) || sidecar.stretch || (run && run.radar_overlay_bounds && run.radar_overlay_bounds.stretch) || null;
        return {
          run: run,
          summary: summary,
          features: features,
          bounds: viewBounds,
          radarBounds: radarBounds,
          radarUrl: radarUrl,
          radarName: radarName,
          radarSeaMaskUrl: radarSeaMaskUrl,
          radarTiles: radarTiles,
          radarCrs: radarCrs,
          radarExtent: radarExtent,
          dirBase: base,
          opticalUrl: opticalUrl,
          opticalBounds: opticalBounds,
          opticalMeta: optMeta,
          radarStretch: stretch
        };
      });
    });
  }

  global.MEMLoader = {
    join: join,
    fetchJson: fetchJson,
    fetchJsonOptional: fetchJsonOptional,
    loadIndex: loadIndex,
    loadSiteConfig: loadSiteConfig,
    loadZones: loadZones,
    loadCoastMask: loadCoastMask,
    loadPass: loadPass,
    boundsFrom: boundsFrom,
    viewBoundsFrom: viewBoundsFrom,
    radarFile: radarFile,
    opticalFile: opticalFile,
    opticalMeta: opticalMeta,
    formatDtHours: formatDtHours,
    dtBadge: dtBadge,
    normalizePass: normalizePass,
    normalizeFeature: normalizeFeature
  };
})(window);
