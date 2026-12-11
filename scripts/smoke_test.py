"""myAISky smoke test — 에이전트(weather-healer / ops-monitor / deploy-guardian) 공용 검증 스크립트.

임시 포트(기본 8765)로 서버를 띄워 핵심 엔드포인트와 DB 스키마를 점검한 뒤 종료한다.
실행: .venv/bin/python scripts/smoke_test.py      (성공 시 exit 0, 실패 시 exit 1)
"""

import json
import os
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
PORT = int(os.getenv("SMOKE_PORT", "8765"))
BASE = f"http://127.0.0.1:{PORT}"
DB_PATH = ROOT / "backend" / "weather_logs.db"
REQUIRED_COLUMNS = {"id", "temperature", "condition", "timestamp"}

results = []


def check(name, ok, detail=""):
    results.append(ok)
    print(f"[{'PASS' if ok else 'FAIL'}] {name}" + (f" — {detail}" if detail else ""))


def get(path, method="GET", base=BASE):
    req = urllib.request.Request(base + path, method=method)
    with urllib.request.urlopen(req, timeout=30) as res:
        return res.status, res.read()


def main() -> int:
    # 1) 문법/임포트
    r = subprocess.run([sys.executable, "-c", "import backend.main"], cwd=ROOT, capture_output=True, text=True)
    check("backend.main import", r.returncode == 0, r.stderr.strip().splitlines()[-1] if r.returncode else "")
    if r.returncode:
        return 1

    # 2) 임시 서버 기동
    env = dict(os.environ, COLLECT_INTERVAL_SEC="3600")
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--port", str(PORT)],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True,
    )
    try:
        for _ in range(30):
            try:
                if get("/health")[0] == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.5)
        else:
            check("server start", False, "30회 대기 후에도 /health 응답 없음")
            return 1
        check("server start", True, BASE)

        for path in ["/", "/images/sky.jpg"]:
            status, _ = get(path)
            check(f"GET {path}", status == 200, str(status))

        status, body = get("/api/weather")
        w = json.loads(body)
        check("GET /api/weather", status == 200 and "temperature" in w and "condition" in w,
              f"{w.get('temperature')}°C {w.get('condition')}")
        check("weather source = KMA live", w.get("is_live") is True and "KMA" in w.get("source", ""),
              f"source={w.get('source')!r}, is_live={w.get('is_live')}")
        check("weather trend (24h)", len(w.get("trend", [])) >= 20, f"{len(w.get('trend', []))} points")

        status, body = get("/api/weather/logs?limit=3")
        logs = json.loads(body)
        check("GET /api/weather/logs", status == 200 and logs.get("total", 0) >= 1, f"total={logs.get('total')}")

        status, body = get("/api/logs")
        key = os.getenv("KMA_SERVICE_KEY") or _read_env_key()
        check("API key not leaked in agent logs", not key or key not in body.decode(), "")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()

    # 3) 폴백 검증: 잘못된 키(403)로 띄운 서버에서도 200 + 최근 관측값 폴백, 키 비노출, DB 미적재
    if not _check_fallback():
        return 1

    # 4) DB 스키마
    if DB_PATH.exists():
        with sqlite3.connect(DB_PATH) as conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(weather_logs)")}
        check("weather_logs schema", REQUIRED_COLUMNS <= cols, ", ".join(sorted(cols)))
    else:
        check("weather_logs.db exists", False, str(DB_PATH))

    passed = sum(results)
    print(f"\n{passed}/{len(results)} passed")
    return 0 if all(results) else 1


def _count_rows() -> int:
    with sqlite3.connect(f"file:{DB_PATH}?mode=ro", uri=True) as conn:
        return conn.execute("SELECT COUNT(*) FROM weather_logs").fetchone()[0]


def _check_fallback() -> bool:
    port = PORT + 1
    base = f"http://127.0.0.1:{port}"
    bad_key = "invalid_test_key"
    real_key = os.getenv("KMA_SERVICE_KEY") or _read_env_key()
    rows_before = _count_rows()
    env = dict(os.environ, COLLECT_INTERVAL_SEC="3600", KMA_SERVICE_KEY=bad_key)
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "backend.main:app", "--port", str(port)],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(30):
            try:
                if get("/health", base=base)[0] == 200:
                    break
            except Exception:  # noqa: BLE001
                time.sleep(0.5)
        else:
            check("fallback server start (invalid key)", False, "30회 대기 후에도 /health 응답 없음")
            return False
        status, body = get("/api/weather", base=base)
        w = json.loads(body)
        check("fallback: GET /api/weather (403 key)", status == 200 and w.get("is_live") is False
              and "최근 관측값" in w.get("source", ""), f"{status}, source={w.get('source')!r}")
        _, body = get("/health", base=base)
        kma = json.loads(body).get("kma", {})
        check("fallback: auth cooldown active", kma.get("state") == "auth_cooldown", f"kma={kma}")
        texts = [get(p, base=base)[1].decode() for p in ["/api/logs", "/api/weather", "/health"]]
        leaked = [k for k in (bad_key, real_key) if k and any(k in t for t in texts)]
        check("fallback: API key not leaked", not leaked, "")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            proc.kill()
    rows_after = _count_rows()
    check("fallback: no DB insert", rows_after == rows_before, f"{rows_before} -> {rows_after}")
    return True


def _read_env_key() -> str:
    env = ROOT / ".env"
    if env.exists():
        for line in env.read_text(encoding="utf-8").splitlines():
            if line.startswith("KMA_SERVICE_KEY="):
                return line.split("=", 1)[1].strip()
    return ""


if __name__ == "__main__":
    sys.exit(main())
