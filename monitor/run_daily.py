"""매일 실행: 수집 → 규칙 필터 → 중복 묶기 → AI 1차 선별 → 본문 수집 → AI 2차 판정·요약 → 저장."""
from __future__ import annotations

import argparse
import collections
import math
import re
import time
import logging
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta

from . import llm, sources, workdays
from .common import (DAYS_DIR, KST, SECTION_ORDER, STATE_FILE, date_label, load_yaml, now_kst,
                     read_json, settings, update_index, url_id, write_json)
from .fetch import fetch_article
from . import press as press_mod
from .press import press_from_domain, resolve_press
from .textutil import (_bigrams, _norm_title, _sim, cluster, detect_series, domain, query_terms,
                       rule_excluded, snippet_has, snippet_has_all, topic_links, topic_tokens)

log = logging.getLogger("monitor")


# ── 1. 수집 ─────────────────────────────────────
def collect(since: datetime, until: datetime, cfg: dict, qcfg: dict) -> tuple[list[dict], dict]:
    by_url: dict[str, dict] = {}
    stats = {"raw": 0, "rule_dropped": 0, "snippet_dropped": 0}

    def add(it: dict, q: str, hint: str):
        u = it["url"]
        if not u or it["pub_date"] > until.isoformat():  # 기준시각 이후 기사는 다음 회차로
            return
        cur = by_url.get(u)
        if cur is None:
            it["queries"], it["section_hints"] = [q], [hint]
            by_url[u] = it
        else:
            if q not in cur["queries"]:
                cur["queries"].append(q)
            if hint not in cur["section_hints"]:
                cur["section_hints"].append(hint)

    for g in qcfg["groups"]:
        for qd in g["queries"]:
            q = qd["q"]
            try:
                found = sources.naver_search(q, since, qd.get("limit") or g.get("limit") or cfg["per_query_limit"])
            except Exception as e:
                log.error("검색 실패 %s: %s", q, e)
                continue
            stats["raw"] += len(found)
            for it in found:
                if rule_excluded(it["title"]):
                    stats["rule_dropped"] += 1
                    continue
                if g.get("snippet_check", True):
                    ok = snippet_has(it, qd["must_any"]) if qd.get("must_any") else snippet_has_all(it, query_terms(q))
                    if not ok:
                        stats["snippet_dropped"] += 1
                        continue
                add(it, q, g["section_hint"])
            log.info("  %-14s %4d건", q, len(found))

    for feed in qcfg.get("rss", []):
        found = sources.rss_fetch(feed["url"], since)
        stats["raw"] += len(found)
        for it in found:
            it["press"] = feed["name"]
            add(it, feed["name"], feed["section_hint"])
        log.info("  RSS %-10s %4d건", feed["name"], len(found))

    return list(by_url.values()), stats


# ── 2. 이전 날짜와 중복 제거 ─────────────────────
def recent_items(days: int = 3) -> list[dict]:
    """최근 며칠(오늘 이미 저장된 분 포함) 게재 기사."""
    out = []
    for p in _day_files()[-days:]:
        data = read_json(p, {})
        out += data.get("items", [])
        for e in data.get("excluded", []):   # 수동으로 뺀 기사도 다시 실리지 않게 포함
            if e.get("stage") == "수동":
                out.append({"id": e.get("id") or e.get("url", ""), "title": e.get("title", ""), "url": e.get("url"),
                            "press": e.get("press"), "pub_date": e.get("pub_date"), "section": e.get("section"),
                            "summary": "", "tags": []})
    return out


def _day_files(before: str | None = None) -> list:
    """날짜 형식(YYYY-MM-DD) 결과 파일만, 오래된 순. before를 주면 그 날짜보다 앞선 파일만."""
    fs = sorted(p for p in DAYS_DIR.glob("*.json") if re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.stem))
    return [p for p in fs if before is None or p.stem < before]


def prefer_major_own(records: list[dict], drop_ids: dict[str, str]) -> dict[str, str]:
    """같은 사안의 자사 기사가 여러 매체에 있으면 주요 매체(PRESS_PRIORITY) 기사를 남긴다.
    AI 중복 점검이 작은 매체를 남기고 주요 매체를 뺀 경우 둘을 맞바꾼다."""
    from .press import PRESS_PRIORITY
    rank = lambda r: PRESS_PRIORITY.index(r["press"]) if r.get("press") in PRESS_PRIORITY else 99
    norm = lambda t: re.sub(r"[^0-9A-Za-z가-힣]", "", t)
    out = dict(drop_ids)
    own = [r for r in records if r.get("section") == "own"]
    for k in [r for r in own if r["id"] not in drop_ids]:
        t = norm(k["title"])
        same = [r for r in own if r["id"] in drop_ids and len(norm(drop_ids[r["id"]])) >= 8
                and (t.startswith(norm(drop_ids[r["id"]])) or norm(drop_ids[r["id"]]).startswith(t))]
        best = min(same, key=rank, default=None)
        if best and rank(best) < rank(k):
            del out[best["id"]]
            for r in same:
                if r is not best:
                    out[r["id"]] = best["title"]
            out[k["id"]] = best["title"]
    return out


def drop_same_day(records: list[dict], need: int = 11) -> dict[str, str]:
    """AI 중복 점검이 놓친 '같은 날 같은 보도자료' 기사를 코드로 묶어 1건만 남긴다(자사 제외).
    제목·요약에서 드문 단어를 need개 이상 공유하면 같은 사안으로 보고, 묶음 안에서
    중요도 높은 기사 → 주요 매체(PRESS_PRIORITY) 순으로 1건을 남긴다.
    반환: {빼는 기사 id: 남기는 기사 제목}"""
    from .press import PRESS_PRIORITY
    recs = [r for r in records if r.get("section") != "own"]
    if len(recs) < 2:
        return {}
    txt = lambda r: r["title"] + " " + (r.get("summary") or "")[:400]
    toks = [topic_tokens(txt(x)) for x in recs]
    df = collections.Counter(w for t in toks for w in t)
    lim = max(3, int(len(toks) * 0.03))
    parent = list(range(len(recs)))

    def find(i):
        while parent[i] != i:
            parent[i] = parent[parent[i]]
            i = parent[i]
        return i
    for i in range(len(recs)):
        for j in range(i + 1, len(recs)):
            if len({w for w in toks[i] & toks[j] if df[w] <= lim}) >= need:
                parent[find(i)] = find(j)
    groups = collections.defaultdict(list)
    for i in range(len(recs)):
        groups[find(i)].append(recs[i])
    rank = lambda r: (-r.get("importance", 3),
                      PRESS_PRIORITY.index(r["press"]) if r.get("press") in PRESS_PRIORITY else 99, r["pub_date"])
    out = {}
    for g in groups.values():
        if len(g) > 1:
            g.sort(key=rank)
            for r in g[1:]:
                out[r["id"]] = g[0]["title"]
    return out


def drop_repeats(records: list[dict], day: str, days: int = 4) -> dict[str, str]:
    """AI 중복 점검이 놓친 '최근 게재분과 같은 사안'을 코드로 한 번 더 거른다.
    같은 보도자료가 수집 기준 시각(09:30) 전후로 나뉘어 이틀 연속 실리는 경우를 막기 위한 안전장치.
    제목·요약에서 드물게 나오는 단어를 많이 공유하면(자사 8개, 그 외 13개 이상) 같은 사안으로 본다.
    반환: {빼는 기사 id: 겹치는 기존 기사 제목}"""
    recent = [x for p in _day_files(before=day)[-days:] for x in read_json(p, {}).get("items", [])]
    if not recent or not records:
        return {}
    txt = lambda r: r["title"] + " " + (r.get("summary") or "")[:400]
    toks = [topic_tokens(txt(x)) for x in records + recent]
    # 드문 단어 판정은 '최근 게재분 + 지금 보는 기사 1건'만으로 한다. 오늘 후보까지 세면 같은 보도자료가
    # 여러 매체로 한꺼번에 들어올 때 그 단어들이 '흔한 단어'가 되어 하나도 걸러지지 않는다(12.29 T1 멤버십 4건)
    base = collections.Counter(w for t in toks[len(records):] for w in t)
    df_all = collections.Counter(w for t in toks for w in t)   # 자사 외 기사는 기존 방식(새 분석 기사까지 빼지 않도록)
    lim = max(3, int(len(toks) * 0.03))
    urls = {x["url"]: x["title"] for x in recent}
    out = {}
    for i, r in enumerate(records):
        own = r.get("section") == "own"
        df_self = base + collections.Counter(toks[i])
        df = df_self if own else df_all
        if r["url"] in urls:
            out[r["id"]] = urls[r["url"]]
            continue
        need = 8 if r.get("section") == "own" else 13
        for j, p in enumerate(recent):
            # 자사 외 기사도 하루 이틀 사이에 다시 들어온 보도자료는 자사와 같은 방식으로 센다
            # (12.30 엠넷플러스 5000만·음실련 조사 재탕). 며칠 지난 새 분석 기사는 기존 방식 유지
            near = not own and abs((datetime.fromisoformat(r["pub_date"][:10])
                                    - datetime.fromisoformat(p["pub_date"][:10])).days) <= 1
            if len({w for w in toks[i] & toks[len(records) + j] if (df_self if near else df)[w] <= lim}) >= need:
                # 자사는 같은 형식의 보도자료(예: 플로 응원권 이벤트)가 아티스트만 바꿔 반복되므로
                # 제목의 고유명사(아티스트·고객사·행사명)가 하나도 안 겹치면 다른 사안으로 본다
                if r.get("section") == "own" and p.get("section") == "own":
                    shared = {w for w in topic_tokens(r["title"]) & topic_tokens(p["title"])
                              if w not in _OWN_GENERIC and not w.isdigit()}
                    if not shared:
                        continue
                out[r["id"]] = p["title"]
                break
        else:
            # 자사: 최근 자사 기사 제목의 고유명사(아티스트·고객사·행사명)가 이번 기사 제목에도 나오면 같은 사안으로 본다
            # 예) 10/23 “신원호, 오늘(23일) 비스테이지 공식 팬 커뮤니티 오픈” → 10/24 “가수 겸 배우 신원호, …비스테이지 커뮤니티 오픈”
            if r.get("section") == "own":
                for j, p in enumerate(recent):
                    if p.get("section") != "own":
                        continue
                    names = {w for w in topic_tokens(p["title"]) if len(w) >= 2 and not w.isdigit()
                             and w not in _OWN_GENERIC and df[w] <= 3}
                    # 같은 이름이 새 기사 '제목'에도 있어야 재게재로 본다. 제목 주체가 다른 쪽 보도자료
                    # (예: 아뮤즈 측 “신원호 비스테이지 오픈” 다음 날 비마이프렌즈 측 “비마이프렌즈∙아뮤즈 첫 협업”)는 싣는다
                    # 제목이 3단어 이상(고유한 단어 포함) 겹치거나, 기존 제목에 작은따옴표로 묶인 사업·행사명(6자 이상)이
                    # 새 기사에 그대로 나와도 같은 보도자료로 본다(12.28 ‘음악 비즈니스 360’ → 12.29 재탕)
                    common = topic_tokens(p["title"]) & topic_tokens(r["title"])
                    uniq = {w for w in common if w not in _OWN_GENERIC and not w.isdigit()}
                    quoted = [q for q in re.findall(r"[‘']([^‘’']{6,30})[’']", p["title"])
                              if topic_tokens(q) - {"응원하기", "플로", "비스테이지"}]
                    if names & topic_tokens(r["title"]) or (len(common) >= 3 and uniq) or any(q in txt(r) for q in quoted):
                        out[r["id"]] = p["title"]
                        break
    return out


