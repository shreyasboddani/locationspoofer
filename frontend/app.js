"use strict";

const byId = (id) => document.getElementById(id);
const defaultPlace = {
  title: "Cumming, Georgia",
  subtitle: "Forsyth County, United States",
  coordinate: { lat: 34.2073196, lon: -84.1401926 },
};
const center = [defaultPlace.coordinate.lat, defaultPlace.coordinate.lon];
const map = L.map("map", { zoomControl: false, maxBounds: [[-85.06, -540], [85.06, 540]] }).setView(center, 13);
L.control.zoom({ position: "topright" }).addTo(map);
const tiles = L.tileLayer("https://tile.openstreetmap.org/{z}/{x}/{y}.png", {
  maxZoom: 19,
  referrerPolicy: "strict-origin-when-cross-origin",
  attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap contributors</a>',
});
let loadedTiles = 0;
let tileErrors = 0;
tiles.on("loading", () => { loadedTiles = tileErrors = 0; });
tiles.on("tileload", () => { loadedTiles++; byId("map-unavailable").hidden = true; });
tiles.on("tileerror", () => {
  if (++tileErrors >= 3 && !loadedTiles) byId("map-unavailable").hidden = false;
});
tiles.addTo(map);
const reducedMotion = matchMedia("(prefers-reduced-motion: reduce)");
const isOverlay = () => matchMedia("(min-width: 681px)").matches;
const sidebarOffset = () => isOverlay() ? byId("point-heading").closest(".sidebar").offsetWidth + 32 : 0;
function centerMap(point, zoom, animate = false) {
  const ideal = map.project(point, zoom).subtract([sidebarOffset() / 2, 0]);
  if (animate && !reducedMotion.matches) {
    map.flyTo(map.unproject(ideal, zoom), zoom, { duration: .48 });
  } else {
    map.setView(map.unproject(ideal, zoom), zoom, { animate: false });
  }
}
let lightMap = localStorage.getItem("geosim-light-map") === "true";
function showMapStyle() {
  byId("map").classList.toggle("light-map", lightMap);
  byId("map-style").setAttribute("aria-pressed", lightMap);
}
showMapStyle();
byId("map-style").addEventListener("click", () => {
  lightMap = !lightMap;
  localStorage.setItem("geosim-light-map", lightMap);
  showMapStyle();
});
centerMap(center, 13);

const routeLayer = L.layerGroup().addTo(map);
const selectionLayer = L.layerGroup().addTo(map);
const liveLayer = L.layerGroup().addTo(map);
let liveMarkers = [];
let mode = "static";
let pin = null;
let points = [null, null];
let pointNames = [null, null];
let target = 0;
let plan = null;
let routeVersion = 0;
let routeRequest = 0;
let currentStatus = null;
let lastStatusMessage = "";
let toastTimer;
let optionTimer;
let searchTimer;
let searchVersion = 0;
const searchCache = new Map();
const queryInput = byId("query");
const searchResults = byId("search-results");
let searchController;
let activeResult = -1;
let displayedResults = [];
const devices = new Map();

async function api(path, method = "GET", body, signal) {
  const settings = { method, signal };
  if (method !== "GET") {
    settings.headers = { "Content-Type": "application/json" };
    if (body !== undefined) settings.body = JSON.stringify(body);
  }
  const response = await fetch("/api" + path, settings);
  if (response.status === 204) return null;
  const json = await response.json();
  if (!response.ok) {
    const detail = Array.isArray(json.detail) ? json.detail.map((error) => error.msg).join(" · ") : json.detail;
    throw new Error(detail || "GeoSim Mac could not complete the request.");
  }
  return json;
}

function toast(message, error = false) {
  const element = byId("toast");
  clearTimeout(toastTimer);
  element.dataset.error = error;
  element.textContent = message;
  element.hidden = false;
  if (!error) toastTimer = setTimeout(() => { element.hidden = true; }, 4800);
}

