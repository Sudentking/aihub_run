#!/usr/bin/env python3
"""
AIHub Key Auto-Router
每分钟检查 AIHub 供应商监控数据，自动把 Key 切到最优分组。

用法:
  python3 aihub_router.py --email xxx --password-stdin
  python3 aihub_router.py --email xxx --password-stdin --mode speed --dry-run --once
"""

import argparse
import base64
import json
import os
import sys
import time
import logging
from datetime import datetime, timezone
from pathlib import Path
from collections import OrderedDict

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%m-%d %H:%M:%S",
)
log = logging.getLogger("aihub-router")

BASE_URL = os.environ.get("AIHUB_BASE_URL", "https://aihub.top")
CONFIG_DIR = Path.home() / ".config" / "aihub-router"
CONFIG_DIR.mkdir(parents=True, exist_ok=True)
SESSION_FILE = CONFIG_DIR / "session.json"
VISION_CACHE = CONFIG_DIR / "vision_cache.json"
PROBE_MODEL = os.environ.get("AIHUB_PROBE_MODEL", "gpt-5.6-sol")

# 1×1 透明 PNG base64（约 68 bytes 数据，实际 base64 编码后约 92 chars）
_PNG_1X1_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ"
    "AAAADUlEQVR42mNk+M9QDwADhgGAWjR9awAAAABJRU5ErkJggg=="
)

# 三种模式 (价格权重, 速度权重)
MODES = {
    "economy":  (0.98, 0.02),
    "balanced": (0.90, 0.10),
    "speed":    (0.75, 0.25),
}

MIN_SCORE_DIFF = 0.05
STALE_SECONDS = 900  # 监测数据超过 15 分钟视为过期


class AIHubClient:
    def __init__(self, base_url=BASE_URL):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers["User-Agent"] = "AIHubRouter-Python/1.0"
        self._load_session()

    def _load_session(self):
        if SESSION_FILE.exists():
            data = json.loads(SESSION_FILE.read_text())
            self.access_token = data.get("access_token")
            self.refresh_token = data.get("refresh_token")
            self.token_expiry = data.get("token_expiry", 0)
        else:
            self.access_token = None
            self.refresh_token = None
            self.token_expiry = 0

    def _save_session(self):
        SESSION_FILE.write_text(json.dumps({
            "access_token": self.access_token,
            "refresh_token": self.refresh_token,
            "token_expiry": self.token_expiry,
        }))

    def _headers(self):
        return {"Authorization": f"Bearer {self.access_token}"}

    def _request(self, method, path, **kwargs):
        url = f"{self.base_url}{path}"
        resp = self.session.request(method, url, headers=self._headers(), timeout=30, **kwargs)
        if resp.status_code == 401 and self.refresh_token:
            if self._refresh():
                resp = self.session.request(method, url, headers=self._headers(), timeout=30, **kwargs)
        resp.raise_for_status()
        data = resp.json()
        if isinstance(data, dict) and "code" in data:
            return data.get("data", data)
        return data

    def login(self, email, password):
        data = self._request("POST", "/api/v1/auth/login", json={
            "email": email, "password": password,
        })
        self.access_token = data["access_token"]
        self.refresh_token = data.get("refresh_token")
        self.token_expiry = int(time.time()) + data.get("expires_in", 3600)
        self._save_session()
        log.info("登录成功，余额: %.2f", data.get("user", {}).get("balance", 0))
        return data

    def _refresh(self):
        if not self.refresh_token:
            return False
        try:
            data = self._request("POST", "/api/v1/auth/refresh", json={
                "refresh_token": self.refresh_token,
            })
            self.access_token = data["access_token"]
            self.refresh_token = data.get("refresh_token")
            self.token_expiry = int(time.time()) + data.get("expires_in", 3600)
            self._save_session()
            return True
        except Exception:
            return False

    def get_monitor(self):
        """获取供应商监控数据，返回 apis 列表"""
        return self._request("GET", "/api/v1/public/monitor/summary")

    def get_groups(self):
        """获取可用分组列表"""
        return self._request("GET", "/api/v1/groups/available")

    def list_keys(self, page=1, page_size=50):
        return self._request("GET",
            f"/api/v1/keys?page={page}&page_size={page_size}&sort_by=created_at&sort_order=desc")

    def update_key_group(self, key_id, group_id):
        return self._request("PUT", f"/api/v1/keys/{key_id}", json={"group_id": group_id})

    def probe_vision(self, groups, key_by_group, probe_model=PROBE_MODEL):
        """逐个分组发最小图片请求，探测视觉能力。
        返回 {str(group_id): True/False/"skip"/"error_..."}。
        """
        payload = {
            "model": probe_model, "stream": False, "max_tokens": 8,
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "OK"},
                {"type": "image_url", "image_url": {"url": f"data:image/png;base64,{_PNG_1X1_B64}"}},
            ]}],
        }
        results = {}
        for g in groups:
            gid = str(g["id"])
            key = key_by_group.get(gid)
            if not key:
                results[gid] = "no_key"
                continue
            try:
                r = self.session.post(
                    self.base_url + "/v1/chat/completions",
                    headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
                    json=payload, timeout=90,
                )
                status = r.status_code
                if status < 400:
                    results[gid] = True
                elif status in (400, 415, 422):
                    results[gid] = False
                else:
                    results[gid] = f"error_{status}"
            except requests.RequestException as exc:
                results[gid] = f"exception_{type(exc).__name__}"
        return results


