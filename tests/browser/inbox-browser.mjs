// Chromium phone fixture: pipe only, isolated profile, all page traffic intercepted.
// Run from the repository root: node tests/browser/inbox-browser.mjs
// The browser is CHROMIUM_BIN when set (a path, or a name looked up on PATH), otherwise the first of
// chromium, chromium-browser, google-chrome-stable and google-chrome found on PATH.
import assert from "node:assert/strict";
import {createHash} from "node:crypto";
import {spawn} from "node:child_process";
import {once} from "node:events";
import {accessSync, constants, statSync} from "node:fs";
import {mkdtemp, readFile, rm} from "node:fs/promises";
import {tmpdir} from "node:os";
import {delimiter, isAbsolute, join} from "node:path";

function executable(path) {
  try { accessSync(path, constants.X_OK); return statSync(path).isFile(); } catch { return false; }
}
function findBrowser() {
  const wanted = process.env.CHROMIUM_BIN;
  const names = wanted ? [wanted] : ["chromium", "chromium-browser", "google-chrome-stable", "google-chrome"];
  for (const name of names) {
    if (name.includes("/")) {
      if (executable(name)) return name;
      continue;
    }
    for (const folder of (process.env.PATH ?? "").split(delimiter).filter(isAbsolute)) {
      if (executable(join(folder, name))) return join(folder, name);
    }
  }
  throw new Error(wanted ? `CHROMIUM_BIN=${wanted} is not an executable file`
    : `no Chromium found: install chromium or set CHROMIUM_BIN to its path (tried ${names.join(", ")})`);
}

const binary = findBrowser();
const profile = await mkdtemp(join(tmpdir(), "inbox-browser-"));
const browser = spawn(binary, ["--headless", "--no-first-run", "--disable-background-networking",
  "--disable-sync", "--disable-component-update", "--host-resolver-rules=MAP * ~NOTFOUND",
  `--user-data-dir=${profile}`, "--remote-debugging-pipe", "about:blank"],
  {stdio:["ignore","ignore","ignore","pipe","pipe"]});
let serial = 0, pending = "", sessionId;
const calls = new Map(), requests = [], errors = [];
let jobStatus = 201, jobReply = {}, setupStatus = 201;
function send(method, params = {}) {
  const id = ++serial;
  return new Promise((resolve, reject) => {
    calls.set(id, {resolve, reject});
    browser.stdio[3].write(JSON.stringify({id, method, params, sessionId}) + "\0");
  });
}
browser.stdio[4].setEncoding("utf8").on("data", chunk => {
  pending += chunk;
  const lines = pending.split("\0");
  pending = lines.pop();
  for (const line of lines) {
    const msg = JSON.parse(line);
    if (msg.id) {
      const call = calls.get(msg.id);
      calls.delete(msg.id);
      if (msg.error) call.reject(new Error(msg.error.message)); else call.resolve(msg.result);
    } else if (msg.method === "Fetch.requestPaused") {
      fixture(msg.params).catch(error => errors.push(error.message));
    } else if (msg.method === "Runtime.exceptionThrown") errors.push(msg.params.exceptionDetails.text);
  }
});
const origin = "https://inbox.invalid";
const hostile = "<img src=x onerror=alert(1)>";
let name, limits = {max_concurrent:2, max_download_mbps:0};
// The download disk as the status reply gives it, and that reply's status (503: the disk cannot be read).
const storage = {available_bytes:75 * 2**30 + 2**29, total_bytes:1863 * 2**30};
const shownSpace = "Download disk: 75.5 GiB available of 1863 GiB";
let statusCode = 200;
// Watch Later files: playback unknown, active, falsy but not false, then two that may be removed.
const lure = `Films/"&amp;'</article><button>Remove file</button><script>document.title="x"</script>.mkv`;
let watch = [
  {relative:"Movies/North Wind (2012)/North Wind (2012).mkv", job_id:"W1", source:"s-unknown", active:null, played:null},
  {relative:`Movies/${hostile}/Playing (2020).mkv`, job_id:"W2", source:"s-active", active:true, played:false},
  {relative:"Movies/Zero (2001)/Zero (2001).mkv", job_id:"W3", source:"s-zero", active:0, played:false},
  {relative:"Movies/Quiet Harbor (2019)/Quiet Harbor (2019).mkv", job_id:"W4", source:"s-idle", active:false, played:true},
  {relative:lure, job_id:"W5", source:"s-lure", active:false, played:false}];
const selections = new Map();
const lanternDigest = createHash("sha256").update("Lantern S03E04.mkv").digest("hex");
const singleDigest = createHash("sha256").update("Single S03E04.mkv").digest("hex");
// Rows the bodiless match lookup returns, set per check: one exact name, or the same name twice.
let matchFiles = [];
// The queue the page lists.
// Titles go to the owner only (the fixture drops them for a device): none, the longest the server sends as
// one unbroken word, and markup that must show as text.
const longTitle = "Long".repeat(30);
const jobList = [{id:"A", state:"review", provider:"direct", review_reason:"title", title:null},
  {id:"C", state:"review", provider:"direct", review_reason:"no-video"},
  {id:"B", state:"downloading", expected_size:1000, bytes_done:510, provider:"direct", title:longTitle},
  {id:"D", state:"downloading", expected_size:40 * 2**30, bytes_done:1536, provider:"torbox", title:"North Wind (2012)"},
  {id:"E", state:"imported", expected_size:734003200, bytes_done:0, provider:"direct", title:"<b>Quiet</b> Harbor"}];
