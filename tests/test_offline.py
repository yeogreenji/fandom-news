"""네트워크·API 없이 파이프라인 흐름 점검 (가짜 응답 사용)."""
import shutil, tempfile, json
from datetime import timedelta
from pathlib import Path
import monitor.common as C

tmp = Path(tempfile.mkdtemp())
C.DAYS_DIR = tmp / "days"; C.DATA_DIR = tmp; C.STATE_FILE = tmp / "state.json"
import monitor.run_daily as R
R.DAYS_DIR = C.DAYS_DIR; R.STATE_FILE = C.STATE_FILE
import monitor.sources as S, monitor.llm as L

now = C.now_kst()
def fake_search(q, since, limit):
    base = [
        {"title": "카카오엔터, 멜론·베리즈 계정 연동…K팝 팬 활동 한곳서", "description": "카카오엔터테인먼트는 29일 멜론과 베리즈의 계정 연동을 시작한다.", "url": "https://www.ajunews.com/a1", "naver_url": "https://n.news.naver.com/a1", "pub_date": now.isoformat(), "lang": "ko"},
        {"title": "카카오엔터 멜론·베리즈 계정 연동 시작", "description": "카카오엔터테인먼트는 29일 멜론과 베리즈의 계정 연동을 시작한다고 밝혔다.", "url": "https://www.newsis.com/a2", "naver_url": None, "pub_date": now.isoformat(), "lang": "ko"},
        {"title": "[포토] 위버스 콘서트 현장", "description": "위버스", "url": "https://x.com/p", "naver_url": None, "pub_date": now.isoformat(), "lang": "ko"},
        {"title": "에픽하이, 데뷔 후 첫 KSPO돔 입성", "description": "그룹 에픽하이가 내년 1월 단독 콘서트로...", "url": "https://www.topstarnews.net/e1", "naver_url": None, "pub_date": now.isoformat(), "lang": "ko"},
        {"title": "[K팝과 AI 혁명 ③] 제작비 1000분의 1 수준", "description": "AI 음악 제작...", "url": "https://isplus.com/s3", "naver_url": None, "pub_date": now.isoformat(), "lang": "ko"},
    ]
    return [dict(b) for b in base]
S.naver_search = fake_search
S.rss_fetch = lambda url, since: []
def fake_triage(items):
    return {it["id"]: {"id": it["id"], "decision": "maybe", "section": "fandom_music", "importance": 3, "reason": "테스트"} for it in items}
def fake_review_one(item):
    own = "에픽하이" in item["title"]
    return {"keep": True, "reason": "ok", "section": "own" if own else ("ent_content" if "AI" in item["title"] else "fandom_music"),
            "subsection": "own" if own else ("virtual_ai" if "AI" in item["title"] else "fan_platform"), "importance": 4, "kind": "news",
            "press": item.get("press") or "테스트", "summary": "요약 문장. **비스테이지 문장.**"}
L.triage = fake_triage
L.review_batch = lambda items, mx, force=False: {i["id"]: {**fake_review_one(i), "id": i["id"]} for i in items}
L.dedupe = lambda today, recent: [{'id': r['id'], 'same_as': 'x'} for r in today if '에픽하이' in r['title'] and recent]
R.fetch_article = lambda it: it.update(body="본문"*200, body_ok=True, press=it.get("press","")) or it
R.main(["--hours", "24"])
day = json.load(open(next(C.DAYS_DIR.glob("*.json"))))
print(json.dumps(day["stats"], ensure_ascii=False))
for r in day["items"]: print(r["section"], r["subsection"], r["press"], r["title"], r["tags"], r["series"])
assert len(day["items"]) == 3, len(day["items"])   # 포토 제거, 중복 1건 묶임
# 재실행: seen 처리로 신규 0
R.main(["--hours", "24"])
day2 = json.load(open(next(C.DAYS_DIR.glob("*.json"))))
assert len(day2["items"]) == 3
# 매체명: 본지와 다른 하위 주소는 따로 표기, 등록 안 된 하위 주소는 네이버 표기 우선 + 점검 기록
import monitor.press as P
assert P.resolve_press("https://sports.donga.com/a") == "스포츠동아"
assert P.resolve_press("https://www.donga.com/a", "스포츠동아") == "동아일보"
assert P.resolve_press("https://enter.etoday.co.kr/a") == "비즈엔터"
assert P.resolve_press("https://news.mk.co.kr/a") == "매일경제"
P.UNVERIFIED.clear()
assert P.resolve_press("https://xyz.mk.co.kr/a", "매경이코노미") == "매경이코노미"
assert P.resolve_press("https://abc.mk.co.kr/a") == "매일경제"
assert set(P.UNVERIFIED) == {"xyz.mk.co.kr", "abc.mk.co.kr"}, P.UNVERIFIED
assert P.resolve_press("https://unknown-site.kr/a", None, "어느신문") == "어느신문"
# 시리즈 기획: 한 편이 남으면 다른 편도 1차 제외를 취소하고, 2차에서 빠진 편은 다시 요약을 받아 싣는다
ser = [{"id": "s1", "title": "먼작귀부터 산리오까지[유통가 IP 전쟁①]", "url": "https://www.newsis.com/view/1", "triage": {"decision": "exclude", "importance": 2}},
       {"id": "s2", "title": "빵부터 테마파크까지[유통가 IP 전쟁②]", "url": "https://www.newsis.com/view/2", "triage": {"decision": "include", "importance": 4}},
       {"id": "s3", "title": "다른 매체 기사[유통가 IP 전쟁③]", "url": "https://other.example.com/3", "triage": {"decision": "exclude", "importance": 2}},
       {"id": "s4", "title": "[격변 2026] 연도는 시리즈 번호가 아님", "url": "https://www.newsis.com/view/4", "triage": {"decision": "exclude", "importance": 2}}]