# 자사 고유명사 비교에서 빼는 일반어(자사 이름·서비스명·흔한 단어)
_OWN_GENERIC = {"비스테이지", "플로", "flo", "비마이프렌즈", "드림어스", "드림어스컴퍼니", "stage", "서우석", "이기영",
                "플로집", "팬덤", "플랫폼", "글로벌", "공식", "커뮤니티", "오픈", "응원하기", "가수", "배우", "연결",
                "팬클럽", "비즈니스", "재생", "콘텐츠", "아티스트", "음원", "음악", "멤버십", "협업", "출시",
                "이벤트", "응원", "응원권", "진행", "단독", "콘서트", "공연", "월드투어", "투어", "추가", "개최", "실시",
                "럭키드로우", "응모", "혜택", "팬들", "팬미팅", "무료", "선착순", "한정", "기념"}


def cross_day_suspects(records: list[dict], day: str, days: int = 7) -> list[dict]:
    """오늘 후보 중 최근 게재분과 같은 사안으로 의심되는 쌍(코드 판정) → AI가 새 사실 여부로 최종 판단.
    기준(지난 게재분으로 시험해 맞춘 값): 드문 단어 9개 이상 공유, 또는 제목의 드문 단어 2개 이상 + 본문 6개 이상,
    또는 제목 드문 단어 2개 이상 + 전체 겹치는 단어 25개 이상(숏폼 드라마 지표처럼 흔한 단어로 쓴 같은 기사)."""
    recent = [x for p in _day_files(before=day)[-days:] for x in read_json(p, {}).get("items", [])]
    if not recent or not records:
        return []
    txt = lambda r: r["title"] + " " + (r.get("summary") or "")[:400]
    toks = [topic_tokens(txt(x)) for x in records + recent]
    ttl = [topic_tokens(x["title"]) for x in records + recent]
    df = collections.Counter(w for t in toks for w in t)
    lim = max(3, int(len(toks) * 0.03))
    out = []
    for i, r in enumerate(records):
        for j, p in enumerate(recent):
            k = len(records) + j
            both = toks[i] & toks[k]
            sh = len({w for w in both if df[w] <= lim})
            tt = len({w for w in ttl[i] & ttl[k] if df[w] <= lim})
            if sh >= 9 or (tt >= 2 and sh >= 6) or (tt >= 2 and len(both) >= 25):
                out.append({"id": r["id"], "기존 제목": p["title"], "기존 요약": (p.get("summary") or "")[:300]})
                break
    return out


def recent_signatures(days: int = 4) -> list[set]:
    return [_bigrams(_norm_title(it["title"])) for it in recent_items(days)]


def drop_seen(items: list[dict], seen: dict) -> list[dict]:
    sigs = recent_signatures()
    out = []
    for it in items:
        if it["url"] in seen:
            continue
        s = _bigrams(_norm_title(it["title"]))
        if any(_sim(s, x) >= 0.45 for x in sigs):
            continue
        out.append(it)
    return out


# ── 3. AI 판정 ──────────────────────────────────
def _fallback_triage(it: dict, reason: str) -> dict:
    return {"decision": "maybe", "section": it["section_hints"][0], "importance": 2, "reason": reason}


SEC_RANK = {"own": 0, "fandom_music": 1, "ent_content": 2, "ai_tech": 3}


def prerank(items: list[dict], cfg: dict) -> tuple[list[dict], list[dict]]:
    """AI 호출 수를 줄이려고 1차 선별 전에 후보를 추림.
    섹션 우선순위(자사>팬덤·음악>엔터>AI) → 제목에 검색어 포함 → 동일 보도 많은 순, 섹션별 상한 적용."""
    def sec(it):
        return min(it["section_hints"], key=lambda h: SEC_RANK.get(h, 9))

    def title_hit(it):
        t = it["title"].replace(" ", "").lower()
        return any(all(w.lower() in t for w in q.split()) for q in it.get("queries", []))

    caps = cfg.get("triage_caps", {})
    keep, drop = [], []
    for s_name in sorted(SEC_RANK, key=SEC_RANK.get):
        group = [it for it in items if sec(it) == s_name]
        group.sort(key=lambda it: (0 if title_hit(it) else 1, -it.get("cluster_size", 1), it["pub_date"]))
        n = caps.get(s_name, 0) or len(group)
        keep += group[:n]
        drop += group[n:]
    # 핵심 경쟁·유통 플랫폼 키워드 기사는 상한에 밀려도 되살린다(제목에 키워드가 있는 기사부터)
    pri = [it for it in drop if priority_hit(it, cfg)]
    pri.sort(key=lambda it: (0 if priority_hit(it, cfg, title_only=True) else 1, it["pub_date"]))
    pri = pri[:cfg.get("priority_max", 80)]
    ids = {it["id"] for it in pri}
    if pri:
        log.info("핵심 키워드 기사 %d건을 1차 선별에 추가", len(pri))
    return keep + pri, [it for it in drop if it["id"] not in ids]


def priority_hit(it: dict, cfg: dict, title_only: bool = False) -> bool:
    """제목(또는 제목+요약문)에 핵심 경쟁·유통 플랫폼 키워드(settings의 priority_terms)가 있는지."""
    text = it.get("title", "") + ("" if title_only else " " + (it.get("description") or ""))
    text = text.replace(" ", "").lower()
    for skip in cfg.get("watch_skip_terms") or []:   # 이름만 같은 다른 회사(위버스브레인 등)는 우선 키워드로 보지 않음
        text = text.replace(skip.replace(" ", "").lower(), "")
    return any(t.replace(" ", "").lower() in text for t in cfg.get("priority_terms", []))


def run_triage(items: list[dict], cfg: dict) -> None:
    """묶음 단위로 순차 호출(무료 등급 분당 제한 대응). 한도 소진 시 나머지는 AI 없이 보류 처리.
    응답이 잘려 해석에 실패하면 묶음을 반으로 나눠 한 번 더 시도."""
    bs = cfg["triage_batch_size"]
    quota_out = False

    def ask(batch, depth=0):
        nonlocal quota_out
        if quota_out or not batch:
            return {}
        try:
            return llm.triage(batch)
        except llm.QuotaExceeded as e:
            log.error("AI 한도 소진(1차): %s", e)
            quota_out = True
            return {}
        except Exception as e:
            log.error("1차 선별 실패(%d건): %s", len(batch), e)
            if depth == 0 and len(batch) > 10:
                half = len(batch) // 2
                return {**ask(batch[:half], 1), **ask(batch[half:], 1)}
            return {}

    for i in range(0, len(items), bs):
        batch = items[i:i + bs]
        res = ask(batch)
        for it in batch:
            r = res.get(it["id"])
            if r:
                r["ai"] = True
                it["triage"] = r
            else:
                it["triage"] = _fallback_triage(it, "AI 한도" if quota_out else "AI 응답 없음")
            it["triage"].setdefault("importance", 2)


_STOCK_TITLE_RE = re.compile(r"특징주|관련주|테마주|엔터주|음악주|게임주|상한가|하한가|목표주가|목표가|주가\S*\s*(급등|급락|강세|약세)")


