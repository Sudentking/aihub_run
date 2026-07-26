# AIHub Run — Dual-Layer LLM Proxy with Vision-Aware Routing

A production-ready dual-layer proxy for AIHub API, combining **provider-level optimal group routing** (AIHubRouter) with **request-level retry/failover** (LLM Retry Proxy). Features automatic vision-capability detection and routing — image requests are automatically directed to groups that support vision processing.

## Architecture

```
Client (Hermes / any OpenAI-compatible client)
  │
  ▼
LLM Retry Proxy (:8080/v1)
  ├─ Request-level retry & failover
  ├─ Key pool management (cost/TTFT/balanced)
  ├─ Vision-aware routing (detects image_url in body)
  │
  ▼
AIHub API (aihub.top / custom upstream)
  ▲
  │
AIHub Router (every 60s)
  ├─ Monitors provider availability & latency
  ├─ Scores groups by price × speed
  ├─ Distributes keys across top 3 groups
  └─ Probes vision capability every 300s (default)
```

## Quick Start

### Prerequisites
- Python 3.11+
- AIHub account with API keys

### 1. Clone & Install

```bash
git clone https://github.com/Sudentking/aihub_run.git
cd aihub_run

# LLM Retry Proxy dependencies
pip install -r llm-retry-proxy/requirements.txt
# AIHub Router only needs: requests
```

### 2. Configure Credentials

```bash
# --- LLM Retry Proxy ---
cp llm-retry-proxy/.env.example llm-retry-proxy/.env
# Edit .env: set UPSTREAM_URL, PROXY_API_KEY, KEY_POOL_FILE
vim llm-retry-proxy/.env

# --- AIHub Router ---
cp aihub-router/.env.example aihub-router/.env
# Edit .env: set AIHUB_EMAIL, AIHUB_PASSWORD
vim aihub-router/.env

# --- Key Pool ---
cp llm-retry-proxy/key_pool.csv.example llm-retry-proxy/key_pool.csv
# Add your AIHub API keys with sort values (lower = cheaper)
vim llm-retry-proxy/key_pool.csv
```

### 3. Start Services

```bash
# Option A: Direct run
python3 llm-retry-proxy/main.py &          # Start proxy on :8080
bash aihub-router/run.sh &                 # Start router

# Option B: Systemd
sudo cp systemd/*.service /etc/systemd/system/
# Edit service files: replace YOUR_USER and /path/to/aihub-run
sudo systemctl daemon-reload
sudo systemctl enable --now llm-retry-proxy
sudo systemctl enable --now aihub-router
```

## Components

### AIHub Router

Periodically monitors AIHub provider availability, scores groups by price and speed, and distributes API keys across the optimal groups.

```bash
bash aihub-router/run.sh
# Or with custom options:
python3 aihub-router/aihub_router.py \
  --email your@email.com --password-stdin \
  --mode speed \                # economy | balanced | speed
  --interval 60 \               # routing interval (seconds)
  --probe-interval 300          # vision probe interval (seconds)
```

**Modes:**
| Mode | Price Weight | Speed Weight | Use Case |
|------|-------------|-------------|----------|
| `economy` | 98% | 2% | Lowest cost |
| `balanced` | 90% | 10% | Default |
| `speed` | 75% | 25% | Lowest latency |

**Vision Probe** (enabled by default, no flag needed):
- Every `--probe-interval` seconds, sends a 1×1 PNG test request to each group
- Capable groups are saved to `~/.config/aihub-router/vision_cache.json`
- Groups with vision support automatically get priority in image request routing

### LLM Retry Proxy

Transparent reverse proxy that handles retry, failover, key pool management, and vision-aware routing.

**Key features:**
- Retry on 5xx, 429, connection errors
- Key pool: multiple API keys with cost/speed-based selection
- Key cooling: marks failed keys with cooldown to avoid retry storms
- TTFT tracking: EWMA-based latency monitoring for each group
- **Vision routing**: detects `image_url` in request body, routes to vision-capable group only
- **Cheapest fallback**: when vision group keys are exhausted, falls back to cheapest vision-capable key
- DLP: data loss prevention (credit card / secret detection)
- Detailed logging per request

**Environment Variables (`.env`):**

| Variable | Default | Description |
|----------|---------|-------------|
| `UPSTREAM_URL` | — | AIHub API endpoint |
| `PROVIDER` | `aihub` | Provider label for logging |
| `PROXY_API_KEY` | — | API key clients must send |
| `KEY_POOL_FILE` | — | Path to key pool CSV |
| `KEY_HEDGE_MODE` | `off` | `off` (serial), `race` (concurrent), `stagger` |
| `RETRY_INTERVAL` | `1` | Base retry interval (seconds) |
| `RETRY_MAX` | `2` | Max retries per request |