assert R.protect_series(ser) == 1 and ser[0]["triage"]["decision"] == "maybe" and ser[2]["triage"]["decision"] == "exclude"
ser[0]["review"] = {"keep": False}; ser[1]["review"] = {"keep": True}; ser[0]["pub_date"] = ser[1]["pub_date"] = "2026-12-20T09:00:00+09:00"
_rb = L.review_batch
L.review_batch = lambda items, mx, force=False, note="", task="review": {it["id"]: {"id": it["id"], "keep": False, "summary": "요약 **핵심** 문장."} for it in items}
assert R.rescue_series(ser[:2], {"max_body_chars": 1000}) == 0 and not ser[0]["review"]["keep"]   # 무관한 편은 넣지 않는다
L.review_batch = lambda items, mx, force=False, note="", task="review": {it["id"]: {"id": it["id"], "keep": True, "summary": "요약 **핵심** 문장."} for it in items}
assert R.rescue_series(ser[:2], {"max_body_chars": 1000}) == 1 and ser[0]["review"]["keep"] and ser[0]["review"]["must_include"]
L.review_batch = _rb
# 플로가 유통처·차트 목록으로만 나오는 기사는 자사가 아니다
_l = lambda t, b: {"title": t, "body": b, "description": ""}
assert R._flo_listed_only(_l("경기시나위오케스트라 '축제' 디지털 음원 공개", "해당 음원은 멜론, 지니, 벅스, 플로, 바이브 등의 국내 플랫폼을 통해 서비스된다."))
assert R._flo_listed_only(_l("베스티 역주행", "21일 오전 9시 기준 멜론 톱100과 지니·벅스 실시간 차트, 플로 차트에서 모두 2위를 기록했다."))
assert not R._flo_listed_only(_l("플로, 챗GPT 플러그인 출시", "멜론, 지니, 플로 가운데 처음이다."))
assert not R._flo_listed_only(_l("지니 연말결산", "네이버, 드림어스컴퍼니(FLO), 카카오엔터테인먼트(멜론), 케이티지니뮤직, NHN벅스가 협약했다."))
assert not R._flo_listed_only(_l("음원 앱 이용자 조사", "플로는 이용자가 줄었다. 멜론, 지니, 플로, 벅스 순이다."))
assert not R._own_mention(_l("롯데월드 드림스테이지", "음원은 멜론, 지니, 플로, 벅스 등 주요 음원 플랫폼을 통해 발매됐다."))
_o = [dict(_l("경기시나위 음원 공개", "멜론, 지니, 벅스, 플로, 바이브에서 서비스된다."), id="o1", review={"keep": True, "section": "own", "summary": "음원은 멜론, 지니, 벅스, 플로, 바이브에서 서비스된다."}),
      dict(_l("음원 플랫폼 5곳 연말결산 비교", "멜론, 지니, 플로, 벅스, 바이브가 연말결산을 냈다."), id="o2", review={"keep": True, "section": "own", "importance": 5, "summary": "멜론, 지니, 플로, 벅스가 냈다."})]
R.promote_own(_o)
assert _o[0]["review"]["keep"] is False and _o[1]["review"]["section"] == "fandom_music", _o
print("OK")
shutil.rmtree(tmp)
