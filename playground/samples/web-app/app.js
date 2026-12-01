const byId = (id) => document.getElementById(id);

// A request: the server counts.
byId("count").addEventListener("click", async () => {
  const response = await fetch("/api/count");
  byId("total").textContent = (await response.json()).count;
});

// A WebSocket: the server sends every message back.
const scheme = location.protocol === "https:" ? "wss" : "ws";
const socket = new WebSocket(`${scheme}://${location.host}/echo`);
socket.addEventListener("open", () => {
  byId("echo").textContent = "ready";
});
socket.addEventListener("message", (event) => {
  byId("echo").textContent = event.data;
});
socket.addEventListener("close", () => {
  byId("echo").textContent = "closed";
});
byId("say").addEventListener("submit", (event) => {
  event.preventDefault();
  if (socket.readyState === WebSocket.OPEN) socket.send(byId("text").value);
});
