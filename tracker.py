"""
iCloud Find My → Discord 位置追踪器
------------------------------------
依赖安装：
    pip install pyicloud requests

运行：
    python tracker.py

首次运行会要求输入 iCloud 双重认证验证码（6位数），之后会缓存 session。
"""

import json
import math
import time
import logging
import os
import re
from datetime import datetime
from typing import Optional, Tuple
from zoneinfo import ZoneInfo

import requests
from pyicloud import PyiCloudService
from pyicloud.exceptions import PyiCloudFailedLoginException

from config import (
    ICLOUD_USERNAME,
    ICLOUD_PASSWORD,
    TARGET_NAME,
    DISCORD_WEBHOOK_URL,
    AMAP_KEY,
    POLL_INTERVAL,
    MIN_MOVE_METERS,
    STATE_FILE,
)

# ── 日志 ────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s  %(levelname)-8s  %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
log = logging.getLogger(__name__)

# ── 时区 ────────────────────────────────────────────────────
TZ_JAPAN = ZoneInfo("Asia/Tokyo")


# ── 工具函数 ────────────────────────────────────────────────

def haversine(lat1, lon1, lat2, lon2) -> float:
    """计算两个坐标点之间的距离（米）"""
    R = 6_371_000  # 地球半径（米）
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    return 2 * R * math.asin(math.sqrt(a))


def reverse_geocode(lat: float, lon: float) -> dict:
    """
    高德优先，OSM 兜底。
    目标是尽量拿到“建筑物/POI 名称 + 附近信息”，而不是只有街道名。
    """
    if AMAP_KEY:
        log.info(f"逆地理编码：优先使用高德（坐标 {lat:.5f}, {lon:.5f}）")
        place = reverse_geocode_amap(lat, lon)
        if place:
            log.info(
                f"逆地理编码完成：source=amap, short={place.get('short')}, nearby={len(place.get('nearby') or [])}"
            )
            return place
        log.warning("高德逆地理失败，自动回退 OSM")
    else:
        log.info("逆地理编码：未配置高德 Key，使用 OSM")

    place = reverse_geocode_osm(lat, lon)
    log.info(
        f"逆地理编码完成：source={place.get('source')}, short={place.get('short')}, nearby={len(place.get('nearby') or [])}"
    )
    return place


def reverse_geocode_amap(lat: float, lon: float) -> Optional[dict]:
    """使用高德逆地理编码，返回建筑物和附近 POI。"""
    url = "https://restapi.amap.com/v3/geocode/regeo"
    params = {
        "key": AMAP_KEY,
        "location": f"{lon},{lat}",  # 高德要求经度在前
        "extensions": "all",         # 返回 POI、AOI 等更详细信息
        "poitype": "",
        "radius": 120,               # 120 米内附近点
        "batch": "false",
        "roadlevel": 0,
    }
    try:
        r = requests.get(url, params=params, timeout=10)
        r.raise_for_status()
        data = r.json()
    except Exception as e:
        log.warning(f"高德逆地理请求失败：{e}")
        return None

    if str(data.get("status")) != "1":
        info = data.get("info") or "未知错误"
        infocode = data.get("infocode")
        log.warning(f"高德逆地理返回失败：{info} (infocode={infocode})")
        return None

    regeo = data.get("regeocode") or {}
    addr = regeo.get("addressComponent") or {}
    pois = regeo.get("pois") or []
    aoi = (regeo.get("aois") or [])

    # 优先选择最近 POI 或 AOI 作为“当前位置名”
    nearest_poi_name = ""
    nearest_poi_addr = ""
    if pois and isinstance(pois, list):
        first_poi = pois[0] if isinstance(pois[0], dict) else {}
        nearest_poi_name = str(first_poi.get("name") or "")
        nearest_poi_addr = str(first_poi.get("address") or "")

    nearest_aoi_name = ""
    if aoi and isinstance(aoi, list):
        first_aoi = aoi[0] if isinstance(aoi[0], dict) else {}
        nearest_aoi_name = str(first_aoi.get("name") or "")

    road = str(addr.get("streetNumber", {}).get("street") or "")
    district = str(addr.get("district") or addr.get("township") or "")
    city = str(addr.get("city") or addr.get("district") or addr.get("province") or "")

    short = nearest_poi_name or nearest_aoi_name or road or district or "位置未知"

    # 组合更完整的显示信息，保证字段缺失时也不报错
    parts = [nearest_poi_name, nearest_poi_addr, district, city]
    display = ", ".join([p for p in parts if p]) or f"{lat:.4f}, {lon:.4f}"

    nearby = []
    for poi in pois[:3]:
        if not isinstance(poi, dict):
            continue
        name = str(poi.get("name") or "").strip()
        distance = str(poi.get("distance") or "").strip()
        if not name:
            continue
        nearby.append(f"{name} ({distance}m)" if distance else name)

    return {
        "display": display,
        "short": short,
        "city": city,
        "nearby": nearby,
        "source": "amap",
    }


