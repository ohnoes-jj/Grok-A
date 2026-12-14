#!/usr/bin/env python3
"""군사 관련 재난문자 확인 스크립트 (표준 라이브러리 + requests만 사용).

흐름: 국민안전24에서 최근 재난문자 가져오기 -> 키워드로 1차 거르기 ->
(후보가 있을 때만) Gemini로 군사 관련 여부 확인 -> 새 문자만 웹훅으로 알림.
비밀값(API 키, 웹훅 주소/비밀번호)은 절대 출력하지 않는다.
"""
import argparse
import html
import json
import os
import re
import sys
import time
from datetime import datetime, timedelta, timezone

import requests

KST = timezone(timedelta(hours=9))
BASE = "https://www.safekorea.go.kr/safekorea-kor"
LIST_URL = BASE + "/ctim/cmsg/calamitySms.do"
SOURCE_URL = LIST_URL + "?menuSn=34&firstYn=Y"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0 Safari/537.36")
STATE_FILE = os.environ.get("STATE_FILE") or os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "seen.json")
DEFAULT_MODEL = "gemini-3.5-flash-lite"
PRUNE_DAYS = 7

# ---------------------------------------------------------------- 키워드
# 1차 거르기: 하나라도 들어 있으면 "후보" (넓게 잡고, 정확한 판단은 Gemini가 한다)
PREFILTER = re.compile(
    r"경계경보|공습경보|민방공|민방위|공습|대피|사격|포격|실탄|비행훈련|전투기|군용기|"
    r"북한|미사일|도발|무인기|오물|풍선|폭발음|소음|오발령|정정|훈련|영공|항공기|비행체|침범"
)
# Gemini가 없을 때(실패/키 없음) 쓰는 엄격한 키워드 판정
STRONG = re.compile(
    r"공습경보|민방공|민방위|공습|북한|미사일|도발|무인기|오물풍선|오물|사격훈련|포사격|"
    r"사격|포격|실탄|비행훈련|전투기|군용기|오발령|영공|침범|비행체"
)
ALERT = re.compile(r"경계경보|공습경보")  # 경계경보는 날씨 용도도 있어 따로 판단
NON_MIL_CONTEXT = re.compile(
    r"황사|미세먼지|풍랑|강풍|태풍|호우|폭우|대설|폭염|한파|산불|지진|해일|"
    r"기상|건조|가뭄|홍수|산사태|감염병|코로나|독감|조류|구제역|ASF|실종"
)
CANCEL = re.compile(r"해제|정정|오발령|취소|상황\s*종료")
URGENT = re.compile(r"경계경보|공습경보|대피|민방공")


def kw_verdict(text):
    """Gemini 없이 키워드만으로 군사 관련 여부 판단 -> (군사?, 급함?, 종류)"""
    has_alert = bool(ALERT.search(text))
    weather = bool(NON_MIL_CONTEXT.search(text))
    mil = False
    kind = "군사 관련"
    if STRONG.search(text):
        mil = True
    if has_alert and not weather:
        mil = True
    if has_alert and weather and re.search(r"북한|미사일|공습|민방위|군", text):
        mil = True
    if re.search(r"(폭발음|소음)", text) and re.search(r"사격|훈련|포|군|전투기|비행", text):
        mil = True
    if re.search(r"대피", text) and not re.search(r"북한|미사일|공습|민방|경계경보|공습경보", text):
        pass  # 대피 단독은 군사로 보지 않음 (산불 등)
    if re.search(r"산불|화재", text) and not re.search(r"북한|미사일|공습|사격|포격|군", text):
        mil = False
    if not mil:
        return False, False, ""
    if re.search(r"사격|포격|포사격", text):
        kind = "사격훈련"
    elif re.search(r"비행훈련|전투기|군용기", text):
        kind = "군 비행훈련"
    elif re.search(r"무인기|오물|풍선", text):
        kind = "무인기·오물풍선"
    elif re.search(r"북한|미사일|도발", text):
        kind = "북한 도발"
    elif re.search(r"공습경보|민방공|민방위", text):
        kind = "공습·민방공"
    elif has_alert:
        kind = "경계경보"
    if CANCEL.search(text):
        kind += " 해제/정정"
        return True, False, kind
    return True, bool(URGENT.search(text)), kind


