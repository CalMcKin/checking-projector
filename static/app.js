const state = {
  user: null,
  csrf: null,
  recurring: [],
  projection: null,
  upcoming: [],
  nextMonthCount: 0,
  historyOffset: 0,
  historyHasMore: false,
  view: "dashboard",
  authMode: "login",
};

const $ = (selector, root = document) => root.querySelector(selector);
const $$ = (selector, root = document) => [...root.querySelectorAll(selector)];
const money = (value) =>
  new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    maximumFractionDigits: 2,
  }).format(value);
const chartMoney = (value) =>
  new Intl.NumberFormat("en-US", {
    style: "currency",
    currency: "USD",
    notation: "compact",
    maximumFractionDigits: 1,
  }).format(value);
const localDate = (date = new Date()) => {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
};
const formatDate = (value, options = { month: "short", day: "numeric", year: "numeric" }) =>
  new Date(`${value}T12:00:00`).toLocaleDateString(undefined, options);
const escapeHtml = (value) =>
  String(value).replace(/[&<>"']/g, (character) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" })[character],
  );

async function api(path, options = {}) {
  const headers = new Headers(options.headers || {});
  if (options.body !== undefined) headers.set("Content-Type", "application/json");
  if (options.method && options.method !== "GET" && state.csrf) {
    headers.set("X-CSRF-Token", state.csrf);
  }
  const response = await fetch(path, {
    ...options,
    headers,
    credentials: "same-origin",
  });
  const type = response.headers.get("content-type") || "";
  const result = type.includes("application/json") ? await response.json() : null;
  if (!response.ok) throw new Error(result?.error || `Request failed (${response.status}).`);
  return result;
}

function showError(message, target = $("#app-error")) {
  target.textContent = message;
  target.classList.remove("hidden");
}
function clearError(target = $("#app-error")) {
  target.textContent = "";
  target.classList.add("hidden");
}
function showAuth(mode = "login") {
  state.authMode = mode;
  $("#auth-screen").classList.remove("hidden");
  $("#app-shell").classList.add("hidden");
  const registering = mode === "register";
  $("#auth-title").textContent = registering ? "Create your account" : "Welcome back";
  $("#auth-description").textContent = registering
    ? "Your own private space to plan ahead."
    : "Sign in to see your checking balance forecast.";
  $("#name-field").classList.toggle("hidden", !registering);
  $("#auth-form [name=password]").autocomplete = registering ? "new-password" : "current-password";
  $("#auth-submit").textContent = registering ? "Create account" : "Sign in";
  $("#auth-switch-copy").textContent = registering ? "Already have an account?" : "New here?";
  $("#auth-switch").textContent = registering ? "Sign in" : "Create an account";
  $("#auth-error").textContent = "";
}

function resetRecurringForm() {
  const form = $("#recurring-form");
  form.reset();
  form.elements.recurring_id.value = "";
  form.elements.anchor_date.value = localDate();
  form.elements.end_date.min = form.elements.anchor_date.value;
  $("#recurring-amount-label").textContent = "Expected amount";
  $("#recurring-form-title").textContent = "Add a recurring item";
  $("#recurring-submit").textContent = "＋ Add to schedule";
  $("#cancel-recurring-edit").classList.add("hidden");
}

async function openApp(authResult) {
  state.user = authResult.user;
  state.csrf = authResult.csrf;
  const me = await api("/api/me");
  state.user = me.user;
  state.csrf = me.csrf;
  state.recurring = me.recurring;
  state.threshold = me.threshold;
  $("#auth-screen").classList.add("hidden");
  $("#app-shell").classList.remove("hidden");
  $("#user-name").textContent = me.user.name;
  $("#user-email").textContent = me.user.email;
  $("#user-initial").textContent = me.user.name.trim().charAt(0).toUpperCase();
  $("#today-label").textContent = new Date().toLocaleDateString(undefined, {
    weekday: "long",
    month: "long",
    day: "numeric",
    year: "numeric",
  });
  $("#threshold-value").value = me.threshold;
  const snapshotForm = $("#snapshot-form");
  snapshotForm.elements.date.value = localDate();
  resetRecurringForm();
  $("#transaction-form").elements.date.value = localDate();
  await refreshAll();
}

