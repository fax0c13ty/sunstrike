"use strict";

const $ = id => document.getElementById(id);
const tabs = document.querySelectorAll("[data-kind]");
const numbers = new Intl.NumberFormat();
let kind = "keys";
let selected = null;
let listing = 0;
let inspection = 0;
let saving = false;
let filterTimer, noticeTimer;

function message(id, text = "") {
  $(id).textContent = text;
  $(id).hidden = !text;
}

async function api(route, data) {
  let response;
  try {
    response = await fetch(`/api/${route}`, {
      method: "POST",
      headers: {"Content-Type": "application/json"},
      body: JSON.stringify(data)
    });
  } finally {
    if (!response || response.status === 503 || response.ok) {
      const connected = response?.ok;
      const state = connected ? "online" : "offline";
      if ($("status").className !== state) {
        $("status").className = state;
        $("status").textContent = connected ? "Connected" : "Offline";
      }
    }
  }
  const result = await response.json();
  if (!response.ok) throw new Error(result.error);
  $("endpoint").textContent = `127.0.0.1:${result.port}`;
  return result;
}

function bytes(n) {
  const units = ["B", "KiB", "MiB", "GiB", "TiB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i++;
  }
  return `${Number(n.toFixed(1))} ${units[i]}`;
}

function stats(data) {
  for (const field of ["keys", "queues", "clients"]) {
    $(field).textContent = numbers.format(data[field]);
  }
  $("used").textContent = bytes(data.bytes);
  $("limit").textContent = data.limit ? `/ ${bytes(data.limit)}` : "/ unlimited";
  $("usage").hidden = !data.limit;
  if (data.limit) {
    $("usage").max = data.limit;
    $("usage").value = data.bytes;
  }
  $("timestamp").textContent = `Updated ${new Date().toLocaleTimeString()}`;
}

function empty(title, hint) {
  $("empty").hidden = false;
  $("emptyTitle").textContent = title;
  $("hint").textContent = hint;
}

function highlight() {
  for (const button of $("items").children) {
    button.setAttribute("aria-current", button.dataset.name === selected);
  }
}

function render(names, prefix) {
  $("count").textContent = `${numbers.format(names.length)} ${names.length === 1 ? "result" : "results"}`;
  $("items").replaceChildren();
  if (!names.length) {
    if (prefix) empty(`No matching ${kind}`, "Try a shorter prefix or clear the filter.");
    else empty(`No ${kind} yet`, kind === "keys"
      ? "Set your first key to store a value in this broker."
      : "Enqueue a job to create your first queue.");
    return;
  }
  $("empty").hidden = true;
  // Keep large collections navigable without mounting every row at once.
  let end = 0;
  function more() {
    const start = end;
    end = Math.min(names.length, start + 100);
    for (const name of names.slice(start, end)) {
      const button = document.createElement("button");
      button.dataset.name = name;
      button.textContent = name.trim() ? name : JSON.stringify(name);
      button.addEventListener("click", () => inspect(name, true));
      $("items").append(button);
    }
    if (end < names.length) {
      const next = document.createElement("button");
      next.textContent = `Show more (${numbers.format(names.length - end)} remaining)`;
      next.onclick = () => {
        next.remove();
        more();
        $("items").children[start].focus();
      };
      $("items").append(next);
    }
    highlight();
  }
  more();
  $("items").scrollTop = 0;
}

async function refresh() {
  clearTimeout(filterTimer);
  const request = ++listing;
  const prefix = $("prefix").value;
  $("refreshButton").disabled = true;
  $("items").setAttribute("aria-busy", "true");
  try {
    const result = await api("list", {kind, prefix});
    if (request !== listing) return;
    stats(result.stats);
    render(result.names, prefix);
    message("error");
  } catch (err) {
    if (request !== listing) return;
    message("error", err.message);
    $("items").replaceChildren();
    $("count").textContent = "";
    empty("Broker unavailable", "Check the connection, then refresh to try again.");
  } finally {
    if (request === listing) {
      $("refreshButton").disabled = false;
      $("items").removeAttribute("aria-busy");
    }
  }
}

