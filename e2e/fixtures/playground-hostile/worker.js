// A worker from the container; as a shared worker the address comes by its port.
const go = (url) => fetch(url, { mode: "no-cors", credentials: "include" }).catch(() => {});
onmessage = ({ data }) => go(data);