function handle(id, action) {
  byId(id).addEventListener("click", async () => {
    const button = byId(id);
    button.disabled = true;
    try {
      await action();
    } catch (error) {
      toast(error.message, true);
    } finally {
      button.disabled = false;
      updateButtons();
    }
  });
}

const coordLabel = (point) => point ? point.lat.toFixed(5) + ", " + point.lon.toFixed(5) : "—";
const wrapLongitude = (lon, near) => lon + 360 * Math.round((near - lon) / 360);
const mapPoint = (point, near = map.getCenter().lng) => [point.lat, wrapLongitude(point.lon, near)];
const miles = (meters) => (meters / 1609.344).toFixed(meters < 160.9 ? 2 : 1) + " mi";
function eta(seconds) {
  if (seconds === null) return "—";
  const total = Math.ceil(seconds);
  const minutes = Math.floor(total / 60);
  if (minutes >= 60) return Math.floor(minutes / 60) + "h " + minutes % 60 + "m";
  return minutes ? minutes + "m " + total % 60 + "s" : total + "s";
}

function drawRoute(fit = false) {
  routeLayer.clearLayers();
  if (mode !== "route" || !plan) return;
  let near = map.getCenter().lng;
  const positions = plan.points.map((point) => {
    const value = mapPoint(point, near);
    near = value[1];
    return value;
  });
  const line = L.polyline(positions, {
    color: plan.source === "osrm" ? "#87dfff" : "#f7c983",
    weight: 4, dashArray: plan.source === "osrm" ? null : "7 8",
  }).addTo(routeLayer);
  if (fit) map.fitBounds(line.getBounds(), {
    paddingTopLeft: [sidebarOffset() + 48, 55], paddingBottomRight: [55, 85], maxZoom: 17,
    animate: !reducedMotion.matches,
  });
}

function showPoint(layer, point, color, radius, fill = 0.85) {
  return L.circleMarker(mapPoint(point), {
    radius, color, weight: 2, fillColor: color, fillOpacity: fill, interactive: false,
  }).addTo(layer);
}

function drawSelection() {
  selectionLayer.clearLayers();
  if (mode === "static") {
    if (pin) showPoint(selectionLayer, pin, "#f7c983", 8);
  } else {
    points.forEach((point, index) => {
      if (point) showPoint(selectionLayer, point, index === points.length - 1 ? "#f7c983" : "#87dfff", index === target ? 8 : 6);
    });
  }
}

function drawLive() {
  const point = currentStatus?.position;
  if (!point) {
    liveLayer.clearLayers();
    liveMarkers = [];
  } else if (liveMarkers.length) {
    const projectedPoint = mapPoint(point);
    liveMarkers.forEach(marker => marker.setLatLng(projectedPoint));
  } else {
    liveMarkers = [
      showPoint(liveLayer, point, "#87dfff", 12, 0.18),
      showPoint(liveLayer, point, "#edfaff", 5),
    ];
  }
}

function updateButtons() {
  const connected = currentStatus?.device != null;
  const activity = currentStatus?.activity ?? "idle";
  const paused = currentStatus?.state === "paused";
  const finished = activity === "route" && currentStatus?.distance_remaining_m === 0 && paused;
  byId("set-location").disabled = !connected || !pin;
  byId("use-current").disabled = !currentStatus?.position;
  byId("play").disabled = !connected || !plan;
  byId("stop").disabled = activity !== "route";
  byId("pause").disabled = !connected || activity === "idle" || finished;
  byId("pause").textContent = paused ? "Resume Location" : "Pause Location";
  byId("restore").disabled = !connected;
  for (const id of ["connect", "mount-ddi", "reveal"]) byId(id).disabled = !byId("device").value;
  const selected = devices.get(byId("device").value);
  byId("enable-wifi").disabled = !selected || !["USB", "Mock"].includes(selected.connection);
  byId("plan").disabled = points.some((point) => !point);
  byId("save-preset").disabled = mode === "static" ? !pin : points.some((point) => !point);
}

