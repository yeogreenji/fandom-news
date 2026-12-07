"""AI 판정·요약. 기본은 Gemini API 무료 등급, 설정에서 Claude(유료)로 바꿀 수 있음.

호출 수를 최소화하려고 모두 '묶음' 단위로 보낸다.
- 1차 선별: 기사 수십 건을 한 번에 (제목·요약문)
- 2차 판정·요약: 본문 여러 건을 한 번에
- 중복 점검: 하루 1번
"""
from __future__ import annotations

import json
import logging
import os
import re
import threading
import time

import requests

from .common import load_text, settings

log = logging.getLogger(__name__)

SECTION_ENUM = ["own", "fandom_music", "ent_content", "ai_tech"]

# 섹션 안 정렬 순서 (위클리 배치 순서 기준)
SUBSECTIONS = {
    "own": ["own"],
    "fandom_music": ["fan_platform", "music_platform", "global_music", "music_ai_rights"],
    "ent_content": ["fandom_commerce", "ent_biz", "ent_market", "live_ticket",
                    "virtual_ai", "video_platform"],
    "ai_tech": ["ai_tech"],
}
SUB_DESC = """subsection 값 (헷갈리면 아래 '넣지 않는다'를 먼저 본다):
- own: 자사
- fan_platform: 팬덤 플랫폼·팬 커뮤니티·팬 멤버십 서비스 자체(위버스·버블·베리즈·비스테이지·엠넷플러스 등, 구단·e스포츠의 팬 앱·멤버십), 팬덤 경제 분석.
  공연·축제·팬 행사, 굿즈·팝업·커머스, AI 아티스트·AI 아바타, 음원 플랫폼의 팬 기능은 넣지 않는다.
- music_platform: 국내 음원 플랫폼(멜론·지니·플로·바이브·벅스 등)의 서비스·실적·전략, 국내 음원 유통 시장. 음원 플랫폼이 만든 팬덤 기능(예: 지니 팬트리)도 여기.
- global_music: 해외 음악 플랫폼(스포티파이·애플뮤직·유튜브뮤직 등)과 해외 음악 산업, 영문 매체 기사
- music_ai_rights: 스트리밍 사기·AI 음원 도용처럼 음원 서비스 운영 이슈만.
  AI 음악 제도(AI 음원 표기·삭제·차트 기준, 수노·유디오 등 AI 음악 기업 소송·라이선스, AI 음악 입법·정책)와 음악 저작권 기사는 넣지 않는다(ent_market).
- fandom_commerce: 굿즈·MD·팝업·캐릭터 IP·팬덤 커머스·라이브커머스·카페24 등 커머스 SaaS
- ent_biz: 엔터사·유통사 실적·사업 전략·투자·신사업·지배구조
- ent_market: 엔터·콘텐츠 산업 분석, 정책·상표·제도, 음악 저작권 단체(음저협·함저협)·저작권료 징수·분배·저작권 등록 제도, AI 음악 제도 전부(국내외 입법·정부 정책, 저작권 단체의 AI 기준, 플랫폼의 AI 음원 표기·삭제·차트 기준, AI 음악 기업 소송·라이선스)
- live_ticket: 공연·콘서트·페스티벌·팬 이벤트·극장 공연 상영 등 오프라인 행사, 티켓·암표
- virtual_ai: 버추얼·AI 아이돌·AI 아티스트, AI 아바타 기반 팬 서비스, AI 합성·패러디를 활용한 K팝 홍보
- video_platform: 유튜브·OTT·숏폼·FAST
- ai_tech: AI & Tech"""

ALL_SUBS = [s for v in SUBSECTIONS.values() for s in v]


class QuotaExceeded(RuntimeError):
    """무료 한도 소진 — 남은 기사는 AI 없이 처리."""


class ServerBusy(RuntimeError):
    """모델 서버 과부하(5xx)가 계속됨 — 다른 모델로 넘겨서 시도."""