# ---------------------------------------------------------------- 가져오기
class FetchError(RuntimeError):
    """국민안전24에 끝내 접속하지 못했을 때."""


def http_post(session, data, tries=6):
    """국민안전24 서버가 가끔 TLS 연결을 끊어서 여러 번 재시도한다."""
    last = None
    for i in range(tries):
        try:
            r = session.post(LIST_URL, data=data, timeout=15,
                             headers={"Referer": SOURCE_URL, "User-Agent": UA})
            if r.status_code == 200 and "onSubmit(" in r.text:
                return r.text
            last = "HTTP %s" % r.status_code
        except requests.RequestException as e:
            last = type(e).__name__
        time.sleep(2 + 3 * i)
    raise FetchError("국민안전24 접속 실패: %s" % last)


ROW = re.compile(r"<tr\s*>(.*?)</tr>", re.S)


def parse_page(page_html):
    items = []
    for row in ROW.findall(page_html):
        m_id = re.search(r"onSubmit\('(\d+)'\)", row)
        m_dt = re.search(r"발송일시\s*:\s*(\d{4}/\d{2}/\d{2} \d{2}:\d{2}:\d{2})", row)
        m_txt = re.search(r"<a [^>]*>(.*?)</a>", row, re.S)
        if not (m_id and m_dt and m_txt):
            continue
        cells = re.findall(r"<td>(.*?)</td>", row, re.S)
        m_area = re.search(r"송출지역\s*:\s*(.*?)\s*</p>", row, re.S)
        m_step = re.search(r"긴급단계\s*:\s*(.*?)\s*ㆍ", row, re.S)
        clean = lambda s: html.unescape(re.sub(r"<[^>]+>|&nbsp;", " ", s)).strip()
        sent = datetime.strptime(m_dt.group(1), "%Y/%m/%d %H:%M:%S").replace(tzinfo=KST)
        items.append({
            "id": m_id.group(1),
            "category": clean(cells[0]) if cells else "",
            "text": re.sub(r"\s+", " ", clean(m_txt.group(1))),
            "sent_at": sent,
            "region": re.sub(r"\s+", " ", clean(m_area.group(1))) if m_area else "",
            "step": clean(m_step.group(1)) if m_step else "",
        })
    return items


def fetch_recent(minutes, max_pages=30):
    cutoff = datetime.now(KST) - timedelta(minutes=minutes)
    start = (cutoff - timedelta(days=1)).strftime("%Y-%m-%d")
    end = (datetime.now(KST) + timedelta(days=1)).strftime("%Y-%m-%d")
    session = requests.Session()
    found, seen_ids = [], set()
    for page in range(1, max_pages + 1):
        data = {"menuSn": "34", "currentPage": str(page), "readYn": "Y",
                "startDate": start, "endDate": end}
        items = parse_page(http_post(session, data))
        if not items:
            break
        for it in items:
            if it["id"] not in seen_ids:
                seen_ids.add(it["id"])
                found.append(it)
        if min(i["sent_at"] for i in items) < cutoff:
            break  # 목록은 최신순이라 더 볼 필요 없음
        time.sleep(1)
    return [i for i in found if i["sent_at"] >= cutoff]


# ---------------------------------------------------------------- Gemini
PROMPT = """너는 한국 재난문자 분류기다. 아래 JSON 배열의 각 재난문자가 '군사 관련'인지 판단해라.
군사 관련: 경계경보(공습·민방공 목적), 공습경보, 민방공, 군 관련 대피 안내, 군 비행훈련·사격훈련·포사격,
전투기 소음, 북한 미사일·도발, 무인기·오물풍선, 군 관련 폭발음·소음, 그리고 오발령 정정/경보 해제.
군사 관련 아님: 강풍·산불·폭염·한파·호우·실종자·교통통제 등, 그리고 날씨·황사 등 비군사적 '경계경보'.
urgent=true: 실제 경계경보/공습경보 발령이나 대피 안내처럼 즉시 행동이 필요한 경우만. 해제·정정·훈련 안내는 urgent=false.
summary: 한국어 한 문장(60자 이내)으로 핵심만. type: 짧은 종류 이름(예: 경계경보, 사격훈련, 오발령 정정).
입력의 id를 그대로 돌려줘라.

입력:
%s"""


