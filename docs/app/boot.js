// Radio Elmer on the web: starts the desktop app's Python in this page (Pyodide) and answers the page's
// api() calls with it, so the website is the same app as the desktop. See shim.py.
// Signed in, the Radio Elmer folder is kept in the ham's account (table files) and follows them to any
// computer; without an account it stays in this browser only.
"use strict";
(function () {
  const PY = ["shim.py", "radio_app.py", "radio_tool.py", "radio_extras.py", "radio_ai.py", "rd_paths.py", "rd_vault.py", "chirp_update.py"];
  const WHEELS = ["chirp-20261106-py3-none-any.whl", "yattag-1.16.1-py3-none-any.whl", "suds-1.2.0-py3-none-any.whl"];
  const TEST = new URLSearchParams(location.search).has("test");
  const MODE_KEY = "radio-elmer-mode";
  const W = window.RE_WEB = {source: null, version: "", test: TEST, user: null, dir: ""};
  let py = null, shim = null, chain = Promise.resolve(), saveTimer = null, sb = null;
  const lsGet = k => { try { return localStorage.getItem(k); } catch { return null; } };
  const lsSet = (k, v) => { try { v === null ? localStorage.removeItem(k) : localStorage.setItem(k, v); } catch {} };
  const esc = s => String(s ?? "").replace(/[&<>"']/g, c => ({"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c]));

  // ------------------------------------------------------------------ the cover shown while starting / signing in
  function cover(html, bad) {
    let d = document.getElementById("webBoot");
    if (!d) { d = document.createElement("div"); d.id = "webBoot";
      d.style.cssText = "position:fixed;inset:0;z-index:9999;display:flex;align-items:center;justify-content:center;background:var(--bg,#f5efe2);font:16px system-ui;color:var(--ink,#2b2a24);padding:20px;overflow:auto";
      document.body.appendChild(d); }
    d.innerHTML = html ? `<div style="max-width:480px;width:100%"><div style="font-size:30px;text-align:center">📻</div><p style="text-align:center"><b>Radio Elmer</b></p>
      <div style="color:${bad ? "#9a3b1f" : "inherit"}">${html}</div></div>` : "";
    d.style.display = html ? "flex" : "none";
  }
  const coverMsg = (t, bad) => cover(`<p style="text-align:center;color:${bad ? "#9a3b1f" : "#5d5848"}">${esc(t)}</p>`);

  // ------------------------------------------------------------------ sign in (6-digit code by email) or stay in this browser
  function signIn() {
    return new Promise(done => {
      const draw = (step, email, msg, bad) => {
        cover(`<p>Sign in to keep your radios, channels and backups in your own account, so they follow you to any computer. There's no password: Radio Elmer emails you a 6-digit code.</p>
          ${step === "email" ? `<form id="wbEmail" style="display:flex;gap:8px;flex-wrap:wrap"><input type="email" id="wbE" required autocomplete="email" placeholder="you@example.com" value="${esc(email)}" style="flex:1;min-width:200px;font:inherit;padding:8px;border:1px solid #ccc;border-radius:8px">
              <button style="font:inherit;padding:8px 14px;border-radius:8px;border:0;background:#9a4f1f;color:#fff">Email me a code</button></form>`
            : `<form id="wbCode" style="display:flex;gap:8px;flex-wrap:wrap;align-items:center"><span style="flex-basis:100%">We sent a code to <b>${esc(email)}</b>. It can take a minute; check spam too.</span>
              <input id="wbC" inputmode="numeric" autocomplete="one-time-code" maxlength="8" required placeholder="6-digit code" style="width:150px;font:inherit;font-size:20px;letter-spacing:.15em;padding:8px;border:1px solid #ccc;border-radius:8px">
              <button style="font:inherit;padding:8px 14px;border-radius:8px;border:0;background:#9a4f1f;color:#fff">Sign in</button>
              <button type="button" id="wbBack" style="font:inherit;padding:6px 10px;border-radius:8px;border:1px solid #ccc;background:none">Use a different email</button></form>`}
          ${msg ? `<p style="color:${bad ? "#9a3b1f" : "#5d5848"}">${esc(msg)}</p>` : ""}
          <p style="font-size:14px;color:#5d5848;margin-top:16px">Or <button type="button" id="wbLocal" style="font:inherit;padding:4px 10px;border-radius:8px;border:1px solid #ccc;background:none">use it without an account</button>: your radios stay in this browser only. <a href="privacy.html">What Radio Elmer keeps</a>.</p>`);
        const local = document.getElementById("wbLocal");
        local.onclick = () => { lsSet(MODE_KEY, "local"); done(null); };
        if (step === "email") {
          document.getElementById("wbE").focus();
          document.getElementById("wbEmail").onsubmit = async ev => {
            ev.preventDefault(); const e = document.getElementById("wbE").value.trim();
            const r = await sb.auth.signInWithOtp({email: e});
            if (r.error && !/rate|seconds/i.test(r.error.message)) return draw("email", e, "Couldn't send the code: " + r.error.message, true);
            draw("code", e, r.error ? "A code was already sent to this address in the last minute: use the newest email." : "");
          };
        } else {
          document.getElementById("wbC").focus();
          document.getElementById("wbBack").onclick = () => draw("email", email);
          document.getElementById("wbCode").onsubmit = async ev => {
            ev.preventDefault();
            const r = await sb.auth.verifyOtp({email, token: document.getElementById("wbC").value.replace(/\D/g, ""), type: "email"});
            if (r.error || !r.data.session) return draw("code", email, "That code didn't work. Check the newest email (codes last an hour), or ask for a new one.", true);
            lsSet(MODE_KEY, "account"); done(r.data.session.user);
          };
        }
      };
      draw("email", "");
    });
  }
  async function chooseAccount() {
    if (!window.supabase || !window.RE_SUPA) return null;          // no account service reachable: this browser only
    sb = window.supabase.createClient(RE_SUPA.url, RE_SUPA.key, {auth: {persistSession: true, detectSessionInUrl: false, storageKey: "radio-elmer-auth"}});
    try { const s = (await sb.auth.getSession()).data.session; if (s) return s.user; } catch (e) { /* offline */ }
    if (lsGet(MODE_KEY) === "local") return null;
    return signIn();
  }

  // ------------------------------------------------------------------ the folder <-> the account
  // A manifest (outside the Radio Elmer folder) remembers each file's SHA-256 as last synced, so only
  // changes travel. Backups are never deleted from the account by sync; caches and logs stay local.
  const SKIP = p => /^cache\//.test(p) || /\.log(\.\d+)?$/.test(p) || /^\.export\./.test(p) || /(^|\/)\.copied-from/.test(p);
  const toHex = u8 => "\\x" + Array.from(u8, b => b.toString(16).padStart(2, "0")).join("");
  const fromHex = s => { s = String(s || "").replace(/^\\x/, ""); const o = new Uint8Array(s.length / 2); for (let i = 0; i < o.length; i++) o[i] = parseInt(s.substr(i * 2, 2), 16); return o; };
  const sha = async u8 => Array.from(new Uint8Array(await crypto.subtle.digest("SHA-256", u8)), b => b.toString(16).padStart(2, "0")).join("");
  const manPath = () => W.dir.replace(/\/Radio Elmer$/, "/sync.json");
  const readMan = () => { try { return JSON.parse(py.FS.readFile(manPath(), {encoding: "utf8"})); } catch { return {}; } };
  const writeMan = m => py.FS.writeFile(manPath(), JSON.stringify(m));
  function walk(dir, base = "", out = []) {
    for (const n of py.FS.readdir(dir)) {
      if (n === "." || n === "..") continue;
      const full = dir + "/" + n, rel = base ? base + "/" + n : n;
      if (py.FS.isDir(py.FS.stat(full).mode)) walk(full, rel, out); else if (!SKIP(rel)) out.push(rel);
    }
    return out;
  }
  const must = r => { if (r.error) throw new Error(r.error.message); return r.data; };

  async function pullAll() {
    coverMsg("Fetching your radios from your account…");
    const man = readMan(), remote = must(await sb.from("files").select("path, sha"));
    const local = new Set(walk(W.dir)), want = [];
    for (const r of remote) {
      if (!local.has(r.path)) { want.push(r.path); continue; }
      const lsha = await sha(py.FS.readFile(W.dir + "/" + r.path));
      if (lsha === r.sha) { man[r.path] = r.sha; continue; }
      if (lsha === man[r.path]) { want.push(r.path); continue; }             // only the account changed
      if (r.sha !== man[r.path] && !/^backups\//.test(r.path)) {             // both changed: keep both
        py.FS.rename(W.dir + "/" + r.path, W.dir + "/" + r.path.replace(/(\.\w+)?$/, ` (this computer ${new Date().toISOString().slice(0, 10)})$1`));
        want.push(r.path);
      }
    }
    for (let i = 0; i < want.length; i += 20) {
      const rows = must(await sb.from("files").select("path, data, sha").in("path", want.slice(i, i + 20)));
      for (const r of rows) {
        const full = W.dir + "/" + r.path;
        py.FS.mkdirTree(full.slice(0, full.lastIndexOf("/")));
        py.FS.writeFile(full, fromHex(r.data)); man[r.path] = r.sha;
      }
    }
    writeMan(man);
  }
  let pushing = null, pushErr = "";
  async function pushChanged() {
    if (!W.user || pushing) return pushing;
    pushing = (async () => {
      const man = readMan(), files = walk(W.dir);
      try {
        for (const p of files) {
          const data = py.FS.readFile(W.dir + "/" + p), s = await sha(data);
          if (s === man[p]) continue;
          must(await sb.from("files").upsert({path: p, data: toHex(data), sha: s}, {onConflict: "user_id,path"}));
          man[p] = s;
        }
        const here = new Set(files);
        for (const p of Object.keys(man)) if (!here.has(p) && !/^backups\//.test(p)) {   // removed here: remove from the account too
          must(await sb.from("files").delete().eq("path", p)); delete man[p];
        }
        writeMan(man); await fsSync(false);
        if (pushErr) { pushErr = ""; acctChip(); }
      } catch (e) {
        writeMan(man);
        if (!pushErr) { pushErr = e.message; acctChip(); if (window.say) say("Couldn't save to your account: " + e.message + ". Radio Elmer keeps trying; your work is safe in this browser.", "warn"); }
      }
    })().finally(() => { pushing = null; });
    return pushing;
  }

  // ------------------------------------------------------------------ start-up
  const fsSync = fill => new Promise(ok => py.FS.syncfs(fill, () => ok()));
  function saveSoon() { clearTimeout(saveTimer); saveTimer = setTimeout(async () => { await fsSync(false); pushChanged(); }, 1500); }
  document.addEventListener("visibilitychange", () => { if (document.visibilityState === "hidden" && py && W.dir) { fsSync(false); pushChanged(); } });

  W.ready = (async () => {
    await new Promise(r => document.readyState === "loading" ? document.addEventListener("DOMContentLoaded", r) : r());
    const engine = (async () => {
      py = await loadPyodide();
      await py.loadPackage("micropip");
      const mp = py.pyimport("micropip");
      for (const p of ["pyserial", "lark", "requests"]) await mp.install(p);
      for (const w of WHEELS) await mp.install.callKwargs(new URL("wheels/" + w, location.href).href, {deps: false});
      py.FS.mkdirTree("/app");
      for (const f of PY) py.FS.writeFile("/app/" + f, await (await fetch("py/" + f, {cache: "no-cache"})).text());
    })();
    coverMsg("Getting ready…");
    W.user = await chooseAccount();                    // the sign-in form shows while CHIRP loads behind it
    coverMsg("Getting ready: loading CHIRP's radio drivers into this page. The first time takes a minute.");
    await engine;
    py.FS.mkdirTree("/data");
    py.FS.mount(py.FS.filesystems.IDBFS, {}, "/data");
    await fsSync(true);
    W.dir = W.user ? `/data/u-${W.user.id}/Radio Elmer` : "/data/local/Radio Elmer";
    py.FS.mkdirTree(W.dir);
    if (W.user) await pullAll();
    py.globals.set("RE_DIR", W.dir);
    py.runPython("import os, sys; os.environ['RADIOELMER_DATA'] = RE_DIR; sys.path.insert(0, '/app')");
    shim = py.pyimport("shim");
    W.version = shim.start();
    await fsSync(false);
    if (W.user) pushChanged();
    cover("");
    acctChip();
    // phones and tablets (and browsers without Web Serial) can't reach a programming cable from a web page
    if (!("serial" in navigator) && !TEST) setTimeout(() => window.say && say("On this device Radio Elmer can't reach a programming cable. "
      + "You can learn, study, plan channels and look after your radios here; to read or send a radio, open radioelmer.org/app on a computer with Chrome or Edge, or use the desktop app.", "warn"), 800);
  })().catch(e => { coverMsg("Radio Elmer couldn't start: " + String(e.message || e).split("\n").filter(Boolean).pop() + ". Check your internet connection and reload.", true); throw e; });

  // ------------------------------------------------------------------ account chip in the top bar
  function acctChip() {
    const bar = document.getElementById("helpBtn"); if (!bar) return;
    let c = document.getElementById("webAcct");
    if (!c) { c = document.createElement("span"); c.id = "webAcct"; c.style.cssText = "display:inline-flex;gap:6px;align-items:center;font-size:12.5px;color:var(--muted)"; bar.parentNode.insertBefore(c, bar); }
    c.innerHTML = W.user
      ? `<span title="Your Radio Elmer folder is kept in this account">👤 ${esc(W.user.email)}${pushErr ? ` <b style="color:var(--bad)" title="${esc(pushErr)}">· not saved yet</b>` : ""}</span><button class="small" id="webAcctMenu">Account</button>`
      : `<span>Kept in this browser only</span><button class="small" id="webSignIn">Sign in</button>`;
    if (document.getElementById("webSignIn")) document.getElementById("webSignIn").onclick = () => { lsSet(MODE_KEY, null); location.reload(); };
    if (document.getElementById("webAcctMenu")) document.getElementById("webAcctMenu").onclick = acctMenu;
  }
  async function acctMenu() {
    const d = document.createElement("dialog");
    d.innerHTML = `<h2>Your account</h2><p>Signed in as <b>${esc(W.user.email)}</b>. Your Radio Elmer folder (radios, working copies, backups, settings and trips) is kept in this account and follows you to any computer.</p>
      <p class="muted" id="webAcctUse">Checking how much space it uses…</p>
      <div class="tools"><button id="webOut">Sign out</button><span style="flex:1"></span><button class="danger small" id="webDel">Delete my account…</button><button id="webClose">Close</button></div>`;
    document.body.appendChild(d); d.showModal();
    d.querySelector("#webClose").onclick = () => { d.close(); d.remove(); };
    d.querySelector("#webOut").onclick = async () => { await pushChanged(); await sb.auth.signOut(); lsSet(MODE_KEY, null); location.reload(); };
    d.querySelector("#webDel").onclick = async () => {
      if (!confirm("Delete your Radio Elmer account?\n\nThis permanently removes your account and everything kept in it: radios, working copies, backups and settings. It can't be undone. Save copies of any .img files you want first (Backups & files).")) return;
      if (prompt("To confirm, type DELETE") !== "DELETE") return;
      const r = await sb.rpc("delete_me");
      if (r.error) { alert("Couldn't delete the account: " + r.error.message); return; }
      await sb.auth.signOut(); lsSet(MODE_KEY, null); alert("Your account and everything in it has been deleted."); location.reload();
    };
    try {
      const rows = must(await sb.from("files").select("path, sha"));
      d.querySelector("#webAcctUse").textContent = `${rows.length} files in your account.`;
    } catch (e) { d.querySelector("#webAcctUse").textContent = ""; }
  }

  // ------------------------------------------------------------------ the page's requests, one at a time (like the desktop server's lock)
  W.log = () => { try { return py.FS.readFile(W.dir + "/radio_elmer.log", {encoding: "utf8"}); } catch (e) { return String(e); } };
  W.sleep = secs => new Promise(r => setTimeout(r, secs * 1000));
  // the app's online look-ups, made by the browser (shim.py decides where each may go)
  // Ask Elmer's calls to the relay, with this person's sign-in (shim.py decides what to send)
  W.ai = async (path, bodyJson) => {
    const out = (status, body) => JSON.stringify({status, body});
    if (!sb || !W.user) return out(401, {error: "Sign in to use Ask Elmer: it's part of a Radio Elmer account."});
    if (!window.RE_RELAY) return out(503, {error: "Ask Elmer isn't on the website yet."});
    try {
      const s = (await sb.auth.getSession()).data.session;
      if (!s) return out(401, {error: "Your sign-in has expired. Reload the page."});
      const r = await fetch(RE_RELAY + "/ai/" + path, {method: "POST", credentials: "omit",
        headers: {Authorization: "Bearer " + s.access_token, "Content-Type": "application/json"}, body: bodyJson});
      return out(r.status, await r.json().catch(() => ({error: r.statusText || "No answer from Radio Elmer's server."})));
    } catch (e) { return out(0, {error: "Couldn't reach Radio Elmer's server. Check your internet connection."}); }
  };
  W.fetch = async url => {
    try {
      const r = await fetch(url, {credentials: "omit"}), h = {};
      r.headers.forEach((v, k) => { h[k] = v; });
      return {status: r.status, reason: r.statusText, headers: JSON.stringify(h), body: new Uint8Array(await r.arrayBuffer())};
    } catch (e) { return {status: 0, reason: String(e.message || e), headers: "{}", body: new Uint8Array(0)}; }
  };
  W.progress = (cur, max, msg) => {
    const w = document.getElementById("progWrap"), p = document.getElementById("prog"), m = document.getElementById("progMsg");
    if (w) w.classList.remove("hidden"); if (p) p.style.width = (100 * (cur || 0) / (max || 100)).toFixed(0) + "%"; if (m) m.textContent = msg || "";
  };
  W.api = (path, body, raw) => {
    const run = async () => {
      await W.ready;
      // undefined (not null) becomes Python's None
      const out = JSON.parse(await shim.dispatch.callPromising(path, body === undefined ? undefined : JSON.stringify(body),
        raw ? new Uint8Array(raw.data) : undefined, raw ? raw.name : ""));
      if (path !== "/api/state" && path !== "/api/status") saveSoon();
      if (out.status === 404) throw new Error("This part of Radio Elmer isn't on the website yet.");
      if (out.status !== 200) throw new Error(out.body.error || "Error");
      return out.body;
    };
    const p = chain.then(run, run);
    chain = p.catch(() => {});
    return p;
  };

  // ------------------------------------------------------------------ the cable: Web Serial in Chrome and Edge; ?test uses a test radio
  W.connect = async () => {
    if (TEST) {
      const st = await W.api("/api/state"), r = (st.radios || []).find(x => x.id === st.radio) || {};
      const kind = /50X2/i.test(r.model || r.kind || "") || r.kind === "uv50x2" ? "BTECH_UV-50X2" : "Baofeng_UV-5R";
      const img = new Uint8Array(await (await fetch(`test/${kind}.img`)).arrayBuffer());
      W.source = kind === "BTECH_UV-50X2" ? new RESources.SimBTech(img) : new RESources.SimUV5R(img);
      W.source.label = "test " + kind.replace("_", " ") + " (nothing is sent to a real radio)";
      return true;
    }
    if (!("serial" in navigator)) { alert("This browser can't reach a USB programming cable. Use Chrome or Edge on a Windows, Mac, Linux or ChromeOS computer."); return false; }
    try {
      const port = await navigator.serial.requestPort();
      if (W.source && W.source.close) await W.source.close();
      W.source = new RESources.CableSource(port); W.source.label = "USB programming cable";
      return true;
    } catch (e) { return false; }                 // the person closed the picker
  };

  async function download(kind) {
    await W.ready;
    try {
      const d = shim.export_file(kind), data = d.toJs ? d.toJs() : d;
      const a = document.createElement("a");
      a.href = URL.createObjectURL(new Blob([data], {type: kind === "csv" ? "text/csv" : "application/octet-stream"}));
      a.download = `Radio Elmer ${new Date().toISOString().slice(0, 16).replace("T", " ").replace(":", "")}.${kind}`; a.click();
    } catch (e) { alert("Nothing to save yet: read your radio or open an image first."); }
  }

  // ------------------------------------------------------------------ the desktop page, said the web's way
  // Parts of the page that only make sense on the desktop (installing CHIRP versions, the folder on disk,
  // the online-receiver proxy) are replaced or hidden; the rest is the desktop app unchanged.
  function webPage() {
    const $ = id => document.getElementById(id), css = document.createElement("style");
    css.textContent = `nav button[data-tab="listen"],#loadKitPlan,#prOpen{display:none!important}`;
    document.head.appendChild(css);
    const card = el => el && el.closest(".card");
    const chirp = card($("chBody"));
    if (chirp) chirp.innerHTML = `<h2>CHIRP radio drivers</h2><p>The website uses the CHIRP radio drivers that come with this version of Radio Elmer. They're updated whenever Radio Elmer is. The desktop app can also install newer CHIRP versions from chirpmyradio.com.</p>
      <div class="hidden"><div id="chBody"></div><span id="chStep"></span><input type="file" id="chFile"></div>`;   // the page's own code still fills these
    const folder = card($("appDataDir"));
    if (folder) folder.innerHTML = `<h2>Your Radio Elmer folder</h2><p>${W.user
      ? `Your licence, settings, radios' working copies, backups and trips are kept in your account (${esc(W.user.email)}), so they follow you to any computer. <b>Account</b> at the top of the screen has sign out and delete.`
      : `Your licence, settings, radios' working copies, backups and trips are kept in this browser only. <b>Sign in</b> at the top of the screen to keep them in an account instead, so they follow you to any computer.`}</p>
      <p class="muted">To keep a copy of a radio, use <b>Backups &amp; files → Save a copy (.img)</b>. <a href="privacy.html">What Radio Elmer keeps</a>.</p>
      <p class="hidden" id="appDataDir"></p>`;
    if ($("prSave")) $("prSave").onclick = async () => {      // the problem report is downloaded instead of saved in a folder
      try {
        const r = await W.api("/api/problem-report", {image: $("prImage").checked});
        const d = shim.read_file(r.path), a = document.createElement("a");
        a.href = URL.createObjectURL(new Blob([d.toJs ? d.toJs() : d], {type: "application/zip"}));
        a.download = r.path.split("/").pop(); a.click();
        $("prMsg").textContent = "Downloaded. Look inside before you send it.";
      } catch (e) { $("prMsg").textContent = e.message; }
    };
    const realAiSetup = window.loadAiSetup;
    window.loadAiSetup = async () => {
      let st = {};
      try { await W.api("/api/ai"); st = JSON.parse(shim.ai_status()); } catch (e) { st = {error: e.message}; }
      if (st.admin) {                       // the site admin: the usual AI setup, said the website's way
        const done = await realAiSetup();
        document.querySelectorAll("#tab-aisetup p, #tab-aisetup span").forEach(el => {
          if (/Your key is kept on this computer only/.test(el.textContent) && !el.querySelector("*:not(b)"))
            el.innerHTML = el.innerHTML.replace(/Your key is kept on this computer only[^.]*\./, "On the website, the key is kept on Radio Elmer's server, sealed with AES-256 encryption, never sent to a browser, and used for every signed-in user's questions up to the daily limit (" + (st.daily_limit || "no") + " a day).");
        });
        const tier = document.getElementById("aiTier");
        if (tier && !document.getElementById("webLimit")) {
          tier.closest("div, p, label").insertAdjacentHTML("afterend", `<p id="webLimitRow" style="margin:10px 0 0">
            <label>Questions per person per day <input type="number" id="webLimit" min="0" max="1000" style="width:90px" value="${st.daily_limit ?? 100}"></label>
            <span class="muted" style="font-size:13px"> Everyone signed in uses your key, up to this many questions a day; you're never limited. 0 switches Ask Elmer off for everyone else.</span></p>`);
          document.getElementById("webLimit").onchange = async ev => {
            try { await W.api("/api/ai-setup", {op: "costs", daily_limit: +ev.target.value}); window.say && say("Saved.", "good"); }
            catch (e) { window.say && say(e.message, "bad"); }
          };
        }
        return done;
      }
      const sec = $("tab-aisetup"); if (!sec) return;
      sec.querySelectorAll(".webAiNote").forEach(n => n.remove());
      [...sec.children].forEach(c => c.classList.add("hidden"));
      sec.insertAdjacentHTML("afterbegin", `<div class="card webAiNote"><h2>Ask Elmer's AI</h2>${st.error
        ? `<p>${esc(st.error)}</p>`
        : st.configured ? `<p>On the website, Elmer's answers come from <b>${esc(st.provider_name)}</b> (${esc(st.model)}), set up by Radio Elmer. There's nothing for you to set up, and no key of yours is needed.</p>
          ${st.daily_limit ? `<p class="muted">Up to ${st.daily_limit} questions a day${st.left !== null && st.left !== undefined ? `; ${st.left} left today` : ""}.</p>` : ""}`
        : `<p>Ask Elmer isn't switched on for the website yet.</p>`}
        <p class="muted">Elmer is optional: everything else in Radio Elmer works without it. In the desktop app you can use your own AI key instead.</p>
        <p><button class="small" id="webAiBack">← Ask Elmer</button></p></div>`);
      $("webAiBack").onclick = () => showTab("elmer");
    };
    for (const [tab, what] of window.RE_RELAY ? [] : [["repeaters", "Repeater search"]]) {
      const sec = $("tab-" + tab); if (!sec) continue;
      sec.insertAdjacentHTML("afterbegin", `<p class="msg warn">${what} isn't on the website yet: it needs Radio Elmer's online look-ups, which are coming. It works in the desktop app.${
        tab === "license" ? " Here, type your call sign, class and expiry by hand." : tab === "repeaters" ? " Here, add a repeater by hand on the Channels tab." : " Here, add the weather frequencies by hand on the Channels tab (162.400 to 162.550 MHz)."}</p>`);
    }
  }

  // after the page's own script has set itself up: the web's own cable button and downloads
  window.addEventListener("load", () => {
    W.ready.then(webPage).catch(() => {});
    const rp = document.getElementById("refreshPorts");
    if (rp) { rp.title = "Connect the programming cable"; rp.onclick = async () => { if (await W.connect()) loadPorts(); }; }
    for (const [id, kind] of [["exportLink", "img"], ["exportCsv", "csv"]]) {
      const a = document.getElementById(id); if (a) a.addEventListener("click", ev => { ev.preventDefault(); download(kind); });
    }
  });
})();
