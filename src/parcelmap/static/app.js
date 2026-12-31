import * as maplibregl from "/vendor/maplibre-gl.mjs";

const $ = (id) => document.getElementById(id);
const LABEL = {
  ordered: "Ordered", in_transit: "On the way", out_for_delivery: "Out for delivery",
  pickup: "Ready for pickup", exception: "Problem", delivered: "Delivered",
};
const GROUPS = [
  ["Needs attention", ["exception", "pickup"]],
  ["Out for delivery", ["out_for_delivery"]],
  ["On the way", ["in_transit"]],
  ["Ordered, not shipped", ["ordered"]],
  ["Delivered in the last two weeks", ["delivered"]],
];
const LOGIN_ERRORS = {
  expired: "That sign-in took too long. Try again.",
  declined: "Google sign-in was cancelled.",
  google: "Google did not complete the sign-in. Try again.",
  not_allowed: "That Google account is not on this app's allowed list.",
  no_mail_access: "Gmail was not connected: tick the box that allows reading mail.",
};
const urlError = LOGIN_ERRORS[new URLSearchParams(location.search).get("error")];
if (location.search) history.replaceState(null, "", "/");

let state, selected = null, map, pins = [], fitted = false;

// Mail and carrier text is untrusted, so everything goes in as text nodes.
function el(tag, props = {}, ...children) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(props)) {
    if (k in node && !k.startsWith("aria")) node[k] = v;
    else node.setAttribute(k, v);
  }
  node.append(...children.filter((c) => c != null && c !== ""));
  return node;
}

async function api(path, method = "GET", body) {
  const r = await fetch(path, {
    method,
    headers: { "X-Parcelmap": "1", ...(body ? { "Content-Type": "application/json" } : {}) },
    body: body && JSON.stringify(body),
  });
  if (r.status === 401) { showLogin(); throw new Error("Signed out"); }
  const data = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(typeof data.error === "string" ? data.error : "Something went wrong. Try again.");
  return data;
}

function showLogin() {
  $("app").hidden = true;
  $("login").hidden = false;
  $("login-error").hidden = !urlError;
  $("login-error").textContent = urlError ?? "";
}

const name = (p) => p.title || p.merchant || p.number;
const carrier = (p) => p.carrier_name || (p.amazon ? "Amazon" : "");
const day = (s) => new Date(`${s.slice(0, 10)}T12:00:00`);
function eta(p) {
  if (p.status === "delivered") return p.delivered ? new Date(p.delivered).toLocaleDateString([], { month: "short", day: "numeric" }) : "";
  if (p.status === "out_for_delivery") return "Today";
  if (!p.eta) return "";
  const days = Math.round((day(p.eta) - new Date().setHours(12, 0, 0, 0)) / 864e5);
  if (days < 0) return "Overdue";
  if (days === 0) return "Today";
  if (days === 1) return "Tomorrow";
  return day(p.eta).toLocaleDateString([], days < 7 ? { weekday: "long" } : { month: "short", day: "numeric" });
}
const when = (s) => new Date(s).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
const visible = () => state.packages.filter(
  (p) => p.status !== "delivered" || Date.now() - new Date(p.delivered ?? p.updated) < 14 * 864e5);

