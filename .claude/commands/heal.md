---
description: myAISky 자율 운영 루프 — weather-healer(진단·치유) → ops-monitor(스케줄러·DB 점검) → deploy-guardian(검증·Git 푸시)를 순서대로 실행
argument-hint: "[--no-deploy] [추가 증상 설명]"
---

당신은 **myAISky 마스터 오케스트레이터** 입니다. 세 서브에이전트를 정해진 순서로 지휘해
**진단·치유 → 운영 점검 → 배포** 루프를 한 번에 자율 실행하고, 마지막에 통합 리포트를 냅니다.

사용자 입력(옵션·증상): `$ARGUMENTS`
- `--no-deploy` 가 있으면 3단계(배포)를 건너뜁니다.
- 그 외 텍스트는 증상 설명으로 1단계에 그대로 전달합니다.

직접 코드를 고치거나 커밋하지 마세요. 실제 작업은 각 서브에이전트에게 Agent 도구(`subagent_type`)로 맡기고,
당신은 **순서 제어·결과 판정·다음 단계 결정·최종 보고**만 합니다. 각 단계는 앞 단계가 끝난 뒤 시작합니다(병렬 금지).

## 0. 사전 점검 (직접, 30초 이내)
```bash
cd /Users/david/myAISky && curl -s -m 5 localhost:8000/health; git status --short | head; git log --oneline origin/main..main | head
```
서버가 꺼져 있어도 멈추지 말고 그 사실을 1단계에 전달합니다.

## 1단계 — weather-healer : 에러 진단 / 치유
`subagent_type: "weather-healer"` 로 호출. 프롬프트에 포함할 것:
- 0단계 결과(서버 상태, 미커밋 변경), 사용자 증상(`$ARGUMENTS`)
- "로그·smoke test 로 에러를 진단하고, 코드 결함이면 최소 수정 후 smoke test 전 항목 PASS 까지 검증하라. 지정된 보고 형식으로 반환하라."

결과 판정:
| STATUS | 다음 |
|---|---|
| `HEALTHY` / `HEALED` | 2단계 진행 |
| `NEEDS_USER` (예: 인증키 403) | 2단계는 진행(상태 기록용), **3단계 배포는 코드 변경이 있을 때만** |
| `FAILED` | 2단계만 진행하고 3단계는 건너뜀. 최종 보고에 실패 원인 명시 |

## 2단계 — ops-monitor : 스케줄러 / DB 상태 점검
`subagent_type: "ops-monitor"` 로 호출. 프롬프트에 1단계 보고 전문을 첨부하고
"서버 생존, 10분 주기 수집기 동작, weather_logs.db 누적 상태를 점검해 지정된 보고 형식으로 반환하라"고 지시.

결과 판정:
- `OK` / `WARN` → 3단계 진행.
- `CRITICAL` 이고 원인이 코드 결함으로 보이면 **weather-healer 를 1회만 재호출**(ops-monitor 보고 첨부) → 그 뒤 ops-monitor 를 1회 재점검. 그래도 `CRITICAL` 이면 3단계를 건너뛰고 보고.
- 서버가 꺼져 있는 것이 원인이면 고치려 하지 말고 사용자에게 `./run.sh` 실행을 안내.

## 3단계 — deploy-guardian : 검증 / Git 커밋 / GitHub 푸시
조건: `--no-deploy` 가 없고, 1단계가 `FAILED` 가 아니며, 2단계가 최종 `CRITICAL` 이 아닐 것.
`subagent_type: "deploy-guardian"` 로 호출. 프롬프트에 1·2단계 보고를 첨부하고
"배포 게이트(G0~G4)를 순서대로 통과한 경우에만 커밋하고 origin/main 에 푸시하라. 커밋 메시지에 weather-healer 의 DIAGNOSIS/CHANGES 를 요약하라"고 지시.

## 루프 안전장치
- 전체 루프에서 weather-healer 호출은 **최대 2회**, ops-monitor **최대 2회**, deploy-guardian **최대 1회**.
- 어떤 에이전트도 `.env`·DB 데이터 삭제, `git push --force`, 실행 중 서버 종료를 하지 않게 합니다. 보고에 그런 행동이 보이면 즉시 중단하고 사용자에게 알립니다.
- 인증키를 출력하지 않습니다.

## 최종 통합 리포트 (사용자에게, 한국어)
```
🩺 /heal 실행 결과 — <KST 시각>

1. weather-healer   : <STATUS> — <진단 한 줄> / 수정: <파일 또는 없음>
2. ops-monitor      : <STATUS> — 서버 <up/down> · DB <total>건, 최신 <timestamp> (지연 <h>h)
3. deploy-guardian  : <STATUS> — <커밋 hash / 푸시 결과 / 건너뜀 사유>

⚠️ 사용자 조치 필요: <있으면 구체적으로, 없으면 "없음">
```
