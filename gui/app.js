"use strict";

function bootstrapToken() {
  const params = new URLSearchParams(location.search);
  const fromUrl = params.get("token") || "";
  if (fromUrl) {
    try { sessionStorage.setItem("guiToken", fromUrl); } catch (_e) { /* private mode */ }
    params.delete("token");
    const query = params.toString();
    history.replaceState(null, "", `${location.pathname}${query ? `?${query}` : ""}${location.hash}`);
    return fromUrl;
  }
  try { return sessionStorage.getItem("guiToken") || ""; } catch (_e) { return ""; }
}
const token = bootstrapToken();
const $ = (id) => document.getElementById(id);

const form = $("form");
const input = $("input");
const output = $("output");
const photoQuality = $("photoQuality");
const videoCrf = $("videoCrf");
const keepMetadata = $("keepMetadata");
const audioMode = $("audioMode");
const opusBitrate = $("opusBitrate");
const dryRun = $("dryRun");
const startBtn = $("startBtn");
const stopBtn = $("stopBtn");
const progressBar = $("progressBar");
const barFill = $("barFill");
const log = $("log");
const errorBox = $("errorBox");

const FALLBACK_PROFILES = {
  archive: { crf: 20, photo_quality: 100, keep_metadata: true },
  balanced: { crf: 28, photo_quality: 88, keep_metadata: false },
  compact: { crf: 32, photo_quality: 82, keep_metadata: false },
};

let profiles = FALLBACK_PROFILES;
let running = false;
let since = 0;
let pollTimer = null;
let lastCode = null;
let exited = false;
let interrupted = false;
let reportPath = "";
let formLocked = false;
let submitting = false;
let selectedProfile = "balanced";
let planInfo = null;
let sawStart = false;
let sawSummary = false;
let dryRunRun = false;
let stopRequested = false;
let pollFailures = 0;
let tracebackShown = false;

function status(state, text) {
  $("runStatus").dataset.state = state;
  $("statusText").textContent = text;
}

function api(path, options = {}) {
  const controller = new AbortController();
  const timer = window.setTimeout(() => controller.abort(), 10000);
  return fetch(path, {
    ...options,
    signal: controller.signal,
    headers: {
      "Content-Type": "application/json",
      "X-GUI-Token": token,
      ...(options.headers || {}),
    },
  }).then(async (response) => {
    let body = {};
    try { body = await response.json(); } catch (_error) { /* empty body */ }
    if (!response.ok) {
      throw new Error(body.error || `Errore ${response.status}`);
    }
    return body;
  }).finally(() => window.clearTimeout(timer));
}

function humanBytes(value) {
  const n = Number(value) || 0;
  if (n < 1024) return `${n} B`;
  const units = ["KiB", "MiB", "GiB", "TiB"];
  let size = n / 1024;
  let index = 0;
  while (size >= 1024 && index < units.length - 1) {
    size /= 1024;
    index += 1;
  }
  const digits = size >= 100 ? 0 : size >= 10 ? 1 : 2;
  return `${size.toFixed(digits).replace(".", ",")} ${units[index]}`;
}

function humanDuration(value) {
  const seconds = Math.max(0, Math.round(Number(value) || 0));
  if (seconds < 60) return `${seconds}s`;
  const minutes = Math.floor(seconds / 60);
  if (minutes < 60) return `${minutes}m ${String(seconds % 60).padStart(2, "0")}s`;
  return `${Math.floor(minutes / 60)}h ${String(minutes % 60).padStart(2, "0")}m`;
}

function setRangeFill(element) {
  const min = Number(element.min);
  const max = Number(element.max);
  const pct = ((Number(element.value) - min) / (max - min)) * 100;
  element.style.setProperty("--fill", `${pct}%`);
}