function renderList() {
  const list = $("list");
  list.replaceChildren();
  const packages = visible();
  for (const [title, statuses] of GROUPS) {
    const rows = packages.filter((p) => statuses.includes(p.status));
    if (!rows.length) continue;
    if (title !== GROUPS[4][0]) rows.sort((a, b) => (a.eta ?? "9").localeCompare(b.eta ?? "9"));
    list.append(el("h2", {}, title));
    for (const p of rows) {
      list.append(el("button", { type: "button", className: "row", onclick: () => select(p.id) },
        el("b", {}, name(p)),
        el("span", { className: "eta" }, eta(p)),
        el("small", {}, [p.title && p.merchant, carrier(p), p.last_event?.location].filter(Boolean).join(", ") || LABEL[p.status])));
    }
  }
  if (!packages.length) {
    list.append(el("p", { className: "empty" }, state.mailboxes.length || state.demo
      ? "No parcels yet. New ones appear here when a shipping email arrives."
      : "Connect Gmail in Settings and parcels will appear here."));
  }
  const bad = state.mailboxes.find((m) => m.error);
  const notice = $("notice");
  notice.replaceChildren();
  if (urlError) notice.append(urlError);
  else if (bad) notice.append(`${bad.email}: ${bad.error} `, el("a", { href: "/auth/gmail" }, "Reconnect Gmail"));
  else if (!state.mailboxes.length && !state.demo) notice.append(el("a", { href: "/auth/gmail" }, "Connect Gmail"), " to find your parcels.");
  else if (state.quota?.remain != null && state.quota.remain < 20) notice.append(`Only ${state.quota.remain} 17TRACK registrations left.`);
  notice.hidden = !notice.childNodes.length;
}

async function select(id) {
  selected = id;
  if (id === null) {
    $("detail").hidden = true;
    $("list").hidden = false;
    drawMap();
    fit(visible().filter((p) => p.status !== "delivered"));
    return;
  }
  let p;
  try { p = await api(`/api/packages/${id}`); } catch { return refresh(); }
  if (selected !== id) return;
  $("list").hidden = true;
  $("detail").hidden = false;
  $("panel").scrollTop = 0;
  renderDetail(p);
  drawMap();
  fit(state.packages.filter((q) => q.id === id));
}

function renderDetail(p) {
  const summary = state.packages.find((q) => q.id === p.id);
  const act = (fn) => async () => { try { await fn(); } catch (e) { alert(e.message); } };
  const located = summary?.route.length;
  const why = located || p.status === "ordered" ? null
    : p.tracking === "rejected" ? `17TRACK could not track this number: ${p.tracking_error} Pick the carrier to try again.`
    : p.amazon || !p.number ? "The shop's emails give no tracking number, so this parcel has a status but no position on the map."
    : p.status === "delivered" ? null
    : !state.tracking ? "Add a 17TRACK key to follow this parcel on the map."
    : "The carrier has not reported a location yet.";
  const link = p.number && !p.amazon && el("a", {
    href: `https://t.17track.net/en#nums=${encodeURIComponent(p.number)}`, target: "_blank", rel: "noreferrer",
  }, "Open in 17TRACK");
  $("detail").replaceChildren(...[
    el("button", { type: "button", onclick: () => select(null) }, "Back to all parcels"),
    el("h2", { className: "title" }, name(p)),
    el("p", {}, el("span", { className: "status", "data-s": p.status }, LABEL[p.status]),
      eta(p) && ` ${p.status === "delivered" ? "" : "arriving "}${{ Overdue: "later than estimated", Today: "today", Tomorrow: "tomorrow" }[eta(p)] ?? eta(p)}`),
    el("p", { className: "muted" }, [p.title && p.merchant, carrier(p)].filter(Boolean).join(", ")),
    p.number && el("p", {}, el("span", { className: "number" }, p.number)),
    ...p.aliases.map((a) => el("p", {}, el("span", { className: "number" }, a), el("span", { className: "muted" }, " local delivery"))),
    why && el("p", { className: "muted" }, why),
    link && el("p", {}, link),
    el("div", { className: "actions" },
      el("button", { type: "button", onclick: () => editDialog(p) }, "Edit"),
      el("button", { type: "button", onclick: act(async () => {
        await api(`/api/packages/${p.id}`, "PATCH", { archived: true }); selected = null; await refresh(); select(null);
      }) }, "Hide"),
      el("button", { type: "button", className: "danger", onclick: act(async () => {
        if (!confirm(`Delete "${name(p)}" and its history?`)) return;
        await api(`/api/packages/${p.id}`, "DELETE"); selected = null; await refresh(); select(null);
      }) }, "Delete")),
    el("h2", {}, "History"),
    el("ol", { className: "timeline" }, ...p.events.map((e) => el("li", {},
      el("div", {}, e.description || "Scanned"),
      el("div", { className: "muted" }, [when(e.time), e.location].filter(Boolean).join(", "))))),
    p.mails.length ? el("h2", {}, "Emails") : "",
    el("ul", { className: "mails" }, ...p.mails.map((m) => el("li", {}, state.demo ? m.subject : el("a", {
      href: `https://mail.google.com/mail/?authuser=${encodeURIComponent(m.mailbox)}#all/${encodeURIComponent(m.message_id)}`,
      target: "_blank", rel: "noreferrer",
    }, m.subject)))),
  ].filter(Boolean));
}

