"""기상 데이터 수집: 기상청(Korea Meteorological Administration, KMA) 단기예보 조회서비스 전용.

연결 실패 시에는 직전 기상청 관측값(메모리 캐시) → DB 최근 관측값 → 샘플 데이터 순으로 대체한다.
인증 오류(401/403 등)는 AUTH_COOLDOWN_SEC 동안 KMA 호출을 쉰다.
"""

import math
import random
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable, Dict, List, Optional, Tuple

import requests
from pydantic import BaseModel

from backend import database as db
from backend.config import KMA_BASE_URL, KMA_NX, KMA_NY, KMA_SERVICE_KEY

KST = timezone(timedelta(hours=9))
DEFAULT_CITY = "Seoul"
DEFAULT_LAT = 37.5665
DEFAULT_LON = 126.9780
HTTP_TIMEOUT = 6
CACHE_TTL_SEC = 180  # 같은 격자 재요청 시 3분간 캐시 (API 호출량 절약)
KMA_SOURCE = "Korea Meteorological Administration (KMA)"
AUTH_COOLDOWN_SEC = 900  # 401/403 등 인증 오류 시 KMA 호출을 쉬는 시간 (서킷 브레이커)
DB_FALLBACK_MAX_AGE_SEC = 6 * 3600  # DB 폴백으로 쓸 관측값의 최대 경과 시간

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


class KmaAuthError(RuntimeError):
    """인증키 미등록·만료·활용신청 미승인 등 코드로 해결할 수 없는 KMA 인증 오류."""


_AUTH_MARKERS = ("SERVICE_KEY", "SERVICE ACCESS DENIED", "SERVICE_ACCESS_DENIED")
_AUTH_RESULT_CODES = {"20", "30", "31", "32"}  # 접근거부 / 키 미등록 / 기한만료 / IP 미등록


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
    if res.status_code in (401, 403):
        raise KmaAuthError(f"{operation}: HTTP {res.status_code} 인증 오류 (키 미등록·만료·활용신청 미승인)")
    res.raise_for_status()
    try:
        body = res.json()["response"]
    except ValueError:  # 키 오류 등은 XML 로 응답됨
        if any(m in res.text for m in _AUTH_MARKERS):
            raise KmaAuthError(f"{operation}: 인증 오류 응답 {res.text[:120]!r}")
        raise RuntimeError(f"{operation}: 비정상 응답 {res.text[:120]!r}")
    header = body["header"]
    if header.get("resultCode") != "00":
        err = KmaAuthError if header.get("resultCode") in _AUTH_RESULT_CODES else RuntimeError
        raise err(f"{operation}: {header.get('resultCode')} {header.get('resultMsg')}")
    return body["body"]["items"]["item"]


def fetch_kma_ultra_ncst(nx: int, ny: int) -> Tuple[Dict[str, str], datetime]:
    """초단기실황(getUltraSrtNcst): 매시 정각 관측, HH:40 이후 제공 → 그 전이면 직전 정시."""
    t = now_kst()
    if t.minute < 40:
        t -= timedelta(hours=1)
    base = t.replace(minute=0, second=0, microsecond=0)
    items = _kma_get("getUltraSrtNcst", base, nx, ny, 20)
    return {it["category"]: it["obsrValue"] for it in items}, base


def fetch_kma_sky(nx: int, ny: int, obs_time: datetime) -> Optional[str]:
    """초단기예보(getUltraSrtFcst)에서 관측 시각(obs_time)에 해당하는 하늘상태(SKY) 코드.

    실황에는 SKY 가 없으므로, 관측 1시간 전 HH:30 발표분(관측 시각 포함, 이미 제공됨)을 사용해
    같은 관측 시각에는 항상 같은 값이 나오도록 한다.
    """
    base = (obs_time - timedelta(hours=1)).replace(minute=30)
    items = _kma_get("getUltraSrtFcst", base, nx, ny, 60)
    target = obs_time.strftime("%Y%m%d%H00")
    skies = sorted((it["fcstDate"] + it["fcstTime"], it["fcstValue"]) for it in items if it["category"] == "SKY")
    for when, value in skies:
        if when == target:
            return value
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
_last_good: Dict[Tuple[int, int], dict] = {}
_cache_lock = threading.Lock()
_auth_block_until = 0.0  # 이 시각(epoch)까지 KMA 호출 중단 (인증 오류 서킷 브레이커)
_kma_state: Dict[str, Optional[str]] = {"state": "unknown", "last_error": None, "last_success": None}


def kma_status() -> dict:
    """/health 노출용 KMA 연동 상태 (인증키 미포함)."""
    remaining = max(0, int(_auth_block_until - time.time()))
    state = "auth_cooldown" if remaining else _kma_state["state"]
    if not KMA_SERVICE_KEY:
        state = "no_key"
    return dict(_kma_state, state=state, cooldown_remaining_sec=remaining)


