"""기상 데이터 수집: 기상청(KMA) 초단기실황 → Open-Meteo → mock 순으로 폴백."""

import math
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

import requests
from pydantic import BaseModel

from backend.config import KMA_BASE_URL, KMA_NX, KMA_NY, KMA_SERVICE_KEY

KST = timezone(timedelta(hours=9))
DEFAULT_CITY = "Seoul"
DEFAULT_LAT = 37.5665
DEFAULT_LON = 126.9780
HTTP_TIMEOUT = 6
CACHE_TTL_SEC = 180  # 같은 격자 재요청 시 3분간 캐시 (API 호출량 절약)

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
    sky: Optional[str] = None           # 하늘상태 (맑음/구름많음/흐림)
    precipitation: Optional[str] = None  # 강수형태 (없음/비/눈 ...)
    rain_1h: Optional[str] = None        # 1시간 강수량
    source: str
    is_live: bool = False                # 기상청 실측 데이터 여부
    grid: Optional[str] = None           # 기상청 격자 "nx,ny"
    observed_at: str                     # 관측(발표) 기준 시각
    fetched_at: str                      # 서버 조회 시각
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


KMA_PTY = {"0": "없음", "1": "비", "2": "비/눈", "3": "눈", "4": "소나기", "5": "빗방울", "6": "빗방울눈날림", "7": "눈날림"}
KMA_SKY = {"1": "맑음", "3": "구름많음", "4": "흐림"}


def _safe_error(e: Exception) -> str:
    """예외 메시지에 포함될 수 있는 인증키(요청 URL)를 가린다."""
    msg = str(e)
    if KMA_SERVICE_KEY:
        msg = msg.replace(KMA_SERVICE_KEY, "***")
    return msg.split("?serviceKey=")[0][:200]


def _kma_get(operation: str, base: datetime, nx: int, ny: int, rows: int) -> List[dict]:
    """기상청 단기예보 조회서비스 공통 호출. 정상 응답(resultCode=00)이 아니면 예외."""
    params = {
        "serviceKey": KMA_SERVICE_KEY,
        "pageNo": 1,
        "numOfRows": rows,
        "dataType": "JSON",
        "base_date": base.strftime("%Y%m%d"),
        "base_time": base.strftime("%H%M"),
        "nx": nx,
        "ny": ny,
    }
    res = requests.get(f"{KMA_BASE_URL}/{operation}", params=params, timeout=HTTP_TIMEOUT)
    res.raise_for_status()
    try:
        body = res.json()["response"]
    except ValueError:  # 키 오류 등은 XML 로 응답됨
        raise RuntimeError(f"{operation}: 비정상 응답 {res.text[:120]!r}")
    header = body["header"]
    if header.get("resultCode") != "00":
        raise RuntimeError(f"{operation}: {header.get('resultCode')} {header.get('resultMsg')}")
    return body["body"]["items"]["item"]


def fetch_kma_ultra_ncst(nx: int, ny: int) -> Tuple[Dict[str, str], datetime]:
    """초단기실황(getUltraSrtNcst): 매시 정각 관측, HH:40 이후 제공 → 그 전이면 직전 정시."""
    t = now_kst()
    if t.minute < 40:
        t -= timedelta(hours=1)
    base = t.replace(minute=0, second=0, microsecond=0)
    items = _kma_get("getUltraSrtNcst", base, nx, ny, 20)
    return {it["category"]: it["obsrValue"] for it in items}, base


def fetch_kma_sky(nx: int, ny: int) -> Optional[str]:
    """초단기예보(getUltraSrtFcst)에서 가장 가까운 시각의 하늘상태(SKY) 코드. 실황에는 SKY 가 없음."""
    t = now_kst()
    if t.minute < 45:  # HH30 발표분은 HH:45 이후 제공
        t -= timedelta(hours=1)
    base = t.replace(minute=30, second=0, microsecond=0)
    items = _kma_get("getUltraSrtFcst", base, nx, ny, 60)
    skies = sorted((it["fcstDate"] + it["fcstTime"], it["fcstValue"]) for it in items if it["category"] == "SKY")
    return skies[0][1] if skies else None


