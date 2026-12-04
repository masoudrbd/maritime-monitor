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
    /* buttondown (recommended) | form | page
       Buttondown's free tier (100 subscribers) is the simplest email
       list for a static IONOS site. Set formAction to:
         https://buttondown.com/api/emails/embed-subscribe/YOUR_USERNAME
       and formEmailField to "email". See web/README.md.
       A Google Form URL can go in subscribePage if you prefer no list service. */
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
     When the website project page is live, change projectPage to:
       "https://masoudbanafsheh.com/projects/maritime-environmental-monitor/"
     Until then, Project goes to the local About page (project.html),
     which will later redirect to the site project page. */
  homePage: "https://masoudbanafsheh.com/",
  projectPage: "project.html"
};
