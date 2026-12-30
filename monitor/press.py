"""언론사명 매핑. 네이버 기사 페이지에서 못 찾을 때 도메인으로 보완."""
from __future__ import annotations

from urllib.parse import urlparse

DOMAIN_PRESS = {
    "newscj.com": "천지일보", "stoo.com": "스포츠투데이", "economychosun.com": "이코노미조선", "interview365.com": "인터뷰365",
    "celuvmedia.com": "셀럽미디어", "businesskorea.co.kr": "비즈니스코리아", "segye.com": "세계일보",
    "dispatch.co.kr": "디스패치", "sentv.co.kr": "서울경제TV", "dealsite.co.kr": "딜사이트",
    "musicbusinessworldwide.com": "Music Business Worldwide", "billboard.com": "Billboard",
    "itdaily.kr": "아이티데일리", "theguru.co.kr": "더구루", "insightkorea.co.kr": "인사이트코리아",
    "heraldmuse.com": "헤럴드뮤즈", "nbntv.co.kr": "내외경제TV", "newsworks.co.kr": "뉴스웍스",
    "datanet.co.kr": "데이터넷", "imaeil.com": "매일신문", "metroseoul.co.kr": "메트로신문",
    "thebigdata.co.kr": "빅데이터뉴스", "nc.press": "뉴스컬처", "aitimes.com": "AI타임스",
    "mstoday.co.kr": "엠에스투데이", "byline.network": "바이라인네트워크", "digitaltoday.co.kr": "디지털투데이",
    "yna.co.kr": "연합뉴스", "newsis.com": "뉴시스", "news1.kr": "뉴스1",
    "edaily.co.kr": "이데일리", "hankyung.com": "한국경제", "mk.co.kr": "매일경제",
    "mt.co.kr": "머니투데이", "chosun.com": "조선일보", "biz.chosun.com": "조선비즈",
    "it.chosun.com": "IT조선", "sports.chosun.com": "스포츠조선", "joongang.co.kr": "중앙일보",
    "tvdaily.co.kr": "티브이데일리", "donga.com": "동아일보", "asiae.co.kr": "아시아경제", "view.asiae.co.kr": "아시아경제",
    "heraldcorp.com": "헤럴드경제", "biz.heraldcorp.com": "헤럴드경제", "sedaily.com": "서울경제",
    "fnnews.com": "파이낸셜뉴스", "zdnet.co.kr": "지디넷코리아", "etnews.com": "전자신문",
    "dt.co.kr": "디지털타임스", "inews24.com": "아이뉴스24", "bloter.net": "블로터",
    "ddaily.co.kr": "디지털데일리", "isplus.com": "일간스포츠", "sportskhan.co.kr": "스포츠경향",
    "sportsseoul.com": "스포츠서울", "tenasia.co.kr": "텐아시아", "starnewskorea.com": "스타뉴스",
    "xportsnews.com": "엑스포츠뉴스", "osen.co.kr": "OSEN", "newsen.com": "뉴스엔",
    "mydaily.co.kr": "마이데일리", "topstarnews.net": "톱스타뉴스", "slist.kr": "싱글리스트",
    "kmib.co.kr": "국민일보", "hani.co.kr": "한겨레", "khan.co.kr": "경향신문",
    "seoul.co.kr": "서울신문", "segye.com": "세계일보", "munhwa.com": "문화일보",
    "hankookilbo.com": "한국일보", "daily.hankooki.com": "데일리한국", "kukinews.com": "쿠키뉴스",
    "newdaily.co.kr": "뉴데일리", "dailian.co.kr": "데일리안", "asiatoday.co.kr": "아시아투데이",
    "ajunews.com": "아주경제", "newspim.com": "뉴스핌", "etoday.co.kr": "이투데이",
    # 상위 도메인과 매체가 다른 하위 도메인(2026-12-21 점검)
    "sports.donga.com": "스포츠동아", "weekly.donga.com": "주간동아", "game.donga.com": "게임동아", "enews.imbc.com": "iMBC연예", "biz.newdaily.co.kr": "뉴데일리경제", "mbn.mk.co.kr": "MBN", "biz.sbs.co.kr": "SBS Biz", "weekly.khan.co.kr": "주간경향", "weekly.chosun.com": "주간조선", "news.bizwatch.co.kr": "비즈워치", "dream.kotra.or.kr": "KOTRA 해외시장뉴스", "news.ebs.co.kr": "EBS뉴스", "journal.kobeta.com": "방송과기술",
    "technoa.co.kr": "테크노아",
    "enter.etoday.co.kr": "비즈엔터", "bravo.etoday.co.kr": "브라보 마이 라이프",   # 이투데이 계열 별도 매체
    "newsway.co.kr": "뉴스웨이", "thebell.co.kr": "더벨", "viva100.com": "브릿지경제",
    "ebn.co.kr": "EBN", "businesspost.co.kr": "비즈니스포스트", "sisajournal.com": "시사저널",
    "news.einfomax.co.kr": "연합인포맥스", "einfomax.co.kr": "연합인포맥스",
    "mtn.co.kr": "MTN", "techm.kr": "테크M", "khgames.co.kr": "경향게임스",
    "dailypop.kr": "데일리팝", "onews.tv": "열린뉴스통신", "pinpointnews.co.kr": "핀포인트뉴스",
    "wideeconomy.co.kr": "와이드경제", "bntnews.co.kr": "bnt뉴스", "newsinside.kr": "뉴스인사이드",
    "geconomy.co.kr": "지이코노미", "gokorea.kr": "공감신문", "apparelnews.co.kr": "어패럴뉴스",
    "enewstoday.co.kr": "이뉴스투데이", "ekoreanews.co.kr": "이코리아", "nocutnews.co.kr": "노컷뉴스",
    "ohmynews.com": "오마이뉴스", "ytn.co.kr": "YTN", "sbs.co.kr": "SBS", "news.sbs.co.kr": "SBS",
    "kbs.co.kr": "KBS", "news.kbs.co.kr": "KBS", "imbc.com": "MBC", "jtbc.co.kr": "JTBC",
    "mbn.co.kr": "MBN", "mediatoday.co.kr": "미디어오늘", "byline.network": "바이라인네트워크",
    "platum.kr": "플래텀", "venturesquare.net": "벤처스퀘어", "wikitree.co.kr": "위키트리",
    "insight.co.kr": "인사이트", "musicbusinessworldwide.com": "Music Business Worldwide",
    "billboard.com": "Billboard",
    "it.donga.com": "IT동아", "sports.khan.co.kr": "스포츠경향", "sportschosun.com": "스포츠조선",
    "sportsworldi.com": "스포츠월드", "segyebiz.com": "세계비즈", "magazine.hankyung.com": "한경매거진",
    "news.mtn.co.kr": "MTN", "joongang.co.kr": "중앙일보", "aitimes.com": "AI타임스",
    "gukjenews.com": "국제뉴스", "srtimes.kr": "SR타임스", "hansbiz.co.kr": "한스경제",
    "nc.press": "뉴스컬처", "the-today.com": "더투데이", "mediafine.co.kr": "미디어파인",
    "greened.kr": "녹색경제신문", "newstomato.com": "뉴스토마토", "bbc.com": "BBC News 코리아", "koreaherald.com": "The Korea Herald",
    "koreatimes.co.kr": "The Korea Times", "koreajoongangdaily.joins.com": "Korea JoongAng Daily",
}