async function refreshAll() {
  clearError();
  renderSchedule();
  await refreshDashboard();
  if (state.view === "history") await loadHistory(true);
}

async function refreshDashboard() {
  const days = $("#forecast-range").value;
  const result = await api(`/api/dashboard?days=${days}`);
  state.projection = result.projection;
  state.upcoming = result.upcoming;
  state.nextMonthCount = result.next_month_count;
  renderDashboard();
}

function renderDashboard() {
  const projection = state.projection;
  if (!projection) return;
  const configured = projection.configured;
  $("#setup-banner").classList.toggle("hidden", configured);
  $("#current-balance").textContent = configured ? money(projection.snapshot.balance) : "—";
  $("#balance-asof").textContent = configured
    ? `Updated ${formatDate(projection.snapshot.date)}`
    : "Set a balance to get started";
  $("#lowest-balance").textContent = projection.lowest ? money(projection.lowest.balance) : "—";
  $("#lowest-date").textContent = projection.lowest
    ? `On ${formatDate(projection.lowest.date)} · next ${$("#forecast-range").value} days`
    : `Across the next ${$("#forecast-range").value} days`;
  $("#upcoming-count").textContent = state.nextMonthCount || 0;
  const firstLow = projection.low_days[0];
  const warning = $("#low-warning");
  warning.classList.toggle("hidden", !configured || !firstLow);
  if (firstLow) {
    $("#warning-title").textContent =
      firstLow.date === projection.snapshot.date
        ? `Your current balance is below ${money(projection.threshold)}.`
        : `Balance projected below ${money(projection.threshold)} on ${formatDate(firstLow.date)}.`;
    $("#warning-copy").textContent =
      `${money(firstLow.balance)} projected. Review upcoming activity or update your actual balance.`;
  }
  renderChart(projection);
  renderUpcoming();
  renderDaily(projection);
}

