"""
myAISky — AI Weather & Agent Monitoring Dashboard (백엔드 진입점)

실행 (프로젝트 루트에서):
    run.bat                                   # Windows
    ./run.sh                                  # macOS / Linux
    uvicorn backend.main:app --reload         # 직접 실행
"""

import asyncio
import sys
from collections import deque
from datetime import datetime
from contextlib import asynccontextmanager
from pathlib import Path
from typing import List

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:  # `python backend/main.py` 로 실행해도 import 가 되도록
    sys.path.insert(0, str(ROOT_DIR))

from fastapi import FastAPI, HTTPException, Query  # noqa: E402
from fastapi.responses import FileResponse  # noqa: E402
from fastapi.staticfiles import StaticFiles  # noqa: E402
from pydantic import BaseModel, Field  # noqa: E402

from backend import config  # noqa: E402  (.env 로드)
from backend import database as db  # noqa: E402
from backend.weather import (  # noqa: E402
    DEFAULT_CITY,
    DEFAULT_LAT,
    DEFAULT_LON,
    WeatherResponse,
    _safe_error,
    get_current_weather,
    kma_status,
    now_kst,
    set_warning_logger,
)

FRONTEND_DIR = ROOT_DIR / "frontend"
IMAGES_DIR = FRONTEND_DIR / "images"


# ---------------------------------------------------------------------------
# 에이전트 로그 (메모리, 최근 50건)
# ---------------------------------------------------------------------------
class AgentLog(BaseModel):
    time: str
    level: str
    agent: str
    message: str


AGENT_LOGS: deque = deque(maxlen=50)


def add_log(agent: str, message: str, level: str = "INFO") -> None:
    AGENT_LOGS.append(AgentLog(time=now_kst().strftime("%H:%M:%S"), level=level, agent=agent, message=message))


set_warning_logger(lambda msg: add_log("weather-agent", msg, "WARN"))


# ---------------------------------------------------------------------------
# 앱 생성
# ---------------------------------------------------------------------------
async def auto_collector():
    """기상청 실황을 주기적으로 조회해 weather_logs 에 자동 적재 (같은 관측 시각은 1건만)."""
    while True:
        try:
            weather = await asyncio.to_thread(get_current_weather)
            if weather.is_live:
                await asyncio.to_thread(save_weather, weather)
        except Exception as e:  # noqa: BLE001 — 수집 실패가 서버를 멈추지 않도록
            add_log("collector", f"자동 수집 실패: {e.__class__.__name__}", "ERROR")
        await asyncio.sleep(config.COLLECT_INTERVAL_SEC)


@asynccontextmanager
async def lifespan(_: FastAPI):
    db.init_db()
    add_log("system", f"SQLite 준비 완료 — {db.DB_PATH.name} ({db.count_weather_logs()}건)")
    if config.KMA_SERVICE_KEY:
        add_log("system", f"Korea Meteorological Administration (KMA) 연동 — getUltraSrtNcst, nx={config.KMA_NX}, ny={config.KMA_NY}")
    else:
        add_log("system", "KMA_SERVICE_KEY 미설정 — .env 에 기상청 인증키를 넣어주세요 (샘플 데이터 표시 중)", "ERROR")
    add_log("system", "myAISky sandbox booted — 24/7 monitoring active")
    task = asyncio.create_task(auto_collector())
    yield
    task.cancel()


app = FastAPI(
    title="myAISky",
    description="AI Weather & Agent Monitoring Dashboard",
    version="0.2.0",
    lifespan=lifespan,
)

# 프론트엔드 정적 파일: /images/sky.jpg, /static/...
app.mount("/images", StaticFiles(directory=str(IMAGES_DIR)), name="images")
app.mount("/static", StaticFiles(directory=str(FRONTEND_DIR)), name="static")


# ---------------------------------------------------------------------------
# DB 모델
# ---------------------------------------------------------------------------
class WeatherLogRecord(BaseModel):
    id: int
    temperature: float
    condition: str
    timestamp: str


class WeatherLogList(BaseModel):
    total: int
    items: List[WeatherLogRecord]


class WeatherLogCreate(BaseModel):
    """수동 적재용 입력 (검증 후 저장)."""

    temperature: float = Field(..., ge=-90, le=60, description="섭씨 온도")
    condition: str = Field(..., min_length=1, max_length=50)


def save_weather(weather: WeatherResponse) -> WeatherLogRecord:
    """기상청 실측 데이터는 관측 시각을 timestamp 로 저장하고, 같은 관측 시각이 이미 있으면 건너뛴다."""
    if weather.is_live:
        existing = db.find_by_timestamp(weather.observed_at)
        if existing:
            return WeatherLogRecord(**existing)
        ts = datetime.fromisoformat(weather.observed_at)
    else:
        ts = now_kst()
    record = db.insert_weather_log(weather.temperature, weather.condition, ts)
    add_log("db-agent", f"weather_logs #{record['id']} 적재 — {record['temperature']}°C / {record['condition']} ({weather.source})")
    return WeatherLogRecord(**record)