function prepare(name = null) {
  inspection++;
  selected = name;
  highlight();
  const key = kind === "keys";
  const existing = name !== null;
  $("editor").reset();
  $("name").value = name ?? "";
  $("name").readOnly = existing;
  $("fields").disabled = existing;
  $("title").textContent = key ? (existing ? "Edit key" : "Set key") : "Enqueue job";
  $("action").textContent = key && existing ? "Update key" : $("title").textContent;
  $("command").textContent = key ? "SET" : "QPUSH";
  $("nameLabel").textContent = $("column").textContent = key ? "Key name" : "Queue name";
  $("name").placeholder = key ? "e.g. session:42" : "e.g. notifications";
  $("valueLabel").textContent = key ? "Value" : "Payload";
  $("value").placeholder = key ? "Enter a value" : "Enter a job payload";
  $("durationLabel").textContent = key ? "Time to live" : "Delay";
  $("duration").placeholder = key ? "e.g. 30s" : "e.g. 1s";
  $("durationHelp").textContent = key
    ? "TTL starts on save. Leave blank for no expiry. Set replaces any existing value."
    : "Leave blank for immediate delivery. New queues are created automatically.";
  message("detail", existing ? "Loading…" : "");
  message("formError");
}

function focusEditor(id) {
  $(id).focus({preventScroll: true});
  $("editor").parentElement.scrollIntoView({block: "nearest"});
}

async function inspect(name, focus = false) {
  if (saving) return;
  prepare(name);
  const request = inspection;
  try {
    const result = await api("inspect", {kind, name});
    if (request !== inspection) return;
    if (kind === "keys") {
      if (result.value === null || result.ttl === -2) {
        message("detail", "Key expired or no longer exists. Select another key or start a new one.");
        refresh();
        return;
      }
      $("value").value = result.value;
      const persistent = result.ttl === -1;
      $("duration").value = persistent ? "" : `${result.ttl}ms`;
      message("detail", persistent ? "Persistent · No expiry" : `TTL at read: ${numbers.format(result.ttl)} ms`);
    } else {
      message("detail", `Queue depth: ${numbers.format(result.depth)}`);
    }
    $("fields").disabled = false;
    if (focus) focusEditor("value");
  } catch (err) {
    if (request === inspection) message("detail", err.message);
  }
}

for (const tab of tabs) {
  tab.onclick = () => {
    if (saving || kind === tab.dataset.kind) return;
    kind = tab.dataset.kind;
    for (const item of tabs) item.setAttribute("aria-pressed", item === tab);
    $("prefix").value = "";
    $("prefix").placeholder = `Filter ${kind} by prefix`;
    $("newLabel").textContent = kind === "keys" ? "New key" : "New queue";
    $("items").replaceChildren();
    $("count").textContent = "";
    empty("Loading…", "");
    prepare();
    refresh();
  };
}

$("new").onclick = () => {
  prepare();
  focusEditor("name");
};
$("refreshButton").onclick = refresh;
$("prefix").oninput = () => {
  listing++;
  clearTimeout(filterTimer);
  filterTimer = setTimeout(refresh, 180);
};

$("editor").onsubmit = async event => {
  event.preventDefault();
  if (saving || $("fields").disabled) return;
  const key = kind === "keys";
  const name = selected ?? $("name").value;
  const value = $("value").value;
  const duration = $("duration").value.trim();
  saving = true;
  $("fields").disabled = $("new").disabled = true;
  for (const tab of tabs) tab.disabled = true;
  message("formError");
  try {
    const result = key
      ? await api("set", {name, value, ttl: duration})
      : await api("enqueue", {name, payload: value, delay: duration});
    $("notice").textContent = key ? "Key saved" : `Job #${result.id} enqueued`;
    clearTimeout(noticeTimer);
    noticeTimer = setTimeout(() => $("notice").textContent = "", 3500);
  } catch (err) {
    message("formError", err.message);
    return;
  } finally {
    saving = false;
    $("fields").disabled = $("new").disabled = false;
    for (const tab of tabs) tab.disabled = false;
  }
  if (!name.startsWith($("prefix").value)) $("prefix").value = "";
  refresh();
  inspect(name);
};

prepare();
refresh();

const percent = new Intl.NumberFormat(undefined, {style: "percent", maximumFractionDigits: 1});
const samples = [];
const interval = 3000;
let pollTimer;