function renderChart(projection) {
  const svg = $("#balance-chart");
  svg.onpointermove = null;
  svg.onpointerleave = null;
  if (!projection.configured || projection.days.length < 2) {
    svg.innerHTML = `<text x="${width / 2}" y="${height / 2}" text-anchor="middle" class="chart-empty">Set your balance to see the projection</text>`;
    return;
  }
  const width = 720, left = 76, right = 14, top = 12, bottom = 38;
  const chartBounds = svg.getBoundingClientRect();
  const height = chartBounds.width && chartBounds.height
    ? Math.max(200, Math.round((width * chartBounds.height) / chartBounds.width))
    : 250;
  svg.setAttribute("viewBox", `0 0 ${width} ${height}`);
  const values = projection.days.map((item) => item.balance);
  let minimum = Math.min(...values, projection.threshold);
  let maximum = Math.max(...values, projection.threshold);
  if (minimum === maximum) { minimum -= 100; maximum += 100; }
  const padding = Math.max((maximum - minimum) * 0.08, 25);
  minimum -= padding;
  maximum += padding;
  const x = (index) => left + (index / (projection.days.length - 1)) * (width - left - right);
  const y = (value) => top + ((maximum - value) / (maximum - minimum)) * (height - top - bottom);
  const line = projection.days.map((item, index) => `${x(index).toFixed(1)},${y(item.balance).toFixed(1)}`).join(" ");
  const yTicks = Array.from({ length: 5 }, (_, index) =>
    minimum + ((maximum - minimum) * index) / 4,
  );
  const yAxis = yTicks.map((value) => {
    const tickY = y(value);
    return `<line x1="${left}" y1="${tickY}" x2="${width - right}" y2="${tickY}" class="chart-grid-line"/>
      <text x="${left - 9}" y="${tickY + 4}" text-anchor="end" class="y-axis-label">${escapeHtml(chartMoney(value))}</text>`;
  }).join("");
  const xTickCount = Math.min(6, projection.days.length - 1);
  const xAxis = Array.from({ length: xTickCount + 1 }, (_, index) => {
    const dayIndex = Math.round((index * (projection.days.length - 1)) / xTickCount);
    const label = formatDate(projection.days[dayIndex].date, { month: "short", day: "numeric" });
    const anchor = index === 0 ? "start" : index === xTickCount ? "end" : "middle";
    return `<line x1="${x(dayIndex)}" y1="${height - bottom}" x2="${x(dayIndex)}" y2="${height - bottom + 4}" class="chart-axis-line"/>
      <text x="${x(dayIndex)}" y="${height - 8}" text-anchor="${anchor}" class="x-axis-label">${escapeHtml(label)}</text>`;
  }).join("");
  const thresholdY = y(projection.threshold);
  svg.innerHTML = `
    ${yAxis}
    <line x1="${left}" y1="${height - bottom}" x2="${width - right}" y2="${height - bottom}" class="chart-axis-line"/>
    ${xAxis}
    <line x1="${left}" y1="${thresholdY}" x2="${width - right}" y2="${thresholdY}" class="threshold-line"/>
    <polygon points="${left},${height - bottom} ${line} ${width - right},${height - bottom}" class="chart-fill"/>
    <polyline points="${line}" class="chart-line"/>
    <text x="${left + 5}" y="${Math.max(top + 10, thresholdY - 7)}" class="threshold-label">${escapeHtml(chartMoney(projection.threshold))}</text>
    <g class="chart-hover hidden" role="tooltip">
      <line class="chart-hover-line"/>
      <circle class="chart-hover-point" r="4"/>
      <rect class="chart-tooltip" width="213" height="63" rx="6"/>
      <text class="chart-tooltip-text"><tspan class="chart-tooltip-date"/><tspan class="chart-tooltip-balance"/></text>
    </g>`;
  const hover = svg.querySelector(".chart-hover");
  const hoverLine = svg.querySelector(".chart-hover-line");
  const hoverPoint = svg.querySelector(".chart-hover-point");
  const tooltip = svg.querySelector(".chart-tooltip");
  const tooltipDate = svg.querySelector(".chart-tooltip-date");
  const tooltipBalance = svg.querySelector(".chart-tooltip-balance");
  svg.onpointermove = (event) => {
    const screenMatrix = svg.getScreenCTM();
    if (!screenMatrix) return;
    const pointer = svg.createSVGPoint();
    pointer.x = event.clientX;
    pointer.y = event.clientY;
    const point = pointer.matrixTransform(screenMatrix.inverse());
    const progress = Math.max(0, Math.min(1, (point.x - left) / (width - left - right)));
    const dayIndex = Math.round(progress * (projection.days.length - 1));
    const day = projection.days[dayIndex];
    const pointX = x(dayIndex);
    const pointY = y(day.balance);
    const tooltipWidth = 213;
    const tooltipHeight = 63;
    const tooltipX = Math.max(
      left + 2,
      Math.min(
        pointX > width - right - tooltipWidth - 10
          ? pointX - tooltipWidth - 10
          : pointX + 10,
        width - right - tooltipWidth,
      ),
    );
    const tooltipY = Math.max(
      top + 2,
      Math.min(pointY - tooltipHeight / 2, height - bottom - tooltipHeight),
    );
    hoverLine.setAttribute("x1", pointX);
    hoverLine.setAttribute("x2", pointX);
    hoverLine.setAttribute("y1", top);
    hoverLine.setAttribute("y2", height - bottom);
    hoverPoint.setAttribute("cx", pointX);
    hoverPoint.setAttribute("cy", pointY);
    tooltip.setAttribute("x", tooltipX);
    tooltip.setAttribute("y", tooltipY);
    tooltipDate.setAttribute("x", tooltipX + 12);
    tooltipDate.setAttribute("y", tooltipY + 24);
    tooltipDate.textContent = formatDate(day.date, { month: "short", day: "numeric", year: "numeric" });
    tooltipBalance.setAttribute("x", tooltipX + 12);
    tooltipBalance.setAttribute("y", tooltipY + 48);
    tooltipBalance.textContent = `Balance: ${money(day.balance)}`;
    hover.classList.remove("hidden");
  };
  svg.onpointerleave = () => hover.classList.add("hidden");
}

