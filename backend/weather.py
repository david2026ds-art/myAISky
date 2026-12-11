"""기상 데이터 수집: 기상청(KMA) 초단기실황 → Open-Meteo → mock 순으로 폴백."""

import math
import os
import random
from datetime import datetime, timedelta, timezone
from typing import Callable, List, Optional

import requests
from pydantic import BaseModel

KST = timezone(timedelta(hours=9))
DEFAULT_CITY = "Seoul"
DEFAULT_LAT = 37.5665
DEFAULT_LON = 126.9780
KMA_SERVICE_KEY = os.getenv("KMA_SERVICE_KEY", "").strip()
HTTP_TIMEOUT = 5

# 실패 시 로그를 남길 콜백 (main.py 에서 주입)
_warn: Callable[[str], None] = lambda msg: None


def set_warning_logger(fn: Callable[[str], None]) -> None:
    global _warn
    _warn = fn


def now_kst() -> datetime:
    return datetime.now(KST)


class TrendPoint(BaseModel):
    time: str
    temperature: float


class WeatherResponse(BaseModel):
    city: str
    latitude: float
    longitude: float
    temperature: float
    humidity: Optional[float] = None
    wind_speed: Optional[float] = None  # m/s
    condition: str
    source: str
    observed_at: str
    trend: List[TrendPoint] = []


# ---------------------------------------------------------------------------
# 기상청(KMA) 초단기실황
# ---------------------------------------------------------------------------
def latlon_to_kma_grid(lat: float, lon: float):
    """위경도 → 기상청 격자(nx, ny) 변환 (Lambert Conformal Conic, 기상청 공식 변환식)."""
    RE, GRID = 6371.00877, 5.0
    SLAT1, SLAT2, OLON, OLAT = 30.0, 60.0, 126.0, 38.0
    XO, YO = 43, 136
    DEGRAD = math.pi / 180.0

    re = RE / GRID
    slat1, slat2 = SLAT1 * DEGRAD, SLAT2 * DEGRAD
    olon, olat = OLON * DEGRAD, OLAT * DEGRAD

    sn = math.tan(math.pi * 0.25 + slat2 * 0.5) / math.tan(math.pi * 0.25 + slat1 * 0.5)
    sn = math.log(math.cos(slat1) / math.cos(slat2)) / math.log(sn)
    sf = math.tan(math.pi * 0.25 + slat1 * 0.5)
    sf = math.pow(sf, sn) * math.cos(slat1) / sn
    ro = math.tan(math.pi * 0.25 + olat * 0.5)
    ro = re * sf / math.pow(ro, sn)

    ra = math.tan(math.pi * 0.25 + lat * DEGRAD * 0.5)
    ra = re * sf / math.pow(ra, sn)
    theta = lon * DEGRAD - olon
    if theta > math.pi:
        theta -= 2.0 * math.pi
    if theta < -math.pi:
        theta += 2.0 * math.pi
    theta *= sn

    nx = int(math.floor(ra * math.sin(theta) + XO + 0.5))
    ny = int(math.floor(ro - ra * math.cos(theta) + YO + 0.5))
    return nx, ny


KMA_PTY = {"0": "맑음/강수없음", "1": "비", "2": "비/눈", "3": "눈", "5": "빗방울", "6": "빗방울눈날림", "7": "눈날림"}


def fetch_kma_weather(lat: float, lon: float) -> Optional[dict]:
    """기상청 초단기실황(getUltraSrtNcst) 조회. 키가 없거나 실패하면 None."""
    if not KMA_SERVICE_KEY:
        return None

    # 초단기실황은 매시 정각 기준, 약 40분 이후 제공 → 40분 이전이면 직전 시각 사용
    t = now_kst()
    if t.minute < 40:
        t -= timedelta(hours=1)
    nx, ny = latlon_to_kma_grid(lat, lon)

    params = {
        "serviceKey": KMA_SERVICE_KEY,
        "pageNo": 1,
        "numOfRows": 100,
        "dataType": "JSON",
        "base_date": t.strftime("%Y%m%d"),
        "base_time": t.strftime("%H00"),
        "nx": nx,
        "ny": ny,
    }
    url = "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0/getUltraSrtNcst"
    try:
        res = requests.get(url, params=params, timeout=HTTP_TIMEOUT)
        res.raise_for_status()
        items = res.json()["response"]["body"]["items"]["item"]
        values = {it["category"]: it["obsrValue"] for it in items}
        return {
            "temperature": float(values["T1H"]),
            "humidity": float(values.get("REH", 0)),
            "wind_speed": float(values.get("WSD", 0)),
            "condition": KMA_PTY.get(str(values.get("PTY", "0")), "알 수 없음"),
            "source": f"KMA 초단기실황 (nx={nx}, ny={ny})",
        }
    except Exception as e:  # noqa: BLE001 — 실패 시 다음 소스로 폴백
        _warn(f"KMA API 실패 → 폴백: {e.__class__.__name__}")
        return None


