# Maritime Environmental Monitor — public map

A self-contained static map (Leaflet, no build step) that lets visitors browse Sentinel-1 passes, toggle observation layers, switch between optical, satellite, radar and plain-map backgrounds, and sign up for anomaly alerts.

Branding is deliberately neutral: environmental and shipping-safety monitoring. The interface reports **observations**, not verdicts.

The GitHub repository is private on a free plan, so GitHub Pages is not a free hosting option. Publish this folder and the observation data to the existing WordPress/IONOS host over SFTP instead.

## What visitors can do

- Pick a pass from the date list, or step backward and forward.
- Toggle layers: slick candidates by confidence, vessels by AIS status, AIS tracks when they exist, and the monitored zones.
- Switch the background to Sentinel-2 cloudless (EOX), Esri satellite imagery, the georeferenced radar image for that pass, or a plain map. Radar can also be overlaid on the optical or map backgrounds.
- Click a feature (or a high-confidence row in the side list) for its properties.
- Read the pass summary (time in CET/Rome and UTC, wind, counts) and a low-wind warning when conditions make slick detection unreliable.
- Subscribe to anomaly notifications:
  - **Push (free):** ntfy topic, with a link, instructions and a QR code once the topic is published in `data/site-config.json`.
  - **Email (free):** a form or button that posts to MailPoet / Jetpack, or opens a WordPress subscription page. See “Email alerts” below.

## Local preview

From this `web/` folder (it already includes slimmed sample data for two November 2026 Hormuz passes). The `radar.jpg` files in the sample are cartographic stand-ins (land mask and sea-surface speckle, correctly georeferenced) until the pipeline writes a real Sentinel-1 radar PNG. The loader accepts `radar.png` or `radar.jpg`.

The repository root `.gitignore` ignores all `*.png` files. `web/.gitignore` re-includes PNG files under this folder so Leaflet's icons (and future `radar.png` files) can be committed.

Preview:

```bash
cd web
python3 -m http.server 8080
```

Open <http://127.0.0.1:8080/>. Do not open `index.html` as a file:// URL — the browser will block the data requests.

To point the app at another catalogue (for example the raw `output/` folder after the pipeline starts writing the slim schema):

```
http://127.0.0.1:8080/?data=../output
```

The loader accepts both the slim feature properties (`id`, `type`, `confidence`, `area_km2`, `wind`, `ais_status`, `mmsi`) and the current pipeline names (`detection_id`, `feature_type`, …). Radar bounds are read from `index.json` as `radar_bounds: [west, south, east, north]` in EPSG:4326. If `docs/data_schema.md` appears later, only small alias tweaks in `js/loader.js` should be needed.

## Recommended public hosting path

1. **Create a public folder on IONOS** via SFTP, either:
   - `/public/wp-content/uploads/maritime-monitor` → `https://masoudbanafsheh.com/wp-content/uploads/maritime-monitor/` (this matches the current `SFTP_REMOTE_DIR` / `PUBLIC_BASE_URL` examples), or
   - `/public/maritime-monitor` → `https://masoudbanafsheh.com/maritime-monitor/` (cleaner URL; update those two environment values).
2. **Fill the GitHub Actions secrets** that are still empty: `SFTP_HOST`, `SFTP_USER`, `SFTP_PASS`, and confirm `SFTP_PORT`, `SFTP_REMOTE_DIR`, `PUBLIC_BASE_URL`. Do not put credentials in the repository or in `config.js`.
3. **Upload once** (from a machine that has the secrets in the environment, or from Actions):

   ```bash
   pip install paramiko
   python web/deploy/upload_site.py --static --data --web-root web --data-root output
   ```

   `--static` ships the app (HTML/CSS/JS/vendor plus `data/zones.geojson` and `data/site-config.json`). `--data` ships `data/index.json` and each pass folder (`detections.geojson`, `radar.png` or `radar.jpg`, `summary.json`, optional `ais_tracks.geojson`).
4. **Add the workflow step** in `web/deploy/workflow-snippet.yml` to `.github/workflows/monitor.yml` after a successful run so new passes appear on the map automatically. The snippet skips the upload when SFTP secrets are missing, so it is safe to add before the credentials are filled in.
5. **Embed the map** on a WordPress page. The IONOS “Hosting per WordPress” plan does not need a plugin for this: add a **Custom HTML** block and paste `web/deploy/wordpress-embed.html` (update the iframe `src` to your `PUBLIC_BASE_URL`). Use a full-width page template if the theme has one. `?embed=1` tightens the header for the iframe. Visitors can also open the app URL directly.