function renderUpcoming() {
  const container = $("#upcoming-list");
  const entries = state.upcoming;
  if (!entries.length) {
    container.innerHTML = '<div class="empty-inline"><span>✦</span><p>No upcoming activity. Add recurring items or a one-time entry to see your forecast.</p></div>';
    return;
  }
  container.innerHTML = entries.map((event) => {
    const positive = event.amount >= 0;
    const status = event.status === "forecast" ? "Forecast" : event.status === "planned" ? "Planned" : "Actual";
    const icon = event.emoji || (positive ? "↗" : "↘");
    const recurringIcon = event.type === "recurring" || event.recurrence_id ? " recurring-mark" : "";
    const amountNeeded = event.status === "forecast" && event.amount_variable;
    const button = event.status === "actual"
      ? event.type === "transaction"
        ? `<button class="mini-action record-event" data-event="${escapeHtml(JSON.stringify(event))}" type="button">Edit actual</button>`
        : '<span class="status-pill actual">Actual</span>'
      : `<span class="upcoming-actions"><button class="mini-action record-event" data-event="${escapeHtml(JSON.stringify(event))}" type="button">${event.status === "forecast" && event.amount_variable ? "Set amount" : "Record actual"}</button>${event.status === "planned" && event.type === "transaction" ? `<button class="mini-action cancel-event" data-id="${event.id}" type="button">Cancel</button>` : ""}</span>`;
    return `<div class="activity-row">
      <span class="activity-date">${escapeHtml(formatDate(event.date, { month: "short", day: "numeric" }))}</span>
      <span class="activity-mark ${positive ? "income-mark" : "expense-mark"}${recurringIcon}">${escapeHtml(icon)}</span>
      <span class="activity-description"><strong>${escapeHtml(event.description)}</strong><small>${escapeHtml(status)}${event.type === "recurring" ? " · recurring" : ""}</small>${amountNeeded ? '<span class="amount-needed">Amount needed</span>' : ""}</span>
      <strong class="activity-amount ${positive ? "positive" : "negative"}">${event.amount_variable && event.amount === 0 && event.status === "forecast" ? "Amount not set" : `${positive ? "+" : "−"}${escapeHtml(money(Math.abs(event.amount)))}`}</strong>
      <span class="activity-action">${button}</span>
    </div>`;
  }).join("");
  $$(".record-event", container).forEach((button) => button.addEventListener("click", () => {
    const event = JSON.parse(button.dataset.event);
    openActualDialog(event);
  }));
  $$(".cancel-event", container).forEach((button) => button.addEventListener("click", async () => {
    if (!window.confirm("Cancel this planned item? It will be kept in History but removed from the forecast.")) return;
    button.disabled = true;
    try {
      await api(`/api/transactions/${button.dataset.id}`, {
        method: "PATCH",
        body: JSON.stringify({ status: "void" }),
      });
      await refreshAll();
    } catch (error) {
      showError(error.message);
      button.disabled = false;
    }
  }));
}

function renderDaily(projection) {
  const tbody = $("#daily-rows");
  if (!projection.configured) {
    tbody.innerHTML = '<tr><td colspan="5" class="table-empty">Set your current balance to see daily projected balances.</td></tr>';
    return;
  }
  const eventDates = new Map();
  projection.events.forEach((event) => {
    const dayEvents = eventDates.get(event.date) || [];
    dayEvents.push(event);
    eventDates.set(event.date, dayEvents);
  });
  tbody.innerHTML = projection.days.slice(0, 31).map((item) => {
    const isLow = item.balance < projection.threshold;
    const activity = eventDates.get(item.date) || [];
    const change = item.change === 0 ? "—" : `${item.change > 0 ? "+" : "−"}${money(Math.abs(item.change))}`;
    return `<tr class="${isLow ? "low-row" : ""}">
      <td>${escapeHtml(formatDate(item.date, { weekday: "short", month: "short", day: "numeric" }))}</td>
      <td>${activity.length ? `<button class="activity-count" type="button" data-activity-date="${escapeHtml(item.date)}" aria-label="View ${activity.length} scheduled ${activity.length === 1 ? "item" : "items"} on ${escapeHtml(formatDate(item.date))}">${activity.length} ${activity.length === 1 ? "item" : "items"}</button>` : "—"}</td>
      <td class="${item.change > 0 ? "positive" : item.change < 0 ? "negative" : ""}">${escapeHtml(change)}</td>
      <td class="balance-cell">${escapeHtml(money(item.balance))}${isLow ? '<span class="low-tag">Below minimum</span>' : ""}</td>
      <td>${item.date > localDate() ? '<button class="table-add" type="button" data-add-date="' + escapeHtml(item.date) + '" aria-label="Add activity for this date">＋</button>' : ""}</td>
    </tr>`;
  }).join("");
  $$("[data-activity-date]", tbody).forEach((button) => button.addEventListener("click", () => {
    openDayActivityDialog(button.dataset.activityDate, eventDates.get(button.dataset.activityDate));
  }));
  $$("[data-add-date]", tbody).forEach((button) => button.addEventListener("click", () => {
    showView("activity");
    $("#transaction-form").elements.date.value = button.dataset.addDate;
    $("#transaction-form").elements.description.focus();
  }));
}