def reverse_geocode_osm(lat: float, lon: float) -> dict:
    """
    用 OpenStreetMap Nominatim 把坐标转成地名（免费，无需 API Key）。
    返回示例：
        {"display": "渋谷スクランブルスクエア, 渋谷区, 東京都", "short": "渋谷区"}
    """
    url = "https://nominatim.openstreetmap.org/reverse"
    params = {
        "lat": lat,
        "lon": lon,
        "format": "json",
        "addressdetails": 1,
        "namedetails": 1,
        "extratags": 1,
        "accept-language": "ja,zh",  # 优先返回日文地名
        "zoom": 18,  # 18 = 尽量拉高到建筑级别
    }
    headers = {"User-Agent": "LocationTracker/1.0"}
    try:
        r = requests.get(url, params=params, headers=headers, timeout=10)
        r.raise_for_status()
        data = r.json()
        addr = data.get("address", {})
        extra = data.get("extratags", {})
        # 优先取最精细的地名层级
        short = (
            extra.get("name")
            or addr.get("building")
            or addr.get("amenity")
            or addr.get("shop")
            or addr.get("road")
            or addr.get("suburb")
            or addr.get("city_district")
            or addr.get("city")
            or addr.get("town")
            or "不明"
        )
        city = addr.get("city") or addr.get("town") or addr.get("county") or ""
        display = data.get("display_name", "").split(",")
        display_short = ", ".join(p.strip() for p in display[:3])
        return {
            "display": display_short,
            "short": short,
            "city": city,
            "nearby": [],
            "source": "osm",
        }
    except Exception as e:
        log.warning(f"逆地理编码失败：{e}")
        return {
            "display": f"{lat:.4f}, {lon:.4f}",
            "short": "位置未知",
            "city": "",
            "nearby": [],
            "source": "none",
        }


def guess_activity(place_info: dict, hour: int) -> str:
    """
    根据地点类型 + 时间，用简单规则推断可能在干什么。
    这里可以接 Claude API 做更智能的推断（见注释）。
    """
    short = (place_info.get("short") or "").lower()
    display = (place_info.get("display") or "").lower()
    text = short + " " + display

    # 关键词映射
    KEYWORDS = {
        "病院|クリニック|医院|hospital|clinic|医療": "🏥 可能在医院/诊所",
        "コンビニ|セブン|ファミマ|ローソン|convenience": "🏪 可能在便利店",
        "スーパー|イオン|マルエツ|supermarket|grocery": "🛒 可能在超市买东西",
        "カフェ|coffee|スタバ|ドトール|珈琲": "☕ 可能在咖啡厅",
        "居酒屋|izakaya|バー|bar|飲み屋": "🍻 可能在居酒屋喝酒",
        "レストラン|restaurant|食堂|定食|ラーメン|寿司|焼肉": "🍽️ 可能在吃饭",
        "ジム|gym|フィットネス|スポーツ": "💪 可能在健身",
        "公園|park|広場": "🌳 可能在公园",
        "駅|station|ステーション": "🚃 可能在车站附近",
        "ショッピング|モール|百貨|デパート|shopping|mall": "🛍️ 可能在购物",
        "映画|cinema|movie|シネマ": "🎬 可能在看电影",
        "学校|大学|university|school|college": "📚 可能在学校",
        "職場|会社|オフィス|office": "💼 可能在上班",
    }

    for pattern, label in KEYWORDS.items():
        if re.search(pattern, text):
            return label

    # 没匹配到 → 按时间猜
    if 7 <= hour < 9:
        return "🌅 早晨出门中"
    elif 9 <= hour < 12:
        return "🏃 上午活动中"
    elif 12 <= hour < 14:
        return "🍱 可能在吃午饭"
    elif 14 <= hour < 18:
        return "☀️ 下午活动中"
    elif 18 <= hour < 21:
        return "🌆 晚间活动中"
    elif 21 <= hour < 24:
        return "🌙 夜间外出"
    else:
        return "🌙 深夜外出（注意安全）"


