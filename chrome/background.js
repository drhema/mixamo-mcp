// A browser session binds one tab explicitly. Adobe authentication stays inside that tab.
const state = chrome.storage.session;
const api = async (cfg, path, options = {}) => {
  const response = await fetch(`http://127.0.0.1:${cfg.port}/v1/bridge${path}`, {
    ...options, cache: "no-store", redirect: "error", credentials: "omit",
    headers: {"X-API-Key": cfg.key, "X-Bridge-Client": cfg.binding, ...options.headers}
  });
  if (!response.ok) throw Error(`Local service returned HTTP ${response.status}.`);
  return response;
};
const info = async (text) => state.set({info: text});
async function event(cfg, command, payload) {
  return (await api(cfg, `/${command.key}/event`, {
    method: "POST", headers: {"Content-Type": "application/json"},
    body: JSON.stringify({revision: command.revision, ...payload})
  })).json();
}
async function callTab(tabId, message) {
  const reply = await chrome.tabs.sendMessage(tabId, message);
  if (!reply || reply.error) throw Error(reply?.error || "Reload the Mixamo editor to activate its extension.");
  return reply;
}
async function sendSource(cfg, command) {
  const response = await api(cfg, `/${command.key}/source`);
  const file = await response.blob();
  // Runtime messages use JSON in Chrome. Small chunks avoid the per-message size ceiling.
  for (let position = 0; position < file.size; position += 65536) {
    const bytes = new Uint8Array(await file.slice(position, position + 65536).arrayBuffer());
    await callTab(cfg.tabId, {
      action: "bytes", key: command.key, offset: position,
      data: btoa(String.fromCharCode(...bytes))
    });
  }
  await callTab(cfg.tabId, {action: "commit", key: command.key,
    name: command.upload_name, size: file.size, previous: command.previous, previousId: command.previous_uuid});
}
let ticking = false;
async function tick() {
  if (ticking) return;
  ticking = true;
  try {
    const {cfg} = await state.get("cfg");
    if (!cfg) return;
    const tab = await chrome.tabs.get(cfg.tabId);
    if (!tab.url || new URL(tab.url).origin !== "https://www.mixamo.com") {
      await info("Return the connected tab to signed-in Mixamo.");
      return;
    }
    const {command} = await (await api(cfg, "/next")).json();
    const {current, capture} = await state.get(["current", "capture"]);
    await state.set({current: command});
    if (!command) {
      await info("Connected. Waiting for a job or local FBX validation.");
      return;
    }
    if (command.phase.startsWith("wait_")) {
      const waiting = "Waiting for the FBX from this tab. If Chrome already saved it, select that FBX in the extension.";
      await info(waiting);
      if (Date.now() / 1000 - command.phase_started > 40) {
        await event(cfg, command, {kind: "pause", message: waiting});
      }
      if (capture?.token === command.download_id && Number.isInteger(capture.itemId)) {
        const [item] = await chrome.downloads.search({id: capture.itemId});
        if (item?.state === "complete" && item.filename.replaceAll("\\", "/").endsWith(`/mixamo-local/${capture.token}.fbx`)) {
          await event(cfg, command, {kind: "downloaded"});
          await state.remove("capture");
        } else if (item?.state === "interrupted") {
          // Reusing the download item avoids submitting another Mixamo export.
          const msg = "Chrome interrupted this FBX. Resume it in chrome://downloads or save the matching FBX and select it here.";
          await event(cfg, command, {kind: "pause", message: msg});
        }
      }
      return;
    }
    if (!current || current.key !== command.key) await state.remove(["capture", "checkpoint"]);
    const {checkpoint} = await state.get("checkpoint");
    const reply = await callTab(cfg.tabId, {action: "step", command, checkpoint});
    if (!reply) throw Error("Reload Mixamo once after loading the extension.");
    if (reply.message) await info(reply.message);
    if (reply.checkpoint) await state.set({checkpoint: reply.checkpoint});
    if (reply.file) await sendSource(cfg, command);
    if (reply.kind === "armed") {
      await state.set({capture: {token: command.download_id, tabId: cfg.tabId, started: Date.now()}});
      // Record submission intent before clicking Download. A restart can recover the file
      // without clicking Download again and starting a second remote export.
      await event(cfg, command, {kind: "armed"});
      await callTab(cfg.tabId, {action: "download", key: command.key});
    } else if (reply.kind) {
      const {kind, message, character, character_uuid, state: waitState} = reply;
      await event(cfg, command, {kind, message, character, character_uuid, state: waitState});
    }
  } catch (error) {
    await info(error.message);
  } finally {
    ticking = false;
  }
}