# ---------------------------------------------------------------------------
# Open-Meteo (키 불필요) — 현재값 + 시간별 온도 트렌드
# ---------------------------------------------------------------------------
WMO_CODES = {
    0: "맑음", 1: "대체로 맑음", 2: "구름 조금", 3: "흐림", 45: "안개", 48: "서리 안개",
    51: "약한 이슬비", 53: "이슬비", 55: "강한 이슬비", 61: "약한 비", 63: "비", 65: "강한 비",
    71: "약한 눈", 73: "눈", 75: "강한 눈", 80: "소나기", 81: "강한 소나기", 82: "폭우",
    95: "뇌우", 96: "뇌우(우박)", 99: "강한 뇌우(우박)",
}


def fetch_open_meteo(lat: float, lon: float) -> Optional[dict]:
    params = {
        "latitude": lat,
        "longitude": lon,
        "current": "temperature_2m,relative_humidity_2m,weather_code,wind_speed_10m",
        "hourly": "temperature_2m",
        "wind_speed_unit": "ms",
        "timezone": "Asia/Seoul",
        "forecast_days": 1,
    }
    try:
        res = requests.get("https://api.open-meteo.com/v1/forecast", params=params, timeout=HTTP_TIMEOUT)
        res.raise_for_status()
        data = res.json()
        cur = data["current"]
        hourly = data.get("hourly", {})
        trend = [
            {"time": ts[-5:], "temperature": temp}
            for ts, temp in zip(hourly.get("time", []), hourly.get("temperature_2m", []))
            if temp is not None
        ]
        return {
            "temperature": cur["temperature_2m"],
            "humidity": cur.get("relative_humidity_2m"),
            "wind_speed": cur.get("wind_speed_10m"),
            "condition": WMO_CODES.get(cur.get("weather_code"), "알 수 없음"),
            "source": "Open-Meteo",
            "trend": trend,
        }
    except Exception as e:  # noqa: BLE001
        _warn(f"Open-Meteo 실패 → mock 사용: {e.__class__.__name__}")
        return None


def mock_weather() -> dict:
    base = 8 + random.uniform(-2, 2)
    trend = [
        {"time": f"{h:02d}:00", "temperature": round(base + 5 * math.sin((h - 9) / 24 * 2 * math.pi), 1)}
        for h in range(24)
    ]
    return {
        "temperature": trend[now_kst().hour]["temperature"],
        "humidity": 55.0,
        "wind_speed": 2.1,
        "condition": "구름 조금 (샘플)",
        "source": "mock",
        "trend": trend,
    }


def get_current_weather(lat: float = DEFAULT_LAT, lon: float = DEFAULT_LON, city: str = DEFAULT_CITY) -> WeatherResponse:
    """현재 기온/상태 조회: KMA → Open-Meteo → mock 순으로 시도."""
    meteo = fetch_open_meteo(lat, lon)
    kma = fetch_kma_weather(lat, lon)

    data = kma or meteo or mock_weather()
    # KMA 실황에는 트렌드가 없으므로 Open-Meteo 시간별 데이터를 보조로 사용
    trend = (meteo or {}).get("trend") or data.get("trend") or []

    return WeatherResponse(
        city=city,
        latitude=lat,
        longitude=lon,
        temperature=data["temperature"],
        humidity=data.get("humidity"),
        wind_speed=data.get("wind_speed"),
        condition=data["condition"],
        source=data["source"],
        observed_at=now_kst().isoformat(timespec="seconds"),
        trend=[TrendPoint(**p) for p in trend],
    )