function syncPhoto() {
  const quality = Number(photoQuality.value);
  $("photoValue").textContent = `q${quality}`;
  const lossless = quality === 100;
  keepMetadata.disabled = lossless;
  if (lossless) keepMetadata.checked = true;
  $("photoNote").textContent = lossless
    ? "Ricostruzione JPEG byte-identica: i metadati restano per forza."
    : quality >= 90
      ? "Molto conservativo: il risparmio è più contenuto, la resa è quasi indistinguibile."
      : quality >= 80
        ? "A occhio nudo la differenza è minima; lo spazio risparmiato è netto."
        : "Più aggressivo: utile per archivi personali, controlla qualche foto prima di cancellare l’originale.";
  setRangeFill(photoQuality);
}

function syncVideo() {
  const crf = Number(videoCrf.value);
  $("videoValue").textContent = String(crf);
  const audioNote = audioMode.value === "opus"
    ? "L’audio viene convertito in Opus."
    : "L’audio viene copiato senza ricodifica.";
  $("videoNote").textContent = crf <= 24
    ? `Molto conservativo: file più grandi, dettaglio massimo. ${audioNote}`
    : crf <= 30
      ? `${audioNote} CRF più alto = file più piccolo.`
      : `Più aggressivo: buono per video lunghi, meno indicato per clip con molto dettaglio. ${audioNote}`;
  setRangeFill(videoCrf);
}

function syncAudio() {
  opusBitrate.disabled = audioMode.value !== "opus";
}

function syncPresetState() {
  const quality = Number(photoQuality.value);
  const crf = Number(videoCrf.value);
  let matched = null;
  for (const [name, profile] of Object.entries(profiles)) {
    if (quality === profile.photo_quality && crf === profile.crf &&
        keepMetadata.checked === profile.keep_metadata) {
      matched = name;
      break;
    }
  }
  if (matched) selectedProfile = matched;
  form.querySelectorAll('input[name="profile"]').forEach((radio) => {
    radio.checked = radio.value === matched;
  });
  $("customPreset").hidden = Boolean(matched);
}

function applyProfile(name) {
  const profile = profiles[name];
  if (!profile) return;
  selectedProfile = name;
  photoQuality.value = profile.photo_quality;
  videoCrf.value = profile.crf;
  keepMetadata.checked = profile.keep_metadata;
  syncPhoto();
  syncVideo();
  syncPresetState();
}

function presetTags() {
  for (const [name, profile] of Object.entries(profiles)) {
    const tag = document.querySelector(`[data-preset-tag="${name}"]`);
    if (tag) tag.textContent = `q${profile.photo_quality} · CRF ${profile.crf}`;
  }
}

function setFormLocked(locked) {
  formLocked = locked;
  form.querySelectorAll("input, select").forEach((element) => {
    element.disabled = locked;
  });
  startBtn.disabled = locked;
  if (!locked) {
    syncPhoto();
    syncAudio();
  }
}

function setStartLabel() {
  startBtn.querySelector("span").textContent = running
    ? "Elaborazione in corso…"
    : dryRun.checked
      ? "Avvia analisi"
      : "Avvia ottimizzazione";
}

function resetRunView() {
  exited = false;
  $("percent").textContent = "0%";
  $("fraction").textContent = "0 / 0 file";
  barFill.style.width = "0%";
  progressBar.setAttribute("aria-valuenow", "0");
  for (const [id, value] of [["statConverted", "0"], ["statCopied", "0"], ["statSkipped", "0"], ["statFailed", "0"]]) {
    $(id).textContent = value;
  }
  $("speed").textContent = "—";
  $("eta").textContent = "—";
  $("currentFile").hidden = true;
  $("currentFile").textContent = "";
  $("summary").hidden = true;
  $("runDone").hidden = true;
  $("errorBox").hidden = true;
  $("toolsWarning").hidden = true;
  $("toolsWarning").textContent = "";
  planInfo = null;
  sawStart = false;
  sawSummary = false;
  tracebackShown = false;
  log.replaceChildren();
  const empty = document.createElement("li");
  empty.className = "log-empty";
  empty.textContent = "Qui compaiono i file elaborati e gli eventuali errori.";
  log.append(empty);
  $("activityCount").textContent = "";
  reportPath = "";
}