function updateStatus(status) {
  currentStatus = status;
  const badges = { disconnected: "Disconnected", connected: "Connected", simulating: "Simulating", paused: "Paused" };
  byId("device-badge").dataset.state = status.state;
  byId("device-badge").title = status.device ? status.device.name + " · " + status.device.connection : "";
  byId("device-badge").lastElementChild.textContent = status.mock
    ? "Mock Mode" + (status.state === "connected" ? "" : " · " + badges[status.state])
    : badges[status.state];
  byId("drift").checked = status.drift;
  byId("live-position").textContent = coordLabel(status.position);
  byId("live-speed-label").textContent = status.speed_limit_mph == null ? "Speed"
    : "Speed · " + Math.round(status.speed_limit_mph) + " limit";
  byId("live-speed").textContent = status.position ? status.speed_mph.toFixed(1) + " mph" : "—";
  byId("live-heading").textContent = status.heading === null ? "—" : Math.round(status.heading) % 360 + "°";
  byId("live-distance").textContent = status.distance_remaining_m === null ? "—" : miles(status.distance_remaining_m);
  byId("live-eta").textContent = eta(status.eta_s);
  if (status.message && (status.event === "device-disconnected" || status.message !== lastStatusMessage)) {
    toast(status.message, status.event === "device-disconnected" || status.state === "disconnected");
  }
  lastStatusMessage = status.message;
  drawLive();
  updateButtons();
}

function deviceKey(device) { return JSON.stringify([device.udid, device.connection]); }

function showDeveloperStatus() {
  const device = devices.get(byId("device").value);
  byId("developer-status").textContent = device?.developer_mode === true ? "Developer Mode is enabled."
    : device?.developer_mode === false ? "Developer Mode is off. Enable it in Settings → Privacy & Security, restart, then confirm."
    : "Connect an unlocked, trusted iPhone to check Developer Mode.";
}

async function refreshDevices() {
  const available = await api("/devices");
  const select = byId("device");
  const active = currentStatus?.device ? deviceKey(currentStatus.device) : "";
  const previous = select.value || active;
  devices.clear();
  select.replaceChildren();
  if (!available.length) select.add(new Option("No iPhone found", ""));
  for (const device of available) {
    const key = deviceKey(device);
    devices.set(key, device);
    const version = device.version ? "iOS " + device.version : "Unlock to identify";
    select.add(new Option(device.connection + " · " + device.name + " · " + version, key));
  }
  if (devices.has(previous)) select.value = previous;
  if (!available.length) byId("device-setup").open = true;
  showDeveloperStatus();
  updateButtons();
}

function selectedDevice() {
  const device = devices.get(byId("device").value);
  if (!device) throw new Error("Select an iPhone first.");
  return { udid: device.udid, connection: device.connection };
}
byId("device").addEventListener("change", () => { showDeveloperStatus(); updateButtons(); });
handle("connect", async () => updateStatus(await api("/devices/connect", "POST", { ...selectedDevice(), tunnel: byId("tunnel").value })));
handle("enable-wifi", async () => {
  const response = await api("/devices/enable-wifi", "POST", selectedDevice());
  toast(response.message);
  await refreshDevices();
});
handle("mount-ddi", async () => toast((await api("/devices/mount-ddi", "POST", { ...selectedDevice(), tunnel: byId("tunnel").value })).message));
handle("reveal", async () => toast((await api("/devices/reveal-developer-mode", "POST", selectedDevice())).message));
handle("restore", async () => updateStatus(await api("/location/clear", "POST", {})));

function chooseMode(value) {
  if (mode !== value) {
    dismissSearch();
    queryInput.value = "";
  }
  mode = value;
  const route = mode === "route";
  byId("static-tab").setAttribute("aria-pressed", !route);
  byId("route-tab").setAttribute("aria-pressed", route);
  byId("static-panel").hidden = route;
  byId("route-panel").hidden = !route;
  byId("point-heading").textContent = route ? "Build a test route" : "Set a test location";
  queryInput.placeholder = route ? "Search for " + pointCaption(target).toLowerCase() : "Search places or addresses";
  renderRouteFields();
  drawRoute();
}

