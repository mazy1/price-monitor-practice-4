"use strict";

const byId = (id) => document.getElementById(id);
let model = null;
let revision = "";
let loading = false;
let detailsSequence = 0;
let scheduleDirty = false;
let saveSchedulePending = false;
const rubles = new Intl.NumberFormat("ru-RU", { style: "currency", currency: "RUB", maximumFractionDigits: 2, minimumFractionDigits: 0 });
const clock = new Intl.DateTimeFormat("ru-RU", { dateStyle: "short", timeStyle: "short" });
const shortClock = new Intl.DateTimeFormat("ru-RU", { day: "numeric", month: "short", hour: "2-digit", minute: "2-digit" });
const fmtPrice = (n) => n === null || n === undefined ? "—" : rubles.format(n / 100);
const fmtDate = (at) => at ? clock.format(new Date(at)) : "—";
const shop = (key) => model.stores.find((item) => item.id === key)?.name || key;
const trigger = (kind) => kind === "scheduled" ? "По расписанию" : "Ручной";

function el(tag, value = "", className = "") {
  const element = document.createElement(tag);
  element.textContent = value;
  if (className) element.className = className;
  return element;
}

function cell(row, value = "", className = "") {
  const field = el("td", value, className);
  row.append(field);
  return field;
}

function shopLink(key, url) {
  const link = el("a", shop(key));
  link.href = url;
  link.target = "_blank";
  link.rel = "noopener noreferrer";
  return link;
}

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json", "X-Price-Request": "1" },
    body: JSON.stringify(body),
  };
  const response = await fetch(path, opts);
  const data = await response.json();
  if (!response.ok) throw new Error(data.message || "Не удалось выполнить запрос.");
  return data;
}

function status(element, message, error = false) {
  element.textContent = message;
  element.hidden = !message;
  if (element.id === "notice") element.dataset.error = String(error);
  else element.classList.toggle("error", error);
}

function productRow(product) {
  const row = el("tr");
  const name = cell(row, product.name, "product-name");
  name.append(el("small", `Арт. ${product.sku} · Карточек: ${product.offers.length}`, "meta"));
  const min = product.minimum;
  cell(row, fmtPrice(min?.price_kopecks), "price");
  const source = cell(row);
  if (min) {
    source.append(shopLink(min.store, min.url), el("small", fmtDate(min.checked_at), "meta"));
  } else {
    source.textContent = "Нет замеров";
  }
  const more = el("button", "История", "detail");
  more.type = "button";
  more.setAttribute("aria-label", `История цен: ${product.name}, ${product.sku}`);
  more.addEventListener("click", () => openHistory(product.id));
  cell(row).append(more);
  return row;
}

function runRow(run) {
  const row = el("tr");
  cell(row, fmtDate(run.started_at));
  cell(row, trigger(run.trigger));
  const state = run.status === "running" ? "Выполняется"
    : run.status === "interrupted" ? "Прерван"
    : run.failed ? "Завершён с ошибками" : "Завершён";
  const label = el("span", state, "run-status");
  label.dataset.status = run.status === "completed" && run.failed ? "issues" : run.status;
  cell(row).append(label);
  cell(row, `${run.succeeded} / ${run.total}`);
  cell(row, String(run.failed));
  return row;
}

function render() {
  const { products, runs, schedule } = model;
  const latest = runs[0];
  byId("product-count").textContent = products.length;
  byId("offer-count").textContent = products.reduce((sum, p) => sum + p.offers.length, 0);
  byId("last-run").textContent = latest ? shortClock.format(new Date(latest.started_at)) : "Ещё не запускался";
  const active = runs.some((run) => run.status === "running");
  const collect = byId("collect");
  collect.disabled = active || products.length === 0;
  collect.textContent = active ? "Сбор выполняется…" : "Собрать цены →";
  byId("add").disabled = false;
  byId("product-rows").replaceChildren(...products.map(productRow));
  byId("product-state").hidden = products.length > 0;
  byId("product-state").textContent = "Добавьте товар, чтобы начать собирать цены.";
  byId("run-rows").replaceChildren(...runs.map(runRow));
  byId("run-state").hidden = runs.length > 0;
  if (!scheduleDirty) {
    byId("schedule-enabled").checked = Boolean(schedule.enabled);
    byId("interval").value = schedule.interval_minutes;
  }
  byId("save-schedule").disabled = saveSchedulePending;
  byId("schedule-next").textContent = schedule.enabled ? `Следующий запуск: ${fmtDate(schedule.next_at)}` : "Автосбор выключен.";
}