function openDayActivityDialog(day, events) {
  $("#day-activity-title").textContent = `Activity on ${formatDate(day)}`;
  $("#day-activity-copy").textContent = `${events.length} scheduled ${events.length === 1 ? "item" : "items"} on this date.`;
  $("#day-activity-list").innerHTML = events.map((event) => {
    const status = event.status === "forecast"
      ? `Forecast${event.amount_variable ? " · variable amount" : " · recurring"}`
      : event.status === "planned" ? "Planned" : "Actual";
    const amount = event.amount_variable && event.status === "forecast" && event.amount === 0
      ? "Amount not set"
      : `${event.amount >= 0 ? "+" : "−"}${money(Math.abs(event.amount))}`;
    const action = event.status === "actual"
      ? event.type === "transaction"
        ? `<button class="mini-action record-event" data-event="${escapeHtml(JSON.stringify(event))}" type="button">Edit actual</button>`
        : '<span class="status-pill actual">Actual</span>'
      : `<button class="mini-action record-event" data-event="${escapeHtml(JSON.stringify(event))}" type="button">${event.status === "forecast" && event.amount_variable ? "Set statement amount" : "Record actual"}</button>`;
    return `<div class="day-event">
      <span class="day-event-description"><strong>${escapeHtml(event.description)}</strong><small>${escapeHtml(status)}</small></span>
      <strong class="day-event-amount">${escapeHtml(amount)}</strong>
      <span class="day-event-action">${action}</span>
    </div>`;
  }).join("");
  $$(".record-event", $("#day-activity-list")).forEach((button) => button.addEventListener("click", () => {
    const event = JSON.parse(button.dataset.event);
    $("#day-activity-dialog").close();
    openActualDialog(event);
  }));
  $("#day-activity-dialog").showModal();
}

function renderSchedule() {
  const container = $("#schedule-list");
  if (!state.recurring.length) {
    container.innerHTML = '<div class="empty-inline"><span>↻</span><p>No recurring entries yet. Add paychecks, rent, or regular bill payments to build your baseline.</p></div>';
    return;
  }
  container.innerHTML = state.recurring.map((rule) => {
    const isIncome = rule.amount >= 0;
    const frequency = { weekly: "Weekly", biweekly: "Every 2 weeks", monthly: "Monthly" }[rule.frequency];
    const icon = rule.emoji || (isIncome ? "↗" : "↘");
    const amountPrefix = rule.amount_variable ? "~" : isIncome ? "+" : "−";
    return `<div class="schedule-row ${rule.active ? "" : "inactive"}">
      <span class="activity-mark ${isIncome ? "income-mark" : "expense-mark"}">${escapeHtml(icon)}</span>
      <span class="schedule-description"><strong>${escapeHtml(rule.description)}</strong><small>${escapeHtml(frequency)}${rule.amount_variable ? " · amount varies" : ""} · starts ${escapeHtml(formatDate(rule.anchor_date))}${rule.end_date ? ` · ends ${escapeHtml(formatDate(rule.end_date))}` : ""}${rule.active ? "" : " · Paused"}</small></span>
      <strong class="schedule-amount ${isIncome ? "positive" : "negative"}" title="${rule.amount_variable ? "Typical amount" : "Scheduled amount"}">${amountPrefix}${escapeHtml(money(Math.abs(rule.amount)))}</strong>
      <span class="recurring-actions">
        <button class="mini-action edit-rule" data-id="${rule.id}" type="button">Edit</button>
        <button class="mini-action pause-rule" data-id="${rule.id}" data-active="${rule.active ? "true" : "false"}" type="button">${rule.active ? "Pause" : "Resume"}</button>
        <button class="mini-action delete-rule" data-id="${rule.id}" type="button">Delete</button>
      </span>
    </div>`;
  }).join("");
  $$(".edit-rule", container).forEach((button) => button.addEventListener("click", () => {
    const rule = state.recurring.find((item) => String(item.id) === button.dataset.id);
    if (rule) editRecurringRule(rule);
  }));
  $$(".pause-rule", container).forEach((button) => button.addEventListener("click", async () => {
    button.disabled = true;
    try {
      await api(`/api/recurring/${button.dataset.id}`, {
        method: "PATCH",
        body: JSON.stringify({ active: button.dataset.active !== "true" }),
      });
      await openApp({ user: state.user, csrf: state.csrf });
    } catch (error) {
      showError(error.message);
      button.disabled = false;
    }
  }));
  $$(".delete-rule", container).forEach((button) => button.addEventListener("click", async () => {
    if (!window.confirm("Delete this recurring schedule? Future occurrences will stop. Posted history will remain, and any planned amounts for it will be voided.")) return;
    button.disabled = true;
    try {
      await api(`/api/recurring/${button.dataset.id}`, { method: "DELETE" });
      await openApp({ user: state.user, csrf: state.csrf });
    } catch (error) {
      showError(error.message);
      button.disabled = false;
    }
  }));
}