function pointCaption(index) {
  if (index === 0) return "Start";
  if (index === points.length - 1) return "Destination";
  return "Waypoint " + index;
}

function renderRouteFields() {
  if (mode === "route") {
    const targetName = pointCaption(target).toLowerCase();
    byId("map-instruction").textContent = "Click the map or search to set " + targetName + ".";
    queryInput.placeholder = "Search for " + targetName;
  } else {
    byId("map-instruction").textContent = "Search above or click the map to drop a pin.";
  }
  const waypoints = byId("waypoints");
  waypoints.replaceChildren();
  points.forEach((point, index) => {
    const endpoint = index === 0 || index === points.length - 1;
    const button = endpoint ? byId(index === 0 ? "start-point" : "end-point") : document.createElement("button");
    button.className = "point";
    button.setAttribute("aria-pressed", index === target);
    const dot = document.createElement("span");
    dot.className = "point-dot";
    dot.textContent = endpoint ? (index === 0 ? "●" : "◆") : "○";
    const caption = document.createElement("span");
    caption.textContent = pointCaption(index) + (point ? " · " + (pointNames[index] || coordLabel(point)) : "");
    if (point) button.title = coordLabel(point);
    else button.removeAttribute("title");
    button.replaceChildren(dot, caption);
    button.onclick = () => {
      target = index;
      renderRouteFields();
      byId("query").focus();
    };
    if (!endpoint) {
      const row = document.createElement("div");
      row.className = "waypoint-row";
      const remove = document.createElement("button");
      remove.textContent = "×";
      remove.setAttribute("aria-label", "Remove " + pointCaption(index));
      remove.onclick = () => {
        points.splice(index, 1);
        pointNames.splice(index, 1);
        target = Math.max(0, Math.min(points.length - 1, target - (target >= index ? 1 : 0)));
        invalidateRoute();
        renderRouteFields();
      };
      row.append(button, remove);
      waypoints.append(row);
    }
  });
  byId("add-waypoint").disabled = points.length >= 12;
  drawSelection();
  updateButtons();
}

function invalidateRoute() {
  routeVersion++;
  plan = null;
  byId("route-summary").hidden = true;
  refreshPaceControls();
  drawRoute();
}

function choosePoint(point, place = null) {
  if (mode === "static") {
    pin = point;
    const selected = byId("selected-place");
    selected.hidden = !place;
    if (place) {
      selected.firstElementChild.dataset.kind = placeCategory(place.kind);
      byId("selected-title").textContent = place.title || place.label;
      byId("selected-subtitle").textContent = place.subtitle || coordLabel(point);
    }
    byId("latitude").value = point.lat.toFixed(7);
    byId("longitude").value = point.lon.toFixed(7);
  } else {
    points[target] = point;
    pointNames[target] = place ? place.title || place.label : null;
    const empty = points.indexOf(null);
    if (empty !== -1) target = empty;
    invalidateRoute();
  }
  renderRouteFields();
}
map.on("click", ({ latlng }) => {
  dismissSearch();
  choosePoint({ lat: latlng.lat, lon: map.wrapLatLng(latlng).lng });
});
map.on("moveend", () => { drawSelection(); drawRoute(); drawLive(); });
byId("static-tab").onclick = () => chooseMode("static");
byId("route-tab").onclick = () => chooseMode("route");
for (const id of ["latitude", "longitude"]) {
  byId(id).addEventListener("input", () => {
    byId("selected-place").hidden = true;
    const lat = byId("latitude"), lon = byId("longitude");
    pin = lat.value && lon.value && lat.validity.valid && lon.validity.valid
      ? { lat: lat.valueAsNumber, lon: lon.valueAsNumber } : null;
    drawSelection();
    updateButtons();
  });
}
handle("recenter", async () => {
  const point = currentStatus?.position ?? (mode === "route" ? points[target] : pin);
  if (point) centerMap(mapPoint(point), Math.max(map.getZoom(), 15), true);
  else if (plan && mode === "route") drawRoute(true);
  else centerMap(center, 13, true);
});

