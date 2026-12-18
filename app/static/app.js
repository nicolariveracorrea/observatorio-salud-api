"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
const TOKEN_KEY = "os_backend_token";
const state = {
  token: sessionStorage.getItem(TOKEN_KEY) || "",
  user: null,
  meta: null,
  stats: null,
  page: "resumen",
  docs: [],
  docQuery: "",
  evidence: [],
  evidenceTotal: 0,
  evidenceCounts: { pendiente: 0, aprobado: 0, rechazado: 0 },
  evidenceApprovals: { approved_total: 0, auto_approved: 0, manual_approved: 0 },
  evidenceStatus: "",
  evidenceTerritory: "",
  evidenceOrigin: "",
  evidenceOffset: 0,
  evidenceSelected: new Set(),
  evidenceStatusData: null,
  evidenceTimer: null,
  evidencePollInFlight: false,
  evidenceWasRunning: false,
  docEvidenceTimer: null,
  radarStatus: null,
  radarFindings: [],
  radarFilter: "",
  radarQuery: "",
  radarTimer: null,
  radarPollInFlight: false,
  modelTimer: null,
  modelRefreshTimer: null,
  modelRefreshInFlight: false,
  sourcesTimer: null,
  sourcesPollInFlight: false,
};
const PAGES = {
  resumen: { title: "Resumen", icon: "◧" },
  fuentes: { title: "Fuentes", icon: "◫" },
  datos: { title: "Datos", icon: "▤" },
  documentos: { title: "Documentos", icon: "▣" },
  evidencia: { title: "Evidencia", icon: "◇" },
  modelo: { title: "Modelo", icon: "◈" },
  radar: { title: "Radar", icon: "◉" },
  usuarios: { title: "Usuarios", icon: "◎", admin: true },
  auditoria: { title: "Auditoría", icon: "≡", admin: true },
};

function esc(value) {
  return String(value == null ? "" : value).replace(/[&<>"']/g, (c) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[c]));
}
function fmtNum(n) {
  if (n == null || Number.isNaN(Number(n))) return "—";
  return new Intl.NumberFormat("es-PE").format(Number(n));
}
function fmtDec(n, digits = 3) {
  if (n == null || Number.isNaN(Number(n))) return "—";
  return Number(n).toFixed(digits).replace(".", ",");
}
function fmtDate(value, withTime = false) {
  if (!value) return "—";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return String(value);
  return d.toLocaleDateString("es-PE", withTime
    ? { year: "numeric", month: "short", day: "2-digit", hour: "2-digit", minute: "2-digit" }
    : { year: "numeric", month: "short", day: "2-digit" });
}
function fmtBytes(n) {
  if (!n) return "0 KB";
  if (n < 1024 * 1024) return (n / 1024).toFixed(0) + " KB";
  return (n / 1024 / 1024).toFixed(1) + " MB";
}
function detailText(data) {
  if (!data) return "";
  if (typeof data === "string") return data;
  if (typeof data.detail === "string") return data.detail;
  if (data.detail && typeof data.detail === "object") {
    const base = data.detail.message || "No se pudo completar la operación.";
    const errs = Array.isArray(data.detail.errors) ? data.detail.errors.slice(0, 3).join(" · ") : "";
    return errs ? `${base} ${errs}` : base;
  }
  return data.message || "";
}
function toast(message, kind = "") {
  const el = $("#toast");
  el.textContent = message;
  el.className = "toast show" + (kind ? " " + kind : "");
  clearTimeout(toast._timer);
  toast._timer = setTimeout(() => { el.className = "toast" + (kind ? " " + kind : ""); }, 4200);
}
function roleLabel(role) {
  return { admin: "Administrador", analista: "Analista", lector: "Lector" }[role] || role || "—";
}
function findingStatusLabel(status) {
  return { nuevo: "Nuevo", guardado: "Guardado en Documentos", descartado: "Descartado" }[status] || status || "—";
}
function runStatusLabel(status) {
  return { running: "En curso", ok: "Completado", partial: "Parcial", error: "Error" }[status] || status || "—";
}
function sourceLabel(source) {
  return { pubmed: "PubMed", news: "Google News" }[source] || source || "Fuente";
}
function evidenceStatusLabel(status) {
  return { pendiente: "Pendiente", aprobado: "Aprobado", rechazado: "Rechazado" }[status] || status || "—";
}
function evidenceStatusClass(status) {
  return status === "aprobado" ? "ok" : status === "rechazado" ? "bad" : "warn";
}
function docEvidenceStatusLabel(status) {
  return {
    pendiente: "Evidencia pendiente",
    procesando: "Extrayendo evidencia",
    procesado: "Evidencia procesada",
    sin_registros: "Sin registros extraíbles",
    error: "Error de extracción",
  }[status] || "Sin procesar";
}
function docEvidenceStatusClass(status) {
  if (status === "procesado") return "ok";
  if (status === "error") return "bad";
  if (status === "sin_registros") return "info";
  return "warn";
}
function stopEvidencePolling() {
  if (state.evidenceTimer) {
    clearTimeout(state.evidenceTimer);
    state.evidenceTimer = null;
  }
  if (state.docEvidenceTimer) {
    clearTimeout(state.docEvidenceTimer);
    state.docEvidenceTimer = null;
  }
  state.evidencePollInFlight = false;
}
function evidenceDirectionLabel(direction) {
  return {
    aumenta: "Aumenta",
    disminuye: "Disminuye",
    sin_efecto: "Sin efecto",
    mixto: "Mixto",
    no_especificado: "No especificado",
  }[direction] || direction || "No especificado";
}
function evidenceEffectText(item) {
  if (item.effect_size == null) return "Sin tamaño de efecto reportado";
  const unit = item.effect_unit ? ` ${item.effect_unit}` : "";
  const ci = item.ci_low != null && item.ci_high != null
    ? ` (IC95 ${fmtDec(item.ci_low, 2)}–${fmtDec(item.ci_high, 2)})`
    : "";
  return `${fmtDec(item.effect_size, 2)}${unit}${ci}`;
}
function safeHref(value) {
  try {
    const url = new URL(String(value || ""));
    return /^https?:$/.test(url.protocol) ? url.href : "";
  } catch (_) {
    return "";
  }
}
function indLabel(key) {
  const item = state.meta?.indicators?.find((x) => x.key === key);
  return item ? item.label : key;
}
function initials(name) {
  return String(name || "?").trim().split(/\s+/).slice(0, 2).map((x) => x[0]).join("").toUpperCase();
}

async function api(path, options = {}) {
  const headers = { ...(options.headers || {}) };
  if (state.token) headers.Authorization = "Bearer " + state.token;
  let body = options.body;
  if (body && !(body instanceof FormData)) {
    headers["Content-Type"] = "application/json";
    body = JSON.stringify(body);
  }
  const response = await fetch("/api" + path, { method: options.method || "GET", headers, body });
  const type = response.headers.get("content-type") || "";
  const data = type.includes("application/json") ? await response.json() : await response.text();
  if (!response.ok) {
    if (response.status === 401) handleUnauthorized();
    const error = new Error(detailText(data) || `Error ${response.status}`);
    error.status = response.status;
    throw error;
  }
  return data;
}

async function apiBlob(path) {
  const response = await fetch("/api" + path, { headers: { Authorization: "Bearer " + state.token } });
  if (!response.ok) {
    if (response.status === 401) handleUnauthorized();
    let data = null;
    try { data = await response.json(); } catch (_) { /* no json */ }
    throw new Error(detailText(data) || "No se pudo descargar el archivo.");
  }
  return response.blob();
}

function handleUnauthorized() {
  sessionStorage.removeItem(TOKEN_KEY);
  state.token = "";
  state.user = null;
  showLogin("La sesión expiró. Vuelve a iniciar sesión.");
}

function showLogin(message = "") {
  $("#appView").hidden = true;
  $("#loginView").hidden = false;
  const error = $("#loginError");
  error.textContent = message;
  error.classList.toggle("show", Boolean(message));
  setTimeout(() => $("#loginEmail")?.focus(), 60);
}
function showApp() {
  $("#loginView").hidden = true;
  $("#appView").hidden = false;
  $("#sideName").textContent = state.user.name || state.user.email;
  $("#sideRole").textContent = roleLabel(state.user.role);
  $("#avatar").textContent = initials(state.user.name || state.user.email);
  $("#avatar").title = state.user.email;
  const publicLink = $("#publicLink");
  publicLink.href = state.stats?.public_dashboard_url || "https://nicolariveracorrea.github.io/observatorio-salud-pwa/";
  renderNav();
  navigate(state.page || "resumen");
}

function renderNav() {
  const nav = $("#nav");
  const entries = Object.entries(PAGES).filter(([, cfg]) => !cfg.admin || state.user.role === "admin");
  nav.innerHTML = entries.map(([key, cfg], i) => {
    const sep = key === "usuarios" ? `<div class="sep"></div>` : "";
    return `${sep}<a href="#${key}" data-page="${key}" class="${state.page === key ? "active" : ""}"><span class="ico">${cfg.icon}</span>${cfg.title}</a>`;
  }).join("");
  $$("#nav a").forEach((a) => a.addEventListener("click", (event) => {
    event.preventDefault();
    navigate(a.dataset.page);
  }));
}

async function navigate(page) {
  stopRadarPolling();
  stopModelPolling();
  stopEvidencePolling();
  stopSourcesPolling();
  if (!PAGES[page] || (PAGES[page].admin && state.user.role !== "admin")) page = "resumen";
  state.page = page;
  $("#pageTitle").textContent = PAGES[page].title;
  $$("#nav a").forEach((a) => a.classList.toggle("active", a.dataset.page === page));
  $("#sidebar").classList.remove("open");
  $("#page").innerHTML = `<div class="empty"><b>Cargando…</b>Preparando la información.</div>`;
  try {
    if (page === "resumen") await renderResumen();
    if (page === "fuentes") await renderFuentes();
    if (page === "datos") await renderDatos();
    if (page === "documentos") await renderDocumentos();
    if (page === "evidencia") await renderEvidencia();
    if (page === "modelo") await renderModelo();
    if (page === "radar") await renderRadar();
    if (page === "usuarios") await renderUsuarios();
    if (page === "auditoria") await renderAuditoria();
  } catch (error) {
    $("#page").innerHTML = `<div class="banner warn"><div class="b-ico">!</div><div><b>No se pudo cargar la página.</b>${esc(error.message)}</div></div>`;
  }
}

async function refreshStats() {
  try { state.stats = await api("/stats"); } catch (_) { /* la página ya muestra el error */ }
}

/* ------------------------------------------------------------------ login */
$("#loginForm").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = $("#loginBtn");
  const error = $("#loginError");
  error.className = "form-error";
  button.disabled = true;
  button.textContent = "Entrando…";
  try {
    const data = await api("/auth/login", {
      method: "POST",
      body: { email: $("#loginEmail").value.trim(), password: $("#loginPassword").value },
    });
    state.token = data.token;
    state.user = data.user;
    sessionStorage.setItem(TOKEN_KEY, data.token);
    await bootstrap();
  } catch (err) {
    error.textContent = err.message;
    error.classList.add("show");
  } finally {
    button.disabled = false;
    button.textContent = "Entrar";
  }
});

$("#logoutBtn").addEventListener("click", async () => {
  try { await api("/auth/logout", { method: "POST" }); } catch (_) { /* sesión ya cerrada */ }
  sessionStorage.removeItem(TOKEN_KEY);
  state.token = "";
  state.user = null;
  showLogin();
});
$("#pwdBtn").addEventListener("click", openPasswordModal);
$("#menuBtn").addEventListener("click", () => $("#sidebar").classList.toggle("open"));

