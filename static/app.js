const state = {
  products: [],
  cart: {}, // product_id -> quantity
  config: { role: "dueno", ath_enabled: false },
  online: navigator.onLine,
};

const PENDING_KEY = "kaja_pending_sales";
const PRODUCTS_KEY = "kaja_products_cache";

// ---------------------------------------------------------------- Tabs
document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
    if (btn.dataset.tab === "inventario") loadInventoryTable().catch(showError);
    if (btn.dataset.tab === "reportes") loadReports().catch(showError);
    if (btn.dataset.tab === "admin") loadAdmin().catch(showError);
  });
});

// ------------------------------------------------------------- Helpers
const money = (n) => `$${Number(n).toFixed(2)}`;

// Escapa texto antes de insertarlo como HTML (evita XSS con nombres de productos).
const esc = (v) =>
  String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[c]);

const PAYMENT_LABELS = { ath_movil: "ATH Móvil", tarjeta: "Tarjeta", efectivo: "Efectivo" };
const paymentLabel = (m) => PAYMENT_LABELS[m] || m;

// Mismo cálculo que el servidor: centavos enteros, IVU por tasa, redondeo half-up.
const toCents = (n) => Math.round(Number((Number(n) * 100).toFixed(6)));
const taxCents = (cents, rate) => Math.round(Number((cents * rate).toFixed(6)));

// Aviso visible cuando algo falla (en vez de quedarse la pantalla en blanco).
function showError(err) {
  const box = document.getElementById("error-banner");
  box.textContent = err.message || String(err);
  box.hidden = false;
  clearTimeout(showError.timer);
  showError.timer = setTimeout(() => (box.hidden = true), 6000);
}

async function api(path, opts = {}) {
  let res;
  try {
    res = await fetch(path, {
      headers: { "Content-Type": "application/json" },
      ...opts,
    });
  } catch (_e) {
    // fetch solo falla así cuando no hay red (apagón, wifi caído, servidor apagado).
    setOnline(false);
    const err = new Error("Sin conexión con el servidor");
    err.offline = true;
    throw err;
  }
  setOnline(true);
  const data = await res.json().catch(() => ({}));
  if (res.status === 401) {
    // La sesión venció o se cerró desde Admin: volver a entrar.
    window.location.href = "/login";
  }
  if (!res.ok) {
    const err = new Error(data.error || `Error del servidor (${res.status})`);
    err.status = res.status;
    throw err;
  }
  return data;
}

// ------------------------------------------------------------ Sin conexión
// Las ventas en efectivo hechas sin conexión se guardan en este navegador y
// se envían solas cuando vuelve la conexión.
const uuid = () =>
  crypto.randomUUID
    ? crypto.randomUUID()
    : "10000000-1000-4000-8000-100000000000".replace(/[018]/g, (c) =>
        (c ^ (crypto.getRandomValues(new Uint8Array(1))[0] & (15 >> (c / 4)))).toString(16)
      );

const readPending = () => JSON.parse(localStorage.getItem(PENDING_KEY) || "[]");
const writePending = (list) => localStorage.setItem(PENDING_KEY, JSON.stringify(list));

function setOnline(value) {
  if (state.online === value) return;
  state.online = value;
  renderConnection();
  if (value) syncPending();
}

function renderConnection() {
  const pending = readPending();
  const failed = pending.filter((p) => p.error);
  const bar = document.getElementById("offline-banner");
  if (state.online && pending.length === 0) {
    bar.hidden = true;
    return;
  }
  bar.hidden = false;
  let text = state.online ? "Conectado" : "Sin conexión: solo ventas en efectivo";
  if (pending.length) text += ` · ${pending.length} venta(s) pendientes de enviar`;
  if (failed.length) text += ` · ${failed.length} con error: ${failed[0].error}`;
  bar.textContent = text;
  bar.classList.toggle("is-offline", !state.online);
}