function showError(message) {
  errorBox.classList.remove("info");
  errorBox.textContent = message;
  errorBox.hidden = false;
}

function showInfo(message) {
  errorBox.classList.add("info");
  errorBox.textContent = message;
  errorBox.hidden = false;
}

function addLog(item) {
  const empty = log.querySelector(".log-empty");
  if (empty) empty.remove();
  log.append(item);
  while (log.children.length > 60) log.firstElementChild.remove();
  log.scrollTop = log.scrollHeight;
}

function fileLog(event) {
  const row = document.createElement("li");
  row.dataset.kind = event.status || "unknown";
  const body = document.createElement("div");
  const path = document.createElement("div");
  path.className = "log-path";
  path.textContent = event.source || event.destination || "file";
  body.append(path);

  const labels = {
    converted: "Convertito",
    copied: event.operation === "copy_json" ? "JSON copiato" : "Copiato",
    skipped: "Già completato",
    failed: "Fallito",
  };
  const meta = document.createElement("div");
  meta.className = "log-meta";
  meta.textContent = labels[event.status] || event.operation || event.status || "";
  body.append(meta);

  if (event.error) {
    const error = document.createElement("div");
    error.className = "log-error";
    error.textContent = event.error;
    body.append(error);
  } else if (event.reason && event.status !== "converted") {
    const reason = document.createElement("div");
    reason.className = "log-meta";
    reason.textContent = event.reason;
    body.append(reason);
  }
  row.append(body);
  addLog(row);
}

function lineLog(message, isError = false) {
  const row = document.createElement("li");
  row.className = `log-line${isError ? " error" : ""}`;
  row.textContent = message;
  addLog(row);
}

function updateProgress(event) {
  const total = Number(event.total) || 0;
  const done = Number(event.done) || 0;
  const pct = total > 0 ? Math.min(100, Math.max(0, (done / total) * 100)) : 0;
  $("percent").textContent = `${Math.round(pct)}%`;
  $("fraction").textContent = `${done} / ${total} file`;
  barFill.style.width = `${pct}%`;
  progressBar.setAttribute("aria-valuenow", String(Math.round(pct)));
  progressBar.setAttribute("aria-valuetext", `${done} di ${total} file, ${Math.round(pct)}%`);
  $("statConverted").textContent = String(event.converted ?? 0);
  $("statCopied").textContent = String(event.copied ?? 0);
  $("statSkipped").textContent = String(event.skipped ?? 0);
  $("statFailed").textContent = String(event.failed ?? 0);
  $("speed").textContent = event.speed ? `${humanBytes(event.speed)}/s` : "—";
  $("eta").textContent = event.eta ? humanDuration(event.eta) : "—";
  $("runSubtitle").textContent = "Conversione in corso";
  status("running", "In corso");
}

