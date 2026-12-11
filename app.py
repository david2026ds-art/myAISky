"""
myAISky — AI Weather & Agent Monitoring Dashboard (1교시: 백엔드 + 기본 환경)

실행:
    pip install -r requirements.txt
    uvicorn app:app --reload --host 0.0.0.0 --port 8000

날씨 데이터 소스 (우선순위):
    1) 기상청 단기예보 조회서비스 - 초단기실황(getUltraSrtNcst)
       → 환경변수 KMA_SERVICE_KEY 에 공공데이터포털(data.go.kr) 일반 인증키(Decoding)를 넣으면 사용
    2) Open-Meteo (키 불필요, 공개 날씨 API)
    3) 위 두 가지가 모두 실패하면 샘플(mock) 데이터
"""

import math
import os
import random
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import List, Optional

import requests
from fastapi import FastAPI, Query
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

# ---------------------------------------------------------------------------
# 기본 설정
# ---------------------------------------------------------------------------
BASE_DIR = Path(__file__).resolve().parent
IMAGES_DIR = BASE_DIR / "images"
KST = timezone(timedelta(hours=9))

DEFAULT_CITY = "Seoul"
DEFAULT_LAT = 37.5665
DEFAULT_LON = 126.9780
KMA_SERVICE_KEY = os.getenv("KMA_SERVICE_KEY", "").strip()
HTTP_TIMEOUT = 5

app = FastAPI(title="myAISky", description="AI Weather & Agent Monitoring Dashboard", version="0.1.0")

# /images/sky.jpg 로 배경 이미지를 서빙 (실행 위치와 무관하게 절대경로 사용)
IMAGES_DIR.mkdir(exist_ok=True)
app.mount("/images", StaticFiles(directory=str(IMAGES_DIR)), name="images")


# ---------------------------------------------------------------------------
# 데이터 모델
# ---------------------------------------------------------------------------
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


class AgentLog(BaseModel):
    time: str
    level: str
    agent: str
    message: str


# 에이전트 로그 (메모리 저장, 최근 50건)
AGENT_LOGS: deque = deque(maxlen=50)


def now_kst() -> datetime:
    return datetime.now(KST)


def add_log(agent: str, message: str, level: str = "INFO") -> AgentLog:
    entry = AgentLog(time=now_kst().strftime("%H:%M:%S"), level=level, agent=agent, message=message)
    AGENT_LOGS.append(entry)
    return entry


add_log("system", "myAISky sandbox booted — 24/7 monitoring active")


# ---------------------------------------------------------------------------
# 기상청(KMA) 연동 — 초단기실황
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
    except Exception as e:  # noqa: BLE001 — 초안 단계: 실패 시 다음 소스로 폴백
        add_log("weather-agent", f"KMA API 실패 → 폴백: {e.__class__.__name__}", "WARN")
        return None


# ---------------------------------------------------------------------------
# Open-Meteo 연동 (키 불필요) — 현재값 + 시간별 온도 트렌드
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
        add_log("weather-agent", f"Open-Meteo 실패 → mock 사용: {e.__class__.__name__}", "WARN")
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


# ---------------------------------------------------------------------------
# API 엔드포인트
# ---------------------------------------------------------------------------
@app.get("/api/weather", response_model=WeatherResponse)
def api_weather(
    lat: float = Query(DEFAULT_LAT, description="위도"),
    lon: float = Query(DEFAULT_LON, description="경도"),
    city: str = Query(DEFAULT_CITY, description="표시용 도시명"),
):
    weather = get_current_weather(lat, lon, city)
    add_log("weather-agent", f"{city} {weather.temperature}°C · {weather.condition} ({weather.source})")
    return weather


@app.get("/api/logs", response_model=List[AgentLog])
def api_logs():
    return list(AGENT_LOGS)


@app.post("/api/sync")
def api_sync():
    add_log("sync-agent", "수동 데이터 동기화 요청 수신")
    weather = get_current_weather()
    add_log("sync-agent", f"동기화 완료 — {weather.temperature}°C / {weather.condition}")
    return {"status": "ok", "synced_at": weather.observed_at, "weather": weather}