def load_vision_cache():
    if VISION_CACHE.exists():
        try:
            return json.loads(VISION_CACHE.read_text())
        except (json.JSONDecodeError, OSError):
            pass
    return {"groups": {}, "tested_at": 0.0}

def save_vision_cache(cache):
    VISION_CACHE.write_text(json.dumps(cache, ensure_ascii=False))


def build_candidates(monitor_apis, groups, blacklist=None):
    """
    monitor_apis: [{group_id, platform, available, enabled, firstTokenLatencyMs, checkedAt, ...}, ...]
    groups: [{id, name, platform, rate_multiplier, status}, ...]
    """
    blacklist = blacklist or set()

    # 建立 group_id → monitor data 映射
    monitor_by_group = {}
    for api in monitor_apis:
        gid = api.get("group_id")
        if gid:
            monitor_by_group[gid] = api

    # 建立 group_id → group info 映射
    group_by_id = {g["id"]: g for g in groups}

    now = datetime.now(timezone.utc)
    candidates = []

    for g in groups:
        gid = g["id"]
        if gid in blacklist:
            continue
        if g.get("status") != "active":
            continue

        mon = monitor_by_group.get(gid)
        if not mon:
            continue

        # 过滤不可用
        if not mon.get("available"):
            continue
        if not mon.get("enabled", True):
            continue

        # 监测过期
        checked_at = mon.get("checkedAt", "")
        if checked_at:
            try:
                t = datetime.fromisoformat(checked_at.replace("Z", "+00:00"))
                if (now - t).total_seconds() > STALE_SECONDS:
                    continue
            except ValueError:
                pass

        rate = mon.get("priceMultiplier") or g.get("rate_multiplier", 1.0)
        ttft = mon.get("firstTokenLatencyMs") or 0

        candidates.append({
            "group_id": gid,
            "group_name": g["name"],
            "platform": g.get("platform", ""),
            "rate": float(rate),
            "ttft_ms": float(ttft),
            "available": mon.get("available"),
        })

    return candidates


def score_candidates(candidates, price_weight, speed_weight):
    if not candidates:
        return []

    min_rate = min(c["rate"] for c in candidates)
    min_rate_cands = [c for c in candidates if c["rate"] == min_rate]
    ref_ttft = min((c["ttft_ms"] for c in min_rate_cands if c["ttft_ms"] > 0), default=500)

    scored = []
    for c in candidates:
        rate = c["rate"]
        ttft = c["ttft_ms"] or ref_ttft

        price_premium = (rate - min_rate) / min_rate if min_rate > 0 else 0
        speed_gain = ref_ttft / ttft - 1 if ttft > 0 else 0
        score = speed_weight * speed_gain - price_weight * price_premium

        scored.append({**c, "score": round(score, 4)})

    scored.sort(key=lambda c: c["score"], reverse=True)
    return scored