let syncing = false;
async function syncPending() {
  if (syncing) return;
  syncing = true;
  try {
    for (const sale of readPending()) {
      if (sale.error) continue;
      // Una venta guardada por otro negocio en este mismo equipo no se manda aquí.
      if (sale.negocio_id && sale.negocio_id !== state.config.negocio_id) continue;
      try {
        await api("/api/sales/offline", { method: "POST", body: JSON.stringify(sale) });
        writePending(readPending().filter((p) => p.client_id !== sale.client_id));
      } catch (err) {
        if (err.offline || err.status === 401) break; // se reintenta luego
        // El servidor la rechazó: se queda marcada para que el dueño la vea.
        writePending(readPending().map((p) => (p.client_id === sale.client_id ? { ...p, error: err.message } : p)));
      }
    }
    if (state.online) await loadProducts();
  } catch (_e) {
    /* reintento en la próxima vuelta */
  } finally {
    syncing = false;
    renderConnection();
  }
}

function saveOfflineSale(items) {
  const totals = cartTotals();
  const sale = {
    client_id: uuid(),
    negocio_id: state.config.negocio_id,
    created_at: new Date().toISOString(),
    payment_method: "efectivo",
    items,
    total: totals.total / 100,
  };
  writePending([...readPending(), sale]);
  // Bajar el stock local para no vender lo que ya no hay.
  items.forEach((it) => {
    const p = state.products.find((x) => x.id === it.product_id);
    if (p) p.stock -= it.quantity;
  });
  localStorage.setItem(PRODUCTS_KEY, JSON.stringify(state.products));
  return sale;
}

window.addEventListener("online", () => syncPending());
window.addEventListener("offline", () => setOnline(false));
setInterval(() => {
  if (readPending().some((p) => !p.error)) syncPending();
}, 30000);

if ("serviceWorker" in navigator) {
  navigator.serviceWorker.register("/sw.js").catch(() => {
    /* sin HTTPS no hay service worker; la cola de ventas sigue funcionando */
  });
}

// ------------------------------------------------------------ Productos
async function loadProducts() {
  try {
    state.products = await api("/api/products");
    localStorage.setItem(PRODUCTS_KEY, JSON.stringify(state.products));
  } catch (err) {
    const cached = localStorage.getItem(PRODUCTS_KEY);
    if (!err.offline || !cached) throw err;
    state.products = JSON.parse(cached); // catálogo guardado para vender sin conexión
  }
  // Quitar del carrito productos que ya no existen o cantidades sin stock.
  Object.keys(state.cart).forEach((pid) => {
    const p = state.products.find((x) => x.id === Number(pid));
    if (!p || p.stock <= 0) delete state.cart[pid];
    else if (state.cart[pid] > p.stock) state.cart[pid] = p.stock;
  });
  renderProductGrid();
  renderCart();
}

function renderProductGrid() {
  const grid = document.getElementById("product-grid");
  grid.innerHTML = "";
  state.products.forEach((p) => {
    const tile = document.createElement("div");
    tile.className = "product-tile" + (p.stock <= 0 ? " out" : "");
    tile.innerHTML = `
      <div class="name">${esc(p.name)}</div>
      <div class="price">${money(p.price)}</div>
      <div class="stock">${p.stock > 0 ? `${esc(p.stock)} disp.` : "Agotado"}</div>
    `;
    if (p.stock > 0) {
      tile.addEventListener("click", () => addToCart(p.id));
    }
    grid.appendChild(tile);
  });
}

// ----------------------------------------------------------------- Carrito
function addToCart(productId) {
  const product = state.products.find((p) => p.id === productId);
  const inCart = state.cart[productId] || 0;
  if (!product || inCart + 1 > product.stock) return;
  state.cart[productId] = inCart + 1;
  renderCart();
}

function changeQty(productId, delta) {
  const product = state.products.find((p) => p.id === productId);
  const current = state.cart[productId] || 0;
  const next = current + delta;
  if (!product || next <= 0) {
    delete state.cart[productId];
  } else if (next <= product.stock) {
    state.cart[productId] = next;
  }
  renderCart();
}