def _topic_prio(cands: list[dict]) -> None:
    """같은 사안을 여러 매체(4곳 이상)가 다룬 '큰 이슈'는 검토 우선순위를 1 올리고(최대 4),
    같은 사안의 두 번째 기사부터는 'mate'로 표시해 검토 순서를 뒤로 미룬다(대표 1건이 먼저 검토되도록)."""
    texts = [it["title"] + " " + (it.get("description") or "")[:80] for it in cands]
    heat = topic_links(texts, k=2, max_df_ratio=0.15)     # 보도량 집계용(느슨하게)
    same = topic_links(texts, k=3, max_df_ratio=0.15)     # 같은 사안 판정용(엄격하게)
    for i, it in enumerate(cands):
        t = it["triage"]
        n = 1 + len(heat[i]) + sum(cands[j].get("cluster_size", 1) - 1 for j in heat[i]) + it.get("cluster_size", 1) - 1
        t["topic_size"] = n
        imp = t.get("importance", 2)
        t["prio"] = max(imp, min(4, imp + 1)) if n >= 4 else imp
    return same


def pick_for_review(items: list[dict], cap: int, reserve: dict | None = None,
                    cfg: dict | None = None) -> tuple[list[dict], list[dict]]:
    # AI가 실제로 판단한 '포함/보류'만 본문 검토로. AI 판단을 못 받은 기사는 자사만 예외적으로 포함
    # 단순 주가 기사(제목에 특징주·강세 등)는 본문 검토 전에 뺀다
    cands = [it for it in items if it["triage"]["decision"] != "exclude"
             and (it["triage"].get("ai") or "own" in it["section_hints"])
             and (not _STOCK_TITLE_RE.search(it.get("title", "")) or (cfg and priority_hit(it, cfg, title_only=True)))]
    same = _topic_prio(cands) if cands else []

    def key(it):
        t = it["triage"]
        own = 0 if ("own" in it["section_hints"] or t["section"] == "own") else (1 if cfg and priority_hit(it, cfg) else 2)
        return (own, -t.get("prio", t.get("importance", 2)), 0 if t["decision"] == "include" else 1,
                -t.get("topic_size", 1))

    order = sorted(range(len(cands)), key=lambda i: key(cands[i]))
    # 같은 사안의 대표(먼저 오는 기사) 1건만 앞에 두고 나머지는 맨 뒤로
    rep_idx: list[int] = []
    reps, mates = [], []
    for i in order:
        hit = [r for r in rep_idx if same and r in same[i]]
        if hit and "own" not in cands[i]["section_hints"]:
            cands[i]["triage"]["mate"] = True
            cands[i]["triage"]["rep_id"] = cands[hit[0]]["id"]
            mates.append(cands[i])
        else:
            reps.append(cands[i])
            rep_idx.append(i)
    cands = reps + mates
    head, rest = cands[:cap], cands[cap:]
    # 섹션별 최소 검토 건수 보장(예: AI 섹션이 다른 섹션에 밀려 통째로 빠지지 않게)
    for sec, n in (reserve or {}).items():
        have = sum(1 for it in head if it["triage"].get("section") == sec)
        add = [it for it in rest if it["triage"].get("section") == sec and not it["triage"].get("mate")][:max(0, n - have)]
        if not add:
            continue
        protected = set(reserve)
        for it in add:
            # 뒤에서부터, 자사가 아니고 보장 대상 섹션도 아닌 기사와 맞바꿈
            for j in range(len(head) - 1, -1, -1):
                h = head[j]
                if h["triage"].get("section") not in protected and "own" not in h["section_hints"]:
                    rest.append(head.pop(j))
                    break
            head.append(it)
            rest.remove(it)
    rest_reps = sorted([it for it in rest if not it["triage"].get("mate")], key=key)
    rest = rest_reps + [it for it in rest if it["triage"].get("mate")]
    return head, rest


def _chunks(xs: list, n: int):
    for i in range(0, len(xs), n):
        yield xs[i:i + n]


def run_review(items: list[dict], cfg: dict) -> bool:
    """본문 판정·요약. 오류로 판정을 못 받은 기사는 작은 묶음으로 한 번 더 시도한다.
    반환값: AI 한도·시간 예산 소진 여부"""
    todo = [it for it in items if not it.get("body_fetched")]
    with ThreadPoolExecutor(max_workers=8) as ex:
        list(ex.map(fetch_article, todo))
    for it in todo:
        it["body_fetched"] = True
    # 본문이 너무 짧아 요약할 내용이 없는 기사는 AI에 보내지 않고 제외(자사 기사는 예외)
    min_body = cfg.get("min_body_chars", 0)
    if min_body:
        # 자사·우선 키워드(위버스·디어유·AI 음악 등) 기사는 본문을 못 읽었어도 요약문으로 판정을 받는다
        for it in items:
            if len(it.get("body") or "") < min_body and (_is_own(it) or priority_hit(it, cfg)):
                desc = (it.get("description") or "").strip()
                if len(desc) > len(it.get("body") or ""):
                    it["body"] = desc
        thin = [it for it in items if not _is_own(it) and not priority_hit(it, cfg)
                and len(it.get("body") or "") < min_body]
        for it in thin:
            it["review"] = {"keep": False, "reason": f"본문 내용 부족({len(it.get('body') or '')}자)", "thin": True}
        if thin:
            log.info("본문 부족 %d건 제외(기준 %d자)", len(thin), min_body)
        items = [it for it in items if not (it.get("review") or {}).get("thin")]
    state = {"quota_out": False}

    def ask(batch):
        if state["quota_out"]:
            return {}
        try:
            return llm.review_batch(batch, cfg["max_body_chars"])
        except llm.QuotaExceeded as e:
            log.error("AI 한도 소진(2차): %s", e)
            state["quota_out"] = True
        except Exception as e:
            log.error("2차 판정 실패(%d건): %s", len(batch), e)
        return {}

    failed = []
    # 판정 호출을 여러 개 동시에 보낸다(호출 1건이 40~50초씩 걸려 순서대로 하면 시간 예산 안에 다 못 봄)
    batches = list(_chunks(items, cfg["review_batch_size"]))
    with ThreadPoolExecutor(max_workers=max(1, cfg.get("review_workers", 3))) as ex:
        results = list(ex.map(ask, batches))
    for batch, res in zip(batches, results):
        for it in batch:
            it["review"] = res.get(it["id"])
            if it["review"] is None:
                failed.append(it)
    # 서버 과부하(503) 등으로 빠진 기사 재시도: 잠깐 쉬고 3건씩
    if failed and not state["quota_out"]:
        log.info("2차 판정 실패 %d건 재시도", len(failed))
        time.sleep(20)
        still = []
        for batch in _chunks(failed, 3):
            res = ask(batch)
            for it in batch:
                it["review"] = res.get(it["id"])
                if it["review"] is None:
                    still.append(it)
        failed = still
    # 그래도 남으면 1분 쉬고 1건씩 마지막 시도(구글 서버 과부하가 길게 이어지는 날 대비)
    if failed and not state["quota_out"]:
        log.info("2차 판정 실패 %d건 1건씩 마지막 재시도", len(failed))
        time.sleep(60)
        still = []
        for it in failed:
            it["review"] = ask([it]).get(it["id"])
            if it["review"] is None:
                still.append(it)
        failed = still
    for it in failed:
        it["review"] = no_ai_review(it)
    return state["quota_out"]


# ── 요약 사실 검증: 기사 본문에 근거가 없는 문장은 지운다 ──
# 회사 관계(자회사 등)·평가·전망 표현은 본문에 같은 말이 있을 때만 허용
_RISK_TERMS = ["자회사", "모회사", "계열사", "손자회사", "관계사", "산하", "지분", "인수", "합병",
               "전망", "기대된다", "평가할", "평가된다", "시사점", "풀이된다", "분석된다", "관측된다",
               "주목받", "본격적", "한층", "청신호", "발판", "입지를", "의미가 크", "의미 있는"]
_SENT_RE = re.compile(r".+?[.!?](?:\*\*)?(?=\s+|$)", re.S)


def _gram2(text: str) -> set:
    t = re.sub(r"[^0-9A-Za-z가-힣]", "", text)
    return {t[i:i + 2] for i in range(len(t) - 1)}


def _norm_num(text: str) -> str:
    return re.sub(r"(?<=\d),(?=\d)", "", text)


def check_sentence(sent: str, ref: str, ref_grams: set, cfg: dict) -> str:
    """문제 없으면 "", 있으면 사유."""
    plain = sent.replace("**", "").strip()
    for term in _RISK_TERMS:
        if term in plain and term not in ref:
            return f"본문에 없는 표현 '{term}'"
    for num in re.findall(r"\d+(?:\.\d+)?", _norm_num(plain)):
        if len(num) >= 2 and num not in ref:
            return f"본문에 없는 숫자 {num}"
    g = _gram2(plain)
    if len(g) >= 12:
        cov = len(g & ref_grams) / len(g)
        if cov < cfg.get("ground_min_coverage", 0.55):
            return f"본문과 겹치는 표현이 적음({cov:.0%})"
    return ""


