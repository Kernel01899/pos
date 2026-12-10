// Consola del creador: negocios, planes y estado. Sin acceso al detalle de ventas.
const esc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);
const money = (n) => Number(n).toLocaleString("es-PR", { style: "currency", currency: "USD" });
const when = (iso) => (iso ? new Date(iso + "Z").toLocaleString("es-PR", { dateStyle: "short", timeStyle: "short" }) : "—");

function showError(err) {
  const box = document.getElementById("error-banner");
  box.textContent = err.message || String(err);
  box.hidden = false;
  setTimeout(() => (box.hidden = true), 6000);
}

async function api(path, opts = {}) {
  const res = await fetch(path, { headers: { "Content-Type": "application/json" }, ...opts });
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) window.location.href = "/login";
  if (!res.ok) throw new Error(data.error || `Error del servidor (${res.status})`);
  return data;
}

async function load() {
  const negocios = await api("/api/consola/negocios");
  const tbody = document.querySelector("#negocios-table tbody");
  tbody.innerHTML = "";
  negocios.forEach((n) => {
    const tr = document.createElement("tr");
    const next = n.estado === "suspendido" ? "activo" : "suspendido";
    tr.innerHTML = `<td>${n.id}</td><td>${esc(n.nombre)}</td><td>${esc(n.plan)}</td>
      <td class="estado-${esc(n.estado)}">${esc(n.estado)}</td><td>${n.usuarios}</td>
      <td>${n.ventas_30d}</td><td>${money(n.total_30d)}</td><td>${when(n.ultima_venta)}</td>
      <td><button class="btn btn-ghost btn-small">${next === "activo" ? "Reactivar" : "Suspender"}</button></td>`;
    tr.querySelector("button").addEventListener("click", async () => {
      if (next === "suspendido" && !confirm(`¿Suspender "${n.nombre}"? Sus usuarios no podrán entrar.`)) return;
      try {
        await api(`/api/consola/negocios/${n.id}`, { method: "PUT", body: JSON.stringify({ estado: next }) });
        await load();
      } catch (err) {
        showError(err);
      }
    });
    tbody.appendChild(tr);
  });
}

document.getElementById("nuevo-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/api/consola/negocios", {
      method: "POST",
      body: JSON.stringify({
        nombre: f.nombre.value, dueno: f.dueno.value, clave: f.clave.value, plan: f.plan.value, ejemplo: f.ejemplo.checked,
      }),
    });
    f.reset();
    await load();
  } catch (err) {
    showError(err);
  }
});

document.getElementById("logout-btn").addEventListener("click", async () => {
  await api("/api/logout", { method: "POST", body: "{}" }).catch(() => {});
  window.location.href = "/login";
});

api("/api/me").then((me) => (document.getElementById("current-user").textContent = `${me.username} (creador)`));
load().catch(showError);
