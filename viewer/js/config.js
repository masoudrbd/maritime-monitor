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
     Alternative: a full URL such as
     https://masoudbanafsheh.com/wp-content/maritime-monitor/data */
  dataBase: "./data",

  zonesUrl: "./data/zones.geojson",
  siteConfigUrl: "./data/site-config.json",

  ntfy: {
    server: "https://ntfy.sh",
    topic: ""
  },

  email: {
    /* The current viewer does not render a signup panel.
       Pipeline email is Brevo (coming soon; see the repository README).
       Buttondown is an alternative provider in config/v2/pipeline.json.
       These fields are leftover defaults and are not read by js/app.js. */
    provider: "buttondown",
    subscribePage: "",
    formAction: "",
    formEmailField: "email",
    hiddenFields: {},
    iframeSrc: ""
  },

  publicSiteUrl: "",
  defaultBasemap: "imagery",
  lowWindThresholdMs: 3,

  /* Site navigation (viewer header).
     project.html on the map host only redirects here.
     Italian: https://masoudbanafsheh.com/it/projects/maritime-environmental-monitor/
     Persian: https://masoudbanafsheh.com/fa/projects/maritime-environmental-monitor/ */
  homePage: "https://masoudbanafsheh.com/",
  projectPage: "https://masoudbanafsheh.com/projects/maritime-environmental-monitor/"
};
