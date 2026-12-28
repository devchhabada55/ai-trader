const dash = (window.PAPER_DASHBOARD_URL || "").replace(/\/$/, "");
const openDash = document.getElementById("open-dash");
const openHistory = document.getElementById("open-history");
const missing = document.getElementById("dash-missing");
const statusBox = document.getElementById("status-box");

if (!dash) {
  missing.classList.remove("hidden");
  openDash.classList.add("hidden");
  if (openHistory) openHistory.classList.add("hidden");
} else {
  openDash.href = dash + "/paper";
  if (openHistory) openHistory.href = dash + "/history";
}

function renderStatus(data) {
  const kite = data.kite && data.kite.logged_in
    ? `Zerodha connected as ${data.kite.user_id}`
    : "Zerodha login needed";
  const open = (data.open_positions || []).map((p) =>
    `${p.instrument} qty ${p.quantity} entry ${p.average_price} stop ${p.stop_loss} target ${p.target}`
  ).join("<br>") || "Flat";
  statusBox.innerHTML = `
    <p class="ok"><strong>${data.status_title || data.status}</strong></p>
    <p>${data.status_detail || ""}</p>
    <p><strong>Next:</strong> ${data.next_action || ""}</p>
    <p>${kite}</p>
    <p>Trades ${data.trades_today} / ${data.max_trades} · P&amp;L today ${data.pnl_today}</p>
    <p>${open}</p>
    <p class="muted">Updated ${data.updated_at || ""}</p>
  `;
}

async function loadStatus(username, password) {
  const token = btoa(`${username}:${password}`);
  const res = await fetch(`${dash}/api/paper`, {
    headers: { Authorization: `Basic ${token}` },
  });
  if (!res.ok) {
    throw new Error(res.status === 401 ? "Wrong dashboard username or password." : `Status ${res.status}`);
  }
  renderStatus(await res.json());
}

document.getElementById("status-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  if (!dash) {
    statusBox.textContent = "Dashboard URL is not configured yet.";
    return;
  }
  const username = document.getElementById("username").value;
  const password = document.getElementById("password").value;
  sessionStorage.setItem("paper_user", username);
  sessionStorage.setItem("paper_pass", password);
  statusBox.textContent = "Loading live paper status...";
  try {
    await loadStatus(username, password);
  } catch (err) {
    statusBox.innerHTML = `<p class="danger">${err.message}</p>`;
  }
});

const savedUser = sessionStorage.getItem("paper_user");
const savedPass = sessionStorage.getItem("paper_pass");
if (dash && savedUser && savedPass) {
  loadStatus(savedUser, savedPass).catch(() => {});
  setInterval(() => loadStatus(savedUser, savedPass).catch(() => {}), 20000);
}