function editRecurringRule(rule) {
  const form = $("#recurring-form");
  form.elements.recurring_id.value = rule.id;
  form.elements.description.value = rule.description;
  form.elements.amount.value = Math.abs(rule.amount).toFixed(2);
  form.elements.direction.value = rule.amount >= 0 ? "income" : "expense";
  form.elements.emoji.value = rule.emoji || "";
  form.elements.amount_variable.checked = Boolean(rule.amount_variable);
  form.elements.frequency.value = rule.frequency;
  form.elements.anchor_date.value = rule.anchor_date;
  form.elements.end_date.value = rule.end_date || "";
  form.elements.end_date.min = rule.anchor_date;
  $("#recurring-amount-label").textContent = rule.amount_variable ? "Typical amount" : "Expected amount";
  $("#recurring-form-title").textContent = "Edit scheduled item";
  $("#recurring-submit").textContent = "Save changes";
  $("#cancel-recurring-edit").classList.remove("hidden");
  form.elements.description.focus();
}

async function loadHistory(reset = false) {
  if (reset) {
    state.historyOffset = 0;
    $("#history-rows").innerHTML = "";
  }
  const result = await api(`/api/history?offset=${state.historyOffset}&limit=50`);
  const tbody = $("#history-rows");
  result.items.forEach((item) => {
    const row = document.createElement("tr");
    const amount = item.amount >= 0 ? `+${money(item.amount)}` : `−${money(Math.abs(item.amount))}`;
    const displayAmount = item.kind === "balance" ? money(item.amount) : amount;
    const status = item.status === "void" ? "Voided" : item.status === "planned" ? "Planned" : "Saved";
    const event = {
      type: "transaction",
      status: item.status,
      id: item.id,
      date: item.date,
      description: item.description,
      amount: item.amount,
    };
    const editButton = item.kind === "transaction" && item.status === "actual"
      ? `<button class="mini-action record-event" data-event="${escapeHtml(JSON.stringify(event))}" type="button">Edit</button>`
      : "";
    row.innerHTML = `<td>${escapeHtml(formatDate(item.date))}</td>
      <td>${item.kind === "balance" ? "Balance check" : "Transaction"}</td>
      <td>${escapeHtml(item.description)}</td>
      <td class="${item.kind === "transaction" ? (item.amount >= 0 ? "positive" : "negative") : "balance-cell"}">${escapeHtml(displayAmount)}</td>
      <td><span class="status-pill ${escapeHtml(item.status)}">${escapeHtml(status)}</span></td>
      <td>${editButton}</td>`;
    const edit = row.querySelector(".record-event");
    if (edit) edit.addEventListener("click", () => openActualDialog(JSON.parse(edit.dataset.event)));
    tbody.append(row);
  });
  $("#history-empty").classList.toggle("hidden", state.historyOffset + result.items.length > 0);
  state.historyOffset += result.items.length;
  state.historyHasMore = result.has_more;
  $("#load-more").classList.toggle("hidden", !result.has_more);
}

