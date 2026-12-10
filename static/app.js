const state = {
  products: [],
  cart: {}, // product_id -> quantity
};

// ---------------------------------------------------------------- Tabs
document.querySelectorAll(".tab-btn").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".tab-btn").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".tab-panel").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    document.getElementById(`tab-${btn.dataset.tab}`).classList.add("active");
    if (btn.dataset.tab === "inventario") loadInventoryTable().catch(showError);
    if (btn.dataset.tab === "reportes") loadReports().catch(showError);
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
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.error || `Error del servidor (${res.status})`);
  return data;
}

// ------------------------------------------------------------ Productos
async function loadProducts() {
  state.products = await api("/api/products");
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

function renderCart() {
  const container = document.getElementById("cart-items");
  container.innerHTML = "";
  let subtotalCents = 0;
  const byRate = {};

  Object.entries(state.cart).forEach(([pid, qty]) => {
    const product = state.products.find((p) => p.id === Number(pid));
    if (!product) return;
    const lineCents = toCents(product.price) * qty;
    subtotalCents += lineCents;
    byRate[product.ivu_rate] = (byRate[product.ivu_rate] || 0) + lineCents;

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

  const ivuCents = Object.entries(byRate).reduce((sum, [rate, cents]) => sum + taxCents(cents, Number(rate)), 0);

  document.getElementById("cart-subtotal").textContent = money(subtotalCents / 100);
  document.getElementById("cart-ivu").textContent = money(ivuCents / 100);
  document.getElementById("cart-total").textContent = money((subtotalCents + ivuCents) / 100);
  document.getElementById("checkout-btn").disabled = Object.keys(state.cart).length === 0;
}

document.getElementById("checkout-btn").addEventListener("click", async () => {
  const items = Object.entries(state.cart).map(([pid, qty]) => ({
    product_id: Number(pid),
    quantity: qty,
  }));
  const paymentMethod = document.querySelector('input[name="payment"]:checked').value;
  const resultBox = document.getElementById("checkout-result");
  resultBox.innerHTML = "";

  try {
    const sale = await api("/api/sales", {
      method: "POST",
      body: JSON.stringify({ items, payment_method: paymentMethod }),
    });

    let receiptHtml = `
      <div class="receipt">
        <div>Venta #${esc(sale.id)} — ${money(sale.total)} total (IVU ${money(sale.ivu)})</div>
    `;
    if (sale.payment_method === "ath_movil") {
      receiptHtml += `<div>Cobro simulado vía ATH Móvil. Referencia:<code>${esc(sale.ath_reference)}</code></div>`;
    } else {
      receiptHtml += `<div>Método: ${esc(paymentLabel(sale.payment_method))}</div>`;
    }
    receiptHtml += `<div><a href="/recibo/${encodeURIComponent(sale.id)}" target="_blank" rel="noopener">Ver / imprimir recibo</a></div>`;
    receiptHtml += `</div>`;
    resultBox.innerHTML = receiptHtml;

    state.cart = {};
    await loadProducts();
  } catch (err) {
    resultBox.innerHTML = `<div class="error-text">${esc(err.message)}</div>`;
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
api("/api/config")
  .then((cfg) => {
    document.getElementById("current-user").textContent = cfg.user !== "local" ? `Usuario: ${cfg.user}` : "";
  })
  .catch(showError);