def fetch_kma_today_trend(nx: int, ny: int) -> List[dict]:
    """단기예보(getVilageFcst) 전날 23시 발표분으로 오늘 00~23시 시간별 기온(TMP)."""
    today = now_kst()
    base = (today - timedelta(days=1)).replace(hour=23, minute=0, second=0, microsecond=0)
    items = _kma_get("getVilageFcst", base, nx, ny, 400)
    today_str = today.strftime("%Y%m%d")
    return [
        {"time": f"{it['fcstTime'][:2]}:{it['fcstTime'][2:]}", "temperature": float(it["fcstValue"])}
        for it in items
        if it["category"] == "TMP" and it["fcstDate"] == today_str
    ]


def kma_condition(pty: str, sky: Optional[str]) -> str:
    """강수가 있으면 강수형태, 없으면 하늘상태로 날씨 상태 문자열을 만든다."""
    if pty and pty != "0":
        return KMA_PTY.get(pty, "강수")
    return KMA_SKY.get(sky or "", "맑음")


_cache: Dict[Tuple[int, int], Tuple[float, dict]] = {}
_cache_lock = threading.Lock()


def fetch_kma_weather(nx: int = KMA_NX, ny: int = KMA_NY) -> Optional[dict]:
    """기상청 실시간 날씨: 실황(기온·습도·풍속·강수) + 초단기예보(하늘상태) + 단기예보(오늘 기온 트렌드)."""
    if not KMA_SERVICE_KEY:
        return None
    with _cache_lock:
        hit = _cache.get((nx, ny))
        if hit and time.time() - hit[0] < CACHE_TTL_SEC:
            return hit[1]
    try:
        values, base = fetch_kma_ultra_ncst(nx, ny)
    except Exception as e:  # noqa: BLE001 — 실패 시 다음 소스로 폴백
        _warn(f"기상청 실황 조회 실패 → 폴백: {_safe_error(e)}")
        return None

    sky = None
    try:
        sky = fetch_kma_sky(nx, ny)
    except Exception as e:  # noqa: BLE001 — 하늘상태는 보조 정보
        _warn(f"기상청 하늘상태 조회 실패: {_safe_error(e)}")
    trend: List[dict] = []
    try:
        trend = fetch_kma_today_trend(nx, ny)
    except Exception as e:  # noqa: BLE001
        _warn(f"기상청 단기예보 조회 실패: {_safe_error(e)}")

    pty = str(values.get("PTY", "0"))
    data = {
        "temperature": float(values["T1H"]),
        "humidity": float(values["REH"]) if "REH" in values else None,
        "wind_speed": float(values["WSD"]) if "WSD" in values else None,
        "condition": kma_condition(pty, sky),
        "sky": KMA_SKY.get(sky or ""),
        "precipitation": KMA_PTY.get(pty),
        "rain_1h": values.get("RN1"),
        "source": "기상청 초단기실황",
        "is_live": True,
        "grid": f"{nx},{ny}",
        "observed_at": base.isoformat(timespec="seconds"),
        "trend": trend,
    }
    with _cache_lock:
        _cache[(nx, ny)] = (time.time(), data)
    return data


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
    """현재 날씨: 기상청 실황 → Open-Meteo → mock 순으로 시도."""
    # 기본 위치(서울)는 설정된 격자(KMA_NX, KMA_NY = 55,127), 다른 위치는 위경도를 격자로 변환
    if (lat, lon) == (DEFAULT_LAT, DEFAULT_LON):
        nx, ny = KMA_NX, KMA_NY
    else:
        nx, ny = latlon_to_kma_grid(lat, lon)

    data = fetch_kma_weather(nx, ny)
    if data and not data.get("trend"):  # 기상청 트렌드 실패 시 Open-Meteo 로 보조
        meteo = fetch_open_meteo(lat, lon)
        data = dict(data, trend=(meteo or {}).get("trend", []))
    if not data:
        data = fetch_open_meteo(lat, lon) or mock_weather()

    fetched = now_kst().isoformat(timespec="seconds")
    return WeatherResponse(
        city=city,
        latitude=lat,
        longitude=lon,
        temperature=data["temperature"],
        humidity=data.get("humidity"),
        wind_speed=data.get("wind_speed"),
        condition=data["condition"],
        sky=data.get("sky"),
        precipitation=data.get("precipitation"),
        rain_1h=data.get("rain_1h"),
        source=data["source"],
        is_live=data.get("is_live", False),
        grid=data.get("grid"),
        observed_at=data.get("observed_at", fetched),
        fetched_at=fetched,
        trend=[TrendPoint(**p) for p in data.get("trend", [])],
    )