def send_discord(lat: float, lon: float, place: dict, activity: str, distance: float, name: str):
    """发送 Discord embed 通知"""
    now = datetime.now(TZ_JAPAN)
    time_str = now.strftime("%Y-%m-%d %H:%M")
    maps_url = f"https://www.google.com/maps?q={lat},{lon}"

    embed = {
        "title": f"📍 {name} 移动了",
        "description": f"**{place['short']}**\n{place['display']}",
        "color": 0x5865F2,  # Discord 紫
        "fields": [
            {"name": "推断活动", "value": activity, "inline": True},
            {"name": "移动距离", "value": f"{distance:.0f} 米", "inline": True},
            {"name": "时间", "value": time_str, "inline": True},
            {"name": "在地图中打开", "value": f"[Google Maps]({maps_url})", "inline": False},
        ],
        "footer": {"text": "iCloud Find My Tracker"},
        "timestamp": now.isoformat(),
    }
    nearby = place.get("nearby") or []
    if nearby:
        nearby_text = "\n".join([f"- {item}" for item in nearby[:3]])
        embed["fields"].append(
            {"name": "附近地点", "value": nearby_text, "inline": False}
        )
    source = place.get("source")
    if source:
        if source == "amap":
            source_label = "高德地图"
        elif source == "osm":
            source_label = "OpenStreetMap"
        else:
            source_label = "未知"
        embed["fields"].append(
            {"name": "地理编码来源", "value": source_label, "inline": True}
        )

    payload = {"embeds": [embed]}
    try:
        r = requests.post(DISCORD_WEBHOOK_URL, json=payload, timeout=10)
        r.raise_for_status()
        log.info(
            f"Discord 通知发送成功：{place['short']} ({distance:.0f}m), "
            f"source={place.get('source','unknown')}, nearby={len(nearby)}"
        )
    except Exception as e:
        log.error(f"Discord 发送失败：{e}")


# ── 状态读写 ─────────────────────────────────────────────────

def load_state() -> dict:
    if os.path.exists(STATE_FILE):
        try:
            with open(STATE_FILE, "r") as f:
                state = json.load(f)

            # 兼容旧状态文件：旧版只有 lat/lon，新版有 anchor_* 和 last_*。
            anchor_lat = _to_float(state.get("anchor_lat", state.get("lat")))
            anchor_lon = _to_float(state.get("anchor_lon", state.get("lon")))
            last_lat = _to_float(state.get("last_lat", state.get("lat")))
            last_lon = _to_float(state.get("last_lon", state.get("lon")))
            if (
                anchor_lat is None
                or anchor_lon is None
                or last_lat is None
                or last_lon is None
            ):
                log.warning("状态文件坐标无效，忽略历史状态")
                return {}
            return {
                "anchor_lat": anchor_lat,
                "anchor_lon": anchor_lon,
                "last_lat": last_lat,
                "last_lon": last_lon,
                "ts": state.get("ts"),
            }
        except Exception as e:
            log.warning(f"读取状态文件失败，忽略历史状态：{e}")
            return {}
    return {}


