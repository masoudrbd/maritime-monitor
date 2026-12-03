/**
 * WGS84 geographic <-> UTM (WGS84 ellipsoid). Zone from longitude.
 */
(function (global) {
  "use strict";
  var A = 6378137.0;
  var F = 1 / 298.257223563;
  var K0 = 0.9996;
  var E2 = F * (2 - F);
  var EP2 = E2 / (1 - E2);
  var E4 = E2 * E2;
  var E6 = E4 * E2;

  function zoneFromLon(lon) {
    var z = Math.floor((lon + 180) / 6) + 1;
    if (z < 1) z = 1;
    if (z > 60) z = 60;
    return z;
  }

  function wgs84ToUtm(lon, lat) {
    var zone = zoneFromLon(lon);
    var lon0 = ((zone - 1) * 6 - 180 + 3) * Math.PI / 180;
    var latR = lat * Math.PI / 180;
    var lonR = lon * Math.PI / 180;
    var N = A / Math.sqrt(1 - E2 * Math.sin(latR) * Math.sin(latR));
    var T = Math.tan(latR) * Math.tan(latR);
    var C = EP2 * Math.cos(latR) * Math.cos(latR);
    var A0 = Math.cos(latR) * (lonR - lon0);
    var M = A * (
      (1 - E2 / 4 - 3 * E4 / 64 - 5 * E6 / 256) * latR
      - (3 * E2 / 8 + 3 * E4 / 32 + 45 * E6 / 1024) * Math.sin(2 * latR)
      + (15 * E4 / 256 + 45 * E6 / 1024) * Math.sin(4 * latR)
      - (35 * E6 / 3072) * Math.sin(6 * latR)
    );
    var easting = K0 * N * (
      A0 + (1 - T + C) * Math.pow(A0, 3) / 6
      + (5 - 18 * T + T * T + 72 * C - 58 * EP2) * Math.pow(A0, 5) / 120
    ) + 500000;
    var northing = K0 * (M + N * Math.tan(latR) * (
      A0 * A0 / 2
      + (5 - T + 9 * C + 4 * C * C) * Math.pow(A0, 4) / 24
      + (61 - 58 * T + T * T + 600 * C - 330 * EP2) * Math.pow(A0, 6) / 720
    ));
    var hemi = lat >= 0 ? "N" : "S";
    if (lat < 0) northing += 10000000;
    return { zone: zone, hemi: hemi, label: zone + hemi, easting: easting, northing: northing };
  }

  function formatUtm(u, digits) {
    digits = digits == null ? 1 : digits;
    return "UTM " + u.label + "  " + u.easting.toFixed(digits) + " E  " + u.northing.toFixed(digits) + " N";
  }

  function formatLatLon(lat, lon, d) {
    d = d == null ? 5 : d;
    var ns = lat >= 0 ? "N" : "S";
    var ew = lon >= 0 ? "E" : "W";
    return Math.abs(lat).toFixed(d) + "° " + ns + "  " + Math.abs(lon).toFixed(d) + "° " + ew;
  }

  global.MEMUtm = { zoneFromLon: zoneFromLon, wgs84ToUtm: wgs84ToUtm, formatUtm: formatUtm, formatLatLon: formatLatLon };
})(window);