# 중복 보도 중 대표 기사 고를 때 우선순위 (앞일수록 우선)
PRESS_PRIORITY = [
    "연합뉴스", "뉴시스", "뉴스1", "이데일리", "한국경제", "매일경제", "머니투데이", "조선일보",
    "중앙일보", "동아일보", "서울경제", "아시아경제", "헤럴드경제", "파이낸셜뉴스", "조선비즈",
    "지디넷코리아", "전자신문", "디지털타임스", "아이뉴스24", "블로터", "아주경제", "뉴스핌",
    "이투데이", "IT조선", "스포츠조선", "일간스포츠", "스포츠경향", "스포츠서울", "텐아시아",
    "스타뉴스", "엑스포츠뉴스", "OSEN", "뉴스엔", "마이데일리",
]


# 본지와 같은 매체로 봐도 되는 흔한 하위 주소(뉴스·모바일·보기 페이지)
_SAME_OUTLET_PREFIX = {"www", "m", "news", "view", "mobile", "n", "v", "app", "amp", "web"}
# 등록되지 않은 하위 주소가 나온 기록(매일 결과 파일의 press_unverified에 남겨 점검 때 확인)
UNVERIFIED: dict[str, str] = {}


def _lookup(url: str) -> tuple[str | None, bool]:
    """(매체명, 확정 여부). 확정 = 주소 전체가 등록돼 있거나, 본지 주소에 흔한 접두어만 붙은 경우.
    미확정 = sports.donga.com처럼 등록 안 된 하위 주소가 상위 도메인으로만 걸린 경우(계열 다른 매체일 수 있음)."""
    try:
        host = urlparse(url).netloc.lower()
    except Exception:
        return None, False
    host = host.removeprefix("www.").removeprefix("m.")
    parts = host.split(".")
    for i in range(len(parts) - 1):
        cand = ".".join(parts[i:])
        if cand in DOMAIN_PRESS:
            exact = i == 0 or all(p in _SAME_OUTLET_PREFIX for p in parts[:i])
            return DOMAIN_PRESS[cand], exact
    return None, False


def press_from_domain(url: str) -> str | None:
    return _lookup(url)[0]


def resolve_press(url: str, page_press: str | None = None, ai_press: str | None = None) -> str:
    """게재 기록에 쓸 매체명.
    주소가 확정이면 등록된 이름, 미확정 하위 주소면 기사 페이지(네이버) 표기를 우선하고
    그것도 없으면 상위 도메인 이름을 쓰되 점검 대상으로 기록한다."""
    name, exact = _lookup(url)
    page_press = (page_press or "").strip()
    if name and exact:
        return name
    if name:   # 미확정 하위 주소
        host = urlparse(url).netloc.lower()
        chosen = page_press or name
        UNVERIFIED[host] = chosen
        return chosen
    return page_press or (ai_press or "").strip()
