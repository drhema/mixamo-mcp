// All selectors refer to the visible editor on the bound tab. A changed interface pauses the job.
const find = (selector, root = document) => root.querySelector(selector);
const all = (selector, root = document) => [...root.querySelectorAll(selector)];
const norm = value => (value || "").trim().toLowerCase().replace(/\.(fbx|obj|zip)$/, "");
const shown = el => el && el.getClientRects().length > 0;
const button = (label, root = document) => all("button,a", root).find(
  el => shown(el) && !el.disabled && norm(el.textContent) === norm(label));
const pause = (message, state = "browser_required") => ({kind: "pause", state, message});
const U = "[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}";
const rigPath = new RegExp("^/api/v1/characters/(" + U + ")/assets/rigged/verold\\.json$", "i");
const productPath = new RegExp("^/api/v1/products/(" + U + ")$", "i");
const modelLoads = [];
const motionLoads = [];
let observer;
function observeResources() {
  if (observer) return;
  const collect = entry => {
    const url = new URL(entry.name, location.href);
    if (url.origin !== location.origin) return;
    // Keep only identifiers from model/preview resource paths, never URL queries or credentials.
    for (const [pattern, values] of [[rigPath, modelLoads], [productPath, motionLoads]]) {
      const match = pattern.exec(url.pathname);
      if (match) {
        values.push({id: match[1].toLowerCase(), time: performance.timeOrigin + entry.startTime});
        if (values.length > 100) values.shift();
      }
    }
  };
  observer = new PerformanceObserver(list => list.getEntries().forEach(collect));
  observer.observe({type: "resource", buffered: true});
}
function preview() {
  const title = find(".product-preview .product-nav h2");
  if (!shown(title)) return {};
  const character = find("strong", title);
  return {character: (character || title).textContent.trim(),
          motion: character ? find(".animation-settings-header h3")?.textContent.trim() : null,
          id: modelLoads.at(-1)?.id};
}
function sameCharacter(name, id = null) {
  const current = preview();
  return Boolean(name && norm(current.character) === norm(name) && (!id || !current.id || id === current.id));
}
function closeMotion() {
  const clear = find(".animation-settings-header .close");
  if (!clear) return pause("Remove the preview animation using the × next to its name and leave the character visible.");
  clear.click();
  return {};
}

let pending, segments, segmentSize = 0, armed;
function clearUpload() { segments = null; segmentSize = 0; }
function uploadedIdentity(started) {
  const ids = new Set(modelLoads.filter(model => model.time >= started).map(model => model.id));
  return ids.size === 1 ? [...ids][0] : null;
}
function uploadStep(cmd, cp) {
  const modal = find(".autorig-modal");
  const submitted = cp.submitted || cmd.submitted_at;
  const fresh = !submitted;
  if (fresh && !sameCharacter(cmd.previous, cmd.previous_uuid)) {
    return pause(`The character changed after backup. Restore "${cmd.previous}" in this tab before continuing.`);
  }
  if (!modal) {
    if (!fresh && sameCharacter(cmd.stem) && !preview().motion) {
      return {kind: "uploaded", character: preview().character, character_uuid: uploadedIdentity(submitted)};
    }
    if (!fresh) return pause(`Check the newly uploaded model. If Mixamo used an internal model name, verify its appearance and use “Confirm uploaded model” in the extension. Expected file: ${cmd.upload_name}.`);
    const open = button("Upload Character", find(".editor-sidebar") || document);
    if (!open) return pause("Open the signed-in Mixamo editor and leave its Upload Character button visible.");
    open.click();
    return {};
  }
  const text = modal.textContent;
  if (shown(find(".alert-danger", modal))) {
    return {kind: "failed", message: find(".alert-danger", modal).textContent.trim().slice(0, 350)};
  }
  if (/unable to map|unable to determine your skeleton mapping|failed to|error occurred|sorry, (?:we|unable)/i.test(text)) {
    return {kind: "failed", message: (modal.querySelector("h4,.alert-danger")?.textContent || "Mixamo rejected the uploaded character.").trim().slice(0, 350)};
  }
  if (find('input[type=file]', modal) && fresh) {
    clearUpload(); segments = [];
    return {file: true, checkpoint: {key: cmd.key, submitted: Date.now()}};
  }
  if (find('input[type=file]', modal)) {
    return pause("The upload is still at the file picker. Select the intended file manually in this dialog, or cancel the local job and retry.");
  }
  if (/place markers|orient your|rotate your/i.test(text) || shown(find(".autorig-marker,.autorig-overlay", modal))) {
    return pause("Orient the model, place the joint markers in this Mixamo tab, and click Next. The job resumes after the rig preview appears.", "needs_markers");
  }
  if (/press next to confirm|proceed with this new character|your character is ready to use|auto-rigging complete/i.test(text)) {
    // Confirmation may overwrite the old current character. Require the same underlying
    // editor heading that was backed up before the submitted model became visible.
    const heading = preview().character;
    if (!heading || ![norm(cmd.previous), norm(cmd.stem)].includes(norm(heading))) return pause("The editor character changed during the upload. Verify the current character and finish the review manually.");
    const next = button("Next", modal) || button("Make this my current character", modal) || button("Animate", modal);
    if (next) { next.click(); return {}; }
  }
  if (/uploading|processing|just a moment|auto-rigging…/i.test(text)) {
    if (submitted && Date.now() - submitted > 600000) return pause("Mixamo is still processing the upload after ten minutes. Inspect its dialog before continuing or cancelling this job.");
    return {};
  }
  return pause("Review the current step in the Mixamo upload dialog and complete it for the intended model.");
}