function showView(view) {
  state.view = view;
  $("#app-shell").classList.toggle("activity-view", view === "activity");
  const titles = {
    dashboard: "Overview",
    schedule: "Recurring schedule",
    activity: "One-time activity",
    history: "History",
  };
  $("#page-title").textContent = titles[view];
  $("#topbar").classList.toggle("hidden", view !== "dashboard");
  $$(".view-section").forEach((section) => section.classList.toggle("hidden", section.id !== `view-${view}`));
  $$(".nav-item").forEach((button) => button.classList.toggle("active", button.dataset.view === view));
  clearError();
  if (view === "dashboard" && state.projection) renderChart(state.projection);
  if (view === "history") loadHistory(true).catch((error) => showError(error.message));
}

window.addEventListener("resize", () => {
  if (state.view === "dashboard" && state.projection) renderChart(state.projection);
});

function openActualDialog(event) {
  const dialog = $("#actual-dialog");
  const form = $("#actual-form");
  const actual = event.status === "actual";
  const editingActual = actual && event.type === "transaction";
  const futureOccurrence = event.type === "recurring" && event.date > localDate();
  form.elements.description.value = event.description;
  form.elements.amount.value = Math.abs(event.amount).toFixed(2);
  form.elements.direction.value = event.amount >= 0 ? "income" : "expense";
  form.elements.date.value = event.date;
  form.elements.transaction_id.value = event.type === "transaction" ? event.id : "";
  form.elements.recurrence_id.value = event.type === "recurring" ? event.recurrence_id : "";
  form.elements.recurrence_date.value = event.type === "recurring" ? event.date : "";
  $("#actual-dialog-title").textContent = editingActual
    ? "Edit actual transaction"
    : futureOccurrence && event.amount_variable
      ? "Set statement amount"
      : "Record actual amount";
  $("#actual-dialog-copy").textContent = editingActual
    ? "Correct the details or amount. The updated transaction will be used in your history and forecast."
    : futureOccurrence
      ? `Enter the known amount for ${formatDate(event.date)}. It replaces only this scheduled occurrence and stays planned until you record it as posted.`
      : actual
        ? "Enter the amount that actually posted."
        : `Estimated ${money(Math.abs(event.amount))} on ${formatDate(event.date)}. Enter the amount that actually posted.`;
  form.querySelector('button[type="submit"]').textContent = editingActual
    ? "Save changes"
    : futureOccurrence
      ? "Save scheduled amount"
      : "Save actual transaction";
  $("#actual-error").textContent = "";
  dialog.showModal();
}

$("#auth-switch").addEventListener("click", () => showAuth(state.authMode === "login" ? "register" : "login"));
$("#auth-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = new FormData(form);
  const payload = {
    email: data.get("email"),
    password: data.get("password"),
  };
  if (state.authMode === "register") payload.name = data.get("name");
  const button = $("#auth-submit");
  button.disabled = true;
  $("#auth-error").textContent = "";
  try {
    const auth = await api(`/api/${state.authMode}`, {
      method: "POST",
      body: JSON.stringify(payload),
    });
    await openApp(auth);
  } catch (error) {
    $("#auth-error").textContent = error.message;
  } finally {
    button.disabled = false;
  }
});

$("#logout-button").addEventListener("click", async () => {
  try { await api("/api/logout", { method: "POST", body: "{}" }); } catch (error) { showError(error.message); return; }
  state.csrf = null;
  state.user = null;
  showAuth();
});

$$(".nav-item").forEach((button) => button.addEventListener("click", () => showView(button.dataset.view)));
$$("[data-view-link]").forEach((button) => button.addEventListener("click", () => showView(button.dataset.viewLink)));
$("#forecast-range").addEventListener("change", () => refreshDashboard().catch((error) => showError(error.message)));
$$("[data-focus]").forEach((button) => button.addEventListener("click", () => {
  $( `#${button.dataset.focus}`).focus();
}));

$("#snapshot-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = new FormData(form);
  const button = form.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    await api("/api/snapshots", {
      method: "POST",
      body: JSON.stringify({
        balance: data.get("balance"),
        date: data.get("date"),
      }),
    });
    form.reset();
    form.elements.date.value = localDate();
    await openApp({ user: state.user, csrf: state.csrf });
  } catch (error) {
    showError(error.message);
  } finally {
    button.disabled = false;
  }
});

