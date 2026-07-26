# AIHub Run — 双层级 LLM 代理，带视觉感知路由

一个生产级双层级代理方案，结合 **AIHub 分组智能路由** 与 **请求级重试与故障转移**。自动检测并路由图片请求到支持视觉模型的分组。

## 架构

```
客户端（Hermes / 任何 OpenAI 兼容客户端）
  │
  ▼
LLM Retry Proxy (:8080/v1)
  ├─ 请求级重试与故障转移
  ├─ Key 池管理（成本/TTFT/均衡）
  ├─ 视觉感知路由（自动检测请求体中的 image_url）
  │
  ▼
AIHub API（aihub.top / 自定义上游）
  ▲
  │
AIHub Router（每 60 秒）
  ├─ 监控供应商可用性与延迟
  ├─ 按价格 × 速度评分分组
  ├─ 将 Key 分到最优的 3 个分组
  └─ 每 300 秒探测视觉能力（默认）
```

## 快速开始

### 前置条件
- Python 3.11+
- AIHub 账号及 API Key

### 1. 克隆并安装

```bash
git clone https://github.com/Sudentking/aihub_run.git
cd aihub_run

# LLM Retry Proxy 依赖
pip install -r llm-retry-proxy/requirements.txt
# AIHub Router 仅需: requests
```

### 2. 配置凭证

```bash
# --- LLM Retry Proxy ---
cp llm-retry-proxy/.env.example llm-retry-proxy/.env
# 编辑 .env: 设置 UPSTREAM_URL, PROXY_API_KEY, KEY_POOL_FILE
vim llm-retry-proxy/.env

# --- AIHub Router ---
cp aihub-router/.env.example aihub-router/.env
# 编辑 .env: 设置 AIHUB_EMAIL, AIHUB_PASSWORD
vim aihub-router/.env

# --- Key 池 ---
cp llm-retry-proxy/key_pool.csv.example llm-retry-proxy/key_pool.csv
# 填入你的 AIHub API Key 及其 sort 值（越小越优先）
vim llm-retry-proxy/key_pool.csv
```

### 3. 启动服务

```bash
# 方式 A：直接运行
python3 llm-retry-proxy/main.py &          # 在 :8080 启动代理
bash aihub-router/run.sh &                 # 启动路由器

# 方式 B：Systemd
sudo cp systemd/*.service /etc/systemd/system/
# 编辑 service 文件：替换 YOUR_USER 和 /path/to/aihub-run
sudo systemctl daemon-reload
sudo systemctl enable --now llm-retry-proxy
sudo systemctl enable --now aihub-router
```

## 组件说明

### AIHub Router

周期性监控 AIHub 供应商可用性，按价格和速度评分分组，并将 API Key 分布到最优分组。

```bash
bash aihub-router/run.sh
# 或使用自定义参数：
python3 aihub-router/aihub_router.py \
  --email your@email.com --password-stdin \
  --mode speed \                # economy | balanced | speed
  --interval 60 \               # 路由间隔（秒）
  --probe-interval 300          # 视觉探测间隔（秒）
```

**模式说明：**
| 模式 | 价格权重 | 速度权重 | 适用场景 |
|------|---------|---------|---------|
| `economy` | 98% | 2% | 最低成本 |
| `balanced` | 90% | 10% | 默认 |
| `speed` | 75% | 25% | 最低延迟 |

**视觉探测**（默认启用，无需额外参数）：
- 每隔 `--probe-interval` 秒，向每个分组发送 1×1 像素 PNG 测试请求
- 支持视觉的分组信息保存到 `~/.config/aihub-router/vision_cache.json`
- 有视觉能力的分组会在图片请求路由时自动获得优先级

### LLM Retry Proxy

透明反向代理，处理请求重试、故障转移、Key 池管理和视觉感知路由。

**主要功能：**
- 5xx、429、连接错误自动重试
- Key 池：多个 API Key，成本/速度选择
- Key 冷却：标记失败 Key 进入冷却期，避免风暴式重试
- TTFT 追踪：基于 EWMA 的延迟监控
- **视觉路由**：检测请求体中的 `image_url`，仅路由到视觉能力分组
- **最便宜降级**：视觉分组 Key 耗尽时，自动使用最便宜的视觉 Key
- DLP：数据泄露防护（信用卡/密钥检测）
- 详细请求日志

**环境变量（`.env`）：**

