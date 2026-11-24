/**
 * Public site settings. Safe to edit after deploy.
 * Secrets never belong here. The ntfy topic is intentionally public
 * (anyone who should receive alerts needs it), but pick a long random
 * name and put it in data/site-config.json so you can change it without
 * editing this file.
 *
 * data/site-config.json, if present, overrides ntfy and email fields.
 */
window.MEM_CONFIG = {
  title: "Maritime Environmental Monitor",
  tagline: "Sentinel-1 observations of sea-surface features and vessels",

  /* Folder that contains index.json and per-pass subfolders.
     Local preview: ./data
     Production (SFTP): ./data  (uploaded next to this app)
     Alternative: point at a full URL such as
     https://example.com/wp-content/uploads/maritime-monitor/data */
  dataBase: "./data",

  zonesUrl: "./data/zones.geojson",
  siteConfigUrl: "./data/site-config.json",

  ntfy: {
    server: "https://ntfy.sh",
    topic: ""
  },

  email: {
    /* mailpoet | jetpack | form | page
       Recommended for a free IONOS WordPress site: MailPoet (free plan,
       up to 500 subscribers) with automatic emails on new posts in a
       "Maritime bulletins" category. Jetpack Subscriptions is the other
       good free option. See web/README.md. */
    provider: "mailpoet",
    subscribePage: "",
    formAction: "",
    formEmailField: "data[email]",
    hiddenFields: {},
    iframeSrc: ""
  },

  publicSiteUrl: "",
  defaultBasemap: "optical",
  lowWindThresholdMs: 3
};
