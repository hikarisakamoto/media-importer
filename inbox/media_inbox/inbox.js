"use strict";
// The words a person sees for the codes the inbox sends. Each table is written as plain JSON so that
// inbox/tests/test_page.py can read it and compare it with the server's own lists. A code missing
// here is shown as it is.
// Job states: [short label, what the person can do or expect, or ""].
const STATES = {
  "queued": ["Waiting to start", "It starts when a download slot is free."],
  "resolving": ["Getting the file", ""],
  "pending-selection": ["Choose a file", "The torrent has several files. The owner picks the one to download."],
  "pending-provider": ["Waiting for TorBox", "TorBox is still preparing the file. Nothing to do."],
  "waiting-space": ["Waiting for disk space", "It starts when there is enough free space. Ask the owner if it stays here."],
  "downloading": ["Downloading", ""],
  "paused": ["Paused", "Press Resume to continue."],
  "link-expired": ["Link stopped working", "The inbox asks for a fresh link. If it stays here, cancel it and add the link again."],
  "verifying": ["Checking the file", ""],
  "organising": ["Adding to the library", ""],
  "waiting-library": ["Waiting for the library", "The library is busy or full. The inbox tries again in 10 minutes."],
  "review": ["Needs a check", "The owner must check it before it is added to the library."],
  "quarantine": ["Held for safety", "The download holds something unsafe. The owner must check it."],
  "failed": ["Failed", "Retry to try again, or cancel it."],
  "cancelled": ["Cancelled", ""],
  "imported": ["In the library", ""]
};
// The same for a review or quarantine whose decision is recorded ("decided") and not carried out yet: by the
// owner, or by the inbox itself where it accepts single videos. Nobody has to do anything, and until the
// files are checked again the server refuses to inspect it.
const DECIDED = {
  "review": ["Accepted, checking the file", "The inbox checks the file again before adding it. A large file takes a few minutes."],
  "quarantine": ["Scanning again", "The inbox scans the files again. Nothing to do."]
};
// A second look at a file the video check held ("decided", with a reason in RECHECK).
const CHECKING = ["Checking again", "The inbox reads the whole file again. A large file takes a few minutes."];
// Why a job failed or waits for a check (last_error_code and review_reason): one sentence each.
const REASONS = {
  "retry-exhausted": "Eight attempts failed. Retry later, or check the link.",
  "recheck-source": "The download stopped. The inbox is checking the link again.",
  "link-expired-resubmit": "The link has expired. Cancel this and add a fresh link.",
  "object-missing": "The file is no longer there. Check the link or the TorBox item.",
  "source-unavailable": "The source is not available. Try again later.",
  "invalid-response": "The source answered in a way the inbox does not accept. Try again later or use another link.",
  "unsafe-source": "The link leads somewhere the inbox does not download from. Use another link.",
  "provider-denied": "TorBox refused the request. Ask the owner to check the TorBox account.",
  "provider-key-exposed": "TorBox sent a link that showed the account key, so it was not used. Ask the owner.",
  "provider-unavailable": "TorBox could not be reached. Try again later.",
  "archive": "The download is an archive. The inbox does not unpack archives.",
  "unknown": "The download holds a file of a type the inbox does not know.",
  "name": "A file name is not allowed.",
  "unmatched": "A subtitle does not match any video.",
  "limit": "The download has too many files or folders.",
  "empty": "The download is empty.",
  "no-video": "No supported video was found.",
  "unreadable": "A file could not be read.",
  "executable": "The download holds a program. It was held for safety.",
  "shortcut": "The download holds a shortcut. It was held for safety.",
  "spoof": "A file name pretends to be another type. It was held for safety.",
  "symlink": "The download holds a link to another place. It was held for safety.",
  "special": "The download holds a file that is not a normal file. It was held for safety.",
  "hardlink": "A file is shared with another place. It was held for safety.",
  "race": "Files changed while they were checked. It was held for safety.",
  "mount": "The download crosses into another disk. It was held for safety.",
  "unsupported": "The download holds files the inbox cannot add to the library.",
  "size": "The size is not what the source said.",
  "changed": "The files changed since the last check. Check them again.",
  "title": "The title could not be read from the file name. The owner can enter it.",
  "confirmation-required": "The owner must confirm the suggested names.",
  "container": "The video format does not match its file name.",
  "probe": "The video could not be checked.",
  "stream": "No video picture was found in the file.",
  "duration": "The video length could not be read.",
  "head": "The start of the video could not be read. It may be damaged.",
  "tail": "The picture seems to stop before the end. The file may be cut short.",
  "sample": "This looks like a short sample, not the full video.",
  "timeout": "Checking the video took too long.",
  "unverified-size": "The size could not be confirmed.",
  "unsafe": "A file name is not safe to use.",
  "extra": "The download holds samples or extras the inbox cannot name.",
  "conflicting-years": "The file names show different years.",
  "ambiguous": "The name could mean more than one title or edition.",
  "numbering": "The season or episode number is unclear.",
  "parse": "The file name could not be read.",
  "pack": "This looks like several titles or episodes together.",
  "sidecar": "A subtitle cannot be matched to its video.",
  "length": "A name would be too long.",
  "collision": "Two files would get the same name.",
  "duplicate": "This video is already in the library.",
  "alternate-version": "Another version of this title is already in the library.",
  "placement-held": "Adding to the library is on hold. The inbox tries again in 10 minutes.",
  "dispatch-refused": "The download could not be started safely.",
  "placement-failed": "Adding to the library kept failing. The owner can fix the title, confirm again or delete it.",
  "paused-by-inbox": "The inbox paused it because downloads could not run. It resumes by itself."
};
// Refusals the server names in a reply ("reason", else "error"). Plain status words cover the rest.
const REFUSALS = {
  "invalid-input": "The request was not accepted. Check the link, the category and the title.",
  "unsupported-source": "This kind of link is not supported. Use a direct file link or TorBox IDs.",
  "invalid-selection": "The item or file ID is not valid.",
  "characters": "The link has spaces or characters a link cannot have. Copy it again.",
  "host": "The link's host name is not a public name. Check the link.",
  "port": "The link uses a port the inbox does not allow.",
  "scheme": "The link must start with https:// (or http:// where this inbox allows it).",
  "credentials": "Links with a user name or password are not accepted.",
  "addon": "This is a streaming add-on or playback link, not a file. In Stremio, use Copy video download link.",
  "provider-disabled": "TorBox items are not accepted on this inbox. Use a direct file link.",
  "requests-full": "Too many devices are waiting for the owner. Try again later.",
  "not-accepted": "The owner did not accept this device. Try again tomorrow.",
  "link-unreadable": "The inbox could not read which torrent this link plays. Copy the link again in Stremio, or enter the TorBox IDs.",
  "link-unreachable": "The link's add-on did not answer. Try again in a moment.",
  "not-cached": "This torrent is not in your TorBox list and TorBox does not have it ready, so nothing was added. Add it in TorBox first.",
  "address": "The link points to a private address. Use a public link.",
  "dns": "The link's host name could not be found. Check the link.",
  "redirect": "The link redirects somewhere the inbox does not follow.",
  "redirects": "The link redirects too many times.",
  "downgrade": "The link redirects from https to plain http, which the inbox does not follow.",
  "rate-limit": "Too many links added in the last hour. Try again later.",
  "queue-full": "The queue is full. Wait for some downloads to finish.",
  "provider-backoff": "TorBox asked the inbox to wait. Try again in a few minutes.",
  "busy": "The inbox is busy. Try again in a moment.",
  "denied": "The inbox refused this request. Refresh and try again.",
  "body-too-large": "Too much was sent at once. Paste only the link.",
  "link-expired-resubmit": "The link has expired. Cancel this and add a fresh link.",
  "object-missing": "The file is no longer there. Check the link or the TorBox item.",
  "invalid-response": "The source answered in a way the inbox does not accept. Try again later or use another link.",
  "unsafe-source": "The link leads somewhere the inbox does not download from. Use another link.",
  "provider-denied": "TorBox refused the request. Ask the owner to check the TorBox account.",
  "provider-key-exposed": "TorBox sent a link that showed the account key, so it was not used. Ask the owner.",
  "provider-unavailable": "TorBox could not be reached. Try again later."
};
// Health checks that are not passing (the "reasons" of /api/v1/healthz), named for the person who reads them.
const CHECKS = {
  "database": "queue database",
  "aria2": "download engine",
  "egress": "network filter",
  "library": "library disk",
  "storage": "download disk",
  "backup": "nightly backup",
  "configured": "health checks not set up"
};
// The states in which the server accepts each job control the page offers: its own table of controls,
// less the states where it then refuses one. It refuses to cancel "verifying" always and
// "waiting-library" because the job's library plan is already written. A review or quarantine held for
// the owner's check is not cancellable either. A review the inbox set aside before its files were
// checked (no reason, or a reason in SET_ASIDE) has no snapshot: the server refuses to inspect it, and
// only cancelling it can move it on. test_page.py checks all of this.
const CONTROLS = {
  "pause": ["downloading"],
  "resume": ["paused"],
  "retry": ["failed"],
  "cancel": ["queued", "resolving", "pending-selection", "pending-provider", "waiting-space", "downloading",
             "paused", "link-expired", "failed"]
};
// Review reasons the server gives without a snapshot of the files (Queue.review_dispatch).
const SET_ASIDE = ["dispatch-refused"];
// Review reasons of the video check that a second look may change (organise.RECHECK), offered as Check again
// to anyone, and those the owner may set aside (organise.ANYWAY). test_page.py checks both.
const RECHECK = ["probe", "stream", "duration", "head", "tail", "timeout"];
const ANYWAY = ["duration", "head", "tail"];
// The code of a paused job the inbox paused itself (Queue.hold). It resumes by itself; Pause keeps it paused.
const INBOX_PAUSED = ["paused-by-inbox"];
// The states in which the server lets the owner forget a job (POST jobs/<id>/forget): its source may then
// be added again. Not offered again once the job is "forgotten". test_page.py checks this too.
const FORGET = ["imported"];
const unchecked = job => ["review", "quarantine"].includes(job.state) &&
  (!job.review_reason || SET_ASIDE.includes(job.review_reason));