WordPress often blocks HTML uploads through the media library; SFTP avoids that. If HTML inside `wp-content/uploads` is restricted by a server rule, use `/public/maritime-monitor` instead.

## What you need to set up

### SFTP (required for the public map)

| Secret | Role |
| --- | --- |
| `SFTP_HOST` | IONOS SSH/SFTP hostname (currently empty — must be set) |
| `SFTP_USER` / `SFTP_PASS` | SFTP login (password is never printed by the uploader) |
| `SFTP_PORT` | Usually `22` |
| `SFTP_REMOTE_DIR` | Remote folder, see above |
| `PUBLIC_BASE_URL` | Public URL of that folder (no trailing slash) |

### WordPress posts (required for email alerts)

The pipeline can already create a WordPress post when it finishes (`publish.py`). Set:

| Secret | Role |
| --- | --- |
| `WP_URL` | e.g. `https://masoudbanafsheh.com` |
| `WP_USER` | A WordPress user (currently empty) |
| `WP_APP_PASSWORD` | An [application password](https://wordpress.org/documentation/article/application-passwords/) for that user (currently empty) |
| `WP_CREATE_POST` | `true` |

Create the application password under **Users → Profile → Application Passwords**. Give the user permission to publish posts and upload media.

Today the pipeline saves new posts as **drafts**. For MailPoet or Jetpack to email subscribers automatically, those posts need to be **published**. Either publish the first drafts by hand, or change the `"status": "draft"` value in `publish.py` to `"publish"` once you are happy with the wording. Putting bulletins in a dedicated category (for example “Maritime bulletins”) lets subscribers opt in to that category only.

### ntfy push (optional, free)

The monitor already posts to `NTFY_TOPIC` on `NTFY_SERVER` (default `https://ntfy.sh`). To show a subscribe link and QR code on the map, copy the **same topic name** into `web/data/site-config.json`:

```json
{
  "ntfy": { "server": "https://ntfy.sh", "topic": "your-long-random-topic" }
}
```

The topic is public by design (subscribers need it). Use a long unguessable name. Re-upload `--static` (or at least that file) after you edit it.

### Email alerts — recommended free path

For an IONOS WordPress site the simplest free options are:

1. **MailPoet, free plan (recommended)** — up to 500 subscribers, and it can email them when a post in a chosen category is published. Install MailPoet from **Plugins → Add New**, create a “Maritime bulletins” list and a subscription form, and either:
   - put the form on a page (for example `/maritime-alerts/`) and set `email.subscribePage` in `site-config.json`, or
   - paste the form’s `action` URL and hidden fields into `email.formAction` / `email.hiddenFields` so the map panel can submit the form itself, or
   - set `email.iframeSrc` to a slim page that only contains the form.
2. **Jetpack Subscriptions** — also free, but it usually emails *all* published posts, not a single category, unless you restrict what Jetpack sends. Enable Jetpack, turn on Subscriptions, and point `email.subscribePage` at the site’s subscribe page.

A standalone form service (Formspree free tier, Basin, etc.) also works with `formAction`, but then you would have to forward messages yourself. MailPoet or Jetpack is less work because the pipeline’s WordPress posts are already the bulletin.

Until one of those URLs is set, the Email tab explains that signup is not connected yet.

## File layout

```
web/
  index.html
  css/app.css
  js/config.js          defaults (no secrets)
  js/loader.js          index / GeoJSON / radar bounds (aliases listed at the top)
  js/app.js             map, layers, panel, subscriptions
  vendor/leaflet.*      Leaflet 1.9.4, vendored so the app works without a CDN
  data/
    index.json
    zones.geojson
    site-config.json    public ntfy topic + email form URLs (override config.js)
    <pass_id>/
      detections.geojson
      radar.jpg         (or radar.png — any image listed in index.json)
      summary.json
  deploy/
    upload_site.py
    workflow-snippet.yml
    wordpress-embed.html
    prepare_demo_data.py   rebuilds web/data/ from output/ for local preview
```

`js/config.js` is safe to edit after deploy. Prefer `data/site-config.json` for the ntfy topic and email form so you can change them without touching the JavaScript.

## Attribution

Optical basemap: [Sentinel-2 cloudless by EOX](https://s2maps.eu), modified Copernicus Sentinel data (ESA). Satellite basemap: Esri, Maxar, Earthstar Geographics. Plain map: OpenStreetMap and CARTO. Radar and detections: Copernicus Sentinel-1.