def gemini_classify(cands):
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        return None
    model = os.environ.get("GEMINI_MODEL", "").strip() or DEFAULT_MODEL
    url = "https://generativelanguage.googleapis.com/v1beta/models/%s:generateContent" % model
    body = {
        "contents": [{"parts": [{"text": PROMPT % json.dumps(
            [{"id": c["id"], "text": c["text"], "region": c["region"],
              "sent_at": c["sent_at"].strftime("%Y-%m-%d %H:%M")} for c in cands],
            ensure_ascii=False)}]}],
        "generationConfig": {
            "temperature": 0,
            "responseMimeType": "application/json",
            "responseSchema": {"type": "ARRAY", "items": {
                "type": "OBJECT",
                "properties": {"id": {"type": "STRING"}, "military": {"type": "BOOLEAN"},
                               "urgent": {"type": "BOOLEAN"}, "type": {"type": "STRING"},
                               "summary": {"type": "STRING"}},
                "required": ["id", "military", "urgent", "type", "summary"]}},
        },
    }
    for attempt in range(3):
        try:
            r = requests.post(url, json=body, timeout=60,
                              headers={"x-goog-api-key": key})  # 키는 URL이 아닌 헤더로
            if r.status_code == 200:
                txt = r.json()["candidates"][0]["content"]["parts"][0]["text"]
                out = json.loads(txt)
                return {str(o["id"]): o for o in out if isinstance(o, dict) and "id" in o}
            print("Gemini 응답 오류: HTTP %s" % r.status_code, file=sys.stderr)
            if r.status_code not in (429, 500, 503):
                return None
        except Exception as e:  # 키가 담긴 정보는 출력하지 않는다
            print("Gemini 호출 실패: %s" % type(e).__name__, file=sys.stderr)
        time.sleep(5 * (attempt + 1))
    return None


# ---------------------------------------------------------------- 상태/웹훅
def load_state():
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        st = {}
    st.setdefault("seen", {})
    return st


def save_state(st, now):
    cut = now - timedelta(days=PRUNE_DAYS)
    st["seen"] = {k: v for k, v in st["seen"].items()
                  if datetime.fromisoformat(v) >= cut}
    today = now.strftime("%Y-%m-%d")
    st["last_run_date"] = today  # 하루 한 번만 바뀜 (60일 비활동 정지 방지용)
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(st, f, ensure_ascii=False, indent=1, sort_keys=True)
        f.write("\n")


def auth_header(secret):
    tmpl = os.environ.get("WEBHOOK_AUTH_HEADER", "").strip() or "Authorization: Bearer <secret>"
    has_ph = "<secret>" in tmpl or "{secret}" in tmpl
    tmpl = tmpl.replace("<secret>", secret).replace("{secret}", secret)
    if ":" in tmpl:
        name, value = tmpl.split(":", 1)
    else:  # 이름만 적었으면 값은 비밀번호 그대로
        name, value = tmpl, secret
    if not has_ph and ":" in tmpl:
        value = value  # 사용자가 값을 직접 적은 경우 그대로 사용
    return name.strip(), value.strip()


def post_webhook(payload):
    url = os.environ.get("WEBHOOK_URL", "").strip()
    secret = os.environ.get("WEBHOOK_SECRET", "").strip()
    if not url:
        raise RuntimeError("WEBHOOK_URL 이 설정되지 않음")
    headers = {"Content-Type": "application/json"}
    if secret:
        n, v = auth_header(secret)
        headers[n] = v
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    last = None
    for i, wait in enumerate([0, 2, 5, 10]):  # 즉시 + 최대 3회 재시도
        if wait:
            time.sleep(wait)
        try:
            r = requests.post(url, data=body, headers=headers, timeout=30)
            if r.status_code < 300:
                return
            last = "HTTP %s" % r.status_code
            if r.status_code < 500 and r.status_code != 429:
                break  # 4xx(429 제외)는 재시도해도 같음
        except requests.RequestException as e:
            last = type(e).__name__
        print("웹훅 전송 실패(%s), 재시도 %d" % (last, i + 1))
    raise RuntimeError("웹훅 실패: %s" % last)