async function refresh() {
  if (loading) return;
  loading = true;
  try {
    const snapshot = await api("/api/dashboard");
    const updatedRevision = JSON.stringify(snapshot);
    if (revision !== updatedRevision) {
      revision = updatedRevision;
      model = snapshot;
      render();
    }
  } catch {
    if (!model) byId("product-state").textContent = "Каталог пока недоступен. Обновите страницу.";
  } finally {
    loading = false;
  }
}

function setStoreFields() {
  const fields = model.stores.flatMap((store) => {
    const label = el("label", store.name);
    const input = el("input");
    input.id = "store-" + store.id;
    label.htmlFor = input.id;
    input.type = "url";
    input.name = store.id;
    input.placeholder = "https://…";
    input.maxLength = 400;
    input.required = true;
    return [label, input];
  });
  byId("store-fields").replaceChildren(...fields);
}

async function openHistory(id) {
  const req = ++detailsSequence;
  const product = model.products.find((item) => item.id === id);
  const dialog = byId("history-dialog");
  byId("history-title").textContent = product.name;
  byId("history-sku").textContent = `Артикул ${product.sku}`;
  byId("offer-rows").replaceChildren(...product.offers.map((offer) => {
    const row = el("tr");
    cell(row).append(shopLink(offer.store, offer.url));
    const last = cell(row, fmtPrice(offer.price_kopecks), "price");
    if (offer.price_at) last.append(el("small", fmtDate(offer.price_at), "meta"));
    cell(row, offer.error || (offer.checked_at ? "Цена получена" : "Ещё не проверяли"), offer.error ? "warn" : "");
    return row;
  }));
  byId("check-rows").replaceChildren();
  byId("check-state").hidden = false;
  byId("check-state").textContent = "Загружаем историю…";
  dialog.showModal();
  try {
    const { checks } = await api(`/api/products/${id}/history`);
    if (req !== detailsSequence || !dialog.open) return;
    byId("check-rows").replaceChildren(...checks.map((check) => {
      const row = el("tr");
      cell(row, fmtDate(check.checked_at)).append(el("small", trigger(check.trigger), "meta"));
      cell(row).append(shopLink(check.store, check.url));
      cell(row, fmtPrice(check.price_kopecks), "price");
      cell(row, check.error || "Цена получена");
      return row;
    }));
    byId("check-state").hidden = checks.length > 0;
    byId("check-state").textContent = "Для товара пока нет проверок.";
  } catch {
    if (req === detailsSequence) byId("check-state").textContent = "Не удалось загрузить историю.";
  }
}

byId("add").addEventListener("click", () => {
  setStoreFields();
  byId("product-form").reset();
  status(byId("product-result"), "");
  byId("add-dialog").showModal();
});

byId("product-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const form = new FormData(event.currentTarget);
  const button = byId("save-product");
  button.disabled = true;
  status(byId("product-result"), "");
  try {
    const offers = model.stores.map((store) => ({ store: store.id, url: form.get(store.id).trim() })).filter((offer) => offer.url);
    await api("/api/products", { name: form.get("name"), sku: form.get("sku"), offers });
    byId("add-dialog").close();
    status(byId("notice"), "Товар добавлен. Его цена появится после сбора.");
    await refresh();
  } catch (error) {
    status(byId("product-result"), error.message, true);
  } finally {
    button.disabled = false;
  }
});

byId("collect").addEventListener("click", async () => {
  const button = byId("collect");
  button.disabled = true;
  status(byId("notice"), "");
  try {
    const { message } = await api("/api/runs", {});
    status(byId("notice"), message);
  } catch (error) {
    status(byId("notice"), error.message, true);
    button.disabled = false;
  }
  await refresh();
});

byId("schedule-form").addEventListener("input", () => { scheduleDirty = true; });
byId("schedule-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  saveSchedulePending = true;
  byId("save-schedule").disabled = true;
  const result = byId("schedule-result");
  try {
    await api("/api/schedule", { enabled: byId("schedule-enabled").checked, interval_minutes: Number(byId("interval").value) });
    scheduleDirty = false;
    status(result, "Расписание сохранено.");
  } catch (error) {
    status(result, error.message, true);
  } finally {
    saveSchedulePending = false;
    byId("save-schedule").disabled = false;
  }
  await refresh();
});

document.querySelectorAll("[data-close]").forEach((button) => {
  button.addEventListener("click", () => byId(button.dataset.close).close());
});
refresh();
setInterval(refresh, 3000);