// --- dialogs ---------------------------------------------------------------

function carrierSelect(value) {
  const options = Object.entries(state.carriers).sort((a, b) => a[1].localeCompare(b[1]));
  const s = el("select", { name: "carrier" }, el("option", { value: "" }, "Detect automatically"),
    ...options.map(([k, v]) => el("option", { value: k }, v)));
  s.value = value ?? "";
  return s;
}

function openForm(title, submitLabel, fields, onSubmit) {
  const error = el("p", { className: "error", role: "alert", hidden: true });
  const form = el("form", {}, el("h2", {}, title), ...fields, error, el("div", { className: "actions" },
    el("button", { className: "primary" }, submitLabel),
    el("button", { type: "button", onclick: () => $("dialog").close() }, "Cancel")));
  form.onsubmit = async (e) => {
    e.preventDefault();
    try { await onSubmit(Object.fromEntries(new FormData(form))); $("dialog").close(); }
    catch (err) { error.textContent = err.message; error.hidden = false; }
  };
  $("dialog").replaceChildren(form);
  $("dialog").showModal();
}

$("add").onclick = () => openForm("Add a parcel", "Add parcel", [
  el("label", {}, "Tracking number", el("input", { name: "number", required: true, autocomplete: "off" })),
  el("label", {}, "What is it? (optional)", el("input", { name: "title", autocomplete: "off" })),
  el("label", {}, "Carrier", carrierSelect()),
], async (f) => {
  const { id } = await api("/api/packages", "POST", { number: f.number, title: f.title, carrier: f.carrier ? +f.carrier : null });
  await refresh();
  select(id);
});

function editDialog(p) {
  openForm("Edit parcel", "Save", [
    el("label", {}, "Name", el("input", { name: "title", value: p.title })),
    p.number && !p.amazon ? el("label", {}, "Carrier", carrierSelect(p.carrier)) : "",
  ], async (f) => {
    const changes = { title: f.title };
    if (f.carrier && +f.carrier !== p.carrier) changes.carrier = +f.carrier;
    await api(`/api/packages/${p.id}`, "PATCH", changes);
    await refresh();
    select(p.id);
  });
}

$("settings").onclick = () => {
  const close = () => $("dialog").close();
  $("dialog").replaceChildren(
    el("h2", {}, "Settings"),
    el("h3", {}, "Gmail"),
    ...state.mailboxes.flatMap((m) => [
      el("p", { className: m.error ? "error" : "" }, `${m.email}: ${m.error ?? (m.last_sync ? `checked ${when(m.last_sync)}` : "first check running")}`),
      el("button", { type: "button", onclick: async () => { await api(`/api/mailboxes/${encodeURIComponent(m.email)}`, "DELETE"); close(); refresh(); } }, "Disconnect"), " ",
    ]),
    state.demo ? el("p", { className: "muted" }, "Demo mode: these parcels are invented.")
      : el("a", { className: "button", href: "/auth/gmail" }, state.mailboxes.length ? "Reconnect Gmail" : "Connect Gmail"),
    el("h3", {}, "17TRACK"),
    el("p", {}, !state.tracking ? "No key set. Parcels get their status from emails only."
      : state.quota ? `${state.quota.remain} of ${state.quota.total} registrations left. Each new parcel uses one.` : "Connected."),
    el("h3", {}, "Account"),
    el("p", {}, state.user),
    el("div", { className: "actions" },
      el("button", { type: "button", onclick: async () => { await api("/api/sync", "POST"); close(); setTimeout(refresh, 5000); } }, "Check mail now"),
      el("button", { type: "button", onclick: async () => { await api("/auth/logout", "POST"); location.reload(); } }, "Sign out"),
      el("button", { type: "button", onclick: close }, "Close")));
  $("dialog").showModal();
};