# ---------------------------------------------------------------- 메인
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--minutes", type=int, default=90, help="최근 몇 분의 문자를 볼지")
    ap.add_argument("--dry-run", action="store_true", help="웹훅/상태 저장 없이 결과만 출력")
    ap.add_argument("--no-gemini", action="store_true", help="Gemini 호출 안 함")
    ap.add_argument("--ignore-seen", action="store_true", help="이미 본 문자도 다시 처리(테스트용)")
    ap.add_argument("--test", action="store_true",
                    help="테스트: 이미 본 문자 포함, 요약 앞에 [테스트], urgent=false, 최대 3건, 상태 저장 안 함")
    ap.add_argument("--verbose", action="store_true", help="후보 아닌 문자도 목록 출력")
    args = ap.parse_args()

    if args.test:
        args.ignore_seen = True
    now = datetime.now(KST)
    state = load_state()
    try:
        texts = fetch_recent(args.minutes)
    except FetchError as e:
        # 사이트가 잠깐 안 될 때는 실행을 실패로 만들지 않는다.
        # 다음 실행이 더 넓은 범위(--minutes)를 다시 보므로 놓친 문자를 챙긴다.
        print("::warning::%s (다음 실행에서 다시 확인)" % e)
        return 0
    print("가져온 문자: %d건 (최근 %d분)" % (len(texts), args.minutes))
    if args.verbose:
        for t in texts:
            print("  - %s [%s] %s" % (t["sent_at"].strftime("%m/%d %H:%M"), t["category"], t["text"][:70]))

    fresh = [t for t in texts if args.ignore_seen or t["id"] not in state["seen"]]
    cands = [t for t in fresh if PREFILTER.search(t["text"])]
    print("새 문자 %d건 -> 키워드 후보 %d건" % (len(fresh), len(cands)))
    for c in cands:
        print("  후보: %s [%s] %s" % (c["sent_at"].strftime("%m/%d %H:%M"), c["region"], c["text"][:80]))

    items, used = [], "없음(후보 없음)"
    if cands:
        verdicts = None
        if not args.no_gemini:
            verdicts = gemini_classify(cands)
        used = "Gemini" if verdicts is not None else "키워드만(Gemini 사용 안 함/실패)"
        for c in cands:
            v = verdicts.get(c["id"]) if verdicts is not None else None
            if v is not None:
                mil, urgent = bool(v.get("military")), bool(v.get("urgent"))
                typ, summ = v.get("type") or "군사 관련", v.get("summary") or c["text"][:60]
            else:  # Gemini 실패/누락 -> 버리지 않고 키워드 판정으로 대체
                mil, urgent, typ = kw_verdict(c["text"])
                summ = c["text"][:80]
            if mil:
                items.append({"type": typ, "region": c["region"],
                              "sent_at_kst": c["sent_at"].strftime("%Y-%m-%d %H:%M:%S"),
                              "summary": summ, "urgent": urgent, "source_url": SOURCE_URL})
    print("판정 방식: %s / 군사 관련 새 문자: %d건" % (used, len(items)))

    if args.test:
        items = items[:3]
        for it in items:
            it["summary"] = "[테스트] " + it["summary"]
            it["urgent"] = False
    payload = {"items": items}
    if args.dry_run:
        print("[dry-run] 웹훅/상태 저장 생략. 보낼 내용:")
        print(json.dumps(payload, ensure_ascii=False, indent=1))
        return 0

    if items:
        post_webhook(payload)  # 실패하면 예외 -> seen 저장 안 함 -> 다음 실행에서 재시도
        print("웹훅 전송 완료")
    if args.test:
        print("[test] 상태(seen.json) 저장 생략")
        return 0
    for c in cands:  # 후보였던 문자는 (군사 아니어도) 다시 판정하지 않도록 기록
        state["seen"][c["id"]] = c["sent_at"].isoformat()
    save_state(state, now)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:
        print("오류: %s" % e, file=sys.stderr)
        sys.exit(1)