def fetch_kma_weather(nx: int = KMA_NX, ny: int = KMA_NY) -> Optional[dict]:
    """기상청 실시간 날씨: 실황(기온·습도·풍속·강수) + 초단기예보(하늘상태) + 단기예보(오늘 기온 트렌드)."""
    global _auth_block_until
    if not KMA_SERVICE_KEY:
        return None
    with _cache_lock:
        hit = _cache.get((nx, ny))
        if hit and time.time() - hit[0] < CACHE_TTL_SEC:
            return hit[1]
    if time.time() < _auth_block_until:  # 인증 오류 쿨다운 중: 같은 실패 요청을 반복하지 않음
        return None
    try:
        values, base = fetch_kma_ultra_ncst(nx, ny)
    except KmaAuthError as e:
        _auth_block_until = time.time() + AUTH_COOLDOWN_SEC
        _kma_state.update(state="auth_error", last_error=_safe_error(e))
        _warn(f"기상청 인증 오류 → {AUTH_COOLDOWN_SEC // 60}분간 KMA 호출 중단, 폴백: {_safe_error(e)}")
        return None
    except Exception as e:  # noqa: BLE001 — 실패 시 다음 소스로 폴백
        _kma_state.update(state="error", last_error=_safe_error(e))
        _warn(f"기상청 실황 조회 실패 → 폴백: {_safe_error(e)}")
        return None

    sky = None
    try:
        sky = fetch_kma_sky(nx, ny, base)
    except Exception as e:  # noqa: BLE001 — 하늘상태는 보조 정보
        _warn(f"기상청 하늘상태 조회 실패: {_safe_error(e)}")
    trend: List[dict] = []
    try:
        trend = fetch_kma_today_trend(nx, ny)
    except Exception as e:  # noqa: BLE001
        _warn(f"기상청 단기예보 조회 실패: {_safe_error(e)}")

    try:
        if values.get("T1H") is None:
            raise ValueError(f"초단기실황 응답에 T1H(기온) 누락 — 수신 카테고리 {sorted(values)}")
        pty = str(values.get("PTY", "0"))
        data = {
            "temperature": float(values["T1H"]),
            "humidity": float(values["REH"]) if values.get("REH") is not None else None,
            "wind_speed": float(values["WSD"]) if values.get("WSD") is not None else None,
            "condition": kma_condition(pty, sky),
            "sky": KMA_SKY.get(sky or ""),
            "precipitation": KMA_PTY.get(pty),
            "rain_1h": values.get("RN1"),
            "source": KMA_SOURCE,
            "is_live": True,
            "grid": f"{nx},{ny}",
            "observed_at": base.isoformat(timespec="seconds"),
            "trend": trend,
        }
    except (KeyError, TypeError, ValueError) as e:  # 파싱 오류가 API 500 으로 번지지 않도록
        _kma_state.update(state="error", last_error=_safe_error(e))
        _warn(f"기상청 실황 파싱 실패 → 폴백: {_safe_error(e)}")
        return None
    with _cache_lock:
        _cache[(nx, ny)] = (time.time(), data)
        _last_good[(nx, ny)] = data
    _kma_state.update(state="ok", last_error=None, last_success=now_kst().isoformat(timespec="seconds"))
    return data


# ---------------------------------------------------------------------------
# 대체 데이터 (기상청 연결 실패 시)
# ---------------------------------------------------------------------------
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
        "condition": "구름많음 (샘플)",
        "source": "샘플 데이터 (KMA 연결 실패)",
        "trend": trend,
    }


def _db_fallback(nx: int, ny: int) -> Optional[dict]:
    """메모리 캐시가 없을 때(서버 재시작 직후 등) weather_logs 의 최신 KMA 관측값으로 대체.

    weather_logs 에는 격자 정보가 없으므로 기본 격자(KMA_NX, KMA_NY)에만 적용한다.
    """
    if (nx, ny) != (KMA_NX, KMA_NY):
        return None
    try:
        row = db.find_latest_observation()
        if not row:
            return None
        observed = datetime.fromisoformat(row["timestamp"])
        if (now_kst() - observed).total_seconds() > DB_FALLBACK_MAX_AGE_SEC:
            return None
        return {
            "temperature": float(row["temperature"]),
            "condition": row["condition"],
            "source": f"{KMA_SOURCE} · 최근 관측값 (DB)",
            "is_live": False,
            "grid": f"{nx},{ny}",
            "observed_at": row["timestamp"],
            "trend": [],
        }
    except Exception as e:  # noqa: BLE001 — DB 폴백 실패 시 샘플 데이터로
        _warn(f"DB 최근 관측값 폴백 실패: {_safe_error(e)}")
        return None


def get_current_weather(lat: float = DEFAULT_LAT, lon: float = DEFAULT_LON, city: str = DEFAULT_CITY) -> WeatherResponse:
    """현재 날씨: 기상청(KMA) 초단기실황. 실패 시 직전 KMA 관측값 → 샘플 데이터."""
    # 기본 위치(서울)는 설정된 격자(KMA_NX, KMA_NY = 55,127), 다른 위치는 위경도를 격자로 변환
    if (lat, lon) == (DEFAULT_LAT, DEFAULT_LON):
        nx, ny = KMA_NX, KMA_NY
    else:
        nx, ny = latlon_to_kma_grid(lat, lon)

    data = fetch_kma_weather(nx, ny)
    if not data:
        last = _last_good.get((nx, ny))
        if last:  # 직전에 성공한 기상청 관측값을 재사용 (DB 재적재 방지를 위해 is_live=False)
            data = dict(last, is_live=False, source=f"{KMA_SOURCE} · 최근 관측값")
        else:
            data = _db_fallback(nx, ny) or mock_weather()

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