@app.post("/api/report")
def api_report():
    weather = get_current_weather()
    temps = [p.temperature for p in weather.trend] or [weather.temperature]
    report = {
        "generated_at": now_kst().isoformat(timespec="seconds"),
        "city": weather.city,
        "current": f"{weather.temperature}°C, {weather.condition}",
        "today_min": min(temps),
        "today_max": max(temps),
        "summary": (
            f"{weather.city}의 현재 기온은 {weather.temperature}°C({weather.condition})이며, "
            f"오늘 기온은 {min(temps)}°C ~ {max(temps)}°C 범위로 예상됩니다."
        ),
    }
    add_log("report-agent", "일일 기상 리포트 생성 완료")
    return report


@app.get("/health")
def health():
    return {"status": "ok", "time": now_kst().isoformat(timespec="seconds")}


# ---------------------------------------------------------------------------
# 대시보드 UI
# ---------------------------------------------------------------------------
DASHBOARD_HTML = """<!DOCTYPE html>
<html lang="ko">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>myAISky — AI Weather & Agent Monitoring Dashboard</title>
<style>
  :root {
    --cream: #F8F5EE;
    --ink: #2B2A27;
    --muted: #7A746A;
    --line: #E6E0D3;
    --accent: #C9784A;
    --sky: #5B8DB8;
    --charcoal: #24262B;
    --ok: #3FA66B;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    min-height: 100vh;
    font-family: "Pretendard", -apple-system, BlinkMacSystemFont, "Apple SD Gothic Neo", "Segoe UI", sans-serif;
    color: var(--ink);
    background-image: url('/images/sky.jpg');
    background-size: cover;
    background-position: center;
    background-attachment: fixed;
    background-color: #9fb8cf;
    padding: 40px 20px;
  }
  .container {
    max-width: 1200px;
    margin: 0 auto;
    background: rgba(248, 245, 238, 0.94);
    border-radius: 24px;
    box-shadow: 0 20px 60px rgba(30, 40, 60, 0.25), 0 2px 8px rgba(30, 40, 60, 0.08);
    padding: 32px 36px;
    backdrop-filter: blur(6px);
  }
  header { display: flex; justify-content: space-between; align-items: flex-start; gap: 16px; margin-bottom: 28px; }
  h1 { font-size: 34px; font-weight: 800; letter-spacing: -0.5px; }
  h1 span { color: var(--sky); }
  .subtitle { color: var(--muted); margin-top: 4px; font-size: 15px; }
  .badge {
    display: inline-flex; align-items: center; gap: 8px; white-space: nowrap;
    background: #fff; border: 1px solid var(--line); border-radius: 999px;
    padding: 8px 16px; font-size: 13px; font-weight: 600;
    box-shadow: 0 2px 6px rgba(0,0,0,0.05);
  }
  .dot { width: 9px; height: 9px; border-radius: 50%; background: var(--ok); box-shadow: 0 0 0 0 rgba(63,166,107,.6); animation: pulse 2s infinite; }
  @keyframes pulse { 0% { box-shadow: 0 0 0 0 rgba(63,166,107,.6);} 70% { box-shadow: 0 0 0 10px rgba(63,166,107,0);} 100% { box-shadow: 0 0 0 0 rgba(63,166,107,0);} }

  .card { background: #fff; border: 1px solid var(--line); border-radius: 18px; padding: 20px 22px; box-shadow: 0 4px 14px rgba(0,0,0,0.04); }
  .card h2 { font-size: 15px; font-weight: 700; margin-bottom: 14px; }
  .label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: .6px; }

  .stats { display: grid; grid-template-columns: repeat(4, 1fr); gap: 16px; margin-bottom: 20px; }
  .stat .value { font-size: 28px; font-weight: 800; margin-top: 6px; }
  .stat .sub { font-size: 12px; color: var(--muted); margin-top: 2px; }

  .main { display: grid; grid-template-columns: 1.6fr 1fr; gap: 20px; margin-bottom: 20px; }
  .left { display: flex; flex-direction: column; gap: 20px; }
  .analysis { display: grid; grid-template-columns: repeat(3, 1fr); gap: 12px; }
  .analysis div { background: var(--cream); border-radius: 12px; padding: 12px 14px; }
  .analysis b { display: block; font-size: 18px; margin-top: 4px; }
  .insight { margin-top: 14px; font-size: 14px; line-height: 1.6; color: #4a463f; }
  #chart { width: 100%; height: 220px; }

  .log-panel {
    background: var(--charcoal); color: #D8DCE3; border-radius: 18px; padding: 20px 22px;
    box-shadow: 0 8px 24px rgba(0,0,0,0.25); display: flex; flex-direction: column; min-height: 460px;
  }
  .log-panel h2 { color: #fff; font-size: 15px; margin-bottom: 14px; display: flex; justify-content: space-between; align-items: center; }
  .log-panel h2 small { font-weight: 500; color: #8B919C; font-size: 11px; }
  #logs { flex: 1; overflow-y: auto; font-family: "SF Mono", Menlo, Consolas, monospace; font-size: 12.5px; line-height: 1.7; max-height: 520px; }
  .log-line { padding: 3px 0; border-bottom: 1px dashed rgba(255,255,255,0.06); }
  .log-time { color: #6E7581; }
  .lv-INFO { color: #7FC8A9; } .lv-WARN { color: #F2C14E; } .lv-ERROR { color: #F07167; }
  .log-agent { color: #8DB7F0; }

  .control { display: flex; justify-content: space-between; align-items: center; gap: 16px; flex-wrap: wrap; }
  .buttons { display: flex; gap: 10px; flex-wrap: wrap; }
  button {
    border: none; border-radius: 12px; padding: 12px 20px; font-size: 14px; font-weight: 700; cursor: pointer;
    transition: transform .1s ease, box-shadow .2s ease, opacity .2s;
  }
  button:hover { transform: translateY(-1px); box-shadow: 0 6px 14px rgba(0,0,0,0.12); }
  button:disabled { opacity: .5; cursor: wait; }
  .btn-primary { background: var(--charcoal); color: #fff; }
  .btn-accent { background: var(--accent); color: #fff; }
  .btn-ghost { background: var(--cream); color: var(--ink); border: 1px solid var(--line); }
  #report { margin-top: 14px; font-size: 14px; line-height: 1.6; background: var(--cream); border-radius: 12px; padding: 14px 16px; display: none; }

  footer { text-align: center; font-size: 12px; color: var(--muted); margin-top: 20px; }

  @media (max-width: 900px) {
    .stats { grid-template-columns: repeat(2, 1fr); }
    .main { grid-template-columns: 1fr; }
    header { flex-direction: column; }
  }
</style>
</head>
<body>
<div class="container">
  <header>
    <div>
      <h1>my<span>AI</span>Sky</h1>
      <p class="subtitle">AI Weather &amp; Agent Monitoring Dashboard</p>
    </div>
    <div class="badge"><span class="dot"></span>24/7 Sandbox Active</div>
  </header>

  <!-- 상단 통계 카드 -->
  <section class="stats">
    <div class="card stat"><div class="label">현재 기온</div><div class="value" id="s-temp">--</div><div class="sub" id="s-city">-</div></div>
    <div class="card stat"><div class="label">날씨 상태</div><div class="value" id="s-cond" style="font-size:22px">--</div><div class="sub" id="s-source">-</div></div>
    <div class="card stat"><div class="label">습도 / 풍속</div><div class="value" id="s-hum">--</div><div class="sub" id="s-wind">-</div></div>
    <div class="card stat"><div class="label">에이전트 이벤트</div><div class="value" id="s-logs">0</div><div class="sub" id="s-updated">-</div></div>
  </section>

  <!-- 메인 2분할 -->
  <section class="main">
    <div class="left">
      <div class="card">
        <h2>🌤️ 실시간 기상 데이터 분석</h2>
        <div class="analysis">
          <div><span class="label">오늘 최저</span><b id="a-min">--</b></div>
          <div><span class="label">오늘 최고</span><b id="a-max">--</b></div>
          <div><span class="label">일교차</span><b id="a-range">--</b></div>
        </div>
        <p class="insight" id="a-insight">데이터를 불러오는 중입니다…</p>
      </div>
      <div class="card">
        <h2>📈 온도 트렌드 (오늘, 시간별)</h2>
        <svg id="chart" viewBox="0 0 640 220" preserveAspectRatio="none"></svg>
      </div>
    </div>

    <div class="log-panel">
      <h2>🤖 AI 에이전트 실시간 로그 <small>auto-refresh 5s</small></h2>
      <div id="logs"></div>
    </div>
  </section>

  <!-- 하단 수동 제어 패널 -->
  <section class="card">
    <div class="control">
      <div>
        <h2 style="margin-bottom:4px">🛠️ Manual Control Panel</h2>
        <span class="label">데이터 동기화 및 리포트 생성</span>
      </div>
      <div class="buttons">
        <button class="btn-primary" id="btn-sync">🔄 데이터 동기화</button>
        <button class="btn-accent" id="btn-report">📝 리포트 생성</button>
        <button class="btn-ghost" onclick="window.open('/api/weather','_blank')">{ } JSON 보기</button>
      </div>
    </div>
    <div id="report"></div>
  </section>

  <footer>myAISky · FastAPI Sandbox · <a href="/docs" style="color:inherit">API Docs</a></footer>
</div>

<script>
const $ = (id) => document.getElementById(id);
const fmt = (v, unit) => (v === null || v === undefined) ? '--' : `${v}${unit}`;

function renderChart(trend) {
  const svg = $('chart');
  if (!trend || !trend.length) { svg.innerHTML = ''; return; }
  const W = 640, H = 220, P = { l: 36, r: 12, t: 14, b: 26 };
  const temps = trend.map(p => p.temperature);
  let min = Math.floor(Math.min(...temps)) - 1, max = Math.ceil(Math.max(...temps)) + 1;
  const x = i => P.l + i * (W - P.l - P.r) / Math.max(trend.length - 1, 1);
  const y = t => P.t + (max - t) * (H - P.t - P.b) / (max - min);
  const pts = trend.map((p, i) => `${x(i).toFixed(1)},${y(p.temperature).toFixed(1)}`);
  const area = `M${x(0)},${H - P.b} L${pts.join(' L')} L${x(trend.length - 1)},${H - P.b} Z`;
  const nowH = new Date().getHours();
  let grid = '';
  for (let k = 0; k <= 4; k++) {
    const t = min + (max - min) * k / 4, yy = y(t);
    grid += `<line x1="${P.l}" x2="${W - P.r}" y1="${yy}" y2="${yy}" stroke="#EEE8DC"/>`;
    grid += `<text x="${P.l - 6}" y="${yy + 4}" font-size="10" text-anchor="end" fill="#9A9488">${t.toFixed(0)}°</text>`;
  }
  let labels = '';
  trend.forEach((p, i) => { if (i % 3 === 0) labels += `<text x="${x(i)}" y="${H - 8}" font-size="10" text-anchor="middle" fill="#9A9488">${p.time}</text>`; });
  const nowIdx = trend.findIndex(p => parseInt(p.time) === nowH);
  const nowMark = nowIdx >= 0
    ? `<line x1="${x(nowIdx)}" x2="${x(nowIdx)}" y1="${P.t}" y2="${H - P.b}" stroke="#C9784A" stroke-dasharray="3 3"/>
       <circle cx="${x(nowIdx)}" cy="${y(trend[nowIdx].temperature)}" r="5" fill="#C9784A" stroke="#fff" stroke-width="2"/>`
    : '';
  svg.innerHTML = `
    <defs><linearGradient id="g" x1="0" x2="0" y1="0" y2="1">
      <stop offset="0%" stop-color="#5B8DB8" stop-opacity=".35"/><stop offset="100%" stop-color="#5B8DB8" stop-opacity="0"/>
    </linearGradient></defs>
    ${grid}<path d="${area}" fill="url(#g)"/>
    <polyline points="${pts.join(' ')}" fill="none" stroke="#5B8DB8" stroke-width="2.5" stroke-linejoin="round"/>
    ${nowMark}${labels}`;
}

async function loadWeather() {
  try {
    const w = await (await fetch('/api/weather')).json();
    $('s-temp').textContent = `${w.temperature}°C`;
    $('s-city').textContent = w.city;
    $('s-cond').textContent = w.condition;
    $('s-source').textContent = `source: ${w.source}`;
    $('s-hum').textContent = fmt(w.humidity, '%');
    $('s-wind').textContent = `풍속 ${fmt(w.wind_speed, ' m/s')}`;
    $('s-updated').textContent = `업데이트 ${new Date(w.observed_at).toLocaleTimeString('ko-KR')}`;
    const temps = w.trend.map(p => p.temperature);
    if (temps.length) {
      const mn = Math.min(...temps), mx = Math.max(...temps);
      $('a-min').textContent = `${mn}°C`; $('a-max').textContent = `${mx}°C`;
      $('a-range').textContent = `${(mx - mn).toFixed(1)}°C`;
      const tip = (mx - mn) >= 10 ? '일교차가 커요. 겉옷을 챙기세요.' : '기온 변화가 완만한 하루입니다.';
      $('a-insight').textContent = `${w.city}의 현재 기온은 ${w.temperature}°C, ${w.condition}입니다. ${tip}`;
    }
    renderChart(w.trend);
  } catch (e) { $('a-insight').textContent = '날씨 데이터를 불러오지 못했습니다.'; }
}

async function loadLogs() {
  try {
    const logs = await (await fetch('/api/logs')).json();
    $('s-logs').textContent = logs.length;
    const box = $('logs');
    box.innerHTML = logs.slice().reverse().map(l =>
      `<div class="log-line"><span class="log-time">[${l.time}]</span> <span class="lv-${l.level}">${l.level}</span> <span class="log-agent">${l.agent}</span> ${l.message.replace(/</g,'&lt;')}</div>`
    ).join('');
  } catch (e) {}
}

async function post(btn, url) {
  btn.disabled = true;
  try { return await (await fetch(url, { method: 'POST' })).json(); }
  finally { btn.disabled = false; loadLogs(); }
}

$('btn-sync').onclick = async (e) => { await post(e.currentTarget, '/api/sync'); loadWeather(); };
$('btn-report').onclick = async (e) => {
  const r = await post(e.currentTarget, '/api/report');
  const box = $('report');
  box.style.display = 'block';
  box.innerHTML = `<b>📝 리포트 (${new Date(r.generated_at).toLocaleString('ko-KR')})</b><br>${r.summary}`;
};

loadWeather(); loadLogs();
setInterval(loadLogs, 5000);
setInterval(loadWeather, 10 * 60 * 1000);
</script>
</body>
</html>
"""


@app.get("/", response_class=HTMLResponse)
def dashboard():
    return HTMLResponse(DASHBOARD_HTML)


if __name__ == "__main__":
    import uvicorn

    print(
        "\n🌤️  myAISky 서버 실행 안내\n"
        "  [로컬]      uvicorn app:app --reload --port 8000   →  http://127.0.0.1:8000\n"
        "  [샌드박스]  uvicorn app:app --host 0.0.0.0 --port 8000\n"
        "  [API 문서]  http://127.0.0.1:8000/docs\n"
        "  [기상청]    export KMA_SERVICE_KEY='발급받은_인증키' 후 실행 시 기상청 실황 사용\n"
    )
    uvicorn.run("app:app", host="0.0.0.0", port=8000, reload=False)