# 실행 진단용 집계(결과 파일에 저장)
STATS = {"calls": 0, "ok": 0, "parse_fail": 0, "rate_wait": 0, "quota_day": 0, "errors": []}


# ── 공급자 공통 호출 ─────────────────────────────
_lock = threading.Lock()
_last_call = [0.0]


def _pace(interval: float) -> None:
    """분당 호출 제한을 넘지 않도록 호출 간격 유지."""
    with _lock:
        wait = _last_call[0] + interval - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()


def _criteria() -> str:
    return ("당신은 PR 에이전시의 뉴스 모니터링 담당자입니다. 아래 기준을 엄격히 따릅니다.\n\n"
            + load_text("criteria.md"))


EXHAUSTED: set = set()   # 오늘 하루 한도가 바닥난 모델


def call_json(task: str, guide: str, user: str, schema: dict, max_tokens: int) -> dict:
    cfg = settings()
    provider = cfg.get("ai_provider", "gemini")
    if provider != "gemini":
        _pace(cfg.get("call_interval_sec", 5))
        models = cfg["models"][provider]
        return _claude(models.get(task, models["review"]), _criteria(), guide, user, schema, max_tokens)
    # 지정 모델 → 한도가 바닥나면 다른 무료 모델로 넘어가며 시도
    gm = cfg["models"]["gemini"]
    order = [gm.get(task, gm["review"])] + cfg.get("gemini_fallback_models",
                                                      ["gemini-flash-lite-latest", "gemini-flash-latest"])
    tried, busy = [], False
    for model in order:
        if model in EXHAUSTED or model in tried:
            continue
        tried.append(model)
        _pace(cfg.get("call_interval_sec", 5))
        try:
            return _gemini(model, _criteria() + "\n\n" + guide, user, schema, max_tokens)
        except QuotaExceeded as e:
            if "시간 예산" in str(e):
                raise
            log.warning("모델 %s 오늘 한도 소진 → 다른 모델로 전환", model)
            EXHAUSTED.add(model)
            STATS.setdefault("exhausted", []).append(model)
        except ServerBusy:
            log.warning("모델 %s 서버 과부하 지속 → 다른 모델로 시도", model)
            busy = True
    if busy:
        raise RuntimeError("모든 모델 서버 과부하(5xx) — 이 묶음은 나중에 다시 시도")
    raise QuotaExceeded("모든 무료 모델 한도 소진")


def _to_gemini_schema(s: dict) -> dict:
    """JSON Schema → Gemini responseSchema(OpenAPI 부분집합)."""
    out = {}
    for k, v in s.items():
        if k == "type":
            out["type"] = v.upper()
        elif k == "properties":
            out["properties"] = {pk: _to_gemini_schema(pv) for pk, pv in v.items()}
        elif k == "items":
            out["items"] = _to_gemini_schema(v)
        elif k in ("enum", "required", "description"):
            out[k] = v
    return out


DEADLINE = [None]          # run_daily가 시작할 때 설정 — 이 시각이 지나면 AI 호출 중단
_THINKING = {"mode": "low"}  # 'low' → 거부되면 'off'(설정 안 보냄)


def _retry_delay(text: str, default: float) -> float:
    m = re.search(r'"retryDelay":\s*"(\d+)(?:\.\d+)?s"', text)
    return min(float(m.group(1)) + 1, 90) if m else default


