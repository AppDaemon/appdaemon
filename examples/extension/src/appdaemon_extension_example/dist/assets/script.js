async function refreshStatus() {
  const status = document.querySelector("#status");
  try {
    const response = await fetch("./api/status");
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    const data = await response.json();
    status.textContent = `${data.extension} ${data.version}: ${data.status}`;
  } catch (error) {
    status.textContent = `Request failed: ${error.message}`;
  }
}

document.querySelector("#refresh").addEventListener("click", refreshStatus);
refreshStatus();