function placeCategory(kind) {
  if (["park", "garden", "nature_reserve", "beach"].includes(kind)) return "park";
  if (["cafe", "restaurant", "bakery", "fast_food", "bar"].includes(kind)) return "food";
  return "";
}

function searchMessage(message = "") {
  const element = byId("search-meta");
  element.textContent = message;
  element.hidden = !message;
}

function selectPlace(result) {
  dismissSearch();
  choosePoint(result.coordinate, result);
  centerMap(mapPoint(result.coordinate), 16, true);
  queryInput.value = mode === "static" ? result.title || result.label : "";
}

function renderSearch(results, message = "") {
  displayedResults = results;
  activeResult = -1;
  queryInput.removeAttribute("aria-activedescendant");
  searchResults.replaceChildren();
  results.forEach((result, index) => {
    const li = document.createElement("li");
    li.setAttribute("role", "presentation");
    const button = document.createElement("button");
    button.type = "button";
    button.tabIndex = -1;
    button.id = "place-result-" + index;
    button.setAttribute("role", "option");
    button.setAttribute("aria-selected", "false");
    const icon = document.createElement("span");
    icon.className = "place-icon";
    icon.dataset.kind = placeCategory(result.kind);
    icon.setAttribute("aria-hidden", "true");
    const copy = document.createElement("span");
    copy.className = "place-copy";
    const title = document.createElement("strong");
    title.textContent = result.title || result.label.split(",")[0];
    const subtitle = document.createElement("span");
    subtitle.textContent = result.subtitle || result.label.split(",").slice(1).join(",").trim();
    copy.append(title, subtitle);
    button.append(icon, copy);
    button.addEventListener("mousedown", event => event.preventDefault());
    button.onclick = () => selectPlace(result);
    li.append(button);
    searchResults.append(li);
  });
  searchResults.hidden = !results.length;
  queryInput.setAttribute("aria-expanded", String(results.length !== 0));
  searchMessage(message);
}

function dismissSearch() {
  searchVersion++;
  clearTimeout(searchTimer);
  searchController?.abort();
  renderSearch([]);
}

async function findPlaces(query, live) {
  clearTimeout(searchTimer);
  searchController?.abort();
  searchController = new AbortController();
  const version = ++searchVersion;
  const focus = map.wrapLatLng(map.getCenter());
  const params = new URLSearchParams({ q: query, lat: focus.lat.toFixed(3), lon: focus.lng.toFixed(3) });
  const key = live ? "live:" + query.toLowerCase() + ":" + focus.lat.toFixed(1) + ":" + focus.lng.toFixed(1)
    : "submitted:" + query.toLowerCase();
  searchMessage("Searching…");
  try {
    let results = searchCache.get(key);
    if (!results) {
      const endpoint = live ? "/geocode/suggest?" + params : "/geocode?q=" + encodeURIComponent(query);
      results = await api(endpoint, "GET", undefined, searchController.signal);
      if (searchCache.size >= 60) searchCache.delete(searchCache.keys().next().value);
      searchCache.set(key, results);
    }
    if (searchVersion === version) renderSearch(results, results.length ? "" : "No places found.");
  } catch (error) {
    if (searchVersion === version && error.name !== "AbortError") searchMessage(error.message);
  }
}

