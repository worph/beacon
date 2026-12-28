# Beacon Integration Guide

How to make your MCP server discoverable by the Beacon aggregator.

## Overview

Beacon discovers MCP servers via UDP multicast (group `239.255.99.1`) and broadcast on a shared Docker network. It is a local-only discovery protocol — there is no authentication of announcements and all responses are trusted unconditionally. Any container on the shared network can announce itself as any server. Do not expose Beacon or the discovery network to untrusted networks.

Your server needs to do two things:

1. **Listen for UDP discovery requests** on port `9099` and respond with a manifest
2. **Serve MCP over HTTP** at `/mcp` (streamable HTTP transport, port `9099` by default but configurable)

You can implement the UDP protocol directly (~30 lines) or use one of the provided SDKs: Python (below) or Node.js (`sdk/node/mcp-announce.js`, which exports `createDiscoveryResponder`).

## Quick Start (Python SDK)

### Install

```bash
pip install /path/to/sdk/python/
# or in a Dockerfile:
COPY sdk/python/ /app/sdk/python/
RUN pip install /app/sdk/python/
```

### Usage

```python
import asyncio
import uvicorn
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings
from mcp_announce import create_discovery_responder

# 1. Create your MCP server
mcp = FastMCP(
    "my-server",
    # Required: disable DNS rebinding protection for container-to-container calls
    transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    # Required: stateless mode for aggregator proxy compatibility
    stateless_http=True,
)

# 2. Define your tools
@mcp.tool()
def hello(name: str) -> str:
    """Say hello."""
    return f"Hello, {name}!"

# 3. Declare tool schemas for discovery
TOOL_DEFS = [
    {
        "name": "hello",
        "description": "Say hello.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Name to greet"},
            },
            "required": ["name"],
        },
    },
]

# 4. Run both UDP responder and HTTP server
async def main():
    transport = await create_discovery_responder(
        name="my-server",           # Unique server name (used in tool namespacing)
        description="My MCP server",
        tools=TOOL_DEFS,            # Tool schemas for discovery
        port=9099,                  # HTTP port (must match uvicorn)
        listen_port=9099,           # UDP port (must be 9099)
    )

    app = mcp.streamable_http_app()
    config = uvicorn.Config(app, host="0.0.0.0", port=9099, log_level="info")
    server = uvicorn.Server(config)

    try:
        await server.serve()
    finally:
        transport.close()

if __name__ == "__main__":
    asyncio.run(main())
```

### Dockerfile

```dockerfile
FROM python:3.13-slim

WORKDIR /app
RUN pip install --no-cache-dir 'mcp>=1.26.0,<2' 'uvicorn[standard]'

# Install the discovery SDK
COPY sdk/python/ /app/sdk/python/
RUN pip install --no-cache-dir /app/sdk/python/

COPY server.py .

EXPOSE 9099/tcp
EXPOSE 9099/udp

CMD ["python", "server.py"]
```

### docker-compose.yml

Add your server to the `mcp-net` network alongside the aggregator:

```yaml
# In your server's own docker-compose.yml (separate from Beacon's stack)
services:
  my-server:
    build: ./my-server
    networks:
      - mcp-net

networks:
  mcp-net:
    external: true  # Created with: docker network create mcp-net
```

## UDP Discovery Protocol

If you're not using one of the SDKs (Python or Node.js), implement the protocol directly. A responder answers three UDP requests, always as a unicast reply to the sender's address and port.

### Discovery Request (from aggregator)

The aggregator sends this JSON to both multicast group `239.255.99.1:9099` and broadcast `255.255.255.255:9099`:

```json
{"type": "discovery", "ack": "1", "mcp_url": "http://beacon:9300/mcp"}
```

`mcp_url` is Beacon's own MCP URL (set by its `MCP_URL` variable); the SDKs pass it to the optional `on_discovery` (Python) / `onDiscovery` (Node.js) callback.

An aggregator that predates ack mode sends `{"type": "discovery"}`. Every field is a string, so a responder may decode the request into a string map.

### Ack (from your server, when the request has `ack`)

Reply with exactly **8 bytes**, not JSON: the ASCII magic `BCNA`, then the FNV-1a 32-bit hash of your announce JSON (the exact bytes you would send as the manifest), big-endian. A process hosting several servers sends one ack per server.

Why: every server answers a sweep at the same instant. Full manifests (tens of KB each) arrive at the aggregator as one burst, overflow its socket's receive buffer, and the kernel drops whole replies — servers then vanish from the registry for a cycle at random. Acks cannot overflow it.

### Manifest Request (from aggregator, 1:1)

When the aggregator has not seen an ack's hash from that address before, it asks for the manifest directly, on a socket of its own, retrying up to 3 times:

```json
{"type": "manifest", "rev": "9f1c03ab"}
```

Reply with your announce JSON (below). `rev` is the ack's hash as 8 lowercase hex digits; a responder serving one manifest may ignore it, one serving several replies with the manifest whose hash matches. The aggregator caches manifests by address and hash, so a server whose manifest is unchanged costs one 8-byte ack per sweep.

### Legacy Discovery (no `ack`)

Reply to a discovery request without `ack` with the full announce JSON, as before. This keeps older aggregators working with your server, and the aggregator still accepts a full announce from responders that predate ack mode.

Discovery responders must join multicast group `239.255.99.1` to receive packets on networks where broadcast is not forwarded (e.g. plain `docker network create`). The SDKs handle this automatically.

### Announce (your manifest)

The reply to a manifest request, and to a legacy discovery request:

```json
{
  "type": "announce",
  "name": "my-server",
  "description": "What this server does",
  "port": 9099,
  "tools": [
    {
      "name": "tool_name",
      "description": "What this tool does",
      "inputSchema": {
        "type": "object",
        "properties": {
          "param1": {"type": "string", "description": "A parameter"}
        },
        "required": ["param1"]
      }
    }
  ]
}
```

### Field Reference

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `type` | string | yes | Must be `"announce"` |
| `name` | string | yes | Unique server name. Used for tool namespacing (`{name}__{tool}`). Use lowercase with hyphens. |
| `description` | string | no | Human-readable description shown in the web UI |
| `port` | integer | no | HTTP port serving MCP (default: `9099`) |
| `tools` | array | no | Tool definitions following MCP's Tool schema |
| `path` | string | no | HTTP path serving MCP (default: `/mcp`) |
| `auth` | object | no | Auth Beacon sends when calling your server, e.g. `{"type": "bearer", "token": "..."}` |

### Tool Schema

Each tool in the `tools` array follows the MCP Tool format:

| Field | Type | Required | Description |
|-------|------|----------|-------------|
| `name` | string | yes | Tool name (no namespace prefix — aggregator adds it) |
| `description` | string | yes | What the tool does |
| `inputSchema` | object | no | JSON Schema for the tool's input parameters |

If any tool omits `inputSchema`, or `tools` is empty, Beacon fetches the full definitions by running `tools/list` against your MCP endpoint over HTTP. Large servers can therefore announce only `{name, description}` per tool and still fit in one 64 KB UDP datagram.

## MCP Server Requirements

Your MCP server must:

1. **Serve on `/mcp`** — the aggregator connects to `http://{ip}:{port}/mcp` (or the `path` you announce)
2. **Use streamable HTTP transport** — SSE and stdio are not supported
3. **Disable DNS rebinding protection** — the aggregator connects by container IP, not `localhost`
4. **Use stateless HTTP mode** — the aggregator creates a fresh connection per tool call

## How Tool Namespacing Works

When the aggregator discovers your server named `my-server` with a tool called `hello`, it exposes that tool as `my-server__hello` (double underscore separator).

LLM clients see and call the namespaced name. The aggregator strips the prefix and proxies the call to your server using the original tool name.

**Naming rules:**
- Server names must be unique across all discovered servers
- Tool names must be unique within a single server
- Avoid `__` in server names or tool names

## Implementing in Other Languages

The protocol is language-agnostic. You need:

1. A UDP socket listening on port `9099`, joined to multicast group `239.255.99.1`, that answers discovery with an ack (or, without `ack`, the announce JSON) and a manifest request with the announce JSON
2. An MCP server using streamable HTTP transport on port `9099` at path `/mcp`

### Go Example (UDP responder only)

```go
func listenDiscovery(manifest []byte) {
    h := fnv.New32a()
    h.Write(manifest)
    ack := binary.BigEndian.AppendUint32([]byte("BCNA"), h.Sum32())

    group := &net.UDPAddr{IP: net.ParseIP("239.255.99.1"), Port: 9099}
    conn, _ := net.ListenMulticastUDP("udp4", nil, group)
    defer conn.Close()

    buf := make([]byte, 1024)
    for {
        n, remote, _ := conn.ReadFromUDP(buf)
        var msg map[string]string
        json.Unmarshal(buf[:n], &msg)
        switch {
        case msg["type"] == "discovery" && msg["ack"] != "":
            conn.WriteToUDP(ack, remote)
        case msg["type"] == "discovery", msg["type"] == "manifest":
            conn.WriteToUDP(manifest, remote)
        }
    }
}
```

### Node.js Example (UDP responder only)

```javascript
const dgram = require('dgram');
const server = dgram.createSocket('udp4');

const manifest = JSON.stringify({
  type: 'announce',
  name: 'my-server',
  description: 'My MCP server',
  port: 9099,
  tools: [/* ... */],
});

let h = 0x811c9dc5; // FNV-1a 32
for (const b of Buffer.from(manifest)) h = Math.imul(h ^ b, 0x01000193) >>> 0;
const ack = Buffer.alloc(8);
ack.write('BCNA');
ack.writeUInt32BE(h, 4);

server.on('message', (msg, rinfo) => {
  const data = JSON.parse(msg);
  if (data.type === 'discovery') {
    server.send(data.ack ? ack : manifest, rinfo.port, rinfo.address);
  } else if (data.type === 'manifest') {
    server.send(manifest, rinfo.port, rinfo.address);
  }
});

server.bind(9099, () => server.addMembership('239.255.99.1'));
```

## Environment Variables

The SDK respects no environment variables, but the mock servers use these conventions:

| Variable | Default | Description |
|----------|---------|-------------|
| `MCP_PORT` | `9099` | HTTP port for MCP server |
| `DISCOVERY_PORT` | `9099` | UDP port for discovery |

## Troubleshooting

**Server not discovered:**
- Verify your container is on the same Docker network as the aggregator (e.g. `mcp-net`)
- Check that UDP port 9099 is exposed in your Dockerfile
- Trigger manual discovery: `curl -X POST http://localhost:9300/api/discover`

**421 Misdirected Request when aggregator calls tools:**
- You need `transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False)` in your FastMCP config
- The aggregator connects by container IP, which won't match the default `localhost` allowlist

**Tools listed but calls fail:**
- Ensure `stateless_http=True` in your FastMCP config
- Verify your MCP server is at `/mcp` (the default for FastMCP)

**Tool schema mismatch:**
- The `TOOL_DEFS` you pass to `create_discovery_responder` are what the aggregator shows to clients
- These must match your actual `@mcp.tool()` definitions — mismatches will cause call failures