async function bootstrap() {
  if (!state.token) return showLogin();
  try {
    state.user = await api("/auth/me");
    state.meta = await api("/meta");
    await refreshStats();
    const requested = new URLSearchParams(location.search).get("page")
      || (location.hash ? location.hash.replace(/^#/, "") : "");
    if (requested && PAGES[requested]
      && (!PAGES[requested].admin || state.user.role === "admin")) {
      state.page = requested;
    }
    showApp();
  } catch (err) {
    if (state.token) showLogin(err.message);
  }
}

/* ------------------------------------------------------------------ resumen */
async function renderResumen() {
  await refreshStats();
  const c = state.stats.counts;
  const model = state.stats.model;
  const cards = [
    ["Conjuntos de datos", c.datasets, c.published + " publicados", "var(--blue)"],
    ["Observaciones", c.observations, "filas validadas", "var(--green)"],
    ["Documentos", c.documents, fmtBytes(c.documents_bytes), "var(--purple)"],
    ["Usuarios activos", c.users, "con acceso al sistema", "var(--amber)"],
  ];
  $("#page").innerHTML = `
    <div class="page-head">
      <div><h2>Resumen del espacio de trabajo</h2>
      <p>Datos, documentos y trazabilidad en un solo lugar. El dashboard público es independiente: una carga aquí no lo modifica hasta que el equipo genere una nueva versión revisada.</p></div>
      <div class="actions">
        ${state.user.role !== "lector" ? `<a class="btn primary" href="#datos">Cargar datos</a>` : ""}
        <a class="btn" href="#modelo">Ver modelo</a>
      </div>
    </div>
    ${model.available ? "" : `<div class="banner warn"><div class="b-ico">!</div><div><b>Modelo sin resumen disponible.</b>${esc(model.message || "Sube el resumen de evaluación al servidor para mostrar sus métricas.")}</div></div>`}
    <section class="grid k4">
      ${cards.map(([label, value, note, color]) => `<div class="card kpi" style="--c:${color}"><small>${label}</small><b>${fmtNum(value)}</b><span>${esc(note)}</span></div>`).join("")}
    </section>
    <section class="grid side mt">
      <div class="card">
        <div class="card-head"><div><h3>Actividad reciente</h3><div class="sub">Últimas cargas registradas</div></div></div>
        <div class="card-body">
          <div class="mini-list">
            <div><span>Último conjunto de datos</span><b>${state.stats.last_dataset ? esc(state.stats.last_dataset.name) : "Sin cargas"}</b></div>
            <div><span>Último documento</span><b>${state.stats.last_document ? esc(state.stats.last_document.title) : "Sin documentos"}</b></div>
            <div><span>Evidencia pendiente / aprobada</span><b>${fmtNum(c.evidence_pending || 0)} / ${fmtNum(c.evidence_approved || 0)} (${fmtNum(c.evidence_approved_auto || 0)} auto / ${fmtNum(c.evidence_approved_manual || 0)} manual)</b></div>
            <div><span>Errores de validación acumulados</span><b>${fmtNum(c.errors)}</b></div>
          </div>
          <p class="note mt">Los documentos y las bases se guardan en el servidor con control de acceso. Las cargas no modifican el dashboard ni disparan un reentrenamiento. La extracción de evidencia crea registros pendientes; si <code>OBS_EVIDENCE_AUTO_APPROVE=1</code>, una regla determinista puede aprobar solo los que cumplen confianza mínima, departamento, año 2014–2025, campos completos y dirección válida, y el resto queda pendiente. Solo la evidencia aprobada puede usarse, y solo si <code>OBS_MODEL_EVIDENCE</code> está activo y hay cobertura suficiente (≥20 registros y ≥10 territorios).</p>
        </div>
      </div>
      <div class="card">
        <div class="card-head"><h3>Estado del modelo</h3><span class="badge ${model.available ? "ok" : "warn"}">${model.available ? "Disponible" : "Pendiente"}</span></div>
        <div class="card-body">
          <p class="note">${model.available ? "Resumen de evaluación cargado en el servidor. Consulta las métricas y la versión en la sección Modelo." : esc(model.message || "Aún no hay resumen del modelo.")}</p>
          <a class="btn ghost mt" href="#modelo">Abrir ficha del modelo</a>
          <div class="note mt"><b>Recordatorio:</b> el modelo no se reentrena con cada carga. La corrida programada usa el panel completo y evalúa el candidato con guardrails; si no degrada la persistencia y mejora el AUC ambiental, actualiza la ficha activa del backend y la PWA. El dashboard estático y el índice no se regeneran solos.</div>
        </div>
      </div>
    </section>`;
}

/* ------------------------------------------------------------------ datos */
async function renderDatos() {
  const canUpload = state.user.role !== "lector";
  const isAdmin = state.user.role === "admin";
  $("#page").innerHTML = `
    <div class="page-head"><div><h2>Datos territoriales</h2>
      <p>Sube bases en formato largo o ancho. El servidor valida departamento, año, mes, indicador y rangos antes de guardar.</p></div></div>
    ${canUpload ? `<section class="card mb">
      <div class="card-head"><div><h3>Cargar un conjunto de datos</h3><div class="sub">CSV o XLSX · hasta 10 MB · 25 departamentos · 2014–2035</div></div></div>
      <div class="card-body">
        <form id="datasetForm" class="form-grid">
          <label>Nombre del conjunto<input name="name" placeholder="Ej. Mortalidad 2026 · actualización MINSA"></label>
          <label>Año (opcional)<input name="year" type="number" min="2014" max="2035" placeholder="Se detecta del archivo"></label>
          <label>Fuente<input name="source" placeholder="MINSA, INEI, OEFA…"></label>
          <label>Descripción<input name="description" placeholder="Qué contiene y para qué sirve"></label>
          <div class="full">
            <div class="drop" id="dsDrop"><b>Arrastra el archivo o haz clic para elegirlo</b><small>CSV o XLSX. También puedes usar la plantilla del dashboard.</small><input id="dsFile" name="file" type="file" accept=".csv,.xlsx" required hidden></div>
            <div class="file-name" id="dsFileName"></div>
          </div>
          <div class="full actions"><button class="btn primary" id="dsSubmit" type="submit">Validar y cargar</button><span class="note">La carga queda en estado <b>validado</b>; un administrador decide después si la marca como publicada para el equipo.</span></div>
        </form>
      </div>
    </section>` : `<div class="banner"><div class="b-ico">i</div><div>Tu rol es de lectura: puedes consultar y descargar, pero no cargar datos.</div></div>`}
    <section class="card">
      <div class="card-head"><div><h3>Conjuntos cargados</h3><div class="sub" id="dsCount">—</div></div><button class="btn ghost small" id="dsRefresh" type="button">Actualizar</button></div>
      <div class="table-wrap"><table><thead><tr><th>Nombre</th><th>Año</th><th>Estado</th><th class="num">Filas</th><th class="num">Errores</th><th>Subido por</th><th>Fecha</th><th></th></tr></thead><tbody id="dsBody"><tr><td colspan="8" class="empty">Cargando…</td></tr></tbody></table></div>
    </section>`;
  if (canUpload) bindDatasetForm();
  $("#dsRefresh").onclick = loadDatasets;
  await loadDatasets(isAdmin);
}

function bindDatasetForm() {
  const form = $("#datasetForm");
  const drop = $("#dsDrop"), input = $("#dsFile"), name = $("#dsFileName");
  drop.onclick = () => input.click();
  drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("drag"); };
  drop.ondragleave = () => drop.classList.remove("drag");
  drop.ondrop = (e) => {
    e.preventDefault(); drop.classList.remove("drag");
    if (e.dataTransfer.files[0]) {
      const dt = new DataTransfer(); dt.items.add(e.dataTransfer.files[0]); input.files = dt.files;
      name.textContent = e.dataTransfer.files[0].name;
    }
  };
  input.onchange = () => { name.textContent = input.files[0]?.name || ""; };
  form.onsubmit = async (event) => {
    event.preventDefault();
    const button = $("#dsSubmit");
    button.disabled = true; button.textContent = "Validando…";
    try {
      const data = await api("/datasets", { method: "POST", body: new FormData(form) });
      toast(`Carga validada: ${fmtNum(data.valid_rows)} filas, ${fmtNum(data.errors.length)} errores.`, "ok");
      form.reset(); name.textContent = "";
      await loadDatasets(state.user.role === "admin");
      await refreshStats();
    } catch (err) { toast(err.message, "bad"); }
    finally { button.disabled = false; button.textContent = "Validar y cargar"; }
  };
}

async function loadDatasets(isAdmin = false) {
  const body = $("#dsBody");
  try {
    const data = await api("/datasets");
    $("#dsCount").textContent = `${data.count} conjunto(s) · ${fmtNum(data.items.reduce((a, x) => a + (x.row_count || 0), 0))} filas`;
    if (!data.items.length) {
      body.innerHTML = `<tr><td colspan="8" class="empty"><b>Todavía no hay datos cargados.</b>Sube el primer archivo para empezar.</td></tr>`;
      return;
    }
    body.innerHTML = data.items.map((d) => `<tr>
      <td><b>${esc(d.name)}</b><div class="note">${esc(d.description || d.source || "")}</div></td>
      <td>${d.year || "—"}</td>
      <td><span class="badge ${d.status === "publicado" ? "ok" : d.status === "vacio" ? "bad" : "info"}">${esc(d.status)}</span></td>
      <td class="num">${fmtNum(d.row_count)}</td>
      <td class="num">${fmtNum(d.error_count)}</td>
      <td>${esc(d.uploader_name || "—")}</td>
      <td class="nowrap">${fmtDate(d.created_at)}</td>
      <td><div class="actions">
        <button class="btn small" data-view-ds="${esc(d.id)}">Ver</button>
        ${isAdmin && d.status !== "publicado" ? `<button class="btn small" data-pub-ds="${esc(d.id)}">Publicar</button>` : ""}
        ${isAdmin ? `<button class="btn small danger" data-del-ds="${esc(d.id)}">Eliminar</button>` : ""}
      </div></td></tr>`).join("");
    $$("[data-view-ds]", body).forEach((b) => b.onclick = () => openDataset(b.dataset.viewDs));
    $$("[data-pub-ds]", body).forEach((b) => b.onclick = () => publishDataset(b.dataset.pubDs));
    $$("[data-del-ds]", body).forEach((b) => b.onclick = () => deleteDataset(b.dataset.delDs));
  } catch (err) {
    body.innerHTML = `<tr><td colspan="8" class="empty">${esc(err.message)}</td></tr>`;
  }
}

async function openDataset(id) {
  openModal("Detalle del conjunto", `<div class="empty">Cargando…</div>`);
  try {
    const data = await api("/datasets/" + id);
    const d = data.dataset;
    const rows = data.observations.map((o) => `<tr><td>${esc(o.department)}</td><td>${o.year}</td><td>${o.month}</td><td>${esc(indLabel(o.indicator))}</td><td class="num">${o.value}</td><td>${esc(o.source || "")}</td></tr>`).join("");
    const errors = data.errors.length ? `<div class="banner warn mt"><div class="b-ico">!</div><div><b>Errores de validación</b>${data.errors.map((e) => esc(e.message)).join("<br>")}</div></div>` : "";
    setModalBody(`
      <div class="mini-list">
        <div><span>Nombre</span><b>${esc(d.name)}</b></div>
        <div><span>Estado</span><b>${esc(d.status)}</b></div>
        <div><span>Filas válidas</span><b>${fmtNum(d.row_count)}</b></div>
        <div><span>Errores</span><b>${fmtNum(d.error_count)}</b></div>
        <div><span>Fuente</span><b>${esc(d.source || "—")}</b></div>
        <div><span>Subido por</span><b>${esc(d.uploader_name || "—")}</b></div>
      </div>
      ${errors}
      <h3 class="mt" style="font-size:13px;margin-bottom:8px">Primeras observaciones (${fmtNum(data.observations_total)} en total)</h3>
      <div class="table-wrap"><table><thead><tr><th>Departamento</th><th>Año</th><th>Mes</th><th>Indicador</th><th class="num">Valor</th><th>Fuente</th></tr></thead><tbody>${rows || `<tr><td colspan="6" class="empty">Sin observaciones.</td></tr>`}</tbody></table></div>
      <p class="note mt">La marca de publicación es solo para el equipo: no cambia el dashboard público ni reentrena el modelo.</p>`);
  } catch (err) { setModalBody(`<div class="banner warn">${esc(err.message)}</div>`); }
}

async function publishDataset(id) {
  if (!confirm("¿Publicar este conjunto? Quedará marcado como publicado para el equipo.")) return;
  try { await api(`/datasets/${id}/publish`, { method: "POST" }); toast("Conjunto publicado.", "ok"); await loadDatasets(true); }
  catch (err) { toast(err.message, "bad"); }
}
async function deleteDataset(id) {
  if (!confirm("¿Eliminar este conjunto y todas sus observaciones? Esta acción no se puede deshacer.")) return;
  try { await api("/datasets/" + id, { method: "DELETE" }); toast("Conjunto eliminado.", "ok"); await loadDatasets(true); await refreshStats(); }
  catch (err) { toast(err.message, "bad"); }
}

/* --------------------------------------------------------------- documentos */
async function renderDocumentos() {
  const canUpload = state.user.role !== "lector";
  const isAdmin = state.user.role === "admin";
  const options = (state.meta.territories || []).map((t) => `<option value="${esc(t.name)}">${esc(t.name)}</option>`).join("");
  $("#page").innerHTML = `
    <div class="page-head"><div><h2>Biblioteca de evidencia</h2>
      <p>Papers, informes y notas de vigilancia compartidos por el equipo. La extracción de evidencia es automática; una persona debe revisarla antes de usarla.</p></div>
      ${canUpload ? `<div class="actions"><button class="btn" id="docExtractAll" type="button">Extraer evidencia de todos</button><a class="btn ghost" href="#evidencia">Revisar evidencia</a></div>` : ""}</div>
    <div class="banner"><div class="b-ico">i</div><div><b>Revisión humana obligatoria.</b>La extracción es automática y requiere revisión; solo la evidencia aprobada puede usarse. No entrena automáticamente.</div></div>
    ${canUpload ? `<section class="card mb">
      <div class="card-head"><div><h3>Subir documentos</h3><div class="sub">PDF, DOCX, TXT, MD, CSV o imágenes · hasta 25 MB por archivo</div></div></div>
      <div class="card-body"><form id="docForm" class="form-grid">
        <label>Título<input name="title" placeholder="Ej. Vigilancia de IRA en Loreto, 2025"></label>
        <label>Autores<input name="authors" placeholder="Autor o institución"></label>
        <label>Año<input name="year" type="number" min="1900" max="2035" value="${new Date().getFullYear()}"></label>
        <label>Territorio<select name="territory">${options}</select></label>
        <label>Tema<input name="topic" placeholder="Vigilancia epidemiológica, calidad del aire…"></label>
        <label>Nota<input name="notes" placeholder="Hallazgo principal o uso previsto"></label>
        <div class="full"><div class="drop" id="docDrop"><b>Arrastra el documento o haz clic para elegirlo</b><small>Se guarda en el servidor y queda disponible para todo el equipo con acceso.</small><input id="docFile" name="file" type="file" required hidden></div><div class="file-name" id="docFileName"></div></div>
        <div class="full actions"><button class="btn primary" id="docSubmit" type="submit">Subir documento</button><span class="note">Subir un paper no entrena el modelo. La extracción crea registros pendientes de revisión.</span></div>
      </form></div></section>` : `<div class="banner"><div class="b-ico">i</div><div>Tu rol es de lectura: puedes consultar y descargar documentos, pero no subirlos ni ejecutar extracciones.</div></div>`}
    <section class="card">
      <div class="card-head"><div><h3>Documentos disponibles</h3><div class="sub" id="docCount">—</div></div><input class="search" id="docSearch" placeholder="Buscar por título, autor, tema…" value="${esc(state.docQuery)}"></div>
      <div class="card-body">
        <div class="ev-inline-status" id="docEvStatus">Consultando estado de extracción…</div>
        <div class="doc-grid" id="docGrid"><div class="empty">Cargando…</div></div>
      </div>
    </section>`;
  if (canUpload) {
    bindDocForm();
    $("#docExtractAll").onclick = (event) => extractAllEvidence(event.currentTarget, "documentos");
  }
  $("#docSearch").oninput = (event) => {
    state.docQuery = event.target.value;
    clearTimeout(window._docTimer);
    window._docTimer = setTimeout(() => loadDocs(isAdmin, canUpload), 280);
  };
  await Promise.all([loadDocs(isAdmin, canUpload), loadDocEvidenceStatus()]);
}

function bindDocForm() {
  const form = $("#docForm"), drop = $("#docDrop"), input = $("#docFile"), name = $("#docFileName");
  drop.onclick = () => input.click();
  drop.ondragover = (e) => { e.preventDefault(); drop.classList.add("drag"); };
  drop.ondragleave = () => drop.classList.remove("drag");
  drop.ondrop = (e) => {
    e.preventDefault(); drop.classList.remove("drag");
    if (e.dataTransfer.files[0]) {
      const dt = new DataTransfer(); dt.items.add(e.dataTransfer.files[0]); input.files = dt.files;
      name.textContent = e.dataTransfer.files[0].name;
    }
  };
  input.onchange = () => { name.textContent = input.files[0]?.name || ""; };
  form.onsubmit = async (event) => {
    event.preventDefault();
    const button = $("#docSubmit");
    button.disabled = true; button.textContent = "Subiendo…";
    try {
      const created = await api("/documents", { method: "POST", body: new FormData(form) });
      toast(created.evidence_status === "pendiente"
        ? "Documento guardado y en cola de extracción automática. Las reglas de auto-aprobación solo aplican a registros que cumplen todo; el resto queda pendiente y revisable."
        : "Documento guardado.", "ok");
      form.reset(); name.textContent = ""; state.docQuery = ""; $("#docSearch").value = "";
      await loadDocs(state.user.role === "admin", true);
      await refreshStats();
      await loadDocEvidenceStatus();
    } catch (err) { toast(err.message, "bad"); }
    finally { button.disabled = false; button.textContent = "Subir documento"; }
  };
}

async function loadDocs(isAdmin, canUpload) {
  const grid = $("#docGrid");
  try {
    const q = encodeURIComponent(state.docQuery.trim());
    const data = await api("/documents?search=" + q);
    state.docs = data.items;
    $("#docCount").textContent = `${data.count} documento(s) en el servidor`;
    if (!data.items.length) {
      grid.innerHTML = `<div class="empty" style="grid-column:1/-1"><b>No hay documentos que mostrar.</b>${state.docQuery ? "Prueba con otra búsqueda." : "Sube el primer paper o informe de vigilancia."}</div>`;
      return;
    }
    grid.innerHTML = data.items.map((d) => {
      const ext = (d.filename.split(".").pop() || "DOC").toUpperCase().slice(0, 4);
      const cls = ext === "PDF" ? "pdf" : ["DOC", "DOCX"].includes(ext) ? "doc" : ["TXT", "MD", "CSV"].includes(ext) ? "txt" : "";
      const meta = [d.year, d.territory, d.topic].filter(Boolean).map(esc).join(" · ");
      const evStatus = d.evidence_status || (d.evidence_records ? "procesado" : "pendiente");
      const busy = evStatus === "procesando";
      return `<article class="doc-card">
        <div class="doc-top"><div class="doc-ic ${cls}">${esc(ext)}</div><div><div class="doc-title">${esc(d.title)}</div><div class="doc-meta">${meta || "Sin clasificar"} · ${fmtBytes(d.size)}</div></div></div>
        <div class="doc-ev-row">
          <span class="badge ${docEvidenceStatusClass(evStatus)}">${esc(docEvidenceStatusLabel(evStatus))}</span>
          ${d.evidence_records ? `<span class="note">${fmtNum(d.evidence_records)} registro(s)</span>` : ""}
        </div>
        ${d.evidence_error ? `<div class="doc-ev-error"><b>Error:</b> ${esc(d.evidence_error)}</div>` : ""}
        ${d.authors ? `<div class="doc-note">${esc(d.authors)}</div>` : ""}
        ${d.notes ? `<div class="doc-note">${esc(d.notes)}</div>` : ""}
        <div class="doc-actions">
          <button class="btn small" data-doc-dl="${esc(d.id)}" data-doc-name="${esc(d.filename)}">Descargar</button>
          ${canUpload ? `<button class="btn small" data-doc-extract="${esc(d.id)}" type="button" ${busy ? "disabled" : ""}>${busy ? "Extrayendo…" : "Extraer evidencia"}</button>` : ""}
          ${isAdmin ? `<button class="btn small danger" data-doc-del="${esc(d.id)}">Eliminar</button>` : ""}
        </div></article>`;
    }).join("");
    $$("[data-doc-dl]", grid).forEach((b) => b.onclick = () => downloadDoc(b.dataset.docDl, b.dataset.docName));
    $$("[data-doc-extract]", grid).forEach((b) => b.onclick = () => extractEvidenceFromDoc(b.dataset.docExtract, b));
    $$("[data-doc-del]", grid).forEach((b) => b.onclick = () => deleteDoc(b.dataset.docDel));
  } catch (err) {
    grid.innerHTML = `<div class="empty" style="grid-column:1/-1">${esc(err.message)}</div>`;
  }
}

async function downloadDoc(id, filename) {
  try {
    const blob = await apiBlob(`/documents/${id}/download`);
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url; a.download = filename || "documento"; a.click();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
  } catch (err) { toast(err.message, "bad"); }
}
async function deleteDoc(id) {
  if (!confirm("¿Eliminar este documento del servidor? También se borrará el archivo almacenado.")) return;
  try {
    await api("/documents/" + id, { method: "DELETE" });
    toast("Documento eliminado.", "ok");
    await loadDocs(state.user.role === "admin", state.user.role !== "lector");
    await refreshStats();
  } catch (err) { toast(err.message, "bad"); }
}

async function extractEvidenceFromDoc(id, button) {
  const original = button.textContent;
  button.disabled = true;
  button.textContent = "Extrayendo…";
  try {
    const result = await api(`/documents/${id}/extract-evidence`, { method: "POST" });
    if (result.created) {
      const warning = result.warnings && result.warnings.length ? ` ${result.warnings.join(" ")}` : "";
      const autoText = result.auto_approved
        ? `${result.created} registro(s): ${result.auto_approved} auto-aprobado(s) por regla y ${result.auto_approve_pending || 0} pendiente(s).`
        : `${result.created} registro(s) pendiente(s).`;
      toast(`${autoText} Revísalos en Evidencia.${warning}`, "ok");
      // La respuesta incluye el detalle de auto-aprobación cuando el backend lo tiene activo.
    } else {
      toast(result.message || "El documento no tiene evidencia estructurada extraíble.", "bad");
    }
    await refreshStats();
    if (state.page === "documentos") await loadDocEvidenceStatus({ refreshDocs: true });
    if (state.page === "evidencia") await loadEvidence({ reset: true });
  } catch (err) {
    toast(err.message, "bad");
    if (state.page === "documentos") await loadDocs(state.user.role === "admin", state.user.role !== "lector").catch(() => {});
  } finally {
    button.disabled = false;
    button.textContent = original;
  }
}

/* ------------------------------------------- extracción automática en lote */
function evidenceDocCountsText(data) {
  const docs = (data && data.documents) || {};
  const records = (data && data.records) || {};
  const approvals = (data && data.approvals) || {};
  const auto = data && data.auto_approve;
  const autoLabel = auto
    ? (auto.enabled ? ` · auto-aprobación activa (confianza ≥ ${fmtNum(auto.min_confidence)})` : " · auto-aprobación desactivada")
    : "";
  return `Documentos: ${fmtNum(docs.total || 0)} · ${fmtNum(docs.processed || 0)} procesados · ${fmtNum(docs.pending || 0)} pendientes · ${fmtNum(docs.empty || 0)} sin registros · ${fmtNum(docs.error || 0)} con error · Registros: ${fmtNum(records.pendiente || 0)} pendientes / ${fmtNum(records.aprobado || 0)} aprobados (${fmtNum(approvals.auto_approved || 0)} auto / ${fmtNum(approvals.manual_approved || 0)} manual)${autoLabel}`;
}

function scheduleEvidencePolling(delay = 3000) {
  if (state.page !== "evidencia" || state.evidenceTimer) return;
  state.evidenceTimer = setTimeout(async () => {
    state.evidenceTimer = null;
    if (state.page !== "evidencia") return;
    await loadEvidenceStatus();
  }, delay);
}

async function loadEvidenceStatus({ silent = false } = {}) {
  const box = $("#evBatchBody");
  if (state.page === "evidencia" && box && !silent) {
    box.innerHTML = `<div class="empty">Consultando estado…</div>`;
  }
  try {
    const data = await api("/evidence/status");
    state.evidenceStatusData = data;
    if (state.page === "evidencia") renderEvidenceStatus(data);
    const wasRunning = state.evidenceWasRunning;
    const isRunning = Boolean(data.running || (data.documents && data.documents.processing > 0));
    state.evidenceWasRunning = isRunning;
    if (isRunning) scheduleEvidencePolling();
    else if (wasRunning && state.page === "evidencia") {
      await loadEvidence({ reset: true });
      await refreshStats();
    }
  } catch (err) {
    if (!silent && state.page === "evidencia" && box) {
      box.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
    }
  }
}

function renderEvidenceStatus(data) {
  const badge = $("#evBatchBadge");
  const sub = $("#evBatchSub");
  const body = $("#evBatchBody");
  if (!badge || !sub || !body) return;
  const docs = data.documents || {};
  const records = data.records || {};
  const approvals = data.approvals || {};
  const auto = data.auto_approve || {};
  const model = data.model || {};
  const run = data.run || null;
  const running = Boolean(data.running || docs.processing > 0);
  const errorBadge = docs.error > 0 ? ["Con errores", "bad"] : [];
  const [label, kind] = running
    ? ["Procesando…", "warn"]
    : (docs.queued_for_extraction > 0 ? ["Pendientes", "warn"] : errorBadge.length ? errorBadge : ["Al día", "ok"]);
  badge.textContent = label;
  badge.className = `badge ${kind}`;
  sub.textContent = evidenceDocCountsText(data);
  const runText = run
    ? `${run.status === "running" ? "En curso" : run.status === "ok" ? "Completada" : "Con error"} · origen ${run.trigger === "auto" ? "automático" : run.trigger === "upload" ? "subida" : run.trigger === "bot" ? "bot" : "manual"} · ${fmtDate(run.started_at, true)} · ${fmtNum(run.processed)}/${fmtNum(run.documents_total)} documentos · ${fmtNum(run.records_created)} registro(s) · ${fmtNum(run.errors_count)} error(es) · ${fmtNum(run.skipped)} omitido(s)${run.message ? ` · ${run.message}` : ""}`
    : "Todavía no hay ejecuciones de extracción registradas.";
  const modelText = model.enabled
    ? `Modelo: ${model.meets_thresholds ? "umbrales alcanzados" : "umbral no alcanzado"} · ${fmtNum(model.approved_records)}/${fmtNum(model.required_records)} registros aprobados (${fmtNum(model.auto_approved_records || 0)} auto / ${fmtNum(model.manual_approved_records || 0)} manual; faltan ${fmtNum(model.records_remaining)}) · ${fmtNum(model.territories)}/${fmtNum(model.required_territories)} territorios con evidencia utilizable (faltan ${fmtNum(model.territories_remaining)}). ${model.reason || ""}`
    : `Modelo: evidencia deshabilitada (OBS_MODEL_EVIDENCE=0). ${model.reason || ""}`;
  const autoText = auto.enabled
    ? `Auto-aprobación activa (regla ${auto.rule || "auto-v1"}, confianza ≥ ${fmtNum(auto.min_confidence)}; solo departamento peruano, año ${fmtNum(auto.year_min || 2014)}–${fmtNum(auto.year_max || 2025)}, campos completos y dirección aumenta/disminuye/sin_efecto). Aprobados: ${fmtNum(approvals.auto_approved || 0)} automáticos / ${fmtNum(approvals.manual_approved || 0)} manuales. Lo que no cumple queda pendiente con el motivo y puede revisarse o rechazarse después.`
    : `Auto-aprobación desactivada (OBS_EVIDENCE_AUTO_APPROVE=0): todos los registros quedan pendientes de revisión humana. Aprobados manuales: ${fmtNum(approvals.manual_approved || 0)}.`;
  const nextText = data.autorun
    ? `Auto-run activo (cada ${fmtNum(data.interval_minutes)} min)${data.next_run ? ` · próxima revisión ${fmtDate(data.next_run, true)}` : ""}`
    : "Auto-run desactivado (OBS_EVIDENCE_AUTORUN=0); usa el botón o extrae por documento.";
  body.innerHTML = `
    <div class="ev-batch-grid">
      <div><small>Documentos</small><b>${fmtNum(docs.total || 0)}</b><span>${fmtNum(docs.queued_for_extraction || 0)} en cola</span></div>
      <div><small>Procesados</small><b>${fmtNum(docs.processed || 0)}</b><span>${fmtNum(docs.empty || 0)} sin registros</span></div>
      <div><small>Pendientes</small><b>${fmtNum(docs.pending || 0)}</b><span>${fmtNum(docs.retryable_errors || 0)} error(es) reintentable(s)</span></div>
      <div><small>Errores</small><b>${fmtNum(docs.error || 0)}</b><span>${fmtNum(docs.processing || 0)} en proceso</span></div>
      <div><small>Registros pendientes</small><b>${fmtNum(records.pendiente || 0)}</b><span>requieren revisión humana</span></div>
      <div><small>Registros aprobados</small><b>${fmtNum(records.aprobado || 0)}</b><span>${fmtNum(approvals.auto_approved || 0)} auto · ${fmtNum(approvals.manual_approved || 0)} manual · ${fmtNum(records.rechazado || 0)} rechazados</span></div>
    </div>
    <div class="ev-batch-line"><b>Última ejecución:</b> ${esc(runText)}</div>
    <div class="ev-batch-line"><b>Programación:</b> ${esc(nextText)} · NVIDIA ${data.nvidia_configured ? "configurado" : "no configurado (la extracción devolverá 503)"}.</div>
    <div class="ev-batch-line"><b>${esc(autoText)}</b></div>
    <div class="ev-batch-line"><b>${esc(modelText)}</b></div>
    <p class="note mt">La extracción crea registros y, si la auto-aprobación está activa, solo pasa a <b>aprobado</b> lo que cumple <b>todas</b> las reglas (no es aprobación a ciegas); el resto queda <b>pendiente</b> con el motivo. La revisión humana posterior sigue disponible y un paper crudo nunca es una fila del modelo: el modelo solo usa <code>evidence_score</code> si está habilitado y se alcanzan 20 registros aprobados en 10 territorios.</p>`;
  const button = $("#evExtractAll");
  if (button) {
    button.disabled = running;
    button.textContent = running ? "Extrayendo…" : "Extraer evidencia de todos";
  }
}

async function loadDocEvidenceStatus({ refreshDocs = false } = {}) {
  const el = $("#docEvStatus");
  if (state.page !== "documentos" || !el) return;
  try {
    const data = await api("/evidence/status");
    state.evidenceStatusData = data;
    if (state.page !== "documentos") return;
    const running = Boolean(data.running || (data.documents && data.documents.processing > 0));
    const run = data.run;
    el.innerHTML = `<span class="badge ${running ? "warn" : (data.documents.error ? "bad" : "ok")}">${running ? "Procesando evidencia…" : (data.documents.queued_for_extraction ? "Hay pendientes" : "Extracción al día")}</span> <span>${esc(evidenceDocCountsText(data))}</span>${run ? ` · <span>Última ejecución: ${esc(fmtDate(run.started_at, true))} (${esc(run.status)})</span>` : ""} <a href="#evidencia">Ver estado y revisar</a>`;
    const button = $("#docExtractAll");
    if (button) {
      button.disabled = running;
      button.textContent = running ? "Extrayendo…" : "Extraer evidencia de todos";
    }
    if (running) {
      if (state.docEvidenceTimer) clearTimeout(state.docEvidenceTimer);
      state.docEvidenceTimer = setTimeout(async () => {
        state.docEvidenceTimer = null;
        if (state.page !== "documentos") return;
        await loadDocEvidenceStatus({ refreshDocs: true });
      }, 4000);
    }
    if (refreshDocs) await loadDocs(state.user.role === "admin", state.user.role !== "lector");
  } catch (err) {
    el.innerHTML = `<span class="note">${esc(err.message)}</span>`;
  }
}

async function extractAllEvidence(button, origin = "evidencia") {
  if (button) {
    button.disabled = true;
    button.textContent = "Iniciando…";
  }
  try {
    const result = await api("/evidence/extract-all", { method: "POST" });
    if (result.status === "running") {
      toast(result.message || "Extracción de evidencia iniciada en segundo plano.", "ok");
    } else {
      toast(result.message || "No hay documentos pendientes de extracción.", "ok");
    }
    if (state.page === "evidencia") {
      await loadEvidenceStatus();
      scheduleEvidencePolling();
    }
    if (state.page === "documentos") {
      await loadDocEvidenceStatus({ refreshDocs: false });
    }
    await refreshStats();
  } catch (err) {
    toast(err.message, "bad");
    if (state.page === "evidencia") await loadEvidenceStatus({ silent: true });
    if (state.page === "documentos") await loadDocEvidenceStatus();
  } finally {
    if (button && document.body.contains(button)) {
      const data = state.evidenceStatusData;
      const running = Boolean(data && (data.running || (data.documents && data.documents.processing > 0)));
      button.disabled = running;
      button.textContent = running ? "Extrayendo…" : "Extraer evidencia de todos";
    }
  }
}

/* ---------------------------------------------------------------- evidencia */
async function renderEvidencia() {
  const canReview = state.user.role !== "lector";
  const departments = state.meta.departments || [];
  const territoryOptions = [
    `<option value="">Todos los territorios</option>`,
    ...departments.map((d) => `<option value="${esc(d.name)}" ${state.evidenceTerritory === d.name ? "selected" : ""}>${esc(d.name)}</option>`),
    `<option value="Perú" ${state.evidenceTerritory === "Perú" ? "selected" : ""}>Perú (nacional)</option>`,
    `<option value="Latinoamérica" ${state.evidenceTerritory === "Latinoamérica" ? "selected" : ""}>Latinoamérica</option>`,
    `<option value="Global" ${state.evidenceTerritory === "Global" ? "selected" : ""}>Global</option>`,
  ].join("");
  const statusOptions = [
    ["", "Todos los estados"],
    ["pendiente", "Pendientes"],
    ["aprobado", "Aprobados"],
    ["rechazado", "Rechazados"],
  ].map(([value, label]) => `<option value="${value}" ${state.evidenceStatus === value ? "selected" : ""}>${label}</option>`).join("");
  const originOptions = [
    ["", "Todos los orígenes"],
    ["1", "Auto-aprobados"],
    ["0", "Aprobados manualmente / pendientes"],
  ].map(([value, label]) => `<option value="${value}" ${state.evidenceOrigin === value ? "selected" : ""}>${label}</option>`).join("");
  $("#page").innerHTML = `
    <div class="page-head"><div><h2>Evidencia documental</h2>
      <p>Registros extraídos automáticamente de papers e informes. La auto-aprobación, si está activa, solo aplica reglas auditables; el resto queda pendiente y todo es revisable o rechazable. El CSV exporta solo lo aprobado.</p></div>
      <div class="actions">
        <a class="btn ghost" href="#documentos">Ir a Documentos</a>
        ${canReview ? `<button class="btn" id="evExtractAll" type="button">Extraer evidencia de todos</button>` : ""}
        <button class="btn" id="evExport" type="button">Exportar aprobada (CSV)</button>
      </div>
    </div>
    <div class="banner"><div class="b-ico">i</div><div><b>La extracción es automática; la auto-aprobación solo aplica reglas deterministas y auditables, y puede revisarse después. No entrena automáticamente.</b>Un paper crudo no es una fila del modelo: la regla solo marca aprobado si la confianza alcanza el mínimo, el territorio es un departamento peruano, el año está en 2014–2025, los campos están completos y la dirección es válida. Si falta algo, queda pendiente con el motivo.</div></div>
    <section class="card mb">
      <div class="card-head">
        <div><h3>Procesamiento automático de papers</h3><div class="sub" id="evBatchSub">Consultando estado…</div></div>
        <span class="badge" id="evBatchBadge">—</span>
      </div>
      <div class="card-body" id="evBatchBody"><div class="empty">Consultando estado de extracción…</div></div>
    </section>
    <section class="card">
      <div class="card-head">
        <div><h3>Registros de evidencia</h3><div class="sub" id="evCount">Cargando…</div></div>
        <div class="ev-filters">
          <label class="ev-field">Estado<select id="evStatus">${statusOptions}</select></label>
          <label class="ev-field">Territorio<select id="evTerritory">${territoryOptions}</select></label>
          <label class="ev-field">Origen<select id="evOrigin">${originOptions}</select></label>
          <button class="btn small" id="evRefresh" type="button">Actualizar</button>
        </div>
      </div>
      <div class="card-body">
        ${canReview ? `<div class="ev-bulk" id="evBulk">
          <label class="ev-check"><input type="checkbox" id="evSelectAll"> Seleccionar todos los pendientes visibles</label>
          <span class="note" id="evBulkCount">0 seleccionados</span>
          <div class="actions">
            <button class="btn small" id="evApproveSelected" type="button" disabled>Aprobar seleccionados</button>
            <button class="btn small" id="evApproveAll" type="button" disabled>Aprobar todos los visibles</button>
          </div>
        </div>` : ""}
        <div id="evList" class="evidence-list"><div class="empty"><b>Cargando…</b>Preparando los registros de evidencia.</div></div>
        <div class="actions mt"><button class="btn small" id="evMore" type="button" hidden>Ver más</button></div>
        <p class="note mt">La confianza y la dirección del efecto son estimaciones del modelo y deben revisarse contra el documento. Los registros con insignia <b>Auto-aprobado</b> pasaron una regla determinista (confianza mínima, departamento peruano, año 2014–2025, campos completos y dirección válida); no es aprobación a ciegas y se pueden rechazar o editar después. La aprobación en bloque exige confirmación explícita, solo afecta pendientes y queda en auditoría. Editar un registro aprobado exige una nueva revisión y retira el flag de auto-aprobación.</p>
      </div>
    </section>`;
  $("#evStatus").onchange = (event) => {
    state.evidenceStatus = event.target.value;
    loadEvidence({ reset: true });
  };
  $("#evTerritory").onchange = (event) => {
    state.evidenceTerritory = event.target.value;
    loadEvidence({ reset: true });
  };
  $("#evOrigin").onchange = (event) => {
    state.evidenceOrigin = event.target.value;
    loadEvidence({ reset: true });
  };
  $("#evRefresh").onclick = async () => {
    await loadEvidence({ reset: true });
    await loadEvidenceStatus({ silent: true });
  };
  $("#evMore").onclick = () => loadEvidence();
  $("#evExport").onclick = exportApprovedEvidence;
  if (canReview) {
    const extractBtn = $("#evExtractAll");
    if (extractBtn) extractBtn.onclick = (event) => extractAllEvidence(event.currentTarget, "evidencia");
    $("#evSelectAll").onchange = (event) => {
      const checked = event.target.checked;
      state.evidenceSelected = new Set(checked
        ? state.evidence.filter((item) => item.status === "pendiente").map((item) => String(item.id))
        : []);
      renderEvidenceList();
    };
    $("#evApproveSelected").onclick = approveSelectedEvidence;
    $("#evApproveAll").onclick = approveAllVisibleEvidence;
  }
  await Promise.all([loadEvidence({ reset: true }), loadEvidenceStatus()]);
}

async function exportApprovedEvidence() {
  try {
    const blob = await apiBlob("/evidence/export?status=aprobado");
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = "evidencia_aprobada.csv";
    a.click();
    setTimeout(() => URL.revokeObjectURL(url), 5000);
    toast("CSV de evidencia aprobada descargado.", "ok");
  } catch (err) { toast(err.message, "bad"); }
}

async function loadEvidence({ reset = false } = {}) {
  const list = $("#evList");
  if (!list) return;
  if (reset) {
    state.evidenceOffset = 0;
    state.evidenceSelected = new Set();
    list.innerHTML = `<div class="empty"><b>Cargando…</b>Preparando los registros de evidencia.</div>`;
  }
  const params = new URLSearchParams();
  if (state.evidenceStatus) params.set("status", state.evidenceStatus);
  if (state.evidenceTerritory) params.set("territory", state.evidenceTerritory);
  if (state.evidenceOrigin) params.set("auto_approved", state.evidenceOrigin);
  params.set("limit", "50");
  params.set("offset", String(state.evidenceOffset));
  try {
    const data = await api("/evidence?" + params.toString());
    state.evidenceCounts = data.counts || state.evidenceCounts;
    state.evidenceApprovals = data.approvals || state.evidenceApprovals;
    state.evidenceTotal = data.total;
    state.evidence = reset ? data.items : state.evidence.concat(data.items);
    state.evidenceOffset = state.evidence.length;
    renderEvidenceList();
  } catch (err) {
    list.innerHTML = `<div class="empty">${esc(err.message)}</div>`;
  }
}

function renderEvidenceList() {
  const list = $("#evList");
  if (!list) return;
  const counts = state.evidenceCounts || {};
  const approvals = state.evidenceApprovals || {};
  $("#evCount").textContent = `${fmtNum(state.evidenceTotal)} registro(s) con este filtro · Total: ${fmtNum(counts.pendiente || 0)} pendientes · ${fmtNum(counts.aprobado || 0)} aprobados (${fmtNum(approvals.auto_approved || 0)} auto / ${fmtNum(approvals.manual_approved || 0)} manual) · ${fmtNum(counts.rechazado || 0)} rechazados`;
  const more = $("#evMore");
  if (more) {
    const remaining = Math.max(0, state.evidenceTotal - state.evidence.length);
    more.hidden = remaining === 0;
    more.textContent = `Ver más (${fmtNum(remaining)} restantes)`;
  }
  if (!state.evidence.length) {
    list.innerHTML = `<div class="empty"><b>No hay evidencia con este filtro.</b>${state.evidenceStatus || state.evidenceTerritory ? "Cambia el estado o el territorio." : "Abre un documento y usa «Extraer evidencia» o «Extraer evidencia de todos» para crear registros pendientes."}</div>`;
    updateEvidenceSelectionUI();
    return;
  }
  list.innerHTML = state.evidence.map(evidenceCard).join("");
  $$("[data-ev-view]", list).forEach((b) => b.onclick = () => openEvidenceDetail(b.dataset.evView));
  $$("[data-ev-approve]", list).forEach((b) => b.onclick = () => setEvidenceStatus(b.dataset.evApprove, "aprobado"));
  $$("[data-ev-reject]", list).forEach((b) => b.onclick = () => setEvidenceStatus(b.dataset.evReject, "rechazado"));
  $$("[data-ev-select]", list).forEach((box) => {
    box.onchange = () => {
      const id = String(box.dataset.evSelect);
      if (box.checked) state.evidenceSelected.add(id);
      else state.evidenceSelected.delete(id);
      updateEvidenceSelectionUI();
    };
  });
  updateEvidenceSelectionUI();
}

function visiblePendingEvidence() {
  return state.evidence.filter((item) => item.status === "pendiente");
}

function updateEvidenceSelectionUI() {
  if (state.user?.role === "lector") return;
  const pending = visiblePendingEvidence();
  const pendingIds = new Set(pending.map((item) => String(item.id)));
  // Solo conservan selección los pendientes visibles actualmente.
  for (const id of [...state.evidenceSelected]) {
    if (!pendingIds.has(id)) state.evidenceSelected.delete(id);
  }
  const count = state.evidenceSelected.size;
  const countEl = $("#evBulkCount");
  if (countEl) countEl.textContent = `${fmtNum(count)} seleccionado(s) de ${fmtNum(pending.length)} pendiente(s) visible(s)`;
  const selectAll = $("#evSelectAll");
  if (selectAll) {
    selectAll.disabled = pending.length === 0;
    selectAll.checked = pending.length > 0 && count === pending.length;
    selectAll.indeterminate = count > 0 && count < pending.length;
  }
  const selectedBtn = $("#evApproveSelected");
  if (selectedBtn) selectedBtn.disabled = count === 0;
  const allBtn = $("#evApproveAll");
  if (allBtn) allBtn.disabled = pending.length === 0;
  $$("[data-ev-select]").forEach((box) => {
    box.checked = state.evidenceSelected.has(String(box.dataset.evSelect));
  });
}

async function approveSelectedEvidence() {
  const ids = [...state.evidenceSelected].map(Number).filter(Number.isFinite);
  if (!ids.length) return;
  const ok = confirm(
    `¿Aprobar ${ids.length} registro(s) pendiente(s) seleccionado(s)? ` +
    "Esta acción no es automática: confirma que fueron revisados contra el documento. Quedará en auditoría."
  );
  if (!ok) return;
  const button = $("#evApproveSelected");
  if (button) button.disabled = true;
  try {
    const result = await api("/evidence/approve-bulk", {
      method: "POST",
      body: {
        ids,
        confirm: true,
        review_notes: "Aprobación en bloque confirmada desde el panel tras revisión humana.",
      },
    });
    toast(result.message || "Evidencia aprobada en bloque.", "ok");
    await loadEvidence({ reset: true });
    await loadEvidenceStatus({ silent: true });
    await refreshStats();
  } catch (err) {
    toast(err.message, "bad");
    updateEvidenceSelectionUI();
  }
}

async function approveAllVisibleEvidence() {
  const pending = visiblePendingEvidence();
  if (!pending.length) return;
  const territory = state.evidenceTerritory ? ` del territorio ${state.evidenceTerritory}` : "";
  const ok = confirm(
    `¿Aprobar los ${pending.length} registro(s) pendiente(s) visible(s)${territory}? ` +
    "Solo se aprobarán pendientes visibles en pantalla; no se toca lo rechazado ni lo ya aprobado. " +
    "Esta acción no es automática y queda en auditoría."
  );
  if (!ok) return;
  const button = $("#evApproveAll");
  if (button) button.disabled = true;
  try {
    const result = await api("/evidence/approve-bulk", {
      method: "POST",
      body: {
        ids: pending.map((item) => Number(item.id)),
        confirm: true,
        review_notes: "Aprobación de todos los pendientes visibles confirmada desde el panel tras revisión humana.",
      },
    });
    toast(result.message || "Evidencia aprobada en bloque.", "ok");
    await loadEvidence({ reset: true });
    await loadEvidenceStatus({ silent: true });
    await refreshStats();
  } catch (err) {
    toast(err.message, "bad");
    updateEvidenceSelectionUI();
  }
}

function evidenceCard(item) {
  const canReview = state.user.role !== "lector";
  const title = item.key_finding || item.outcome || item.exposure || "Registro sin hallazgo clave";
  const meta = [
    item.territory || "Sin territorio",
    item.year || "Sin año",
    item.study_type || "Tipo no especificado",
    evidenceDirectionLabel(item.effect_direction),
  ].filter(Boolean).map(esc).join(" · ");
  const selectable = canReview && item.status === "pendiente";
  const autoBadge = item.auto_approved && item.status === "aprobado"
    ? `<span class="badge info" title="${esc(item.auto_rule || "Aprobado por regla automática determinista")}">Auto-aprobado</span>`
    : "";
  const autoNote = item.auto_rule
    ? (item.auto_approved
      ? `<div class="note">Auto-aprobado por regla automática (revisable por una persona). ${esc(item.auto_rule)}</div>`
      : (item.status === "pendiente" ? `<div class="note">${esc(item.auto_rule)}</div>` : ""))
    : "";
  return `<article class="evidence-card">
    <div class="evidence-top">
      <div class="evidence-source">
        ${selectable ? `<input type="checkbox" class="ev-select" data-ev-select="${item.id}" aria-label="Seleccionar registro ${item.id}" ${state.evidenceSelected.has(String(item.id)) ? "checked" : ""}>` : ""}
        <span class="badge ${evidenceStatusClass(item.status)}">${esc(evidenceStatusLabel(item.status))}</span>
        ${autoBadge}
        <span class="evidence-doc">${esc(item.document_title || "Documento")}${item.document_year ? ` · ${item.document_year}` : ""}</span>
      </div>
      <span class="evidence-confidence">Confianza <b>${fmtNum(item.confidence)}</b>/100</span>
    </div>
    <h4 class="evidence-title">${esc(title)}</h4>
    <div class="evidence-meta">${meta}</div>
    <p class="evidence-effect">${esc(evidenceEffectText(item))}</p>
    ${item.quote ? `<blockquote class="evidence-quote">“${esc(item.quote)}”</blockquote>` : ""}
    ${autoNote}
    <div class="evidence-foot">
      <span class="note">Modelo: ${esc(item.model || "—")}${item.reviewer_name ? ` · Revisó: ${esc(item.reviewer_name)}` : ""}${item.auto_approved ? ` · Auto-aprobado${item.reviewed_at ? ` el ${esc(fmtDate(item.reviewed_at, true))}` : ""}` : ""}</span>
      <div class="actions">
        <button class="btn small" type="button" data-ev-view="${item.id}">Detalle</button>
        ${canReview && item.status !== "aprobado" ? `<button class="btn small" type="button" data-ev-approve="${item.id}">Aprobar</button>` : ""}
        ${canReview && item.status !== "rechazado" ? `<button class="btn small danger" type="button" data-ev-reject="${item.id}">Rechazar</button>` : ""}
      </div>
    </div>
  </article>`;
}

async function setEvidenceStatus(id, status) {
  if (status === "rechazado" && !confirm("¿Rechazar este registro de evidencia? No se usará como evidencia aprobada.")) return;
  try {
    await api(`/evidence/${id}`, { method: "PATCH", body: { status } });
    toast(status === "aprobado" ? "Evidencia aprobada." : "Evidencia rechazada.", "ok");
    await loadEvidence({ reset: true });
    await loadEvidenceStatus({ silent: true });
    await refreshStats();
  } catch (err) { toast(err.message, "bad"); }
}

function openEvidenceDetail(id) {
  const item = state.evidence.find((row) => String(row.id) === String(id));
  if (!item) return;
  const canReview = state.user.role !== "lector";
  const directionOptions = ["aumenta", "disminuye", "sin_efecto", "mixto", "no_especificado"]
    .map((value) => `<option value="${value}" ${item.effect_direction === value ? "selected" : ""}>${evidenceDirectionLabel(value)}</option>`)
    .join("");
  const statusOptions = ["pendiente", "aprobado", "rechazado"]
    .map((value) => `<option value="${value}" ${item.status === value ? "selected" : ""}>${evidenceStatusLabel(value)}</option>`)
    .join("");
  openModal("Detalle de evidencia", `
    <div class="mini-list">
      <div><span>Documento</span><b>${esc(item.document_title || "—")}</b></div>
      <div><span>Archivo</span><b>${esc(item.document_filename || "—")}</b></div>
      <div><span>Extraído</span><b>${esc(fmtDate(item.created_at, true))}</b></div>
      <div><span>Modelo</span><b>${esc(item.model || "—")}</b></div>
      <div><span>Auto-aprobación</span><b>${item.auto_approved ? `Sí · ${esc(item.auto_rule || "regla automática")}` : (item.auto_rule ? `No · ${esc(item.auto_rule)}` : "No")}</b></div>
      <div><span>Revisión</span><b>${esc(item.reviewer_name || (item.auto_approved ? "Regla automática (sin revisor humano)" : "Sin revisar"))}${item.reviewed_at ? ` · ${esc(fmtDate(item.reviewed_at, true))}` : ""}</b></div>
    </div>
    <div class="actions mt"><button class="btn small" id="evDownloadDoc" type="button">Descargar documento</button></div>
    <form id="evForm" class="evidence-form mt">
      <fieldset ${canReview ? "" : "disabled"}>
        <div class="form-grid">
          <div class="full"><label>Hallazgo clave<textarea name="key_finding" rows="3" maxlength="700">${esc(item.key_finding)}</textarea></label></div>
          <div class="full"><label>Cita textual<textarea name="quote" rows="2" maxlength="500">${esc(item.quote)}</textarea></label></div>
          <label>Territorio<input name="territory" value="${esc(item.territory)}" maxlength="120"></label>
          <label>Año<input name="year" type="number" min="1900" max="2035" value="${item.year == null ? "" : item.year}"></label>
          <label>Tipo de estudio<input name="study_type" value="${esc(item.study_type)}" maxlength="120"></label>
          <label>Confianza (0-100)<input name="confidence" type="number" min="0" max="100" value="${item.confidence == null ? 0 : item.confidence}"></label>
          <label>Exposición<input name="exposure" value="${esc(item.exposure)}" maxlength="400"></label>
          <label>Desenlace<input name="outcome" value="${esc(item.outcome)}" maxlength="400"></label>
          <label>Dirección del efecto<select name="effect_direction">${directionOptions}</select></label>
          <label>Tamaño de efecto<input name="effect_size" type="number" step="any" value="${item.effect_size == null ? "" : item.effect_size}"></label>
          <label>Unidad<input name="effect_unit" value="${esc(item.effect_unit)}" maxlength="80" placeholder="RR, OR, %, µg/m³…"></label>
          <label>Población<input name="population" value="${esc(item.population)}" maxlength="300"></label>
          <label>IC95 inferior<input name="ci_low" type="number" step="any" value="${item.ci_low == null ? "" : item.ci_low}"></label>
          <label>IC95 superior<input name="ci_high" type="number" step="any" value="${item.ci_high == null ? "" : item.ci_high}"></label>
          <label>Estado<select name="status">${statusOptions}</select></label>
          <div class="full"><label>Nota de revisión<textarea name="review_notes" rows="2" maxlength="2000">${esc(item.review_notes)}</textarea></label></div>
        </div>
        <p class="note">${canReview ? "Si editas campos de un registro aprobado y mantienes el estado, se devolverá a pendiente para una nueva revisión. Rechazar o editar un registro auto-aprobado retira el flag Auto-aprobado y deja la decisión humana en auditoría." : "Tu rol es de lectura: puedes consultar la evidencia, pero no aprobarla ni editarla."}</p>
      </fieldset>
    </form>`,
    canReview ? `<button class="btn ghost" type="button" data-close>Cancelar</button><button class="btn primary" id="evSave" type="button">Guardar revisión</button>` : `<button class="btn ghost" type="button" data-close>Cerrar</button>`);
  $$("[data-close]", $("#modalFoot")).forEach((b) => b.onclick = closeModal);
  $("#evDownloadDoc").onclick = () => downloadDoc(item.document_id, item.document_filename);
  if (!canReview) return;
  $("#evSave").onclick = async () => {
    const form = $("#evForm");
    if (!form.reportValidity()) return;
    const fd = new FormData(form);
    const numberOrNull = (name) => String(fd.get(name) || "").trim() === "" ? null : Number(fd.get(name));
    const payload = {
      territory: String(fd.get("territory") || "").trim(),
      year: numberOrNull("year"),
      study_type: String(fd.get("study_type") || "").trim(),
      exposure: String(fd.get("exposure") || "").trim(),
      outcome: String(fd.get("outcome") || "").trim(),
      effect_direction: fd.get("effect_direction"),
      effect_size: numberOrNull("effect_size"),
      effect_unit: String(fd.get("effect_unit") || "").trim(),
      ci_low: numberOrNull("ci_low"),
      ci_high: numberOrNull("ci_high"),
      population: String(fd.get("population") || "").trim(),
      key_finding: String(fd.get("key_finding") || "").trim(),
      quote: String(fd.get("quote") || "").trim(),
      confidence: fd.get("confidence") === "" ? 0 : Number(fd.get("confidence")),
      status: fd.get("status"),
      review_notes: String(fd.get("review_notes") || "").trim(),
    };
    const contentKeys = ["territory", "year", "study_type", "exposure", "outcome", "effect_direction", "effect_size", "effect_unit", "ci_low", "ci_high", "population", "key_finding", "quote", "confidence"];
    const changed = contentKeys.some((key) => String(payload[key] ?? "") !== String(item[key] ?? ""));
    if (item.status !== "pendiente" && changed && payload.status === item.status) {
      payload.status = "pendiente";
    }
    try {
      await api(`/evidence/${item.id}`, { method: "PATCH", body: payload });
      closeModal();
      toast(payload.status === "pendiente" && changed ? "Cambios guardados; el registro vuelve a revisión." : "Revisión de evidencia guardada.", "ok");
      await loadEvidence({ reset: true });
      await loadEvidenceStatus({ silent: true });
      await refreshStats();
    } catch (err) { toast(err.message, "bad"); }
  };
}

/* ------------------------------------------------------------------- modelo */
function stopModelPolling() {
  if (state.modelTimer) {
    clearTimeout(state.modelTimer);
    state.modelTimer = null;
  }
  if (state.modelRefreshTimer) {
    clearInterval(state.modelRefreshTimer);
    state.modelRefreshTimer = null;
  }
  state.modelRefreshInFlight = false;
}

function scheduleModelPolling(delay = 3500) {
  if (state.page !== "modelo" || state.modelTimer) return;
  state.modelTimer = setTimeout(async () => {
    state.modelTimer = null;
    if (state.page !== "modelo") return;
    try {
      const data = await api("/model/status");
      if (data.training?.running) scheduleModelPolling();
      await renderModelo();
    } catch (_) {
      scheduleModelPolling(8000);
    }
  }, delay);
}

function startModelAutoRefresh() {
  // Refresco silencioso cada 60 s: si la corrida promueve una versión, el
  // panel lo muestra sin recargar la página ni pulsar nada.
  if (state.modelRefreshTimer) return;
  state.modelRefreshTimer = setInterval(async () => {
    if (state.page !== "modelo" || !state.token || document.visibilityState === "hidden") return;
    if (state.modelTimer || state.modelRefreshInFlight) return;
    state.modelRefreshInFlight = true;
    try {
      await renderModelo();
    } catch (_) {
      // La siguiente vuelta reintenta; no se interrumpe la sesión por esto.
    } finally {
      state.modelRefreshInFlight = false;
    }
  }, 60000);
}

function trainingBadge(training, latest) {
  if (training.running || latest?.status === "running") return ["Entrenando…", "warn"];
  if (latest?.status === "error") return ["Error", "bad"];
  if (latest?.promoted) return ["Promovido", "ok"];
  if (latest?.status === "ok") return ["Candidato para revisión", "warn"];
  return ["Sin corridas", "warn"];
}

function trainingPanel(training, active = {}) {
  const t = training || {};
  const latest = t.latest || null;
  const summary = latest?.summary || null;
  const persistence = summary?.persistence || {};
  const best = summary?.best_environmental || {};
  const running = !!t.running || latest?.status === "running";
  const [label, kind] = trainingBadge(t, latest);
  const canRun = state.user?.role === "admin";
  const available = t.available !== false;
  const disabled = !available || running || !canRun;
  const buttonText = running ? "Entrenando…" : "Entrenar ahora";
  const latestDate = latest ? fmtDate(latest.started_at, true) : "—";
  const nextDate = t.autotrain && t.next_run ? fmtDate(t.next_run, true) : "—";
  const cohort = latest ? `${fmtNum(latest.n_train)} / ${fmtNum(latest.n_test)}` : "—";
  const aucP = latest?.auc_persistence ?? persistence.auc;
  const aucE = latest?.auc_environmental ?? best.auc;
  const r2P = latest?.r2_persistence ?? persistence.r2;
  const r2E = latest?.r2_environmental ?? best.r2;
  const message = latest?.message || "";
  const evidenceEnabled = Boolean(t.evidence_enabled);
  const evidenceUsed = Boolean(summary?.evidence_used);
  const evidenceReason = summary?.evidence_reason || "";
  const evProg = t.evidence || null;
  const evApprovedText = evProg
    ? `${fmtNum(evProg.approved_records)} / ${fmtNum(evProg.required_records)}${evProg.records_remaining > 0 ? ` · faltan ${fmtNum(evProg.records_remaining)}` : " · mínimo alcanzado"}`
    : "—";
  const evTerritoryText = evProg
    ? `${fmtNum(evProg.territories)} / ${fmtNum(evProg.required_territories)}${evProg.territories_remaining > 0 ? ` · faltan ${fmtNum(evProg.territories_remaining)}` : " · mínimo alcanzado"}`
    : "—";
  const evAutoText = evProg
    ? `${fmtNum(evProg.auto_approved_records || 0)} auto / ${fmtNum(evProg.manual_approved_records || 0)} manual · ${evProg.auto_approve_enabled ? `auto-aprobación activa (confianza ≥ ${fmtNum(evProg.auto_approve_min_confidence || 80)})` : "auto-aprobación desactivada"}`
    : "—";
  const triggerLabel = (trigger) => trigger === "auto" ? "Automática" : trigger === "evidence" ? "Automática (umbral 20/10)" : "Manual";
  const activeVersion = active.version || "—";
  const activePromoted = Boolean(active.promoted);
  const latestPromoted = Boolean(latest?.promoted);
  const activeBadge = activePromoted
    ? `<span class="badge ok">Promovido automáticamente</span>`
    : `<span class="badge warn">Candidato para revisión</span>`;
  const latestBadge = latest
    ? latestPromoted
      ? `<span class="badge ok">Promovido automáticamente</span>`
      : `<span class="badge warn">Candidato para revisión</span>`
    : `<span class="badge">Sin corridas</span>`;
  const promotionBanner = latest?.status === "ok" && latestPromoted
    ? `<div class="banner mt"><div class="b-ico">✓</div><div><b>Promoción automática aplicada.</b>${esc(latest.promotion_reason || "La ficha activa del backend y la PWA se actualizaron.")}</div></div>`
    : latest?.status === "ok" && latest.promotion_reason
      ? `<div class="banner warn mt"><div class="b-ico">!</div><div><b>No se promovió automáticamente.</b>${esc(latest.promotion_reason)}</div></div>`
      : "";

  const warning = !available
    ? `<div class="banner warn mt"><div class="b-ico">!</div><div><b>Pipeline no disponible.</b>${esc(t.message || "Faltan dependencias de entrenamiento en el servidor.")}</div></div>`
    : latest?.status === "error"
      ? `<div class="banner warn mt"><div class="b-ico">!</div><div><b>La última corrida falló.</b>${esc(message || "Revisa los registros del servidor.")}</div></div>`
      : "";

  return `<div class="card mt">
    <div class="card-head"><div><h3>Reentrenamiento automático</h3><div class="sub">Panel estructurado con validación temporal · evidencia documental ${evidenceEnabled ? "opcional, solo aprobada" : "deshabilitada"}</div></div><span class="badge ${kind}">${label}</span></div>
    <div class="card-body">
      ${warning}
      <div class="model-active">
        <span class="ma-label">Modelo activo:</span>
        <b class="ma-version">${esc(activeVersion)}</b>
        ${activeBadge}
        ${activePromoted && active.promoted_at ? `<span class="ma-date">${esc(fmtDate(active.promoted_at, true))}</span>` : ""}
        <span class="ma-note">Promoción automática ${t.autopromote === false ? "desactivada" : "con guardrails"}</span>
      </div>
      ${promotionBanner}
      <div class="model-list">
        <div><span>Programación</span><b>${t.autotrain ? `Cada ${fmtNum(t.interval_hours)} h` : "Manual"}</b></div>
        <div><span>Próxima corrida</span><b>${esc(nextDate)}</b></div>
        <div><span>Última corrida</span><b>${esc(latestDate)}</b></div>
        <div><span>Origen</span><b>${latest ? triggerLabel(latest.trigger) : "—"}</b></div>
        <div><span>Entrenamiento / prueba</span><b>${cohort}</b></div>
        <div><span>AUC persistencia</span><b>${fmtDec(aucP)}</b></div>
        <div><span>Mejor AUC ambiental</span><b>${fmtDec(aucE)}</b></div>
        <div><span>R² persistencia</span><b>${fmtDec(r2P)}</b></div>
        <div><span>Mejor R² ambiental</span><b>${fmtDec(r2E)}</b></div>
        <div><span>Evidencia documental</span><b>${evidenceEnabled ? (evidenceUsed ? "Usada (solo aprobada)" : "evidence_used=false (no usada)") : "Deshabilitada (OBS_MODEL_EVIDENCE=0)"}</b></div>
        <div><span>Registros aprobados</span><b>${evApprovedText}</b></div>
        <div><span>Aprobados auto / manual</span><b>${evAutoText}</b></div>
        <div><span>Territorios con evidencia</span><b>${evTerritoryText}</b></div>
        <div><span>Versión candidata</span><b>${esc(latest?.version || "—")}</b></div>
        <div><span>Promoción</span><b>${latestBadge}</b></div>
        ${latestPromoted && latest?.promoted_at ? `<div><span>Promovido el</span><b>${esc(fmtDate(latest.promoted_at, true))}</b></div>` : ""}
      </div>
      <div class="actions mt">
        ${canRun ? `<button class="btn primary" id="trainModel" type="button" ${disabled ? "disabled" : ""}>${buttonText}</button>` : ""}
        <span class="note">${running ? "La corrida puede tardar unos minutos. Esta página se actualiza sola." : "Entrena con el panel mensual versionado y evalúa el candidato con guardrails."}</span>
      </div>
      <p class="note mt"><b>Evidencia en la última corrida:</b> evidence_used=${evidenceUsed ? "true" : "false"} · ${esc(evidenceReason || "sin detalle")}. Progreso actual: ${evProg ? `${fmtNum(evProg.approved_records)}/${fmtNum(evProg.required_records)} registros aprobados (${fmtNum(evProg.auto_approved_records || 0)} auto / ${fmtNum(evProg.manual_approved_records || 0)} manual; faltan ${fmtNum(evProg.records_remaining)}); ${fmtNum(evProg.territories)}/${fmtNum(evProg.required_territories)} territorios (faltan ${fmtNum(evProg.territories_remaining)}).${evProg.reason ? ` ${esc(evProg.reason)}` : ""}` : "sin datos de progreso."} ${evidenceEnabled ? "Solo se usa evidencia con estado aprobado (manual o por regla automática determinista) y cobertura mínima de 20 registros y 10 territorios; si al auto-aprobar se cruza el umbral puede programarse un reentrenamiento sin solaparse; si no se cumple, la corrida continúa sin el feature y lo declara." : "La evidencia está deshabilitada en esta configuración; el modelo usa solo el panel estructurado."}</p>
      <p class="note mt"><b>Importante:</b> la promoción automática solo actualiza la ficha activa del backend y de esta PWA; el dashboard estático y el índice público no se regeneran solos. El modelo ambiental sigue sin superar a la persistencia y no se usa como alerta. Para promocionar, el candidato no debe degradar AUC/F1/R² de persistencia y debe mejorar el mejor AUC ambiental por más de 0,005.</p>
    </div>
  </div>`;
}

function trainingHistory(training) {
  const runs = (training || {}).runs || [];
  if (!runs.length) return "";
  const rows = runs.slice(0, 6).map((run) => `<tr>
    <td>${esc(fmtDate(run.started_at, true))}</td>
    <td>${run.trigger === "auto" ? "Automática" : run.trigger === "evidence" ? "Automática (umbral 20/10)" : "Manual"}</td>
    <td><span class="badge ${run.status === "ok" ? "ok" : run.status === "error" ? "bad" : "warn"}">${esc(runStatusLabel(run.status))}</span></td>
    <td>${fmtDec(run.auc_persistence)}</td>
    <td>${fmtDec(run.r2_environmental)}</td>
    <td>${run.promoted ? `<span class="badge ok">Promovido automáticamente</span>` : `<span class="badge warn">Candidato para revisión</span>`}</td>
    <td>${esc(run.version || "—")}</td>
  </tr>`).join("");
  return `<div class="card mt"><div class="card-head"><h3>Historial de corridas</h3><span class="badge">${runs.length === 1 ? "1 reciente" : `${runs.length} recientes`}</span></div>
    <div class="card-body table-wrap"><table class="training-table"><thead><tr><th>Inicio</th><th>Origen</th><th>Estado</th><th>AUC persistencia</th><th>R² ambiental</th><th>Promoción</th><th>Versión</th></tr></thead><tbody>${rows}</tbody></table></div></div>`;
}

async function startModelTraining() {
  const button = $("#trainModel");
  if (!button || button.disabled) return;
  button.disabled = true;
  button.textContent = "Entrenando…";
  try {
    const result = await api("/model/train", { method: "POST" });
    toast(result.message || "Reentrenamiento iniciado.", "ok");
    await renderModelo();
    scheduleModelPolling();
  } catch (error) {
    toast(error.message, "bad");
    button.disabled = false;
    button.textContent = "Entrenar ahora";
  }
}

async function renderModelo() {
  const data = await api("/model/status");
  const training = data.training || {};
  const s = data.summary || {};
  const activePromoted = Boolean(data.promoted ?? s.promoted);
  const activePromotedAt = data.promoted_at ?? s.promoted_at;
  const activePromotionReason = data.promotion_reason ?? s.promotion_reason;
  let html = `<div class="page-head"><div><h2>Modelo y evaluación</h2><p>Evaluación activa y reentrenamiento automático con datos estructurados. La evidencia documental es opcional, solo se usa si está aprobada y cumple los umbrales.</p></div><span class="badge ${data.available ? "ok" : "warn"}">${data.available ? "Disponible" : "Pendiente"}</span></div>`;
  if (!data.available) {
    html += `<div class="banner warn"><div class="b-ico">!</div><div><b>Sin resumen del modelo activo.</b>${esc(data.message || "El servidor no encuentra el archivo de evaluación.")}</div></div>`;
  }
  html += trainingPanel(training, {
    version: data.version || s.version,
    promoted: activePromoted,
    promoted_at: activePromotedAt,
    promotion_reason: activePromotionReason,
  });
  html += trainingHistory(training);
  if (data.available) {
    const activeBadge = activePromoted
      ? `<span class="badge ok">Promovido automáticamente</span>`
      : `<span class="badge warn">Candidato para revisión</span>`;
    html += `<div class="grid side mt">
      <div class="card"><div class="card-head"><div><h3>Modelo activo${activePromoted ? " · promovido" : " (referencia)"}</h3><div class="sub">${esc(data.source || "")}</div></div>${activeBadge}</div><div class="card-body">
        <div class="model-list">
          <div><span>Versión</span><b>${esc(s.version || "—")}</b></div>
          <div><span>Evaluación</span><b>${esc(s.evaluation_id || "—")}</b></div>
          <div><span>Entrenamiento</span><b>${fmtNum(s.n_train)}</b></div>
          <div><span>Prueba</span><b>${fmtNum(s.n_test)}</b></div>
          <div><span>Departamentos</span><b>${s.depts_train ? `${fmtNum(s.depts_train)} train · ${fmtNum(s.depts_test)} test` : "—"}</b></div>
          <div><span>Cobertura</span><b>${s.join_audit ? `${fmtNum(s.join_audit.cohorte_completa)} / ${fmtNum(s.join_audit.mortalidad_elegible)} (${fmtNum(s.join_audit.cobertura_pct)}%)` : "—"}</b></div>
          <div><span>Promoción</span><b>${activePromoted ? "Automática con guardrails" : "Pendiente de revisión"}</b></div>
          ${activePromoted && activePromotedAt ? `<div><span>Promovido el</span><b>${esc(fmtDate(activePromotedAt, true))}</b></div>` : ""}
        </div>
        ${activePromoted && activePromotionReason ? `<p class="note mt"><b>Motivo:</b> ${esc(activePromotionReason)}</p>` : ""}
        <p class="note mt"><b>Lectura honesta:</b> la persistencia (usar el valor del mes anterior) es la referencia con mejor desempeño. Los modelos ambientales siguen con AUC cercano al azar y R² negativo; no se usan como alerta temprana. La promoción automática solo actualiza esta ficha activa del backend y la PWA: el dashboard estático y el índice público no se regeneran solos.</p>
      </div></div>
      <div class="card"><div class="card-head"><h3>JSON del modelo activo</h3><span class="badge">solo lectura</span></div><div class="card-body"><pre class="model-json">${esc(JSON.stringify(s, null, 2))}</pre></div></div>
    </div>`;
  }
  $("#page").innerHTML = html;
  const button = $("#trainModel");
  if (button) button.addEventListener("click", startModelTraining);
  startModelAutoRefresh();
  if (training.running) scheduleModelPolling();
}

/* ---------------------------------------------------------------- fuentes */
function stopSourcesPolling() {
  if (state.sourcesTimer) {
    clearTimeout(state.sourcesTimer);
    state.sourcesTimer = null;
  }
  state.sourcesPollInFlight = false;
}

function scheduleSourcesPolling(delay = 20000) {
  if (state.page !== "fuentes" || state.sourcesTimer) return;
  state.sourcesTimer = setTimeout(async () => {
    state.sourcesTimer = null;
    if (state.page !== "fuentes") return;
    if (state.sourcesPollInFlight) {
      scheduleSourcesPolling(3000);
      return;
    }
    state.sourcesPollInFlight = true;
    try {
      await loadFuentes({ silent: true });
    } finally {
      state.sourcesPollInFlight = false;
    }
  }, delay);
}

function fuenteStatusLabel(status) {
  return {
    ok: "Correcto",
    partial: "Parcial",
    error: "Error",
    disabled: "Desactivado",
    unavailable: "No disponible",
    pending: "Pendiente",
    running: "En curso",
  }[status] || status || "—";
}

function fuenteStatusClass(status) {
  if (status === "ok") return "ok";
  if (status === "error") return "bad";
  if (status === "partial" || status === "disabled" || status === "unavailable") return "warn";
  return "info";
}

function fuentesVariableMeta(s) {
  return Array.isArray(s?.variables) ? s.variables : [];
}

async function renderFuentes() {
  const canSync = state.user.role !== "lector";
  $("#page").innerHTML = `
    <div class="page-head">
      <div>
        <h2>Fuentes oficiales · SENAMHI</h2>
        <p>Conector real y autónomo de datos públicos del SENAMHI (temperatura, calidad del aire y red meteorológica SEA). Consulta las páginas oficiales sin login ni bypass; es una capa separada que no modifica datasets base, índice, evidencia ni modelo.</p>
      </div>
      <div class="actions">
        ${canSync ? `<button class="btn primary" id="senamhiSync" type="button">Sincronizar SENAMHI</button>` : `<span class="badge info">Solo lectura</span>`}
        <a class="btn ghost" href="#auditoria">Ver auditoría</a>
      </div>
    </div>
    <div id="fuentesAlert"></div>
    <section class="card mb">
      <div class="card-head">
        <div><h3>Estado del conector</h3><div class="sub" id="fuentesSub">Consultando estado real del servidor…</div></div>
        <span class="badge" id="fuentesBadge">Cargando…</span>
      </div>
      <div class="card-body" id="fuentesStatus"><div class="empty">Cargando estado de fuentes…</div></div>
    </section>
    <section class="grid k4 mb" id="fuentesKpis"></section>
    <section class="card mb">
      <div class="card-head"><div><h3>Variables monitoreadas</h3><div class="sub">Disponibilidad y registros normalizados por variable</div></div></div>
      <div class="table-wrap" id="fuentesVariables"><div class="empty">Cargando variables…</div></div>
    </section>
    <section class="card mb">
      <div class="card-head"><div><h3>Fuentes y errores de la última corrida</h3><div class="sub">Temperatura nacional, calidad del aire y red meteorológica SEA</div></div></div>
      <div class="card-body" id="fuentesSources"><div class="empty">Cargando fuentes…</div></div>
    </section>
    <section class="grid k2 mb">
      <div class="card">
        <div class="card-head"><div><h3>Observaciones recientes</h3><div class="sub" id="fuentesObsSub">—</div></div></div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Estación</th><th>Depto</th><th>Fecha</th><th>Variable</th><th class="num">Valor</th><th>Unidad</th></tr></thead>
            <tbody id="fuentesObsBody"><tr><td colspan="6" class="empty">Cargando observaciones…</td></tr></tbody>
          </table>
        </div>
      </div>
      <div class="card">
        <div class="card-head"><div><h3>Agregados mensuales por estación</h3><div class="sub" id="fuentesMonthlySub">—</div></div></div>
        <div class="table-wrap">
          <table>
            <thead><tr><th>Estación</th><th>Depto</th><th>Mes</th><th>Variable</th><th class="num">Valor</th><th>Cobertura</th><th>Estado</th></tr></thead>
            <tbody id="fuentesMonthlyBody"><tr><td colspan="7" class="empty">Cargando agregados…</td></tr></tbody>
          </table>
        </div>
      </div>
    </section>
    <section class="card mb">
      <div class="card-head"><div><h3>Historial de corridas</h3><div class="sub" id="fuentesRunsSub">—</div></div></div>
      <div class="table-wrap">
        <table>
          <thead><tr><th>Inicio</th><th>Disparo</th><th>Estado</th><th class="num">Encontrados</th><th class="num">Nuevos</th><th class="num">Actualizados</th><th class="num">Duplicados</th><th class="num">Invalidos</th><th class="num">Errores</th><th class="num">Reintentos</th><th class="num">Duración</th><th>Mensaje</th></tr></thead>
          <tbody id="fuentesRunsBody"><tr><td colspan="12" class="empty">Cargando corridas…</td></tr></tbody>
        </table>
      </div>
    </section>
    <section class="card">
      <div class="card-head"><div><h3>Metodología, límites y otras fuentes</h3><div class="sub">Open data público sin login · Render free: servicio duerme y disco efímero</div></div></div>
      <div class="card-body" id="fuentesMethodology"><div class="empty">Cargando metodología…</div></div>
    </section>`;
  const syncButton = $("#senamhiSync");
  if (syncButton) syncButton.onclick = syncSenamhiNow;
  await loadFuentes();
}

async function loadFuentes({ silent = false } = {}) {
  if (state.page !== "fuentes") return;
  try {
    const results = await Promise.allSettled([
      api("/sources/status"),
      api("/senamhi/observations?limit=12"),
      api("/senamhi/monthly?level=station&limit=12"),
    ]);
    if (state.page !== "fuentes") return;
    if (results[0].status !== "fulfilled") throw results[0].reason;
    const body = results[0].value;
    const s = body.senamhi || {};
    renderFuentesStatus(body);
    renderFuentesVariables(s);
    renderFuentesSources(s);
    renderFuentesObs(results[1].status === "fulfilled" ? results[1].value : null);
    renderFuentesMonthly(results[2].status === "fulfilled" ? results[2].value : null);
    renderFuentesRuns(s);
    renderFuentesMethodology(body);
    const button = $("#senamhiSync");
    if (button) {
      button.disabled = Boolean(s.running) || !s.enabled || !s.available;
      button.textContent = s.running ? "Sincronizando…" : !s.enabled ? "SENAMHI desactivado" : "Sincronizar SENAMHI";
    }
    scheduleSourcesPolling(s.running ? 2500 : 20000);
  } catch (error) {
    stopSourcesPolling();
    if (!silent && state.page === "fuentes") {
      $("#fuentesStatus").innerHTML = `<div class="banner warn"><div class="b-ico">!</div><div><b>No se pudo consultar el estado de fuentes.</b>${esc(error.message)}</div></div>`;
      $("#fuentesBadge").className = "badge bad";
      $("#fuentesBadge").textContent = "Sin conexión";
    } else {
      toast(error.message, "bad");
      scheduleSourcesPolling(10000);
    }
  }
}

function renderFuentesStatus(body) {
  const s = body.senamhi || {};
  const c = s.counts || {};
  const latest = s.latest;
  const running = Boolean(s.running);
  const enabled = Boolean(s.enabled);
  const available = Boolean(s.available);
  let badgeClass = "ok";
  let badgeText = "Activo";
  if (running) { badgeClass = "info"; badgeText = "Sincronizando…"; }
  else if (!enabled) { badgeClass = "warn"; badgeText = "Desactivado"; }
  else if (!available) { badgeClass = "bad"; badgeText = "No disponible"; }
  const badge = $("#fuentesBadge");
  if (badge) { badge.className = "badge " + badgeClass; badge.textContent = badgeText; }
  const sub = $("#fuentesSub");
  if (sub) {
    sub.textContent = `Auto-run ${s.autorun ? `cada ${s.interval_minutes} min` : "desactivado"} · historial ${s.met_history_enabled ? "SEA Lima activo" : "SEA Lima desactivado"} · ${s.history_enabled ? "serie diaria activa" : "serie diaria desactivada"}`;
  }
  const variables = fuentesVariableMeta(s);
  const availableVars = variables.filter((v) => v.available).length;
  const latestText = latest
    ? `${fmtDate(latest.started_at, true)} · ${runStatusLabel(latest.status)}`
    : "Sin sincronizaciones todavía";
  const nextText = s.next_run
    ? fmtDate(s.next_run, true)
    : s.autorun ? "—" : "Auto-run desactivado";
  $("#fuentesStatus").innerHTML = `
    <div class="radar-stat-grid">
      <div><small>Última sincronización</small><b>${esc(latestText)}</b><span>${latest ? `${esc(latest.trigger)} · ${fmtNum(latest.found)} encontrados · ${fmtNum(latest.new)} nuevos · ${fmtNum(latest.updated)} actualizados · ${fmtNum(latest.duplicates)} duplicados` : "El conector aún no registra corridas."}</span></div>
      <div><small>Próxima ejecución</small><b>${esc(nextText)}</b><span>${s.autorun ? `Auto-run cada ${s.interval_minutes} min; se ejecuta al arrancar/despertar el servidor si toca.` : "Puedes lanzar una sincronización manual con el botón superior."}</span></div>
      <div><small>Última corrida: errores y reintentos</small><b>${latest ? `${fmtNum(latest.errors_count)} error(es) · ${fmtNum(latest.retries)} reintento(s) · ${fmtNum(latest.invalid_count)} inválido(s)` : "—"}</b><span>${latest ? `Duración ${latest.duration_ms != null ? (Number(latest.duration_ms) / 1000).toFixed(1) + " s" : "—"}` : "Sin datos"}</span></div>
      <div><small>Registro y trazabilidad</small><b>${latest ? esc(latest.id) : "—"}</b><span>Crudo zlib + SHA-256 + normalizado; sin PII. No modifica datasets base ni modelo.</span></div>
    </div>
    ${latest && latest.message ? `<p class="note mt">${esc(latest.message)}</p>` : ""}
    ${!s.enabled ? `<p class="note mt">Conector desactivado en el servidor (OBS_SENAMHI_ENABLED=0).</p>` : ""}
    ${s.enabled && !s.available ? `<p class="note mt">Falta la dependencia httpx en el servidor; el conector no puede ejecutarse.</p>` : ""}`;
  const kpis = [
    ["Estaciones", fmtNum(c.stations), `${fmtNum(c.stations_known_department)} con departamento · ${fmtNum(c.stations_unknown_department)} desconocido`, "var(--blue)"],
    ["Observaciones", fmtNum(c.observations), `${esc(c.date_min || "—")} → ${esc(c.date_max || "—")}`, "var(--green)"],
    ["Cobertura departamental", `${fmtNum(c.departments_covered)}/${fmtNum(c.departments_expected)}`, `${fmtNum(c.monthly_station_rows)} agregados por estación · ${fmtNum(c.monthly_department_rows)} por departamento`, "var(--amber)"],
    ["Variables con datos", `${fmtNum(availableVars)}/${fmtNum(variables.length)}`, "Incluye temperatura, precipitación y calidad del aire", "var(--purple)"],
  ];
  $("#fuentesKpis").innerHTML = kpis.map(([label, value, note, color]) => `<div class="card kpi" style="--c:${color}"><small>${esc(label)}</small><b>${value}</b><span>${note}</span></div>`).join("");
}

function renderFuentesVariables(s) {
  const variables = fuentesVariableMeta(s);
  if (!variables.length) {
    $("#fuentesVariables").innerHTML = `<div class="empty">Sin metadatos de variables.</div>`;
    return;
  }
  $("#fuentesVariables").innerHTML = `<table>
    <thead><tr><th>Variable</th><th>Unidad</th><th>Agregación mensual</th><th class="num">Observaciones</th><th class="num">Agregados mensuales</th><th>Disponibilidad real</th></tr></thead>
    <tbody>${variables.map((v) => `<tr>
      <td><b>${esc(v.label)}</b></td><td>${esc(v.unit)}</td>
      <td>${v.aggregation === "cumulative" ? "Acumulado (suma)" : "Promedio"}</td>
      <td class="num">${fmtNum(v.records)}</td><td class="num">${fmtNum(v.monthly_records)}</td>
      <td><span class="badge ${v.available ? "ok" : "warn"}">${v.available ? "Con datos" : "Sin datos"}</span>${v.note ? `<div class="note">${esc(v.note)}</div>` : ""}</td>
    </tr>`).join("")}</tbody></table>`;
}

function renderFuentesSources(s) {
  const entries = Object.entries(s.sources || {});
  const errors = Array.isArray(s.errors) ? s.errors : [];
  const errorHtml = errors.length
    ? `<div class="banner warn mt"><div class="b-ico">!</div><div><b>Errores/avisos de la última corrida</b>${errors.slice(0, 12).map((item) => `<div class="note">${esc(item.source || "fuente")}: ${esc(item.error || "")}</div>`).join("")}</div></div>`
    : (s.latest ? `<p class="note mt">Sin errores registrados en la última corrida.</p>` : "");
  if (!entries.length) {
    $("#fuentesSources").innerHTML = `<div class="empty"><b>Sin corridas registradas.</b>${errorHtml}</div>`;
    return;
  }
  const rows = entries.map(([key, value]) => {
    const entry = value || {};
    const status = entry.status || "unavailable";
    const detail = [];
    if (entry.label) detail.push(esc(entry.label));
    if (entry.quality) detail.push(`calidad=${esc(entry.quality)}`);
    if (entry.requests != null) detail.push(`${fmtNum(entry.requests)} petición(es), ${fmtNum(entry.ok_requests)} OK`);
    if (entry.found != null) detail.push(`${fmtNum(entry.found)} encontrados`);
    if (entry.new != null) detail.push(`${fmtNum(entry.new)} nuevos · ${fmtNum(entry.updated)} actualizados · ${fmtNum(entry.duplicates)} duplicados`);
    if (entry.invalid != null) detail.push(`${fmtNum(entry.invalid)} inválidos`);
    if (entry.empty_responses != null) detail.push(`${fmtNum(entry.empty_responses)} respuestas sin series`);
    if (entry.note) detail.push(esc(entry.note));
    if (Array.isArray(entry.errors) && entry.errors.length) detail.push(`errores: ${esc(entry.errors.slice(0, 4).join(" · "))}`);
    return `<tr><td><b>${esc(entry.label || key)}</b><div class="note code-pill">${esc(key)}</div></td><td><span class="badge ${fuenteStatusClass(status)}">${esc(fuenteStatusLabel(status))}</span></td><td>${detail.join("<br>") || "—"}</td></tr>`;
  }).join("");
  $("#fuentesSources").innerHTML = `<div class="table-wrap"><table><thead><tr><th>Fuente / endpoint</th><th>Estado</th><th>Detalle real</th></tr></thead><tbody>${rows}</tbody></table></div>${errorHtml}`;
}

function renderFuentesObs(payload) {
  if (!payload) {
    $("#fuentesObsSub").textContent = "No disponible";
    $("#fuentesObsBody").innerHTML = `<tr><td colspan="6" class="empty">No se pudieron cargar las observaciones.</td></tr>`;
    return;
  }
  $("#fuentesObsSub").textContent = `${fmtNum(payload.total)} observación(es) normalizada(s) · últimos ${Math.min(payload.limit, payload.items.length)}`;
  if (!payload.items.length) {
    $("#fuentesObsBody").innerHTML = `<tr><td colspan="6"><div class="empty"><b>Sin observaciones todavía.</b>El conector aún no ha sincronizado o está desactivado.</div></td></tr>`;
    return;
  }
  $("#fuentesObsBody").innerHTML = payload.items.map((item) => {
    const rowDate = `${esc(item.observed_date)}${item.observed_hour != null ? ` ${String(item.observed_hour).padStart(2, "0")}:00` : ""}`;
    return `<tr>
      <td><b>${esc(item.station_name)}</b>${item.station_code ? ` <span class="code-pill">${esc(item.station_code)}</span>` : ""}<div class="note">${esc(item.network || "")}</div></td>
      <td>${esc(item.department || "DESCONOCIDO")}${item.district ? `<div class="note">${esc(item.district)}</div>` : ""}</td>
      <td class="nowrap">${rowDate}<div class="note">${esc(item.period_type)}</div></td>
      <td>${esc(item.variable_label)}</td>
      <td class="num">${fmtDec(item.value, 2)}</td>
      <td>${esc(item.unit)}</td>
    </tr>`;
  }).join("");
}

function renderFuentesMonthly(payload) {
  if (!payload) {
    $("#fuentesMonthlySub").textContent = "No disponible";
    $("#fuentesMonthlyBody").innerHTML = `<tr><td colspan="7" class="empty">No se pudieron cargar los agregados mensuales.</td></tr>`;
    return;
  }
  $("#fuentesMonthlySub").textContent = `${fmtNum(payload.total)} agregado(s) por estación · faltantes no se rellenan con 0`;
  if (!payload.items.length) {
    $("#fuentesMonthlyBody").innerHTML = `<tr><td colspan="7"><div class="empty"><b>Sin agregados mensuales todavía.</b>Se calculan cuando hay observaciones válidas en el mes.</div></td></tr>`;
    return;
  }
  $("#fuentesMonthlyBody").innerHTML = payload.items.map((item) => `<tr>
    <td><b>${esc(item.station_name || item.station_id || "—")}</b>${item.station_code ? ` <span class="code-pill">${esc(item.station_code)}</span>` : ""}</td>
    <td>${esc(item.department || "DESCONOCIDO")}</td>
    <td class="nowrap">${String(item.month).padStart(2, "0")}/${item.year}</td>
    <td>${esc(item.variable_label)}</td>
    <td class="num">${fmtDec(item.value, 2)}<div class="note">${esc(item.unit)}</div></td>
    <td class="num">${fmtDec(item.coverage_pct, 1)}%<div class="note">${fmtNum(item.days_covered)}/${fmtNum(item.days_in_month)} días</div></td>
    <td><span class="badge ${item.is_complete ? "ok" : "warn"}">${item.is_complete ? "Completo" : "Incompleto"}</span><div class="note">${fmtNum(item.stations_observed)} estación(es)</div></td>
  </tr>`).join("");
}

function renderFuentesRuns(s) {
  const history = Array.isArray(s.history) ? s.history : [];
  $("#fuentesRunsSub").textContent = history.length
    ? `Últimas ${history.length} corrida(s) persistida(s) · próxima: ${s.next_run ? fmtDate(s.next_run, true) : "auto-run desactivado"}`
    : "Sin corridas persistidas";
  if (!history.length) {
    $("#fuentesRunsBody").innerHTML = `<tr><td colspan="12"><div class="empty"><b>Sin corridas todavía.</b>El auto-run o una sincronización manual crearán el primer registro.</div></td></tr>`;
    return;
  }
  $("#fuentesRunsBody").innerHTML = history.map((run) => `<tr>
    <td class="nowrap">${fmtDate(run.started_at, true)}</td>
    <td><span class="badge info">${esc(run.trigger)}</span></td>
    <td><span class="badge ${run.status === "ok" ? "ok" : run.status === "partial" ? "warn" : run.status === "error" ? "bad" : "info"}">${esc(runStatusLabel(run.status))}</span></td>
    <td class="num">${fmtNum(run.found)}</td>
    <td class="num">${fmtNum(run.new)}</td>
    <td class="num">${fmtNum(run.updated)}</td>
    <td class="num">${fmtNum(run.duplicates)}</td>
    <td class="num">${fmtNum(run.invalid_count)}</td>
    <td class="num">${fmtNum(run.errors_count)}</td>
    <td class="num">${fmtNum(run.retries)}</td>
    <td class="num">${run.duration_ms != null ? (Number(run.duration_ms) / 1000).toFixed(1) + " s" : "—"}</td>
    <td>${esc(run.message || "")}</td>
  </tr>`).join("");
}

function renderFuentesMethodology(body) {
  const s = body.senamhi || {};
  const methodology = s.methodology || {};
  const pages = s.source_pages || {};
  const methodologyHtml = Object.entries(methodology)
    .map(([key, value]) => `<p class="note"><b>${esc(key)}:</b> ${esc(value)}</p>`)
    .join("");
  const pageLinks = Object.entries(pages)
    .map(([key, url]) => {
      const safe = safeHref(url);
      return safe ? `<a class="btn small ghost" href="${esc(safe)}" target="_blank" rel="noopener noreferrer">${esc(key)}</a>` : "";
    })
    .join("");
  const other = [
    ["Papers OA", body.papers ? `${body.papers.latest ? `${body.papers.latest.status}` : "sin corridas"} · habilitado=${body.papers.enabled}` : "—"],
    ["Evidencia", body.evidence ? `${body.evidence.counts?.pendiente || 0} pendientes · ${body.evidence.counts?.aprobado || 0} aprobados · NVIDIA=${body.evidence.enabled}` : "—"],
    ["Radar", body.radar ? `activo=${body.radar.enabled} · corre=${body.radar.running} · cada ${body.radar.interval_minutes} min` : "—"],
    ["Modelo", body.model ? `disponible=${body.model.available} · corre=${body.model.running} · autopromote=${body.model.autopromote}` : "—"],
    ["Datasets manuales", body.datasets ? `${fmtNum(body.datasets.count)} conjunto(s) · ${fmtNum(body.datasets.observations)} fila(s) de observaciones` : "—"],
  ].map(([label, value]) => `<div><span>${esc(label)}</span><b>${esc(value)}</b></div>`).join("");
  $("#fuentesMethodology").innerHTML = `
    <p class="note"><b>Reglas del conector:</b> solo URLs oficiales de www.senamhi.gob.pe, User-Agent identificable, límites de tasa, timeouts y reintentos con backoff/Retry-After; sin seguir redirecciones fuera del dominio, sin login/captchas/paywalls y sin descargar imágenes de mapas. El crudo se conserva comprimido con SHA-256. Los valores inválidos o faltantes (p. ej. -999) se descartan y se cuentan; nunca se convierten en 0. Si no hay mapeo territorial riguroso, el departamento queda DESCONOCIDO. Esta capa no cambia los umbrales 20/10, el índice ni el modelo.</p>
    <div class="mini-list mt">${other}</div>
    <div class="actions mt">${pageLinks}</div>
    <div class="mt">${methodologyHtml}</div>
    <p class="note mt"><b>Render free:</b> el servicio duerme por inactividad y el disco es efímero; las tablas SENAMHI pueden perderse al reiniciar. Al arrancar/despertar, el planificador revisa si toca sincronizar y ejecuta en el servidor sin depender del navegador.</p>`;
}

async function syncSenamhiNow() {
  const button = $("#senamhiSync");
  if (!button) return;
  button.disabled = true;
  button.textContent = "Iniciando…";
  try {
    const result = await api("/senamhi/sync", { method: "POST" });
    toast(result.message || "Sincronización SENAMHI iniciada en segundo plano.", "ok");
    await loadFuentes({ silent: true });
  } catch (error) {
    if (error.status === 409) toast("Ya hay una sincronización SENAMHI en curso. Se mostrará el avance al terminar.", "bad");
    else if (error.status === 503) toast("El conector SENAMHI está desactivado o falta httpx en el servidor.", "bad");
    else if (error.status === 403) toast("Tu rol no permite sincronizar fuentes.", "bad");
    else toast(error.message, "bad");
    button.disabled = false;
    button.textContent = "Sincronizar SENAMHI";
  }
}

/* -------------------------------------------------------------------- radar */
function stopRadarPolling() {
  if (state.radarTimer) {
    clearTimeout(state.radarTimer);
    state.radarTimer = null;
  }
  state.radarPollInFlight = false;
}

function scheduleRadarPolling(delay = 4000) {
  if (state.page !== "radar" || state.radarTimer) return;
  state.radarTimer = setTimeout(async () => {
    state.radarTimer = null;
    if (state.page !== "radar") return;
    if (state.radarPollInFlight) {
      scheduleRadarPolling(delay);
      return;
    }
    state.radarPollInFlight = true;
    try {
      await loadRadar({ silent: true });
    } finally {
      state.radarPollInFlight = false;
    }
  }, delay);
}

async function renderRadar() {
  const canManage = state.user.role !== "lector";
  $("#page").innerHTML = `
    <div class="page-head">
      <div><h2>Radar de evidencia</h2>
      <p>Búsqueda autónoma de estudios y noticias sobre salud territorial. El bot consulta fuentes públicas con temas predefinidos y guarda automáticamente sus hallazgos en Documentos para revisión humana.</p></div>
      <div class="actions">${canManage ? `<button class="btn primary" id="radarRun" type="button">Ejecutar ahora</button>` : ""}</div>
    </div>
    <div id="radarStatus"><div class="card"><div class="card-body"><div class="empty">Cargando estado del bot…</div></div></div></div>
    <div class="banner radar-banner"><div class="b-ico">i</div><div><b>El bot guarda solo sus hallazgos en Documentos.</b>Los resúmenes son automáticos y requieren revisión humana. No modifican el modelo, el índice ni los datos del dashboard.</div></div>
    <section class="card">
      <div class="card-head">
        <div><h3>Hallazgos</h3><div class="sub" id="radarCount">—</div></div>
        <input class="search" id="radarSearch" placeholder="Buscar por título, tema o hallazgo…" value="${esc(state.radarQuery)}">
      </div>
      <div class="radar-filterbar">
        <div class="radar-seg" id="radarFilters" role="group" aria-label="Filtrar hallazgos">
          <button type="button" data-radar-filter="" class="active">Todos <span id="radarTabAll">0</span></button>
          <button type="button" data-radar-filter="nuevo">Nuevos <span id="radarTabNuevo">0</span></button>
          <button type="button" data-radar-filter="guardado">Guardados <span id="radarTabGuardado">0</span></button>
          <button type="button" data-radar-filter="descartado">Descartados <span id="radarTabDescartado">0</span></button>
        </div>
      </div>
      <div class="card-body"><div id="radarList" class="radar-list"><div class="empty">Cargando hallazgos…</div></div></div>
    </section>`;

  $$("[data-radar-filter]").forEach((button) => {
    button.classList.toggle("active", button.dataset.radarFilter === state.radarFilter);
    button.onclick = () => {
      state.radarFilter = button.dataset.radarFilter;
      $$("[data-radar-filter]").forEach((b) => b.classList.toggle("active", b === button));
      loadRadar();
    };
  });
  $("#radarSearch").oninput = (event) => {
    state.radarQuery = event.target.value;
    clearTimeout(window._radarSearchTimer);
    window._radarSearchTimer = setTimeout(() => loadRadar(), 300);
  };
  const runButton = $("#radarRun");
  if (runButton) runButton.onclick = runRadarNow;
  await loadRadar();
}

async function loadRadar({ silent = false } = {}) {
  if (state.page !== "radar") return;
  try {
    const status = await api("/bot/status");
    state.radarStatus = status;
    const params = new URLSearchParams();
    if (state.radarFilter) params.set("status", state.radarFilter);
    if (state.radarQuery.trim()) params.set("search", state.radarQuery.trim());
    params.set("limit", "60");
    const data = await api("/bot/findings?" + params.toString());
    state.radarFindings = data.items;
    if (state.page !== "radar") return;
    renderRadarStatus(status, data.counts);
    renderRadarFindings(data.items, data.count, data.counts);
    scheduleRadarPolling(status.running ? 4000 : 20000);
  } catch (error) {
    if (state.page !== "radar") return;
    stopRadarPolling();
    if (!silent) {
      $("#radarStatus").innerHTML = `<div class="banner warn"><div class="b-ico">!</div><div><b>No se pudo consultar el radar.</b>${esc(error.message)}</div></div>`;
      $("#radarList").innerHTML = `<div class="empty">${esc(error.message)}</div>`;
    } else {
      toast(error.message, "bad");
    }
  }
}

function renderRadarStatus(status, counts) {
  const last = status.last_run;
  const running = Boolean(status.running);
  const enabled = Boolean(status.enabled);
  const stateBadge = running
    ? `<span class="badge info">Buscando…</span>`
    : enabled
      ? `<span class="badge ok">Activo</span>`
      : `<span class="badge warn">Desactivado</span>`;
  const lastText = last
    ? `${fmtDate(last.started_at, true)} · ${runStatusLabel(last.status)}`
    : "Sin ejecuciones todavía";
  const lastDetail = last
    ? `${fmtNum(last.found)} encontrados · ${fmtNum(last.new_count)} nuevos · ${fmtNum(last.errors_count)} errores`
    : "La primera búsqueda se lanzará automáticamente.";
  const nextText = status.next_run ? fmtDate(status.next_run, true) : "Sin programación automática";
  const intervalMins = Number(status.interval_minutes ?? Math.round((status.interval_hours || 1) * 60));
  const intervalText = intervalMins >= 60 && intervalMins % 60 === 0
    ? `${intervalMins / 60} h`
    : `${intervalMins} min`;
  const message = last && last.message ? `<p class="note mt">${esc(last.message)}</p>` : "";
  const disabledNote = enabled
    ? ""
    : `<p class="note mt">El bot está desactivado por configuración. Los hallazgos existentes siguen disponibles para revisión.</p>`;
  $("#radarStatus").innerHTML = `
    <section class="card radar-status">
      <div class="card-head">
        <div><h3>Búsqueda autónoma de evidencia</h3>
          <div class="sub">El bot busca cada ${intervalText} sin instrucciones. También puedes ejecutarlo manualmente.</div></div>
        ${stateBadge}
      </div>
      <div class="card-body">
        <div class="radar-stat-grid">
          <div><small>Modelo de resumen</small><b>${esc(status.model)}</b></div>
          <div><small>Último run</small><b>${esc(lastText)}</b><span>${esc(lastDetail)}</span></div>
          <div><small>Próximo run</small><b>${esc(nextText)}</b></div>
          <div><small>Hallazgos</small><b>${fmtNum(counts.nuevo)} nuevos · ${fmtNum(counts.guardado)} en Documentos</b><span>${fmtNum(counts.descartado)} descartados</span></div>
        </div>
        ${message}
        ${disabledNote}
      </div>
    </section>`;
  const button = $("#radarRun");
  if (button) {
    button.disabled = running || !enabled;
    button.textContent = running ? "Buscando…" : enabled ? "Ejecutar ahora" : "Bot desactivado";
    button.title = enabled ? "" : "Activa OBS_BOT_ENABLED para ejecutar el bot.";
  }
  $("#radarTabAll").textContent = fmtNum(counts.nuevo + counts.guardado + counts.descartado);
  $("#radarTabNuevo").textContent = fmtNum(counts.nuevo);
  $("#radarTabGuardado").textContent = fmtNum(counts.guardado);
  $("#radarTabDescartado").textContent = fmtNum(counts.descartado);
}

function radarFindingCard(finding) {
  const canManage = state.user.role !== "lector";
  const relevance = Math.max(0, Math.min(100, Number(finding.relevance) || 0));
  const relevanceClass = relevance >= 70 ? "high" : relevance >= 40 ? "mid" : "low";
  const href = safeHref(finding.url);
  const title = href
    ? `<a href="${esc(href)}" target="_blank" rel="noopener noreferrer">${esc(finding.title)}</a>`
    : esc(finding.title);
  const tags = [finding.topic, finding.territory, finding.evidence_type]
    .filter(Boolean)
    .map((tag) => `<span class="radar-tag">${esc(tag)}</span>`)
    .join("");
  const actions = canManage
    ? `<div class="radar-actions">
        ${finding.status === "nuevo" ? `<button class="btn small" type="button" data-radar-save="${esc(finding.id)}">Guardar</button>` : ""}
        ${finding.status !== "descartado" ? `<button class="btn small danger" type="button" data-radar-dismiss="${esc(finding.id)}">Descartar</button>` : ""}
      </div>`
    : "";
  return `<article class="radar-finding ${finding.status === "descartado" ? "is-dismissed" : ""}">
    <div class="radar-finding-top">
      <div class="radar-source">
        <span class="badge info">${esc(sourceLabel(finding.source))}</span>
        <span class="radar-date">${esc(finding.published || fmtDate(finding.created_at))}</span>
      </div>
      <div class="radar-relevance ${relevanceClass}" title="Relevancia estimada para salud territorial">
        <b>${relevance}</b><small>/100</small>
      </div>
    </div>
    <h4 class="radar-title">${title}</h4>
    <p class="radar-summary">${esc(finding.summary)}</p>
    ${finding.key_finding ? `<p class="radar-key"><b>Hallazgo clave:</b> ${esc(finding.key_finding)}</p>` : ""}
    ${finding.caveat ? `<p class="radar-caveat"><b>Caveat:</b> ${esc(finding.caveat)}</p>` : ""}
    <div class="radar-meta">
      ${tags}
      <span class="radar-auto">Resumen automático · revisar</span>
      <span class="badge ${finding.status === "guardado" ? "ok" : finding.status === "descartado" ? "bad" : "warn"}">${esc(findingStatusLabel(finding.status))}</span>
    </div>
    ${actions}
  </article>`;
}

function renderRadarFindings(items, total, counts) {
  $("#radarCount").textContent = `${fmtNum(total)} hallazgo(s)${state.radarFilter ? " con este filtro" : ""} · ${fmtNum(counts.nuevo)} nuevos por revisar`;
  if (!items.length) {
    $("#radarList").innerHTML = `<div class="empty"><b>No hay hallazgos que mostrar.</b>${state.radarQuery ? "Prueba con otra búsqueda." : "Ejecuta el bot o espera la próxima búsqueda automática."}</div>`;
    return;
  }
  $("#radarList").innerHTML = items.map(radarFindingCard).join("");
  $$("[data-radar-save]", $("#radarList")).forEach((button) => {
    button.onclick = () => setRadarFindingStatus(button.dataset.radarSave, "guardado");
  });
  $$("[data-radar-dismiss]", $("#radarList")).forEach((button) => {
    button.onclick = () => setRadarFindingStatus(button.dataset.radarDismiss, "descartado");
  });
}

async function setRadarFindingStatus(id, status) {
  try {
    await api(`/bot/findings/${id}`, { method: "PATCH", body: { status } });
    toast(status === "guardado" ? "Hallazgo guardado en Documentos." : "Hallazgo descartado.", "ok");
    await loadRadar({ silent: true });
  } catch (error) {
    toast(error.message, "bad");
  }
}

async function runRadarNow() {
  const button = $("#radarRun");
  if (!button) return;
  button.disabled = true;
  button.textContent = "Iniciando…";
  try {
    await api("/bot/run", { method: "POST" });
    toast("Búsqueda iniciada. Puede tardar uno o dos minutos.", "ok");
    await loadRadar();
  } catch (error) {
    toast(error.message, "bad");
    button.disabled = false;
    button.textContent = "Ejecutar ahora";
  }
}

/* ------------------------------------------------------------------ usuarios */
async function renderUsuarios() {
  const data = await api("/users");
  $("#page").innerHTML = `
    <div class="page-head"><div><h2>Usuarios y roles</h2><p>Administra quién puede leer, cargar datos o gestionar el espacio. Los cambios quedan auditados.</p></div></div>
    <section class="card mb"><div class="card-head"><div><h3>Crear usuario</h3><div class="sub">La contraseña debe tener al menos 8 caracteres.</div></div></div><div class="card-body">
      <form id="userForm" class="form-grid">
        <label>Nombre<input name="name" required placeholder="Nombre completo"></label>
        <label>Correo<input name="email" type="email" required placeholder="nombre@institucion.gob.pe"></label>
        <label>Contraseña<input name="password" type="password" minlength="8" required autocomplete="new-password"></label>
        <label>Rol<select name="role"><option value="lector">Lector</option><option value="analista">Analista</option><option value="admin">Administrador</option></select></label>
        <div class="full actions"><button class="btn primary" type="submit">Crear usuario</button></div>
      </form></div></section>
    <section class="card"><div class="card-head"><div><h3>Usuarios</h3><div class="sub" id="usersCount">—</div></div></div>
      <div class="table-wrap"><table><thead><tr><th>Nombre</th><th>Correo</th><th>Rol</th><th>Estado</th><th>Último acceso</th><th></th></tr></thead><tbody id="usersBody">${data.items.map(userRow).join("")}</tbody></table></div>
    </section>`;
  $("#usersCount").textContent = `${data.items.length} usuario(s)`;
  bindUserRows(data.items);
  $("#userForm").onsubmit = async (event) => {
    event.preventDefault();
    const fd = new FormData(event.target);
    try {
      await api("/users", { method: "POST", body: Object.fromEntries(fd.entries()) });
      toast("Usuario creado.", "ok");
      await renderUsuarios(); await refreshStats();
    } catch (err) { toast(err.message, "bad"); }
  };
}
function userRow(u) {
  return `<tr>
    <td><b>${esc(u.name)}</b>${u.id === state.user.id ? ` <span class="badge info">tú</span>` : ""}</td>
    <td>${esc(u.email)}</td>
    <td><select class="user-role" data-user-role="${u.id}" ${u.id === state.user.id ? "disabled" : ""}>
      ${["lector", "analista", "admin"].map((r) => `<option value="${r}" ${u.role === r ? "selected" : ""}>${roleLabel(r)}</option>`).join("")}
    </select></td>
    <td><span class="badge ${u.active ? "ok" : "bad"}">${u.active ? "Activo" : "Inactivo"}</span></td>
    <td>${fmtDate(u.last_login, true)}</td>
    <td><div class="actions">
      ${u.id !== state.user.id ? `<button class="btn small" data-user-toggle="${u.id}" data-active="${u.active ? "1" : "0"}">${u.active ? "Desactivar" : "Activar"}</button><button class="btn small danger" data-user-del="${u.id}">Eliminar</button>` : ""}
    </div></td></tr>`;
}
function bindUserRows(items) {
  $$("[data-user-role]").forEach((select) => {
    select.onchange = async () => {
      try { await api(`/users/${select.dataset.userRole}`, { method: "PATCH", body: { role: select.value } }); toast("Rol actualizado.", "ok"); await renderUsuarios(); }
      catch (err) { toast(err.message, "bad"); await renderUsuarios(); }
    };
  });
  $$("[data-user-toggle]").forEach((button) => {
    button.onclick = async () => {
      try { await api(`/users/${button.dataset.userToggle}`, { method: "PATCH", body: { active: button.dataset.active !== "1" } }); toast("Estado actualizado.", "ok"); await renderUsuarios(); }
      catch (err) { toast(err.message, "bad"); }
    };
  });
  $$("[data-user-del]").forEach((button) => {
    button.onclick = async () => {
      if (!confirm("¿Eliminar este usuario? Si tiene registros, se desactivará para conservar la trazabilidad.")) return;
      try { const r = await api(`/users/${button.dataset.userDel}`, { method: "DELETE" }); toast(r.message || "Usuario eliminado.", "ok"); await renderUsuarios(); await refreshStats(); }
      catch (err) { toast(err.message, "bad"); }
    };
  });
}

/* ---------------------------------------------------------------- auditoría */
async function renderAuditoria() {
  const data = await api("/audit");
  $("#page").innerHTML = `<div class="page-head"><div><h2>Auditoría</h2><p>Registro de accesos y cambios administrativos. Solo el rol administrador puede consultarlo.</p></div></div>
    <section class="card"><div class="card-head"><div><h3>Últimos eventos</h3><div class="sub">${data.items.length} registro(s)</div></div></div>
    <div class="table-wrap"><table><thead><tr><th>Fecha</th><th>Usuario</th><th>Acción</th><th>Entidad</th><th>Detalle</th><th>IP</th></tr></thead><tbody>
    ${data.items.length ? data.items.map((a) => `<tr><td class="nowrap">${fmtDate(a.created_at, true)}</td><td>${esc(a.user_name || a.user_email || "—")}</td><td><span class="badge info">${esc(a.action)}</span></td><td>${esc(a.entity || "—")}</td><td>${esc(a.detail || "")}</td><td class="code-pill">${esc(a.ip || "—")}</td></tr>`).join("") : `<tr><td colspan="6" class="empty">Sin eventos.</td></tr>`}
    </tbody></table></div></section>`;
}

/* -------------------------------------------------------------------- modal */
function openModal(title, body, footer = "") {
  $("#modalTitle").textContent = title;
  $("#modalBody").innerHTML = body;
  $("#modalFoot").innerHTML = footer;
  $("#modal").classList.add("open");
  $("#modal").setAttribute("aria-hidden", "false");
  document.body.style.overflow = "hidden";
}
function setModalBody(body) { $("#modalBody").innerHTML = body; }
function closeModal() {
  $("#modal").classList.remove("open");
  $("#modal").setAttribute("aria-hidden", "true");
  document.body.style.overflow = "";
}
$("#modal").addEventListener("click", (event) => { if (event.target.id === "modal") closeModal(); });
$$("[data-close]").forEach((b) => b.addEventListener("click", closeModal));
document.addEventListener("keydown", (event) => { if (event.key === "Escape") closeModal(); });

function openPasswordModal() {
  openModal("Cambiar contraseña", `<form id="pwdForm">
    <label>Contraseña actual<input name="current" type="password" required autocomplete="current-password"></label>
    <label>Nueva contraseña<input name="next" type="password" minlength="8" required autocomplete="new-password"></label>
    <label>Repetir nueva contraseña<input name="repeat" type="password" minlength="8" required autocomplete="new-password"></label>
    <p class="note">Al cambiarla se cerrarán todas tus sesiones, incluida esta.</p>
  </form>`, `<button class="btn ghost" type="button" data-close>Cancelar</button><button class="btn primary" id="pwdSave" type="button">Guardar</button>`);
  $$("[data-close]", $("#modalFoot")).forEach((b) => b.onclick = closeModal);
  $("#pwdSave").onclick = async () => {
    const form = $("#pwdForm");
    const values = new FormData(form);
    if (values.get("next") !== values.get("repeat")) return toast("Las contraseñas nuevas no coinciden.", "bad");
    try {
      await api("/auth/change-password", { method: "POST", body: { current_password: values.get("current"), new_password: values.get("next") } });
      closeModal();
      sessionStorage.removeItem(TOKEN_KEY); state.token = ""; state.user = null;
      toast("Contraseña cambiada. Inicia sesión de nuevo.", "ok");
      showLogin("Contraseña actualizada. Inicia sesión con la nueva contraseña.");
    } catch (err) { toast(err.message, "bad"); }
  };
}

/* ------------------------------------------------------------------- inicio */
bootstrap();