function hitRatio({hits, misses}) {
  return hits + misses ? percent.format(hits / (hits + misses)) : "—";
}

function drawRate(now, metrics) {
  while (samples.length && samples[0].time < now - 60000) samples.shift();
  if (metrics) samples.push({time: now, rate: metrics.rps});
  const peak = Math.max(1, Math.ceil(Math.max(...samples.map(point => point.rate))));
  $("peak").textContent = samples.length ? numbers.format(peak) : "—";
  // Each sample is a rolling rate, not an instantaneous request count.
  // Leave gaps when the tab slept or polling failed.
  let line = "", area = "", previous;
  for (const {time, rate} of samples) {
    const x = 600 - (now - time) / 100;
    const y = 120 - 120 * rate / peak;
    if (previous && time - previous.time < interval * 2) {
      const segment = `M${previous.x} ${previous.y}L${x} ${y}`;
      line += segment;
      area += `${segment}V120H${previous.x}Z`;
    }
    previous = {time, x, y};
  }
  $("area").setAttribute("d", area);
  $("trend").setAttribute("d", line);
  $("chart").setAttribute("aria-label", `Rolling req/s, oldest first: ${samples.map(s => numbers.format(s.rate)).join(", ")}`);
  message("chartNote", !metrics ? "Updates interrupted" :
    !samples.some(point => point.rate) ? "No requests in the last 60 seconds" :
    !line ? "Collecting rate samples…" : "");
}

function renderMetrics(data) {
  const outcomes = ["hits", "misses", "stale", "bypass"];
  for (const key of ["requests", "rps", "errors", ...outcomes]) {
    $(key).textContent = numbers.format(data[key]);
  }
  $("volume").textContent = bytes(data.bytes);
  $("ratio").textContent = hitRatio(data);
  $("errors").classList.toggle("warning", data.errors > 0);
  const total = outcomes.reduce((sum, key) => sum + data[key], 0);
  let x = 0;
  for (const key of outcomes) {
    const rect = document.querySelector(`.bar .${key}`);
    const width = total ? 100 * data[key] / total : 0;
    rect.setAttribute("x", x);
    rect.setAttribute("width", width);
    x += width;
  }
  for (const key of ["p50_ms", "p95_ms", "p99_ms"]) {
    $(key).textContent = data.requests ? numbers.format(data[key]) : "—";
  }
  const rows = document.createDocumentFragment();
  for (const item of data.endpoints.sort((a, b) => b.requests - a.requests)) {
    const row = document.createElement("tr");
    const values = [item.route, numbers.format(item.requests), item.requests ? numbers.format(item.p95_ms) : "—",
      numbers.format(item.hits), numbers.format(item.misses), hitRatio(item), numbers.format(item.errors)];
    for (const value of values) row.insertCell().textContent = value;
    if (item.errors) row.lastElementChild.className = "warning";
    rows.append(row);
  }
  $("routes").replaceChildren(rows);
  message("routeNote", data.endpoints.length ? "" :
    "No endpoints reported. Send a request to your instrumented FastAPI app.");
  $("sampleTime").textContent = `Last sample ${new Date().toLocaleTimeString()}`;
  drawRate(performance.now(), data);
}

async function pollMetrics() {
  clearTimeout(pollTimer);
  if ($("poll").disabled || document.hidden) return;
  $("poll").disabled = true;
  try {
    const {metrics} = await api("metrics", {});
    renderMetrics(metrics);
    message("metricsError");
    if ($("live").className !== "online") {
      $("live").textContent = "Live · 3s";
      $("live").className = "online";
    }
  } catch (error) {
    if ($("live").className !== "warning") {
      $("live").textContent = "Unavailable";
      $("live").className = "warning";
    }
    const note = $("sampleTime").textContent ? "Showing the last successful sample." : "";
    if (!note) message("routeNote", "Endpoint data unavailable.");
    const reason = `Metrics unavailable. ${error.message} ${note} Retrying automatically.`;
    if ($("metricsError").textContent !== reason) message("metricsError", reason);
    drawRate(performance.now());
  } finally {
    $("poll").disabled = false;
    if (!document.hidden) pollTimer = setTimeout(pollMetrics, interval);
  }
}

$("poll").onclick = pollMetrics;
document.addEventListener("visibilitychange", pollMetrics);
pollMetrics();