function cartTotals() {
  let subtotal = 0;
  const byRate = {};
  Object.entries(state.cart).forEach(([pid, qty]) => {
    const product = state.products.find((p) => p.id === Number(pid));
    if (!product) return;
    const lineCents = toCents(product.price) * qty;
    subtotal += lineCents;
    byRate[product.ivu_rate] = (byRate[product.ivu_rate] || 0) + lineCents;
  });
  const ivu = Object.entries(byRate).reduce((sum, [rate, cents]) => sum + taxCents(cents, Number(rate)), 0);
  return { subtotal, ivu, total: subtotal + ivu };
}

function renderCart() {
  const container = document.getElementById("cart-items");
  container.innerHTML = "";

  Object.entries(state.cart).forEach(([pid, qty]) => {
    const product = state.products.find((p) => p.id === Number(pid));
    if (!product) return;
    const lineCents = toCents(product.price) * qty;

    const line = document.createElement("div");
    line.className = "cart-line";
    line.innerHTML = `
      <span>${esc(product.name)}</span>
      <span class="qty-controls">
        <button data-action="minus">−</button>
        <strong class="qty">${qty}</strong>
        <button data-action="plus">+</button>
      </span>
      <span>${money(lineCents / 100)}</span>
    `;
    line.querySelector('[data-action="minus"]').addEventListener("click", () => changeQty(product.id, -1));
    line.querySelector('[data-action="plus"]').addEventListener("click", () => changeQty(product.id, 1));
    container.appendChild(line);
  });

  const totals = cartTotals();
  document.getElementById("cart-subtotal").textContent = money(totals.subtotal / 100);
  document.getElementById("cart-ivu").textContent = money(totals.ivu / 100);
  document.getElementById("cart-total").textContent = money(totals.total / 100);
  document.getElementById("checkout-btn").disabled = Object.keys(state.cart).length === 0;
}

function showSaleResult(sale) {
  let html = `
    <div class="receipt">
      <div>Venta #${esc(sale.id)} — ${money(sale.total)} total (IVU ${money(sale.ivu)})</div>
  `;
  if (sale.payment_method === "ath_movil") {
    const simulated = String(sale.ath_reference || "").startsWith("ATH-SIM-");
    html += `<div>${simulated ? "Cobro simulado vía ATH Móvil" : "Pagado con ATH Móvil"}. Referencia:<code>${esc(sale.ath_reference)}</code></div>`;
  } else {
    html += `<div>Método: ${esc(paymentLabel(sale.payment_method))}</div>`;
  }
  (sale.warnings || []).forEach((w) => (html += `<div class="error-text">${esc(w)}</div>`));
  html += `<div><a href="/recibo/${encodeURIComponent(sale.id)}" target="_blank" rel="noopener">Ver / imprimir recibo</a></div>`;
  html += `</div>`;
  document.getElementById("checkout-result").innerHTML = html;
}

async function finishSale() {
  state.cart = {};
  await loadProducts();
}

// Cobro real con ATH Móvil: el cliente acepta en su teléfono y aquí se espera.
async function chargeWithATH(items) {
  const resultBox = document.getElementById("checkout-result");
  const phone = document.getElementById("ath-phone").value;
  const payment = await api("/api/ath/payments", { method: "POST", body: JSON.stringify({ items, phone }) });
  resultBox.innerHTML = `
    <div class="receipt">
      <div>Cobro de ${money(payment.total)} enviado a ATH Móvil.</div>
      <div>Esperando que el cliente lo acepte en su teléfono…</div>
      <button type="button" class="btn btn-ghost" id="ath-cancel">Cancelar cobro</button>
    </div>`;
  let cancelled = false;
  document.getElementById("ath-cancel").addEventListener("click", async () => {
    cancelled = true;
    try {
      await api(`/api/ath/payments/${payment.id}/cancel`, { method: "POST", body: "{}" });
      resultBox.innerHTML = `<div class="error-text">Cobro cancelado.</div>`;
    } catch (err) {
      showError(err);
    }
  });

  const deadline = Date.now() + 11 * 60 * 1000;
  while (!cancelled && Date.now() < deadline) {
    await new Promise((r) => setTimeout(r, 3000));
    if (cancelled) return;
    let st;
    try {
      st = await api(`/api/ath/payments/${payment.id}`);
    } catch (err) {
      if (err.offline) continue;
      throw err;
    }
    if (st.status === "COMPLETED") {
      showSaleResult(st.sale);
      await finishSale();
      return;
    }
    if (st.status === "CANCEL" || st.status === "FAILED") {
      resultBox.innerHTML = `<div class="error-text">${esc(st.message || "El cobro no se completó.")}</div>`;
      return;
    }
  }
  if (!cancelled) resultBox.innerHTML = `<div class="error-text">El cobro expiró sin respuesta del cliente.</div>`;
}