def _gemini(model: str, system: str, user: str, schema: dict, max_tokens: int) -> dict:
    key = os.environ.get("GEMINI_API_KEY")
    if not key:
        raise RuntimeError("GEMINI_API_KEY 환경변수가 없습니다.")
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    gen = {
        "responseMimeType": "application/json",
        "responseSchema": _to_gemini_schema(schema),
        "maxOutputTokens": min(max(max_tokens * 3, 8192), 32768),
        "temperature": 0.2,
    }
    server_err = 0
    for attempt in range(4):
        if DEADLINE[0] and time.time() > DEADLINE[0]:
            raise QuotaExceeded("AI 처리 시간 예산 초과")
        body = {"systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": dict(gen)}
        if _THINKING["mode"] == "low":
            # 판정·요약에는 긴 '생각'이 필요 없어 속도를 위해 최소화(지원 안 하는 모델이면 자동 해제)
            body["generationConfig"]["thinkingConfig"] = {"thinkingLevel": "low"}
        STATS["calls"] += 1
        t0 = time.time()
        try:
            r = requests.post(url, headers={"x-goog-api-key": key}, json=body, timeout=120)
        except requests.RequestException as e:
            log.warning("Gemini 연결 오류/시간 초과, 재시도 %d: %s", attempt + 1, e)
            STATS["errors"].append(f"연결 오류: {str(e)[:80]}")
            time.sleep(5)
            continue
        STATS.setdefault("seconds", 0)
        STATS["seconds"] += round(time.time() - t0)
        if r.status_code == 400 and "thinking" in r.text.lower() and _THINKING["mode"] == "low":
            log.warning("thinkingConfig 미지원 → 해제 후 재시도")
            _THINKING["mode"] = "off"
            continue
        if r.status_code == 429:
            msg = r.text
            if "PerDay" in msg or "per day" in msg.lower():
                STATS["quota_day"] += 1
                STATS["errors"].append("429 하루 한도: " + msg[:150])
                raise QuotaExceeded("Gemini 하루 무료 한도 소진")
            STATS["rate_wait"] += 1
            wait = _retry_delay(msg, 20)
            log.warning("Gemini 분당 한도, %ds 대기", wait)
            time.sleep(wait)
            continue
        if r.status_code >= 500:
            STATS["errors"].append(f"{r.status_code} 서버 오류")
            server_err += 1
            if server_err >= 3:          # 같은 모델이 계속 과부하면 기다리지 말고 다른 모델로
                raise ServerBusy(f"{model} {r.status_code}")
            time.sleep(10 * 2 ** (server_err - 1))   # 10초 → 20초
            continue
        if r.status_code == 404 and model != "gemini-flash-latest":
            log.warning("모델 %s 없음 → gemini-flash-latest로 대체", model)
            STATS["errors"].append(f"모델 없음: {model}")
            return _gemini("gemini-flash-latest", system, user, schema, max_tokens)
        if r.status_code != 200:
            STATS["errors"].append(f"{r.status_code}: {r.text[:200]}")
            raise RuntimeError(f"Gemini 오류 {r.status_code}: {r.text[:300]}")
        data = r.json()
        try:
            text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"])
            out = json.loads(_strip_fence(text))
            STATS["ok"] += 1
            return out
        except (KeyError, IndexError, json.JSONDecodeError) as e:
            STATS["parse_fail"] += 1
            fr = (data.get("candidates") or [{}])[0].get("finishReason", "?")
            log.warning("Gemini 응답 해석 실패(finishReason=%s), 재시도 %d: %s", fr, attempt + 1, e)
            if len(STATS["errors"]) < 30:
                STATS["errors"].append(f"해석 실패 finishReason={fr}")
            if attempt >= 1:   # 두 번 연속 실패면 묶음을 쪼개도록 넘김
                break
    if STATS["rate_wait"] >= 6 and STATS["ok"] == 0:
        raise QuotaExceeded("Gemini 분당 한도가 풀리지 않음")
    raise RuntimeError("Gemini 응답을 받지 못했습니다")


def _strip_fence(t: str) -> str:
    return re.sub(r"^```(?:json)?\s*|\s*```$", "", t.strip())


def _claude(model: str, criteria: str, guide: str, user: str, schema: dict, max_tokens: int) -> dict:
    import anthropic  # 유료 옵션을 쓸 때만 필요
    client = anthropic.Anthropic(max_retries=4)
    tool = {"name": "result", "description": "결과", "input_schema": schema}
    system = [{"type": "text", "text": criteria, "cache_control": {"type": "ephemeral"}},
              {"type": "text", "text": guide}]
    for attempt in range(3):
        try:
            msg = client.messages.create(
                model=model, max_tokens=max_tokens, system=system, tools=[tool],
                tool_choice={"type": "tool", "name": "result"},
                messages=[{"role": "user", "content": user}])
            for b in msg.content:
                if b.type == "tool_use":
                    return b.input
        except anthropic.APIError as e:
            log.warning("Claude 오류, 재시도 %d: %s", attempt + 1, e)
            time.sleep(5 * (attempt + 1))
    raise RuntimeError("Claude 호출 실패")


