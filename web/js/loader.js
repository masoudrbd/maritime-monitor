/**
 * Data loader for the Maritime Environmental Monitor.
 *
 * Designed against this layout (also described in docs/data_schema.md
 * when that file is present). Field names are accepted in several
 * aliases so a later pipeline change is a one-line map, not a rewrite.
 *
 *   {dataBase}/index.json
 *   {dataBase}/zones.geojson
 *   {dataBase}/{dir}/detections.geojson   — high/medium slicks + ships
 *                                          (+ ais tracks if present)
 *   {dataBase}/{dir}/radar.png|jpg        — georeferenced, EPSG:4326
 *   {dataBase}/{dir}/summary.json         — optional extra metadata
 *   {dataBase}/{dir}/ais_tracks.geojson   — optional
 *
 * Feature properties (preferred):
 *   id, type (slick|ship|ais_track), confidence, area_km2,
 *   wind (m/s), ais_status, mmsi
 *
 * Legacy aliases also recognised:
 *   detection_id, feature_type (oil_spill_candidate|vessel_detection),
 *   matched_mmsi, estimated_length_m, caveat_note, lookalike_factors.wind
 *
 * index.json run record (preferred):
 *   pass_id, acq_utc, acq_rome, dir, detections, radar_png,
 *   radar_bounds [west,south,east,north] in EPSG:4326,
 *   wind_ms, low_wind, wind_summary, high_conf_spills, med_conf_spills,
 *   ship_count, ais_matched, no_ais_broadcast_observed, ais_only_count
 */
(function (global) {
  "use strict";

  var AIS_ALIAS = {
    ais_matched: "ais_matched",
    matched: "ais_matched",
    no_ais_broadcast_observed: "no_ais_broadcast_observed",
    ais_unmatched_vessel: "no_ais_broadcast_observed",
    ais_unmatched_vessel: "no_ais_broadcast_observed",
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

  function boundsFrom(run) {
    var b = run.radar_bounds || run.bounds || run.image_bounds || run.extent || run.bbox;
    if (Array.isArray(b) && b.length === 4) {
      return b.map(Number);
    }
    if (b && typeof b === "object") {
      var w = firstNum(b, ["west", "minx", "min_lon", "lon_min", "left"]);
      var s = firstNum(b, ["south", "miny", "min_lat", "lat_min", "bottom"]);
      var e = firstNum(b, ["east", "maxx", "max_lon", "lon_max", "right"]);
      var n = firstNum(b, ["north", "maxy", "max_lat", "lat_max", "top"]);
      if ([w, s, e, n].every(function (x) { return x !== null; })) return [w, s, e, n];
    }
    return null;
  }

  function radarFile(run) {
    return firstStr(run, ["radar_png", "radar", "radar_image", "quicklook", "quicklook_file"]) || "radar.png";
  }

  function detectionsFile(run) {
    return firstStr(run, ["detections", "detections_file", "geojson"]) || "detections.geojson";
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
    if (t === "ship" || t === "vessel_detection" || t === "vessel") return "ship";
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
      var runs = (idx.runs || idx.passes || idx.items || []).slice();
      runs.sort(function (a, b) {
        return String(b.acq_utc || b.date || "").localeCompare(String(a.acq_utc || a.date || ""));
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

  function loadPass(cfg, run) {
    var dir = run.dir || run.pass_id;
    var base = join(cfg.dataBase, dir);
    var detUrl = join(base, detectionsFile(run));
    var sumUrl = join(base, firstStr(run, ["summary", "summary_file"]) || "summary.json");
    var tracksUrl = join(base, firstStr(run, ["ais_tracks", "tracks"]) || "ais_tracks.geojson");
    var radarName = radarFile(run);

    return Promise.all([
      fetchJson(detUrl),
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
      var bounds = boundsFrom(run) || boundsFrom(summary) || (hasComputed ? computed : null);

      var radarUrl = join(base, radarName);
      return {
        run: run,
        summary: summary,
        features: features,
        bounds: bounds,
        radarUrl: radarUrl,
        radarName: radarName,
        dirBase: base
      };
    });
  }

  global.MEMLoader = {
    join: join,
    fetchJson: fetchJson,
    fetchJsonOptional: fetchJsonOptional,
    loadIndex: loadIndex,
    loadSiteConfig: loadSiteConfig,
    loadZones: loadZones,
    loadPass: loadPass,
    boundsFrom: boundsFrom,
    radarFile: radarFile,
    normalizeFeature: normalizeFeature
  };
})(window);