| 变量 | 默认值 | 说明 |
|------|--------|------|
| `UPSTREAM_URL` | — | AIHub API 地址 |
| `PROVIDER` | `aihub` | 供应商标签 |
| `PROXY_API_KEY` | — | 客户端必须提供的 API Key |
| `KEY_POOL_FILE` | — | Key 池 CSV 路径 |
| `KEY_HEDGE_MODE` | `off` | `off`（串行）、`race`（竞速）、`stagger`（交错） |
| `RETRY_INTERVAL` | `1` | 重试基础间隔（秒） |
| `RETRY_MAX` | `2` | 最大重试次数 |

## ✨ 视觉感知路由

本项目的核心特性——自动处理图片理解请求。

### 工作原理

```
1. AIHub Router 每 ~300 秒用 1×1 PNG 探测分组视觉能力
2. 结果保存到 ~/.config/aihub-router/vision_cache.json
3. 代理每次请求读取 vision_cache.json

文字请求（不含图片）：
  → for_request(needs_vision=False)
  → 全部 9 个 Key 可用（选最便宜/最快）

图片请求（image_url 检测到）：
  → _body_has_image() → needs_vision=True
  → for_request(needs_vision=True)
  → 仅限有视觉能力的分组（如分组 30、33、44）
  → 视觉 Key 耗尽：降级到最便宜的视觉 Key
  → 无任何视觉分组：返回 403 无兼容路由
```

### 视觉缓存文件

位置：`~/.config/aihub-router/vision_cache.json`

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

- `true` = 已验证支持视觉
- `false` = 明确拒绝图片输入（400/415/422）
- `"unknown"` = 网络错误（502/503），保持之前状态
- `"no_key"` = 该分组无可用 Key 测试

### 添加视觉分组

如果图片请求未被正确路由：

1. 查看哪些分组支持视觉：`cat ~/.config/aihub-router/vision_cache.json`
2. **方案 A**：在 AIHub 后台将某个 Key 移到 Pro/Plus 分组
   → Router 会在下次探测时自动标记为视觉分组
3. **方案 B**：如果没有 Pro/Plus Key，现有 K12/BugTeam 分组也可能支持视觉
   → 对照视觉缓存确认是否有 `true` 记录

### 降级行为

当所有视觉分组 Key 处于冷却状态时（如触发限流）：
- 不会返回 403，而是降级到全池中**最便宜的视觉 Key**
- 日志记录：`视觉分组无可用 Key，降级到最便宜视觉分组`
- 确保临时故障期间图片请求仍能正常处理

## Key 池 CSV

```csv
key,url,provider,label,sort,models,paths,auth_header,auth_scheme,routing_capabilities
sk-your-key-1,,,廉价组,0.06,,
sk-your-key-2,,,中等组,0.1,,
sk-your-key-3,,,高级组,0.2,,
```

**字段说明：**
| 字段 | 必填 | 说明 |
|------|------|------|
| `key` | ✅ | API Key |
| `url` | — | 上游地址（留空=使用 UPSTREAM_URL） |
| `provider` | — | 日志标签 |
| `label` | — | 显示名称 |
| `sort` | — | 数值优先级（越小越优先选择） |
| `models` | — | Glob 模式，限制此 Key 使用的模型 |
| `paths` | — | Glob 模式，限制此 Key 使用的请求路径 |
| `auth_header` | — | 自定义鉴权头名称 |
| `auth_scheme` | — | 鉴权方案（如 Bearer; `-` = 裸 Key） |
| `routing_capabilities` | — | JSON 字典（实验性） |

## 系统架构

```
客户端 ──► LLM Retry Proxy (:8080)
               │
               ├─ 检测 image_url → needs_vision=true
               │
               ▼
          Key 池 (key_pool.csv / pool_sync)
               │
               ├─ 普通请求：全部 Key → 最便宜/最快
               └─ 图片请求：⊂ 视觉分组 → 最便宜视觉 Key
               │
               ▼
          上游 (AIHub / 自定义)
               ▲
               │
          AIHub Router
               ├─ GET /api/v1/public/monitor/summary → 分组指标
               ├─ GET /api/v1/groups/available → 分组列表
               ├─ PUT /api/v1/keys/{id} → 切换 Key 分组
               └─ POST /v1/chat/completions (1×1 PNG) → 视觉探测
```

## 监控

### 日志
```bash
journalctl -u llm-retry-proxy -f
journalctl -u aihub-router -f
```

### 路由器输出（JSON 格式）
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

### 视觉缓存
```bash
cat ~/.config/aihub-router/vision_cache.json
```

## 许可证

MIT — 详见 `llm-retry-proxy/LICENSE`。

## 致谢

- LLM Retry Proxy：具备重试、Key 池和 DLP 能力的原始代理
- AIHub Router：支持视觉探测的分组感知 Key 分配器
- 视觉路由集成：图片内容检测 + 基于能力的 Key 过滤
