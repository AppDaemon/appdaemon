const options = new URLSearchParams(location.search);
const locale = options.get("locale");
if (locale && /^[A-Za-z0-9-]+$/.test(locale)) document.documentElement.lang = locale;
document.documentElement.dataset.theme = options.get("theme") || "";

const field = document.querySelector("#greeting");
const status = document.querySelector("#status");
const form = document.querySelector("#settings");
const pending = new Map();
let sequence = 0;
let port;

async function standalone(method, body) {
  const headers = {};
  if (body !== undefined) headers["Content-Type"] = "application/json";
  if (method !== "GET") {
    const response = await fetch("/api/appdaemon/auth/csrf");
    if (!response.ok) throw new Error("Cannot obtain authorization");
    headers["X-CSRF-Token"] = (await response.json()).csrf_token;
  }
  const response = await fetch("/example/api/configuration", {
    method, headers, body: body === undefined ? undefined : JSON.stringify(body),
    credentials: "same-origin", redirect: "error",
  });
  return { status: response.status, data: await response.json() };
}

function request(method, body) {
  if (!port) return standalone(method, body);
  const id = String(++sequence);
  return new Promise((resolve, reject) => {
    pending.set(id, { resolve, reject });
    const message = { type: "request", id, path: "/api/configuration", method };
    if (body !== undefined) message.bodyJson = JSON.stringify(body);
    port.postMessage(message);
  });
}

async function load() {
  try {
    const result = await request("GET");
    if (result.status !== 200) throw new Error(`HTTP ${result.status}`);
    field.value = result.data.greeting;
    status.textContent = "Ready";
  } catch (error) {
    status.textContent = `Unable to load settings: ${error.message}`;
  }
}

form.addEventListener("submit", async (event) => {
  event.preventDefault();
  try {
    const result = await request("POST", { greeting: field.value });
    if (result.status !== 200) throw new Error(`HTTP ${result.status}`);
    status.textContent = "Saved";
  } catch (error) {
    status.textContent = `Unable to save settings: ${error.message}`;
  }
});

const nonce = new URLSearchParams(location.hash.slice(1)).get("ad-config");
if (window.parent !== window && nonce) {
  const channel = new MessageChannel();
  port = channel.port1;
  port.onmessage = ({ data }) => {
    if (data.type === "connected" && data.version === 1) {
      void load();
      return;
    }
    if (data.type !== "response" || !pending.has(data.id)) return;
    const handler = pending.get(data.id);
    pending.delete(data.id);
    if (data.error) handler.reject(new Error(data.error));
    else handler.resolve({ status: data.status, data: data.json === null ? null : JSON.parse(data.json) });
  };
  window.parent.postMessage(
    { type: "appdaemon.configuration.connect", version: 1, nonce },
    location.origin,
    [channel.port2],
  );
} else {
  void load();
}