function finishRun(code) {
  running = false;
  submitting = false;
  stopRequested = false;
  pollFailures = 0;
  window.clearTimeout(pollTimer);
  setFormLocked(false);
  stopBtn.hidden = true;
  stopBtn.disabled = false;
  stopBtn.textContent = "Interrompi";
  setStartLabel();
  if (interrupted) {
    status("idle", "Interrotto");
    $("runSubtitle").textContent = "Elaborazione interrotta: puoi riprenderla.";
    showInfo("Elaborazione interrotta. Spunta «Riprendi un lavoro interrotto» per continuare.");
    errorBox.focus();
    return;
  }
  if (code === 0) {
    const isDryRun = dryRunRun || (planInfo && !sawStart);
    status("done", "Completato");
    $("runSubtitle").textContent = isDryRun ? "Analisi completata" : "Elaborazione completata";
    $("runDone").hidden = false;
    $("runDone").dataset.state = "ok";
    $("runDoneTitle").textContent = isDryRun ? "Analisi completata" : "Ottimizzazione completata";
    $("runDoneText").textContent = isDryRun
      ? `${planInfo ? planInfo.selected : 0} file analizzati${planInfo && planInfo.bytes ? ` · ${humanBytes(planInfo.bytes)}` : ""} · nessun file scritto`
      : `${$("statConverted").textContent} convertiti · ${$("statCopied").textContent} copiati · nessun errore`;
    $("runDone").focus();
    return;
  }
  if (code === 2 && !sawStart && !sawSummary && !planInfo) {
    status("error", "Errore");
    $("runSubtitle").textContent = "Avvio non riuscito";
    $("runDone").hidden = true;
    if (errorBox.hidden) {
      showError("L’ottimizzatore non è partito (codice 2 senza elaborazione): controlla i parametri e riprova.");
    }
    errorBox.focus();
    return;
  }
  if (code === 2) {
    status("done", "Con avvisi");
    $("runSubtitle").textContent = "Completato: alcuni file non sono stati elaborati.";
    $("runDone").hidden = false;
    $("runDone").dataset.state = "warn";
    $("runDoneTitle").textContent = "Elaborazione completata con avvisi";
    $("runDoneText").textContent =
      "Alcuni file non sono stati elaborati: gli originali sono stati conservati.";
    $("runDone").focus();
    return;
  }
  status("error", "Errore");
  $("runDone").hidden = true;
  $("runSubtitle").textContent = "Elaborazione non completata";
  if (errorBox.hidden) showError(`L’ottimizzatore è terminato con codice ${code}.`);
  errorBox.focus();
}
function handleEvent(event) {
  switch (event.event) {
    case "plan": {
      const selected = Number(event.selected) || 0;
      planInfo = { selected, total: Number(event.total) || 0, bytes: Number(event.bytes_total) || 0 };
      $("runSubtitle").textContent = `Analisi completata: ${selected} file da elaborare`;
      if (!running) $("fraction").textContent = `0 / ${selected} file`;
      break;
    }
    case "start": {
      sawStart = true;
      const total = Number(event.total) || 0;
      $("fraction").textContent = `0 / ${total} file`;
      $("runSubtitle").textContent = "Avvio dell’elaborazione";
      break;
    }
    case "progress":
      updateProgress(event);
      break;
    case "file":
      if (event.source) {
        $("currentFile").hidden = false;
        $("currentFile").textContent = event.source;
        $("currentFile").title = event.source;
      }
      fileLog(event);
      break;
    case "tools": {
      const warnings = [];
      if (event.photo_ready === false) {
        warnings.push("Conversione foto non disponibile: le foto vengono copiate invariate.");
      }
      if (event.video_ready === false) {
        warnings.push("Conversione video non disponibile: i video vengono copiati invariati.");
      }
      if (Array.isArray(event.warnings)) {
        for (const warning of event.warnings) warnings.push(String(warning));
      }
      if (warnings.length) {
        const box = $("toolsWarning");
        box.textContent = warnings.join(" · ");
        box.hidden = false;
      }
      break;
    }
    case "omitted": {
      const count = Number(event.count) || 0;
      if (count > 0) lineLog(`${count} eventi precedenti omessi per limite di memoria.`);
      break;
    }
    case "reset":
      resetRunView();
      break;
    case "log": {
      const message = String(event.message || "").trim();
      if (!message) break;
      if (message.startsWith("Report CSV:")) reportPath = message.replace("Report CSV:", "").trim();
      if (/^Traceback/.test(message) || message.startsWith("File ")) {
        if (!tracebackShown) {
          tracebackShown = true;
          lineLog("Errore interno dell’ottimizzatore: dettagli nel terminale della GUI.", true);
        }
        break;
      }
      if (/^(ATTENZIONE|ERRORE|Report CSV|Interrotto)/.test(message)) {
        lineLog(message, /^ERRORE/.test(message));
      }
      break;
    }
    case "summary": {
      sawSummary = true;
      if (event.dry_run) {
        dryRunRun = true;
        planInfo = {
          selected: Number(event.selected ?? event.total) || 0,
          total: Number(event.total) || 0,
          bytes: Number(event.bytes_total) || 0,
        };
      }
      $("summary").hidden = false;
      $("sumSource").textContent = humanBytes(event.src_done);
      $("sumDest").textContent = humanBytes(event.dst_done);
      const saved = Number(event.saved) || 0;
      const percent = Number(event.percent) || 0;
      $("sumSaved").textContent = saved > 0
        ? `${humanBytes(saved)} (${percent.toFixed(1).replace(".", ",")}%)`
        : "Nessun risparmio";
      const parts = [
        `${event.converted} convertiti`,
        `${event.copied} copiati`,
        `${event.failed} falliti`,
        humanDuration(event.elapsed),
      ];
      $("sumFoot").textContent = `${parts.join(" · ")}${reportPath ? ` · report: ${reportPath}` : ""}`;
      break;
    }
    case "error": {
      if (event.interrupted) {
        interrupted = true;
        break;
      }
      status("error", "Errore");
      $("runSubtitle").textContent = "Elaborazione non completata";
      showError(String(event.message || "Errore sconosciuto"));
      break;
    }
    case "finished":
      lastCode = Number(event.code);
      break;
    case "exit":
      exited = true;
      lastCode = Number.isFinite(lastCode) ? lastCode : Number(event.code) || 0;
      break;
    default:
      break;
  }
}