async function digest(url) {
  const bytes = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(url));
  return Array.from(new Uint8Array(bytes), b => b.toString(16).padStart(2, "0")).join("");
}
const downloadDomains = ["amazonaws.com", "cloudfront.net", "mixamo.com", "adobe.com", "adobe.io"];
// Mixamo navigates the active tab to its completed signed download. Match that tab's
// navigation against the actual download item. Only a URL digest is retained.
chrome.webNavigation.onBeforeNavigate.addListener(async details => {
  const {capture} = await state.get("capture");
  if (!capture || capture.tabId !== details.tabId || details.frameId !== 0 || Date.now() - capture.started > 600000) return;
  const hash = await digest(details.url);
  const {capture: live} = await state.get("capture");
  if (live?.token === capture.token) await state.set({capture: {...live, hash}});
}, {url: downloadDomains.map(hostSuffix => ({hostSuffix, schemes: ["https"]}))});

chrome.downloads.onDeterminingFilename.addListener((item, suggest) => {
  (async () => {
    const {capture} = await state.get("capture");
    if (!capture?.hash || !/\.fbx$/i.test(item.filename) || Date.now() - capture.started > 600000) return suggest();
    const hashes = await Promise.all([item.url, item.finalUrl].filter(Boolean).map(digest));
    if (!hashes.includes(capture.hash)) return suggest();
    await state.set({capture: {...capture, itemId: item.id}});
    suggest({filename: `mixamo-local/${capture.token}.fbx`, conflictAction: "uniquify"});
  })().catch(() => suggest());
  return true;
});
chrome.downloads.onChanged.addListener(change => { if (change.state) void tick(); });
chrome.alarms.create("bridge", {periodInMinutes: 0.5});
chrome.alarms.onAlarm.addListener(() => void tick());
chrome.runtime.onMessage.addListener((message, sender, respond) => {
  if (message.action === "heartbeat" && sender.tab) {
    state.get("cfg").then(({cfg}) => { if (cfg?.tabId === sender.tab.id) void tick(); });
    return;
  }
  if (sender.tab || sender.url !== chrome.runtime.getURL("popup.html")) return;
  (async () => {
    if (message.action === "connect") {
      const [tab] = await chrome.tabs.query({active: true, currentWindow: true});
      if (!tab?.url || new URL(tab.url).origin !== "https://www.mixamo.com") throw Error("Open the Mixamo editor in the active tab first.");
      if (!/^\d+$/.test(message.port) || +message.port < 1 || +message.port > 65535 || !message.key) throw Error("Enter a valid loopback port and local API key.");
      const {cfg: previous} = await state.get("cfg");
      if (previous && previous.tabId !== tab.id) throw Error("Disconnect the previous tab before binding another.");
      const cfg = {tabId: tab.id, port: message.port, key: message.key, binding: previous?.binding || crypto.randomUUID()};
      await api(cfg, "/next");
      await state.set({cfg, info: "Connected to this tab."});
      void tick();
    } else if (message.action === "disconnect") {
      await state.clear();
    } else if (message.action === "refresh") {
      await tick();
    } else if (message.action === "confirmIdentity") {
      const {current, cfg, checkpoint} = await state.get(["current", "cfg", "checkpoint"]);
      if (!cfg || current?.phase !== "upload" || !(current.submitted_at || (checkpoint?.key === current.key && checkpoint.submitted))) throw Error("No submitted upload awaits identity confirmation.");
      const identity = await callTab(cfg.tabId, {action: "confirmIdentity", key: current.key});
      if (!identity?.character || identity.character === current.previous) throw Error("The new, distinguishable character must be visible in the connected editor.");
      await event(cfg, current, {kind: "uploaded", ...identity});
    }
    const {cfg, info: status, current} = await state.get(["cfg", "info", "current"]);
    return {ok: true, connected: Boolean(cfg), info: status || "Disconnected.", phase: current?.phase,
            name: current?.name, previous: current?.previous};
  })().then(respond, error => respond({ok: false, info: error.message}));
  return true;
});