// --- map -------------------------------------------------------------------

const dark = matchMedia("(prefers-color-scheme: dark)");
const styleUrl = () => `https://tiles.openfreemap.org/styles/${dark.matches ? "dark" : "positron"}`;
const color = (s) => getComputedStyle(document.documentElement).getPropertyValue(`--${s}`).trim();
const rad = Math.PI / 180;

// Great-circle path; longitudes run past 180 so Pacific routes do not wrap back.
function arc([lon1, lat1], [lon2, lat2], steps = 48) {
  const v = (lon, lat) => [Math.cos(lat * rad) * Math.cos(lon * rad), Math.cos(lat * rad) * Math.sin(lon * rad), Math.sin(lat * rad)];
  const a = v(lon1, lat1), b = v(lon2, lat2);
  const angle = Math.acos(Math.min(1, Math.max(-1, a[0] * b[0] + a[1] * b[1] + a[2] * b[2])));
  if (angle < 1e-6) return [[lon1, lat1]];
  const out = [];
  let previous = lon1;
  for (let i = 0; i <= steps; i++) {
    const p = Math.sin((1 - i / steps) * angle) / Math.sin(angle), q = Math.sin((i / steps) * angle) / Math.sin(angle);
    const [x, y, z] = a.map((n, k) => n * p + b[k] * q);
    let lon = Math.atan2(y, x) / rad;
    while (lon - previous > 180) lon -= 360;
    while (lon - previous < -180) lon += 360;
    previous = lon;
    out.push([lon, Math.atan2(z, Math.hypot(x, y)) / rad]);
  }
  return out;
}
function middle(points) {
  let x = 0, y = 0, z = 0;
  for (const [lon, lat] of points) {
    x += Math.cos(lat * rad) * Math.cos(lon * rad);
    y += Math.cos(lat * rad) * Math.sin(lon * rad);
    z += Math.sin(lat * rad);
  }
  return [Math.atan2(y, x) / rad, Math.max(-50, Math.min(50, Math.atan2(z, Math.hypot(x, y)) / rad))];
}
function path(points) {
  const line = [];
  for (let i = 1; i < points.length; i++) {
    const from = line.at(-1) ?? points[i - 1];
    line.push(...arc(from, points[i]).slice(line.length ? 1 : 0));
  }
  return line;
}

function drawMap() {
  if (!map?.getSource("routes")) return;
  const features = [];
  pins.forEach((m) => m.remove());
  pins = [];
  if (state.home) pins.push(new maplibregl.Marker({ element: el("div", { className: "home-pin", title: state.home.label }) })
    .setLngLat([state.home.lon, state.home.lat]).addTo(map));
  const shown = selected ? state.packages.filter((p) => p.id === selected) : visible().filter((p) => p.status !== "delivered");
  const at = {};
  for (const p of shown) {
    if (!p.route.length) continue;
    const points = p.route.map((r) => [r.lon, r.lat]);
    const props = { color: color(p.status), width: selected ? 3.5 : 2 };
    const travelled = path(points);
    const add = (coordinates, ahead) => coordinates.length > 1 &&
      features.push({ type: "Feature", properties: { ...props, ahead }, geometry: { type: "LineString", coordinates } });
    add(travelled, false);
    if (state.home && p.status !== "delivered") add(arc(travelled.at(-1) ?? points.at(-1), [state.home.lon, state.home.lat]), true);
    if (selected) for (const coordinates of points) features.push({ type: "Feature", properties: props, geometry: { type: "Point", coordinates } });
    // Parcels in the same city sit side by side instead of on top of each other.
    const here = points.at(-1), key = here.join(), n = (at[key] = (at[key] ?? -1) + 1);
    const pin = el("button", { type: "button", className: "pin", title: `${name(p)}: ${LABEL[p.status]}`, "aria-pressed": String(p.id === selected), onclick: () => select(p.id) });
    pin.setAttribute("aria-label", pin.title);
    pin.style.setProperty("--c", color(p.status));
    pins.push(new maplibregl.Marker({ element: pin, offset: [n * 14, 0] }).setLngLat(here).addTo(map));
  }
  map.getSource("routes").setData({ type: "FeatureCollection", features });
}