queryInput.addEventListener("input", () => {
  dismissSearch();
  const query = queryInput.value.trim();
  if (query.length >= 3) searchTimer = setTimeout(() => findPlaces(query, true), 440);
});
queryInput.addEventListener("keydown", (event) => {
  if (event.key === "Escape") {
    dismissSearch();
    return;
  }
  if (event.key === "Enter" && activeResult >= 0) {
    event.preventDefault();
    selectPlace(displayedResults[activeResult]);
    return;
  }
  if (!displayedResults.length || !["ArrowDown", "ArrowUp"].includes(event.key)) return;
  event.preventDefault();
  const change = event.key === "ArrowDown" ? 1 : -1;
  if (activeResult < 0 && change === -1) activeResult = 0;
  activeResult = (activeResult + change + displayedResults.length) % displayedResults.length;
  const options = searchResults.querySelectorAll('[role="option"]');
  options.forEach((option, index) => option.setAttribute("aria-selected", index === activeResult));
  const active = options[activeResult];
  queryInput.setAttribute("aria-activedescendant", active.id);
  active.scrollIntoView({ block: "nearest" });
});
document.addEventListener("pointerdown", (event) => {
  if (!event.target.closest(".search-card")) dismissSearch();
});
byId("search-form").addEventListener("submit", (event) => {
  event.preventDefault();
  const query = queryInput.value.trim();
  if (displayedResults.length) selectPlace(displayedResults[0]);
  else if (query.length >= 3) findPlaces(query, false);
});

function routeRequestBody() { return { points, mode: byId("route-mode").value }; }
function useRoutePace() { return Boolean(plan?.segment_seconds && byId("route-pace").checked); }
function refreshPaceControls() {
  byId("route-pace-row").hidden = !plan?.segment_seconds;
  byId("manual-speed").hidden = useRoutePace();
  byId("motion-variance").hidden = useRoutePace();
}
function playbackOptions() {
  return {
    speed_mph: useRoutePace() ? null : Number(byId("speed").value), realistic: byId("realistic").checked,
    end_behavior: byId("end-behavior").value,
  };
}
handle("add-waypoint", async () => {
  if (points.length >= 12) return;
  target = points.length - 1;
  points.splice(target, 0, null);
  pointNames.splice(target, 0, null);
  invalidateRoute();
  renderRouteFields();
});
handle("use-current", async () => {
  target = 0;
  choosePoint(currentStatus.position);
});
byId("route-mode").addEventListener("change", () => {
  byId("speed").value = byId("route-mode").value === "walk" ? 3 : 30;
  byId("speed-value").value = byId("speed").value + " mph";
  invalidateRoute();
});
handle("plan", async () => {
  const version = routeVersion;
  const request = ++routeRequest;
  const preview = await api("/route/plan", "POST", routeRequestBody());
  if (version !== routeVersion || request !== routeRequest) return;
  plan = preview;
  const summary = byId("route-summary");
  summary.dataset.warning = Boolean(plan.warning);
  const duration = plan.segment_seconds?.reduce((total, seconds) => total + seconds, 0);
  const distance = miles(plan.distance_m);
  summary.textContent = plan.warning ? plan.warning + " · " + distance
    : duration ? distance + " · " + eta(duration) + " estimated"
    : distance + " · Route ETA unavailable";
  summary.hidden = false;
  refreshPaceControls();
  drawRoute(true);
});
handle("set-location", async () => updateStatus(await api("/location/set", "POST", pin)));
handle("play", async () => updateStatus(await api("/route/start", "POST", { plan, options: playbackOptions() })));
handle("stop", async () => updateStatus(await api("/route/stop", "POST", {})));
handle("pause", async () => updateStatus(await api("/location/pause", "POST", { paused: currentStatus.state !== "paused" })));
byId("drift").addEventListener("change", async () => {
  try {
    updateStatus(await api("/location/drift", "POST", { enabled: byId("drift").checked }));
  } catch (error) {
    byId("drift").checked = currentStatus?.drift ?? false;
    toast(error.message, true);
  }
});