def verify_summaries(items: list[dict], cfg: dict) -> tuple[int, dict]:
    """게재 후보 요약을 문장 단위로 본문과 대조해 근거 없는 문장을 지운다. (영문 기사는 맥락 문장이 있어 건너뜀)"""
    removed, issues = 0, {}
    for it in items:
        r = it.get("review") or {}
        if not r.get("keep") or not r.get("summary") or it.get("lang", "ko") != "ko":
            continue
        ref = _norm_num(" ".join([it.get("title", ""), it.get("description", ""), it.get("body", "")]))
        if len(ref) < 100:
            continue
        grams = _gram2(ref)
        text = r["summary"].strip()
        ms = list(_SENT_RE.finditer(text))
        sents = [m.group().strip() for m in ms if m.group().strip()]
        tail = text[ms[-1].end():].strip() if ms else text
        if tail:
            sents.append(tail)
        keep, bad = [], []
        for sent in sents:
            why = check_sentence(sent, ref, grams, cfg)
            (bad if why else keep).append((sent, why))
        if not bad:
            continue
        if not keep:  # 전부 걸리면 판단 보류(본문 추출 실패 가능성) — 그대로 둠
            continue
        r["summary"] = " ".join(x.strip() for x, _ in keep)
        issues[it["id"]] = [f"{why}: {x.strip()[:60]}" for x, why in bad]
        removed += len(bad)
        log.info("근거 없는 문장 %d개 삭제 [%s] %s", len(bad), it.get("title", "")[:30], "; ".join(w for _, w in bad))
    return removed, issues


# 자사 이름이 요약·제목에 나오면 어느 키워드로 수집됐든 자사 섹션으로 옮긴다(주가 기사의 종목 나열은 제외)
_STOCK_RE = re.compile(r"관련주|특징주|엔터주|테마주|주가|매수세|목표주가|상한가|하한가|급등|급락")
_OWN_TERMS = ["비마이프렌즈", "서우석", "비스테이지", "b.stage", "bemyfriends", "드림어스", "플로집", "Dreamus"]
# 드림어스가 투자한 기획사·아티스트. 기준: 기사에 드림어스·플로·플로집이 직접 나오지 않으면 자사가 아니다
# → 이 이름만으로는 자사로 옮기지 않고, 자사로 분류돼 있으면 엔터·콘텐츠로 돌려보낸다
_OWN_RELATED_TERMS = ["타이탄콘텐츠", "타이탄뮤직", "앳하트", "AtHeart", "알앤디컴퍼니"]


def promote_own(items: list[dict]) -> int:
    moved = 0
    for it in items:
        r = it.get("review") or {}
        # 자사로 분류됐는데 제목·요약·본문 어디에도 자사 이름이 없으면 오분류(예: ‘드림에이지’를 드림어스로 착각)
        if r.get("keep") and r.get("section") == "own":
            if _flo_listed_only(it):   # 플로가 유통처·차트 목록으로만 나옴 → 자사 아님
                if _MUSIC_PLATFORM_TITLE_RE.search(it.get("title", "")):
                    r["section"], r["subsection"] = "fandom_music", "music_platform"
                    r["importance"] = min(r.get("importance", 3), 3)
                else:
                    r["keep"] = False
                    r["reason"] = "플로가 음원 유통처·차트 목록으로만 언급(자사 단순 언급)"
                log.info("플로 목록 언급뿐 → 자사에서 제외: %s", it.get("title", "")[:40])
                continue
            whole = it.get("title", "") + " " + (r.get("summary") or "") + " " + (it.get("body") or "")[:6000]
            if not _OWN_MENTION_RE.search(whole) and any(t.lower() in whole.lower() for t in _OWN_RELATED_TERMS):
                r["section"], r["subsection"] = "ent_content", "ent_biz"
                log.info("투자처만 언급(자사 이름 없음) → 엔터·콘텐츠로 이동: %s", it.get("title", "")[:40])
                continue
            if not _OWN_MENTION_RE.search(whole):
                r["keep"] = False
                r["reason"] = "자사 이름이 기사에 없음(자사 오분류)"
                log.info("자사 오분류 제외: %s", it.get("title", "")[:40])
                continue
        if not r.get("keep") or r.get("section") == "own":
            continue
        text = (it.get("title", "") + " " + (r.get("summary") or "")).lower()
        terms = _OWN_TERMS
        if any(t.lower() in text for t in terms) and not _STOCK_RE.search(text):
            r["section"], r["subsection"] = "own", "own"
            r["importance"] = max(r.get("importance", 3), 4)
            if "own" not in it.get("section_hints", []):
                it.setdefault("section_hints", []).append("own")
            moved += 1
            log.info("자사 섹션으로 이동: %s", it.get("title", "")[:40])
    return moved


# 1차·2차에서 자사 언급 기사가 '단순 언급'으로 빠지지 않게 하는 판별(플로는 조사까지 허용해 플로리다·플로어 등은 제외)
_OWN_MENTION_RE = re.compile(
    r"비마이프렌즈|서우석|비스테이지|b\.stage|bemyfriends|드림어스|플로집|dreamus|\bFLO\b"
    r"|(?<![가-힣A-Za-z])플로(?=$|[^가-힣]|[가는은의를을에와과도로만까])", re.I)


# 음원 차트·순위·브랜드평판 기사(본문에 플로가 집계 플랫폼으로만 나오는 경우) 판별
_RANK_TITLE_RE = re.compile(r"\d+\s*위|차트|순위|뮤직100|가수브랜드|브랜드평판|계단\s*(상승|하락)|\d+주차")


# '플로'가 다른 음원 플랫폼 이름과 나란히 나열되기만 하는 기사(유통처 목록·차트 성적) 판별
# 기준: 이런 기사는 단순 언급이라 자사 섹션에 넣지 않는다(2026-11-18·12-02·12-21·12-22 담당자 지적).
_OWN_STRONG_RE = re.compile(r"비마이프렌즈|서우석|비스테이지|b\.stage|bemyfriends|드림어스|플로집|dreamus", re.I)
_FLO_RE = re.compile(r"\bFLO\b|(?<![가-힣A-Za-z])플로(?=$|[^가-힣]|[가는은의를을에와과도로만까])", re.I)
_PLATFORM_NAMES_RE = re.compile(r"멜론|지니|벅스|바이브|스포티파이|애플\s?뮤직|유튜브\s?뮤직|아이튠즈|샤잠")
_MUSIC_PLATFORM_TITLE_RE = re.compile(r"음원\s?플랫폼|음악\s?플랫폼|음원\s?서비스|음악\s?서비스|스트리밍|음원\s?시장|구독료|요금")


def _flo_listed_only(it: dict) -> bool:
    """자사 이름이 '플로'뿐이고(제목엔 없음), 나올 때마다 다른 음원 플랫폼 2곳 이상과 나란히 나열되면 True."""
    title = it.get("title", "")
    text = title + " " + (it.get("description") or "") + " " + (it.get("body") or "")[:6000]
    if _OWN_STRONG_RE.search(text) or _FLO_RE.search(title):
        return False
    hits = list(_FLO_RE.finditer(text))
    if not hits:
        return False
    def listed(m):   # 같은 문장 안에서 바로 앞뒤(14자 이내)에 다른 플랫폼 이름이 있고, 주변에 2곳 이상 나열
        before, after = text[max(0, m.start() - 14): m.start()], text[m.end(): m.end() + 14]
        near = (_PLATFORM_NAMES_RE.search(re.split(r"[.!?]", before)[-1])
                or _PLATFORM_NAMES_RE.search(re.split(r"[.!?]", after)[0]))
        return bool(near) and len(set(_PLATFORM_NAMES_RE.findall(text[max(0, m.start() - 45): m.end() + 45]))) >= 2
    return all(listed(m) for m in hits)


def _own_mention(it: dict) -> bool:
    text = it.get("title", "") + " " + (it.get("description") or "") + " " + (it.get("body") or "")[:4000]
    return (bool(_OWN_MENTION_RE.search(text)) and not _STOCK_TITLE_RE.search(it.get("title", ""))
            and not _flo_listed_only(it))


def protect_own(items: list[dict]) -> int:
    """1차에서 자사 언급 기사가 exclude되면 maybe·자사로 되돌린다(기준: 자사는 단순 언급도 포함)."""
    n = 0
    for it in items:
        t = it.get("triage") or {}
        if t.get("decision") == "exclude" and _own_mention(it):
            t.update(decision="maybe", section="own", importance=max(t.get("importance", 2), 4),
                     reason="자사 언급(단순 언급도 포함 기준)")
            if "own" not in it.setdefault("section_hints", []):
                it["section_hints"].append("own")
            n += 1
            log.info("자사 언급 1차 제외 취소: %s", it.get("title", "")[:40])
    return n


