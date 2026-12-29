"""12.29 사례: 전날 실은 자사 보도자료가 여러 매체로 한꺼번에 다시 들어와도 모두 걸러지는지 확인."""
import sys, pathlib
sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))
from monitor.common import DAYS_DIR, read_json
from monitor.run_daily import drop_repeats

prev = [x for x in read_json(DAYS_DIR / "2026-12-28.json", {})["items"] if x["section"] == "own"]
again = [dict(x, id=f"{x['id']}-{i}", url=f"{x['url']}#{i}") for x in prev for i in range(5)]
fresh = [x for x in read_json(DAYS_DIR / "2026-12-29.json", {})["items"] if x["section"] == "own"]
out = drop_repeats(again + fresh, "2026-12-29")
missed = [r["title"] for r in again if r["id"] not in out]
assert not missed, missed
assert not [r for r in fresh if r["id"] in out]

from monitor.run_daily import prefer_major_own
R = lambda i, p, t: {"id": i, "press": p, "title": t, "section": "own"}
recs = [R("a", "비욘드포스트", "비마이프렌즈 비스테이지, 185개 개설"), R("b", "아시아경제", "비스테이지, 올해 가입 127만건"),
        R("c", "뉴스컬처", "비스테이지 어워즈 특별상"), R("d", "이데일리", "드림어스컴퍼니, 신규 투자")]
o = prefer_major_own(recs, {"b": recs[0]["title"], "c": recs[0]["title"]})
assert set(o) == {"a", "c"}, o
print("OK")