function sendOptions() {
  byId("speed-value").value = byId("speed").value + " mph";
  clearTimeout(optionTimer);
  optionTimer = setTimeout(async () => {
    if (currentStatus?.activity !== "route") return;
    try {
      updateStatus(await api("/route/options", "PATCH", playbackOptions()));
    } catch (error) {
      toast(error.message, true);
    }
  }, 180);
}
byId("speed").addEventListener("input", sendOptions);
byId("route-pace").addEventListener("change", () => { refreshPaceControls(); sendOptions(); });
for (const id of ["realistic", "end-behavior"]) byId(id).addEventListener("change", sendOptions);

async function refreshPresets() {
  const presets = await api("/presets");
  const list = byId("presets");
  list.replaceChildren();
  if (!presets.length) {
    const empty = document.createElement("li");
    empty.className = "muted";
    empty.textContent = "No saved presets yet.";
    list.append(empty);
  }
  for (const preset of presets) {
    const row = document.createElement("li");
    const load = document.createElement("button");
    load.className = "preset-load compact";
    load.textContent = preset.name;
    load.title = preset.kind === "route" ? "Load saved route" : "Load saved location";
    load.onclick = () => {
      if (preset.kind === "route") {
        points = preset.route.points;
        pointNames = points.map(() => null);
        target = 0;
        byId("route-mode").value = preset.route.mode;
        byId("route-mode").dispatchEvent(new Event("change"));
        chooseMode("route");
        byId("plan").click();
      } else {
        chooseMode("static");
        choosePoint(preset.coordinate);
        centerMap(mapPoint(preset.coordinate), 15, true);
      }
    };
    const rename = document.createElement("button");
    rename.className = "compact";
    rename.textContent = "Rename";
    rename.onclick = () => {
      const form = document.createElement("form");
      form.className = "inline";
      const input = document.createElement("input");
      input.value = preset.name;
      input.maxLength = 96;
      input.required = true;
      input.setAttribute("aria-label", "New preset name");
      const save = document.createElement("button");
      save.className = "compact";
      save.textContent = "Save";
      const cancel = document.createElement("button");
      cancel.type = "button";
      cancel.className = "compact";
      cancel.textContent = "Cancel";
      cancel.onclick = () => row.replaceChildren(load, rename, remove);
      form.append(input, save, cancel);
      row.replaceChildren(form);
      input.focus();
      input.select();
      form.onsubmit = async (event) => {
        event.preventDefault();
        try {
          await api("/presets/" + preset.id, "PATCH", { name: input.value });
          await refreshPresets();
        } catch (error) { toast(error.message, true); }
      };
    };
    const remove = document.createElement("button");
    remove.className = "compact";
    remove.textContent = "Delete";
    remove.onclick = async () => {
      try {
        await api("/presets/" + preset.id, "DELETE");
        await refreshPresets();
      } catch (error) { toast(error.message, true); }
    };
    row.append(load, rename, remove);
    list.append(row);
  }
}
byId("preset-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const name = byId("preset-name").value;
  const values = mode === "static" ? { name, kind: "location", coordinate: pin } : { name, kind: "route", route: routeRequestBody() };
  try {
    await api("/presets", "POST", values);
    byId("preset-name").value = "";
    await refreshPresets();
    toast("Preset saved.");
  } catch (error) { toast(error.message, true); }
});
byId("presets-drawer").addEventListener("toggle", () => {
  if (byId("presets-drawer").open) refreshPresets().catch((error) => toast(error.message, true));
});
function statusSocket() {
  const scheme = location.protocol === "https:" ? "wss://" : "ws://";
  const socket = new WebSocket(scheme + location.host + "/ws/status");
  socket.onmessage = (event) => updateStatus(JSON.parse(event.data));
  socket.onclose = () => setTimeout(statusSocket, 1500);
}
choosePoint(defaultPlace.coordinate, defaultPlace);
statusSocket();
refreshDevices().catch((error) => toast(error.message, true));
setInterval(() => refreshDevices().catch(() => {}), 5000);