def save_state(anchor_lat: float, anchor_lon: float, last_lat: float, last_lon: float):
    with open(STATE_FILE, "w") as f:
        json.dump(
            {
                "anchor_lat": anchor_lat,
                "anchor_lon": anchor_lon,
                "last_lat": last_lat,
                "last_lon": last_lon,
                "ts": time.time(),
            },
            f,
        )


def _to_float(value) -> Optional[float]:
    """安全转换成 float，非法值返回 None。"""
    try:
        if value is None:
            return None
        return float(value)
    except (TypeError, ValueError):
        return None


def _normalize_text(value: str) -> str:
    """标准化文本，便于做健壮匹配。"""
    return re.sub(r"\s+", "", str(value or "").lower())


# ── iCloud 连接 ──────────────────────────────────────────────

def connect_icloud() -> PyiCloudService:
    """连接 iCloud，处理双重认证"""
    log.info("正在连接 iCloud...")
    try:
        api = PyiCloudService(ICLOUD_USERNAME, ICLOUD_PASSWORD)
    except PyiCloudFailedLoginException as e:
        log.error(f"iCloud 登录失败：{e}")
        raise

    if api.requires_2fa:
        log.info("需要双重认证，请查看你的 Apple 设备...")
        code = input("请输入 6 位验证码：").strip()
        if not api.validate_2fa_code(code):
            raise RuntimeError("验证码错误")
        log.info("双重认证成功")
    elif api.requires_2sa:
        import click
        devices = api.trusted_devices
        for i, d in enumerate(devices):
            log.info(f"  [{i}] {d.get('deviceName', 'Unknown')}")
        device = click.prompt("选择受信任设备编号", type=click.Choice([str(i) for i in range(len(devices))]))
        device = devices[int(device)]
        if not api.send_verification_code(device):
            raise RuntimeError("验证码发送失败")
        code = click.prompt("请输入验证码").strip()
        if not api.validate_verification_code(device, code):
            raise RuntimeError("验证码错误")

    log.info("iCloud 连接成功 ✓")
    return api


def find_target(api: PyiCloudService) -> Optional[Tuple[float, float]]:
    """家庭共享模式：仅查找家庭成员设备（fmlyShare=True）。"""
    try:
        manager = api.devices
        # pyicloud 会缓存 devices 数据；每轮主动刷新，避免一直拿到旧坐标。
        manager.refresh_client()
        devices = list(manager)
    except Exception as e:
        log.warning(f"获取家庭共享设备失败：{e}")
        return None

    family_devices = []
    for device in devices:
        data = getattr(device, "data", {}) or {}
        if data.get("fmlyShare") is True:
            family_devices.append(data)

    if not family_devices:
        log.warning("当前账号下未发现家庭共享设备（fmlyShare=True）")
        return None

    target_key = _normalize_text(TARGET_NAME)
    candidates = []
    visible_names = []

    for data in family_devices:
        display_name = str(data.get("deviceDisplayName") or "")
        name = str(data.get("name") or "")
        device_class = str(data.get("deviceClass") or "")
        full_name = f"{display_name} {name}".strip() or "Unknown Device"
        visible_names.append(full_name)

        # 匹配时同时看设备显示名、设备名、设备类型，提升容错
        searchable = _normalize_text(f"{display_name} {name} {device_class}")
        if target_key and target_key not in searchable:
            continue

        loc = data.get("location") or {}
        if not isinstance(loc, dict):
            continue

        lat = _to_float(loc.get("latitude"))
        lon = _to_float(loc.get("longitude"))
        if lat is None or lon is None:
            continue

        timestamp = _to_float(loc.get("timeStamp")) or 0.0
        is_iphone = device_class.lower() == "iphone"
        is_locating = bool(data.get("isLocating"))

        # 分数越高优先级越高：iPhone > 正在定位 > 最新坐标
        score = (
            (2 if is_iphone else 0),
            (1 if is_locating else 0),
            timestamp,
        )
        candidates.append((score, full_name, lat, lon, timestamp))

    if not candidates:
        log.warning(f"未在家庭共享设备中找到名为「{TARGET_NAME}」且有有效坐标的目标")
        for name in visible_names:
            log.warning(f"  - {name}")
        return None

    candidates.sort(key=lambda item: item[0], reverse=True)
    _, best_name, lat, lon, best_ts = candidates[0]
    log.info(f"家庭共享匹配成功：{best_name} ({lat:.5f}, {lon:.5f})")
    if best_ts:
        # Apple 返回毫秒时间戳，便于判断位置是否是实时更新。
        dt = datetime.fromtimestamp(best_ts / 1000, TZ_JAPAN).strftime("%Y-%m-%d %H:%M:%S")
        log.info(f"该坐标上报时间：{dt} JST")
    if len(candidates) > 1:
        log.info(f"命中多个设备，已按优先级选择最佳目标（候选数：{len(candidates)}）")
    return lat, lon


