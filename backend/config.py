"""환경변수 설정 — 프로젝트 루트의 .env 파일을 읽어 os.environ 에 채운다 (이미 설정된 값이 우선)."""

import os
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
ENV_FILE = ROOT_DIR / ".env"


def load_env(path: Path = ENV_FILE) -> None:
    if not path.exists():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))


load_env()

KMA_BASE_URL = os.getenv("KMA_BASE_URL", "https://apis.data.go.kr/1360000/VilageFcstInfoService_2.0").rstrip("/")
KMA_SERVICE_KEY = os.getenv("KMA_SERVICE_KEY", "").strip()
KMA_NX = int(os.getenv("KMA_NX", "55"))
KMA_NY = int(os.getenv("KMA_NY", "127"))
COLLECT_INTERVAL_SEC = int(os.getenv("COLLECT_INTERVAL_SEC", "600"))  # 자동 적재 주기 (기본 10분)