def rescue_own(items: list[dict], cfg: dict) -> int:
    """2차에서 자사 언급 기사가 빠졌으면 '자사 언급' 안내를 붙여 한 번 더 판정(이벤트 공지·주가 기사는 그대로 제외)."""
    cands = [it for it in items if (r := it.get("review")) is not None and not r.get("keep") and _own_mention(it)
             and not (_RANK_TITLE_RE.search(it.get("title", "")) and not _OWN_MENTION_RE.search(it.get("title", "")))]
    if not cands:
        return 0
    note = ("이 기사들에는 자사(비마이프렌즈·비스테이지·드림어스컴퍼니·플로)가 나온다. 기준상 자사는 단순 언급이라도 "
            "주가·증권 기사나 경품·응모·할인 이벤트 공지가 아니면 포함한다. 단, 신곡·앨범·싱글 발매 기사에서 플로가 음원 유통처 목록으로만 나오거나, 타사 오너·투자자의 지배구조·승계·자금 조달 의혹 기사에서 자사 거래가 배경으로만 나오면 keep=false를 유지한다. 해당하면 keep=true, section=own으로 두고 "
            "기사 내용을 요약하되 자사가 나오는 문장을 넣고 가장 중요한 문장 1개만 **굵게** 표시한다. '○일 밝혔다' 같은 발표 시점 문장은 넣지 않는다. 이벤트 공지·주가 기사면 keep=false를 유지한다.")
    n = 0
    for batch in _chunks(cands, 4):
        try:
            res = llm.review_batch(batch, cfg["max_body_chars"], note=note)
        except Exception as e:
            log.error("자사 언급 재판정 실패(%d건): %s", len(batch), e)
            continue
        for it in batch:
            r = res.get(it["id"])
            if r and r.get("keep"):
                it["review"] = r
                n += 1
                log.info("자사 언급 기사 재판정 후 포함: %s", it.get("title", "")[:40])
    return n


# ── 시리즈 기획: 한 편을 실으면 같은 시리즈의 다른 편도 함께 싣는다(2026-12-21 담당자 요청) ──
def _series_key(it: dict) -> tuple | None:
    s = detect_series(it.get("title", ""))
    return (domain(it.get("url", "")), s["name"]) if s else None


def _published_series(days: int = 7) -> set:
    return {k for r in recent_items(days) if (k := _series_key(r))}


def protect_series(items: list[dict]) -> int:
    """1차에서 빠진 기사라도, 같은 시리즈의 다른 편이 후보에 남아 있거나 최근에 실렸으면 검토 대상으로 되돌린다."""
    alive = {k for it in items if (it.get("triage") or {}).get("decision") in ("include", "maybe") and (k := _series_key(it))}
    alive |= _published_series()
    n = 0
    for it in items:
        t = it.get("triage") or {}
        if t.get("decision") == "exclude" and _series_key(it) in alive:
            t.update(decision="maybe", importance=max(t.get("importance", 2), 3), reason="시리즈 기획(같은 시리즈 다른 편과 함께 검토)")
            n += 1
            log.info("시리즈 다른 편 1차 제외 취소: %s", it.get("title", "")[:40])
    return n


def rescue_series(items: list[dict], cfg: dict) -> int:
    """2차에서 빠진 기사가, 싣기로 한(또는 최근 7일에 실은) 시리즈의 다른 편이면 한 번 더 판정한다.
    담당자 기준(2026-12-22): 시리즈는 모아 싣되, 두 회사 사업과 완전히 무관한 편은 넣지 않는다."""
    kept = {k for it in items if (it.get("review") or {}).get("keep") and (k := _series_key(it))} | _published_series()
    cands = [it for it in items if (r := it.get("review")) is not None and not r.get("keep") and _series_key(it) in kept]
    if not cands:
        return 0
    note = ("이 기사들은 이미 싣기로 한 시리즈 기획의 다른 편이다. 시리즈는 가능한 한 모든 편을 함께 싣는다. "
            "팬덤·음악·엔터·콘텐츠 IP·관련 플랫폼과 조금이라도 닿아 있으면 keep=true로 두고 같은 시리즈의 다른 편과 섹션을 맞춘다. "
            "다만 그 주제들과 완전히 무관한 편(예: 여행·금융·일반 쇼핑 앱 이야기)이면 keep=false를 유지한다. "
            "본문에 있는 사실만으로 요약하고 가장 중요한 문장 1개만 **굵게** 표시한다.")
    n = 0
    for batch in _chunks(cands, 4):
        try:
            res = llm.review_batch(batch, cfg["max_body_chars"], note=note)
        except Exception as e:
            log.error("시리즈 다른 편 재판정 실패(%d건): %s", len(batch), e)
            continue
        for it in batch:
            r = res.get(it["id"])
            if r and r.get("keep") and (r.get("summary") or "").strip():
                r["must_include"] = True   # 상한·내용 부족 제외에 걸리지 않게
                it["review"] = r
                n += 1
                log.info("시리즈 다른 편 포함: %s", it.get("title", "")[:40])
    return n


def rescue_watch(items: list[dict], cfg: dict) -> int:
    """빠뜨리지 말라고 정한 키워드(설정 watch_terms: 위버스·디어유 등) 기사가 2차에서 빠졌으면 한 번 더 판정.
    같은 사안 중복·단순 시세 기사·이름만 같은 다른 회사(위버스브레인 등)는 그대로 제외한다."""
    terms = cfg.get("watch_terms") or []
    skip = cfg.get("watch_skip_terms") or []
    if not terms:
        return 0
    def hit(it):
        t = it.get("title", "")
        return any(w in t for w in terms) and not any(s in t for s in skip)
    cands = [it for it in items if (r := it.get("review")) is not None and not r.get("keep") and hit(it)
             and not any(k in r.get("reason", "") for k in ("같은 사안", "중복", "시세", "부족"))]
    if not cands:
        return 0
    note = ("이 기사들에는 빠뜨리지 말라고 정한 업계 키워드(위버스·디어유·케이타운포유·슈퍼팬 등)가 제목에 나온다. "
            "기준상 이 키워드 기사는 이벤트·럭키드로우·팝업·입점(DM·커뮤니티 오픈) 안내·증권 리포트라도 포함한다. "
            "해당 플랫폼·회사가 기사에 실제로 등장하면 keep=true로 두고, 그 플랫폼·회사 관련 내용을 중심으로 요약한다. "
            "이름만 같은 다른 회사이거나 단순 주가 시세 기사면 keep=false를 유지한다.")
    n = 0
    for batch in _chunks(cands, 4):
        try:
            res = llm.review_batch(batch, cfg["max_body_chars"], note=note)
        except Exception as e:
            log.error("필수 키워드 재판정 실패(%d건): %s", len(batch), e)
            continue
        for it in batch:
            r = res.get(it["id"])
            if r and r.get("keep"):
                it["review"] = r
                n += 1
                log.info("필수 키워드 기사 재판정 후 포함: %s", it.get("title", "")[:40])
    return n


def _is_own(it: dict) -> bool:
    t = it.get("triage") or {}
    return "own" in it.get("section_hints", []) or t.get("section") == "own"


def _len_range(kind: str, cfg: dict) -> tuple[int, int]:
    lens = cfg.get("summary_len", {"news": [440, 500], "long": [550, 650]})
    return tuple(lens["long"] if kind in ("trend", "column", "interview") else lens["news"])


def fix_summary_length(items: list[dict], cfg: dict, issues: dict | None = None) -> dict:
    """요약이 목표 분량을 벗어나면 한 번 다시 쓰게 함(판정은 그대로, 요약만 교체).
    issues: 사실 검증에서 지운 문장 사유(다시 쓸 때 같은 실수를 하지 않도록 알려줌)."""
    issues = issues or {}
    tol = cfg.get("summary_len_tolerance", 20)
    def off(it):
        r = it["review"]
        lo, hi = _len_range(r.get("kind", "news"), cfg)
        n = len((r.get("summary") or "").strip())
        summ = r.get("summary") or ""
        letters = re.findall(r"[A-Za-z가-힣]", summ)
        not_korean = bool(letters) and sum(1 for c in letters if "가" <= c <= "힣") / len(letters) < 0.5
        return n < lo - tol or n > hi + tol or not_korean or bool(re.search(r"습니다|니다\.|어요\.|에요\.", summ))
    targets = [it for it in items
               if (r := it.get("review")) and r.get("keep") and not r.get("no_ai")
               and r.get("kind") != "disclosure" and off(it)]
    fixed, tried, dropped = 0, set(), 0
    for batch in _chunks(targets, 3):
        guide = "; ".join(
            f"id {it['id']}: 지금 {len(it['review'].get('summary') or '')}자 → 목표 {_len_range(it['review'].get('kind','news'), cfg)[0]}~{_len_range(it['review'].get('kind','news'), cfg)[1]}자"
            + (f" (본문 근거가 없어 지운 문장: {' / '.join(issues[it['id']])} — 이런 내용은 다시 쓰지 말 것)" if it["id"] in issues else "")
            for it in batch)
        try:
            res = llm.review_batch(batch, cfg["max_body_chars"], task="rewrite",
                                   note="앞서 쓴 요약의 분량이나 문체(~했다 평서문), 언어(영문 기사도 요약은 반드시 한국어)가 기준을 벗어났다. keep·섹션·중요도 판단은 그대로 두고 summary만 "
                                        "목표 글자 수에 맞춰 다시 쓴다. 본문에 있는 사실만 쓰고, 분량을 채우려고 평가·전망·의미 부여 "
                                        "문장을 덧붙이지 않는다. 회사 간 관계(자회사·계열사·투자 등)는 본문에 그 표현이 있을 때만 쓴다. "
                                        "본문 사실이 모자라면 목표보다 짧아도 된다. " + guide)
        except llm.QuotaExceeded:
            break
        except Exception as e:
            log.error("요약 분량 보정 실패(%d건): %s", len(batch), e)
            continue
        for it in batch:
            tried.add(it["id"])
            new = ((res.get(it["id"]) or {}).get("summary") or "").strip()
            if not new:
                continue
            lo, hi = _len_range(it["review"].get("kind", "news"), cfg)
            mid = (lo + hi) / 2
            old = (it["review"].get("summary") or "").strip()
            if abs(len(new) - mid) < abs(len(old) - mid):
                it["review"]["summary"] = new
                fixed += 1
    if targets:
        log.info("분량 벗어난 요약 %d건 중 %d건 보정", len(targets), fixed)
    return {"fixed": fixed, "targets": len(targets), "tried": tried}