## ✨ Vision-Aware Routing

This is the key unique feature — the proxy automatically handles image understanding requests.

### How It Works

```
1. AIHubRouter probes groups every ~300s with a 1×1 PNG test
2. Results saved to ~/.config/aihub-router/vision_cache.json
3. Proxy reads vision_cache.json on each request

Text request (no image):
  → for_request(needs_vision=False)
  → All 9 keys available (cheapest/fastest selected)

Image request (image_url detected in body):
  → _body_has_image() → needs_vision=True
  → for_request(needs_vision=True)
  → Filtered to vision-capable groups only (e.g., groups 30, 33, 44)
  → If vision keys exhausted: fallback to cheapest vision key
  → If no vision groups at all: 403 No compatible route
```

### Vision Cache File

Location: `~/.config/aihub-router/vision_cache.json`

```json
{
  "groups": {
    "30": true,
    "33": true,
    "44": true,
    "2": "unknown"
  },
  "tested_at": 1785079339.79
}
```

- `true` = verified vision-capable
- `false` = group explicitly rejected image input (400/415/422)
- `"unknown"` = network error (502/503), preserves previous state
- `"no_key"` = no key available to test this group

### Adding Vision Groups

If your vision requests aren't being served:

1. Check which groups have vision capability: `cat ~/.config/aihub-router/vision_cache.json`
2. **Option A**: Move one of your existing keys to a Pro/Plus group via AIHub backend
   → Router will auto-detect and mark it as vision-capable on next probe
3. **Option B**: If no Pro/Plus keys available, the existing K12/BugTeam groups may still support vision
   → Verify with: check the vision cache for True entries

### Fallback Behavior

When all vision-group keys are in cooldown (e.g., rate limited):
- Instead of returning 403, the proxy falls back to the **cheapest** (lowest sort value) vision-capable key from the full pool
- Logged as: `视觉分组无可用 Key，降级到最便宜视觉分组`
- Ensures image requests still work even during transient outages

## Key Pool CSV

```csv
key,url,provider,label,sort,models,paths,auth_header,auth_scheme,routing_capabilities
sk-your-key-1,,,cheap-group,0.06,,
sk-your-key-2,,,mid-group,0.1,,
sk-your-key-3,,,premium-group,0.2,,
```

**Column Reference:**
| Column | Required | Description |
|--------|----------|-------------|
| `key` | ✅ | API key string |
| `url` | — | Upstream URL (empty = use UPSTREAM_URL) |
| `provider` | — | Label for logging |
| `label` | — | Display name for logs/status |
| `sort` | — | Numeric priority (lower = picked first) |
| `models` | — | Glob patterns to restrict which models use this key |
| `paths` | — | Glob patterns to restrict which request paths use this key |
| `auth_header` | — | Custom auth header name |
| `auth_scheme` | — | Auth scheme (e.g., Bearer; `-` = raw key) |
| `routing_capabilities` | — | JSON dict (experimental) |

## System Architecture

```
Client ──► LLM Retry Proxy (:8080)
               │
               ├─ Detect image_url → needs_vision=true
               │
               ▼
          Key Pool (key_pool.csv / pool_sync)
               │
               ├─ Normal: all keys → cheapest/fastest
               └─ Vision: ⊂ vision groups → cheapest vision key
               │
               ▼
          Upstream (AIHub / custom)
               ▲
               │
          AIHub Router
               ├─ GET /api/v1/public/monitor/summary → group metrics
               ├─ GET /api/v1/groups/available → group list
               ├─ PUT /api/v1/keys/{id} → switch key group
               └─ POST /v1/chat/completions (1×1 PNG) → probe vision
```

## Monitoring

### Logs
```bash
journalctl -u llm-retry-proxy -f
journalctl -u aihub-router -f
```

### Router Output (JSON)
```json
{
  "mode": "speed",
  "best": "A012-K12",
  "top_groups": [
    {"name": "A012-K12", "rate": 0.06, "ttft_ms": 1847, "score": 0.0845, "vision": true},
    {"name": "A013-K12", "rate": 0.06, "ttft_ms": 2066, "score": 0.0513, "vision": true},
    {"name": "A002-BugTeam", "rate": 0.06, "ttft_ms": 2245, "score": 0.0338, "vision": true}
  ],
  "vision": {
    "groups": {"30": true, "33": true, "44": true},
    "tested_at": 1785079339.79,
    "next_probe_in": 200
  }
}
```

### Vision Cache
```bash
cat ~/.config/aihub-router/vision_cache.json
```

## License

MIT — see `llm-retry-proxy/LICENSE`.

## Credits

- LLM Retry Proxy: original proxy with retry, key pool, and DLP capabilities
- AIHub Router: group-aware key distributor with vision probing
- Vision routing integration: image content detection + capability-based key filtering