# ---------------------------------------------------------------------------
# 페이지
# ---------------------------------------------------------------------------
@app.get("/", include_in_schema=False)
def dashboard():
    return FileResponse(FRONTEND_DIR / "index.html")


# ---------------------------------------------------------------------------
# 날씨 API
# ---------------------------------------------------------------------------
@app.get("/api/weather", response_model=WeatherResponse)
def api_weather(
    lat: float = Query(DEFAULT_LAT, ge=-90, le=90, description="위도"),
    lon: float = Query(DEFAULT_LON, ge=-180, le=180, description="경도"),
    city: str = Query(DEFAULT_CITY, max_length=50, description="표시용 도시명"),
):
    """현재 날씨 — Korea Meteorological Administration (KMA) 초단기실황. 실측 데이터는 SQLite 에 자동 적재."""
    weather = get_current_weather(lat, lon, city)
    add_log("weather-agent", f"{city} {weather.temperature}°C · {weather.condition} ({weather.source})")
    if weather.is_live:
        try:
            save_weather(weather)
        except Exception as e:  # noqa: BLE001 — DB 적재 실패가 날씨 응답을 깨뜨리지 않도록
            add_log("db-agent", f"weather_logs 적재 실패: {e.__class__.__name__}: {_safe_error(e)}", "ERROR")
    return weather


# ---------------------------------------------------------------------------
# SQLite 적재 / 조회 API
# ---------------------------------------------------------------------------
@app.post("/api/weather/logs", response_model=WeatherLogRecord, status_code=201)
def collect_weather_log():
    """현재 기상 데이터를 받아와 weather_logs 테이블에 적재."""
    return save_weather(get_current_weather())


@app.post("/api/weather/logs/manual", response_model=WeatherLogRecord, status_code=201)
def create_weather_log(payload: WeatherLogCreate):
    """검증된 값을 직접 적재 (테스트/수동 입력용)."""
    record = db.insert_weather_log(payload.temperature, payload.condition, now_kst())
    add_log("db-agent", f"weather_logs #{record['id']} 수동 적재")
    return WeatherLogRecord(**record)


@app.get("/api/weather/logs", response_model=WeatherLogList)
def read_weather_logs(
    limit: int = Query(20, ge=1, le=500),
    offset: int = Query(0, ge=0),
):
    return WeatherLogList(
        total=db.count_weather_logs(),
        items=[WeatherLogRecord(**r) for r in db.list_weather_logs(limit, offset)],
    )


@app.get("/api/weather/logs/{log_id}", response_model=WeatherLogRecord)
def read_weather_log(log_id: int):
    record = db.get_weather_log(log_id)
    if record is None:
        raise HTTPException(status_code=404, detail=f"weather_logs #{log_id} 없음")
    return WeatherLogRecord(**record)


# ---------------------------------------------------------------------------
# 에이전트 / 제어 패널 API
# ---------------------------------------------------------------------------
@app.get("/api/logs", response_model=List[AgentLog])
def api_logs():
    return list(AGENT_LOGS)


@app.post("/api/sync")
def api_sync():
    add_log("sync-agent", "수동 데이터 동기화 요청 수신")
    weather = get_current_weather()
    record = save_weather(weather)
    add_log("sync-agent", f"동기화 완료 — {weather.temperature}°C / {weather.condition}")
    return {"status": "ok", "synced_at": weather.observed_at, "weather": weather, "saved": record}


@app.post("/api/report")
def api_report():
    weather = get_current_weather()
    temps = [p.temperature for p in weather.trend] or [weather.temperature]
    stored = db.count_weather_logs()
    report = {
        "generated_at": now_kst().isoformat(timespec="seconds"),
        "city": weather.city,
        "current": f"{weather.temperature}°C, {weather.condition}",
        "today_min": min(temps),
        "today_max": max(temps),
        "stored_records": stored,
        "summary": (
            f"{weather.city}의 현재 기온은 {weather.temperature}°C({weather.condition})이며, "
            f"오늘 기온은 {min(temps)}°C ~ {max(temps)}°C 범위로 예상됩니다. "
            f"DB에 누적된 관측 기록은 {stored}건입니다."
        ),
    }
    add_log("report-agent", "일일 기상 리포트 생성 완료")
    return report


@app.get("/health")
def health():
    return {"status": "ok", "time": now_kst().isoformat(timespec="seconds"), "db": db.DB_PATH.name, "kma": kma_status()}


if __name__ == "__main__":
    import uvicorn

    print(
        "\n🌤️  myAISky 서버 실행 안내 (프로젝트 루트 기준)\n"
        "  [Windows]   run.bat\n"
        "  [mac/Linux] ./run.sh\n"
        "  [직접]      uvicorn backend.main:app --reload   →  http://127.0.0.1:8000\n"
        "  [샌드박스]  uvicorn backend.main:app --host 0.0.0.0 --port 8000\n"
    )
    uvicorn.run("backend.main:app", host="127.0.0.1", port=8000, reload=False)