async function fixture({requestId, request}) {
  const url = new URL(request.url);
  assert.equal(url.origin, origin);
  const path = url.pathname;
  requests.push(request);
  let responseCode = 200, body, type = "application/json";
  if (["/", "/share", "/inbox.js", "/stream.js", "/inbox.css", "/manifest.webmanifest", "/icon.svg"].includes(path)) {
    const file = path === "/" || path === "/share" ? "index.html" : path.slice(1);
    type = file.endsWith("html") ? "text/html" : file.endsWith("js") ? "text/javascript" :
      file.endsWith("svg") ? "image/svg+xml" : file.endsWith("webmanifest") ? "application/manifest+json" : "text/css";
    body = await readFile(new URL("../../inbox/media_inbox/"+file, import.meta.url));
    if (path === "/share") body = Buffer.from(body.toString().replace("<!-- preview -->",
      "https://files.example.org/movie.mp4?k=CANARY-share"));
  } else {
    let data = {};
    switch (path) {
      case "/favicon.ico": responseCode = 404; break;
      case "/api/v1/session": if (!name) responseCode = 401; else data = {name, catalogue:name==="owner", match:true}; break;
      case "/api/v1/torbox/catalogue":
        if (name !== "owner" || request.method !== "POST" || request.hasPostData) errors.push("unsafe lookup");
        data = {limited:true, files:[{item:1,file:5,size:30,digest:singleDigest},
          {item:2,file:0,size:40,digest:lanternDigest}, {item:3,file:7,size:50,digest:lanternDigest}]};
        break;
      case "/api/v1/torbox/matches":
        if (!name || request.method !== "POST" || request.hasPostData) errors.push("unsafe match lookup");
        data = {limited:true, files:matchFiles};
        break;
      case "/api/v1/request": responseCode = 404; data = {error:"not-found"}; break;  // DEVICE_APPROVAL=off
      case "/api/v1/setup":
        responseCode = setupStatus;
        if (setupStatus !== 201) data = {error:"account-request-denied"};
        break;
      case "/api/v1/login": name = JSON.parse(request.postData).token ? "phone" : "owner"; break;
      case "/api/v1/logout": name = undefined; responseCode = 204; break;
      case "/api/v1/jobs":
        if (request.method === "POST") {
          responseCode = jobStatus;
          if (jobStatus === 409) data = {duplicate_of:"A"};
          else if (jobStatus !== 201) data = jobReply;
        }
        else if (!name) responseCode = 401;
        else data = {jobs:name === "owner" ? jobList : jobList.map(({title, ...job}) => job)};
        break;
      case "/api/v1/jobs/A/inspect": data = {items:[{name:hostile, role:"video", size:5 * 2**30 + 2**29}]}; break;
      case "/api/v1/jobs/C/inspect": data = {items:[{name:"media.unknown", role:"unknown", size:500, confirm:"discard"}]}; break;
      case "/api/v1/jobs/T1/inspect":
      case "/api/v1/jobs/T3/inspect": data = {items:[{name:"media.mkv", role:"video", size:500, confirm:"discard"}]}; break;
      case "/api/v1/jobs/T1/recheck":
      case "/api/v1/jobs/T1/fix": responseCode = 202; break;
      case "/api/v1/jobs/B/pause": responseCode = 202; break;
      case "/api/v1/jobs/H1/pause": responseCode = 202; break;
      case `/api/v1/jobs/${path.split("/")[4]}/cancel`: responseCode = 202; break;
      case `/api/v1/jobs/${path.split("/")[4]}/forget`: {
        const job = jobList.find(entry => entry.id === path.split("/")[4]);
        if (name !== "owner" || request.method !== "POST" || request.hasPostData || job?.state !== "imported" || job.forgotten) {
          errors.push("forget sent where the server refuses it"); responseCode = 409;
        } else { job.forgotten = true; data = {id:job.id, state:"imported", forgotten:true}; }
        break;
      }
      case "/api/v1/healthz": responseCode = 503; data = {ready:false, reasons:["egress", "unknown-check"]}; break;
      case "/api/v1/status":
        if (!name) responseCode = 401;
        else if (statusCode !== 200) { responseCode = statusCode; data = {error:"unavailable"}; }
        else data = {imports:{paused:false}, limits, storage};
        break;
      case "/api/v1/settings/limits": limits = JSON.parse(request.postData); break;
      case "/api/v1/devices": data = request.method === "GET" ? {devices:[]} : {token:"CANARY-issued"}; break;
      case "/api/v1/cleanup/items":
        if (name !== "owner") { errors.push("cleanup list asked without the owner"); responseCode = 403; }
        else if (request.method !== "POST" || request.hasPostData) { errors.push("cleanup list: not a bare POST"); responseCode = 400; }
        else data = {items:watch};
        break;
      case "/api/v1/cleanup/select": {
        const asked = JSON.parse(request.postData);
        const item = watch.find(entry => entry.job_id === asked.job_id && entry.source === asked.source);
        if (name !== "owner" || !item || item.active !== false) responseCode = 409;
        else {
          data = {relative:item.relative, confirm:`confirm-${selections.size + 1}-${item.job_id}`};
          selections.set(data.confirm, item);
        }
        break;
      }
      case "/api/v1/cleanup/confirm": {
        const item = selections.get(JSON.parse(request.postData).confirm);
        if (name !== "owner" || !watch.includes(item)) responseCode = 409;
        else { watch = watch.filter(entry => entry !== item); data = {removed:true}; }
        break;
      }
      default: errors.push(path); responseCode = 404;
    }
    body = Buffer.from(responseCode === 204 ? "" : JSON.stringify(data));
  }
  await send("Fetch.fulfillRequest", {requestId, responseCode, body:body.toString("base64"),
    responseHeaders:[{name:"Content-Type",value:type+"; charset=utf-8"},
      {name:"Cache-Control",value:"no-store"},
      {name:"Content-Security-Policy",value:"default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; form-action 'none'"}]});
}
async function js(expression) {
  const result = await send("Runtime.evaluate", {expression, returnByValue:true, awaitPromise:true});
  assert.ok(!result.exceptionDetails, expression);
  return result.result.value;
}
async function until(condition) {
  const deadline = Date.now()+4000;
  while (!await js(condition)) {
    if (Date.now() >= deadline)
      assert.fail(`${condition}: ${errors}; ${await js(`[$("notice")?.textContent,$("modal")?.open,$("detail")?.childElementCount]`)}`);
    await new Promise(resolve => setTimeout(resolve, 30));
  }
}
// Phone-width checks of what is on screen: nothing reaches past the screen's edges, every control has a
// name and is reached by Tab in document order, and text has a contrast of at least 4.5:1 with what is
// behind it (the WCAG AA level for normal text). Returns the problems found.
async function audit(view) {
  const issues = await js(`(() => {
    // The emulated screen is 360 px; a mobile layout viewport widens to fit content that is too wide.
    const issues = [], width = 360, scope = $("modal").open ? $("modal") : document.body;
    const shown = e => e.getClientRects().length > 0 && getComputedStyle(e).visibility !== "hidden";
    const say = (what, e) => issues.push(what + ": " + e.tagName.toLowerCase() + (e.id ? "#" + e.id : "") +
      " " + JSON.stringify(e.textContent.trim().slice(0, 40)));
    if (document.documentElement.scrollWidth > width) issues.push("the page scrolls sideways");
    const rgb = text => (text.match(/[\\d.]+/g) || []).map(Number);
    const luminance = ([r, g, b]) => [r, g, b].map(v => (v /= 255) <= 0.04045 ? v / 12.92 : ((v + 0.055) / 1.055) ** 2.4)
      .reduce((sum, v, i) => sum + v * [0.2126, 0.7152, 0.0722][i], 0);
    const behind = e => {
      for (let at = e; at; at = at.parentElement) {
        const [r, g, b, a = 1] = rgb(getComputedStyle(at).backgroundColor);
        if (a > 0) return [r, g, b];
      }
      return [255, 255, 255];
    };
    for (const e of [scope, ...scope.querySelectorAll("*")]) {
      if (!shown(e) || e.closest("[inert]")) continue;
      const box = e.getBoundingClientRect();
      if (box.right > width + 0.5 || box.left < -0.5) say("past the screen's edge", e);
      const own = [...e.childNodes].some(n => n.nodeType === 3 && n.textContent.trim());
      if (own && !e.disabled && !e.closest(":disabled")) {
        const [fore, back] = [luminance(rgb(getComputedStyle(e).color)), luminance(behind(e))];
        const ratio = (Math.max(fore, back) + 0.05) / (Math.min(fore, back) + 0.05);
        if (ratio < 4.5) say("contrast " + ratio.toFixed(2), e);
      }
    }
    return issues;
  })()`);
  // Names as the accessibility tree has them, for every control on screen.
  const {nodes} = await send("Accessibility.getFullAXTree");
  for (const item of nodes) {
    const role = item.role?.value;
    if (!item.ignored && ["textbox", "combobox", "spinbutton", "progressbar", "button", "checkbox", "slider"].includes(role)
        && !item.name?.value?.trim())
      issues.push(`no name: ${role}`);
  }
  // Tab through the screen: every enabled control on it is reached, in document order.
  const controls = await js(`(() => { window.__marks = []; const scope = $("modal").open ? $("modal") : document.body;
    return [...scope.querySelectorAll("button,input,select,textarea,a[href],[tabindex]:not([tabindex='-1'])")]
      .filter(e => e.getClientRects().length && !e.disabled)
      .map((e, n) => { e.dataset.audit = n; return n; }); })()`);
  await js(`document.activeElement?.blur(); ($("modal").open ? $("modal") : document.body).focus?.()`);
  const reached = [];
  for (let n = 0; n < controls.length + 2; n++) {
    for (const type of ["rawKeyDown", "keyUp"])
      await send("Input.dispatchKeyEvent", {type, key:"Tab", code:"Tab", windowsVirtualKeyCode:9});
    const at = await js(`document.activeElement?.dataset.audit ?? null`);
    if (at !== null && !reached.includes(Number(at))) reached.push(Number(at));
  }
  // Tab may start anywhere on the screen; from there it must go round the controls in order.
  const first = reached.indexOf(0);
  const round = [...reached.slice(first), ...reached.slice(0, first)];
  if (first < 0 || round.join() !== controls.join()) issues.push(`tab order ${reached} of ${controls}`);
  await js(`document.querySelectorAll("[data-audit]").forEach(e => delete e.dataset.audit); document.activeElement?.blur()`);
  return issues.map(issue => `${view}: ${issue}`);
}
const timer = setTimeout(() => browser.kill(), 25000);
try {
  const {targetId} = await send("Target.createTarget", {url:"about:blank"});
  ({sessionId} = await send("Target.attachToTarget", {targetId, flatten:true}));
  await send("Runtime.enable");
  await send("Emulation.setDeviceMetricsOverride", {width:360,height:740,deviceScaleFactor:2,mobile:true});
  await send("Fetch.enable");
  await send("Page.navigate", {url:origin+"/"});
  await until(`document.querySelector("#login")?.hidden === false`);
  assert.deepEqual(await audit("login"), []);
  // The audit itself finds a planted problem of each kind.
  await js(`const planted = document.createElement("p"); planted.id = "planted"; planted.textContent = "x".repeat(80);
    planted.className = "danger"; $("login").append(planted); planted.style.color = "#333"; planted.style.width = "500px";
    $("login").append(document.createElement("progress"));
    const early = document.createElement("button"); early.textContent = "early"; early.tabIndex = 1;
    const hidden = document.createElement("button"); hidden.textContent = "unreachable"; hidden.tabIndex = -1;
    $("secret").closest("label").before(early, hidden)`);
  const planted = (await audit("planted")).map(issue => issue.replace(/ ".*/, "").replace(/(tab order).*/, "$1"));
  assert.deepEqual(planted, ["planted: the page scrolls sideways", "planted: past the screen's edge: p#planted",
    "planted: contrast 1.25: p#planted", "planted: no name: progressbar", "planted: tab order"]);
  await js(`$("planted").remove(); $("login").querySelector("progress").remove();
    [...$("login").querySelectorAll("button")].filter(b => ["early", "unreachable"].includes(b.textContent)).forEach(b => b.remove())`);
  await js(`$("access").value="setup"; $("secret").value="CANARY-password"; $("login").requestSubmit()`);
  await until(`$("notice").textContent.startsWith("Owner created")`);
  // Setup can only fail once an owner exists: the choice goes for the rest of the visit.
  const setupOffered = `[...$("access").options].some(o => o.value === "setup")`;
  assert.deepEqual(await js(`[${setupOffered}, $("access").value]`), [false, "password"]);
  await js(`$("secret").value="CANARY-password"; $("login").requestSubmit()`);
  await until(`$("alert").textContent.includes("egress")`);
  assert.equal(await js(`$("alert").textContent`),
    "Needs attention: network filter (egress), unknown-check. Downloads may wait until the owner fixes it.");
  assert.equal(await js(`document.querySelector("progress").value`), 510);
  assert.equal(await js(`$("space").textContent`), shownSpace);
  assert.deepEqual(await audit("queue with progress"), []);
  // Sizes: one function, unit by magnitude, a dash when the size is unknown.
  for (const [bytes, text] of [[0, "0 bytes"], [1, "1 byte"], [1023, "1023 bytes"], [1024, "1.0 KiB"],
      [1536, "1.5 KiB"], [1048575, "1.0 MiB"], [104857600, "100 MiB"], [734003200, "700 MiB"],
      [40 * 2**30, "40.0 GiB"], [3 * 2**40, "3.0 TiB"], [null, "–"], [undefined, "–"], [NaN, "–"], [-1, "–"],
      ["5", "–"]])
    assert.equal(await js(`size(${bytes === undefined ? "undefined" : Number.isNaN(bytes) ? "NaN" : JSON.stringify(bytes)})`), text, String(bytes));
  // The download disk: always GiB, one decimal below 100; anything but 0 <= available <= total > 0 in whole
  // bytes reads as unavailable, never as NaN or a made-up zero.
  const unavailable = "Download disk: space unavailable";
  for (const [reading, text] of [[{available_bytes:0, total_bytes:2**30}, "Download disk: 0.0 GiB available of 1.0 GiB"],
      [{available_bytes:2**29, total_bytes:100 * 2**30}, "Download disk: 0.5 GiB available of 100 GiB"],
      [{available_bytes:Math.round(99.96 * 2**30), total_bytes:4 * 2**40}, "Download disk: 100 GiB available of 4096 GiB"],
      [{available_bytes:2**30, total_bytes:2**30}, "Download disk: 1.0 GiB available of 1.0 GiB"],
      [null, unavailable], [undefined, unavailable], [{}, unavailable], [{available_bytes:2, total_bytes:1}, unavailable],
      [{available_bytes:0, total_bytes:0}, unavailable], [{available_bytes:-1, total_bytes:1}, unavailable],
      [{available_bytes:"1", total_bytes:"2"}, unavailable], [{available_bytes:0.5, total_bytes:2}, unavailable],
      [{available_bytes:1, total_bytes:2**60}, unavailable]])
    assert.equal(await js(`spaceText(${reading === undefined ? "undefined" : JSON.stringify(reading)})`), text,
      JSON.stringify(reading));
  // A status reply that fails says so on the readout alone: no notice, and the queue is listed as before.
  statusCode = 503;
  await js(`$("refresh").click()`);
  await until(`$("space").textContent === ${JSON.stringify(unavailable)}`);
  assert.deepEqual(await js(`[$("notice").textContent, $("jobs").children.length]`), ["", jobList.length]);
  assert.deepEqual(await audit("queue without disk figures"), []);
  statusCode = 200;
  await js(`$("refresh").click()`);
  await until(`$("space").textContent === ${JSON.stringify(shownSpace)}`);
  const cardText = id => js(`$("jobs").children[${jobList.findIndex(job => job.id === id)}].textContent`);
  assert.ok((await cardText("B")).includes("510 bytes of 1000 bytes"));
  assert.ok((await cardText("D")).includes("1.5 KiB of 40.0 GiB"));
  assert.ok((await cardText("E")).includes("700 MiB of 700 MiB"));
  const buttons = id => js(`[...$("jobs").children[${jobList.findIndex(job => job.id === id)}].querySelectorAll("button")].map(b => b.textContent)`);
  assert.deepEqual(await buttons("E"), ["Forget"]);
  // A title leads its card as text, with the usual line beneath it; a card without one looks as before.
  const heads = () => js(`[...$("jobs").children].map(a => [a.querySelector("h3").textContent,
    a.querySelector("h3").nextElementSibling.tagName, a.querySelector("h3").nextElementSibling.textContent])`);
  assert.deepEqual((await heads()).map(([head, , text], n) => jobList[n].title ? [head, text] : [head]), [
    ["auto · direct · Needs a check"], ["auto · direct · Needs a check"],
    [longTitle, "auto · direct · Downloading"], ["North Wind (2012)", "auto · torbox · Downloading"],
    ["<b>Quiet</b> Harbor", "auto · direct · In the library"]]);
  assert.equal(await js(`$("jobs").querySelectorAll("b").length`), 0);
  // The longest title wraps inside its card at 360 px; the card's controls stay on screen.
  assert.equal(await js(`(() => { const card = $("jobs").children[2], head = card.querySelector("h3").getBoundingClientRect();
    const box = card.getBoundingClientRect(), pause = card.querySelector("button").getBoundingClientRect();
    return head.height > 30 && head.right <= box.right && pause.right <= 360 && pause.left >= 0; })()`), true);
  assert.equal(await js(`/NaN|MiB of 0|undefined/.test($("jobs").textContent)`), false);
  // Every state the page knows, plus codes it does not know: labels in plain words, codes kept as small text.
  const states = await js(`Object.keys(STATES)`);
  const queue = jobList.splice(0);
  jobList.push(...states.map((state, n) => ({id:`S${n}`, state, provider:"direct"})),
    {id:"F1", state:"failed", provider:"direct", last_error_code:"retry-exhausted"},
    {id:"R1", state:"review", provider:"direct", review_reason:"sample"},
    {id:"D1", state:"review", provider:"direct", review_reason:"dispatch-refused"},
    {id:"P1", state:"review", provider:"direct", review_reason:"placement-failed"},
    {id:"Y1", state:"review", provider:"direct", review_reason:"confirmation-required", decided:true},
    {id:"Y2", state:"quarantine", provider:"direct", review_reason:"executable", decided:true},
    {id:"Y3", state:"review", provider:"direct", review_reason:"confirmation-required", decided:false},
    {id:"T1", state:"review", provider:"direct", review_reason:"tail", title:"North Wind 2012"},
    {id:"T2", state:"review", provider:"direct", review_reason:"tail", decided:true},
    {id:"T3", state:"review", provider:"direct", review_reason:"timeout"},
    {id:"H1", state:"paused", provider:"direct", last_error_code:"paused-by-inbox"},
    {id:"G1", state:"imported", provider:"direct", forgotten:true},
    {id:"U1", state:"teleporting", provider:"direct", last_error_code:"cosmic-ray"},
    {id:"U2", state:"failed", provider:"direct", last_error_code:"constructor"});
  await js(`$("refresh").click()`);
  await until(`$("jobs").children.length === ${jobList.length}`);
  const cards = await js(`[...$("jobs").children].map(a => ({head:a.querySelector("h3").textContent,
    small:a.querySelector("small").textContent, text:a.textContent,
    reason:[...a.querySelectorAll("p[title]")].map(p => [p.title, p.textContent])}))`);
  const labels = await js(`STATES`), decidedLabels = await js(`DECIDED`), checking = await js(`CHECKING`);
  // A decision is recorded and the inbox is carrying it out: other words, no reason asking for it, no Inspect.
  const decided = job => job.decided === true;
  // A review set aside before its files were checked has no snapshot: no reason, or one the server gives
  // through Queue.review_dispatch (inbox/tests/test_page.py ties this list to the server).
  const setAside = job => ["review", "quarantine"].includes(job.state) &&
    (!job.review_reason || job.review_reason === "dispatch-refused");
  // A download the inbox paused itself resumes by itself: its card says so instead of "Press Resume".
  const inboxPaused = job => job.state === "paused" && job.last_error_code === "paused-by-inbox";
  // The video check held it: anyone may ask for a second look, and the owner may add some of them anyway.
  const recheck = job => job.state === "review" && ["tail", "timeout"].includes(job.review_reason);
  const words = job => recheck(job) ? checking : decidedLabels[job.state];
  // A job only the owner can move on says which button to press, not that the owner must act.
  const waits = job => !decided(job) && !setAside(job) && ["review", "quarantine", "pending-selection"].includes(job.state);
  const steps = {R1:"Press Inspect to see the files, give a title or delete them.",
    T1:"Press Check again: if the file passes, it moves on by itself. If it is held again, press Add anyway or delete.",
    T3:"Press Check again: if the file passes, it moves on by itself. If it is held again, press Inspect to delete it."};
  jobList.forEach((job, n) => {
    const shown = cards[n], code = job.review_reason || job.last_error_code;
    assert.equal(shown.head, job.title ?? `auto · direct · ${(decided(job) ? words(job) : labels[job.state])?.[0] ?? job.state}`, job.id);
    if (waits(job)) assert.ok(/Press (Inspect|Check again|Choose file)/.test(shown.text), job.id);
    if (steps[job.id]) assert.ok(shown.text.includes(steps[job.id]), job.id);
    assert.equal(shown.small, [job.id, job.state, code].filter(Boolean).join(" · "), job.id);
    if (labels[job.state]?.[1] && !setAside(job))
      assert.equal(shown.text.includes(labels[job.state][1]), !inboxPaused(job) && !decided(job) && !waits(job), job.id);
    if (decided(job)) assert.ok(shown.text.includes(words(job)[1]), job.id);
    assert.deepEqual(shown.reason, code && !decided(job) ? [[code, {"retry-exhausted":"Eight attempts failed. Retry later, or check the link.",
      "confirmation-required":"The owner must confirm the suggested names.",
      tail:"The picture seems to stop before the end. The file may be cut short.",
      timeout:"Checking the video took too long.",
      sample:"This looks like a short sample, not the full video.", "cosmic-ray":"cosmic-ray",
      "dispatch-refused":"The download could not be started safely.",
      "placement-failed":"Adding to the library kept failing. The owner can fix the title, confirm again or delete it.",
      "paused-by-inbox":"The inbox paused it because downloads could not run. It resumes by itself.",
      constructor:"constructor"}[code]]] : [], job.id);
  });
  assert.ok(states.every(state => labels[state][0] !== state && /^[A-Z]/.test(labels[state][0])));
  // The controls each card offers are the ones the server accepts in that state (see inbox/tests/test_page.py).
  const cancellable = ["queued", "resolving", "pending-selection", "pending-provider", "waiting-space", "downloading",
    "paused", "link-expired", "failed"];
  const held = job => ["review", "quarantine"].includes(job.state);
  const offers = await js(`[...$("jobs").children].map(a => [...a.querySelectorAll("button")].map(b => b.textContent))`);
  jobList.forEach((job, n) => assert.deepEqual(offers[n], [
    ...({downloading:["Pause"], paused:inboxPaused(job) ? ["Pause", "Resume"] : ["Resume"], failed:["Retry"]}[job.state] ?? []),
    ...(cancellable.includes(job.state) || setAside(job) ? ["Cancel"] : []),
    ...(recheck(job) && !decided(job) ? ["Check again"] : []),
    ...(held(job) && !setAside(job) && !decided(job) ? [job.review_reason === "tail" ? "Add anyway or delete" : "Inspect"] : []),
    ...(job.state === "pending-selection" ? ["Choose file"] : []),
    ...(job.state === "imported" && !job.forgotten ? ["Forget"] : [])], `${job.id} ${job.state}`));
  assert.ok((await cardText("G1")).includes("Forgotten. The same link can be added again."));
  assert.deepEqual(["D1", "P1"].map(id => offers[jobList.findIndex(job => job.id === id)]), [["Cancel"], ["Inspect"]]);
  assert.deepEqual(["Y1", "Y2", "Y3"].map(id => offers[jobList.findIndex(job => job.id === id)]), [[], [], ["Inspect"]]);
  assert.ok((await cardText("D1")).includes("set aside before its files could be checked"));
  {
    const n = jobList.findIndex(inboxPaused), before = requests.length;
    await js(`$("notice").textContent = "";
      [...$("jobs").children[${n}].querySelectorAll("button")].find(b => b.textContent === "Pause").click()`);
    await until(`$("notice").textContent === "Request accepted."`);
    const sent = requests.slice(before).find(r => r.url.endsWith("/pause"));
    assert.equal(sent?.url, `${origin}/api/v1/jobs/H1/pause`);
    assert.equal(sent.method, "POST");
  }
  // Check again sends no body. Add anyway sends the title, prefilled, and the reason the owner saw.
  {
    const press = (id, text) => js(`window.confirm = () => true; $("notice").textContent = "";
      [...$("jobs").children[${jobList.findIndex(job => job.id === id)}].querySelectorAll("button")]
        .find(b => b.textContent === ${JSON.stringify(text)}).click()`);
    const before = requests.length;
    await press("T1", "Check again");
    await until(`$("notice").textContent === "Request accepted."`);
    const look = requests.slice(before).find(r => r.url.endsWith("/recheck"));
    assert.deepEqual([look?.url, look?.method, Boolean(look?.hasPostData)], [`${origin}/api/v1/jobs/T1/recheck`, "POST", false]);
    await press("T3", "Inspect");
    await until(`$("modal").open`);
    assert.equal(await js(`!$("detail").querySelector("form") && $("detail").textContent.includes("press Check again")`), true);
    await js(`$("close").click()`);
    await press("T1", "Add anyway or delete");
    await until(`$("modal").open && $("detail").querySelector("form")`);
    assert.deepEqual(await audit("add anyway"), []);
    await js(`$("detail").querySelector("form").requestSubmit()`);
    await until(`$("notice").textContent === "Request accepted."`);
    const fix = requests.slice(before).find(r => r.url.endsWith("/fix"));
    assert.equal(fix?.url, `${origin}/api/v1/jobs/T1/fix`);
    assert.deepEqual(JSON.parse(fix.postData), {title:"North Wind 2012", anyway:"tail"});
  }
  for (const [state, reason] of [["resolving"], ["link-expired"], ["review"], ["review", "dispatch-refused"]]) {
    const n = jobList.findIndex(job => job.state === state && job.review_reason === reason);
    const before = requests.length;
    await js(`window.confirm = () => true; $("notice").textContent = "";
      [...$("jobs").children[${n}].querySelectorAll("button")].find(b => b.textContent === "Cancel").click()`);
    await until(`$("notice").textContent === "Request accepted."`);
    const sent = requests.slice(before).find(r => r.url.endsWith("/cancel"));
    assert.equal(sent?.url, `${origin}/api/v1/jobs/${jobList[n].id}/cancel`, state);
    assert.equal(sent.method, "POST");
    assert.ok(!sent.hasPostData, state);
  }
  // Forget: one confirmation in plain words; nothing is sent without it, and afterwards the card says so.
  const importedCard = "S" + states.indexOf("imported");
  const forgets = () => requests.filter(r => r.url.endsWith("/forget"));
  const pressForget = `[...$("jobs").children[${jobList.findIndex(job => job.id === importedCard)}].querySelectorAll("button")]
    .find(b => b.textContent === "Forget").click()`;
  await js(`window.confirm = text => { window.asked = text; return false; }; ${pressForget}`);
  assert.equal(await js(`window.asked`),
    "Forget this download? The file stays in the library. The same link can then be added again.");
  assert.equal(forgets().length, 0);
  await js(`window.confirm = () => true; $("notice").textContent = ""; ${pressForget}`);
  await until(`$("notice").textContent === "Request accepted."`);
  assert.deepEqual(forgets().map(r => [r.url, r.method, Boolean(r.hasPostData)]),
    [[`${origin}/api/v1/jobs/${importedCard}/forget`, "POST", false]]);
  assert.ok((await cardText(importedCard)).includes("Forgotten. The same link can be added again."));
  assert.deepEqual(await buttons(importedCard), []);
  assert.ok((await cardText("S" + states.indexOf("review"))).includes("set aside before its files could be checked"));
  assert.deepEqual(await js(`[...$("filter").options].map(o => [o.value, o.textContent])`),
    [["", "Latest 100"], ...["review","quarantine","pending-selection","failed","downloading","imported"]
      .map(state => [state, labels[state][0]])]);
  assert.deepEqual(await audit("queue"), []);
  jobList.splice(0, Infinity, ...queue);
  await js(`$("refresh").click()`);
  await until(`$("jobs").children.length === ${jobList.length}`);
  await js(`document.querySelector("#jobs button").click()`);
  await until(`$("modal").open`);
  assert.equal(await js(`$("detail").textContent.includes(${JSON.stringify(hostile)}) && !document.querySelector("img")`), true);
  assert.deepEqual(await audit("inspect with title form"), []);
  assert.equal(await js(`$("detail").textContent.includes("5.5 GiB")`), true);
  assert.deepEqual(await js(`[$("detail").querySelector("h2").textContent, $("detail").querySelector("p[title]").title]`),
    ["Needs a check", "title"]);
  assert.ok((await js(`$("detail").textContent`)).includes("The title could not be read from the file name."));
  await js(`$("close").click(); [...document.querySelectorAll("#jobs button")].filter(b => b.textContent === "Inspect")[1].click()`);
  await until(`$("modal").open && $("detail").textContent.includes(".mp4")`);
  assert.deepEqual(await audit("inspect"), []);
  assert.equal(await js(`!$("detail").querySelector("form") && $("detail").textContent.includes("Delete staged file")`), true);
  assert.equal(await js(`$("detail").textContent.includes("500 bytes")`), true);
  await js(`$("close").click(); document.querySelector("[data-tab=add]").click()`);
  const {vectors} = JSON.parse(await readFile(new URL("../vectors/stream_vectors.json", import.meta.url)));
  const history = await send("Page.getNavigationHistory");
  const baseline = requests.length;
  for (const {id, input, expect, forbidden} of vectors) {
    const hint = await js(`streamHint(${JSON.stringify(input)})`);
    assert.equal(Boolean(hint), expect.selection === "hints", id);
    // The presence-only Python report hides even numbers. The local UI shows numeric hints.
    for (const value of forbidden) {
      if (hint.includes(value)) assert.ok(["item 424242", "index 5 size 987654321"].includes(hint), id);
    }
  }
  assert.equal(requests.length, baseline);
  // A stream route is not a file link, escaped or not; nothing is sent. (A playback link is: see below.)
  await js(`$("paste").value="https://example.org/%73tream/CANARY-stream"; $("send").click()`);
  await until(`$("notice").textContent.includes("direct HTTPS")`);
  assert.equal(requests.length, baseline);
  for (const text of ["CANARY-stream", vectors[1].input, vectors[0].input]) {
    const before = requests.length;
    await js(`$("kind").value="stream"; source(); $("paste").value=${JSON.stringify(text)}; $("send").click()`);
    await until(`$("notice").textContent.includes("Nothing sent")`);
    assert.equal(requests.length, before);
    assert.equal(await js(`$("paste").value + $("item").value + $("file").value`), "");
    assert.equal(await js(`$("hint").textContent.includes("No reliable")`), text !== vectors[0].input);
    assert.equal(await js(`localStorage.length + sessionStorage.length + document.cookie.length`), 0);
    assert.equal(await js(`$("paste").form === null`), true);
  }
  assert.deepEqual((await send("Page.getNavigationHistory")).entries.map(e => e.url), history.entries.map(e => e.url));
  await js(`$("item").value="42"; $("send").click()`);
  await until(`$("notice").textContent.includes("numeric")`);
  // A refusal the server names gets its sentence and keeps its code; an unknown code falls back to the status.
  for (const [status, message, reply = {}] of [[409,"Already queued"],[422,"Unsupported input"],
      [429, "The queue is full. Wait for some downloads to finish. (queue-full)", {error:"queue-full"}],
      [422, "This is a streaming add-on or playback link, not a file. In Stremio, use Copy video download link. (addon)",
        {error:"unsupported", reason:"addon"}],
      [422, "TorBox items are not accepted on this inbox. Use a direct file link. (provider-disabled)",
        {error:"unsupported", reason:"provider-disabled"}],
      [418, "The inbox refused this request. Refresh and try again. (denied)", {error:"denied"}],
      [422, "Unsupported input. Check the source or title. (mystery-code)", {error:"unsupported", reason:"mystery-code"}],
      [403, "This action is restricted. (constructor)", {error:"constructor"}],
      [201,"Queued."]]) {
    jobStatus = status;
    jobReply = reply;
    await js(`$("notice").textContent=""; $("file").value="7"; $("send").click()`);
    await until(`$("notice").textContent.${reply.error ? "endsWith" : "includes"}(${JSON.stringify(message)})`);
    const post = requests.findLast(r => r.method==="POST" && r.url.endsWith("/jobs"));
    assert.deepEqual(JSON.parse(post.postData), {category:"auto",source:{type:"torbox",kind:"torrent",item:42,file:7}});
  }
  assert.ok(requests.every(r => !JSON.stringify(r).includes("SYNTHETIC")));
  // The page offers only the sources the service accepts, and a typed item is sent as a torrent.
  await js(`document.querySelector("[data-tab=add]").click()`);
  assert.deepEqual(await js(`[...$("kind").options].map(o => o.value)`), ["direct", "torrent", "stream"]);
  await js(`$("notice").textContent=""; $("kind").value="torrent"; source(); $("item").value="5"; $("send").click()`);
  await until(`$("notice").textContent === "Queued."`);
  assert.deepEqual(JSON.parse(requests.findLast(r => r.method==="POST" && r.url.endsWith("/jobs")).postData),
    {category:"auto",source:{type:"torbox",kind:"torrent",item:5}});
  await js(`document.querySelector("[data-tab=add]").click()`);
  const wrapper = vectors.find(v => v.input?.includes("/elfmagic/Lantern")).input;
  await js(`$("kind").value="stream"; source(); $("paste").value=${JSON.stringify(wrapper.replace("Lantern","Elsewhere"))}; $("send").click()`);
  await until(`$("matches").querySelector("button") !== null`);
  await js(`$("matches").querySelector("button").click()`);
  await until(`$("matches").textContent.includes("No exact")`);
  assert.equal(await js(`$("matches").querySelectorAll("button").length`), 0);
  await js(`source(); $("paste").value=${JSON.stringify(wrapper.replace("Lantern","Single"))}; $("send").click()`);
  await until(`$("matches").querySelector("button") !== null`);
  await js(`$("matches").querySelector("button").click()`);
  await until(`$("matches").textContent.includes("Use item 1")`);
  assert.equal(await js(`$("matches").textContent.includes("Use item 1, file 5 · 30 bytes")`), true);
  assert.equal(await js(`$("item").value+$("file").value`), "");
  const start = requests.length;
  await js(`$("kind").value="stream"; source(); $("paste").value=${JSON.stringify(wrapper)}; $("send").click()`);
  await until(`$("matches").querySelector("button") !== null`);
  assert.equal(requests.length, start);
  await js(`$("matches").querySelector("button").click()`);
  await until(`$("matches").querySelectorAll("button").length===2`);
  assert.equal(await js(`$("item").value+$("file").value`), "");
  await js(`$("matches").querySelector("button").click()`);
  assert.equal(await js(`$("item").value+":"+ $("file").value`), "2:0");
  assert.equal(requests.length, start+1);
  await js(`$("send").click()`);
  await until(`$("notice").textContent === "Queued."`);
  assert.deepEqual(JSON.parse(requests[start+1].postData).source,{type:"torbox",kind:"torrent",item:2,file:0});
  assert.ok(requests.every(r => !JSON.stringify(r).includes("Lantern")));
  await js(`document.querySelector("[data-tab=add]").click()`);
  await js(`$("kind").value="direct"; source(); $("paste").value="https://files.invalid/CANARY";
            $("category").value="movie"; $("submit").requestSubmit()`);
  await until(`$("notice").textContent === "Queued."`);
  assert.equal(JSON.parse(requests.findLast(r => r.url.endsWith("/jobs") && r.method==="POST").postData).category, "movie");
  // A hosted wrapper pasted under the default Direct source: one click asks for matches with an empty POST and
  // compares digests on the device. One exact row queues its numeric pair at once, and the link stays on the
  // device. With two rows or none, the link itself goes to the inbox, which reads the torrent it plays.
  const matched = () => requests.filter(r => r.url === `${origin}/api/v1/torbox/matches`);
  const jobPosts = () => requests.filter(r => r.url === `${origin}/api/v1/jobs` && r.method === "POST");
  const waitFor = async (check, label) => {
    const deadline = Date.now()+4000;
    while (!check()) {
      if (Date.now() >= deadline) assert.fail(`${label}: ${errors}; ${await js(`$("notice").textContent`)}`);
      await new Promise(resolve => setTimeout(resolve, 30));
    }
  };
  const unique = [{item:1,file:5,size:30,digest:singleDigest}, {item:2,file:0,size:40,digest:lanternDigest}];
  const duplicate = [...unique, {item:3,file:7,size:50,digest:lanternDigest}];
  const hosted = async who => {
    for (const [files, local] of [[unique, true], [duplicate, false], [[], false]]) {
      const label = `${who} ${local ? "unique" : files.length ? "duplicate" : "none"}`;
      matchFiles = files;
      jobStatus = 201;
      await js(`document.querySelector("[data-tab=add]").click()`);
      assert.equal(await js(`$("kind").value`), "direct", label);
      const before = requests.length, asked = matched().length, queued = jobPosts().length;
      await js(`$("notice").textContent=""; $("paste").value=${JSON.stringify(wrapper)}; $("send").click()`);
      await waitFor(() => matched().length === asked + 1, `${label}: no match lookup`);
      await waitFor(() => jobPosts().length === queued + 1, `${label}: not queued`);
      await until(`$("notice").textContent === "Queued."`);
      const post = jobPosts().at(-1);
      assert.ok(requests.indexOf(matched().at(-1)) < requests.indexOf(post), label);
      const sent = requests.slice(before);
      assert.equal(sent.filter(r => r.url.includes("/torbox/")).length, 1, label);
      assert.ok(matched().slice(asked).every(r => r.method === "POST" && !r.hasPostData && r.postData === undefined), label);
      if (local) {
        assert.deepEqual(JSON.parse(post.postData), {category:"auto", source:{type:"torbox",kind:"torrent",item:2,file:0}}, label);
        for (const secret of [wrapper, "Lantern", "elfmagic", lanternDigest])
          assert.ok(sent.every(r => !JSON.stringify(r).includes(secret)), `${label}: sent ${secret.slice(0, 12)}`);
      } else {
        assert.deepEqual(JSON.parse(post.postData), {category:"auto", url:wrapper}, label);
        assert.ok(sent.filter(r => r !== post).every(r => !JSON.stringify(r).includes("Lantern")), label);
      }
      assert.equal(await js(`$("paste").value`), "", label);
    }
    // A playback link that carries no file name asks for no matches: the inbox reads it.
    const opaque = "https://aiostreams.elfhosted.com/playback/INVENTED-chunk/second-chunk?name=Lantern";
    const comet = "https://comet.invalid/INVENTED-settings/playback/0123456789abcdef0123456789abcdef01234567/0/8/1/3?name=Lantern";
    for (const link of [opaque, comet]) {
      jobStatus = 201;
      await js(`document.querySelector("[data-tab=add]").click()`);
      const asked = matched().length, queued = jobPosts().length;
      await js(`$("notice").textContent=""; $("paste").value=${JSON.stringify(link)}; $("send").click()`);
      await waitFor(() => jobPosts().length === queued + 1, `${who}: link not sent`);
      await until(`$("notice").textContent === "Queued."`);
      assert.deepEqual(JSON.parse(jobPosts().at(-1).postData), {category:"auto", url:link});
      assert.equal(matched().length, asked);
    }
    // The inbox's refusals are shown in words; nothing is queued and the field is cleared.
    for (const [reason, words] of [["not-cached", "not in your TorBox list"], ["link-unreadable", "could not read which torrent"],
                                   ["link-unreachable", "did not answer"]]) {
      jobStatus = 422;
      jobReply = {error:"unsupported", reason};
      await js(`document.querySelector("[data-tab=add]").click()`);
      await js(`$("notice").textContent=""; $("paste").value=${JSON.stringify(opaque)}; $("send").click()`);
      await until(`$("notice").textContent.includes(${JSON.stringify(words)})`);
      assert.equal(await js(`$("notice").textContent.includes(${JSON.stringify("(" + reason + ")")})`), true);
      assert.equal(await js(`$("paste").value`), "");
    }
    jobStatus = 201;
    // Other stream routes are still not file links.
    for (const link of ["https://files.invalid/stream/CANARY.mkv", "https://files.invalid/play/CANARY"]) {
      const queued = jobPosts().length;
      await js(`document.querySelector("[data-tab=add]").click()`);
      await js(`$("notice").textContent=""; $("paste").value=${JSON.stringify(link)}; $("send").click()`);
      await until(`$("notice").textContent.includes("direct HTTPS file link")`);
      assert.equal(jobPosts().length, queued);
    }
    await js(`$("submit").reset(); source()`);
  };
  await hosted("owner");
  assert.deepEqual(await audit("add"), []);
  await js(`document.querySelector("[data-tab=settings]").click()`);
  await until(`$("concurrent").value === "2"`);
  assert.deepEqual(await audit("settings"), []);
  await js(`$("speed").value="40"; $("limits").requestSubmit()`);
  await until(`$("notice").textContent === "Limits saved."`);
  assert.equal(limits.max_download_mbps, 40);
  await js(`$("name").value="phone"; $("issue").requestSubmit()`);
  await until(`$("modal").open`);
  assert.equal(await js(`document.querySelector("code").textContent`), "CANARY-issued");
  assert.deepEqual(await audit("token"), []);
  await js(`$("close").click()`);
  // Watch Later cleanup: list, cancel, then remove one file by explicit confirmation.
  const cleanup = part => requests.filter(r => r.url === `${origin}/api/v1/cleanup/${part}`);
  const articles = `[...$("detail").querySelectorAll("article")]`;
  const labelled = text => `[...$("detail").querySelectorAll("button")].filter(b => b.textContent === ${JSON.stringify(text)})`;
  const listed = async () => {
    const before = cleanup("items").length;
    await js(`$("watch").click()`);
    await until(`$("modal").open && ${articles}.length === ${watch.length}`);
    assert.equal(cleanup("items").length, before + 1);
    const request = cleanup("items").at(-1);
    assert.equal(request.method, "POST");
    assert.ok(!request.hasPostData && request.postData === undefined, "cleanup list sent a body");
    const shown = await js(`${articles}.map(a => ({text:a.textContent, buttons:[...a.querySelectorAll("button")].map(b => b.textContent)}))`);
    watch.forEach((item, index) => {
      assert.ok(shown[index].text.includes(item.relative), `Watch Later name ${index} is not shown as text`);
      assert.deepEqual(shown[index].buttons, item.active === false ? ["Select for removal"] : [], item.job_id);
    });
    assert.equal(await js(`${labelled("Remove file")}.length + $("detail").querySelectorAll("img,script,a,iframe,svg").length`), 0);
    assert.equal(await js(`document.title`), "Media inbox");
  };
  const select = async item => {
    const before = cleanup("select").length;
    await js(`${articles}[${watch.indexOf(item)}].querySelector("button").click()`);
    await until(`${labelled("Remove file")}.length === 1`);
    assert.equal(cleanup("select").length, before + 1);
    assert.deepEqual(JSON.parse(cleanup("select").at(-1).postData), {job_id:item.job_id, source:item.source});
    assert.equal(await js(`$("modal").open && $("detail").textContent.includes(${JSON.stringify(item.relative)})`), true);
    assert.equal(await js(`$("detail").querySelectorAll("img,script,a,iframe,svg").length`), 0);
    assert.equal(cleanup("confirm").length, 0);
  };
  assert.equal(await js(`$("owner").contains($("watch")) && $("watch").getClientRects().length > 0`), true);
  assert.equal(cleanup("items").length, 0);
  await listed();
  assert.deepEqual(await audit("watch later"), []);
  assert.deepEqual(await js(`${articles}.map(a => a.querySelector("small")?.textContent ?? "")`),
    ["Can’t be removed: the inbox can’t tell whether someone is watching it.", "Someone is watching it now.",
     "Can’t be removed: the inbox can’t tell whether someone is watching it.", "", ""]);
  const [idle, lured] = watch.slice(3);
  await select(idle);
  assert.deepEqual(await audit("remove"), []);
  await js(`$("close").click()`);
  await until(`!$("modal").open && !$("detail").children.length`);
  await new Promise(resolve => setTimeout(resolve, 200));
  assert.equal(cleanup("confirm").length, 0);
  assert.equal(watch.length, 5);
  await listed();
  await select(lured);
  await js(`${labelled("Remove file")}[0].click()`);
  await until(`!$("modal").open`);
  assert.equal(cleanup("confirm").length, 1);
  assert.deepEqual(JSON.parse(cleanup("confirm")[0].postData), {confirm:"confirm-2-W5"});
  assert.deepEqual(watch.map(item => item.job_id), ["W1", "W2", "W3", "W4"]);
  await listed();
  assert.equal(await js(`$("detail").textContent.includes("Remove file") || !!document.querySelector("img")`), false);
  assert.equal(cleanup("select").length, 2);
  // Without a report of what is being played, playback is unknown for every file: one plain sentence, no removal controls.
  const known = watch;
  watch = known.map(item => ({...item, active:null, played:null}));
  await js(`$("close").click()`);
  await listed();
  assert.equal(await js(`$("detail").querySelectorAll("button").length`), 0);
  assert.deepEqual(await js(`[...$("detail").children].filter(e => e.tagName === "P").map(p => p.textContent)`),
    ["Files can’t be removed right now: the inbox can’t tell whether someone is watching them. They stay in Watch Later."]);
  assert.equal(await js(`$("detail").querySelectorAll("article p, article small").length`), 0);
  watch = known;
  await js(`$("close").click()`);
  await listed();
  const ownerCleanup = requests.filter(r => r.url.includes("/cleanup/")).length;
  await js(`$("close").click(); $("logout").click()`);
  await until(`!$("login").hidden`);
  assert.equal(await js(`$("space").textContent`), "");
  assert.equal(await js(setupOffered), false);
  await js(`$("access").value="token"; $("secret").value="CANARY-device"; $("login").requestSubmit()`);
  await until(`$("jobs").children.length === ${jobList.length}`);
  // A device reads the same disk figures as the owner.
  await until(`$("space").textContent === ${JSON.stringify(shownSpace)}`);
  assert.equal(await js(`$("owner").hidden && !$("jobs").textContent.includes("Inspect")`), true);
  // What only the owner can do, a device is offered as a sign-in.
  assert.deepEqual(await buttons("A"), ["Sign in as owner"]);
  assert.ok((await cardText("A")).includes("Only the owner can move it on: sign in as owner to do it here."));
  assert.deepEqual(await buttons("E"), []);
  assert.deepEqual((await heads()).map(([head]) => head), ["auto · direct · Needs a check", "auto · direct · Needs a check",
    "auto · direct · Downloading", "auto · torbox · Downloading", "auto · direct · In the library"]);
  await hosted("phone");
  await js(`document.querySelector("[data-tab=add]").click(); $("kind").value="stream"; source();
            $("paste").value=${JSON.stringify(wrapper)}; $("send").click()`);
  await until(`$("notice").textContent.includes("Nothing sent")`);
  assert.equal(await js(`$("matches").childElementCount`), 0);
  assert.equal(await js(`document.documentElement.scrollWidth <= 360`), true);
  await js(`document.querySelector("[data-tab=settings]").click()`);
  await until(`!$("settings").hidden && $("current").textContent.startsWith("Imports")`);
  assert.equal(await js(`($("watch")?.getClientRects().length ?? 0) + $("detail").children.length`), 0);
  assert.equal(await js(`$("modal").open`), false);
  await js(`document.querySelector("[data-tab=queue]").click()`);
  await until(`!$("queue").hidden && $("jobs").children.length === ${jobList.length}`);
  assert.equal(requests.filter(r => r.url.includes("/cleanup/")).length, ownerCleanup);
  await js(`[...document.querySelectorAll("#jobs button")].find(b => b.textContent === "Pause").click()`);
  await until(`$("notice").textContent === "Request accepted."`);
  name = undefined;
  await js(`$("refresh").click()`);
  await until(`!$("login").hidden`);
  assert.equal(await js(`localStorage.length + sessionStorage.length + document.cookie.length`), 0);
  assert.equal(await js(`document.body.textContent.includes("CANARY")`), false);
  const submissions = () => requests.filter(r => r.url.endsWith("/jobs") && r.method === "POST");
  const count = submissions().length;
  await send("Page.navigate", {url:origin+"/share"});
  await until(`typeof shared !== "undefined" && shared.includes("CANARY-share") && !$("login").hidden`);
  // A fresh visit offers setup again; the server's refusal says why in plain words and removes the choice.
  for (const [status, message] of [[409, "The owner already exists. Sign in with the owner password."],
      [403, "First setup is not open here. Sign in with the owner password or a device token."]]) {
    setupStatus = status;
    // The first round uses the page's own choice; the second puts it back as a new visit would.
    if (!await js(setupOffered)) await js(`$("access").add(new Option("First setup", "setup"))`);
    await js(`$("access").value="setup";
      $("secret").value="CANARY-password"; $("notice").textContent=""; $("login").requestSubmit()`);
    await until(`$("notice").textContent === ${JSON.stringify(message)}`);
    assert.deepEqual(await js(`[${setupOffered}, $("access").value, $("login").hidden]`), [false, "password", false]);
  }
  await js(`$("access").value="token"; $("secret").value="CANARY-device"; $("login").requestSubmit()`);
  await until(`$("paste").value.includes("CANARY-share") && !$("add").hidden`);
  assert.equal(submissions().length, count);
  assert.equal(await js("location.href"), origin+"/");
  await js(`$("send").click(); $("send").click()`);
  await until(`$("notice").textContent === "Queued."`);
  assert.equal(submissions().length, count + 1);
  assert.ok(submissions().at(-1).postData.includes("CANARY-share"));
  assert.ok(requests.every(r => !r.url.includes("CANARY") && !r.postData?.includes("CANARY-stream")));
  assert.deepEqual(errors, []);
  console.log(`360px Chromium: ${vectors.length} local stream checks, confirmation, hosted matches, share, roles, queue, labels, controls, Watch Later cleanup, setup, expiry and 11 phone-width audits passed`);
} finally {
  clearTimeout(timer);
  if (browser.exitCode === null && !browser.signalCode) {
    const exited = once(browser, "exit");
    browser.kill();
    await exited;
  }
  await rm(profile, {recursive:true, force:true});
}
