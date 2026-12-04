# Archived v1 map (Leaflet)

This folder is the first public map, a Leaflet page with two sample passes from November 2026.

The live map is the OpenLayers viewer in `viewer/`, published at
<https://masoudbanafsheh.com/wp-content/maritime-monitor/>.
Methods and context are on
<https://masoudbanafsheh.com/projects/maritime-environmental-monitor/>.
The current pipeline, schedule, orbits, wind, and alerts are described in the repository
[README](../README.md). Push alerts on ntfy are live. Email through Brevo is coming soon.

`/wp-content/uploads/maritime-monitor/` was an early hosting sketch. The published map is the URL above.

## Local preview

From this `web/` folder:

```bash
cd web
python3 -m http.server 8080
```

Open <http://127.0.0.1:8080/>. Opening `index.html` as a `file://` URL blocks the data requests.

The sample `radar.jpg` files are cartographic stand-ins. The loader accepts `radar.png` or `radar.jpg`.

## What this folder still contains

```
web/
  index.html
  css/app.css
  js/config.js          defaults (no secrets)
  js/loader.js
  js/app.js
  vendor/leaflet.*      Leaflet 1.9.4
  data/                 two sample passes and site-config.json
  deploy/               early upload sketch (upload_site.py, wordpress-embed.html)
```

`deploy/wordpress-embed.html` embeds the live map. `deploy/workflow-snippet.yml` and
`deploy/upload_site.py` belong to the archived v1 exporter. The live deploy is
`src/maritime_monitor/v2/deploy_sftp.py`, called from `.github/workflows/pipeline_v2.yml`.

## Attribution (this preview)

Optical basemap in this preview: [Sentinel-2 cloudless by EOX](https://s2maps.eu), modified Copernicus Sentinel data (ESA). Satellite basemap: Esri, Maxar, Earthstar Geographics. Plain map: OpenStreetMap and CARTO. Radar and detections: Copernicus Sentinel-1.