document.getElementById("checkout-btn").addEventListener("click", async () => {
  const items = Object.entries(state.cart).map(([pid, qty]) => ({
    product_id: Number(pid),
    quantity: qty,
  }));
  const paymentMethod = document.querySelector('input[name="payment"]:checked').value;
  const resultBox = document.getElementById("checkout-result");
  const btn = document.getElementById("checkout-btn");
  resultBox.innerHTML = "";
  btn.disabled = true;

  try {
    if (paymentMethod === "ath_movil" && state.config.ath_enabled) {
      await chargeWithATH(items);
      return;
    }
    const sale = await api("/api/sales", {
      method: "POST",
      body: JSON.stringify({ items, payment_method: paymentMethod }),
    });
    showSaleResult(sale);
    await finishSale();
  } catch (err) {
    if (err.offline && paymentMethod === "efectivo") {
      const sale = saveOfflineSale(items);
      resultBox.innerHTML = `<div class="receipt">Venta de ${money(sale.total)} en efectivo guardada <strong>sin conexión</strong>. Se enviará sola cuando vuelva la conexión.</div>`;
      state.cart = {};
      renderProductGrid();
      renderCart();
      renderConnection();
    } else if (err.offline) {
      resultBox.innerHTML = `<div class="error-text">Sin conexión: cobra en efectivo o espera a que vuelva la conexión.</div>`;
    } else {
      resultBox.innerHTML = `<div class="error-text">${esc(err.message)}</div>`;
    }
  } finally {
    btn.disabled = Object.keys(state.cart).length === 0;
  }
});

// --------------------------------------------------------------- Inventario
async function loadInventoryTable() {
  const products = await api("/api/products");
  state.products = products;
  const tbody = document.querySelector("#inventory-table tbody");
  tbody.innerHTML = "";
  products.forEach((p) => {
    const tr = document.createElement("tr");
    if (p.stock <= p.low_stock_threshold) tr.classList.add("low");
    tr.innerHTML = `
      <td>${esc(p.name)}</td>
      <td>${esc(p.category)}</td>
      <td>${money(p.price)}</td>
      <td>${(p.ivu_rate * 100).toFixed(1)}%</td>
      <td>${esc(p.stock)}</td>
      <td>
        <button class="link-btn" data-action="edit">Editar</button>
        <button class="link-btn danger" data-action="delete">Eliminar</button>
      </td>
    `;
    tr.querySelector('[data-action="edit"]').addEventListener("click", () => fillProductForm(p));
    tr.querySelector('[data-action="delete"]').addEventListener("click", () => deleteProduct(p.id));
    tbody.appendChild(tr);
  });
}

function fillProductForm(p) {
  document.getElementById("product-id").value = p.id;
  document.getElementById("p-name").value = p.name;
  document.getElementById("p-category").value = p.category;
  document.getElementById("p-price").value = p.price;
  document.getElementById("p-stock").value = p.stock;
  document.getElementById("p-threshold").value = p.low_stock_threshold;
  document.getElementById("p-ivu").value = (p.ivu_rate * 100).toFixed(1);
  document.getElementById("product-cancel").hidden = false;
}

function resetProductForm() {
  document.getElementById("product-form").reset();
  document.getElementById("product-id").value = "";
  document.getElementById("product-cancel").hidden = true;
}