def main():
    parser = argparse.ArgumentParser(description="AIHub Key Auto-Router")
    parser.add_argument("--email", help="AIHub 登录邮箱")
    parser.add_argument("--password-stdin", action="store_true")
    parser.add_argument("--mode", choices=["economy", "balanced", "speed"], default="balanced")
    parser.add_argument("--interval", type=int, default=60)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--probe-vision", action="store_true",
                        help="周期性探测各分组视觉能力")
    parser.add_argument("--probe-interval", type=int, default=300,
                        help="视觉探测间隔（秒），默认 300")
    args = parser.parse_args()

    client = AIHubClient()

    if args.email and args.password_stdin:
        password = sys.stdin.read().strip()
        client.login(args.email, password)
    elif not client.access_token:
        log.error("需要认证：--email + --password-stdin")
        sys.exit(1)

    price_w, speed_w = MODES[args.mode]
    vision_cache = load_vision_cache()
    last_vision_probe = vision_cache.get("tested_at", 0.0)

    def route_once():
        nonlocal vision_cache, last_vision_probe
        try:
            monitor = client.get_monitor()
            monitor_apis = monitor.get("apis", [])
            groups = client.get_groups()
            keys_data = client.list_keys()
            keys = keys_data.get("items", [])

            candidates = build_candidates(monitor_apis, groups)
            scored = score_candidates(candidates, price_w, speed_w)

            if not scored:
                return {"error": "没有可用分组", "total_apis": len(monitor_apis),
                        "total_groups": len(groups), "total_candidates": len(candidates)}

            # 分散策略：取 top N 个分组，均匀分配 key，避免单点故障
            top_groups = scored[:min(3, len(scored))]
            top_ids = {g["group_id"] for g in top_groups}

            # 视觉能力检查：确保至少 2 个 key 在能识图的分组中
            vision_groups = vision_cache.get("groups", {})
            known_vision_gids_str = {gid for gid, v in vision_groups.items() if v is True}
            # 兼容 int/str 分组 ID
            known_vision_gids = known_vision_gids_str | {int(gid) for gid in known_vision_gids_str if gid.isdigit()}
            # 从 scored 候选中找出支持视觉、且在候选列表中的分组
            vision_in_scored = [c for c in scored if c["group_id"] in known_vision_gids]
            vision_in_top = [g for g in top_groups if g["group_id"] in known_vision_gids]
            # 如果 top_groups 中视觉分组不足 1 个，且有视觉候选
            if not vision_in_top and vision_in_scored:
                best_vision = vision_in_scored[0]  # scored 已排序，取视觉组中评分最高的
                log.info("Top 3 无视觉分组，用 %s(%.4f) 替换 %s(%.4f)",
                         best_vision["group_name"], best_vision["score"],
                         top_groups[-1]["group_name"], top_groups[-1]["score"])
                top_groups[-1] = best_vision  # 替换最后一个位置
            elif len(vision_in_top) < 1 and vision_in_scored:
                # 至少保证一个视觉组在 top 中，替换最后一个非视觉组
                non_vision = [g for g in top_groups if g["group_id"] not in known_vision_gids]
                if non_vision:
                    best_vision = vision_in_scored[0]
                    log.info("补充视觉分组 %s(%.4f) 替换 %s(%.4f)",
                             best_vision["group_name"], best_vision["score"],
                             non_vision[-1]["group_name"], non_vision[-1]["score"])
                    top_groups[top_groups.index(non_vision[-1])] = best_vision

            top_names = [g["group_name"] for g in top_groups]
            result = {
                "mode": args.mode,
                "total_candidates": len(scored),
                "top_groups": [
                    {"name": g["group_name"], "rate": g["rate"],
                     "ttft_ms": g["ttft_ms"], "score": g["score"],
                     "vision": g["group_id"] in known_vision_gids}
                    for g in top_groups
                ],
                "best": top_groups[0]["group_name"],
                "best_rate": top_groups[0]["rate"],
                "best_ttft_ms": top_groups[0]["ttft_ms"],
                "keys_checked": len(keys),
                "keys_switched": 0,
                "group_distribution": {name: 0 for name in top_names},
            }

            # 将 key 均匀分配到 top N 个分组（含视觉感知）
            key_to_group = {}
            for i, k in enumerate(keys):
                target = top_groups[i % len(top_groups)]
                key_to_group[k["id"]] = target

            # 调整：确保每个视觉分组至少分配到 2 个 key
            vision_targets = [g for g in top_groups if g["group_id"] in known_vision_gids]
            if vision_targets:
                # 统计每个分组的 key 分配数量
                group_counts = OrderedDict()
                for g in top_groups:
                    group_counts[g["group_id"]] = 0
                for k in keys:
                    target = key_to_group.get(k["id"])
                    if target:
                        group_counts[target["group_id"]] = group_counts.get(target["group_id"], 0) + 1

                # 如果视觉分组 key 不够，从非视觉分组偷一个
                for vt in vision_targets:
                    if group_counts.get(vt["group_id"], 0) < 2:
                        non_vision_keys = [k for k in keys
                                           if key_to_group.get(k["id"])
                                           and key_to_group[k["id"]]["group_id"] not in known_vision_gids]
                        if non_vision_keys:
                            borrow = non_vision_keys[0]
                            key_to_group[borrow["id"]] = vt

            for i, k in enumerate(keys):
                kid = k["id"]
                current_gid = k.get("group_id")
                target = key_to_group.get(kid)
                if not target:
                    target = top_groups[i % len(top_groups)]

                key_name = k.get("name", str(kid))

                if current_gid == target["group_id"]:
                    result["group_distribution"][target["group_name"]] += 1
                    continue

                # 粘性：当前分组也在 top N 中且分差不大，不换
                cur = next((c for c in top_groups if c["group_id"] == current_gid), None)
                if cur and cur["score"] > 0 and target["score"] - cur["score"] < MIN_SCORE_DIFF:
                    result["group_distribution"][cur["group_name"]] += 1
                    continue

                if args.dry_run:
                    log.info("[DRY-RUN] %s → %s", key_name, target["group_name"])
                else:
                    resp = client.update_key_group(kid, target["group_id"])
                    log.info("已切换 %s → %s", key_name, target["group_name"])

                result["group_distribution"][target["group_name"]] += 1
                result["keys_switched"] += 1

            # 视觉探测：默认每次路由检查新分组的识别能力
            result["vision"] = {
                "groups": {k: v for k, v in vision_cache.get("groups", {}).items()},
                "tested_at": vision_cache.get("tested_at", 0.0),
                "next_probe_in": max(0, args.probe_interval - (time.time() - last_vision_probe)),
            }
            if time.time() - last_vision_probe >= args.probe_interval:
                log.info("开始视觉探测：%d 个分组", len(groups))
                # 建立 group_id → key 映射，优先用已分配到该组的 key
                key_by_group = {}
                for k in keys:
                    gid = k.get("group_id")
                    if gid is not None and k.get("status") == "active" and k.get("key"):
                        key_by_group[str(gid)] = k["key"]
                probe_results = client.probe_vision(groups, key_by_group)
                known = {gid for gid, v in probe_results.items() if v is True}
                unknown_timeout = {gid for gid, v in probe_results.items()
                                   if isinstance(v, str) and v.startswith("error_502")}
                known_false = {gid for gid, v in probe_results.items() if v is False}
                log.info("视觉探测完成: 支持=%d, 不支持=%d, 502超时=%d, 错误=%d",
                         len(known), len(known_false), len(unknown_timeout),
                         len(probe_results) - len(known) - len(known_false) - len(unknown_timeout))
                # 合并：已知 True/False 直接覆盖；502 不改变已有状态（保持上一次结果）
                groups_cache = vision_cache.setdefault("groups", {})
                for gid, v in probe_results.items():
                    if v is True:
                        groups_cache[gid] = True
                    elif v is False:
                        groups_cache[gid] = False
                    elif isinstance(v, str) and v.startswith("error_50"):
                        # 502/503 表示上游临时问题，不改已有状态
                        groups_cache.setdefault(gid, "unknown")
                    else:
                        groups_cache.setdefault(gid, "unknown")
                vision_cache["tested_at"] = time.time()
                last_vision_probe = vision_cache["tested_at"]
                save_vision_cache(vision_cache)
                result["vision"]["groups"] = {k: v for k, v in groups_cache.items()}
                result["vision"]["tested_at"] = last_vision_probe
                result["vision"]["probed"] = True

            return result

        except Exception as e:
            log.exception("路由出错")
            return {"error": str(e)}

    if args.once:
        result = route_once()
        if args.json:
            print(json.dumps(result, indent=2, ensure_ascii=False))
        else:
            for k, v in result.items():
                print(f"  {k}: {v}")
    else:
        log.info("启动, 模式=%s, 间隔=%ds", args.mode, args.interval)
        while True:
            result = route_once()
            if args.json:
                print(json.dumps(result, ensure_ascii=False))
            elif "error" in result:
                log.error(result["error"])
            elif result.get("keys_switched", 0) > 0:
                log.info("已切换 %d 个 Key → %s", result["keys_switched"], result.get("best", "?"))
            else:
                log.debug("无需切换, 最优=%s", result.get("best", "?"))
            time.sleep(args.interval)


if __name__ == "__main__":
    main()