function choice(input, value) {
  if (input.type === "checkbox") {
    if (typeof value !== "boolean") throw Error("A checkbox requires true or false.");
    if (input.checked !== value) input.click();
    return input.checked === value;
  }
  if (input.type !== "text" || typeof value !== "number") throw Error("This animation setting has an unsupported control type.");
  if (Number(input.value) === value) return true;
  input.focus();
  Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, "value").set.call(input, String(value));
  input.dispatchEvent(new Event("input", {bubbles: true}));
  input.dispatchEvent(new Event("change", {bubbles: true}));
  input.blur();
  return false; // Read back React's committed value on the next tick.
}
const settingName = value => value.trim().toLowerCase().split("[")[0].trim().replace(/[^a-z0-9]+/g, "_").replace(/^_|_$/g,"")
  .replace(/^inplace$/, "in_place").replace(/^character_arm_space$/, "arm_space");
function applySettings(settings, cp) {
  const nodes = all(".animation-settings-list input").filter(shown);
  for (const [key, requested] of Object.entries(settings)) {
    const inputs = nodes.filter(el => settingName(el.name) === key);
    if (inputs.length !== (Array.isArray(requested) ? requested.length : 1) || inputs.some(el => el.disabled)) {
      return {kind: "failed", message: `The selected character and clip do not expose setting "${key}" in Chrome.`};
    }
    const values = Array.isArray(requested) ? requested : [requested];
    for (let i = 0; i < inputs.length; i++) {
      const actual = inputs[i].type === "checkbox" ? inputs[i].checked : Number(inputs[i].value);
      if (actual === values[i]) continue;
      const attempt = key + "-" + i;
      if (cp.settingAttempt === attempt) return {kind: "failed", message: `Mixamo did not retain the requested value for "${key}".`};
      choice(inputs[i], values[i]);
      return {checkpoint: {...cp, settingAttempt: attempt}};
    }
  }
  return null;
}
function animationStep(cmd, cp) {
  const {animation_id: id, animation_name: name, settings = {}} = cmd.options;
  if (!name || !id) return {kind: "failed", message: "An animation name and exact catalog ID are required for a Chrome export."};
  const current = preview();
  if (current.motion && !cp.clicked && !cp.manual && !cp.cleared) {
    const clearing = closeMotion();
    return clearing.kind ? clearing : {checkpoint: {...cp, cleared: true}};
  }
  const selected = find(".product-animation.product-selected");
  const imageShowsID = selected && all(".product-image img", selected).some(img => img.src.includes(id));
  const loadedID = motionLoads.filter(e => e.time >= (cp.selectionTime || Infinity)).at(-1)?.id;
  if (norm(current.motion) === norm(name) && (imageShowsID || loadedID === id.toLowerCase())) {
    return applySettings(settings, cp);
  }
  if (cp.clicked || cp.manual) {
    return pause(`Select the requested clip "${name}" (${id}) in this tab. The extension waits for a matching catalog ID and character before export.`);
  }
  const search = new URLSearchParams(location.hash.split("?")[1] || "");
  if (search.get("query") !== name || search.get("type") !== "Motion,MotionPack") {
    location.hash = "/?" + new URLSearchParams({type: "Motion,MotionPack", query: name, page: 1});
    return {};
  }
  const candidates = all(".product-animation").filter(node => norm(find(".product-info p", node)?.textContent) === norm(name));
  const chosen = candidates.find(node => all(".product-image img", node).some(img => img.src.includes(id))) ||
    (candidates.length === 1 ? candidates[0] : null);
  if (!chosen) {
    return { ...pause(`Select "${name}" with catalog ID ${id} in this tab; matching names are ambiguous or on another search page.`),
             checkpoint: {...cp, manual: true, selectionTime: Date.now()} };
  }
  const when = Date.now();
  chosen.click();
  return {checkpoint: {...cp, clicked: true, selectionTime: when}};
}
function configureDownload(modal, animate, options) {
  const picks = animate ? {
    "format": "fbx7_2019", "skin": String(options.with_skin), "frames per second": String(options.fps), "keyframe reduction": "0"
  } : {"format": "fbx7_2019", "pose": "t-pose"};
  for (const [key, wanted] of Object.entries(picks)) {
    const group = all(".form-group", modal).find(g => norm(find("label", g)?.textContent) === key);
    const select = group && find("select", group);
    if (!select || !all("option", select).some(option => option.value === wanted)) throw Error(`Mixamo does not offer the requested ${key} option in this dialog.`);
    if (select.value !== wanted) {
      select.value = wanted;
      select.dispatchEvent(new Event("change", {bubbles:true}));
      return false;
    }
  }
  return true;
}
function step(cmd, checkpoint) {
  pending = cmd;
  observeResources();
  const cp = checkpoint?.key === cmd.key ? checkpoint : {key: cmd.key};
  if (button("Log In") || button("Sign In")) return pause("Sign in to Mixamo in the bound tab and return to the editor.", "auth_required");
  if (cmd.phase === "upload") return uploadStep(cmd, cp);
  if (find(".autorig-modal,.modal-dialog:not(.asset-download-modal .modal-dialog)") && !find(".asset-download-modal")) {
    return pause("Finish or close the unrelated dialog in this tab so the current character can be verified.");
  }
  const shownModel = preview();
  if (!shownModel.character) return pause("Open the editor and wait until its current character name is visible.");
  if (find(".viewer-holder .editor-spinner-error")) return {kind: "failed", message: "Mixamo could not load the character or clip in the viewer."};
  if (find(".viewer-holder .editor-loading-screen")) return {};
  if (cmd.phase === "inspect") {
    return {kind: "character", character: shownModel.character, character_uuid: shownModel.id};
  }
  const backup = cmd.phase === "backup";
  const expected = backup ? cmd.previous : cmd.actual;
  const expectedID = backup ? cmd.previous_uuid : cmd.character_uuid;
  if (!sameCharacter(expected, expectedID)) return pause(`Current character changed. Restore "${expected}" in the bound tab.`);
  const animate = !backup && Boolean(cmd.options?.animation_id);
  if (!animate && shownModel.motion) return closeMotion();
  let modal = find(".asset-download-modal .modal-dialog");
  if (animate) {
    const result = animationStep(cmd, cp);
    if (result) return result;
  }
  if (!modal) {
    const open = button("Download", find(".editor-sidebar") || document);
    if (!open) return pause("Show the Download button for the intended character in the editor.");
    open.click(); return {};
  }
  if (!configureDownload(modal, animate, cmd.options)) return {};
  const submit = button("Download", modal);
  if (!submit) return pause("Wait for Mixamo's Download Settings dialog or check the existing Chrome download.");
  armed = {key: cmd.key, expected, expectedID, animate, cmd, cp, submit, modal};
  return {kind: "armed"};
}
chrome.runtime.onMessage.addListener((message, sender, reply) => {
  if (sender.id !== chrome.runtime.id) return;
  try {
    if (message.action === "step") reply(step(message.command, message.checkpoint));
    else if (message.action === "bytes") {
      if (!segments || pending?.key !== message.key || message.offset !== segmentSize) throw Error("The staged upload changed.");
      const data = Uint8Array.from(atob(message.data), c => c.charCodeAt(0));
      segments.push(data); segmentSize += data.length;
      reply({ok:true});
    } else if (message.action === "commit") {
      if (!segments || segmentSize !== message.size || pending?.key !== message.key || !sameCharacter(message.previous, message.previousId)) throw Error("Character or source changed while preparing upload.");
      const input = find(".autorig-modal input[type=file]");
      if (!input) throw Error("The upload dialog closed.");
      const transfer = new DataTransfer();
      transfer.items.add(new File(segments, message.name, {type:"application/octet-stream"}));
      input.files = transfer.files;
      clearUpload();
      input.dispatchEvent(new Event("change", {bubbles:true}));
      reply({ok:true});
    } else if (message.action === "download") {
      if (!armed || armed.key !== message.key || !shown(armed.submit) || !sameCharacter(armed.expected, armed.expectedID) ||
          (armed.animate && animationStep(armed.cmd, armed.cp)) || !configureDownload(armed.modal, armed.animate, armed.cmd.options)) throw Error("The editor selection changed before export. Verify the character and download from the tab.");
      const submit = armed.submit; armed = null; submit.click(); reply({ok:true});
    } else if (message.action === "confirmIdentity") {
      const current = preview();
      if (!pending || pending.key !== message.key || find(".autorig-modal,.editor-loading-screen") || current.motion) throw Error("Show the rigged model alone in the editor.");
      reply({character:current.character}); // User-confirmed visual identity; no remote UUID inferred.
    }
  } catch (err) {
    if (message.action === "step") reply(pause(err.message));
    else reply({error:err.message});
  }
});
setInterval(() => chrome.runtime.sendMessage({action: "heartbeat"}).catch(() => {}), 1800);