async function poll() {
  if (!running) return;
  try {
    const data = await api(`/api/status?since=${since}`);
    pollFailures = 0;
    since = data.next;
    for (const event of data.events) handleEvent(event);
    running = Boolean(data.running);
    if (running) {
      pollTimer = window.setTimeout(poll, 420);
    } else {
      finishRun(lastCode ?? 0);
    }
  } catch (error) {
    pollFailures += 1;
    if (pollFailures >= 20) {
      running = false;
      submitting = false;
      setFormLocked(false);
      stopBtn.hidden = true;
      status("error", "Errore");
      showError(`Impossibile leggere lo stato dopo vari tentativi: ${error.message}. L’elaborazione potrebbe continuare: ricarica la pagina per riprovare.`);
      errorBox.focus();
      return;
    }
    const delay = Math.min(8000, 500 * 2 ** Math.min(pollFailures - 1, 4));
    status("running", "Riconnessione…");
    $("runSubtitle").textContent =
      `Connessione alla GUI persa: nuovo tentativo tra ${Math.round(delay / 1000)}s.`;
    pollTimer = window.setTimeout(poll, delay);
  }
}
function payload() {
  return {
    input: input.value,
    output: output.value,
    profile: form.querySelector('input[name="profile"]:checked')?.value || selectedProfile,
    photo_quality: Number(photoQuality.value),
    crf: Number(videoCrf.value),
    keep_metadata: keepMetadata.checked,
    preset: Number($("preset").value),
    jxl_effort: Number($("jxlEffort").value),
    jobs: Number($("jobs").value),
    video_jobs: Number($("videoJobs").value),
    audio_mode: audioMode.value,
    opus_bitrate: opusBitrate.value,
    verify: $("verify").checked,
    overwrite: $("overwrite").checked,
    resume: $("resume").checked,
    dry_run: dryRun.checked,
  };
}