const decided = job => job.decided === true && Boolean(entry(DECIDED, job.state));
const held = job => ["review", "quarantine"].includes(job.state) && !unchecked(job) && !decided(job);
const recheckable = job => job.state === "review" && RECHECK.includes(job.review_reason);
const waivable = job => job.state === "review" && ANYWAY.includes(job.review_reason);
// Only the owner can move these on (Inspect, Choose file).
const ownerOnly = job => held(job) || job.state === "pending-selection";
const inboxPaused = job => job.state === "paused" && INBOX_PAUSED.includes(job.last_error_code);
const allowed = (action, job) => CONTROLS[action].includes(job.state) || (action === "cancel" && unchecked(job)) ||
  (action === "pause" && inboxPaused(job));
// Only the table's own entries: a code such as "constructor" must not reach Object.prototype.
const entry = (table, code) => typeof code === "string" && Object.prototype.hasOwnProperty.call(table, code) ?
  table[code] : undefined;
const stateLabel = state => (entry(STATES, state) || [state])[0];
// The words of a recorded decision: of a second look, or of an accepted or released job.
const decision = job => recheckable(job) ? CHECKING : DECIDED[job.state];
const jobLabel = job => decided(job) ? decision(job)[0] : stateLabel(job.state);
// What the person looking at a held job can do now, by the names of the buttons they are given.
function nextStep(job) {
  if (job.state === "pending-selection") return owner ? "The torrent has several files. Press Choose file and pick the one to download." :
    "The torrent has several files. The owner picks one: sign in as owner to do it here.";
  const check = recheckable(job) ? "Press Check again: if the file passes, it moves on by itself. " : "";
  if (!owner) return check + (check ? `If it is held again, sign in as owner to ${waivable(job) ? "add it anyway or " : ""}delete it.` :
    "Only the owner can move it on: sign in as owner to do it here.");
  if (job.state === "quarantine") return "Press Inspect to see the files, delete them or scan them again.";
  if (waivable(job)) return check + "If it is held again, press Add anyway or delete.";
  if (check) return check + "If it is held again, press Inspect to delete it.";
  return "Press Inspect to see the files, give a title or delete them.";
}
const $ = id => document.getElementById(id);
let owner = false, generation = 0, tab = "queue", paused = false;
// The person chose the sign-in form over the first-item form; it lasts for the visit.
let signIn = false;
// The first-item form or its waiting sentence is what an unknown device sees, in place of the sign-in form.
let asking = false;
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
  for (const id of ["jobs", "devices", "requests", "alert", "account", "current", "space"]) $(id).replaceChildren();
  $("logout").hidden = $("home").hidden = $("owner").hidden = $("ownerin").hidden = true;
  $("door").hidden = !asking;
  $("login").hidden = asking;
  badge(null);
  source();
}
// How many first items wait for the owner, on the Settings tab. The server tells the owner alone.
function badge(status) {
  const waiting = status && Number.isSafeInteger(status.requests) ? status.requests : 0;
  document.querySelector("[data-tab=settings]").textContent = waiting ? `Settings (${waiting})` : "Settings";
}
// A device the inbox does not know. Where the inbox holds first items for the owner, the device sends
// one link without signing in and waits; elsewhere (the route answers 404) the sign-in form is all there is.
async function door() {
  let state = "off";
  try { ({state} = await api("request")); }
  catch (error) { if (error.name === "AbortError") throw error; }
  asking = ["none", "waiting", "denied"].includes(state) && !signIn;
  $("door").hidden = !asking;
  $("login").hidden = asking;
  if (!asking) return;
  $("ask").hidden = state !== "none";
  $("waiting").hidden = state === "none";
  $("waiting").textContent = state === "waiting" ?
    "Waiting for the owner to allow this device. This page continues by itself." :
    "The owner did not accept this device. Ask them, then try again tomorrow.";
  if (shared && state === "none") {
    $("first").value = shared;
    shared = "";
  }
}
// Sign-in state first: a session, a device the owner allowed, or neither.
async function begin() {
  try { await start(); }
  catch (error) {
    if (!(error instanceof Failure) || error.status !== 401) throw error;
    await door();
  }
}
// The server says nothing about setup before it is tried. Once an owner exists (a setup succeeded, was
// refused, or someone signed in) the choice can only fail, so it goes for the rest of the visit.
function closeSetup() {
  $("access").querySelector("option[value=setup]")?.remove();
  $("access").value = "password";
}
class Failure extends Error {
  constructor(message, status = 0) { super(message); this.status = status; }
}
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
    // A named refusal gets its own sentence; the code stays in the notice so a person can quote it.
    const code = typeof data.reason === "string" ? data.reason : typeof data.error === "string" ? data.error : "";
    const named = entry(REFUSALS, data.reason) || entry(REFUSALS, data.error);
    throw new Failure((named || ({400:"Check the fields and try again.", 401:"Please sign in again.",
      403:"This action is restricted.", 404:"No longer available.",
      409:path.startsWith("cleanup/") ? "Removal blocked. Check playback and select the file again." :
        data.duplicate_of ? "Already queued." : "State changed or name already used. Refresh.",
      422:"Unsupported input. Check the source or title.", 429:"Too many requests. Try later."
    })[response.status] || "Service unavailable. Refresh before retrying.") + (code ? ` (${code})` : ""),
      response.status);
  }
  return data;
}
for (const option of $("filter").options) if (option.value) option.textContent = stateLabel(option.value);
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
  let url, path;
  try { url = new URL(text); path = decodeURIComponent(url.pathname).replaceAll("\\", "/"); } catch {}
  const plain = path && url.protocol === "https:" && !url.username && !url.password && !url.hash && !/[\s\\]/.test(text);
  // A stream add-on's link: its host, or a playback or resolve address on any host.
  const addon = plain && (/(^|\.)(elfhosted\.com|stremio\.com|strem\.fun)\.?$/i.test(url.hostname) ||
    /\/(playback|resolve)(\/|$)/i.test(path));
  if (kind === "direct" && addon && matching) {
    const version = sourceVersion;
    $("paste").value = "";
    // First on this device: a link that carries its file name is matched without leaving the page.
    const digest = await globalThis.streamFilenameDigest(text);
    const page = digest ? await api("torbox/matches", null) : {files: []};
    if (version !== sourceVersion) return;
    const matches = page.files.filter(row => row.digest === digest);
    if (matches.length === 1) {
      const {item, file} = matches[0];
      data.source = {type:"torbox", kind:"torrent", item, file};
    } else {
      // Otherwise the inbox reads which torrent the link plays and finds it in TorBox.
      data.url = text;
    }
  } else if (kind === "direct") {
    if (!plain || addon || /\/(stream|streams|stremio|play|requestdl)(\/|$)/i.test(path))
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
    node(parent, "p", "A title won’t fix this. Try a direct link ending in .mp4 or .mkv, or select the video file in TorBox. You can delete the staged file here.");
    return;
  }
  const anyway = waivable(job);
  if (recheckable(job) && !anyway) {
    node(parent, "p", "A title won’t fix this. Close this and press Check again, or delete the staged file here.");
    return;
  }
  const form = node(parent, "form");
  node(form, "h3", anyway ? "Add it anyway" : "Confirm for Watch Later");
  if (anyway) node(form, "p", "The file goes to Watch Later as it is. Play it there, and remove it if it is damaged.");
  const fields = {};
  for (const key of ["title","year","season","episode"]) {
    const input = node(node(form, "label", key), "input");
    input.type = key === "title" ? "text" : "number";
    input.required = key === "title";
    input.autocomplete = "off";
    fields[key] = input;
  }
  // The name the inbox would suggest: the owner may change it.
  if (typeof job.title === "string") fields.title.value = job.title;
  node(form, "small", "Movie: optional year. Series: season and episode.");
  node(form, "button", anyway ? "Add anyway" : "Import with this title");
  bind(form, "submit", () => {
    const data = {title:fields.title.value.trim()};
    for (const key of ["year","season","episode"]) {
      if (fields[key].value) data[key] = fields[key].valueAsNumber;
    }
    // The reason this person saw: the server refuses if the file is by now held for another one.
    if (anyway) data.anyway = job.review_reason;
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
  node(panel, "h2", stateLabel(job.state));
  explain(panel, job, false);  // the buttons nextStep names are on the card, behind this dialog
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
// What happened in plain words, with the codes kept as small text a person can quote.
function explain(parent, job, steps = true) {
  const help = unchecked(job) ? "It was set aside before its files could be checked. Cancel it, then add it again if you still want it."
    : inboxPaused(job) || ownerOnly(job) ? "" : (decided(job) ? decision(job) : entry(STATES, job.state) || ["", ""])[1];
  if (help) node(parent, "p", help);
  const code = job.review_reason || job.last_error_code;
  // The reason of a decided review asks for the decision that was made: only the small text keeps it.
  if (code && !decided(job)) node(parent, "p", entry(REASONS, code) || code).title = code;
  if (steps && ownerOnly(job)) node(parent, "p", nextStep(job));
  node(parent, "small", [job.id, job.state, code].filter(Boolean).join(" · "));
}
function card(job) {
  const box = node($("jobs"), "article");
  const line = `${job.category_hint || "auto"} · ${job.provider} · ${jobLabel(job)}`;
  // The server sends a title to the owner alone. It is text, never markup; without one the line leads.
  if (typeof job.title === "string" && job.title) {
    node(box, "h3", job.title);
    node(box, "p", line);
  } else node(box, "h3", line);
  if (job.expected_size) {
    const progress = node(box, "progress");
    progress.setAttribute("aria-label", "Downloaded");
    progress.max = job.expected_size;
    const done = job.state === "imported" ? job.expected_size : job.bytes_done;
    progress.value = done || 0;
    node(box, "p", `${size(done)} of ${size(job.expected_size)}`);
  }
  explain(box, job);
  if (job.forgotten) node(box, "p", "Forgotten. The same link can be added again.");
  if (job.next_attempt_at) node(box, "p", `Next attempt: ${new Date(job.next_attempt_at*1000).toLocaleString()}`);
  const actions = node(box, "div");
  actions.className = "actions";
  for (const action of ["pause", "resume", "retry"]) {
    if (allowed(action, job)) button(actions, action[0].toUpperCase() + action.slice(1), () => changed(`jobs/${job.id}/${action}`));
  }
  if (allowed("cancel", job))
    button(actions, "Cancel", () => {
      if (confirm("Cancel job and remove its partial download?")) return changed(`jobs/${job.id}/cancel`);
    }, true);
  if (held(job) && recheckable(job)) button(actions, "Check again", () => changed(`jobs/${job.id}/recheck`));
  if (owner && held(job)) button(actions, waivable(job) ? "Add anyway or delete" : "Inspect", () => inspect(job));
  if (!owner && ownerOnly(job)) button(actions, "Sign in as owner", becomeOwner);
  if (owner && job.state === "pending-selection") button(actions, "Choose file", () => choose(job));
  if (owner && FORGET.includes(job.state) && !job.forgotten)
    button(actions, "Forget", () => {
      if (confirm("Forget this download? The file stays in the library. The same link can then be added again."))
        return changed(`jobs/${job.id}/forget`);
    });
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
  await space();
}
// The download disk's two figures from the status reply, both in GiB so they compare at a glance: one
// decimal below 100 GiB, none above. Anything but two whole numbers with 0 ≤ available ≤ total > 0 (no
// reply, an error, null) says the space is unavailable; the queue itself is not affected.
const gib = n => { const v = n / 2**30; return `${v.toFixed(v < 99.95 ? 1 : 0)} GiB`; };
function spaceText(storage) {
  const available = storage?.available_bytes, total = storage?.total_bytes;
  if (!Number.isSafeInteger(available) || !Number.isSafeInteger(total) || available < 0 || total <= 0 ||
      available > total) return "Download disk: space unavailable";
  return `Download disk: ${gib(available)} available of ${gib(total)}`;
}
let spaceRevision = 0;
async function space() {
  const request = ++spaceRevision, stamp = generation;
  let storage = null;
  let status = null;
  try { status = await api("status"); storage = status.storage; } catch {}
  // Not after a sign-out or a newer request: a 401 has already cleared the page.
  if (request === spaceRevision && stamp === generation) {
    $("space").textContent = spaceText(storage);
    if (status) badge(status);
  }
}
// First items of devices the inbox does not know yet. Allow queues the item and trusts the device.
async function requests() {
  const {requests} = await api("requests");
  const box = $("requests");
  box.replaceChildren();
  if (requests.length) node(box, "h2", "Devices waiting for you");
  for (const item of requests) {
    const card = node(box, "article");
    node(card, "h3", item.label || "Unnamed device");
    node(card, "p", [item.family, item.category, new Date(item.at * 1000).toLocaleString()].filter(Boolean).join(" · "));
    if (typeof item.title === "string" && item.title) node(card, "p", item.title);
    node(card, "small", item.network ? "Known afterwards by its network address, and by a cookie in this browser."
      : "Known afterwards by a cookie in this browser only.");
    button(card, "Allow", async () => {
      const result = await api(`requests/${item.id}/allow`, null);
      await settings();
      const why = result.refused === "duplicate" ? "It is already in the queue or the library." :
        entry(REFUSALS, result.refused) || entry(REASONS, result.refused) || "";
      tell(`Allowed as ${result.device}. ` + (result.job ? "Its download is queued." :
        `Its download was not queued. ${why} (${result.refused})`));
    });
    button(card, "Deny", async () => {
      if (confirm("Drop this download and refuse this device for a day?")) {
        await api(`requests/${item.id}/deny`, null);
        await settings();
      }
    }, true);
  }
}
async function settings() {
  const status = await api("status");
  const limits = status.limits;
  badge(status);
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
  // The count is in the status reply only where the inbox holds first items.
  if (status.requests !== undefined) await requests();
  const {devices} = await api("devices");
  $("devices").replaceChildren();
  for (const device of devices) {
    const box = node($("devices"), "article");
    node(box, "h3", device.name);
    if (device.revoked_at != null) { node(box, "p", "Revoked"); continue; }
    const path = "devices/" + encodeURIComponent(device.name);
    // A device allowed without a token has none to replace.
    if (device.approved) node(box, "p", [device.label, device.family, "allowed without a token"].filter(Boolean).join(" · "));
    else button(box, "Rotate", () => {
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
  // The server removes a file only when it knows nobody is watching it (active is false). When it cannot
  // tell for any file, say so once instead of under every file.
  const blind = items.length > 0 && items.every(item => typeof item.active !== "boolean");
  node(panel, "p", !items.length ? "No Watch Later files to review." : blind ?
    "Files can’t be removed right now: the inbox can’t tell whether someone is watching them. They stay in Watch Later." :
    "Played files stay until you remove them.");
  for (const item of items) {
    const box = node(panel, "article");
    node(box, "h3", item.relative);
    if (typeof item.played === "boolean") node(box, "p", item.played ? "Played" : "Not played");
    if (item.active !== false) {
      if (!blind) node(box, "small", item.active === true ? "Someone is watching it now." :
        "Can’t be removed: the inbox can’t tell whether someone is watching it.");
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
  $("account").textContent = session.approved === true ? `This device is known as ${session.name}` :
    `Signed in as ${session.name}`;
  asking = false;
  $("login").hidden = $("door").hidden = true;
  $("home").hidden = false;
  // A device the owner allowed is known again at once, so it has nothing to sign out of.
  $("logout").hidden = session.approved === true;
  $("ownerin").hidden = session.approved !== true;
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
  $("alert").textContent = info.ready ? "" : "Needs attention: " +
    info.reasons.map(code => entry(CHECKS, code) ? `${CHECKS[code]} (${code})` : code).join(", ") +
    ". Downloads may wait until the owner fixes it.";
}
bind($("login"), "submit", async () => {
  const field = $("access").value;
  const secret = $("secret").value;
  $("secret").value = "";
  if (field === "setup") {
    try { await api("setup", {password:secret}); }
    catch (error) {
      if (!(error instanceof Failure) || ![403, 409].includes(error.status)) throw error;
      closeSetup();
      throw new Failure(error.status === 409 ? "The owner already exists. Sign in with the owner password." :
        "First setup is not open here. Sign in with the owner password or a device token.");
    }
    closeSetup();
    tell("Owner created. Sign in now.");
    return;
  }
  await api("login", {[field]:secret});
  closeSetup();
  await start();
});
bind($("logout"), "click", async () => { await api("logout", null); reset(); await begin(); });
// The owner on another device's session: it ends, then the password form.
async function becomeOwner() {
  try { await api("logout", null); }
  catch (error) { if (!(error instanceof Failure) || error.status !== 401) throw error; }
  signIn = true;
  asking = false;
  reset();
}
bind($("ownerin"), "click", becomeOwner);
bind($("signin"), "click", async () => { signIn = true; await door(); });
bind($("ask"), "submit", async () => {
  const text = $("first").value.trim();
  $("first").value = "";
  await api("requests", {url:text, category:$("firstcategory").value, label:$("label").value.trim()});
  await door();
});
bind($("refresh"), "click", refresh);
bind($("filter"), "change", refresh);
for (const el of document.querySelectorAll("[data-tab]")) bind(el, "click", () => openTab(el.dataset.tab));
$("close").onclick = closeDetail;
$("modal").onclose = () => {
  // The queued close event can arrive after another dialog has opened.
  if (!$("modal").open) $("detail").replaceChildren();
};
window.addEventListener("pagehide", () => { shared = ""; reset(); });
window.addEventListener("pageshow", () => begin().catch(() => {
  if ($("login").hidden && $("door").hidden) tell("Refresh to retry.");
}));
let polling = false;
setInterval(async () => {
  if (polling || document.hidden) return;
  if ($("home").hidden) {
    // While a first item waits, ask again: the session answers once the owner has allowed the device.
    if ($("door").hidden || $("waiting").hidden) return;
    polling = true;
    try { await begin(); } catch {} finally { polling = false; }
    return;
  }
  polling = true;
  try {
    if (tab === "queue" && !$("modal").open && !looksBusy()) await refresh(); else badge(await api("status"));
    await health();
  } catch { tell($("home").hidden ? "Please sign in again." : "Could not refresh."); }
  finally { polling = false; }
}, 10000);

function looksBusy() {
  return $("jobs").contains(document.activeElement);
}