$("#threshold-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    await api("/api/settings", {
      method: "POST",
      body: JSON.stringify({ threshold: $("#threshold-value").value }),
    });
    state.threshold = Number($("#threshold-value").value);
    await refreshDashboard();
  } catch (error) {
    showError(error.message);
  }
});

$("#recurring-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = new FormData(form);
  const amount = Number(data.get("amount")) * (data.get("direction") === "income" ? 1 : -1);
  const recurringId = data.get("recurring_id");
  const button = form.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    await api(recurringId ? `/api/recurring/${recurringId}` : "/api/recurring", {
      method: recurringId ? "PATCH" : "POST",
      body: JSON.stringify({
        description: data.get("description"),
        amount,
        frequency: data.get("frequency"),
        anchor_date: data.get("anchor_date"),
        end_date: data.get("end_date") || null,
        amount_variable: data.get("amount_variable") === "on",
        emoji: data.get("emoji"),
      }),
    });
    resetRecurringForm();
    await openApp({ user: state.user, csrf: state.csrf });
  } catch (error) {
    showError(error.message);
  } finally {
    button.disabled = false;
  }
});
$("#recurring-form").elements.anchor_date.addEventListener("change", (event) => {
  $("#recurring-form").elements.end_date.min = event.currentTarget.value;
});
$("#recurring-form").elements.amount_variable.addEventListener("change", (event) => {
  $("#recurring-amount-label").textContent = event.currentTarget.checked ? "Typical amount" : "Expected amount";
});
$("#cancel-recurring-edit").addEventListener("click", resetRecurringForm);

$("#transaction-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = new FormData(form);
  const amount = Number(data.get("amount")) * (data.get("direction") === "income" ? 1 : -1);
  const button = form.querySelector("button[type=submit]");
  button.disabled = true;
  try {
    await api("/api/transactions", {
      method: "POST",
      body: JSON.stringify({
        description: data.get("description"),
        amount,
        date: data.get("date"),
        status: data.get("status"),
      }),
    });
    form.reset();
    form.elements.date.value = localDate();
    form.elements.status.value = "actual";
    await refreshAll();
  } catch (error) {
    showError(error.message);
  } finally {
    button.disabled = false;
  }
});

$("#actual-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = event.currentTarget;
  const data = new FormData(form);
  const amount = Number(data.get("amount")) * (data.get("direction") === "income" ? 1 : -1);
  const transactionId = data.get("transaction_id");
  const recurrenceId = data.get("recurrence_id");
  try {
    if (transactionId) {
      await api(`/api/transactions/${transactionId}`, {
        method: "PATCH",
        body: JSON.stringify({
          description: data.get("description"),
          amount,
          date: data.get("date"),
          status: "actual",
        }),
      });
    } else {
      await api("/api/transactions", {
        method: "POST",
        body: JSON.stringify({
          description: data.get("description"),
          amount,
          date: data.get("date"),
          status: recurrenceId && data.get("date") > localDate() ? "planned" : "actual",
          ...(recurrenceId ? {
            recurrence_id: recurrenceId,
            recurrence_date: data.get("recurrence_date"),
          } : {}),
        }),
      });
    }
    $("#actual-dialog").close();
    await refreshAll();
  } catch (error) {
    $("#actual-error").textContent = error.message;
  }
});

$$("[data-close-dialog]").forEach((button) => button.addEventListener("click", () => $("#actual-dialog").close()));
$$("[data-close-day-dialog]").forEach((button) => button.addEventListener("click", () => $("#day-activity-dialog").close()));
$("#actual-dialog").addEventListener("click", (event) => {
  if (event.target === $("#actual-dialog")) $("#actual-dialog").close();
});
$("#day-activity-dialog").addEventListener("click", (event) => {
  if (event.target === $("#day-activity-dialog")) $("#day-activity-dialog").close();
});
$("#load-more").addEventListener("click", () => loadHistory().catch((error) => showError(error.message)));

async function restoreSession() {
  try {
    const me = await api("/api/me");
    state.csrf = me.csrf;
    await openApp({ user: me.user, csrf: me.csrf });
  } catch (error) {
    if (!error.message.includes("sign in") && !error.message.includes("expired")) {
      $("#auth-error").textContent = error.message;
    }
    showAuth();
  }
}

restoreSession();