async function startRun(event) {
  event.preventDefault();
  if (running || formLocked || submitting) return;
  if (!input.value.trim() || !output.value.trim()) {
    showError("Indica la cartella di origine e quella di destinazione.");
    input.focus();
    return;
  }
  if (input.value === output.value) {
    showError("Origine e destinazione devono essere cartelle diverse.");
    output.focus();
    return;
  }
  if ($("overwrite").checked && !dryRun.checked) {
    const confirmed = window.confirm(
      "Sovrascrivere i file già presenti in destinazione?\n\n" +
      `Origine: ${input.value}\nDestinazione: ${output.value}\n\n` +
      "I file in conflitto nella destinazione verranno sostituiti.",
    );
    if (!confirmed) return;
  }
  // Synchronous lock: a second submit cannot slip in during the await.
  submitting = true;
  startBtn.disabled = true;
  resetRunView();
  interrupted = false;
  lastCode = null;
  dryRunRun = dryRun.checked;
  stopRequested = false;
  pollFailures = 0;
  try {
    await api("/api/start", { method: "POST", body: JSON.stringify(payload()) });
    running = true;
    submitting = false;
    since = 0;
    setFormLocked(true);
    stopBtn.hidden = false;
    stopBtn.disabled = false;
    stopBtn.textContent = "Interrompi";
    setStartLabel();
    status("running", "In corso");
    $("runSubtitle").textContent = "Avvio dell’elaborazione";
    stopBtn.focus();
    pollTimer = window.setTimeout(poll, 300);
  } catch (error) {
    submitting = false;
    setFormLocked(false);
    status("error", "Errore");
    showError(error.message);
    errorBox.focus();
  }
}
async function stopRun() {
  const force = stopRequested;
  stopBtn.disabled = true;
  stopBtn.textContent = force ? "Interruzione forzata…" : "Interruzione…";
  try {
    await api("/api/stop", { method: "POST", body: JSON.stringify({ force }) });
    if (!force) {
      stopRequested = true;
      stopBtn.disabled = false;
      stopBtn.textContent = "Forza interruzione";
      $("runSubtitle").textContent =
        "Interruzione in corso: se non si ferma, premi «Forza interruzione».";
    }
  } catch (error) {
    showError(error.message);
    stopBtn.disabled = false;
    stopBtn.textContent = force ? "Forza interruzione" : "Interrompi";
  }
}
async function init() {
  if (!token) {
    status("error", "Token mancante");
    showError("Apri l’interfaccia dal link stampato nel terminale.");
    startBtn.disabled = true;
    return;
  }
  try {
    const config = await api("/api/config");
    profiles = config.profiles || FALLBACK_PROFILES;
    presetTags();
    if (config.defaults) {
      $("preset").value = String(config.defaults.preset ?? 6);
      $("jxlEffort").value = String(config.defaults.jxl_effort ?? 7);
      $("jobs").value = String(config.defaults.jobs ?? 4);
      if (config.recommended) {
        $("jobsHint").textContent =
          `Consigliato: ${config.recommended.jobs} su ${config.cpu_count} core`;
      }
      $("videoJobs").value = String(config.defaults.video_jobs ?? 1);
      audioMode.value = config.defaults.audio_mode || "copy";
      opusBitrate.value = config.defaults.opus_bitrate || "160k";
    }
  } catch (error) {
    showError(`Configurazione non disponibile: ${error.message}`);
  }
  applyProfile("balanced");
  syncVideo();
  syncAudio();
  setStartLabel();
  const brand = document.querySelector(".brand");
  if (brand) brand.href = "/";

  try {
    const data = await api("/api/status?since=0");
    since = data.next;
    for (const event of data.events) handleEvent(event);
    running = Boolean(data.running);
    if (exited && !running) {
      finishRun(lastCode ?? 0);
    } else if (running) {
      setFormLocked(true);
      stopBtn.hidden = false;
      status("running", "In corso");
      $("runSubtitle").textContent = "Conversione in corso";
      pollTimer = window.setTimeout(poll, 420);
    }
  } catch (_error) {
    // A fresh server has no run yet; this is not a user-facing failure.
  }
}

form.addEventListener("submit", startRun);
stopBtn.addEventListener("click", stopRun);
photoQuality.addEventListener("input", () => { syncPhoto(); syncPresetState(); });
videoCrf.addEventListener("input", () => { syncVideo(); syncPresetState(); });
keepMetadata.addEventListener("change", syncPresetState);
audioMode.addEventListener("change", () => { syncAudio(); syncVideo(); });
dryRun.addEventListener("change", setStartLabel);
form.querySelectorAll('input[name="profile"]').forEach((radio) => {
  radio.addEventListener("change", () => applyProfile(radio.value));
});

init();