document.getElementById("product-cancel").addEventListener("click", resetProductForm);

async function deleteProduct(id) {
  if (!confirm("¿Eliminar este producto?")) return;
  try {
    await api(`/api/products/${id}`, { method: "DELETE" });
    await loadInventoryTable();
    await loadProducts();
  } catch (err) {
    showError(err);
  }
}

document.getElementById("product-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const id = document.getElementById("product-id").value;
  const payload = {
    name: document.getElementById("p-name").value.trim(),
    category: document.getElementById("p-category").value.trim() || "General",
    price: document.getElementById("p-price").value,
    stock: document.getElementById("p-stock").value,
    low_stock_threshold: document.getElementById("p-threshold").value,
    ivu_rate: Number(document.getElementById("p-ivu").value) / 100,
  };

  try {
    if (id) {
      await api(`/api/products/${id}`, { method: "PUT", body: JSON.stringify(payload) });
    } else {
      await api("/api/products", { method: "POST", body: JSON.stringify(payload) });
    }
    resetProductForm();
    await loadInventoryTable();
    await loadProducts();
  } catch (err) {
    showError(err);
  }
});

// ----------------------------------------------------------------- Reportes
async function loadReports() {
  const period = document.getElementById("report-period").value;
  const summary = await api(`/api/reports/summary?period=${period}`);

  document.getElementById("stat-count").textContent = summary.sales_count;
  document.getElementById("stat-subtotal").textContent = money(summary.subtotal);
  document.getElementById("stat-ivu").textContent = money(summary.ivu);
  document.getElementById("stat-total").textContent = money(summary.total);
  document.getElementById("stat-voided").textContent = summary.voided_count
    ? `${summary.voided_count} venta(s) anulada(s) en este período (no cuentan en los totales).`
    : "";
  document.getElementById("export-csv").href = `/api/reports/sales.csv?period=${encodeURIComponent(period)}`;

  const methodList = document.getElementById("report-by-method");
  methodList.innerHTML = "";
  if (summary.by_payment_method.length === 0) {
    methodList.innerHTML = "<li>Sin ventas en este período</li>";
  }
  summary.by_payment_method.forEach((m) => {
    const li = document.createElement("li");
    li.innerHTML = `<span>${esc(paymentLabel(m.payment_method))} (${esc(m.count)})</span><span>${money(m.total)}</span>`;
    methodList.appendChild(li);
  });

  const topList = document.getElementById("report-top-products");
  topList.innerHTML = "";
  if (summary.top_products.length === 0) {
    topList.innerHTML = "<li>Sin datos aún</li>";
  }
  summary.top_products.forEach((p) => {
    const li = document.createElement("li");
    li.innerHTML = `<span>${esc(p.product_name)} (${esc(p.qty)})</span><span>${money(p.revenue)}</span>`;
    topList.appendChild(li);
  });

  const lowStock = await api("/api/reports/low-stock");
  const lowList = document.getElementById("low-stock-list");
  lowList.innerHTML = "";
  if (lowStock.length === 0) {
    lowList.innerHTML = "<li>Todo el inventario está en buen nivel</li>";
  }
  lowStock.forEach((p) => {
    const li = document.createElement("li");
    li.innerHTML = `<span>${esc(p.name)}</span><span>${esc(p.stock)} unid.</span>`;
    lowList.appendChild(li);
  });

  await Promise.all([loadRecentSales(), loadAudit()]);
}

const localTime = (iso) =>
  new Date(`${iso}Z`).toLocaleString("es-PR", { timeZone: "America/Puerto_Rico", dateStyle: "short", timeStyle: "short" });