def drop_thin_summaries(items: list[dict], cfg: dict, tried: set) -> int:
    """보정을 시도했는데도 요약이 이 글자 수보다 짧으면 '요약할 내용 부족'으로 제외(자사·꼭 실을 기사 예외).
    기사에 없는 말로 분량을 채우지 않기 때문에, 내용이 조금 적은 기사는 짧은 요약으로 그대로 싣는다."""
    floor, dropped = cfg.get("summary_drop_below", 250), 0
    for it in items:
        r = it.get("review") or {}
        if not r.get("keep") or _is_own(it) or r.get("must_include"):
            continue
        if it["id"] not in tried and priority_hit(it, cfg, title_only=True):
            continue
        n = len((r.get("summary") or "").strip())
        if n < floor:
            r["keep"] = False
            r["reason"] = f"요약할 내용 부족(요약 {n}자)"
            dropped += 1
    return dropped


_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.S)
_END_RE = re.compile(r"다\.(?=[\s”’]|$)")


_HTML_BOLD_RE = re.compile(r"</?\s*(?:strong|b)\s*>", re.I)
_HTML_TAG_RE = re.compile(r"</?[A-Za-z][^<>]{0,40}>")


def strip_html_tags(summary: str) -> str:
    """AI가 요약에 섞어 쓴 HTML 태그(<strong> 등)를 없앤다. 굵게 태그는 **로 바꿔 한 번만 남긴다."""
    s = _HTML_BOLD_RE.sub("**", summary or "")
    s = _HTML_TAG_RE.sub("", s)
    s = re.sub(r"\*{4}(.+?)\*{4}", r"**\1**", s, flags=re.S)
    return s.replace("****", "")


def ensure_one_bold(summary: str) -> str:
    """요약에 가장 중요한 문장 1개만 **굵게** 되도록 정리한다. 여러 개면 첫 번째만 남기고, 없으면 핵심 문장을 골라 굵게 한다."""
    summary = strip_html_tags(summary)
    spans = list(_BOLD_RE.finditer(summary))
    if len(spans) == 1:
        return summary
    if len(spans) > 1:
        first = spans[0]
        return summary[:first.end()] + _BOLD_RE.sub(lambda m: m.group(1), summary[first.end():])
    # 굵게가 없으면: 숫자·핵심 사실어가 든 문장을 고르고, 없으면 첫 문장
    sents, pos = [], 0
    for m in _END_RE.finditer(summary):
        sents.append((pos, m.end()))
        pos = m.end()
    if pos < len(summary.rstrip()):
        sents.append((pos, len(summary.rstrip())))
    if not sents:
        return summary
    words = ("출시", "인수", "투자", "제휴", "실적", "개편", "도입", "발표", "공개", "계약", "확대")

    def score(se):
        t = summary[se[0]:se[1]]
        return (2 if re.search(r"\d", t) else 0) + sum(1 for w in words if w in t)

    a, b = max(sents[:6], key=lambda se: (score(se), -se[0]))
    seg = summary[a:b]
    core = seg.strip()
    start = a + seg.index(core)
    return summary[:start] + "**" + core + "**" + summary[start + len(core):]


def to_curly_quotes(s: str) -> str:
    """직선 따옴표(' ")를 둥근따옴표(‘ ’ “ ”)로 바꾼다. 영단어 속 아포스트로피는 ’."""
    out, dq, sq = [], False, False
    for i, c in enumerate(s):
        if c == '"':
            out.append("”" if dq else "“")
            dq = not dq
        elif c == "'":
            prev = s[i - 1] if i > 0 else " "
            nxt = s[i + 1] if i + 1 < len(s) else " "
            if prev.isascii() and prev.isalnum() and nxt.isascii() and nxt.isalnum():
                out.append("’")
            else:
                out.append("’" if sq else "‘")
                sq = not sq
        else:
            out.append(c)
    return "".join(out)


def trim_long_summaries(items: list[dict], cfg: dict) -> int:
    """다시 써도 목표보다 길면 뒤 문장부터 잘라 상한에 맞춤(요약은 중요한 내용이 앞에 오므로)."""
    tol, trimmed = cfg.get("summary_len_tolerance", 20), 0
    for it in items:
        r = it.get("review") or {}
        if not r.get("keep") or not r.get("summary") or r.get("kind") == "disclosure":
            continue
        _, hi = _len_range(r.get("kind", "news"), cfg)
        text = r["summary"].strip()
        if len(text) <= hi + tol:
            continue
        sents = [m.group().strip() for m in _SENT_RE.finditer(text)]
        if len(sents) < 5:
            continue
        while len(sents) > 4 and len(" ".join(sents)) > hi + tol:
            sents.pop()
        r["summary"] = " ".join(sents)
        trimmed += 1
    return trimmed


def no_ai_review(it: dict) -> dict | None:
    """AI 본문 판정을 못 받은 경우: 자사 기사만 네이버 요약문으로 게재(다른 기사는 품질 때문에 싣지 않음)."""
    t = it.get("triage", {})
    # 검색어로만 자사로 잡힌 기사(예: '포레드플로'가 '플로'로 검색됨)는 싣지 않는다. 기사에 자사가 실제로 나와야 함
    own = _is_own(it) and _own_mention(it)
    if not own:
        return None
    sec = "own" if own else t.get("section", it["section_hints"][0])
    return {"keep": True, "reason": "AI 미판정", "section": sec, "subsection": llm.SUBSECTIONS[sec][0],
            "importance": t.get("importance", 2), "kind": "news", "press": it.get("press", ""),
            "summary": it.get("description", ""), "no_ai": True}


# ── 존댓말 어미('~습니다') → 기사체 평서문('~다') ──
_ODD = {"입니다": "이다", "아닙니다": "아니다", "있습니다": "있다", "없습니다": "없다"}


def _ending(m: re.Match) -> str:
    w = m.group(1)
    for k, v in _ODD.items():
        if w.endswith(k):
            return w[:-len(k)] + v
    if w.endswith("습니다"):
        return w[:-3] + "다"
    # 'ㅂ니다'(됩니다·합니다·갑니다) → 받침 ㅂ을 ㄴ으로: 된다·한다·간다
    stem = w[:-2]
    last = stem[-1]
    code = ord(last) - 0xAC00
    if 0 <= code < 11172 and code % 28 == 17:
        return stem[:-1] + chr(ord(last) - 17 + 4) + "다"
    return w


def plain_style(text: str) -> str:
    return re.sub(r"([가-힣]*(?:습니다|니다))(?=[.!?]|\s|$|\*)", _ending, text or "")


# ── 4. 결과 정리 ────────────────────────────────
def to_record(it: dict) -> dict:
    r = it["review"]
    pub = datetime.fromisoformat(it["pub_date"])
    tags = []
    if r["section"] == "own" and r.get("press_release_guess"):
        tags.append("자사 보도자료 추정")
    if it.get("lang") == "en":
        tags.append("영문")
    if r.get("kind") == "interview":
        tags.append("인터뷰")
    if it.get("cluster_size", 1) >= 3:
        tags.append(f"동일 보도 {it['cluster_size']}건")
    if r.get("no_ai"):
        tags.append("AI 미판정")
    elif not it.get("body_ok"):
        tags.append("본문 미확보")
    sub = r["subsection"] if r["subsection"] in llm.SUBSECTIONS[r["section"]] else llm.SUBSECTIONS[r["section"]][0]
    return {
        "id": it["id"], "title": it["title"], "url": it["url"],
        # 언론사명: 도메인 매핑 → 네이버 표기 → AI 추정 순(AI가 IT동아를 동아일보로 쓰는 식의 오류 방지)
        "press": resolve_press(it["url"], it.get("page_press"), it.get("press") or r.get("press")),
        "pub_date": it["pub_date"], "date_label": date_label(pub),
        "section": r["section"], "subsection": sub,
        "importance": r.get("importance", 3), "kind": r.get("kind", "news"),
        "must_include": bool(r.get("must_include")),
        "summary": plain_style((r.get("summary") or "").strip()), "reason": r.get("reason", ""),
        "tags": tags, "series": detect_series(it["title"]), "lang": it.get("lang", "ko"),
        "cluster_size": it.get("cluster_size", 1),
    }


def excluded_record(it: dict, stage: str, reason: str) -> dict:
    return {"title": it["title"], "url": it["url"], "press": it.get("press", ""),
            "pub_date": it["pub_date"], "stage": stage, "reason": reason,
            "section": (it.get("triage") or {}).get("section") or it["section_hints"][0]}


def apply_caps(records: list[dict], caps: dict) -> tuple[list[dict], list[dict]]:
    keep, cut = [], []
    for sec in SECTION_ORDER:
        rs = sorted([r for r in records if r["section"] == sec], key=lambda r: -r["importance"])
        n = caps.get(sec, 0) or len(rs)
        keep += rs[:n]
        cut += rs[n:]
    return keep, cut


def sort_records(records: list[dict]) -> list[dict]:
    def key(r):
        subs = llm.SUBSECTIONS[r["section"]]
        return (SECTION_ORDER.index(r["section"]), subs.index(r["subsection"]), -r["importance"], r["pub_date"])
    return sorted(records, key=key)


