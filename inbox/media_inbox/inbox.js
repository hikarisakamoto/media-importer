"use strict";
const $ = id => document.getElementById(id);
let owner = false, generation = 0, tab = "queue", paused = false;
const tell = message => { $("notice").textContent = message; };
function node(parent, tag, text = "") {
  const child = document.createElement(tag);
  child.textContent = text;
  parent.append(child);
  return child;
}
function bind(element, event, action) {
  element.addEventListener(event, async e => {
    e.preventDefault();
    tell("");
    const button = e.submitter || element;
    button.disabled = true;
    try { await action(); }
    catch (error) {
      if (error.name !== "AbortError") {
        closeDetail();
        tell(error instanceof Failure ? error.message : "Inbox unavailable. Refresh before retrying.");
      }
    } finally { button.disabled = false; }
  });
}
function button(parent, text, action, danger = false) {
  const el = node(parent, "button", text);
  if (danger) el.className = "danger";
  bind(el, "click", action);
}
function closeDetail() {
  $("modal").close();
  $("detail").replaceChildren();
}
let shared = $("preview").textContent;
$("preview").remove();
if (location.pathname === "/share") history.replaceState(null, "", "/");
function reset() {
  generation++;
  owner = false;
  closeDetail();
  document.querySelectorAll("form").forEach(f => f.reset());
  for (const id of ["jobs", "devices", "alert", "account", "current"]) $(id).replaceChildren();
  $("logout").hidden = $("home").hidden = $("owner").hidden = true;
  $("login").hidden = false;
  source();
}
class Failure extends Error {}
async function api(path, body, method = body === undefined ? "GET" : "POST") {
  const stamp = generation;
  const response = await fetch("/api/v1/" + path, {
    method, cache:"no-store", credentials:"same-origin", redirect:"error", mode:"same-origin",
    headers:body == null ? {} : {"Content-Type":"application/json"},
    body:body == null ? undefined : JSON.stringify(body)
  });
  const data = response.status === 204 ? {} : await response.json();
  if (stamp !== generation) throw new DOMException("Expired", "AbortError");
  if (response.status === 401) reset();
  if (!response.ok && !(path === "healthz" && data.reasons)) {
    throw new Failure(({400:"Check the fields and try again.", 401:"Please sign in again.",
      403:"This action is restricted.", 404:"No longer available.",
      409:path.startsWith("cleanup/") ? "Removal blocked. Check playback and select the file again." :
        data.duplicate_of ? "Already queued." : "State changed or name already used. Refresh.",
      422:"Unsupported input. Check the source or title.", 429:"Too many requests. Try later."
    })[response.status] || "Service unavailable. Refresh before retrying.");
  }
  return data;
}
let sourceVersion = 0, catalogue = false, matching = false;
$("paste").oninput = () => { sourceVersion++; };
function source() {
  sourceVersion++;
  $("matches").replaceChildren();
  $("hint").hidden = true;
  $("hint").textContent = "";
  const kind = $("kind").value;
  $("paste").value = $("item").value = $("file").value = "";
  $("ids").hidden = ["direct","stream"].includes(kind);
  $("link").hidden = !$("ids").hidden;
  $("send").textContent = kind === "stream" ? "Check locally" : "Download";
}
$("kind").onchange = source;
function offerMatches(digest, version) {
  const box = $("matches");
  button(box, "Find in TorBox", async () => {
    const page = await api("torbox/catalogue", null, "POST");
    if (version !== sourceVersion) return;
    const matches = page.files.filter(row => row.digest === digest);
    box.replaceChildren();
    node(box, "p", (matches.length ? "Same filename. Check the size and IDs before confirming."
      : "No exact filename match. Enter the IDs manually.") +
      (page.limited ? " Only the first 50 torrents were checked." : ""));
    for (const row of matches) {
      button(box, `Use item ${row.item}, file ${row.file} · ${size(row.size)}`, () => {
        $("item").value = row.item;
        $("file").value = row.file;
        tell("IDs selected. Confirm below to queue.");
      });
    }
  });
}
function numeric(id) {
  const value = $(id).value.trim();
  if (!/^\d+$/.test(value) || !Number.isSafeInteger(Number(value))) throw new Failure("Enter a numeric ID.");
  return Number(value);
}
bind($("submit"), "submit", async () => {
  const kind = $("kind").value, text = $("paste").value.trim();
  const data = {category:$("category").value};
  if (kind === "stream" && $("hint").hidden) {
    const version = sourceVersion;
    $("paste").value = "";
    const hint = await globalThis.streamHint(text);
    const digest = owner && catalogue && await globalThis.streamFilenameDigest(text);
    if (version !== sourceVersion) return;
    $("hint").textContent = (hint || "No reliable file hint.") +
      (digest ? " Compare the filename on this device or enter both IDs." :
        " Check the torrent in TorBox. An index is not a file ID. Enter both IDs to confirm.");
    if (digest) offerMatches(digest, version);
    $("hint").hidden = $("ids").hidden = false;
    $("link").hidden = true;
    $("send").textContent = "Confirm TorBox file and queue";
    tell("Nothing sent. Check the selected file.");
    return;
  }
  if (kind === "direct" && /^https:\/\/aiostreams\.elfhosted\.com\/playback\//i.test(text)) {
    const version = sourceVersion;
    $("paste").value = "";
    if (!matching) throw new Failure("TorBox matching is not enabled yet.");
    const digest = await globalThis.streamFilenameDigest(text);
    if (version !== sourceVersion) return;
    if (!digest) throw new Failure("No filename found. Use Copy video download link in Stremio.");
    const page = await api("torbox/matches", null);
    if (version !== sourceVersion) return;
    const matches = page.files.filter(row => row.digest === digest);
    if (!matches.length) throw new Failure("No exact match in the latest 50 TorBox items. Check that it’s ready or use the item and file IDs.");
    if (matches.length !== 1)
      throw new Failure("Can't verify a unique file. Ask the owner to check the TorBox selection.");
    const {item, file} = matches[0];
    data.source = {type:"torbox", kind:"torrent", item, file};
  } else if (kind === "direct") {
    let url, path;
    try { url = new URL(text); path = decodeURIComponent(url.pathname).replaceAll("\\", "/"); } catch {}
    if (!path || url.protocol !== "https:" || url.username || url.password || url.hash ||
        /[\s\\]/.test(text) || /(^|\.)(elfhosted\.com|stremio\.com|strem\.fun)\.?$/i.test(url.hostname) ||
        /\/(stream|streams|stremio|play|playback|resolve|requestdl)(\/|$)/i.test(path))
      throw new Failure("Use a direct HTTPS file link or enter TorBox IDs.");
    data.url = text;
  } else {
    data.source = {type:"torbox", kind:"torrent", item:numeric("item")};
    if (kind === "stream" || $("file").value.trim()) data.source.file = numeric("file");
  }
  $("paste").value = "";
  await api("jobs", data);
  $("submit").reset();
  $("kind").value = "direct";
  source();
  $("filter").value = "";
  await openTab("queue");
  tell("Queued.");
});
// Every size on the page goes through here: bytes, KiB, MiB, GiB or TiB by magnitude, one decimal below
// 100 of a unit and none above. An unknown size is a dash, never "NaN" or a made-up zero.
function size(n) {
  if (typeof n !== "number" || !Number.isFinite(n) || n < 0) return "–";
  if (n < 1024) return n === 1 ? "1 byte" : `${Math.round(n)} bytes`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let unit = -1;
  // 1023.5 KiB would print as "1024 KiB": move up a unit before rounding can reach 1024.
  while (unit < units.length - 1 && n >= (unit < 0 ? 1024 : 1023.5)) { n /= 1024; unit++; }
  return `${n.toFixed(n < 99.95 ? 1 : 0)} ${units[unit]}`;
}
async function changed(path, data = null) {
  await api(path, data);
  closeDetail();
  await refresh();
  tell("Request accepted.");
}
function correction(parent, path, job) {
  if (job.review_reason === "no-video") {
    node(parent, "p", "No supported video was found. A title won’t fix this. Try a direct link ending in .mp4 or .mkv, or select the video file in TorBox. You can delete the staged file here.");
    return;
  }
  const form = node(parent, "form");
  node(form, "h3", "Confirm for Watch Later");
  const fields = {};
  for (const key of ["title","year","season","episode"]) {
    const input = node(node(form, "label", key), "input");
    input.type = key === "title" ? "text" : "number";
    input.required = key === "title";
    input.autocomplete = "off";
    fields[key] = input;
  }
  node(form, "small", "Movie: optional year. Series: season and episode.");
  node(form, "button", "Import with this title");
  bind(form, "submit", () => {
    const data = {title:fields.title.value.trim()};
    for (const key of ["year","season","episode"]) {
      if (fields[key].value) data[key] = fields[key].valueAsNumber;
    }
    if (confirm("Import this file and matching subtitles into Watch Later?")) return changed(path+"fix", data);
  });
  if (job.review_reason === "confirmation-required")
    button(parent, "Use suggested names", () => {
      if (confirm("Import these files using the suggested names?")) return changed(path+"fix", {confirm:true});
    });
}
async function inspect(job) {
  const path = `jobs/${job.id}/`, panel = $("detail");
  const {items} = await api(path+"inspect", null);
  panel.replaceChildren();
  node(panel, "h2", job.review_reason || job.state);
  for (const item of items) {
    node(panel, "p", `${item.name} · ${item.role} · ${size(item.size)}`);
    if (item.confirm) button(panel, "Delete staged file", () => {
      if (confirm(`Permanently delete only ${item.name} from staging?`))
        return changed(path+"discard", {confirm:item.confirm});
    }, true);
  }
  if (job.state === "review") correction(panel, path, job);
  else button(panel, "Rescan quarantine", () => changed(path+"release"));
  $("modal").showModal();
}
async function choose(job) {
  const {files, ...source} = await api("torbox/files", {job_id:job.id});
  const panel = $("detail");
  panel.replaceChildren();
  node(panel, "h2", "Choose a file");
  for (const file of files) {
    if (!Number.isSafeInteger(source.item) || !Number.isSafeInteger(file.file)) throw new Failure("ID too large.");
    button(panel, `${file.name} · ${size(file.size)}`, () =>
      changed("torbox/select", {job_id:job.id, source:{...source, file:file.file}}));
  }
  $("modal").showModal();
}
function card(job) {
  const box = node($("jobs"), "article");
  node(box, "h3", `${job.category_hint || "auto"} · ${job.provider} · ${job.state}`);
  node(box, "small", job.id);
  if (job.expected_size) {
    const progress = node(box, "progress");
    progress.max = job.expected_size;
    const done = job.state === "imported" ? job.expected_size : job.bytes_done;
    progress.value = done || 0;
    node(box, "p", `${size(done)} of ${size(job.expected_size)}`);
  }
  if (job.review_reason || job.last_error_code) node(box, "p", job.review_reason || job.last_error_code);
  if (job.next_attempt_at) node(box, "p", `Next attempt: ${new Date(job.next_attempt_at*1000).toLocaleString()}`);
  const actions = node(box, "div");
  actions.className = "actions";
  const action = {downloading:"pause",paused:"resume",failed:"retry"}[job.state];
  if (action) button(actions, action, () => changed(`jobs/${job.id}/${action}`));
  if (["queued","downloading","paused","failed","waiting-space","pending-provider","pending-selection"].includes(job.state))
    button(actions, "Cancel", () => {
      if (confirm("Cancel job and remove its partial download?")) return changed(`jobs/${job.id}/cancel`);
    }, true);
  if (owner && ["review","quarantine"].includes(job.state)) button(actions, "Inspect", () => inspect(job));
  if (owner && job.state === "pending-selection") button(actions, "Choose file", () => choose(job));
}
let revision = 0;
async function refresh() {
  const request = ++revision;
  const filter = $("filter").value;
  const {jobs} = await api("jobs?limit=100" + (filter ? "&state="+encodeURIComponent(filter) : ""));
  if (request !== revision) return;
  $("jobs").replaceChildren();
  if (!jobs.length) node($("jobs"), "p", "No jobs here. Use Add to queue a file.");
  jobs.forEach(card);
}
async function settings() {
  const status = await api("status");
  const limits = status.limits;
  paused = status.imports.paused;
  $("current").textContent = `Imports ${paused ? "paused" : "enabled"}` +
    (limits ? ` · ${limits.max_concurrent} transfers · ${limits.max_download_mbps || "Unlimited"} Mbps` : "");
  if (!owner) return;
  $("imports").textContent = paused ? "Resume imports" : "Pause imports";
  $("limits").hidden = !limits;
  if (limits) {
    $("concurrent").value = limits.max_concurrent;
    $("speed").value = limits.max_download_mbps;
  }
  const {devices} = await api("devices");
  $("devices").replaceChildren();
  for (const device of devices) {
    const box = node($("devices"), "article");
    node(box, "h3", device.name);
    if (device.revoked_at != null) { node(box, "p", "Revoked"); continue; }
    const path = "devices/" + encodeURIComponent(device.name);
    button(box, "Rotate", () => {
      if (confirm("Invalidate this token and its sessions?")) return issue(path+"/rotate", null);
    });
    button(box, "Revoke", async () => {
      if (confirm("Revoke this device?")) { await api(path, null, "DELETE"); await settings(); }
    }, true);
  }
}
async function issue(path, data) {
  const {token} = await api(path, data);
  $("name").value = "";
  $("detail").replaceChildren();
  node($("detail"), "h2", "Save this token now");
  node($("detail"), "code", token);
  $("modal").showModal();
  await settings();
}
bind($("watch"), "click", async () => {
  if (!owner) return;
  const {items} = await api("cleanup/items", null);
  const panel = $("detail");
  panel.replaceChildren();
  node(panel, "h2", "Watch Later");
  node(panel, "p", items.length ? "Played files stay until you remove them." : "No temporary imports.");
  for (const item of items) {
    const box = node(panel, "article");
    node(box, "h3", item.relative);
    node(box, "p", item.played === true ? "Played" : item.played === false ? "Not played" : "Watch history unavailable");
    if (item.active !== false) {
      node(box, "small", item.active === true ? "Playback in progress" : "Removal unavailable: cannot check playback.");
      continue;
    }
    button(box, "Select for removal", async () => {
      const choice = await api("cleanup/select", {job_id:item.job_id, source:item.source});
      if (!box.isConnected || !$("modal").open) return;
      if (choice.relative !== item.relative || !choice.confirm) throw new Failure("File changed. Select again.");
      panel.replaceChildren();
      node(panel, "h2", "Remove this file permanently?");
      node(panel, "p", choice.relative);
      node(panel, "small", "Only this Watch Later file will be deleted. Confirm within 60 seconds or close to cancel.");
      button(panel, "Remove file", async () => {
        await api("cleanup/confirm", {confirm:choice.confirm});
        closeDetail();
        tell("File removed from Watch Later.");
      }, true);
      $("close").focus();
    });
  }
  $("modal").showModal();
});
bind($("issue"), "submit", () => issue("devices", {name:$("name").value}));
bind($("limits"), "submit", async () => {
  await api("settings/limits", {max_concurrent:numeric("concurrent"), max_download_mbps:numeric("speed")}, "PUT");
  await settings();
  tell("Limits saved.");
});
bind($("imports"), "click", async () => {
  await api("imports/" + (paused ? "resume" : "pause"), null);
  await settings();
});
async function openTab(name) {
  tab = name;
  document.querySelectorAll("[data-tab]").forEach(b => {
    $(b.dataset.tab).hidden = b.dataset.tab !== tab;
    b.setAttribute("aria-pressed", String(b.dataset.tab === tab));
  });
  if (tab !== "add") source();
  if (tab === "queue") await refresh();
  if (tab === "settings") await settings();
}
async function start() {
  const session = await api("session");
  owner = session.name === "owner";
  catalogue = session.catalogue === true;
  matching = session.match === true;
  $("owner").hidden = !owner;
  $("account").textContent = `Signed in as ${session.name}`;
  $("login").hidden = true;
  $("home").hidden = $("logout").hidden = false;
  await openTab(shared ? "add" : "queue");
  if (shared) {
    $("kind").value = "direct";
    source();
    $("paste").value = shared;
    shared = "";
    tell("Review the shared link and category before confirming.");
  }
  await health();
}
async function health() {
  const info = await api("healthz");
  $("alert").textContent = info.ready ? "" : "Needs attention: " + info.reasons.join(", ");
}
bind($("login"), "submit", async () => {
  const field = $("access").value;
  const secret = $("secret").value;
  $("secret").value = "";
  if (field === "setup") {
    await api("setup", {password:secret});
    $("access").value = "password";
    tell("Owner created. Sign in now.");
    return;
  }
  await api("login", {[field]:secret});
  await start();
});
bind($("logout"), "click", async () => { await api("logout", null); reset(); });
bind($("refresh"), "click", refresh);
bind($("filter"), "change", refresh);
for (const el of document.querySelectorAll("[data-tab]")) bind(el, "click", () => openTab(el.dataset.tab));
$("close").onclick = closeDetail;
$("modal").onclose = () => {
  // The queued close event can arrive after another dialog has opened.
  if (!$("modal").open) $("detail").replaceChildren();
};
window.addEventListener("pagehide", () => { shared = ""; reset(); });
window.addEventListener("pageshow", () => start().catch(() => { if ($("login").hidden) tell("Refresh to retry."); }));
let polling = false;
setInterval(async () => {
  if (polling || document.hidden || $("home").hidden) return;
  polling = true;
  try {
    if (tab === "queue" && !$("modal").open && !looksBusy()) await refresh(); else await api("session");
    await health();
  } catch { tell($("home").hidden ? "Please sign in again." : "Could not refresh."); }
  finally { polling = false; }
}, 10000);

function looksBusy() {
  return $("jobs").contains(document.activeElement);
}