# ── 1차: 제목·요약문 일괄 선별 ───────────────────
TRIAGE_SCHEMA = {
    "type": "object",
    "properties": {
        "results": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "decision": {"type": "string", "enum": ["include", "maybe", "exclude"]},
                    "section": {"type": "string", "enum": SECTION_ENUM},
                    "importance": {"type": "integer", "description": "1~5"},
                    "reason": {"type": "string", "description": "20자 이내"},
                },
                "required": ["id", "decision", "section", "importance", "reason"],
            },
        }
    },
    "required": ["results"],
}

TRIAGE_GUIDE = """[작업] 1차 선별. 제목과 요약문(본문 앞부분)만 보고 판단한다.
- include: 기준상 포함이 확실
- maybe: 본문을 봐야 판단 가능 (특히 자사 키워드로 검색됐는데 요약문에 자사가 안 보이는 경우, 트렌드 기획일 가능성이 있는 경우)
- exclude: 기준상 제외가 확실 (단순 언급, 단순 주가, 연예·아티스트 단신, 영화·애니·드라마 흥행 성적 기사, 지방 경찰·지자체 단속·행사 소식, 무관한 동음이의어 등)
  단, 위버스·디어유(버블)·베리즈·케이타운포유·엠넷플러스·노머스가 주체인 기사(서비스·이벤트·팝업·럭키드로우·증권 리포트·실적)와
  슈퍼팬 소비 분석 기사는 exclude하지 않고 include로 두며 section은 fandom_music(커머스 성격이면 ent_content)으로 한다.
  아티스트 소식에 '위버스 라이브', '버블로 소통'처럼 채널 이름만 나오는 기사는 이 예외가 아니다.
  단, 자사(비마이프렌즈·서우석·비스테이지·b.stage·드림어스컴퍼니·플로(FLO)·플로집)가 나오는 기사는
  주가·증권 기사나 제3자의 경품·응모·할인 이벤트 공지가 아니면 exclude하지 않고 maybe로 두며 section은 own으로 한다.
  이름만 나오는지, 거래·역할 설명이 있는지는 2차 본문 판정에서 가린다.
  예외: 신곡·앨범·싱글 발매 기사에서 플로가 유통처 목록으로만 나오는 경우는 exclude한다.
importance: 5=비마프·드림어스 사업에 직접 영향, 4=업계 흐름을 보여주는 기획·분석, 3=참고할 만한 업계 소식(음악 저작권·AI 음악 제도 기사도 기본 3), 1~2=일반 소식. 게재 건수 상한은 없으니 건수에 맞추지 말고 기준에 맞게 매긴다.
reason은 판단 근거를 20자 이내로. 입력된 모든 id에 대해 빠짐없이 답한다."""


def triage(items: list[dict]) -> dict[str, dict]:
    lines = [json.dumps({
        "id": it["id"], "title": it["title"], "snippet": it["description"][:200],
        "lang": it.get("lang", "ko"), "검색어": ",".join(it.get("queries", []))[:50],
        "섹션힌트": ",".join(it.get("section_hints", [])), "동일보도수": it.get("cluster_size", 1),
    }, ensure_ascii=False) for it in items]
    out = call_json("triage", TRIAGE_GUIDE, "다음 기사들을 1차 선별하세요.\n" + "\n".join(lines),
                    TRIAGE_SCHEMA, max_tokens=70 * len(items) + 800)
    return {r["id"]: r for r in out.get("results", []) if "id" in r}