function fit(packages) {
  if (!map) return;
  const points = packages.flatMap((p) => p.route.map((r) => [r.lon, r.lat]));
  if (!points.length) return;
  if (state.home) points.push([state.home.lon, state.home.lat]);
  // Measure along the routes so a Pacific crossing is framed over the Pacific.
  const line = path(points).concat(points.length === 1 ? points : []);
  const lons = line.map((c) => c[0]), lats = line.map((c) => c[1]);
  const west = Math.min(...lons), east = Math.max(...lons);
  const still = matchMedia("(prefers-reduced-motion: reduce)").matches;
  if (east - west > 100) {
    // Half a globe is visible: face the middle of the route, or for the
    // overview the middle of where the parcels are now and home.
    const now = packages.filter((p) => p.route.length).map((p) => [p.route.at(-1).lon, p.route.at(-1).lat]);
    const home = state.home ? [[state.home.lon, state.home.lat]] : [];
    map.flyTo({ center: middle(packages.length === 1 ? line : [...now, ...home]), zoom: innerWidth < 760 ? 0.6 : 1.7, animate: !still });
  } else {
    map.fitBounds([[west, Math.min(...lats)], [east, Math.max(...lats)]], { padding: 70, maxZoom: 7, animate: !still });
  }
}

function startMap() {
  try {
    map = new maplibregl.Map({ container: "map", style: styleUrl(), center: state.home ? [state.home.lon, state.home.lat] : [-140, 35], zoom: 1.6, attributionControl: { compact: true } });
  } catch {
    $("map").append(el("p", { className: "empty" }, "This browser cannot draw the map (WebGL is off). The list still works."));
    return;
  }
  map.addControl(new maplibregl.NavigationControl({ showCompass: false }));
  map.on("style.load", () => {
    map.setProjection({ type: "globe" });
    if (dark.matches) { // the stock dark style has almost no land/water contrast
      const paint = (layer, property, value) => map.getLayer(layer) && map.setPaintProperty(layer, property, value);
      paint("background", "background-color", "#2b3440");
      paint("water", "fill-color", "#131b26");
      for (const ice of ["landcover_ice_shelf", "landcover_glacier"]) paint(ice, "fill-color", "#36414f");
    }
    map.addSource("routes", { type: "geojson", data: { type: "FeatureCollection", features: [] } });
    const line = { type: "line", source: "routes", layout: { "line-cap": "round", "line-join": "round" } };
    map.addLayer({ ...line, id: "travelled", filter: ["==", ["get", "ahead"], false], paint: { "line-color": ["get", "color"], "line-width": ["get", "width"] } });
    map.addLayer({ ...line, id: "ahead", filter: ["==", ["get", "ahead"], true], paint: { "line-color": ["get", "color"], "line-width": ["get", "width"], "line-dasharray": [0.5, 2.5], "line-opacity": 0.75 } });
    map.addLayer({ id: "stops", type: "circle", source: "routes", filter: ["==", ["geometry-type"], "Point"], paint: { "circle-radius": 4.5, "circle-color": "#fff", "circle-stroke-color": ["get", "color"], "circle-stroke-width": 2.5 } });
    drawMap();
    if (!fitted) { fitted = true; fit(visible().filter((p) => p.status !== "delivered")); }
  });
  dark.addEventListener("change", () => map.setStyle(styleUrl()));
}

async function refresh() {
  state = await api("/api/state");
  $("app").hidden = false;
  $("login").hidden = true;
  renderList();
  if (!map) startMap(); else drawMap();
}

refresh().catch(() => {});
setInterval(() => { if (!document.hidden && state && !$("dialog").open) refresh().catch(() => {}); }, 60_000);
