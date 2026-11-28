const el = id => document.getElementById(id);
async function act(action, options = {}) {
  const result = await chrome.runtime.sendMessage({action, ...options});
  el("status").textContent = result.info;
  if (!result.ok) return;
  el("connect").hidden = result.connected;
  el("bound").hidden = !result.connected;
  el("recover").hidden = !result.phase?.startsWith("wait_");
  el("confirm").hidden = result.phase !== "upload";
}
el("connect").onsubmit = async event => {
  event.preventDefault();
  await act("connect", {port: el("port").value, key: el("key").value});
  el("key").value = "";
};
el("disconnect").onclick = () => act("disconnect");
el("refresh").onclick = () => act("refresh");
el("confirm").onclick = async () => {
  const {current} = await chrome.storage.session.get("current");
  if (current && confirm(`I can see the newly uploaded model for "${current.name}" in the connected tab.`)) await act("confirmIdentity");
};
el("file").onchange = async () => {
  const file = el("file").files[0];
  const {cfg, current} = await chrome.storage.session.get(["cfg","current"]);
  if (!file || !cfg || !current?.phase.startsWith("wait_")) return;
  const label = current.phase === "wait_backup" ? `the previous rigged character "${current.previous}"` : `the requested export for "${current.name}"`;
  if (!confirm(`Use "${file.name}" as ${label}? Choose the file exported by this job in the bound tab.`)) return;
  try {
    const response = await fetch(`http://127.0.0.1:${cfg.port}/v1/bridge/${current.key}/manual-file?revision=${current.revision}`, {
      method: "PUT", headers: {"X-API-Key": cfg.key, "X-Bridge-Client": cfg.binding},
      credentials: "omit", redirect: "error", body: file
    });
    if (!response.ok) throw Error(`File rejected (HTTP ${response.status}).`);
    el("status").textContent = "FBX received for local validation.";
    el("recover").hidden = true;
  } catch (error) { el("status").textContent = error.message; }
  el("file").value = "";
};
act("status");