# ── 2차: 본문 판정 + 요약 (여러 건 묶음) ───────────
REVIEW_ITEM = {
    "type": "object",
    "properties": {
        "id": {"type": "string"},
        "keep": {"type": "boolean"},
        "reason": {"type": "string", "description": "판정 근거 40자 이내"},
        "section": {"type": "string", "enum": SECTION_ENUM},
        "subsection": {"type": "string", "enum": ALL_SUBS},
        "importance": {"type": "integer", "description": "1~5"},
        "kind": {"type": "string", "enum": ["news", "trend", "interview", "column", "disclosure"]},
        "press": {"type": "string", "description": "언론사명(한글 공식 표기, 영문 매체는 영문)"},
        "press_release_guess": {"type": "boolean", "description": "자사가 낸 보도자료 기사로 보이면 true"},
        "must_include": {"type": "boolean", "description": "반드시 실어야 할 핵심 기사면 true (드물게)"},
        "summary": {"type": "string", "description": "keep=true일 때만. 일반 440~500자, 기획·칼럼·인터뷰 550~650자. 기사에 없는 평가·전망 금지. 기준 8번 준수"},
    },
    "required": ["id", "keep", "reason", "section", "subsection", "importance", "kind", "press"],
}
REVIEW_SCHEMA = {"type": "object", "properties": {"results": {"type": "array", "items": REVIEW_ITEM}},
                 "required": ["results"]}

REVIEW_GUIDE = """[작업] 2차 판정. 기사마다 본문을 읽고 클리핑 포함 여부(keep)를 최종 결정하고, 포함이면 요약을 쓴다.
- '단순 언급'인지 반드시 본문에서 확인한다. 자사는 이름만 나오면(명단·목록·유통처 나열·시세 등) 제외하고, 그 회사가 한 일·거래·관계를 설명하는 문장이 있으면 배경 언급이어도 포함한다. 모든 기사의 요약에는 가장 중요한 문장 딱 1개만 **굵게** 표시한다.
- 엔터사 기사는 기업 이슈(실적·사업·투자·지배구조·플랫폼 전략)일 때만 포함한다.
- ai_tech 섹션 기사는 팬덤·엔터와 관련이 없어도 된다. 기준 4장 'AI & Tech' 기준으로만 판단한다(주요 AI 기업 신모델 출시, AI 안전 사고 등은 포함 대상).
- 여러 소식을 모은 기사([가요소식], '外', '이모저모' 등)는 제목 기사와 다른 꼭지의 내용을 요약에 섞지 않는다. 제목 꼭지가 기준 미달이면 keep=false.
- 굵게 표시: 모든 기사(섹션 무관)의 요약에서 사업 판단에 가장 중요한 핵심 사실 문장 딱 1개만 **굵게** 표시한다(0개·2개 이상 금지). 자사 기사는 자사(비마이프렌즈·비스테이지·드림어스·플로·플로집·두 대표)에 관한 핵심 문장을 고른다.
- '○일 밝혔다', '○일 발표했다', '○일 전했다'처럼 발표 시점·경로만 알리는 문장은 요약에 넣지 않는다. 그 안의 핵심 사실만 바로 쓰고, 발표일 자체가 의미 있는 정보(출시일·시행일 등)일 때만 날짜를 남긴다.
- 본문의 명백한 오탈자·띄어쓰기 오류를 그대로 옮기지 않는다. 다만 숫자·고유명사·작품명은 본문 그대로 쓴다.
- 요약 안에서 연도·날짜가 서로 맞는지(예: '2024년 첫 참가 이후 세 번째' 행사를 '2024'로 쓰지 않기) 확인한다.
- 본문을 가져오지 못해 요약문만 있는 경우, 확인 가능한 범위에서만 요약하고 지어내지 않는다.
- 요약은 기본 한 단락이고, 줄바꿈이 필요하면 한 번만 나눈다. 입력된 모든 id에 대해 답한다.
- 요약 분량은 기준 8번을 반드시 지킨다: 일반 기사 440~500자(약 10줄), 기획·분석·칼럼·인터뷰 550~650자(약 12~14줄). 본문의 배경·수치·발언·향후 계획으로 채우고, 기사에 없는 평가·전망·의미 부여 문장("~할 전망이다", "~로 평가할 수 있다", "~시사점을 제공한다" 등)으로 채우지 않는다.
- 요약의 모든 문장은 기사 본문에 근거가 있어야 한다. 기준 문서의 클라이언트 설명(드림어스 자회사·투자사, 비스테이지 고객 등)은 판단용 배경지식일 뿐이니 요약에 옮겨 쓰지 않는다. 회사 간 관계(자회사·계열사·투자·인수)는 본문에 그 표현이 있을 때만 쓴다. 자사 문장도 마찬가지다. 시스템이 요약을 본문과 대조해 근거 없는 문장은 자동으로 지운다.
- 본문에 이 분량을 채울 사실이 없는 기사(내용이 빈약한 단신·홍보성 짧은 글)는 keep=false, reason="내용 부족"으로 둔다. 단 자사 기사는 짧아도 포함한다.
- 게재 건수 상한은 없다. 기준을 통과한 기사는 건수와 관계없이 모두 싣는다. 건수보다 정확도가 중요하고, 찾기로 한 기사가 빠지면 안 된다. 중요도 3 미만은 싣지 않으므로 importance를 엄격하게 매긴다:
  5 = 비마프·드림어스 사업에 직접 영향(자사 실질 기사, 경쟁 팬덤·음악 플랫폼의 주요 발표, 엔터사 실적·핵심 사업 전략)
  4 = 팬덤 플랫폼·음악 플랫폼·엔터 산업의 흐름을 보여주는 기획·분석 기사, 주요 플레이어의 의미 있는 사업 발표
  3 = 팬덤·음악·엔터 산업과 직접 관련된 참고 소식
  2 이하 = 관련성 기준을 통과하지 못하거나 간접적인 기사 → keep=false
  대부분의 기사는 3이다. 4·5는 정말 그럴 때만 준다. 관련성 기준이 애매하면 keep=false.
- must_include=true는 아주 드물게만: 자사 핵심 기사(신규 사업·실적·대형 제휴), 업계 판도를 바꾸는 발표(경쟁 플랫폼 출시·종료·인수합병, 주요 엔터사 실적·지배구조 변화, 음원 유통·저작권 제도 변경). 하루 0~2건이 정상.
""" + SUB_DESC