# ── main ────────────────────────────────────────
def main(argv=None):
    ap = argparse.ArgumentParser()
    ap.add_argument("--hours", type=float, help="수집 범위를 직접 지정(시간, 지금 기준)")
    ap.add_argument("--force", action="store_true", help="휴일이어도 실행")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s", datefmt="%H:%M:%S")

    cfg, qcfg = settings(), load_yaml("queries.yaml")
    state = read_json(STATE_FILE, {"last_run": None, "seen": {}})
    now = now_kst()
    today = now.date()
    if not (args.hours or args.force) and not workdays.is_workday(today, cfg):
        log.info("오늘(%s)은 쉬는 날(%s) — 건너뜀. 다음 영업일에 묶어서 수집합니다.",
                 today, workdays.holiday_name(today) or "주말/지정 휴무")
        return
    if args.hours:
        since, until = now - timedelta(hours=args.hours), now
    else:
        since, until = workdays.window(now, cfg, state.get("last_window_end"))
        # 자동 실행은 하루 여러 번 예약돼 있음(GitHub 예약 누락 대비) → 오늘 분이 이미 끝났으면 건너뜀
        le = state.get("last_window_end")
        if le and datetime.fromisoformat(le) >= until:
            log.info("오늘(%s) 분은 이미 처리됨 — 건너뜀", until.strftime("%m-%d %H:%M"))
            return
    cap, review_cap = workdays.caps(since, until, cfg)
    log.info("수집 범위: %s ~ %s (%d일치) · 게재 상한 %d건",
             since.strftime("%m-%d %H:%M"), until.strftime("%m-%d %H:%M"),
             workdays.days_covered(since, until), cap)

    started = time.time()
    items, stats = collect(since, until, cfg, qcfg)
    stats["collect_sec"] = round(time.time() - started)
    # AI 처리 시간 예산: 넘으면 그때까지 결과로 마무리(GitHub 40분 제한 대비)
    budget = cfg.get("ai_time_budget_min", 25) * 60
    ai_start = time.time()
    llm.DEADLINE[0] = ai_start + budget * 0.55   # 1차 선별은 예산의 55%까지만
    stats["unique"] = len(items)
    # 수동 실행(--hours)은 '다시 모으기'라 이전 처리 기록은 무시(이미 게재된 기사와의 중복만 제외)
    items = drop_seen(items, {} if args.hours else state["seen"])
    stats["new"] = len(items)
    items = cluster(items)
    stats["clusters"] = len(items)
    for it in items:
        it["id"] = url_id(it["url"])
    log.info("수집 %d → 신규 %d → 중복 묶음 후 %d", stats["unique"], stats["new"], stats["clusters"])

    excluded: list[dict] = []
    if items:
        items, pre_dropped = prerank(items, cfg)
        stats["triage_candidates"] = len(items)
        log.info("1차 선별 대상 %d건 (사전 제외 %d건)", len(items), len(pre_dropped))
        run_triage(items, cfg)
        stats["own_protected"] = protect_own(items)
        stats["series_protected"] = protect_series(items)
        to_review, overflow = pick_for_review(items, review_cap, cfg.get("review_reserve", {}), cfg)
        for it in items:
            t = it["triage"]
            if t["decision"] == "exclude" and ("own" in it["section_hints"] or t.get("importance", 1) >= 3):
                excluded.append(excluded_record(it, "1차", t.get("reason", "")))
        log.info("1차 통과 %d건 (한도 초과 %d건)", len(to_review), len(overflow))
        llm.DEADLINE[0] = ai_start + budget           # 남은 시간은 본문 판정·요약에
        stats["triage_sec"] = round(time.time() - ai_start)
        quota_out = run_review(to_review, cfg)
        # 같은 사안 대표 기사가 본문 부족·판정 실패로 빠졌으면 같은 사안의 다른 기사 1건을 대신 검토
        if not quota_out and overflow:
            failed = {it["id"] for it in to_review
                      if (r := it.get("review")) is None or (not r.get("keep") and ("부족" in r.get("reason", "") or r.get("thin")))}
            sub, used = [], set()
            for it in overflow:
                rid = it["triage"].get("rep_id")
                if rid in failed and rid not in used:
                    sub.append(it)
                    used.add(rid)
            if sub:
                ids = {it["id"] for it in sub}
                overflow = [it for it in overflow if it["id"] not in ids]
                log.info("대표 기사 대신 같은 사안 기사 %d건 검토", len(sub))
                quota_out = run_review(sub, cfg)
                to_review += sub
        # 게재 가능 건수가 상한보다 적으면 검토 대기(한도 초과) 기사를 이어서 검토
        min_imp = cfg.get("min_importance", 3)
        for rnd in range(cfg.get("backfill_rounds", 2)):
            ok = sum(1 for it in to_review if (r := it.get("review")) and r.get("keep")
                     and r.get("importance", 0) >= min_imp)
            if quota_out or not overflow or ok >= cap:
                break
            n = min(len(overflow), max(6, math.ceil((cap - ok) * 1.5)))
            more, overflow = overflow[:n], overflow[n:]
            log.info("추가 검토 %d회차: 게재 가능 %d건 < 상한 %d건 → %d건 더 검토", rnd + 1, ok, cap, len(more))
            quota_out = run_review(more, cfg)
            to_review += more
            stats["backfill"] = stats.get("backfill", 0) + len(more)
        # 1차에서 중요도가 높게 나온 후보는 게재 건수와 관계없이 본문 검토(상한 넘어도 실을 기사 찾기)
        pmax = cfg.get("priority_review_max", 12)
        if not quota_out and overflow and pmax:
            # 핵심 경쟁·유통 플랫폼 키워드 기사는 '같은 사안 mate' 표시가 있어도 대표로 검토한다
            # (대표 기사가 목록에 없어 통째로 빠지는 일 방지). 같은 사안 묶음당 1건만.
            cand = [it for it in overflow
                    if (not it["triage"].get("mate")
                        and it["triage"].get("prio", it["triage"].get("importance", 0)) >= 4)
                    or (it["triage"].get("decision") != "exclude" and priority_hit(it, cfg, title_only=True))]
            _seen_rep: set = set()
            _uniq = []
            for it in sorted(cand, key=lambda x: (not priority_hit(x, cfg, title_only=True))):
                rid = it["triage"].get("rep_id") if it["triage"].get("mate") else None
                if rid and rid in _seen_rep:
                    continue
                if rid:
                    _seen_rep.add(rid)
                _uniq.append(it)
            cand = _uniq
            cand.sort(key=lambda it: (not priority_hit(it, cfg, title_only=True),
                                      -it["triage"].get("prio", it["triage"].get("importance", 0))))
            pri = cand[:pmax]
            if pri:
                ids = {it["id"] for it in pri}
                overflow = [it for it in overflow if it["id"] not in ids]
                log.info("중요 후보 %d건 추가 검토", len(pri))
                quota_out = run_review(pri, cfg)
                to_review += pri
                stats["priority_review"] = len(pri)
        # 고아 mate 구제: 대표 기사가 본문 검토를 받지 않았는데 '같은 사안 대표 기사로 검토'로 빠진 기사는
        # 사실상 아무도 검토하지 않은 것이므로 묶음당 1건씩 검토한다(경쟁 플랫폼·자사 우선)
        if not quota_out and overflow:
            reviewed_ids = {it["id"] for it in to_review}
            orphans = [it for it in overflow if it["triage"].get("mate")
                       and it["triage"].get("rep_id") not in reviewed_ids
                       and it["triage"].get("decision") != "exclude"]
            orphans.sort(key=lambda it: (not priority_hit(it, cfg), -it["triage"].get("prio", it["triage"].get("importance", 0))))
            picked, used_rep = [], set()
            for it in orphans:
                rid = it["triage"].get("rep_id")
                if rid in used_rep:
                    continue
                used_rep.add(rid)
                picked.append(it)
                if len(picked) >= cfg.get("orphan_review_max", 15):
                    break
            if picked:
                ids = {it["id"] for it in picked}
                overflow = [it for it in overflow if it["id"] not in ids]
                log.info("대표 기사가 검토되지 않은 같은 사안 기사 %d건을 대신 검토", len(picked))
                quota_out = run_review(picked, cfg)
                to_review += picked
                stats["orphan_review"] = len(picked)
        # 1차에서 '포함/보류, 중요도 3 이상'으로 판단했는데 한도 때문에 본문 검토를 못 받은 기사는 버리지 않고
        # 남은 시간 안에서 더 검토한다(찾기로 한 기사가 한도 때문에 빠지는 것 방지). 자사·경쟁 플랫폼 키워드 우선.
        if not quota_out and overflow:
            worth = [it for it in overflow if it["triage"].get("decision") != "exclude"
                     and it["triage"].get("importance", 0) >= cfg.get("min_importance", 3)
                     and it["triage"].get("ai")]
            worth.sort(key=lambda it: ("own" not in it["section_hints"], not priority_hit(it, cfg),
                                       -it["triage"].get("prio", it["triage"].get("importance", 0))))
            more = worth[:cfg.get("overflow_review_max", 30)]
            if more:
                ids = {it["id"] for it in more}
                overflow = [it for it in overflow if it["id"] not in ids]
                log.info("한도 초과였던 중요 후보 %d건 추가 검토", len(more))
                quota_out = run_review(more, cfg)
                to_review += more
                stats["overflow_review"] = len(more)
        excluded += [excluded_record(it, "1차", "같은 사안 대표 기사로 검토" if it["triage"].get("mate") else "검토 한도 초과")
                     for it in overflow]
        if not quota_out:
            stats["own_rescued"] = rescue_own(to_review, cfg)
            stats["watch_rescued"] = rescue_watch(to_review, cfg)
            stats["series_rescued"] = rescue_series(to_review, cfg)
        stats["own_promoted"] = promote_own(to_review)
        # 요약 사실 검증 → 분량 보정 → 다시 검증 → 내용 부족 제외
        n1, issues = verify_summaries(to_review, cfg)
        tried = set()
        if not quota_out:
            res = fix_summary_length(to_review, cfg, issues)
            stats["summary_fixed"], tried = res["fixed"], res["tried"]
        n2, _ = verify_summaries(to_review, cfg)
        stats["summary_trimmed"] = trim_long_summaries(to_review, cfg)
        for _it in to_review:  # 요약의 직선 따옴표 → 둥근따옴표
            _r = _it.get("review") or {}
            if _r.get("summary"):
                _r["summary"] = to_curly_quotes(ensure_one_bold(_r["summary"]))
        stats["unsupported_removed"] = n1 + n2
        stats["summary_thin_dropped"] = drop_thin_summaries(to_review, cfg, tried)
        stats["ai_sec"] = round(time.time() - ai_start)
    else:
        to_review = []

    records = []
    for it in to_review:
        r = it.get("review")
        if r is None:
            excluded.append(excluded_record(it, "2차", "AI 판정 못 함(한도·오류)"))
        elif r.get("keep"):
            records.append(to_record(it))
        else:
            excluded.append(excluded_record(it, "2차", r.get("reason", "")))
    # 전날·당일 게재분 및 오늘 후보끼리 같은 사안 제거 (AI 1회 호출)
    if records:
        try:
            texts = [r["title"] + " " + r["summary"][:300] for r in records]
            links = topic_links(texts, k=6, max_df_ratio=0.1)
            hints = sorted({(min(i, j), max(i, j)) for i, ls in enumerate(links) for j in ls})
            cross = cross_day_suspects(records, until.strftime("%Y-%m-%d"))
            stats["repeat_suspects"] = len(cross)
            drops = llm.dedupe(records, recent_items(7), [(records[i]["id"], records[j]["id"]) for i, j in hints],
                               cross=cross)
        except Exception as e:
            log.error("중복 점검 실패(건너뜀): %s", e)
            drops = []
        drop_ids = prefer_major_own(records, {d["id"]: d["same_as"] for d in drops})
        for r in records:
            if r["id"] in drop_ids:
                excluded.append({**{k: r[k] for k in ("title", "url", "press", "pub_date", "section")},
                                 "stage": "중복", "reason": "같은 사안: " + drop_ids[r["id"]][:60]})
        records = [r for r in records if r["id"] not in drop_ids]
        log.info("중복 점검: %d건 제외", len(drop_ids))
        # AI가 놓친 최근 게재분과의 중복을 코드로 한 번 더(같은 보도자료가 이틀에 걸쳐 실리는 것 방지)
        rep_ids = drop_repeats(records, until.strftime("%Y-%m-%d"))
        for r in records:
            if r["id"] in rep_ids:
                excluded.append({**{k: r[k] for k in ("title", "url", "press", "pub_date", "section")},
                                 "stage": "중복", "reason": "최근 게재분과 같은 사안: " + rep_ids[r["id"]][:60]})
        records = [r for r in records if r["id"] not in rep_ids]
        stats["repeat_dropped"] = len(rep_ids)
        same_ids = drop_same_day(records)
        for r in records:
            if r["id"] in same_ids:
                excluded.append({**{k: r[k] for k in ("title", "url", "press", "pub_date", "section")},
                                 "stage": "중복", "reason": "같은 날 같은 사안: " + same_ids[r["id"]][:60]})
        records = [r for r in records if r["id"] not in same_ids]
        stats["same_day_dropped"] = len(same_ids)
        log.info("같은 날 중복(코드 점검): %d건 제외", len(same_ids))
        log.info("최근 게재분 중복(코드 점검): %d건 제외", len(rep_ids))
    records, cut = apply_caps(records, cfg["section_caps"])
    excluded += [{**{k: r[k] for k in ("title", "url", "press", "pub_date", "section")},
                  "stage": "2차", "reason": "섹션 한도 초과"} for r in cut]

    # 저장 (같은 날 재실행이면 합침) + 게재 상한(묶인 일수에 따라 30~70)
    day = until.strftime("%Y-%m-%d")
    path = DAYS_DIR / f"{day}.json"
    prev = read_json(path, {"items": [], "excluded": []})
    # 사용자가 화면에서 삭제한 기사(removed)는 다시 싣지 않는다
    have = {r["url"] for r in prev["items"]} | {r["url"] for r in prev.get("removed", [])}
    new = [r for r in records if r["url"] not in have]
    # 중요도 기준 미달은 싣지 않음(상한을 억지로 채우지 않음). 꼭 실어야 할 기사는 예외
    min_imp = cfg.get("min_importance", 3)
    low = [r for r in new if r["importance"] < min_imp and not r.get("must_include")]
    excluded += [{**{k: r[k] for k in ("title", "url", "press", "pub_date", "section")},
                  "stage": "선별", "reason": f"중요도 {r['importance']} (기준 {min_imp} 미만)"} for r in low]
    low_urls = {r["url"] for r in low}
    new = [r for r in new if r["url"] not in low_urls]
    # soft_cap(기본 켬): 게재 건수 상한 없음. 기준(중요도·관련성)을 통과한 기사는 모두 싣는다
    slots = len(new) if cfg.get("soft_cap", True) else max(0, cap - len(prev["items"]))
    # 저작권 단체·실연자 단체의 AI 음악 기준·조사 기사는 고객사 요청 사항이라 상한에 밀려 빠지지 않게 한다
    # (12.29 함저협 AI 음악 등록 기준이 상한 35건에 밀려 빠진 사례)
    for r in new:
        if re.search(r"음저협|함저협|음실련|음악저작권협회|음악저작인협회|실연자|저작권료", r["title"]) and "AI" in r["title"]:
            r["must_include"] = True
    new.sort(key=lambda r: (-r["importance"], 0 if r.get("must_include") else 1,
                            0 if r["section"] == "own" else 1, r["pub_date"]))
    # 섹션별 하루 한도(AI & Tech 등)는 같은 날 앞선 실행분까지 합산해서 적용한다
    sec_used = {}
    for r in prev["items"]:
        sec_used[r["section"]] = sec_used.get(r["section"], 0) + 1
    capped_new = []
    for r in new:
        lim = cfg.get("section_caps", {}).get(r["section"], 0)
        if lim and sec_used.get(r["section"], 0) >= lim:
            excluded.append({**{k: r[k] for k in ("title", "url", "press", "pub_date", "section")},
                             "stage": "2차", "reason": "섹션 한도 초과(하루 누적)"})
            continue
        sec_used[r["section"]] = sec_used.get(r["section"], 0) + 1
        capped_new.append(r)
    new = capped_new
    take, rest = new[:slots], new[slots:]
    # 상한을 넘겨도 '꼭 실어야 할' 기사는 추가(최대 must_include_overflow건)
    already_over = sum(1 for r in prev["items"] if "상한 초과 게재" in r.get("tags", []))
    room = max(0, cfg.get("must_include_overflow", 5) - already_over)
    extra = [r for r in rest if r.get("must_include") or r["importance"] >= 5][:room]
    for r in extra:
        r["tags"].append("상한 초과 게재")
    extra_urls = {r["url"] for r in extra}
    excluded += [{**{k: r[k] for k in ("title", "url", "press", "pub_date", "section")},
                  "stage": "선별", "reason": f"게재 상한 {cap}건 (중요도 {r['importance']})"}
                 for r in rest if r["url"] not in extra_urls]
    merged = prev["items"] + take + extra
    write_json(path, {
        "date": day,
        "generated_at": now.isoformat(timespec="minutes"),
        "window": {"from": since.isoformat(timespec="minutes"), "to": until.isoformat(timespec="minutes")},
        "cap": cap,
        "stats": {**stats, "kept": len(merged)},
        "press_unverified": dict(sorted(press_mod.UNVERIFIED.items())),   # 등록 안 된 하위 주소 → 쓴 매체명(점검용)
        "ai": {k: v for k, v in llm.STATS.items()},
        "items": sort_records(merged),
        "excluded": (prev.get("excluded", []) + excluded)[-400:],
        "removed": prev.get("removed", []),
    })

    # 상태 갱신
    seen = state["seen"]
    stamp = now.strftime("%Y-%m-%d")
    for it in items:
        seen[it["url"]] = stamp
        for u in it.get("cluster_urls", []):
            seen[u] = stamp
    cutoff = (now - timedelta(days=cfg["seen_retention_days"])).strftime("%Y-%m-%d")
    state["seen"] = {u: d for u, d in seen.items() if d >= cutoff}
    state["last_run"] = now.isoformat(timespec="seconds")
    if not args.hours:
        state["last_window_end"] = until.isoformat(timespec="minutes")
    write_json(STATE_FILE, state)
    update_index()
    log.info("완료: 오늘 게재 누적 %d건, 제외 기록 %d건 → %s", len(merged), len(excluded), path.name)


if __name__ == "__main__":
    main()