async function loadRecentSales() {
  const sales = await api("/api/sales?limit=20");
  const tbody = document.querySelector("#sales-table tbody");
  tbody.innerHTML = "";
  if (sales.length === 0) {
    tbody.innerHTML = '<tr><td colspan="6">Sin ventas aún</td></tr>';
  }
  sales.forEach((s) => {
    const tr = document.createElement("tr");
    if (s.voided_at) tr.classList.add("voided");
    tr.innerHTML = `
      <td>${esc(s.id)}</td>
      <td>${esc(localTime(s.created_at))}</td>
      <td>${esc(s.user || "")}</td>
      <td>${esc(paymentLabel(s.payment_method))}</td>
      <td>${money(s.total)}</td>
      <td>
        <a class="link-btn" href="/recibo/${encodeURIComponent(s.id)}" target="_blank" rel="noopener">Recibo</a>
        ${s.voided_at ? `<span class="muted" title="${esc(s.void_reason)}">Anulada</span>` : '<button class="link-btn danger" data-action="void">Anular</button>'}
      </td>
    `;
    const voidBtn = tr.querySelector('[data-action="void"]');
    if (voidBtn) voidBtn.addEventListener("click", () => voidSale(s));
    tbody.appendChild(tr);
  });
}

async function voidSale(sale) {
  const reason = prompt(`Motivo para anular la venta #${sale.id} (${money(sale.total)}):`);
  if (reason === null) return;
  try {
    await api(`/api/sales/${sale.id}/void`, { method: "POST", body: JSON.stringify({ reason }) });
    await Promise.all([loadReports(), loadProducts()]);
  } catch (err) {
    showError(err);
  }
}

async function loadAudit() {
  const entries = await api("/api/audit?limit=30");
  const list = document.getElementById("audit-list");
  list.innerHTML = "";
  if (entries.length === 0) list.innerHTML = "<li>Sin actividad aún</li>";
  entries.forEach((e) => {
    const li = document.createElement("li");
    li.innerHTML = `<span>${esc(e.action.replace(/_/g, " "))}: ${esc(e.details || "")}</span>
      <small>${esc(e.user)} · ${esc(localTime(e.created_at))}</small>`;
    list.appendChild(li);
  });
}

document.getElementById("report-period").addEventListener("change", () => loadReports().catch(showError));

// ------------------------------------------------------------------- Init
loadProducts().catch(showError);
function applyConfig(cfg) {
  state.config = cfg;
  const roleLabel = cfg.role === "cajero" ? "cajero" : "dueño";
  document.getElementById("current-user").textContent = `${cfg.user} (${roleLabel})`;
  // El cajero solo vende: se esconden Inventario y Reportes.
  document.querySelectorAll("[data-owner-only]").forEach((el) => (el.hidden = cfg.role !== "dueno"));
  document.getElementById("ath-sim-label").hidden = cfg.ath_enabled;
  updatePaymentFields();
}

function updatePaymentFields() {
  const method = document.querySelector('input[name="payment"]:checked').value;
  document.getElementById("ath-phone-row").hidden = !(method === "ath_movil" && state.config.ath_enabled);
}
document.querySelectorAll('input[name="payment"]').forEach((r) => r.addEventListener("change", updatePaymentFields));

api("/api/config")
  .then((cfg) => {
    const previous = JSON.parse(localStorage.getItem("kaja_config") || "{}");
    // Otro negocio entró en este equipo: los productos guardados no son suyos.
    if (previous.negocio_id && previous.negocio_id !== cfg.negocio_id) localStorage.removeItem(PRODUCTS_KEY);
    localStorage.setItem("kaja_config", JSON.stringify(cfg));
    applyConfig(cfg);
    syncPending();
  })
  .catch((err) => {
    const cached = localStorage.getItem("kaja_config");
    if (err.offline && cached) applyConfig(JSON.parse(cached));
    else showError(err);
  });

document.getElementById("logout-btn").addEventListener("click", async () => {
  if (readPending().some((p) => !p.error) && !confirm("Hay ventas sin enviar. Se enviarán cuando vuelvas a entrar. ¿Salir?")) return;
  await api("/api/logout", { method: "POST", body: "{}" }).catch(() => {});
  window.location.href = "/login";
});

renderConnection();