def review_batch(items: list[dict], max_chars: int, force: bool = False, note: str = "",
                 task: str = "review") -> dict[str, dict]:
    docs = []
    for it in items:
        docs.append({
            "id": it["id"], "제목": it["title"], "언론사(추정)": it.get("press") or "",
            "발행": it["pub_date"], "언어": it.get("lang", "ko"), "검색어": it.get("queries", []),
            "동일보도수": it.get("cluster_size", 1), "1차판단": it.get("triage", {}).get("reason", ""),
            "본문확보": it.get("body_ok", False),
            "본문": (it.get("body") or it.get("description") or "")[:max_chars],
        })
    user = json.dumps(docs, ensure_ascii=False)
    if force:
        user += "\n※ 담당자가 직접 추가한 기사다. keep=true로 두고 요약을 작성한다."
    if note:
        user += "\n※ " + note
    out = call_json(task, REVIEW_GUIDE, user, REVIEW_SCHEMA, max_tokens=1400 * len(items) + 500)
    return {r["id"]: r for r in out.get("results", []) if "id" in r}


# ── 3차: 전날·당일 게재분과 같은 사안인지 한 번에 점검 ──────
DEDUPE_SCHEMA = {
    "type": "object",
    "properties": {
        "drop": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string", "description": "빼야 할 오늘 후보의 id"},
                    "same_as": {"type": "string", "description": "겹치는 기사 제목"},
                },
                "required": ["id", "same_as"],
            },
        }
    },
    "required": ["drop"],
}

