#!/bin/sh
# Trial host for mcp.tukakama.com on a free Paperspace notebook.
# Usage:
#   TUNNEL_TOKEN=... LWRAP_HTTP_PASSWORD=... sh paperspace-public.sh
# Clones lwrap, builds a disposable public room, starts the generic
# HTTP driver on localhost:8765 and the Cloudflare Tunnel in front.
set -eu
: "${TUNNEL_TOKEN:?set TUNNEL_TOKEN}"
: "${LWRAP_HTTP_PASSWORD:?set LWRAP_HTTP_PASSWORD}"
WORK="${WORK:-$HOME/mcp-public}"
mkdir -p "$WORK" && cd "$WORK"
if [ ! -d lwrap ]; then
  git clone --depth 1 https://github.com/chikaharu/lwrap.git
fi
if [ ! -x cloudflared ]; then
  curl -fsSL -o cloudflared \
    https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-linux-amd64
  chmod +x cloudflared
fi
if [ ! -d rootfs/bin ]; then
  mkdir -p rootfs
  curl -fsSL https://dl-cdn.alpinelinux.org/alpine/v3.20/releases/x86_64/alpine-minirootfs-3.20.3-x86_64.tar.gz \
    | tar -xz -C rootfs
  mkdir -p rootfs/work rootfs/tmp rootfs/home rootfs/root
fi
python3 lwrap/sf_builder.py lwrap/spec_lwrap.json --outdir lwrap
cat > rooms.json <<EOF
{"rooms": {"public": {"description": "disposable public room", "rootfs": "$WORK/rootfs"}}}
EOF
sudo sysctl -w kernel.apparmor_restrict_unprivileged_userns=0 2>/dev/null || true
sudo sysctl -w kernel.unprivileged_userns_clone=1 2>/dev/null || true
export LWRAP_HTTP_PUBLIC_URL="https://mcp.tukakama.com"
export MCP_HTTP_ALLOWED_ROOMS="public"
export MCP_HTTP_DENY_TOOLS="lwrap_build"
export LWRAP_ROOMS_JSON="$WORK/rooms.json"
pkill -f mcp_http_driver.py 2>/dev/null || true
pkill -f "cloudflared tunnel" 2>/dev/null || true
nohup python3 lwrap/mcp_http_driver.py --host 127.0.0.1 --port 8765 \
  -- python3 lwrap/mcp_server.py > driver.log 2>&1 &
TUNNEL_TOKEN="$TUNNEL_TOKEN" nohup ./cloudflared tunnel --protocol http2 run \
  > tunnel.log 2>&1 &
sleep 3
curl -s http://127.0.0.1:8765/healthz; echo
tail -n 5 tunnel.log