# ── 主循环 ───────────────────────────────────────────────────

def main():
    log.info("=== iCloud Location Tracker 启动 ===")
    api = connect_icloud()
    state = load_state()

    while True:
        try:
            result = find_target(api)
            if result:
                lat, lon = result
                if state:
                    dist_from_anchor = haversine(
                        state["anchor_lat"], state["anchor_lon"], lat, lon
                    )
                    dist_from_last = haversine(
                        state["last_lat"], state["last_lon"], lat, lon
                    )
                    log.info(
                        f"本次步进 {dist_from_last:.0f}m，"
                        f"累计离开基准点 {dist_from_anchor:.0f}m"
                    )
                    if dist_from_anchor >= MIN_MOVE_METERS:
                        log.info(f"检测到累计移动 {dist_from_anchor:.0f}m，触发通知")
                        place = reverse_geocode(lat, lon)
                        hour = datetime.now(TZ_JAPAN).hour
                        activity = guess_activity(place, hour)
                        send_discord(lat, lon, place, activity, dist_from_anchor,
                                     name=TARGET_NAME)
                        # 触发后把当前点设为新的基准点，开始下一轮累计。
                        state = {
                            "anchor_lat": lat,
                            "anchor_lon": lon,
                            "last_lat": lat,
                            "last_lon": lon,
                        }
                        save_state(
                            state["anchor_lat"],
                            state["anchor_lon"],
                            state["last_lat"],
                            state["last_lon"],
                        )
                    else:
                        log.info(
                            f"累计移动 {dist_from_anchor:.0f}m，未超过阈值（{MIN_MOVE_METERS}m），跳过"
                        )
                        # 未触发时仅更新最近采样点，基准点保持不变，支持慢速累计。
                        state["last_lat"] = lat
                        state["last_lon"] = lon
                        save_state(
                            state["anchor_lat"],
                            state["anchor_lon"],
                            state["last_lat"],
                            state["last_lon"],
                        )
                else:
                    # 第一次运行，当前点同时作为基准点和最近采样点。
                    log.info("首次记录位置（初始化基准点）")
                    state = {
                        "anchor_lat": lat,
                        "anchor_lon": lon,
                        "last_lat": lat,
                        "last_lon": lon,
                    }
                    save_state(
                        state["anchor_lat"],
                        state["anchor_lon"],
                        state["last_lat"],
                        state["last_lon"],
                    )

        except Exception as e:
            log.error(f"主循环异常：{e}", exc_info=True)
            # 如果是 session 过期，重新登录
            if "session" in str(e).lower() or "auth" in str(e).lower():
                log.info("尝试重新连接 iCloud...")
                try:
                    api = connect_icloud()
                except Exception:
                    log.error("重连失败，等待下次轮询")

        log.info(f"等待 {POLL_INTERVAL} 秒后再次检查...")
        time.sleep(POLL_INTERVAL)


if __name__ == "__main__":
    main()