DEDUPE_GUIDE = """[작업] 중복 점검.
'이미 게재'는 최근 며칠 동안 사이트에 올라간 기사다. '오늘 후보' 중
1) 이미 게재된 기사와 같은 발표·같은 사건을 다루는 기사(매체·제목이 달라도 같은 사안이면 중복).
   단, 이미 게재된 기사에 없던 새로운 사실(후속 수치, 상대방 공식 입장·반론)이 핵심인 기사는 남긴다.
2) 오늘 후보끼리 같은 발표·같은 사건을 다루는 기사는 1건만 남긴다. 단신과 해설·분석 기사가 같은 사건이면
   정보가 더 많은 쪽(종합·분석) 1건만 남긴다. 같은 날 같은 사건을 '단신 + 분석' 두 건으로 싣지 않는다.
   같은 사건이라도 서로 다른 쟁점(예: 같은 국정감사의 '특혜 의혹 해명'과 '상표권 계약 구조')을 다루면 남긴다.
'같은 사안 의심 쌍'은 시스템이 본문 단어가 많이 겹친다고 찾은 쌍이다. 쌍마다 같은 사건인지 반드시 판단한다.
'전날 게재분과 같은 사안 의심'은 시스템이 최근 게재 기사와 겹친다고 찾은 오늘 후보다. 항목마다 기존 기사와
같은 발표·같은 사건인지 반드시 판단한다. 같은 사안이면 오늘 후보를 뺀다(자사 보도자료의 재게재 포함).
남기는 경우는 기존 기사에 없던 새로운 사실(후속 수치, 공식 입장·반론, 새 일정·새 당사자)이 기사의 중심이거나
단신을 넘어선 기획·분석으로 확장된 경우뿐이다. 같은 행사의 다른 매체 기사, 같은 보도자료의 다른 제목, 같은 조사
결과의 재인용은 새 사실이 아니다.
같은 형식의 자사(플로·비스테이지) 이벤트라도 대상 아티스트·고객사가 다르면 다른 사안이다(예: 플로의 TWS 응원 이벤트와 리센느 응원 이벤트는 각각 넣는다). 남길 때는 무엇이 새로운지 판단 근거로 삼는다.
자사 기사를 '같은 사안'으로 뺄 때는 먼저 대상 아티스트·앨범·행사·고객사가 기존 기사와 같은지 확인한다. 하나라도 다르면 다른 사안이다
(예: 플로의 엑소 카이·세훈 응원하기 이벤트와 마크 ‘WINDMILL’ 응원하기 이벤트는 날짜가 달라도 각각 넣는다).
또 비마이프렌즈·드림어스 측이 직접 낸 보도자료 기사와, 고객사·현지 매체가 먼저 낸 기사(예: 미주중앙일보의 케데헌 LA 팝업 현지 기사와 비마이프렌즈의 같은 팝업 보도자료)는
출처가 다르므로 둘 다 남긴다. 자사 기사를 재게재로 빼는 것은 같은 주체의 같은 보도자료를 다른 매체가 이틀에 걸쳐 다시 실은 경우뿐이다.
뺄 쪽은 중요도·정보량이 낮은 기사다. 해당이 없으면 빈 배열."""


def dedupe(today: list[dict], recent: list[dict], pairs: list[tuple[str, str]] | None = None,
           cross: list[dict] | None = None) -> list[dict]:
    if not today:
        return []
    fmt = lambda r: {"title": r["title"], "press": r.get("press", ""), "lead": (r.get("summary") or "")[:160]}
    user = json.dumps({
        "이미 게재": [fmt(r) for r in recent],
        "오늘 후보": [{"id": r["id"], **fmt(r), "importance": r.get("importance", 3)} for r in today],
        "같은 사안 의심 쌍": [list(p) for p in (pairs or [])],
        "전날 게재분과 같은 사안 의심": cross or [],
    }, ensure_ascii=False)
    out = call_json("review", DEDUPE_GUIDE, user, DEDUPE_SCHEMA, max_tokens=2000)
    ids = {r["id"] for r in today}
    return [d for d in out.get("drop", []) if d.get("id") in ids]
