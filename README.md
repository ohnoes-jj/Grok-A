# 군사 관련 재난문자 알림 (GitHub Actions)

1시간마다 국민안전24(safekorea.go.kr)의 재난문자를 확인해서, **군사 관련 새 문자가 있을 때만** 봇을 깨워요.
없으면 아무 알림도 보내지 않아요. (봇 사용량이 거의 안 들어요)

## 어떻게 움직이나요?
1. 국민안전24 재난문자 목록에서 최근 90분 문자를 가져와요. (회원가입·API 키 필요 없음)
2. 키워드(경계경보, 공습경보, 민방공, 사격훈련, 비행훈련, 북한, 무인기, 오물풍선 …)로 먼저 걸러요.
3. 걸러진 문자가 **있을 때만** Gemini(`gemini-3.5-flash-lite`)에게 "진짜 군사 관련인지, 급한지" 물어봐요.
   - 강풍·산불·폭염·실종자·황사 같은 건 제외해요. 오발령 정정·경보 해제는 포함해요.
   - Gemini가 안 되면 키워드만으로 판단해서 알림을 빼먹지 않아요.
4. 이미 알린 문자는 `seen.json`에 기록해서 다시 알리지 않아요. (7일 지난 기록은 자동 삭제)
5. 새 문자가 있으면 웹훅으로 아래 모양의 JSON을 보내요.

```json
{"items": [{"type": "경계경보", "region": "경상북도 울릉군",
  "sent_at_kst": "2026-11-24 07:53:05", "summary": "한 줄 요약",
  "urgent": true, "source_url": "https://www.safekorea.go.kr/..."}]}
```

## 처음 한 번만 설정하기
GitHub 저장소 → **Settings → Secrets and variables → Actions**

| 이름 | 종류 | 내용 |
|---|---|---|
| `GEMINI_API_KEY` | Secret | Gemini API 키 |
| `WEBHOOK_URL` | Secret | 봇을 깨우는 웹훅 주소 |
| `WEBHOOK_SECRET` | Secret | 웹훅 비밀번호(토큰) |
| `WEBHOOK_AUTH_HEADER` | Variable (선택) | 헤더 모양. 비워 두면 `Authorization: Bearer <secret>` |

헤더 모양을 바꾸고 싶으면 예를 들어 `X-Webhook-Secret: <secret>` 처럼 쓰세요. `<secret>` 자리에 비밀번호가 들어가요.

키·주소·비밀번호는 **절대 코드나 채팅에 적지 마세요.** Secrets에만 넣으면 로그에도 가려져요.

## 사용법
- 자동: 매시 정각(UTC)에 실행돼요. 한국 시간으로도 매시 정각이에요.
- 손으로 실행: 저장소 → **Actions → military-alerts → Run workflow**
- 내 컴퓨터에서 시험(알림·저장 없이 결과만 보기):
  ```
  pip install requests
  python check_alerts.py --dry-run --minutes 90 --verbose
  ```
  (`--no-gemini`: Gemini 없이 키워드만, `--minutes 11000`: 최근 일주일 보기)

## 알아 둘 점
- GitHub는 60일 동안 저장소에 활동이 없으면 예약 실행을 멈춰요. 이 프로젝트는 하루에 한 번 `seen.json`을 갱신해서 활동이 남도록 했어요.
- GitHub의 예약 실행은 몇 분 늦을 수 있어요.
- 국민안전24 서버가 가끔 연결을 끊어서, 스크립트가 알아서 여러 번 다시 시도해요. 그래도 안 되면 경고만 남기고 넘어가고, 다음 실행이 최근 60분을 다시 봐서 놓친 문자를 챙겨요.
- 웹훅 전송이 실패하면 그 문자는 기록하지 않아서 다음 실행에서 다시 보내요.
