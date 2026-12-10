// Pantalla de entrada: usuario y clave, y el código de 6 dígitos si la cuenta tiene 2FA.
const form = document.getElementById("login-form");
const errorBox = document.getElementById("login-error");
const codeRow = document.getElementById("code-row");

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  errorBox.hidden = true;
  const body = { username: form.username.value, password: form.password.value };
  if (!codeRow.hidden) body.code = form.code.value;
  let res, data;
  try {
    res = await fetch("/api/login", {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    data = await res.json().catch(() => ({}));
  } catch (_e) {
    data = { error: "Sin conexión con el servidor" };
  }
  if (res && res.ok) {
    window.location.href = data.next || "/";
    return;
  }
  if (data.need_code) {
    codeRow.hidden = false;
    form.code.focus();
  }
  errorBox.textContent = data.error || "No se pudo entrar";
  errorBox.hidden = false;
});
