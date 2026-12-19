// Egress proxy for the agents' browser container.
//
// Chromium is started with --proxy-server pointing here, so every page request
// passes through this check: the destination host is resolved, and the request is
// refused unless EVERY address is public. The connection then goes to the address
// that was checked (no second DNS lookup, so no DNS-rebinding race). This keeps
// pages away from your machine (the Docker host), your LAN, and cloud metadata
// endpoints. Playwright MCP's own --blocked-origins is documented as not being a
// security boundary, which is why this exists.

const http = require("http");
const net = require("net");
const dns = require("dns").promises;

const PORT = 8899;

function v4Private(ip) {
  const [a, b] = ip.split(".").map(Number);
  return a === 0 || a === 10 || a === 127 || a >= 224 ||
    (a === 100 && b >= 64 && b <= 127) ||   // carrier-grade NAT
    (a === 169 && b === 254) ||             // link-local, cloud metadata
    (a === 172 && b >= 16 && b <= 31) ||
    (a === 192 && b === 168) ||
    (a === 192 && b === 0) ||
    (a === 198 && (b === 18 || b === 19));  // benchmarking
}

function isPublic(ip) {
  if (net.isIPv4(ip)) return !v4Private(ip);
  const x = ip.toLowerCase();
  const mapped = x.match(/^::ffff:(\d+\.\d+\.\d+\.\d+)$/);
  if (mapped) return !v4Private(mapped[1]);
  return !(x === "::" || x === "::1" || x.startsWith("fc") || x.startsWith("fd") ||
           x.startsWith("fe8") || x.startsWith("fe9") || x.startsWith("fea") ||
           x.startsWith("feb") || x.startsWith("ff"));
}

async function resolvePublic(host) {
  host = host.replace(/^\[|\]$/g, "");
  const addrs = net.isIP(host) ? [host]
    : (await dns.lookup(host, { all: true })).map(a => a.address);
  if (!addrs.length || !addrs.every(isPublic)) {
    throw new Error(`blocked: ${host} is not a public internet address`);
  }
  return addrs[0];
}

function refuse(socketOrRes, msg) {
  if (socketOrRes.writeHead) {
    socketOrRes.writeHead(403, { "content-type": "text/plain" });
    socketOrRes.end(msg);
  } else {
    socketOrRes.end(`HTTP/1.1 403 Forbidden\r\ncontent-type: text/plain\r\n\r\n${msg}`);
  }
}

const server = http.createServer(async (req, res) => {   // plain http://
  let url;
  try { url = new URL(req.url); } catch { return refuse(res, "bad request"); }
  try {
    const ip = await resolvePublic(url.hostname);
    const upstream = http.request({
      host: ip, port: url.port || 80, method: req.method,
      path: url.pathname + url.search,
      headers: { ...req.headers, host: url.host },
    }, up => { res.writeHead(up.statusCode, up.headers); up.pipe(res); });
    upstream.on("error", e => refuse(res, e.message));
    req.pipe(upstream);
  } catch (e) { refuse(res, e.message); }
});

server.on("connect", async (req, client, head) => {      // https:// tunnels
  const [host, port] = req.url.split(/:(?=\d+$)/);
  try {
    const ip = await resolvePublic(host);
    const upstream = net.connect(Number(port) || 443, ip, () => {
      client.write("HTTP/1.1 200 Connection Established\r\n\r\n");
      upstream.write(head);
      upstream.pipe(client);
      client.pipe(upstream);
    });
    upstream.on("error", () => client.destroy());
    client.on("error", () => upstream.destroy());
  } catch (e) { refuse(client, e.message); }
});

server.listen(PORT, "127.0.0.1", () => console.log(`egress proxy on 127.0.0.1:${PORT}`));
