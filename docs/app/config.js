/* Radio Elmer web app: the account database (Supabase project "radio-elmer", sign-in by 6-digit email code).
   These two values are made to be public; the row rules in supabase/schema.sql keep each ham's radios their own.
   The secret key never goes in this file or anywhere in this repo. */
window.RE_SUPA = {
  url: "https://ozixvkeqftyffviivnkn.supabase.co",
  key: "sb_publishable_HG6sKzLbFhz8xFOl9LV5ig_oHjOzrVa"
};
/* Radio Elmer's relay for RepeaterBook data (web/relay, a Cloudflare Worker on the personal account). If it's empty,
   repeater search says it isn't on the website. */
window.RE_RELAY = "https://relay.radioelmer.org";