// ------------------------------------------------------------------ Admin
async function loadAdmin() {
  const [negocio, usuarios, me] = await Promise.all([api("/api/negocio"), api("/api/usuarios"), api("/api/me")]);
  const f = document.getElementById("negocio-form");
  f.nombre.value = negocio.nombre;
  f.direccion.value = negocio.direccion;
  f.registro_comerciante.value = negocio.registro_comerciante;
  f.ath_public_token.value = "";
  f.ath_private_token.value = "";
  document.getElementById("ath-status").textContent = negocio.ath_configurado
    ? `ATH Móvil conectado${negocio.ath_devoluciones ? " (con devoluciones)" : " (sin token privado: no puede devolver)"}`
    : "ATH Móvil en modo simulado: pon los tokens de ATH Business para cobrar de verdad.";

  const tbody = document.querySelector("#users-table tbody");
  tbody.innerHTML = "";
  usuarios.forEach((u) => {
    const tr = document.createElement("tr");
    const isMe = u.username === me.username;
    tr.innerHTML = `<td>${esc(u.username)}${isMe ? " (tú)" : ""}</td>
      <td>${u.role === "dueno" ? "Dueño" : "Cajero"}</td>
      <td>${u.active ? "Activo" : "Desactivado"}</td>
      <td>${u.has_2fa ? "Sí" : "No"}</td>
      <td>${isMe ? "" : `<button class="btn btn-ghost btn-small" data-act="toggle">${u.active ? "Desactivar" : "Activar"}</button>
        <button class="btn btn-ghost btn-small" data-act="password">Nueva clave</button>`}</td>`;
    tr.querySelectorAll("button").forEach((b) =>
      b.addEventListener("click", async () => {
        let body;
        if (b.dataset.act === "toggle") body = { active: !u.active };
        else {
          const password = prompt(`Clave nueva para ${u.username} (mín. 8 caracteres):`);
          if (!password) return;
          body = { password };
        }
        try {
          await api(`/api/usuarios/${u.id}`, { method: "PUT", body: JSON.stringify(body) });
          await loadAdmin();
        } catch (err) {
          showError(err);
        }
      })
    );
    tbody.appendChild(tr);
  });

  document.getElementById("twofa-status").textContent = me.has_2fa
    ? "La verificación en dos pasos está activa."
    : "Recomendado para el dueño: pide un código del teléfono al entrar.";
  document.getElementById("twofa-start").hidden = me.has_2fa;
}

document.getElementById("negocio-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  const body = { nombre: f.nombre.value, direccion: f.direccion.value, registro_comerciante: f.registro_comerciante.value };
  // Los tokens solo se mandan si se escribió algo (no se muestran nunca).
  if (f.ath_public_token.value.trim()) body.ath_public_token = f.ath_public_token.value;
  if (f.ath_private_token.value.trim()) body.ath_private_token = f.ath_private_token.value;
  try {
    await api("/api/negocio", { method: "PUT", body: JSON.stringify(body) });
    await loadAdmin();
    const cfg = await api("/api/config");
    applyConfig(cfg);
  } catch (err) {
    showError(err);
  }
});

document.getElementById("user-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/api/usuarios", {
      method: "POST",
      body: JSON.stringify({ username: f.username.value, password: f.password.value, role: f.role.value }),
    });
    f.reset();
    await loadAdmin();
  } catch (err) {
    showError(err);
  }
});

document.getElementById("password-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = e.target;
  try {
    await api("/api/password", { method: "POST", body: JSON.stringify({ current: f.current.value, new: f.new.value }) });
    f.reset();
    alert("Clave cambiada.");
  } catch (err) {
    showError(err);
  }
});

document.getElementById("twofa-start").addEventListener("click", async () => {
  try {
    const setup = await api("/api/2fa/setup", { method: "POST", body: "{}" });
    document.getElementById("twofa-secret").textContent = setup.secret;
    document.getElementById("twofa-setup").hidden = false;
  } catch (err) {
    showError(err);
  }
});

document.getElementById("twofa-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  try {
    await api("/api/2fa/enable", { method: "POST", body: JSON.stringify({ code: e.target.code.value }) });
    document.getElementById("twofa-setup").hidden = true;
    await loadAdmin();
  } catch (err) {
    showError(err);
  }
});
