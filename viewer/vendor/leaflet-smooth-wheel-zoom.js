/* Continuous wheel / trackpad zoom for Leaflet 1.9 (Google Maps-like).
   Uses the public setZoomAround API (Leaflet has no _setZoomAround). */
(function (factory) {
  if (typeof L === "undefined") return;
  factory(L);
}(function (L) {
  "use strict";

  L.Map.mergeOptions({
    smoothWheelZoom: true,
    smoothSensitivity: 1,
    wheelPxPerZoomLevel: 80
  });

  L.Map.SmoothWheelZoom = L.Handler.extend({
    addHooks: function () {
      L.DomEvent.on(this._map._container, "wheel", this._onWheelScroll, this);
      this._delta = 0;
      this._animating = false;
      this._targetZoom = null;
    },

    removeHooks: function () {
      L.DomEvent.off(this._map._container, "wheel", this._onWheelScroll, this);
      this._animating = false;
      this._targetZoom = null;
      this._delta = 0;
    },

    _onWheelScroll: function (e) {
      L.DomEvent.preventDefault(e);
      L.DomEvent.stopPropagation(e);
      var map = this._map;
      if (!map._loaded) return;

      /* Mac trackpad pinch arrives as a wheel event with ctrlKey. */
      var delta = -e.deltaY;
      if (e.deltaMode === 1) delta *= 16;      /* lines */
      if (e.deltaMode === 2) delta *= 100;     /* pages */
      if (e.ctrlKey) delta *= 1.4;

      this._delta += delta;
      this._zoomPoint = map.mouseEventToContainerPoint(e);
      if (map.mouseEventToLatLng) {
        this._zoomLatLng = map.mouseEventToLatLng(e);
      }

      if (map._panAnim && map._panAnim._inProgress) map._panAnim.stop();
      if (!this._animating) {
        this._animating = true;
        L.Util.requestAnimFrame(this._step, this);
      }
    },

    _step: function () {
      var map = this._map;
      if (!this._animating || !map._loaded) {
        this._animating = false;
        return;
      }
      var px = map.options.wheelPxPerZoomLevel || 80;
      var sens = map.options.smoothSensitivity || 1;
      var current = map.getZoom();
      if (this._targetZoom == null) this._targetZoom = current;

      if (this._delta) {
        this._targetZoom = map._limitZoom(this._targetZoom + (this._delta * sens) / px);
        this._delta = 0;
      }

      var target = this._targetZoom;
      var diff = target - current;
      var around = this._zoomPoint || this._zoomLatLng;
      if (target == null || around == null) {
        this._animating = false;
        this._targetZoom = null;
        return;
      }
      if (Math.abs(diff) < 0.008) {
        if (Math.abs(diff) > 0) {
          map.setZoomAround(around, target, { animate: false });
        }
        this._animating = false;
        this._targetZoom = null;
        return;
      }
      var next = current + diff * 0.35;
      map.setZoomAround(around, next, { animate: false });
      L.Util.requestAnimFrame(this._step, this);
    }
  });

  L.Map.addInitHook("addHandler", "smoothWheelZoom", L.Map.SmoothWheelZoom);
}));
