#!/usr/bin/env python3
"""
트렌드림 기사 큐레이션 자동화 스크립트
- 피드·사이트 스캔 → 기사 선정(Claude) → 본문 읽고 제목·요약 생성(Claude) → 썸네일 → HTML 생성
- GitHub Actions에서 실행되며, Claude API를 사용합니다.
"""

import os
import re
import sys
import json
import glob
import base64
import datetime
import textwrap
from io import BytesIO
from urllib.parse import urljoin, urlparse, urlsplit, urlunsplit, quote

import requests
try:
    import anthropic
except ImportError:  # cli 백엔드에선 없어도 된다
    anthropic = None
from bs4 import BeautifulSoup

# ─── 설정 ────────────────────────────────────────────────────
ARTICLE_COUNT = int(os.environ.get("ARTICLE_COUNT", "8"))
CUSTOM_DATE = os.environ.get("CUSTOM_DATE", "").strip()
REPLACE_URLS = os.environ.get("REPLACE_URLS", "").strip()
TEST_MODE = os.environ.get("TEST_MODE", "").strip().lower() == "true"
# 저녁 큐레이션 — 다음날 발행용 다이제스트를 만들 때 true.
# CUSTOM_DATE 가 명시되면 그게 우선이고, FOR_TOMORROW 는 무시.
FOR_TOMORROW = os.environ.get("FOR_TOMORROW", "").strip().lower() == "true"
# 인트로만 다시 쓰기 — 트리거에서 순서를 바꿔 1번 기사가 달라졌을 때 true. refresh_intro() 참조.
REFRESH_INTRO = os.environ.get("REFRESH_INTRO", "").strip().lower() == "true"
# 인트로 + so-what 다시 쓰기 — 이미 만든 다이제스트에 새 모델 문장을 입힐 때 true (인트로도 함께 다시 씀).
REFRESH_SO_WHAT = os.environ.get("REFRESH_SO_WHAT", "").strip().lower() == "true"
KST =datetime.timezone(datetime.timedelta(hours=9))

# 서핏 스캔 페이지 — (URL, 스크롤 횟수, 최대 후보 수).
# 2026-10-12: 리체가 마음에 안 드는 날 직접 뒤지는 건 '홈 피드'인데, 큐레이션은 카테고리 4개의 첫 화면에서
# 5개씩(72개 중 20개)만 보고 있었다. 뺀 기사 173건 중 88건이 서핏 경유 = 얕은 풀에서 고른 게 가장 많이 버려졌다.
# 홈은 스크롤마다 18장씩 더 불러온다(실측 3회 → 72장). 카테고리는 첫 화면 18장을 전부 쓴다.
SURFIT_PAGES = [
    ("https://www.surfit.io/", 3, 60),
    ("https://www.surfit.io/explore/startup/new-product", 0, 18),
    ("https://www.surfit.io/explore/startup/ai", 0, 18),
    ("https://www.surfit.io/explore/design/ui-ux", 0, 18),
    ("https://www.surfit.io/explore/startup/business-trend", 0, 18),
]
SURFIT_MAX_PER_DOMAIN = 8   # 긱뉴스(hada) 하나가 서핏 자리를 다 먹지 않게 (2026-10-12 실측: 서핏 20개 중 9개)

# ─── RSS/Atom 피드 (후보 수집의 1차 소스) ─────────────────────
# 피드는 제목·발행일·요약을 공짜로 준다. 홈 HTML 의 링크를 긁던 방식은 광고·소셜·내비 링크가
# 후보의 절반을 차지했고(2026-09-09 실측: verge 상위 5 중 Archives/Youtube/RSS 3개, 9to5google 은
# 소셜 링크 5개, techcrunch 는 Disrupt 티켓 광고 3개), 날짜가 없어 '2주 이내'를 모델이 판단할 수
# 없었다. 피드가 없는 곳만 아래 PRIORITY_SITES 에 남겨 HTML 스캔한다.
FEEDS = [
    # 해외 테크 미디어
    "https://techcrunch.com/category/apps/feed/",
    "https://www.theverge.com/rss/index.xml",
    "https://9to5mac.com/feed/",
    "https://9to5google.com/feed/",
    # 빅테크 공식 뉴스룸
    "https://www.apple.com/newsroom/rss-feed.rss",
    "https://openai.com/news/rss.xml",
    "https://blog.google/rss/",
    "https://about.fb.com/feed/",
    "https://blog.youtube/rss/",
    # 디자인 / 프로덕트
    "https://designcompass.org/feed/",
    "https://uxdesign.cc/feed",
    # 국내 테크 / 프로덕트 (검수 때 리체가 자주 가져오는 출처)
    "https://byline.network/feed/",
    "https://news.hada.io/rss/news",
    "https://toss.tech/rss.xml",
    "https://oliveyoung.tech/rss.xml",
    "https://news.samsung.com/kr/feed",        # 홈 HTML 은 타임아웃이지만 피드는 즉시 응답 (2026-09-09 실측)
    "https://techblog.woowahan.com/feed/",     # 뉴스룸(woowahan.com/newsroom)은 JS 렌더링이라 못 긁음 → 기술블로그 피드
]
MAX_PER_FEED = 6          # 피드당 최신 N개
FEED_WINDOW_DAYS = 14     # 선정 기준 '발행 2주 이내'와 동일
MAX_PROMPT_CANDIDATES = 260  # 서핏 ~100 + 피드·사이트 ~95 (2026-10-12). 상한에 걸리면 FEEDS 뒤쪽(국내)이 잘리므로 여유 있게

# 피드가 없는 사이트만 HTML 링크 스캔 (surfit.io는 Playwright로 별도 스캔)
PRIORITY_SITES = [
    "https://www.anthropic.com/news",
    "https://about.daangn.com/company/pr/",
    "https://www.phonearena.com",
    "https://www.uber.com/us/en/newsroom/",    # 같은 도메인 필터 뒤엔 실제 기사만 잡힘 (2026-09-09 실측 25개)
    "https://eopla.net/",                      # 검수 때 리체가 자주 가져오는 출처, 피드 없음 → HTML (실측 29개)
    # 제외(2026-09-09 실측): figma 릴리스노트·블로그(카테고리 링크만), 네이버 fficial·인스타그램 블로그·
    # 우아한형제들 뉴스룸(JS 렌더링, Playwright 로도 목록 로딩 실패), oztalking/letter.inlevel9(접속 불가)
]

# 독자(리체)가 검수 중 직접 골라 실은 기사 제목 — 선정 프롬프트에 톤·깊이의 기준점으로 넣는다.
# 2026-10-11부터는 picked-articles.json(교체로 들어온 기사, 자동 누적)의 최근분을 쓰고,
# 이 고정 목록은 그 파일이 비었을 때의 시드로만 남긴다. 고정 목록은 9월 8일에 멈춰 있어서
# 그 뒤 쌓인 취향을 못 따라갔다.
READER_PICKED_EXAMPLES = [
    "후발주자가 이기는 방식, 클로드는 어떻게 챗GPT를 따라잡았을까?",
    "고객의 1초를 줄이기 위해, POS 결제 구조를 다시 설계하다",
    "디자인은 타협이다",
    "[단독] 쿠팡이츠, 로켓배송 물류망 활용한 퀵커머스 '쿠팡나우' 시동",
    "처음 하는 사람도 헤매지 않는 알뜰폰 셀프개통 UX, 모요",
    "삼성 월렛, 코레일 '종이 없는 승차권' 서비스 출시",
    "바이브 코딩 시대, 미감은 왜 더 비싸졌을까",
    "1%가 겪은 버그, 고쳐야 할까요?",
    "당근부동산, '살아본 후기 지도' 기능 출시",
    "구글 검색·뉴스·디스커버, 개인화 기능 대폭 강화",
    "Claude Fable 5.1 및 Mythos 5.1 공개",
    "'적립'보다 '소멸'이 지갑을 연다 | 포인트 소멸 문구는 잔고를 위협한다",
]

# 예비 기사 — 본문 8개 다음 순위 기사를 요약·썸네일·헤드라인·so-what 까지 완성해 {날짜}/reserve.json 에 둔다.
# 트리거에서 워크플로 없이 즉시 바꿔 끼우기 위함(교체 워크플로는 3~8분 걸렸다, 2026-10-11).
RESERVE_COUNT = int(os.environ.get("RESERVE_COUNT", "3"))

# 디자인 슬롯 (2026-10-14 리체 지시: "8개 중 2개 정도는 디자인 관련 기사나 좋은 글") — 선정이 기사마다 design 을 표시하고
# 코드가 본문 ARTICLE_COUNT 개 안에 최소 DESIGN_MIN 개를 보장한다(모자라면 뒤 순위의 디자인 글을 끌어올림).
DESIGN_MIN = int(os.environ.get("DESIGN_MIN", "2"))

# 웹 리서치 발굴 (2026-10-13) — 모델이 웹 검색 도구로 직접 후보를 찾는다. 1순위 후보이고 RSS·서핏 수집은 보조.
# 2026-09 에 API 웹서치(회당 $7)로 접었던 걸, 팀플랜 CLI 백엔드에선 검색이 구독에 포함이라 되살렸다.
# "auto" = cli 백엔드일 때만 켬 (api 백엔드는 검색 과금이 있어 안 켬). "true"/"false" 로 강제.
WEB_DISCOVERY = os.environ.get("WEB_DISCOVERY", "auto").strip().lower()
WEB_DISCOVERY_TARGET = int(os.environ.get("WEB_DISCOVERY_TARGET", "25"))
WEB_DISCOVERY_SEARCHES = int(os.environ.get("WEB_DISCOVERY_SEARCHES", "15"))
# 발굴은 Sonnet — 검색·추출 작업이라 취향 판단(그다음 Opus 선정)과 분리. 2026-10-13 로컬 실측: Opus 로 29회 검색에
# 입력 37만 토큰(API 환산 $1.47) — 검색 결과가 컨텍스트에 누적된다. 팀플랜 한도를 아끼려 모델·횟수 둘 다 줄였다.
MODEL_DISCOVERY = "claude-sonnet-5-6"

# ─── 모델 배치 (2026-12-23 5.6 세대로 교체 — 단가는 5.5 와 같다) ────────────────────────
# 단가(1M 토큰, 2026-09-30 공식 가격 페이지): Sonnet 5.5 $2/$10(Sonnet 5 와 동일), Opus 5.5 $4/$20
# (Opus 5 $5/$25 보다 20%↓). 토크나이저는 각각 전 세대와 같아 토큰 수는 그대로다.
# - 기사 선정: Opus 5.6, effort medium (2026-10-13 Sonnet → Opus). 취향대로 고르는 판단이 가장 중요한 자리.
#   비용 때문에 Sonnet 으로 뒀었는데, 팀플랜 CLI 백엔드로 바뀌어 과금이 사라졌다(입력 ~30K, 한도 부담은 감수).
# - 인트로·헤드라인·리드 + so-what: Opus 5.6, effort low. 아지트 글에서 독자가 실제로 읽는 문장
#   (제목·인트로·기사별 so-what)이라 여기에 좋은 모델을 쓴다. 입력이 작아(3~7K) so-what 을 올려도 월 +$0.5.
# - 본문 요약 · 교체 단일 요약: Sonnet 5.6, effort low.
# ⚠️ thinking 이 늘 켜져 있고 생각 토큰이 max_tokens 에 포함된다 — 2026-09-09 첫 시도에서 선정 호출이
#   max_tokens=3000 에 잘렸다. 5.5 는 effort 단계가 재조정돼 생각량이 달라질 수 있어 상한을 넉넉히 잡는다.
# ⚠️ 5.5 는 tool_choice 로 도구 호출을 강제하면 400 — JSON 이 필요하면 구조화 출력(output_config.format)만 쓴다.
# 실제 토큰은 _log_usage() 가 호출마다 Actions 로그에 남긴다 — 비용 논의는 이 숫자로 한다.
MODEL_SELECT = "claude-opus-5-6"
MODEL_HEADLINE = "claude-opus-5-6"
MODEL_SO_WHAT = "claude-opus-5-6"
MODEL_WRITE = "claude-sonnet-5-6"
SELECT_EFFORT = {"effort": "medium"}
LOW_EFFORT = {"effort": "low"}
WRITE_EFFORT = LOW_EFFORT
# 5.5 는 안전 분류기가 넓어(AI 모델 개발·일반 위해 등) AI 뉴스 요약에서 오탐 거절이 날 수 있다.
# 거절되면 API 가 같은 요청을 Anthropic 추천 모델(전 세대)로 한 번 더 돌린다 — 거절 하나로 그날
# 큐레이션이 멈추지 않게. 재시도분은 그 모델 단가로 과금된다.


# ─── 모델 호출 백엔드 → scripts/llm.py (curate.py·command.py 공용, 2026-10-13) ─────
from llm import LLM_BACKEND, FALLBACK, client as _client, create as _create, log_usage as _log_usage  # noqa: E402

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                  "AppleWebKit/537.36 (KHTML, like Gecko) "
                  "Chrome/124.0.0.0 Safari/537.36"
}

# 큐레이션에서 제외할 도메인 (서핏 등 리다이렉트 링크는 최종 목적지 기준)
BLOCKED_DOMAINS = ["ditoday.com"]

# 카카오 관련 소식 제외 (2026-10-14 리체 지시: "카카오 관련 소식을 앞으로도 제외").
# 다이제스트가 카카오 사내 아지트에 올라가 독자 대부분이 카카오 크루 — 자사 소식은 큐레이션 대상이 아니다.
# 프롬프트로 부탁만 하면 새어 들어오므로(2026-10-14 실전: 카톡 '카나나 스페이스' 기사가 2번에 실림)
# 후보 단계와 요약 후 단계에서 코드로 거른다. 브런치(카카오 소유 플랫폼)의 외부 작가 글은 자사 소식이 아니라 막지 않는다.
KAKAO_DOMAINS = ["kakaocorp.com", "kakao.com", "kakaobank.com", "kakaopay.com", "kakaomobility.com",
                 "kakaoent.com", "kakaogames.com", "kakao.vc", "kakaobrain.com", "kakaoenterprise.com",
                 "kakaostyle.com", "tech.kakao.com", "tech.kakaopay.com", "tech.kakaoenterprise.com"]
KAKAO_KEYWORDS = ["카카오", "카톡", "kakao", "카나나", "kanana", "다음 포털"]  # "daum" 은 다음 뉴스에 실린 타사 기사까지 막아서 뺌


def is_kakao_related(*texts):
    """URL·제목·요약 중 하나라도 카카오 계열이면 True."""
    for t in texts:
        if not t:
            continue
        low = t.lower()
        try:
            netloc = urlparse(t).netloc.lower() if t.startswith("http") else ""
        except Exception:
            netloc = ""
        if netloc and any(netloc == d or netloc.endswith("." + d) for d in KAKAO_DOMAINS):
            return True
        if any(k in low for k in KAKAO_KEYWORDS):
            return True
    return False

# ─── 날짜 계산 ───────────────────────────────────────────────
if CUSTOM_DATE:
    TODAY = datetime.datetime.strptime(CUSTOM_DATE, "%Y-%m-%d").date()
elif FOR_TOMORROW:
    TODAY = datetime.datetime.now(KST).date() + datetime.timedelta(days=1)
else:
    TODAY = datetime.datetime.now(KST).date()

WEEKDAY_KO = ["월요일", "화요일", "수요일", "목요일", "금요일", "토요일", "일요일"]
DATE_DISPLAY = f"{TODAY.year}. {TODAY.month}. {TODAY.day} {WEEKDAY_KO[TODAY.weekday()]}"
DATE_PREFIX = TODAY.strftime("%y%m%d")

print(f"📅 큐레이션 날짜: {DATE_DISPLAY}")
print(f"📰 기사 개수: {ARTICLE_COUNT}개")


# ─── 교체 URL 파싱 ───────────────────────────────────────────
def parse_replace_urls(replace_str):
    """'1=https://...,3=https://...' 형식 파싱 → {1: 'https://...', 3: 'https://...'}"""
    if not replace_str:
        return {}
    replacements = {}
    for item in replace_str.split(","):
        item = item.strip()
        if "=" in item:
            num, url = item.split("=", 1)
            try:
                replacements[int(num.strip())] = url.strip()
            except ValueError:
                continue
    return replacements


REPLACEMENTS = parse_replace_urls(REPLACE_URLS)
if REPLACEMENTS:
    print(f"🔄 기사 교체 모드: {REPLACEMENTS}")


# ─── 과거 기사 크로스체크 ──────────────────────────────────────
def load_past_articles():
    """기존 HTML 파일들에서 기사 제목과 링크를 추출 (최신 날짜부터)"""
    past = []
    html_files = glob.glob("*.html") + glob.glob("**/*.html", recursive=True)
    # 최신 날짜 폴더(2026-05-03 등)가 먼저 오도록 내림차순 정렬
    html_files = sorted(set(html_files), reverse=True)

    today_folder = TODAY.strftime("%Y-%m-%d")
    for fp in html_files:
        if "guide" in fp.lower():
            continue
        # 루트 파일(index.html 등)·test 폴더는 아카이브가 아니므로 과거 대상에서 제외.
        # 오늘 날짜 폴더도 제외 — 재실행 시 자기 자신을 '과거 중복'으로 보지 않도록.
        if "/" not in fp or fp.startswith("test/") or fp.startswith(today_folder + "/"):
            continue
        try:
            with open(fp, "r", encoding="utf-8") as f:
                content = f.read()
            # 제목 추출
            titles = re.findall(r'class="article-title"[^>]*>([^<]+)', content)
            # 링크 추출
            links = re.findall(r'class="article-link"[^>]*href="([^"]+)"', content)
            for t in titles:
                past.append({"title": t.strip(), "file": fp})
            for l in links:
                past.append({"link": l.strip(), "file": fp})
        except Exception:
            continue
    return past


# ─── 교체로 버려진 기사 (영구 제외) ──────────────────────────
# 리체가 검수 중 교체한 기사 = 취향에 안 맞았다는 뜻 → 향후 큐레이션에서 제외.
# 교체하면 해당 기사가 HTML에서 사라져 load_past_articles()가 못 잡으므로,
# 별도 JSON에 URL·제목을 누적 기록하고 과거 기사 목록에 합쳐 중복 제외 로직을 재사용한다.
REJECTED_PATH = "rejected-articles.json"


def load_rejected_articles():
    """rejected-articles.json 로드 (없으면 빈 리스트)."""
    if not os.path.exists(REJECTED_PATH):
        return []
    try:
        with open(REJECTED_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception as e:
        print(f"⚠️  rejected-articles.json 로드 실패: {e}")
        return []


def append_rejected_articles(items):
    """버려진 기사 [{url, title}]를 rejected-articles.json에 append (URL 기준 중복 방지)."""
    if not items:
        return
    existing = load_rejected_articles()
    seen_urls = {r.get("url", "").strip() for r in existing if r.get("url")}
    added = 0
    for it in items:
        url = (it.get("url") or "").strip()
        title = (it.get("title") or "").strip()
        if not url and not title:
            continue
        if url and url in seen_urls:
            continue
        existing.append({"url": url, "title": title, "rejected_at": TODAY.strftime("%Y-%m-%d")})
        if url:
            seen_urls.add(url)
        added += 1
    if added:
        with open(REJECTED_PATH, "w", encoding="utf-8") as f:
            json.dump(existing, f, ensure_ascii=False, indent=2)
        print(f"🗑  버려진 기사 {added}건 기록 (총 {len(existing)}건, {REJECTED_PATH})")


# ─── 교체로 들어온 기사 (취향 기준점) ──────────────────────
# rejected-articles.json 의 짝. 리체가 교체·예비 기사로 직접 넣은 기사를 누적해,
# 선정 프롬프트에 '이런 걸 골랐다'는 기준점으로 넣는다. 트리거의 예비 기사 교체도 이 파일에 쓴다.
# 2026-10-11 git 히스토리의 교체 커밋 diff 로 170건을 부트스트랩했다.
PICKED_PATH = "picked-articles.json"


def load_picked_articles():
    if not os.path.exists(PICKED_PATH):
        return []
    try:
        with open(PICKED_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except Exception as e:
        print(f"⚠️  {PICKED_PATH} 로드 실패: {e}")
        return []


def append_picked_articles(items):
    """교체로 들어온 기사 [{url, title}]를 picked-articles.json 에 append (URL 기준 중복 방지)."""
    if not items:
        return
    existing = load_picked_articles()
    seen = {r.get("url", "").strip() for r in existing if r.get("url")}
    added = 0
    for it in items:
        url = (it.get("url") or "").strip()
        if not url or url in seen:
            continue
        existing.append({"url": url, "title": (it.get("title") or "").strip(),
                         "picked_at": TODAY.strftime("%Y-%m-%d")})
        seen.add(url)
        added += 1
    if added:
        with open(PICKED_PATH, "w", encoding="utf-8") as f:
            json.dump(existing, f, ensure_ascii=False, indent=2)
        print(f"⭐ 직접 고른 기사 {added}건 기록 (총 {len(existing)}건, {PICKED_PATH})")


PAST_ARTICLES = load_past_articles()
past_titles = [a["title"] for a in PAST_ARTICLES if "title" in a]
past_links = [a["link"] for a in PAST_ARTICLES if "link" in a]

# 교체로 버려진 기사도 과거 기사 목록에 합쳐 재추천 방지 (URL·제목 둘 다)
REJECTED_ARTICLES = load_rejected_articles()
past_titles += [r["title"] for r in REJECTED_ARTICLES if r.get("title")]
past_links += [r["url"] for r in REJECTED_ARTICLES if r.get("url")]
if REJECTED_ARTICLES:
    print(f"🗑  버려진 기사 {len(REJECTED_ARTICLES)}건 제외 목록에 반영")
print(f"🔍 과거 기사 {len(past_titles)}개 제목, {len(past_links)}개 링크 로드 완료")

# ── 프롬프트에 넣을 과거 목록 (비용 상한) ──────────────────────
# past_titles/past_links 전체는 dedup_articles()가 정확 일치 중복 차단에 그대로 쓴다.
# 프롬프트에는 의미적 유사 판단(같은 사건의 다른 매체 보도 등)에 필요한 최근 분량만
# 넣는다 — 아카이브가 98일치까지 늘면서 전체를 넣을 때 약 36,500토큰(일 입력의 41%)을
# 차지했고, 발행할수록 무한히 커지는 구조였다. 선정 기준 자체가 '발행일 2주 이내'라
# 그보다 오래된 기사와는 애초에 같은 기사일 수 없다.
# 교체(버려진) 기사는 사람이 직접 빼낸 것이라 날짜 무관 전량 유지한다.
PROMPT_HISTORY_DAYS = 14
_prompt_history_cutoff = (TODAY - datetime.timedelta(days=PROMPT_HISTORY_DAYS)).isoformat()


def _is_recent(entry):
    return entry.get("file", "").split("/")[0] >= _prompt_history_cutoff


# 링크는 넣지 않는다 — 정확 일치는 dedup_articles() 가 전량 잡고, 모델이 링크로 의미 유사성을
# 판단할 일은 없다. 2026-09-09 이전엔 30일 제목+링크 ≈ 12K 토큰이었다.
prompt_past_titles = [a["title"] for a in PAST_ARTICLES if "title" in a and _is_recent(a)]
print(f"🔍 프롬프트용 과거 목록: 최근 {PROMPT_HISTORY_DAYS}일 → 제목 {len(prompt_past_titles)}개 "
      f"(전체 {len(past_titles)}개는 정확 일치 중복 차단에 그대로 씀)")

# 취향 신호 — 2026-10-11 전까진 버린 기사가 '과거 기사(중복 제외)' 목록에 섞여 들어가서
# 모델이 '같은 기사를 또 뽑지 마라'로만 읽고 '이런 결을 고르지 마라'로는 못 읽었다.
# 그래서 버린 기사 URL 은 안 나와도 같은 결(개인 AI 활용기·리브랜딩·추상 에세이)이 매일 다시 뽑혔다.
# 이제 버린 기사와 직접 고른 기사를 최근분만 따로 짝지어 보여준다. 전량은 dedup 이 계속 막는다.
TASTE_REJECTED_N = 40
TASTE_PICKED_N = 30
PICKED_ARTICLES = load_picked_articles()
prompt_rejected_titles = [r["title"] for r in REJECTED_ARTICLES if r.get("title")][-TASTE_REJECTED_N:][::-1]
prompt_picked_titles = ([r["title"] for r in PICKED_ARTICLES if r.get("title")][-TASTE_PICKED_N:][::-1]
                        or READER_PICKED_EXAMPLES)
print(f"🎯 취향 신호: 고른 기사 {len(prompt_picked_titles)}개 · 버린 기사 {len(prompt_rejected_titles)}개")


# ─── Playwright 유틸 ──────────────────────────────────────────
def _pw_available():
    """Playwright 사용 가능 여부 확인"""
    try:
        import playwright  # noqa: F401
        return True
    except ImportError:
        return False


# ─── 연결 안 되는 사이트 기억 ─────────────────────────────────
# 2026-12-23: 러너에서 designcompass·brunch 로 연결 자체가 안 되는데 폴백 4단계를 다 밟고, 요약 단계에서
# 또 처음부터 시도해 기사 하나에 5분 반씩 쓰다 25분 제한에 잘렸다. 연결 실패가 두 번 쌓인 사이트는
# 그 실행에서 다시 열지 않는다. 403·로그인 벽처럼 응답이 오는 경우는 세지 않는다(폴백으로 뚫리는 사이트들).
_conn_fails = {}


def _note_conn_fail(url, e):
    """연결 자체가 안 된 예외면 기록. 리다이렉트 뒤에 막혔으면(서핏 링크 → 브런치) 막힌 쪽 호스트를 센다."""
    reason = getattr(e.args[0], "reason", None) if e.args else None
    if not (isinstance(e, requests.exceptions.ConnectTimeout)
            or type(reason).__name__ in ("NewConnectionError", "ConnectTimeoutError", "NameResolutionError")):
        return
    failed = getattr(getattr(e, "request", None), "url", None) or url
    for key in {url, urlparse(failed).netloc.lower()}:
        _conn_fails[key] = _conn_fails.get(key, 0) + 1


def _is_down(url):
    return max(_conn_fails.get(url, 0), _conn_fails.get(urlparse(url).netloc.lower(), 0)) >= 2


def fetch_page_playwright(url, timeout=30000):
    """Playwright 헤드리스 브라우저로 페이지 접근 (JS 렌더링 지원)"""
    if _is_down(url):
        return None
    try:
        from playwright.sync_api import sync_playwright, TimeoutError as PlaywrightTimeout
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox", "--disable-blink-features=AutomationControlled"])
            page = browser.new_page(
                user_agent="Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                           "AppleWebKit/537.36 (KHTML, like Gecko) "
                           "Chrome/126.0.0.0 Safari/537.36"
            )
            # 봇 감지 우회: webdriver 프로퍼티 제거
            page.add_init_script("Object.defineProperty(navigator, 'webdriver', {get: () => undefined})")
            try:
                page.goto(url, wait_until="networkidle", timeout=timeout)
            except PlaywrightTimeout:
                # 영상·분석 요청이 계속 도는 페이지(openai.com 등)는 네트워크가 조용해지지 않는다.
                # 문서 자체는 이미 로드됐을 수 있으니 버리지 말고 지금 상태로 읽는다.
                if page.url == "about:blank":  # 문서가 아예 안 열림 — 이 상태로 읽으면 100초 넘게 매달린다
                    print("  ⚠️  Playwright 접근 실패: 페이지가 열리지 않음")
                    browser.close()
                    return None
                print("  ⏳ 네트워크 대기 시간 초과 — 지금까지 로드된 내용으로 진행")
            # SPA 렌더링 대기: body 내 텍스트가 충분히 로드될 때까지 추가 대기
            try:
                page.wait_for_function(
                    "document.body && document.body.innerText.length > 500",
                    timeout=10000
                )
            except Exception:
                pass  # 타임아웃이어도 현재 상태로 진행
            html = page.content()
            browser.close()
            return html
    except Exception as e:
        print(f"  ⚠️  Playwright 접근 실패: {e}")
        return None


# ─── 웹 스크래핑 유틸 ─────────────────────────────────────────
def _has_real_content(html_text, min_text_len=200):
    """HTML에서 실제 텍스트 콘텐츠가 충분한지 확인 (JS 렌더링 필요 여부 판단)"""
    try:
        soup = BeautifulSoup(html_text, "lxml")
        for tag in soup.find_all(["script", "style", "noscript", "meta", "link"]):
            tag.decompose()
        text = soup.get_text(separator=" ", strip=True)
        return len(text) >= min_text_len
    except Exception:
        return False


# 봇 UA를 로그인/인증 페이지로 튕기는 사이트를 감지하는 힌트.
# (브런치: kauth.kakao.com OAuth로 302, requests가 따라가면 본문 0바이트)
_AUTH_REDIRECT_HINTS = ("kauth.kakao.com", "/auth/", "/login", "oauth", "/signin", "accounts.google.com")


def _looks_like_auth_wall(resp):
    """requests 응답이 로그인/인증 페이지로 리다이렉트됐는지 판단."""
    try:
        final_url = (resp.url or "").lower()
    except Exception:
        return False
    return any(h in final_url for h in _AUTH_REDIRECT_HINTS)


# 검색 크롤러(Googlebot)에게는 본문을 열어주는 사이트가 많다 (브런치·일부 뉴스).
# 일반 브라우저 UA로 인증 벽에 막힐 때의 우선 fallback.
GOOGLEBOT_HEADERS = {
    "User-Agent": "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)"
}


def _fetch_googlebot(url, timeout=15):
    """Googlebot UA로 페이지 가져오기 (봇 차단하되 검색 크롤러엔 여는 사이트 fallback)"""
    try:
        r = requests.get(url, headers=GOOGLEBOT_HEADERS, timeout=timeout)
        if r.status_code == 200 and _has_real_content(r.text) and not _looks_like_auth_wall(r):
            print(f"  ✅ Googlebot UA로 콘텐츠 확보 성공")
            return r.text
    except Exception as e:
        _note_conn_fail(url, e)
        print(f"  ⚠️  Googlebot UA 접근 실패: {e}")
    return None


# 러너 IP 자체를 막는 사이트(Akamai 등 데이터센터 대역 차단)의 최후 수단.
# 프록시가 자기 IP로 대신 읽어 본문 텍스트만 돌려주므로 IP 차단을 우회한다.
# 2026-08-11 news.samsung.com 실측: requests·Googlebot UA·Playwright(실제 Chromium)·
# 구글 캐시 4단계가 전부 막혔는데 이 경로로는 본문 31KB 확보.
# HTML이 아니라 텍스트를 돌려주므로 og:image 추출에는 쓸 수 없다 → 요약 구제용으로만.
TEXT_PROXY = "https://r.jina.ai/"


def _clean_proxy_markdown(txt, max_len=3000):
    """프록시가 준 마크다운에서 본문만 남긴다.

    그냥 앞에서 잘라 쓰면 안 된다 — 응답 앞부분이 전역 내비게이션이고, 링크마다
    퍼센트 인코딩된 URL이 붙어 덩치가 커서 본문이 컷 밖으로 밀린다
    (news.samsung.com 실측: 본문이 4,155자 지점에서 시작). 링크를 라벨만 남기고
    접으면 같은 문서가 5,201자로 줄고 본문이 앞 1,300자 안으로 들어온다.
    """
    i = txt.find("Markdown Content:")
    if i >= 0:
        txt = txt[i + len("Markdown Content:"):]
    txt = re.sub(r'!\[[^\]]*\]\([^)]*\)', '', txt)       # 이미지 제거
    txt = re.sub(r'\[([^\]]*)\]\([^)]*\)', r'\1', txt)   # 링크 → 라벨만
    txt = re.sub(r'^\s*[\*\-]\s+', '', txt, flags=re.M)  # 리스트 불릿 제거
    lines = [l.strip() for l in txt.split('\n') if l.strip()]
    return '\n'.join(lines)[:max_len]


def _fetch_text_via_proxy(url, timeout=40):
    """텍스트 추출 프록시로 본문만 가져오기. 실패 시 빈 문자열."""
    try:
        r = requests.get(TEXT_PROXY + url, headers=HEADERS, timeout=timeout)
        if r.status_code == 200:
            text = _clean_proxy_markdown(r.text)
            if len(text) >= 300:
                print(f"  ✅ 텍스트 프록시로 {len(text)}자 확보 성공")
                return text
        print(f"  ⚠️  텍스트 프록시 응답 부족 (status={r.status_code}, {len(r.text)}자)")
    except Exception as e:
        print(f"  ⚠️  텍스트 프록시 접근 실패: {e}")
    return ""


def _fetch_google_cache(url, timeout=15):
    """Google 캐시에서 페이지 가져오기 (직접 접근 불가 사이트 fallback)"""
    cache_url = f"https://webcache.googleusercontent.com/search?q=cache:{url}"
    try:
        r = requests.get(cache_url, headers=HEADERS, timeout=timeout)
        if r.status_code == 200 and _has_real_content(r.text):
            print(f"  ✅ Google 캐시에서 콘텐츠 확보 성공")
            return r.text
    except Exception as e:
        print(f"  ⚠️  Google 캐시 접근 실패: {e}")
    return None


def fetch_page(url, timeout=15):
    """URL에서 HTML 가져오기.

    폴백 순서: requests → (인증벽/콘텐츠부족 시) Googlebot UA → Playwright → Google 캐시.
    브런치처럼 봇 UA를 로그인 페이지로 302 리다이렉트하는 사이트는 requests·Playwright
    양쪽 다 튕기므로, 검색 크롤러엔 본문을 여는 Googlebot UA를 우선 시도한다.
    """
    if _is_down(url):
        print(f"  ⏭️  연결 안 되는 사이트 — 건너뜀: {url}")
        return None
    html = None
    auth_wall = False
    try:
        r = requests.get(url, headers=HEADERS, timeout=timeout)
        r.raise_for_status()
        html = r.text
        auth_wall = _looks_like_auth_wall(r)
        if auth_wall:
            print(f"  ⚠️  {url} 인증 페이지로 리다이렉트됨 ({r.url}) — Googlebot UA로 재시도")
        elif _has_real_content(html):
            return html
        else:
            print(f"  ⚠️  {url} HTML은 받았으나 텍스트 콘텐츠 부족, 재시도")
    except Exception as e:
        _note_conn_fail(url, e)
        print(f"  ⚠️  {url} requests 접근 실패: {e}")

    # Googlebot UA 폴백 (인증벽/콘텐츠부족 모두 유효 — 캐시보다 신뢰도 높아 먼저 시도)
    print(f"  🔄 Googlebot UA로 재시도: {url}")
    gb_html = _fetch_googlebot(url, timeout)
    if gb_html:
        return gb_html
    if _is_down(url):
        print(f"  ⏭️  연결이 안 됨 — 브라우저 재시도 없이 포기: {url}")
        return None

    # Playwright 폴백 (인증벽이면 어차피 튕기므로 건너뜀)
    if not auth_wall and _pw_available():
        print(f"  🔄 Playwright로 재시도: {url}")
        pw_html = fetch_page_playwright(url)
        if pw_html and _has_real_content(pw_html):
            return pw_html

    # Google 캐시 폴백
    print(f"  🔄 Google 캐시로 재시도: {url}")
    cache_html = _fetch_google_cache(url, timeout)
    if cache_html:
        return cache_html

    # 모두 실패 시 원본이라도 반환 (인증벽 HTML은 쓸모없으므로 제외)
    if not auth_wall and _pw_available():
        pw_html = fetch_page_playwright(url)
        return pw_html or html
    print(f"  ❌ 페이지 접근 불가: {url}")
    return None if auth_wall else html


def extract_og_image(html_text, base_url=""):
    """썸네일 이미지 URL 추출. og:image → twitter:image → link[image_src] 순으로 시도.
    designcompass 등 og:image 의 property/name 표기가 제각각인 사이트 대응."""
    soup = BeautifulSoup(html_text, "lxml")
    candidates = []
    for attrs in (
        {"property": "og:image"},
        {"property": "og:image:secure_url"},
        {"name": "og:image"},
        {"name": "twitter:image"},
        {"property": "twitter:image"},
        {"name": "twitter:image:src"},
    ):
        for tag in soup.find_all("meta", attrs=attrs):
            content = tag.get("content")
            if content and content.strip():
                candidates.append(content.strip())
    link = soup.find("link", rel="image_src")
    if link and link.get("href"):
        candidates.append(link["href"].strip())

    for img_url in candidates:
        if img_url.startswith("//"):
            img_url = "https:" + img_url
        elif img_url.startswith("/"):
            img_url = urljoin(base_url, img_url)
        if img_url.startswith("http"):
            return img_url
    return None


def _ascii_url(u):
    """URL의 non-ASCII 문자를 퍼센트 인코딩해 순수 ASCII로 만든다.

    HTTP 헤더 값은 latin-1로 인코딩되므로, 한글이 그대로 들어간 URL을 Referer에
    넣으면 요청 자체가 UnicodeEncodeError로 터진다 (2026-08-13 발견:
    about.daangn.com은 기사 slug이 한글 원문이라 5/19 Referer 도입 이후 썸네일이
    계속 실패했다). requests는 URL 자체는 알아서 인코딩하지만 헤더는 손대지 않는다.
    """
    if not u:
        return u
    try:
        p = urlsplit(u)
        return urlunsplit((
            p.scheme, p.netloc,
            quote(p.path, safe="/%:@&=+$,~"),
            quote(p.query, safe="/%:@&=+$,~?"),
            quote(p.fragment, safe="/%:@&=+$,~?"),
        ))
    except Exception:
        return u.encode("ascii", "ignore").decode("ascii")


THUMB_MAX_WIDTH = 960  # 카드 폭 100%·모바일 2x 기준. 그 이상은 페이지·레포 용량만 늘린다.
THUMB_RATIO = 16 / 10  # 다이제스트 .image-frame 의 aspect-ratio 와 동일. 아지트는 이미지를 원본 비율로
                       # 보여줘서 세로 긴 썸네일 하나가 글을 길게 늘렸다(2026-09-09) → 파일 자체를 크롭한다.


def _center_crop(img, ratio):
    """가로/세로 비율이 ratio 가 되도록 긴 쪽을 가운데 기준으로 잘라낸다."""
    w, h = img.size
    if w / h > ratio:          # 너무 넓다 → 좌우를 잘라냄
        nw = max(1, round(h * ratio))
        left = (w - nw) // 2
        return img.crop((left, 0, left + nw, h))
    if w / h < ratio:          # 너무 길다 → 위아래를 잘라냄
        nh = max(1, round(w / ratio))
        top = (h - nh) // 2
        return img.crop((0, top, w, top + nh))
    return img


# 크롭이 긴 쪽을 이만큼 넘게 잘라내면 크롭 대신 레터박스(여백)로 16:10 을 맞춘다 (2026-10-14).
# 3.6:1 로고 띠(이니스프리 BI 기사)를 16:10 으로 센터 크롭해 "nisfr" 만 남은 사고. 사진형 og 이미지
# (1.91:1·4:3·16:9)는 25% 안쪽이라 지금처럼 크롭되고, 로고·배너·정사각형처럼 많이 다른 것만 여백을 둔다.
THUMB_MAX_CROP = 0.25


def _edge_color(img):
    """테두리 픽셀 평균색 — 레터박스 여백색 (로고가 흰 배경이면 흰색)."""
    from PIL import ImageStat
    rgb = img.convert("RGB")
    w, h = rgb.size
    strips = [rgb.crop((0, 0, w, 1)), rgb.crop((0, h - 1, w, h)), rgb.crop((0, 0, 1, h)), rgb.crop((w - 1, 0, w, h))]
    means = [ImageStat.Stat(st).mean for st in strips]
    return tuple(int(sum(m[i] for m in means) / len(means)) for i in range(3))


def _fit_thumb(img, ratio):
    """16:10 맞추기. 잘라낼 양이 THUMB_MAX_CROP 이하면 센터 크롭, 넘으면 원본을 통째로 여백 위에 놓는다.
    레터박스는 확대하지 않는다 — 작은 원본(300px 로고)을 키우면 흐려지기만 한다."""
    from PIL import Image
    w, h = img.size
    r = w / h
    cut = 1 - (ratio / r if r > ratio else r / ratio)
    if cut <= THUMB_MAX_CROP:
        return _center_crop(img, ratio)
    cw = max(w, round(h * ratio))
    cw = min(cw, THUMB_MAX_WIDTH) if cw > THUMB_MAX_WIDTH else cw
    ch = round(cw / ratio)
    scale = min(cw / w, ch / h, 1.0)
    nw, nh = max(1, round(w * scale)), max(1, round(h * scale))
    if scale < 1.0:
        img = img.resize((nw, nh), Image.LANCZOS)
    bg = _edge_color(img)
    canvas = Image.new("RGBA" if img.mode == "RGBA" else "RGB", (cw, ch), bg + ((255,) if img.mode == "RGBA" else ()))
    canvas.paste(img, ((cw - nw) // 2, (ch - nh) // 2), img if img.mode == "RGBA" else None)
    print(f"   🖼️  비율 {r:.2f} → 크롭 대신 여백 ({w}x{h} → {cw}x{ch})")
    return canvas


def _looks_like_video(data, content_type):
    """Content-Type 이 video/* 이거나 바이트가 MP4/MOV(ftyp)·WebM(EBML) 시그니처면 영상."""
    if (content_type or "").lower().startswith("video/"):
        return True
    return data[4:8] == b"ftyp" or data[:4] == b"\x1a\x45\xdf\xa3"


def _video_first_frame(data):
    """ffmpeg 로 영상의 1초 지점(짧으면 첫 프레임) 장면을 PNG 바이트로. ffmpeg 가 없거나 실패하면 None."""
    import shutil, subprocess, tempfile
    if not shutil.which("ffmpeg"):
        return None
    with tempfile.TemporaryDirectory() as d:
        src, out = os.path.join(d, "in"), os.path.join(d, "out.png")
        with open(src, "wb") as f:
            f.write(data)
        for ss in ("1", "0"):
            try:
                subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-ss", ss, "-i", src,
                                "-frames:v", "1", out], check=True, timeout=60)
                if os.path.exists(out) and os.path.getsize(out) > 0:
                    with open(out, "rb") as f:
                        return f.read()
            except Exception:
                continue
    return None


def _normalize_image(img_data, content_type):
    """다운받은 이미지를 썸네일 규격으로 정규화 — WebP, 폭 ≤ THUMB_MAX_WIDTH.
    16:10(THUMB_RATIO) 으로 센터 크롭 — 페이지 카드(object-fit: cover)와 아지트 글이 같은 프레임을 갖게.
    GIF는 첫 프레임만 쓴다(수십 MB GIF가 히스토리에 박힌 2026-05-20 사고 방지). SVG는 그대로.
    Pillow가 못 열면 원본 바이트를 돌려주되 경고를 남긴다(조용히 삼키지 않음).
    반환: (bytes, ext) — ext 는 data URL 의 image/<ext>. 영상인데 장면을 못 뽑으면 (None, None)."""
    if "svg" in content_type:
        return img_data, "svg+xml"
    try:
        from PIL import Image
        img = Image.open(BytesIO(img_data))
        img.load()  # 애니메이션 GIF/WebP 는 첫 프레임에서 멈춘다
        has_alpha = img.mode in ("RGBA", "LA") or (img.mode == "P" and "transparency" in img.info)
        if img.mode not in ("RGB", "RGBA"):
            img = img.convert("RGBA" if has_alpha else "RGB")
        img = _fit_thumb(img, THUMB_RATIO)
        if img.width > THUMB_MAX_WIDTH:
            ratio = THUMB_MAX_WIDTH / img.width
            img = img.resize((THUMB_MAX_WIDTH, max(1, round(img.height * ratio))), Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="WEBP", quality=82, method=4)
        return buf.getvalue(), "webp"
    except Exception as e:
        # og:image 가 MP4 같은 영상인 경우(메타 뉴스룸 등) — 원본을 그대로 두면 수십 MB 영상이
        # image/jpeg 로 박힌다(2026-12-06 예비 기사에서 36MB). 첫 장면을 뽑아 이미지로 다시 정규화하고,
        # 못 뽑으면 None 을 돌려 다음 후보(피드 이미지 등)로 넘어가게 한다.
        if _looks_like_video(img_data, content_type):
            frame = _video_first_frame(img_data)
            if frame:
                print("   🎞️  영상 og:image → 첫 장면을 썸네일로")
                return _normalize_image(frame, "image/png")
            print("  ⚠️  영상 og:image 인데 장면을 못 뽑음 — 다음 후보로")
            return None, None
        print(f"  ⚠️  이미지 정규화 실패, 원본 유지: {e}")
        if "png" in content_type:
            ext = "png"
        elif "gif" in content_type:
            ext = "gif"
        elif "webp" in content_type:
            ext = "webp"
        else:
            ext = "jpeg"
        return img_data, ext


def download_image_as_base64(img_url, referer=None):
    """이미지를 다운로드 → 썸네일 규격으로 정규화(_normalize_image) → base64 data URL.
    referer: hotlink 차단(designcompass 등) 우회용 — 기사 페이지 URL을 넘기면
    이미지 CDN이 정상 요청으로 인식할 확률이 높아짐."""
    try:
        headers = dict(HEADERS)
        if referer:
            headers["Referer"] = _ascii_url(referer)
        r = requests.get(img_url, headers=headers, timeout=15)
        r.raise_for_status()
        content_type = r.headers.get("Content-Type", "image/jpeg")
        img_data, ext = _normalize_image(r.content, content_type)
        if img_data is None:  # 영상인데 장면을 못 뽑음 → 호출부가 다음 후보로 폴백
            return None
        b64 = base64.b64encode(img_data).decode("utf-8")
        return f"data:image/{ext};base64,{b64}"
    except Exception as e:
        print(f"  ⚠️  이미지 다운로드 실패: {img_url} → {e}")
        return None


# ─── 서핏 Playwright 스캔 ────────────────────────────────────
def _parse_surfit_cards(html):
    """서핏 페이지 HTML → 후보 카드 목록. 홈·카테고리 페이지가 같은 카드 마크업을 쓴다(2026-10-12 실측)."""
    import re as _re
    soup = BeautifulSoup(html, "lxml")
    cards = []
    seen_urls = set()
    for article in soup.find_all("article"):
        variant = article.get("data-variant") or ""
        # 광고 카드 제외 — data-variant="fullImage" 이고 링크에 ?material= 이 붙는다
        # (2026-09-09 실측: 카테고리 첫 카드가 광고라 5개 슬롯 중 하나를 매번 먹고 있었다)
        # "default" 는 홈 피드의 스타트업 갤러리(툴 소개) 카드 — 기사가 아니라 제외 (2026-10-12).
        if variant in ("fullImage", "default"):
            continue
        link_tag = article.find("a", href=lambda h: h and "surfit.io/link/" in h)
        if not link_tag or "material=" in link_tag["href"]:
            continue
        url = link_tag["href"]
        if not url.startswith("http"):
            url = "https://surfit.io" + url
        if url in seen_urls:
            continue
        seen_urls.add(url)

        heading = article.find(["h1", "h2", "h3", "h4"])
        title_hint = heading.get_text(strip=True)[:100] if heading else ""

        # 날짜: <time datetime="2026-09-07T02:56:50+09:00"> 우선, 없으면 YYYY.MM.DD 텍스트. 홈 피드 카드엔 둘 다 없다
        # (최신순 피드라 '날짜 미상'으로 두고 모델이 요약·문맥으로 판단).
        date_hint = ""
        time_tag = article.find("time")
        if time_tag and (time_tag.get("datetime") or "")[:10].count("-") == 2:
            date_hint = time_tag["datetime"][:10]
        else:
            for text_node in article.find_all(string=_re.compile(r"\d{4}\.\d{2}\.\d{2}")):
                m = _re.search(r"(\d{4})\.(\d{2})\.(\d{2})", text_node)
                if m:
                    date_hint = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
                    break

        # 부제(a.content-desc) → 요약 힌트. 피드 후보는 요약이 있는데 서핏 후보만 제목뿐이라
        # 선정에서 밀렸다(2026-09-09 두 번 연속 서핏 0건). 부제가 없으면 뒤에서 og:description 을 붙인다.
        desc_tag = article.find("a", class_="content-desc")
        summary_hint = desc_tag.get_text(strip=True)[:220] if desc_tag else ""

        cards.append({
            "url": url,
            "title_hint": title_hint,
            "summary_hint": summary_hint,
            "source": "https://www.surfit.io",
            "date_hint": date_hint,
        })
    return cards


def scan_surfit_categories():
    """Playwright로 서핏 홈·카테고리 페이지에서 기사 수집 (JS 렌더링 필요). 페이지 간 중복은 먼저 본 쪽이 가진다."""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print("  ⚠️  playwright 미설치 — 서핏 스킵")
        return []

    candidates = []
    seen = set()
    print("\n🎭 Playwright로 서핏 스캔 시작...")

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(user_agent=HEADERS["User-Agent"], viewport={"width": 1280, "height": 900})
            page = context.new_page()

            for page_url, scrolls, max_cards in SURFIT_PAGES:
                print(f"\n🌐 서핏 스캔 중: {page_url}")
                try:
                    page.goto(page_url, wait_until="networkidle", timeout=30000)
                    for _ in range(scrolls):
                        page.mouse.wheel(0, 4000)
                        page.wait_for_timeout(1800)
                    cards = _parse_surfit_cards(page.content())
                    new_cards = [c for c in cards if c["url"] not in seen]
                    fresh = new_cards[:max_cards]
                    for c in fresh:
                        seen.add(c["url"])
                    candidates.extend(fresh)
                    print(f"  → {len(cards)}개 발견, {len(fresh)}개 선택 (다른 페이지와 겹친 {len(cards) - len(new_cards)}개 제외)")
                except Exception as e:
                    print(f"  ❌ {page_url} 스캔 실패: {e}")

            browser.close()

    except Exception as e:
        print(f"  ❌ Playwright 실행 실패: {e}")

    return candidates


# ─── RSS/Atom 피드 스캔 ───────────────────────────────────────
def _parse_feed_date(s):
    """RFC 2822(RSS pubDate) 또는 ISO 8601(Atom published/updated) → date. 실패 시 None."""
    if not s:
        return None
    s = s.strip()
    try:
        from email.utils import parsedate_to_datetime
        return parsedate_to_datetime(s).date()
    except Exception:
        pass
    try:
        return datetime.datetime.fromisoformat(s.replace("Z", "+00:00")).date()
    except Exception:
        return None


def _clean_feed_text(s, max_len=220):
    """description/summary 의 HTML 을 걷어내고 공백을 접어 max_len 자로 자른다."""
    if not s:
        return ""
    text = BeautifulSoup(s, "lxml").get_text(" ", strip=True)
    return re.sub(r"\s+", " ", text).strip()[:max_len]


def _feed_item_image(item_el):
    """피드 항목의 대표 이미지 URL — media:content/thumbnail·enclosure 속성, 없으면 본문 HTML 의 첫 <img>.
    본문 페이지를 봇으로 막는 사이트(Medium 계열 uxdesign.cc: 러너에서 403·Playwright 타임아웃)도
    피드와 이미지 CDN 은 열려 있어서, og:image 를 못 얻을 때 썸네일 폴백으로 쓴다(2026-10-14)."""
    for el in item_el.iter():
        tag = el.tag.rsplit("}", 1)[-1]
        url = el.get("url") or ""
        if tag in ("content", "thumbnail") and url.startswith("http") and (el.get("medium") in (None, "image")):
            return url
        if tag == "enclosure" and url.startswith("http") and (el.get("type") or "").startswith("image"):
            return url
    for el in item_el.iter():
        m = re.search(r'<img[^>]+src="(https?://[^"]+)"', el.text or "")
        if m:
            return m.group(1)
    return ""


_FEED_IMG_CACHE = {}


def _medium_feed_image(url):
    """Medium 계열(uxdesign.cc·*.medium.com·medium.com/@user) 기사의 대표 이미지를 그 퍼블리케이션 피드에서 찾는다.
    서핏·웹 발굴로 들어와 피드 힌트가 없는 경우용. 피드는 최신 10개라 오래된 글이면 None."""
    pu = urlparse(url)
    host = pu.netloc.lower().replace("www.", "")
    if host == "medium.com":
        parts = [x for x in pu.path.split("/") if x]
        if not parts:
            return None
        feed_url = f"https://medium.com/feed/{parts[0]}"
    elif host == "uxdesign.cc" or host.endswith(".medium.com"):
        feed_url = f"https://{host}/feed"
    else:
        return None
    m = re.search(r"-([0-9a-f]{10,16})(?:$|[/?#])", pu.path)
    key = m.group(1) if m else pu.path.rstrip("/").rsplit("/", 1)[-1]
    if feed_url not in _FEED_IMG_CACHE:
        try:
            r = requests.get(feed_url, headers=HEADERS, timeout=15)
            _FEED_IMG_CACHE[feed_url] = r.text if r.ok else ""
        except Exception:
            _FEED_IMG_CACHE[feed_url] = ""
    for item in re.findall(r"<item>(.*?)</item>", _FEED_IMG_CACHE[feed_url], re.S):
        if key and key in item:
            im = re.search(r'<img[^>]+src="(https?://[^"]+)"', item)
            return im.group(1) if im else None
    return None


def page_published_date(html):
    """기사 HTML 의 발행일 — article:published_time · datePublished(JSON-LD) · <time datetime> 순. 없으면 None."""
    if not html:
        return None
    pats = [r'property="article:published_time"\s+content="(\d{4}-\d{2}-\d{2})',
            r'content="(\d{4}-\d{2}-\d{2})[^"]*"\s+property="article:published_time"',
            r'"datePublished"\s*:\s*"(\d{4}-\d{2}-\d{2})',
            r'itemprop="datePublished"[^>]*content="(\d{4}-\d{2}-\d{2})',
            r'<time[^>]+datetime="(\d{4}-\d{2}-\d{2})']
    for pat in pats:
        m = re.search(pat, html)
        if m:
            try:
                return datetime.date.fromisoformat(m.group(1))
            except ValueError:
                continue
    return None


def find_thumbnail(url, html, referer=None, image_hint=""):
    """썸네일 base64: og:image → 피드 이미지 힌트 → Medium 피드 조회 순."""
    referer = referer or url
    if html:
        og = extract_og_image(html, referer)
        if og:
            print(f"   🖼️  썸네일 발견: {og[:80]}...")
            b64 = download_image_as_base64(og, referer=referer)
            if b64:
                return b64
    for label, img in (("피드 이미지", image_hint), ("Medium 피드", None)):
        if label == "Medium 피드":
            img = _medium_feed_image(referer) or _medium_feed_image(url)
        if img:
            print(f"   🖼️  {label}로 폴백: {img[:80]}...")
            b64 = download_image_as_base64(img)
            if b64:
                return b64
    return None


def _parse_feed(xml_text, feed_url):
    """RSS 2.0 / Atom → 후보 dict 목록. 네임스페이스는 태그의 끝 이름만 보고 무시한다."""
    import xml.etree.ElementTree as ET
    try:
        root = ET.fromstring(xml_text.encode("utf-8") if isinstance(xml_text, str) else xml_text)
    except ET.ParseError as e:
        print(f"  ⚠️  피드 파싱 실패: {e}")
        return []

    def local(tag):
        return tag.rsplit("}", 1)[-1]

    def child(el, *names):
        for ch in el:
            if local(ch.tag) in names:
                return ch
        return None

    source = urlparse(feed_url).netloc.replace("www.", "")
    out = []
    for it in root.iter():
        if local(it.tag) not in ("item", "entry"):
            continue
        link = ""
        for ch in it:  # Atom 은 rel=self/alternate 가 섞여 있어 alternate(또는 rel 없음)만
            if local(ch.tag) == "link" and ch.get("rel") in (None, "alternate"):
                link = (ch.get("href") or ch.text or "").strip()
                if link:
                    break
        if not link.startswith("http"):
            continue
        title_el = child(it, "title")
        date_el = child(it, "pubDate", "published", "updated")
        desc_el = child(it, "description", "summary", "content", "encoded")
        d = _parse_feed_date(date_el.text if date_el is not None else "")
        out.append({
            "image_hint": _feed_item_image(it),
            "url": link,
            "title_hint": _clean_feed_text(title_el.text if title_el is not None else "", 120),
            "summary_hint": _clean_feed_text(desc_el.text if desc_el is not None else ""),
            "date_hint": d.isoformat() if d else "",
            "_date": d,
            "source": source,
        })
    return out


def fetch_feed(url, timeout=15):
    """피드 XML 가져오기. 봇을 막는 사이트는 Googlebot UA 로 한 번 더 시도한다."""
    for headers in (HEADERS, GOOGLEBOT_HEADERS):
        if _is_down(url):
            return None
        try:
            r = requests.get(url, headers=headers, timeout=timeout)
            head = r.text[:2000]
            if r.status_code < 400 and ("<rss" in head or "<feed" in head or "<rdf" in head):
                return r.text
            print(f"  ⚠️  피드 응답 이상 (http {r.status_code}): {url}")
        except Exception as e:
            _note_conn_fail(url, e)
            print(f"  ⚠️  피드 접근 실패: {url} → {e}")
    return None


def scan_feeds():
    """FEEDS 의 최근 FEED_WINDOW_DAYS 일 기사를 후보로 모은다. 피드당 최신 MAX_PER_FEED 개.
    날짜를 못 읽은 항목은 버리지 않고 '날짜 미상'으로 넘겨 모델이 문맥으로 판단하게 한다."""
    cutoff = TODAY - datetime.timedelta(days=FEED_WINDOW_DAYS)
    out = []
    for feed_url in FEEDS:
        print(f"\n📡 피드 스캔: {feed_url}")
        xml_text = fetch_feed(feed_url)
        if not xml_text:
            print("  ❌ 접근 실패 — 건너뜀")
            continue
        items = _parse_feed(xml_text, feed_url)
        recent = [i for i in items if i["_date"] is None or i["_date"] >= cutoff]
        recent.sort(key=lambda i: i["_date"] or datetime.date.min, reverse=True)
        picked = recent[:MAX_PER_FEED]
        for i in picked:
            i.pop("_date", None)
        stale = len(items) - len(recent)
        print(f"  → {len(items)}개 중 최근 {FEED_WINDOW_DAYS}일 {len(recent)}개, {len(picked)}개 선택"
              + (f" (오래된 {stale}개 제외)" if stale else ""))
        out.extend(picked)
    return out


# ─── 우선 사이트 스캔 ─────────────────────────────────────────
def scan_priority_sites():
    """우선 사이트에서 최근 기사 목록 수집"""
    # ── 서핏은 Playwright로 별도 스캔 ──
    # 서핏 링크는 리다이렉트라 모델이 실제 출처를 볼 수 없다 → 최종 URL 을 미리 풀어 출처를
    # 보여주고, 차단 도메인(ditoday 등)은 선정 전에 걸러 여유분을 낭비하지 않는다.
    candidates = []
    surfit_per_domain = {}
    for cand in scan_surfit_categories():
        final = resolve_final_url(cand["url"])
        netloc = urlparse(final).netloc.lower()
        if any(b in netloc for b in BLOCKED_DOMAINS):
            print(f"  ⛔ 차단 도메인 후보 제외(서핏): {final[:90]}")
            continue
        domain = netloc.replace("www.", "")
        if surfit_per_domain.get(domain, 0) >= SURFIT_MAX_PER_DOMAIN:
            continue
        surfit_per_domain[domain] = surfit_per_domain.get(domain, 0) + 1
        cand["final_url"] = final
        cand["source"] = f"{netloc.replace('www.', '')} (via surfit)"
        if not cand.get("summary_hint"):
            # 부제가 없는 카드는 원문의 og:description 으로 요약 힌트를 채운다 (요청 1회, 실패해도 후보는 유지)
            try:
                r = requests.get(final, headers=HEADERS, timeout=8)
                meta = _extract_meta(r.text) if r.ok else {}
                cand["summary_hint"] = next((v for k, v in meta.items() if "description" in k.lower() and v), "")[:220]
            except Exception:
                pass
        candidates.append(cand)

    two_weeks_ago = TODAY - datetime.timedelta(days=14)

    MAX_PER_SITE = 5  # 사이트당 최대 후보 수 (모든 사이트가 골고루 반영되도록)

    for site_url in PRIORITY_SITES:
        print(f"\n🌐 스캔 중: {site_url}")
        html = fetch_page(site_url)
        if not html:
            print(f"  ❌ 접근 실패 — 건너뜀")
            continue

        soup = BeautifulSoup(html, "lxml")

        # 링크 추출 (각 사이트 구조에 맞게)
        links_found = set()
        site_candidates = []
        article_patterns = [
            "/202", "/post/", "/article/", "/magazine/",
            "/news/", "/newsroom/", "/blog/", "/press/",
            "/release-notes/", "/tech/", "/pr/", "/story/",
            "/archives/", "/entry/", "/contents/",
        ]
        # 제외 패턴 (카테고리/태그 페이지 등)
        skip_patterns = [
            "/category/", "/tag/", "/page/", "/author/",
            "/search?", "/login", "/signup", "#comment",
        ]
        for a_tag in soup.find_all("a", href=True):
            href = a_tag["href"]
            if href.startswith("/"):
                href = urljoin(site_url, href)
            parsed = urlparse(href)
            path = parsed.path + ("?" + parsed.query if parsed.query else "")
            # 같은 도메인 또는 알려진 도메인의 기사만
            if not href.startswith("http"):
                continue
            if any(skip in path.lower() for skip in skip_patterns):
                continue
            # 홈 화면의 외부 링크(유튜브·링크드인·스마트뉴스·제품 페이지)는 기사가 아니다
            if parsed.netloc.lower().replace("www.", "") != urlparse(site_url).netloc.lower().replace("www.", ""):
                continue
            if any(kw in path for kw in article_patterns) or len(path.strip("/").split("/")) >= 2:
                if href not in links_found and href != site_url:
                    title_text = a_tag.get_text(strip=True)[:100] if a_tag.get_text(strip=True) else ""
                    # 제목 없는 링크(아이콘·이미지 링크)는 모델이 판단할 정보가 없다
                    if len(title_text) < 12:
                        continue
                    links_found.add(href)
                    site_candidates.append({
                        "url": href,
                        "title_hint": title_text,
                        "source": site_url,
                    })

        # 사이트당 최대 MAX_PER_SITE개만 추가 (상위 링크 우선)
        candidates.extend(site_candidates[:MAX_PER_SITE])
        print(f"  → {len(links_found)}개 발견, {min(len(site_candidates), MAX_PER_SITE)}개 선택")

    # ── 피드 후보 합류 (제목·날짜·요약이 있는 1차 소스) ──
    candidates.extend(scan_feeds())

    # 후보 URL 중복 제거 (여러 카테고리에 같은 기사가 잡히는 경우 방지)
    seen_cand = set()
    unique = []
    for c in candidates:
        key = _normalize_url(c["url"])
        if key and key in seen_cand:
            continue
        if key:
            seen_cand.add(key)
        unique.append(c)
    dropped = len(candidates) - len(unique)
    if dropped:
        print(f"\n🧹 후보 중복 URL {dropped}건 제거")
    candidates = unique

    # 출처 분포 리포트
    source_counts = {}
    for c in candidates:
        # source 는 URL(HTML 스캔) 또는 도메인 문자열(피드·서핏) 둘 다 온다
        domain = urlparse(c["source"]).netloc or c["source"]
        source_counts[domain] = source_counts.get(domain, 0) + 1
    print(f"\n📊 출처 분포: {source_counts}")
    print(f"📋 총 {len(candidates)}개 후보 (사이트 {len(source_counts)}곳)")

    return candidates


# structured outputs 스키마 — API가 이 형태의 유효한 JSON을 보장한다.
# 문자열 길이·문체 규칙은 스키마로 표현할 수 없으므로 프롬프트에 남긴다.
ARTICLES_SCHEMA = {
    "type": "object",
    "properties": {
        "articles": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "기사 원문 URL"},
                    "title_ko": {"type": "string", "description": "한국어 제목"},
                    "one_line": {"type": "string", "description": "20자 내외, 명사형 + 마침표"},
                    "summary_1": {"type": "string", "description": "첫 번째 요약 (약 100자, 해요체)"},
                    "summary_2": {"type": "string", "description": "두 번째 요약 (약 100자, 해요체)"},
                    "summary_3": {"type": "string", "description": "세 번째 요약 (약 100자, 해요체)"},
                },
                "required": ["url", "title_ko", "one_line", "summary_1", "summary_2", "summary_3"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["articles"],
    "additionalProperties": False,
}


SELECT_SCHEMA = {
    "type": "object",
    "properties": {
        "articles": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "후보 목록에 있는 URL 그대로"},
                    "reason": {"type": "string", "description": "선정 이유 한 문장"},
                    "design": {"type": "boolean", "description": "디자인 슬롯 기사면 true (선정 기준의 '디자인 슬롯' 정의)"},
                    "kind": {"type": "string", "enum": ["news", "read"],
                             "description": "news=회사·서비스·기관이 실제로 한 일(출시·중단·정책·사고·발언·인수), read=읽을거리(에세이·케이스 스터디·디자인 결과물·칼럼)"},
                },
                "required": ["url", "reason", "design", "kind"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["articles"],
    "additionalProperties": False,
}


# ─── 웹 리서치 발굴 ─────────────────────────────────────────
WEB_SCHEMA = {
    "type": "object",
    "properties": {
        "candidates": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "검색 결과에 실제로 나온 기사 URL 그대로"},
                    "title": {"type": "string", "description": "기사 제목 (원문 언어 그대로)"},
                    "date": {"type": "string", "description": "발행일 YYYY-MM-DD, 모르면 빈 문자열"},
                    "summary": {"type": "string", "description": "검색 결과·본문에서 확인한 내용 1~2문장"},
                    "why": {"type": "string", "description": "독자 취향에 맞는 이유 한 문장"},
                },
                "required": ["url", "title", "date", "summary", "why"],
                "additionalProperties": False,
            },
        },
        "queries_run": {"type": "array", "items": {"type": "string"}, "description": "실제로 돌린 검색어"},
    },
    "required": ["candidates", "queries_run"],
    "additionalProperties": False,
}


def web_discovery_enabled():
    if WEB_DISCOVERY in ("true", "1", "yes"):
        return True
    if WEB_DISCOVERY in ("false", "0", "no"):
        return False
    return LLM_BACKEND == "cli"


def discover_web_candidates():
    """모델이 WebSearch/WebFetch 로 최근 2주 기사를 직접 찾아 후보로 돌려준다. 실패하면 빈 목록(보조 수집이 받친다)."""
    if not web_discovery_enabled():
        print("\n🌐 웹 리서치 발굴: 꺼짐 (api 백엔드 또는 WEB_DISCOVERY=false)")
        return []
    since = (TODAY - datetime.timedelta(days=14)).isoformat()
    liked_text = "\n".join(f"- {t}" for t in prompt_picked_titles[:20])
    rejected_text = "\n".join(f"- {t}" for t in prompt_rejected_titles[:25])
    past_text = "\n".join(f"- {t}" for t in prompt_past_titles[:60])
    prompt = f"""당신은 '트렌드림' 뉴스레터의 리서처입니다. 독자는 프로덕트 디자이너·기획자·메이커(한국, 카카오 크루)로,
프로덕트·디자인·테크·비즈니스의 '구체적인 움직임'에 관심이 있습니다. 오늘은 {TODAY.isoformat()} 입니다.

WebSearch 도구로 **{since} 이후** 발행된 기사를 직접 찾아 후보 {WEB_DISCOVERY_TARGET}개 안팎을 돌려주세요.
검색은 **최대 {WEB_DISCOVERY_SEARCHES}번**(그 안에서 끝내세요), 아래 축을 고루 섞어서 (한국어·영어 모두):
- 국내 서비스(네이버·토스·당근·배민·쿠팡·무신사·올리브영·삼성·은행·통신 등)의 기능 출시·전략 전환·중단·실험·사고
- 빅테크(구글·애플·메타·OpenAI·앤스로픽·MS·X·틱톡 등)의 신제품·정책·발표 — 공식 뉴스룸·블로그 원문 우선
- 기업이 실제로 내린 프로덕트·UX 결정의 케이스 스터디 (어느 회사가 무엇을 왜 바꿨는지)
- **디자인 (후보 중 6개 이상)**: 브랜드·BI·서체·아이콘·UI 리디자인 공개, 디자인 시스템, 디자이너가 쓴 구체 사례 중심의 좋은 글
  (예: "site:designcompass.org", "brand identity redesign October 2026", "new logo unveiled 2026", "UX case study redesign",
   "site:brunch.co.kr 디자이너 디자인", "디자인 리뉴얼 공개 10월") — 개인의 AI 디자인 작업기·체크리스트·추상 전망은 제외
- AI 회사·서비스의 실제 출시·정책·사고 (개인의 AI 활용기는 제외)
- 프로덕트 그로스·비즈니스 인사이트, 규제·보안·업계 인물의 발언
예시 검색어: "토스 새 기능 출시 2026년 10월", "당근 새 기능 10월", "네이버 서비스 출시 이번주", "product launch this week",
"OpenAI announcement October 2026", "Apple newsroom October 2026", "site:byline.network", "site:brunch.co.kr 프로덕트 디자인",
"design case study redesign 2026", "startup shut down feature 2026" — 날짜를 바꿔가며 최신 것을 노리세요.

**카카오 관련 소식은 절대 제외**(카카오·카카오톡·카카오뱅크·카카오페이·카나나·다음 등 카카오 계열 전부 — 독자가 카카오 크루라 자사 소식은 다루지 않음). 검색어에도 쓰지 마세요.
피하기(독자가 반복해서 뺀 유형): 투자 유치·펀딩, 개인·팀의 'AI로 일해본' 경험담·제작기·하네스 구축기, 작은 회사 리브랜딩·캐릭터,
"~에 미래가 있을까"류 추상 전망·체크리스트, 사용법 튜토리얼, 2주보다 오래된 기사, 같은 사건의 중복 보도(원문 하나만).

## 독자가 직접 골라 넣은 기사 (이런 결)
{liked_text}

## 독자가 빼버린 기사 (이런 결은 피하기)
{rejected_text}

## 이미 실린 기사 (제외 — 같은 사건의 다른 보도도 제외)
{past_text}

규칙:
- url 은 검색 결과에 실제로 나온 주소 그대로. 지어내지 마세요. 가능하면 WebFetch 로 1~2개만 열어 발행일을 확인하세요(전부 열 필요 없음).
- 같은 기사·같은 사건은 하나만. 출처는 고루 (한 사이트 최대 4개).
- date 는 확인된 경우만 YYYY-MM-DD, 아니면 빈 문자열. summary 는 검색 결과에서 본 사실만.
- 결과는 독자가 넣을 가능성이 높은 순으로."""
    print(f"\n🌐 웹 리서치 발굴 중... (목표 {WEB_DISCOVERY_TARGET}개, 검색 ≤{WEB_DISCOVERY_SEARCHES}회, {MODEL_DISCOVERY})")
    try:
        response = _create(
            None, model=MODEL_DISCOVERY, max_tokens=16000,
            output_config={"format": {"type": "json_schema", "schema": WEB_SCHEMA}, **SELECT_EFFORT},
            tools=["WebSearch", "WebFetch"], max_turns=WEB_DISCOVERY_SEARCHES * 2 + 10, timeout=1500,
            messages=[{"role": "user", "content": prompt}],
        )
        _log_usage("웹 리서치 발굴", response)
        text = next((b.text for b in response.content if b.type == "text"), "")
        data = json.loads(text)
    except Exception as e:
        print(f"  ⚠️  웹 리서치 발굴 실패 — 보조 수집만으로 진행: {e}")
        return []
    out, seen = [], set()
    for c in data.get("candidates") or []:
        url = (c.get("url") or "").strip()
        if not url.startswith("http"):
            continue
        key = _normalize_url(url)
        if key in seen:
            continue
        seen.add(key)
        d = (c.get("date") or "").strip()
        if d and d < since:
            continue
        netloc = urlparse(url).netloc.lower().replace("www.", "")
        if any(b in netloc for b in BLOCKED_DOMAINS):
            continue
        out.append({
            "url": url,
            "title_hint": (c.get("title") or "")[:100],
            "summary_hint": ((c.get("summary") or "") + (" / " + c["why"] if c.get("why") else ""))[:220],
            "source": f"{netloc} (web)",
            "date_hint": d,
            "final_url": url,
        })
    print(f"  → 검색 {len(data.get('queries_run') or [])}회, 후보 {len(out)}개")
    for c in out[:40]:
        print(f"    • [{c['date_hint'] or '날짜 미상'}] {c['title_hint'][:60]}  ({c['source']})")
    return out


def merge_candidates(web, feeds):
    """웹 발굴(1순위)을 앞에, 보조 수집은 웹과 겹치지 않는 것만 뒤에."""
    seen = {_normalize_url(c["url"]) for c in web}
    seen |= {_normalize_url(c.get("final_url") or "") for c in web if c.get("final_url")}
    rest = []
    for c in feeds:
        keys = {_normalize_url(c["url"]), _normalize_url(c.get("final_url") or "")} - {""}
        if keys & seen:
            continue
        seen |= keys
        rest.append(c)
    print(f"📋 후보 합산: 웹 {len(web)} + 보조 {len(rest)} (겹침 {len(feeds) - len(rest)} 제외)")
    return web + rest


# ─── Claude API로 기사 선정 ──────────────────────────────────
def curate_with_claude(candidates):
    """Claude API로 기사를 '선정만' 한다. 제목·요약은 summarize_articles()가 본문을 읽고 쓴다.
    2026-09-09 이전엔 이 호출 하나가 URL·앵커 텍스트만 보고 12개를 고르고 요약까지 썼다 —
    모델이 기사를 한 번도 읽지 않은 채 요약을 쓰는 구조였고, 후보 절반이 광고·내비 링크였다."""
    client = _client()

    # 본문 + 예비 기사 + 중복·차단 도메인으로 빠지는 분 → 후처리 후 앞에서부터 본문·예비로 나눈다
    select_count = ARTICLE_COUNT + RESERVE_COUNT + 4

    by_url = {}
    candidate_text = ""
    for i, cand in enumerate(candidates[:MAX_PROMPT_CANDIDATES], 1):
        by_url[_normalize_url(cand["url"])] = cand
        date = cand.get("date_hint") or "날짜 미상"
        candidate_text += f"{i}. [{date}] {cand.get('title_hint') or '(제목 없음)'} — {cand.get('source', '')}\n"
        if cand.get("summary_hint"):
            candidate_text += f"   요약: {cand['summary_hint']}\n"
        candidate_text += f"   URL: {cand['url']}\n\n"

    past_text = "\n".join(f"- {t}" for t in prompt_past_titles)
    liked_text = "\n".join(f"- {t}" for t in prompt_picked_titles)
    rejected_text = "\n".join(f"- {t}" for t in prompt_rejected_titles) or "- (아직 없음)"

    prompt = f"""당신은 '트렌드림' 뉴스레터의 기사 큐레이터입니다.
독자는 프로덕트 디자이너·기획자·메이커로, 프로덕트·디자인·테크·비즈니스의 '구체적인 움직임'에 관심이 있습니다.

## 선정 기준
1. 발행일: 현재 날짜({TODAY.isoformat()}) 기준 2주 이내. 날짜가 있는 후보는 그대로 판단하고, '날짜 미상'은 요약·문맥으로 최신인지 판단하세요.
2. 구성 가이드 (전체 {select_count}개 기준):
   - 빅테크(구글, 애플, 메타, OpenAI, 앤스로픽 등) 신제품/업데이트: 1~2개
   - 나머지는 아래 범주에서 조합:
     • 국내외 서비스·앱의 구체적인 기능 출시, 전략 전환, 실험, 중단 (특히 국내 서비스) — 이게 중심
     • 기업이 실제로 내린 프로덕트·UX 결정의 케이스 스터디 (어느 회사가 무엇을 왜 바꿨는지가 있는 글)
     • AI 회사·서비스의 실제 출시·정책·사고 (개인의 AI 활용기는 해당 안 됨)
     • 프로덕트 그로스 / 비즈니스 인사이트 (마케팅은 그로스 관점인 것만)
     • 사회적으로 주목할 만한 테크/비즈니스 이슈 (보안 사고, 규제, 업계 인물의 발언)
   - **디자인 슬롯: 본문 {ARTICLE_COUNT}개 중 {DESIGN_MIN}개는 디자인 기사나 좋은 글** (design: true 로 표시). 여기에 해당하는 것:
     • 실제 디자인 결과물·결정 — 브랜드·BI·서체·아이콘·워드마크·UI 리디자인, 디자인 시스템 공개, 패키지·공간·인쇄물 디자인 (빅테크·국내외 브랜드 모두)
     • 기업의 UX 개선 케이스 스터디 (무엇을 왜 어떻게 바꿨고 결과가 어땠는지)
     • 디자이너·메이커가 쓴 좋은 글 — 구체 사례가 중심인 디자인·프로덕트 에세이 (예: "디자인은 타협이다", "바이브 코딩 시대, 미감은 왜 더 비싸졌을까")
     • 해당 안 됨: 개인의 'AI로 디자인해본' 작업기·하네스 구축기, "~의 징후 N가지" 체크리스트, "디자인에 미래가 있을까"류 추상 전망
     • 독자가 직접 넣은 디자인 글 예: 29CM 서체, 애플 뮤직 워드마크, MS 코파일럿 아이콘, 미국 새 여권 디자인
3. 피하기 — 독자가 검수에서 반복해서 빼버린 유형이에요:
   - **카카오 관련 소식 전부** (카카오·카카오톡·카카오뱅크·카카오페이·카나나·다음 등 카카오 계열). 독자가 카카오 크루라 자사 소식은 다루지 않아요
   - 투자 유치·펀딩 라운드 소식 (조달 금액·밸류에이션이 핵심인 기사)
   - 개인·팀의 'AI로 일해본' 경험담: "N일간 ~해보기", "~ 제작기", "나만의 ~ 만들기", "AI와 함께 ~한 기록", 워크플로우·하네스 구축기, "요즘 디자이너가 AI로 일하는 법"
   - 작은 회사의 리브랜딩·BI 교체·캐릭터 발표 (빅테크 대표 제품의 디자인 변화는 예외 — 예: 애플 뮤직 워드마크)
   - "~에 미래가 있을까", "제대로 된 ~은 어떤 모습이어야 할까", "~의 징후 N가지" 같은 추상 전망·체크리스트형 글
   - 사용법 튜토리얼·팁 ("~로 반복 작업을 자동화하세요")
4. 같은 뉴스가 여러 후보로 잡히면 공식 발표(뉴스룸·블로그 원문)를 2차 보도보다 우선하고, 하나만 고르세요.
   디자인 슬롯 후보는 designcompass.org·uxdesign.cc·brunch.co.kr·서핏(UI/UX) 쪽에 많아요.
5. 다양한 관점·주제가 섞이게 — 비슷한 주제끼리 몰리지 않도록.
6. **반드시 아래 후보 목록 안에서만** 고르세요. 목록에 없는 URL 을 만들어내지 마세요.
7. 출처에 "(web)" 이 붙은 후보는 웹 리서치로 직접 찾은 1순위 후보예요. 같은 값이면 이쪽을 먼저 쓰고,
   피드·서핏 후보는 웹 후보가 못 채운 축(국내 서비스, 케이스 스터디 등)을 보조로 메우는 데 쓰세요.

## 독자가 검수에서 직접 골라 넣은 기사 (최근순 — 이런 결을 고르세요)
{liked_text}

## 독자가 검수에서 빼버린 기사 (최근순 — 이런 결은 고르지 마세요. 같은 사건의 다른 매체 보도도 제외)
{rejected_text}

두 목록을 비교해 보면 경향이 보여요: 회사·서비스가 실제로 한 일(출시·중단·정책·사고·발언)은 넣고, 개인 작업기·작은 브랜드 발표·추상론은 뺐어요.
빼버린 목록엔 같은 소식을 원문이나 더 나은 보도로 바꾸려고 뺀 것도 섞여 있어요. 개별 제목보다 경향을 보세요.

## 최근 {PROMPT_HISTORY_DAYS}일 이미 실린 기사 (같은 사건의 다른 매체 보도도 제외)
{past_text}

## 후보 기사 목록
{candidate_text}

## 요청
후보 중에서 서로 다른 기사 {select_count}개를 골라 URL 과 선정 이유(한 문장)를 주세요.
**독자가 넣을 가능성이 높은 순서대로** 나열하세요 — 앞의 {ARTICLE_COUNT}개가 본문이 되고, 그다음 {RESERVE_COUNT}개는 독자가 본문 기사를 빼고 싶을 때 바로 바꿔 넣는 예비 기사가 됩니다.
앞 {ARTICLE_COUNT}개 안에 design: true 가 {DESIGN_MIN}개 들어가게 하고, 예비 쪽에도 디자인 글 하나를 두면 좋아요.
kind 는 둘 중 하나예요 — news: 회사·서비스·기관이 실제로 한 일(출시·중단·정책·사고·발언·인수) / read: 읽을거리(에세이·케이스 스터디·디자인 결과물 소개·칼럼).
발행 순서는 코드가 정해요(뉴스가 앞, 읽을거리가 뒤). 디자인 슬롯은 보통 read 지만, 브랜드 로고 공개처럼 회사가 한 일이면 news 로 표시하세요.
(나머지는 중복 제거·차단 도메인 제외에 대비한 여유분입니다.)
**출처 다양성**: 같은 출처(사이트)에서 최대 2개까지만 — 이건 상한이지 목표가 아닙니다. 한 출처에서 2개를 채우려 하지 마세요.
"(via surfit)"는 전달 경로 표시일 뿐이라 출처 상한은 실제 도메인 기준으로 세세요. 서핏 경유 후보는 국내 큐레이션 플랫폼이 이미 골라 올린 글이라 요약이 짧아도 동등하게 고려하세요.
**최소 {ARTICLE_COUNT + RESERVE_COUNT}개(본문 {ARTICLE_COUNT} + 예비 {RESERVE_COUNT})는 꼭 채우세요.** 예비 자리는 본문보다 조금 덜 맞는 기사여도 괜찮아요 — 편집자가 고를 거리가 있는 게 더 중요해요.
그 뒤 여유분은 적합한 기사가 없으면 줄여도 돼요."""
    # 2026-12-06: "적합한 기사가 모자라면 더 적게" 문구만 있을 땐 주말 밤 후보가 얇은 날 모델이 9개만 줘서
    # (그중 1개는 목록 밖 URL) 예비 기사가 0개로 저장됐다. 본문+예비까지는 하한으로 못박는다.

    print(f"\n🤖 Claude API로 기사 선정 중... (후보 {min(len(candidates), MAX_PROMPT_CANDIDATES)}개)")

    response = _create(
        client,
        model=MODEL_SELECT,
        max_tokens=16000,  # 12개 선정 JSON ≈ 1.5K + thinking (Sonnet 5 실측 출력 평균 4.9K)
        output_config={"format": {"type": "json_schema", "schema": SELECT_SCHEMA}, **SELECT_EFFORT},
        messages=[{"role": "user", "content": prompt}],
    )
    _log_usage("기사 선정", response)
    if response.stop_reason == "max_tokens":
        print("❌ 응답이 max_tokens에서 잘렸습니다 — max_tokens를 올려야 합니다")
        sys.exit(1)
    if response.stop_reason == "refusal":
        print(f"❌ 모델이 요청을 거부했습니다: {response.stop_details}")
        sys.exit(1)
    text = next((b.text for b in response.content if b.type == "text"), None)
    if not text:
        print(f"❌ 응답에 text 블록이 없습니다 (stop_reason={response.stop_reason})")
        sys.exit(1)
    picks = json.loads(text)["articles"]

    articles = []
    for p in picks:
        cand = by_url.get(_normalize_url(p.get("url", "")))
        if not cand:
            print(f"  ⛔ 후보 목록에 없는 URL 제외: {p.get('url', '')[:90]}")
            continue
        print(f"  • {cand.get('title_hint', '')[:60]}  ← {p.get('reason', '')[:90]}")
        articles.append({
            "url": cand["url"],
            "title_ko": cand.get("title_hint", ""),  # 임시 — summarize_articles() 가 본문을 읽고 덮어쓴다
            "title_hint": cand.get("title_hint", ""),
            "summary_hint": cand.get("summary_hint", ""),
            "date_hint": cand.get("date_hint", ""),
            "image_hint": cand.get("image_hint", ""),
            "source": cand.get("source", ""),
            "select_reason": p.get("reason", ""),
            "design": bool(p.get("design")),
            "kind": "read" if p.get("kind") == "read" else "news",
        })

    print(f"✅ {len(articles)}개 기사 1차 선정")

    # 후처리: 같은 큐레이션 내 + 과거 중복 제거
    articles = dedup_articles(articles)
    print(f"✅ 중복 제거 후 {len(articles)}개")

    return ensure_design_slots(articles, "선정 직후")


def ensure_design_slots(articles, stage=""):
    """본문 범위(앞 ARTICLE_COUNT 개) 안에 design 기사가 DESIGN_MIN 개 이상 오도록 순서를 고친다.
    모자라면 뒤 순위의 가장 높은 디자인 기사를, 본문 범위의 가장 낮은 비디자인 기사 자리로 끌어올린다
    (밀려난 기사는 바로 뒤 = 예비 맨 앞으로). 디자인 기사가 아예 부족하면 있는 만큼만."""
    n = ARTICLE_COUNT
    arts = list(articles)
    have = sum(1 for a in arts[:n] if a.get("design"))
    moved = 0
    while have < DESIGN_MIN:
        donor = next((i for i in range(n, len(arts)) if arts[i].get("design")), None)
        slot = next((i for i in range(min(n, len(arts)) - 1, -1, -1) if not arts[i].get("design")), None)
        if donor is None or slot is None:
            break
        d = arts.pop(donor)
        bumped = arts.pop(slot)
        arts.insert(slot, d)
        arts.insert(n, bumped)
        have += 1
        moved += 1
    total = sum(1 for a in arts if a.get("design"))
    print(f"🎨 디자인 슬롯({stage}): 본문 {have}/{DESIGN_MIN}개"
          + (f" — 뒤 순위에서 {moved}개 끌어올림" if moved else "")
          + (f" ⚠️ 후보 중 디자인 기사가 {total}개뿐" if have < DESIGN_MIN else ""))
    return arts


# ─── URL 정규화·중복 제거 헬퍼 ────────────────────────────────
def _normalize_url(u):
    """URL 정규화: 비교용. 프로토콜·쿼리·프래그먼트 무시, 트레일링 슬래시 제거."""
    if not u:
        return ""
    u = u.strip().lower()
    u = re.sub(r'^https?://', '', u)
    u = re.sub(r'^www\.', '', u)
    u = re.split(r'[?#]', u, 1)[0]
    return u.rstrip('/')


def resolve_final_url(url, timeout=8):
    """리다이렉트(서핏 link 등)를 따라가 최종 URL 반환. 실패 시 원본 반환."""
    try:
        r = requests.head(url, headers=HEADERS, timeout=timeout, allow_redirects=True)
        if r.url:
            return r.url
        # 일부 서버는 HEAD 미지원 → GET 으로 재시도
        r = requests.get(url, headers=HEADERS, timeout=timeout, allow_redirects=True, stream=True)
        return r.url or url
    except Exception:
        return url


def _is_placeholder_article(art):
    """LLM이 기사를 채우지 못해 넣은 메타/placeholder 항목인지 판별.
    (예: 제목에 '(재선정 제외 — 중복)', 요약에 '중복 기사 제외.' 같은 표현)"""
    text = ((art.get("title_ko") or "") + " " + (art.get("one_line") or "")).lower()
    markers = ["재선정 제외", "중복으로 제외", "중복 기사 제외",
               "(중복)", "— 중복", "duplicate", "placeholder"]
    return any(m in text for m in markers)


def _normalize_title(t):
    """제목 비교용 정규화 — 소문자, 따옴표·괄호·구두점·공백 제거.
    2026-09-09: 교체로 버려진 "모든 글에 AI를 쓰면서도 'AI 슬롭'을 피하는 방법"이 곧은 따옴표(')와
    둥근 따옴표(‘’) 차이로 정확 일치에 안 걸려 다음날 다시 뽑혔다."""
    t = (t or "").lower()
    return re.sub(r"[\s'\"‘’“”「」『』\[\]()（）…·\-—–:,.!?]+", "", t)


def dedup_articles(articles):
    """placeholder/메타 항목 + 같은 큐레이션 내 중복(self) + 과거 큐레이션
    중복을 모두 제거. URL(정규화)·제목(소문자) 양쪽 기준."""
    past_link_set = {_normalize_url(l) for l in past_links if l}
    past_title_set = {_normalize_title(t) for t in past_titles}

    seen_urls = set()
    seen_titles = set()
    result = []
    for art in articles:
        url_norm = _normalize_url(art.get("url", ""))
        title_norm = _normalize_title(art.get("title_ko"))
        label = art.get("title_ko") or art.get("url") or "(제목 없음)"

        if _is_placeholder_article(art):
            print(f"  ⛔ placeholder/메타 항목 제거: {label}")
            continue
        if url_norm and url_norm in seen_urls:
            print(f"  ⛔ 동일 큐레이션 내 중복 URL 제거: {label}")
            continue
        if title_norm and title_norm in seen_titles:
            print(f"  ⛔ 동일 큐레이션 내 중복 제목 제거: {label}")
            continue
        if url_norm and url_norm in past_link_set:
            print(f"  ⛔ 과거 큐레이션 중복 URL 제거: {label}")
            continue
        if title_norm and title_norm in past_title_set:
            print(f"  ⛔ 과거 큐레이션 중복 제목 제거: {label}")
            continue

        if url_norm:
            seen_urls.add(url_norm)
        if title_norm:
            seen_titles.add(title_norm)
        result.append(art)

    removed = len(articles) - len(result)
    if removed:
        print(f"  → 중복 {removed}건 제거, 최종 {len(result)}개")
    return result


# ─── 각 기사 상세 읽기 + 썸네일 ───────────────────────────────
def enrich_articles(articles, target_count=None):
    """각 기사의 원문을 읽고 내용 보강 + 썸네일 다운로드.
    target_count 지정 시 차단 도메인을 건너뛰며 그 개수만큼 채워지면 멈춤
    (앞 단계에서 여유분을 받아두면 차단·중복 제거 후에도 정확히 채울 수 있음)."""
    enriched = []
    thumb_success = []
    thumb_fail = []

    for art in articles:
        if target_count is not None and len(enriched) >= target_count:
            break
        url = art["url"]
        # 서핏 등 리다이렉트 링크는 실제 기사 URL로 해석 — 차단 판정·썸네일 referer에 사용.
        # (referer가 서핏 URL이면 designcompass 등의 hotlink 차단에 걸려 썸네일 실패)
        final_url = resolve_final_url(url) if "surfit.io/link/" in url else url
        final_netloc = urlparse(final_url).netloc.lower()
        if any(b in final_netloc for b in BLOCKED_DOMAINS):
            print(f"\n⛔ 차단 도메인 기사 제외: {final_url}")
            continue

        num = len(enriched) + 1
        print(f"\n📖 기사 {num}: {art['title_ko']}")
        print(f"   URL: {url}")

        # 페이지 접근 시도
        html = fetch_page(url)
        # 발행일 검증 — 웹 발굴이 "날짜 미상"으로 가져온 옛 기사를 막는다 (2026-10-14: 2018년 이니스프리 BI 기사가
        # 본문 예비로 들어와 리체가 교체로 넣을 뻔했다). 페이지에 발행일이 있고 2주보다 오래됐으면 건너뛴다.
        pub = page_published_date(html)
        if pub and pub < TODAY - datetime.timedelta(days=FEED_WINDOW_DAYS):
            print(f"\n⛔ 오래된 기사 제외 (발행 {pub}): {art.get('title_ko', '')[:50]} — {url[:80]}")
            continue
        # og:image 추출·다운로드는 실제 기사 URL(final_url) 기준. 못 얻으면 피드 이미지 → Medium 피드 폴백.
        thumb_b64 = find_thumbnail(url, html, referer=final_url, image_hint=art.get("image_hint", ""))

        if thumb_b64:
            thumb_success.append(num)
            print(f"   ✅ 썸네일 임베드 성공")
        else:
            thumb_fail.append(num)
            print(f"   ❌ 썸네일 다운로드 실패")

        enriched.append({
            **art,
            "thumbnail_b64": thumb_b64,
            "article_num": num,
            "final_url": final_url,
            "_html": html,  # summarize_articles() 가 본문 추출에 재사용 (페이지 두 번 안 가져오게)
        })

    print(f"\n📊 썸네일 결과:")
    print(f"   성공: {thumb_success}")
    print(f"   실패: {thumb_fail}")

    return enriched


# ─── HTML 생성 ────────────────────────────────────────────────
def calculate_reading_time(articles):
    """전체 기사 텍스트 기반 읽기 시간 추정 (한국어 ~700자/분)"""
    total = 0
    for art in articles:
        for k in ('title_ko', 'one_line', 'summary_1', 'summary_2', 'summary_3'):
            total += len(art.get(k, '') or '')
    return max(1, round(total / 700))


def _read_recent_intros(today, n=7):
    """최근 n일치 다이제스트 폴더에서 인트로 텍스트 추출 (오늘 제외).
    LLM에 anti-reference로 제공해 같은 톤·구조 반복을 회피하기 위함."""
    pattern = re.compile(
        r'<section[^>]*data-static-intro[^>]*>.*?<p class="digest-summary">([^<]+)</p>',
        re.DOTALL,
    )
    intros = []
    for delta in range(1, 31):  # 주말·공휴일로 빈 폴더 가능 → 최대 30일 거슬러가며 n개 수집
        d = today - datetime.timedelta(days=delta)
        path = f"{d.strftime('%Y-%m-%d')}/index.html"
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding='utf-8') as f:
                m = pattern.search(f.read())
            if m:
                intros.append(m.group(1).strip())
        except Exception:
            continue
        if len(intros) >= n:
            break
    return intros


INTRO_SCHEMA = {
    "type": "object",
    "properties": {
        "intro": {"type": "string", "description": "인트로 한 단락 (150~200자, 2~3문장)"},
        "headlines": {
            "type": "array",
            "items": {"type": "string"},
            "description": "기사별 헤드라인 (입력 기사 순서와 같은 길이·순서, 각 25~40자 구체적 사건 단문)",
        },
        "lead_num": {"type": "integer", "description": "훅이 가장 센 기사 번호 (1부터)"},
    },
    "required": ["intro", "headlines", "lead_num"],
    "additionalProperties": False,
}


def generate_intro(articles, lead_fixed=False, avoid_so_whats=None):
    """오늘 기사들을 보고 인트로 한 단락 + 기사별 헤드라인 + 리드 기사 번호 생성 (Claude, 호출 1회).
    반환: (intro, headlines, lead_num).
    - headlines 는 기사마다 하나씩(입력 순서). 아지트 글 제목은 **항상 1번 기사의 헤드라인**을 쓴다 —
      리체가 트리거에서 순서를 바꾸면 제목이 따라가고, 기사 교체로 새 기사가 오면 이 호출이 다시 돈다.
      49건 클랩 분석(2026-09-09): 상위 글은 전부 첫 문장이 '구체적 사건 하나를 단문으로'였다.
    - lead_num 은 훅이 가장 센 기사. 새 큐레이션에서만 generate_html() 이 그 기사를 1번으로 올린다.
    - lead_fixed=True 면 1번을 리드로 못 박는다 — 리체가 순서를 바꿔 고른 1번으로 인트로를 시작하게.
    - avoid_so_whats: 이미 있는 기사별 so-what. 아지트에선 인트로 바로 아래 붙어서, 같은 문장을 되풀이하면
      중복으로 읽힌다(2026-09-30 Opus 5.5 테스트에서 1번 so-what 이 인트로를 거의 그대로 반복).
    실패 시 ([], None) — agit-post 가 1번 제목 → 날짜 제목으로 폴백."""
    client = _client()
    article_text = ""
    for i, art in enumerate(articles, 1):
        article_text += f"{i}. [{art.get('title_ko','')}]\n"
        article_text += f"   한 줄: {art.get('one_line','')}\n"
        for k in ('summary_1', 'summary_2', 'summary_3'):
            if art.get(k):
                article_text += f"   - {art[k]}\n"
        article_text += "\n"

    # Anti-reference: 최근 인트로들을 같이 보여줘 패턴 회피 유도
    recent_intros = _read_recent_intros(TODAY, n=7)
    recent_block = ""
    if recent_intros:
        recent_block = "\n[최근 7일 인트로 — 아래와 다른 톤·구조·어휘로 쓰세요. 같은 패턴 반복 절대 금지]\n"
        for i, intro in enumerate(recent_intros, 1):
            recent_block += f"  {i}. {intro}\n"
        recent_block += "\n"

    so_what_block = ""
    if avoid_so_whats:
        so_what_block = "\n[기사별 so-what — 독자가 인트로 바로 아래에서 읽어요. 이 문장·표현·수치를 인트로에서 되풀이하지 마세요]\n"
        for i, sw in enumerate(avoid_so_whats, 1):
            so_what_block += f"  {i}. {sw}\n"
        so_what_block += "\n"

    if lead_fixed:
        lead_block = ("리드(lead_num): 편집자가 **1번 기사를 리드로 확정**했어요. lead_num 은 1로 답하고, "
                      "인트로 첫 문장은 반드시 1번 기사의 사건으로 시작하세요.")
    else:
        news_count = sum(1 for a in articles if a.get("kind") != "read")
        news_hint = (f" 1~{news_count}번이 뉴스, 그 뒤는 읽을거리예요. 리드는 **뉴스 중에서만** 고르세요."
                     if 0 < news_count < len(articles) else "")
        lead_block = ("리드(lead_num): 그날 **가장 큰 사건** 하나 — 그 기사 번호(1부터). 영향 범위가 넓고 많은 독자가 "
                      "이미 들었거나 들어야 할 뉴스(빅테크 출시·정책 변화·대형 사고·국내 서비스의 큰 결정)를 고르세요. "
                      "재미있거나 의외인 것이 아니라 그날의 머리기사감이어야 해요." + news_hint)

    prompt = f"""당신은 트렌드림이라는 프로덕트·기술 아티클 다이제스트의 큐레이터입니다.
독자는 대부분 프로덕트 디자이너·메이커·기획자예요. 아래는 오늘 최종 선정된 기사 {len(articles)}개와 각 요약입니다.

{article_text}{recent_block}{so_what_block}이 기사들을 훑어본 독자가 "아, 지금 이걸 왜 봐야 하는지" 감을 잡게 하는 인트로 한 단락을 써주세요.
단순히 오늘 뭐가 실렸는지 나열하는 게 아니라, **당신이 {len(articles)}개를 다 읽고 직접 사고한 결과**를 담아야 합니다.

핵심 관점 — "왜 지금 중요한가(so-what)":
- 오늘 기사들 사이에서 지금 업계가 어디로 움직이는지, 왜 이 주제들이 지금 동시에 부상했는지를 짚어주세요
- 표면 요약이 아니라 **한 겹 아래의 의미** — 이 변화가 프로덕트를 만드는 사람에게 어떤 신호인지
- 억지로 8개를 하나로 꿰지 마세요. 관통하는 맥이 있으면 짚고, 없으면 가장 중요한 1~2개 축으로 묶어 "지금 주목할 지점"을 제시
- **오늘의 큰 축에 맞지 않는 기사는 인트로에서 과감히 빼세요.** 8개를 다 넣으려다 산만해지는 것보다, 핵심 축에 드는 2개만 밀도 있게 다루는 게 훨씬 좋아요. 나머지는 독자가 기사 목록에서 직접 발견하면 됩니다

기사별 헤드라인(headlines) — 그 기사가 1번에 놓이면 아지트 글의 제목으로 쓰입니다. 기사 수({len(articles)})와 같은 개수를 같은 순서로:
- 각각 **그 기사의 가장 구체적이고 의외인 사건 하나**를 25~40자 평서문 단문으로. 회사·제품·행위가 들어가야 함
- 추상어("시대", "흐름", "경계", "재편") 금지, 물음표·이모지·"오늘의" 금지, 두 사건을 접속사로 잇지 말 것
- 좋은 예: "메타가 8년 쌓은 디자인 시스템을 버렸다", "오픈AI가 텍스트 대화 제한을 없앴다", "테트리스는 공정하게 느껴지려고 확률을 조작했다"
- 나쁜 예: "AI 시대, 디자이너의 역할이 바뀌고 있다", "플랫폼 경쟁의 새로운 국면"

{lead_block}

인트로(intro) 형식:
- **첫 문장은 구체적 사건으로 시작** (리드 기사의 사건이면 가장 좋음) — 추상 명제("~하는 시대예요")로 시작하지 마세요
- **150~200자, 2~3문장**, 친근한 "~요" 톤. 이 범위를 넘기지 마세요 — 짧고 밀도 높은 게 목표예요
- 구체 사례 2개를 실제 기사에서 인용하되, 각 사례에 **"그래서 지금 왜 의미 있는지" 맥락**을 붙일 것
- **한 문장에 사례를 2개 이상 접속사로 이어붙이지 마세요** ("A하고, B하고, C한 건…" 금지). 사례는 문장을 끊어서 나눠 담고, 각 문장은 짧게
- 각 사례는 **단독 문장으로도 의미가 통해야 함** — 인물·기관·행위·맥락(왜/어떤 의미)이 한 문장 안에 같이 들어가야 함
  · 나쁜 예: "젠슨 황은 베이징에서 타이베이까지 열흘 만에 완주했어요" — 누가 왜 무엇을 했는지 빠짐
  · 좋은 예: "엔비디아 젠슨 황이 미·중·대만을 잇는 열흘 일정을 소화한 건, AI 반도체 공급망의 정치적 무게가 그만큼 커졌다는 신호예요"

절대 쓰지 말 것 (진부한 메타 서사 / AI티 나는 표현):
- "경계를 허물다 / 지워가다 / 다시 그리다", "기술의 파고", "흐름이 옮겨가다", "조용히, 그러나 빠르게"
- "산업 전반을 재편", 막연한 "큰 흐름 / 관통하는 흐름"
- "오늘은 ~을 보여주는 기사들을 모았어요", "한눈에 볼 수 있는 기사들을 모았어요" 식 큐레이션 멘트형 마무리
- 기사 번호 언급, 과장 표현("놀라운", "혁명적인"), "오늘 트렌드림이 큐레이션한 N개의 기사예요" 식 제네릭

톤 다양성:
- "최근 7일 인트로"와 **다른 구조·다른 어휘·다른 시작 문장**을 쓰세요. 매번 같은 틀(예: "오늘은 ~") 반복 금지

응답: intro · headlines · lead_num 세 필드 (다른 설명, 따옴표 등 없이)"""
    try:
        response = _create(
            client,
            model=MODEL_HEADLINE,
            max_tokens=4000,  # 인트로 + 헤드라인 8개 ≈ 700 + thinking
            output_config={"format": {"type": "json_schema", "schema": INTRO_SCHEMA}, **LOW_EFFORT},
            messages=[{"role": "user", "content": prompt}]
        )
        _log_usage("인트로·헤드라인", response)
        text = next((b.text for b in response.content if b.type == "text"), "")
        data = json.loads(text)
        intro = (data.get("intro") or "").strip()
        n = len(articles)
        headlines = [(h or "").strip() for h in (data.get("headlines") or [])][:n]
        headlines += [""] * (n - len(headlines))  # 개수가 모자라면 빈칸 → 제목 폴백
        lead_num = data.get("lead_num")
        if not isinstance(lead_num, int) or not (1 <= lead_num <= n):
            lead_num = None
        for i, h in enumerate(headlines, 1):
            print(f"  {'★' if i == lead_num else ' '} {i}. {h or '(없음 → 제목 폴백)'}")
        return intro, headlines, lead_num
    except Exception as e:
        print(f"[WARN] intro generation failed: {e}")
        return f"오늘 트렌드림이 큐레이션한 {len(articles)}개의 기사를 모았어요.", [], None


def _so_what_fallback(articles):
    """so-what 생성 실패 시 기사별 폴백: one_line → (너무 짧으면) summary_1."""
    fallback = []
    for art in articles:
        fb = (art.get("one_line") or "").strip()
        if len(fb) < 12:  # 명사형 한 줄이 너무 짧으면 첫 불릿으로
            fb = (art.get("summary_1") or fb).strip()
        fallback.append(fb)
    return fallback


def generate_so_what(articles, intro=""):
    """각 기사별 1~2문장 압축 so-what 훅 생성 (아지트 본문 인라인용).
    아지트 피드에서 제목 아래 한 줄로 읽히는 게 목적 — one_line(너무 짧음)이나
    summary_1(너무 김) 대신, '왜 지금 의미 있는지'를 55~90자로 압축.
    intro 를 주면 인트로와 같은 문장을 되풀이하지 않게 한다 — 아지트에선 인트로 바로 아래 1번이 붙는다.
    실패·개수 불일치 시 기사별로 one_line→summary_1 순 폴백."""
    n = len(articles)
    fallback = _so_what_fallback(articles)

    article_text = ""
    for i, art in enumerate(articles, 1):
        article_text += f"{i}. 제목: {art.get('title_ko','')}\n"
        article_text += f"   한 줄: {art.get('one_line','')}\n"
        for k in ("summary_1", "summary_2", "summary_3"):
            if art.get(k):
                article_text += f"   - {art[k]}\n"
        article_text += "\n"

    intro_block = ""
    intro_rule = ""
    if intro:
        intro_block = f"[이 다이제스트의 인트로 — 독자가 so-what 보다 먼저 읽어요]\n{intro}\n\n"
        intro_rule = "\n- 인트로에 이미 나온 문장·표현·수치는 되풀이하지 말 것. 같은 기사를 다뤄도 인트로가 말하지 않은 다른 각도로."

    prompt = f"""아래는 트렌드림 다이제스트의 오늘 기사 {n}개예요. 독자는 프로덕트 디자이너·기획자·메이커입니다.
각 기사마다 아지트 피드에서 제목 바로 아래 한 줄로 보여줄 "so-what 훅"을 써주세요.

{article_text}{intro_block}규칙:
- 각 기사당 1~2문장, 55~90자. 친근한 "~요" 톤(해요체).
- 사실 나열이 아니라 "그래서 지금 왜 의미 있는지" 관점을 담되, 과장·클리셰("혁명적", "판을 바꾸다" 등) 금지.
- 첫 문장은 핵심 사실을 짧게, 이어서 그 의미·신호를 붙이는 구조 권장.
- 제목을 그대로 반복하지 말 것. 제목이 이미 위에 보이므로 훅은 '의미'에 집중.{intro_rule}

응답 형식: JSON 배열만 출력. 정확히 {n}개의 문자열. 다른 설명·따옴표·코드펜스 없이.
예: ["문장1", "문장2"]"""
    try:
        client = _client()
        response = _create(
            client,
            model=MODEL_SO_WHAT,
            max_tokens=3000,
            output_config=WRITE_EFFORT,
            messages=[{"role": "user", "content": prompt}],
        )
        _log_usage("so-what", response)
        # thinking 이 켜진 모델은 첫 블록이 ThinkingBlock 일 수 있다 → text 블록을 찾아 읽는다 (2026-09-09 실측)
        text = next((b.text for b in response.content if b.type == "text"), "").strip()
        # 혹시 코드펜스로 감싸 나오면 제거
        text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text, flags=re.DOTALL).strip()
        arr = json.loads(text)
        if isinstance(arr, list) and len(arr) == n:
            out = []
            for i, s in enumerate(arr):
                s = (str(s) if s is not None else "").strip()
                out.append(s if s else fallback[i])
            return out
        got = len(arr) if isinstance(arr, list) else "?"
        print(f"[WARN] so-what 개수 불일치 ({got} vs {n}) → 폴백")
    except Exception as e:
        print(f"[WARN] so-what generation failed: {e}")
    return fallback


RESERVE_EXTRAS_SCHEMA = {
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "headline": {"type": "string", "description": "25~40자 구체적 사건 단문"},
                    "so_what": {"type": "string", "description": "55~90자, 해요체 1~2문장"},
                },
                "required": ["headline", "so_what"],
                "additionalProperties": False,
            },
        }
    },
    "required": ["items"],
    "additionalProperties": False,
}


def generate_reserve_extras(reserves, intro=""):
    """예비 기사의 헤드라인·so-what 을 미리 쓴다(호출 1회). 트리거가 예비 기사를 본문에 끼울 때
    워크플로 없이 아지트 데이터까지 바로 채우려면 둘 다 있어야 한다 — 헤드라인은 그 기사가 1번에
    놓이면 아지트 글 제목이 되고, so-what 은 앞 5개 본문형 기사 아래 한 줄이 된다.
    규칙은 generate_intro()·generate_so_what() 과 같다. 실패하면 헤드라인은 빈칸(→ 제목 폴백),
    so-what 은 one_line 폴백."""
    n = len(reserves)
    fallback = [("", fb) for fb in _so_what_fallback(reserves)]
    if not n:
        return []
    article_text = ""
    for i, art in enumerate(reserves, 1):
        article_text += f"{i}. 제목: {art.get('title_ko','')}\n   한 줄: {art.get('one_line','')}\n"
        for k in ("summary_1", "summary_2", "summary_3"):
            if art.get(k):
                article_text += f"   - {art[k]}\n"
        article_text += "\n"
    intro_block = f"[이 다이제스트의 인트로 — 여기 나온 문장·표현은 되풀이하지 마세요]\n{intro}\n\n" if intro else ""
    prompt = f"""트렌드림 다이제스트(독자: 프로덕트 디자이너·기획자·메이커)의 예비 기사 {n}개예요.
편집자가 본문 기사 대신 바꿔 넣을 수 있게, 기사마다 헤드라인과 so-what 을 미리 써주세요.

{article_text}{intro_block}headline — 그 기사가 1번에 놓이면 아지트 글 제목이 돼요:
- 그 기사의 가장 구체적이고 의외인 사건 하나를 25~40자 평서문 단문으로. 회사·제품·행위가 들어가야 함
- 추상어("시대", "흐름", "경계", "재편") 금지, 물음표·이모지·"오늘의" 금지, 두 사건을 접속사로 잇지 말 것
- 좋은 예: "메타가 8년 쌓은 디자인 시스템을 버렸다", "오픈AI가 텍스트 대화 제한을 없앴다"

so_what — 아지트 피드에서 제목 바로 아래 한 줄:
- 1~2문장, 55~90자, 친근한 "~요" 톤(해요체)
- 사실 나열이 아니라 "그래서 지금 왜 의미 있는지". 과장·클리셰("혁명적", "판을 바꾸다") 금지
- 제목을 그대로 반복하지 말 것

items 는 정확히 {n}개, 위 기사 순서대로."""
    try:
        client = _client()
        response = _create(
            client,
            model=MODEL_HEADLINE,
            max_tokens=3000,
            output_config={"format": {"type": "json_schema", "schema": RESERVE_EXTRAS_SCHEMA}, **LOW_EFFORT},
            messages=[{"role": "user", "content": prompt}],
        )
        _log_usage("예비 기사 헤드라인·so-what", response)
        text = next((b.text for b in response.content if b.type == "text"), "")
        items = json.loads(text).get("items") or []
        out = []
        for i in range(n):
            it = items[i] if i < len(items) else {}
            out.append(((it.get("headline") or "").strip(),
                        (it.get("so_what") or "").strip() or fallback[i][1]))
        return out
    except Exception as e:
        print(f"[WARN] 예비 기사 헤드라인·so-what 생성 실패: {e}")
        return fallback


RESERVE_FILE = "reserve.json"


def write_reserves(reserves, out_dir, intro=""):
    """예비 기사를 {out_dir}/reserve.json + reserve-thumb-K.ext 로 저장한다.
    트리거(편집 탭 '예비 기사로 바꾸기')가 이 파일만 읽어 카드 HTML·아지트 데이터·썸네일을
    바로 바꿔 끼운다. 썸네일은 트리거가 같은 blob 을 thumb-N.ext 로 가리키게 해서 복사 없이 옮긴다.
    다이제스트 HTML 에는 넣지 않는다 — load_past_articles() 가 HTML 제목을 '이미 실린 기사'로
    읽어서, 안 쓴 예비 기사가 다음 큐레이션에서 막히게 된다."""
    for old in glob.glob(os.path.join(out_dir, "reserve-thumb-*")):
        try:
            os.remove(old)
        except OSError:
            pass
    extras = generate_reserve_extras(reserves, intro) if reserves else []
    items = []
    for k, (art, (headline, so_what)) in enumerate(zip(reserves, extras), 1):
        b64 = art.get("thumbnail_b64")
        thumb = None
        ext = _thumb_ext(b64) if b64 and not b64.startswith("data:video/") else None
        m = re.match(r"data:[^;]+;base64,(.*)$", b64 or "", re.DOTALL)
        if ext and m:
            try:
                data = base64.b64decode(m.group(1))
                thumb = f"reserve-thumb-{k}.{ext}"
                with open(os.path.join(out_dir, thumb), "wb") as f:
                    f.write(data)
            except Exception as e:
                print(f"[WARN] 예비 기사 {k} 썸네일 저장 실패: {e}")
                thumb = None
        url = art.get("url", "")
        items.append({
            "title_ko": art.get("title_ko", ""),
            "one_line": art.get("one_line", ""),
            "summary_1": art.get("summary_1", ""),
            "summary_2": art.get("summary_2", ""),
            "summary_3": art.get("summary_3", ""),
            "url": url,
            "link": art.get("final_url") or url,
            "source": art.get("source", ""),
            "select_reason": art.get("select_reason", ""),
            "headline": headline,
            "so_what": so_what,
            "thumb": thumb,
        })
        print(f"  🅁 예비 {k}. {art.get('title_ko', '')[:50]}")
    with open(os.path.join(out_dir, RESERVE_FILE), "w", encoding="utf-8") as f:
        json.dump({"date": TODAY.isoformat(), "reserves": items}, f, ensure_ascii=False, indent=2)
    print(f"💾 예비 기사 {len(items)}개 저장: {out_dir}/{RESERVE_FILE}")


def _thumb_ext(b64):
    """base64 data URL에서 이미지 확장자 추출 (jpeg→jpg). 이미지가 아니면 None."""
    m = re.match(r"data:image/([a-zA-Z0-9.+-]+);base64,", b64 or "")
    if not m:
        return None
    sub = m.group(1).lower()
    return {"jpeg": "jpg", "svg+xml": "svg"}.get(sub, sub)


_THUMB_MIME = {"jpg": "jpeg", "jpeg": "jpeg", "png": "png", "webp": "webp", "gif": "gif", "svg": "svg+xml"}


def _thumb_file_to_b64(src, archive_dir):
    """HTML 의 <img src="thumb-N.ext"> 파일 참조를 읽어 base64 data URL 로 복원.
    교체(REPLACE) 흐름은 기존 기사 썸네일을 thumbnail_b64 로 들고 다니다가
    write_thumbnails() 로 다시 파일에 쓰므로, 파일 참조 HTML 도 같은 형태로 맞춘다.
    루트 미러는 'YYYY-MM-DD/thumb-N.ext' 로 날짜가 붙어 있어 basename 만 쓴다."""
    name = os.path.basename(src.split("?")[0])
    ext = name.rsplit(".", 1)[-1].lower() if "." in name else ""
    mime = _THUMB_MIME.get(ext)
    if not name.startswith("thumb-") or not mime:
        return None
    path = os.path.join(archive_dir, name)
    try:
        with open(path, "rb") as f:
            return f"data:image/{mime};base64," + base64.b64encode(f.read()).decode("utf-8")
    except OSError as e:
        print(f"[WARN] 썸네일 파일 읽기 실패: {path} → {e}")
        return None


def root_mirror_html(html, date_dir):
    """날짜 폴더 HTML → 루트 미러 HTML. 썸네일 상대 경로(thumb-N.ext)에 날짜 폴더를 붙인다.
    trigger.html(썸네일 교체)·repurpose.yml(폴더 이동)도 같은 규칙으로 루트를 다룬다."""
    return re.sub(r'(class="article-image"[^>]*src=")(thumb-\d+\.[a-z0-9]+)"',
                  lambda m: f'{m.group(1)}{date_dir}/{m.group(2)}"', html)


def write_thumbnails(articles, out_dir):
    """base64 썸네일을 out_dir/thumb-{num}.{ext} 파일로 저장 (아지트 본문 인라인용).
    base64는 아지트 본문에 못 넣으므로, GitHub Pages가 서빙할 실제 이미지 파일이 필요.
    비디오·무썸네일 기사는 건너뜀 (아지트 본문에서 이미지 라인 생략).

    쓰기 전에 같은 번호의 다른 확장자 파일을 지운다. 썸네일·기사 교체로 확장자가
    바뀌면(jpg→webp) 이전 파일이 폴더에 남는데, HTML·아지트 발행 모두 정확한
    파일명을 참조하므로 표시는 안 깨져 조용히 누적된다 (2026-08-14 발견:
    12개 날짜에 24개 잔여). 인자는 항상 그 날짜의 전체 기사 집합이다."""
    written = []
    for art in articles:
        b64 = art.get("thumbnail_b64")
        ext = None
        if b64 and not b64.startswith("data:video/"):
            ext = _thumb_ext(b64)

        # 이 번호의 기존 파일 중 지금 쓸 것만 남기고 정리
        num = art.get("article_num")
        if num is not None:
            keep = f"thumb-{num}.{ext}" if ext else None
            for old in glob.glob(os.path.join(out_dir, f"thumb-{num}.*")):
                if os.path.basename(old) == keep:
                    continue
                try:
                    os.remove(old)
                    print(f"   🧹 잔여 썸네일 제거: {old}")
                except OSError as e:
                    print(f"[WARN] 잔여 썸네일 제거 실패 ({old}): {e}")

        if not ext:
            continue
        m = re.match(r"data:[^;]+;base64,(.*)$", b64, re.DOTALL)
        if not m:
            continue
        try:
            data = base64.b64decode(m.group(1))
        except Exception as e:
            print(f"[WARN] 썸네일 디코드 실패 (기사 {art.get('article_num')}): {e}")
            continue
        fn = os.path.join(out_dir, f"thumb-{art['article_num']}.{ext}")
        with open(fn, "wb") as f:
            f.write(data)
        written.append(fn)
    if written:
        print(f"🖼️  썸네일 파일 {len(written)}개 저장: {out_dir}/thumb-*")
    return written


def apply_order_rules(articles):
    """최초 큐레이션의 기사 순서 규칙 (2026-10-15 리체 지시 "순서에 규칙이 있으면 좋겠다").
    9~10월 28일치의 최초 순서 vs 리체가 손본 최종 순서를 비교해 뽑은 규칙:
      · 앞 5개(아지트 본문형) = 뉴스, 뒤 3개(아지트 링크형) = 읽을거리(에세이·케이스 스터디·디자인 글)
        — 읽을거리 31건 중 23건이 최종 6~8번이었다.
      · 1번 = 그날 가장 큰 사건 (generate_intro 의 lead_num, 뉴스 중에서만 고른다) — 모델이 '훅의 세기'로
        고른 1번은 28일 중 19일 밀려났고, 최종 1번은 22일이 빅테크·국내 뉴스였다.
      · 같은 묶음 안에서는 선정 순서(독자가 넣을 가능성 높은 순)를 유지한다.
    교체 모드에선 호출하지 않는다 — 리체가 잡은 순서를 존중한다."""
    news = [a for a in articles if a.get("kind") != "read"]
    reads = [a for a in articles if a.get("kind") == "read"]
    ordered = news + reads
    for i, a in enumerate(ordered, 1):
        a["article_num"] = i
    print(f"🗂  순서 규칙: 뉴스 {len(news)}개 앞 · 읽을거리 {len(reads)}개 뒤"
          + (f" ⚠️ 읽을거리가 {len(reads)}개라 본문 자리(5번)까지 들어감" if len(reads) > 3 else ""))
    return ordered


def generate_html(articles):
    """확정된 템플릿으로 HTML 생성"""

    # 새 큐레이션은 순서 규칙(뉴스 앞·읽을거리 뒤)을 먼저 적용한다. 교체·인트로 다시 쓰기는 기존 순서 유지.
    if not REPLACEMENTS and not (REFRESH_INTRO or REFRESH_SO_WHAT):
        ordered = apply_order_rules(articles)
        articles[:] = ordered

    # AI 인트로 + 기사별 헤드라인 + 읽기 시간
    intro_text, headlines, lead_num = generate_intro(articles)
    for art, h in zip(articles, headlines):
        art["headline"] = h
    # 새 큐레이션에서만 그날 가장 큰 사건(뉴스 중)을 1번으로 올린다 — 아지트 글 제목이 1번 헤드라인이라
    # 제목·인트로·첫 카드가 한 이야기가 되게. 교체 모드는 리체가 잡은 순서를 존중한다.
    # (articles 를 제자리에서 바꾼다 — 뒤따르는 write_thumbnails() 가 새 번호로 파일을 쓴다)
    if lead_num and not REPLACEMENTS and 1 <= lead_num <= len(articles):
        lead = articles.pop(lead_num - 1)
        articles.insert(0, lead)
        for i, art in enumerate(articles, 1):
            art["article_num"] = i
        print(f"⭐ 리드 기사를 1번으로: {lead.get('title_ko', '')[:50]}")
    reading_mins = calculate_reading_time(articles)
    intro_html = (
        f'<section class="digest-intro" data-static-intro>'
        f'<div class="digest-meta"><span>{len(articles)}개 기사</span><span>·</span><span>약 {reading_mins}분 읽기</span></div>'
        f'<p class="digest-summary">{intro_text}</p>'
        f'</section>'
    )

    # 아지트 발행용 데이터 블록 — agit-post.yml이 이 JSON만 읽어 본문(v3 포맷)을 조립.
    # base64는 아지트 본문에 못 넣으므로 썸네일은 파일명만 담고, 실제 파일은
    # write_thumbnails()가 날짜 폴더에 저장(GitHub Pages가 서빙).
    so_whats = generate_so_what(articles, intro=intro_text)
    agit_articles = []
    for idx, art in enumerate(articles):
        num = art["article_num"]
        url = art.get("url", "")
        link = art.get("final_url") or (
            resolve_final_url(url) if "surfit.io/link/" in url else url
        )
        b64 = art.get("thumbnail_b64")
        thumb = None
        if b64 and not b64.startswith("data:video/"):
            ext = _thumb_ext(b64)
            if ext:
                thumb = f"thumb-{num}.{ext}"
        agit_articles.append({
            "num": num,
            "title": art.get("title_ko", ""),
            "headline": art.get("headline") or "",  # 1번이면 아지트 글 제목. 비면 title 폴백
            "so_what": so_whats[idx] if idx < len(so_whats) else (art.get("one_line") or ""),
            "link": link,
            "thumb": thumb,
        })
    agit_data_script = (
        '<script id="agit-digest-data" type="application/json">'
        + json.dumps({"intro": intro_text, "articles": agit_articles}, ensure_ascii=False)
        + '</script>'
    )

    # 기사 카드 HTML 생성
    cards_html = ""
    for art in articles:
        num = f"{art['article_num']:02d}"

        # 썸네일 처리 — 이미지는 write_thumbnails() 가 같은 폴더에 쓰는 thumb-N.ext 파일을
        # 참조한다(base64 임베드 X). 페이지가 3.5MB→수십 KB 로 줄고, 검수 중 편집마다 수 MB
        # 블롭이 히스토리에 쌓이던 것도 멈춘다. 루트 미러는 main() 이 날짜 접두를 붙인다.
        # 비디오(mp4)는 파일로 안 쓰므로 인라인 유지(트리거 업로드로만 들어온다).
        if art.get("thumbnail_b64"):
            b64 = art["thumbnail_b64"]
            ext = None if b64.startswith("data:video/") else _thumb_ext(b64)
            # mp4/webm은 <video>로 — img에 video data URL 넣으면 크롬에서 깨진 이미지로 표시됨.
            if b64.startswith("data:video/"):
                img_html = f'<div class="image-frame"><video class="article-image" src="{b64}" autoplay muted loop playsinline preload="metadata"></video></div>'
            elif ext:
                img_html = f'<div class="image-frame"><img class="article-image" src="thumb-{art["article_num"]}.{ext}" alt="썸네일"></div>'
            else:
                img_html = f'<div class="image-frame"><img class="article-image" src="{b64}" alt="썸네일"></div>'
        else:
            img_html = '<div class="image-frame"><div class="no-thumb">썸네일 없음</div></div>'

        card = f"""<article class="article-item">
<div class="article-label">ARTICLE {num}</div>
<h2 class="article-title">{art['title_ko']}</h2>
<p class="article-summary">{art['one_line']}</p>
{img_html}
<div class="summary-label">SUMMARY</div>
<ul class="bullet-list">
<li class="bullet-item">{art['summary_1']}</li>
<li class="bullet-item">{art['summary_2']}</li>
<li class="bullet-item">{art['summary_3']}</li>
</ul>
<div class="link-label">LINK</div>
<div class="link-box"><a class="article-link" href="{art['url']}" target="_blank">{art['url']}</a></div>
</article>"""
        cards_html += card + "\n"

    total = len(articles)
    last_2col = total % 2 or 2
    last_3col = total % 3 or 3

    html = f"""<!DOCTYPE html><html lang="ko"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width, initial-scale=1.0, viewport-fit=cover"><meta name="theme-color" content="#ffffff" media="(prefers-color-scheme: light)"><meta name="theme-color" content="#1a1a1a" media="(prefers-color-scheme: dark)"><title>{DATE_DISPLAY} Trend Article Digest</title><style>
@import url('https://cdn.jsdelivr.net/gh/orioncactus/pretendard/dist/web/static/pretendard.css');
* {{ margin: 0; padding: 0; box-sizing: border-box; }}
:root {{
  --line:#ededed; --text:#191919; --text2:#333; --text3:#555; --text4:#888; --text5:#999;
  --surface:#fff; --page:#f0f0f0; --link-bg:rgba(10,115,220,0.08); --link-border:rgba(10,115,220,0.08); --link-text:#0A73DC;
  --img-bg:#fff; --cta-bg:#191919; --cta-text:#fff;
}}
@media (prefers-color-scheme:dark) {{
  :root {{
    --line:#2a2a2a; --text:#e8e8e8; --text2:#ccc; --text3:#aaa; --text4:#888; --text5:#777;
    --surface:#1a1a1a; --page:#111; --link-bg:rgba(60,140,240,0.12); --link-border:rgba(60,140,240,0.15); --link-text:#6ab0ff;
    --img-bg:#1a1a1a; --cta-bg:#e8e8e8; --cta-text:#111;
  }}
}}
html,body {{ width:100%; background:var(--surface); }}
body {{ font-family:'Pretendard',-apple-system,BlinkMacSystemFont,system-ui,sans-serif; color:var(--text); }}
.page {{ width:100%; background:#fff; }}
.card {{ width:100%; max-width:100%; background:var(--surface); border-radius:8px; }}
.header {{ padding:28px 20px 24px; border-bottom:1px solid var(--line); }}
.header h1 {{ font-size:clamp(24px,3vw,30px); font-weight:600; line-height:1.2; letter-spacing:-0.02em; }}
.header-meta {{ margin-top:14px; font-size:16px; color:var(--text4); font-weight:500; line-height:1.6; }}
.article-wrap {{ padding:0 20px 0; }}
.article-item {{ padding:24px 0 28px; border-bottom:1px solid var(--line); }}
.article-item:last-of-type {{ border-bottom:0; padding-bottom:20px; }}
.article-label {{ display:inline-block; margin-bottom:14px; padding:7px 10px; background:var(--surface); border:1px solid var(--line); border-radius:8px; font-size:10px; font-weight:700; letter-spacing:0.12em; text-transform:uppercase; color:var(--text5); }}
.article-title {{ font-size:clamp(24px,2.7vw,30px); font-weight:700; line-height:1.33; margin-bottom:10px; letter-spacing:-0.02em; word-break:keep-all; }}
.article-summary {{ font-size:clamp(15px,1.8vw,17px); font-weight:500; line-height:1.65; color:var(--text3); margin-bottom:18px; word-break:keep-all; }}
.image-frame {{ margin-bottom:18px; overflow:hidden; border:1px solid var(--line); border-radius:8px; background:var(--img-bg); }}
.article-image {{ width:100%; height:auto; display:block; background:var(--img-bg); border:0; border-radius:8px; object-fit:contain; object-position:center center; }}
.no-thumb {{ width:100%; aspect-ratio:16/10; display:flex; align-items:center; justify-content:center; background:var(--page); color:var(--text5); font-size:14px; }}
.summary-label, .link-label {{ font-size:11px; font-weight:700; letter-spacing:0.08em; text-transform:uppercase; color:var(--text5); margin-bottom:10px; }}
.bullet-list {{ list-style:none; display:grid; gap:10px; margin-bottom:18px; }}
.bullet-item {{ font-size:clamp(14px,1.8vw,16px); line-height:1.72; color:var(--text2); padding-left:16px; position:relative; word-break:keep-all; }}
.bullet-item::before {{ content:'·'; position:absolute; left:0; top:0; color:var(--text4); font-weight:700; }}
.link-box {{ display:block; padding:14px 16px; border:1px solid var(--link-border); border-radius:8px; background:var(--link-bg); }}
.article-link {{ display:block; font-size:14px; line-height:1.75; color:var(--link-text); text-decoration:none; word-break:break-all; }}
.article-link:hover {{ text-decoration:underline; }}
@media (max-width:767px) {{ .article-summary,.bullet-item{{font-size:17px;}} }}
@media (min-width:768px) {{
  html,body{{background:var(--page);}} .page{{background:var(--page);padding:28px;}}
  .card{{max-width:980px;margin:0 auto;border:1px solid var(--line);background:var(--surface);border-radius:8px;}}
  .header{{padding:40px 32px 32px;}} .article-wrap{{padding:0 32px 0;}} .article-item{{padding:28px 0 32px;}}
  .article-item:last-of-type{{padding-bottom:40px;}}
}}
@media (min-width:1200px) {{
  .page{{padding:36px;}}
  .card{{max-width:1320px;}}
  .header{{padding:48px 40px 36px;}}
  .article-wrap{{
    padding:0 40px 40px;
    display:grid;
    grid-template-columns:minmax(0,1fr) minmax(0,1fr);
    column-gap: 40px;
  }}
  .article-item{{ padding:28px 0 32px; }}
  /* 데스크탑에서 인트로가 카드 전체 폭으로 늘어나 한 줄이 지나치게 길어지는 것 방지.
     텍스트(.digest-summary)에만 폭을 제한해 행 길이를 읽기 좋게 줄인다.
     컨테이너(.digest-intro)와 하단 디바이더(border-bottom)는 전체 폭을 유지해
     아래 기사 행과 정렬되게 한다. */
  .digest-summary{{ max-width:900px; }}
}}
@media (min-width: 1200px) {{
  .image-frame {{ width: 100%; aspect-ratio: 16 / 10; overflow: hidden; border-radius: 8px; background: var(--img-bg); }}
  .image-frame .article-image {{ width: 100%; height: 100%; display: block; object-fit: cover; object-position: center center; }}
}}
@media (max-width: 1199px) {{
  .image-frame {{ aspect-ratio: auto; }}
  .image-frame .article-image {{ width: 100%; height: auto; display: block; object-fit: contain; object-position: center center; }}
}}
@media (min-width: 1200px) {{
  .article-item:nth-last-child(-n+{last_2col}) {{ border-bottom: none !important; padding-bottom: 0 !important; margin-bottom: 0 !important; }}
}}
@media (min-width: 1600px) {{
  .card {{ max-width: 1800px; }}
  .article-wrap {{ grid-template-columns: minmax(0,1fr) minmax(0,1fr) minmax(0,1fr); }}
  .article-item:nth-last-child(-n+{last_2col}) {{ border-bottom: 1px solid var(--line) !important; padding-bottom: 32px !important; margin-bottom: 0 !important; }}
  .article-item:nth-last-child(-n+{last_3col}) {{ border-bottom: none !important; padding-bottom: 0 !important; margin-bottom: 0 !important; }}
}}
.link-box a, .link-url, .article-link, .url-text {{
  display: block !important; width: 100% !important; min-width: 0 !important;
  overflow: hidden !important; white-space: nowrap !important; text-overflow: ellipsis !important;
}}
.agit-cta {{ margin: 0 20px; border-top: 1px solid var(--line); padding: 20px 0 28px; text-align: center; }}
.agit-cta-btn {{ display: flex; align-items: center; justify-content: center; width: 100%; height: 56px; background: var(--cta-bg); color: var(--cta-text) !important; border-radius: 8px; font-size: 15px; font-weight: 600; text-decoration: none; letter-spacing: -0.01em; }}
.agit-cta-btn:hover {{ opacity: 0.8; }}
@media (min-width: 768px) {{ .agit-cta {{ margin: 0 40px; padding: 40px 0 32px; }} .agit-cta-btn {{ display: inline-flex; width: auto; padding: 0 24px; }} }}
@media (min-width: 1200px) {{ .agit-cta {{ padding: 40px 0 36px; }} }}
</style></head><body><div class="page"><div class="card"><header class="header"><h1>{DATE_DISPLAY}</h1><div class="header-meta">Trend Article Digest</div></header><main class="article-wrap article-list">
{intro_html}
{agit_data_script}
{cards_html}
</main><div class="agit-cta"><a class="agit-cta-btn" href="https://kakao.agit.in/g/300044281/wall">트렌드림 아지트로 돌아가기</a></div></div></div></body></html>"""

    return html


# ─── 메인 실행 ────────────────────────────────────────────────
def _extract_meta(html_text):
    """HTML에서 og:title, og:description 등 메타 정보 추출"""
    meta = {}
    if not html_text:
        return meta
    try:
        soup = BeautifulSoup(html_text, "lxml")
        for tag in soup.find_all("meta"):
            prop = tag.get("property", "") or tag.get("name", "")
            content = tag.get("content", "")
            if prop in ("og:title", "og:description", "og:site_name",
                        "description", "title", "twitter:title", "twitter:description"):
                meta[prop] = content
        title_tag = soup.find("title")
        if title_tag and title_tag.string:
            meta["page_title"] = title_tag.string.strip()
    except Exception:
        pass
    return meta


def _extract_text(html_text, max_len=3000):
    """HTML에서 본문 텍스트 추출"""
    if not html_text:
        return ""
    soup = BeautifulSoup(html_text, "lxml")
    for tag in soup.find_all(["script", "style", "nav", "footer", "header", "noscript"]):
        tag.decompose()
    return soup.get_text(separator="\n", strip=True)[:max_len]


def summarize_single_article(url):
    """단일 기사를 Claude API로 요약"""
    client = _client()

    html = fetch_page(url)
    page_text = _extract_text(html)

    # 텍스트가 너무 짧으면 Playwright로 직접 재시도
    if len(page_text) < 300 and _pw_available():
        print(f"  ⚠️  추출 텍스트 {len(page_text)}자로 부족, Playwright로 직접 재시도")
        pw_html = fetch_page_playwright(url)
        pw_text = _extract_text(pw_html)
        if len(pw_text) > len(page_text):
            page_text = pw_text
            print(f"  ✅ Playwright로 {len(page_text)}자 추출 성공")
        else:
            print(f"  ⚠️  Playwright로도 텍스트 부족 ({len(pw_text)}자)")

    # 실제 브라우저까지 막혔다면 헤더가 아니라 러너 IP가 차단된 것 → 프록시로 우회.
    # 프록시 응답도 3000자로 잘라 넘기므로 프롬프트 토큰은 본문 확보 케이스와 같다.
    if len(page_text) < 300:
        proxy_text = _fetch_text_via_proxy(url)  # 이미 정리·3000자 컷된 평문
        if len(proxy_text) > len(page_text):
            page_text = proxy_text

    # 본문 추출 완전 실패 시: URL 메타데이터 기반 요약 시도
    content_available = len(page_text) >= 300
    if not content_available:
        print(f"  🔄 본문 접근 불가 → URL 메타데이터 기반 요약 시도")
        # og:title, og:description 등 메타 정보 추출
        meta_info = _extract_meta(html) if html else {}
        meta_block = ""
        if meta_info:
            meta_block = "\n".join(f"- {k}: {v}" for k, v in meta_info.items() if v)

        # 메타 정보도 없어도 Claude가 URL 기반으로 추론 시도
        if not meta_block:
            print(f"  ⚠️  메타 정보도 없음 → Claude URL 기반 추론 시도")

    if content_available:
        content_section = f"기사 본문:\n{page_text}"
    else:
        domain = urlparse(url).netloc
        path_keywords = urlparse(url).path.replace("/", " ").replace("-", " ").replace("_", " ").strip()
        content_section = f"""기사 본문을 직접 가져올 수 없었습니다.
아래 정보를 모두 활용하여 해당 기사의 내용을 최대한 정확하게 추론하여 요약해주세요.
반드시 모든 필드를 채워주세요. 빈 값은 허용되지 않습니다.

사이트: {domain}
URL 경로 키워드: {path_keywords}
메타 정보: {meta_block if meta_block else '(없음)'}
전체 URL: {url}

위 URL의 사이트 특성, URL 경로에 포함된 키워드, 메타 정보를 종합하여
이 기사가 어떤 내용인지 추론해주세요. 해당 사이트의 일반적인 콘텐츠 유형과
URL 구조에서 파악 가능한 주제를 근거로 작성해주세요."""

    prompt = f"""아래 기사를 트렌드림 뉴스레터 형식으로 정리해주세요.

기사 URL: {url}
{content_section}

결과는 지정된 JSON 형식(url · title_ko · one_line · summary_1~3)으로 답하세요.

## 한 줄 요약 규칙
- 20자 내외, 명사형 + 마침표
- ~해요, ~입니다, ~했다, ~한 것 사용 금지

## 3줄 요약 규칙
- 각 줄 약 100자 내외, 해요체
- "이 글은", "이 기사는" 등 메타 문장 금지
- 핵심 내용부터 바로 시작"""

    # 원문 제목·내용에 큰따옴표 등 특수문자가 있으면 모델이 직접 JSON 텍스트를 만들 때
    # 이스케이프를 놓쳐 파싱이 깨지는 사고가 있었음(예: byline.network 인용 제목).
    # 구조화 출력(output_config.format)은 API 가 유효한 JSON 을 보장하므로 이 문제가 원천적으로 없다.
    # (예전엔 tool_choice 로 도구 호출을 강제했는데 5.5 세대는 그걸 400 으로 거절한다 — 2026-09-30 전환)
    SUMMARY_SCHEMA = {
        "type": "object",
        "properties": {
            "url": {"type": "string"},
            "title_ko": {"type": "string", "description": "한국어 제목 (원문 의미 최대한 살려 번역)"},
            "one_line": {"type": "string", "description": "20자 내외 한 줄 요약. 명사형 + 마침표로 끝남"},
            "summary_1": {"type": "string", "description": "첫 번째 요약 (약 100자, 해요체)"},
            "summary_2": {"type": "string", "description": "두 번째 요약 (약 100자, 해요체)"},
            "summary_3": {"type": "string", "description": "세 번째 요약 (약 100자, 해요체)"},
        },
        "required": ["url", "title_ko", "one_line", "summary_1", "summary_2", "summary_3"],
        "additionalProperties": False,
    }

    # 최대 3회 시도 (응답이 없거나 빈 값 나오면 재시도)
    for attempt in range(3):
        response = _create(
            client,
            model=MODEL_WRITE,
            max_tokens=2048,  # 요약 JSON ≈ 500 + thinking
            output_config={"format": {"type": "json_schema", "schema": SUMMARY_SCHEMA}, **WRITE_EFFORT},
            messages=[{"role": "user", "content": prompt}],
        )
        _log_usage("단일 요약", response)
        if response.stop_reason == "max_tokens":  # 잘린 JSON 은 파싱이 깨진다
            print(f"  ⚠️  max_tokens 에서 잘림 (시도 {attempt + 1}/3)")
            continue
        text = next((b.text for b in response.content if getattr(b, "type", None) == "text"), None)
        if not text:
            print(f"  ⚠️  응답 없음 (시도 {attempt + 1}/3, stop_reason={response.stop_reason})")
            continue

        result = json.loads(text)
        result["url"] = result.get("url") or url

        # 필수 키 보정
        required_keys = ["url", "title_ko", "one_line", "summary_1", "summary_2", "summary_3"]
        for k in required_keys:
            if k not in result:
                result[k] = url if k == "url" else ""

        # 요약 품질 검증: 빈 값이나 너무 짧은 요약 체크
        summary_fields = ["title_ko", "one_line", "summary_1", "summary_2", "summary_3"]
        empty_fields = [k for k in summary_fields if len(result.get(k, "").strip()) < 5]
        if empty_fields and attempt < 2:
            print(f"  ⚠️  요약 품질 부족 (빈 필드: {empty_fields}) → 재시도")
            continue
        if empty_fields:
            print(f"  ⚠️  재시도 후에도 빈 필드: {empty_fields}")
            result["_needs_manual_patch"] = True
        if not content_available:
            # 본문 없이 추론한 경우 표시 (검수용)
            result["_inferred_from_url"] = True
        return result
    return None


def _article_text(url, html=None):
    """본문 텍스트 확보: 받아둔 HTML → Playwright → 프록시 순. summarize_single_article 와 같은 폴백."""
    if html is None:
        html = fetch_page(url)
    text = _extract_text(html)
    if len(text) < 300 and _pw_available():
        pw_text = _extract_text(fetch_page_playwright(url))
        if len(pw_text) > len(text):
            text = pw_text
    if len(text) < 300:
        proxy_text = _fetch_text_via_proxy(url)  # 이미 정리·3000자 컷된 평문
        if len(proxy_text) > len(text):
            text = proxy_text
    return text, html


def summarize_articles(articles):
    """선정된 기사들의 본문을 읽고 제목·한 줄·3줄 요약을 한 번의 호출로 쓴다.
    enrich_articles() 가 받아둔 HTML(_html) 을 재사용해 페이지를 두 번 가져오지 않는다.
    본문을 못 얻은 기사는 피드 요약·메타 정보로 대신하되 지어내지 말라고 못 박고,
    응답에서 빠진 기사는 summarize_single_article() 로 개별 보강한다."""
    if not articles:
        return articles
    client = _client()

    blocks = []
    for art in articles:
        text, html = _article_text(art["url"], art.pop("_html", None))
        if len(text) >= 300:
            body = f"본문(앞 {len(text)}자):\n{text}"
        else:
            meta = _extract_meta(html) if html else {}
            meta_block = "\n".join(f"- {k}: {v}" for k, v in meta.items() if v)
            body = ("본문을 가져올 수 없었습니다. 아래 정보로 추론해 쓰되, 확인되지 않은 구체 수치·인용은 만들지 마세요.\n"
                    + (f"메타:\n{meta_block}\n" if meta_block else ""))
            print(f"  ⚠️  기사 {art['article_num']} 본문 {len(text)}자 — 피드 요약·메타로 대체")
        blocks.append(
            f"### 기사 {art['article_num']}\nURL: {art['url']}\n"
            f"피드 제목: {art.get('title_hint', '')}\n"
            + (f"피드 요약: {art['summary_hint']}\n" if art.get("summary_hint") else "")
            + body
        )

    prompt = f"""아래 {len(articles)}개 기사 각각에 대해 한국어 제목과 요약을 써주세요. 독자는 프로덕트 디자이너·기획자·메이커입니다.
반드시 주어진 본문·정보에 근거해 쓰고, 본문에 없는 사실을 만들지 마세요. url 은 주어진 값을 그대로 돌려주세요.

## 형식 규칙
- title_ko: 원문 제목의 의미를 살린 한국어 제목 (이미 한국어면 다듬기만)
- one_line: 20자 내외 한 줄 요약. 명사형 + 마침표. ~해요, ~입니다, ~했다, ~한 것 사용 금지
- summary_1~3: 각 약 100자, 해요체(~해요, ~돼요, ~있어요, ~했어요, ~거예요). "이 글은", "이 기사는" 같은 메타 문장 금지. 핵심 내용부터 바로 시작. 현상 / 맥락 / 의미 순.

{chr(10).join(blocks)}"""

    print(f"\n✍️  본문 기반 제목·요약 생성 ({len(articles)}개)...")
    response = _create(
        client,
        model=MODEL_WRITE,
        max_tokens=12000,  # Sonnet 5 실측 출력 평균 3.2K
        output_config={"format": {"type": "json_schema", "schema": ARTICLES_SCHEMA}, **WRITE_EFFORT},
        messages=[{"role": "user", "content": prompt}],
    )
    _log_usage("본문 요약", response)
    if response.stop_reason == "max_tokens":
        print("❌ 요약 응답이 max_tokens에서 잘렸습니다 — max_tokens를 올려야 합니다")
        sys.exit(1)
    text = next((b.text for b in response.content if b.type == "text"), None)
    if not text:
        print(f"❌ 요약 응답에 text 블록이 없습니다 (stop_reason={response.stop_reason})")
        sys.exit(1)
    by_url = {_normalize_url(a.get("url", "")): a for a in json.loads(text)["articles"]}

    for art in articles:
        got = by_url.get(_normalize_url(art["url"]))
        if not got:
            print(f"  ⚠️  기사 {art['article_num']} 요약 응답 누락 — 개별 요약으로 보강")
            got = summarize_single_article(art["url"]) or {}
        for k in ("title_ko", "one_line", "summary_1", "summary_2", "summary_3"):
            if got.get(k):
                art[k] = got[k]
        print(f"  ✓ {art['article_num']}. {art.get('title_ko', '')[:60]}")
    return articles


def load_existing_articles():
    """오늘 날짜의 기존 HTML에서 기사 데이터를 추출.
    lxml/libxml2는 매우 큰 attribute(수십 MB base64 GIF 썸네일 등)를 잘라먹어
    src를 빈 문자열로 반환하는 케이스가 있다. 그래서 정규식 기반으로 추출 —
    img/video 양쪽의 article-image 모두 매칭하고 한계 없음."""
    archive_dir = "test" if TEST_MODE else TODAY.strftime("%Y-%m-%d")
    archive_path = f"{archive_dir}/index.html"
    if not os.path.exists(archive_path):
        print(f"❌ 기존 파일 없음: {archive_path} — 교체 모드는 기존 큐레이션이 필요합니다.")
        sys.exit(1)

    with open(archive_path, "r", encoding="utf-8") as f:
        content = f.read()

    articles = []
    block_re = re.compile(r'<article[^>]*class="article-item">.*?</article>', re.DOTALL)
    for block in block_re.findall(content):
        title_m   = re.search(r'class="article-title"[^>]*>([^<]+)', block)
        summary_m = re.search(r'class="article-summary"[^>]*>([^<]+)', block)
        bullets   = re.findall(r'class="bullet-item"[^>]*>([^<]+)', block)
        link_m    = re.search(r'class="article-link"[^>]*href="([^"]+)"', block)
        # img/video 양쪽 매칭. src 가 data:URL 이면 그대로, thumb-N.ext 파일 참조면 파일을 읽어
        # data:URL 로 복원 — 이후 흐름(교체·번호 재부여·write_thumbnails)은 base64 를 전제한다.
        thumb_m   = re.search(r'class="article-image"[^>]*src="([^"]+)"', block)
        thumb_src = thumb_m.group(1) if thumb_m else ""
        if thumb_src.startswith("data:"):
            thumb_b64 = thumb_src
        elif thumb_src:
            thumb_b64 = _thumb_file_to_b64(thumb_src, archive_dir)
        else:
            thumb_b64 = None
        articles.append({
            "title_ko":      title_m.group(1).strip()   if title_m   else "",
            "one_line":      summary_m.group(1).strip() if summary_m else "",
            "summary_1":     bullets[0].strip() if len(bullets) > 0 else "",
            "summary_2":     bullets[1].strip() if len(bullets) > 1 else "",
            "summary_3":     bullets[2].strip() if len(bullets) > 2 else "",
            "url":           link_m.group(1) if link_m else "",
            "thumbnail_b64": thumb_b64,
        })

    print(f"📂 기존 기사 {len(articles)}개 로드 완료")
    return articles


_INTRO_RE = re.compile(
    r'(<section[^>]*data-static-intro[^>]*>.*?<p class="digest-summary">)([^<]*)(</p>)', re.DOTALL)
_AGIT_DATA_RE = re.compile(
    r'(<script id="agit-digest-data" type="application/json">)(.*?)(</script>)', re.DOTALL)


def _agit_data(html):
    m = _AGIT_DATA_RE.search(html)
    return json.loads(m.group(2)) if m else None


def _replace_intro(html, new_intro, so_whats=None):
    """화면 인트로 문단 + 아지트 발행 데이터(agit-digest-data)의 intro 를 함께 바꾼다.
    so_whats 를 주면 아지트 데이터의 기사별 so_what 도 순서대로 바꾼다(so-what 은 아지트에만 쓰인다)."""
    html = _INTRO_RE.sub(lambda m: m.group(1) + new_intro + m.group(3), html, count=1)

    def _fix_data(m):
        data = json.loads(m.group(2))
        data["intro"] = new_intro
        if so_whats is not None:
            for art, sw in zip(data.get("articles", []), so_whats):
                art["so_what"] = sw
        return m.group(1) + json.dumps(data, ensure_ascii=False) + m.group(3)
    return _AGIT_DATA_RE.sub(_fix_data, html, count=1)


def refresh_intro(with_so_what=False):
    """인트로만 다시 쓰기 — 트리거에서 순서를 바꿔 1번 기사가 달라졌을 때 돈다.
    인트로 첫 문장과 아지트 글 제목이 둘 다 1번 기사 얘기라, 순서만 옮기면 제목·첫 카드는
    새 1번인데 인트로는 옛 1번 얘기로 남는다(2026-09-30 발견). 기사·헤드라인·so-what 은
    순서 조정 때 기사를 따라 이미 옮겨졌으니 그대로 두고, 인트로 문장만 새 1번 기준으로 쓴다
    (검수한 so-what 은 보존하되, 인트로가 그 문장을 되풀이하지 않게 보여준다).
    with_so_what=True 면 so-what 도 새 인트로 기준으로 다시 쓴다 — 모델을 바꾼 뒤 이미 만든 다이제스트에
    새 모델 문장을 입힐 때(2026-09-30 5.5 전환). 헤드라인(아지트 제목)은 어느 쪽이든 그대로 둔다."""
    articles = load_existing_articles()
    archive_dir = "test" if TEST_MODE else TODAY.strftime("%Y-%m-%d")
    archive_path = f"{archive_dir}/index.html"
    with open(archive_path, encoding="utf-8") as f:
        html = f.read()
    m = _INTRO_RE.search(html)
    data = _agit_data(html)
    if not m or not data:
        print(f"❌ 인트로·아지트 데이터 블록을 못 찾음: {archive_path}")
        sys.exit(1)
    if len(data.get("articles", [])) != len(articles):
        print(f"❌ 기사 수 불일치 (화면 {len(articles)} vs 아지트 데이터 {len(data.get('articles', []))})")
        sys.exit(1)
    old_intro = m.group(2).strip()
    old_so_whats = [a.get("so_what") or "" for a in data["articles"]]

    intro, headlines, _ = generate_intro(
        articles, lead_fixed=True, avoid_so_whats=None if with_so_what else old_so_whats)
    if not headlines:  # 생성 실패 — 검수한 인트로를 제네릭 폴백 문장으로 덮지 않는다
        print("❌ 인트로 생성 실패 — 기존 인트로 유지")
        sys.exit(1)
    so_whats = None
    if with_so_what:
        so_whats = generate_so_what(articles, intro=intro)
        if so_whats == _so_what_fallback(articles):  # 생성 실패 → 폴백(one_line)으로 덮지 않는다
            print("❌ so-what 생성 실패 — 기존 인트로·so-what 유지")
            sys.exit(1)

    print(f"\n📝 인트로{'·so-what' if with_so_what else ''} 다시 쓰기 (1번: {articles[0].get('title_ko', '')[:40]})")
    print(f"  이전: {old_intro}")
    print(f"  새로: {intro}")
    if so_whats:
        for i, (a, b) in enumerate(zip(old_so_whats, so_whats), 1):
            print(f"  so-what {i} 이전: {a}")
            print(f"  so-what {i} 새로: {b}")

    with open(archive_path, "w", encoding="utf-8") as f:
        f.write(_replace_intro(html, intro, so_whats))
    print(f"💾 저장: {archive_path}")

    # 루트는 최신 날짜의 미러 — 같은 인트로를 들고 있을 때만(=이 날짜를 비추고 있을 때만) 같이 고친다
    if not TEST_MODE and os.path.exists("index.html"):
        with open("index.html", encoding="utf-8") as f:
            root = f.read()
        rm = _INTRO_RE.search(root)
        if rm and rm.group(2).strip() == old_intro:
            with open("index.html", "w", encoding="utf-8") as f:
                f.write(_replace_intro(root, intro, so_whats))
            print("💾 저장: index.html")


def main():
    print("=" * 60)
    print("🚀 트렌드림 기사 큐레이션 자동화 시작")
    print("=" * 60)

    # ── 인트로만 다시 쓰기 (트리거 순서 조정 후속) ──
    if REFRESH_INTRO or REFRESH_SO_WHAT:
        refresh_intro(with_so_what=REFRESH_SO_WHAT)
        return

    # ── 교체 모드 ──
    reserves = None  # 일반 모드에서만 채운다. 교체 모드는 기존 reserve.json 을 건드리지 않는다.
    if REPLACEMENTS:
        print("\n🔄 기사 교체 모드 실행")
        existing = load_existing_articles()
        rejected_this_run = []  # 이번 교체로 밀려난 기존 기사 (버려진 기사로 기록)
        picked_this_run = []    # 이번 교체로 들어온 기사 (직접 고른 기사로 기록 — 선정 프롬프트의 기준점)
        failed_replacements = []  # 실패한 교체 요청 (번호 + 이유) — 조용히 넘기지 않고 알림까지 흘려보냄

        # 교체 대상 슬롯은 검사 기준에서 빼둔다 (그 자리는 어차피 덮어써짐).
        replaced_idx = {n - 1 for n in REPLACEMENTS}
        accepted_urls = {}  # 정규화 URL -> 이미 차지한 슬롯 번호

        for num, new_url in REPLACEMENTS.items():
            idx = num - 1  # 0-based
            if idx < 0 or idx >= len(existing):
                print(f"⚠️  기사 {num}번은 범위 밖 (총 {len(existing)}개)")
                failed_replacements.append((num, "번호가 범위 밖"))
                continue

            # 같은 기사가 다이제스트에 두 번 실리는 것을 막는다.
            # 신규 큐레이션은 dedup_articles가 걸러주지만 교체 경로는 그 검사를 안 거쳐서,
            # 2026-08-11에 2번·4번이 완전히 같은 URL로 들어간 사고가 났다.
            # 제목·요약은 슬롯별로 따로 생성되므로 겉보기로는 중복이 드러나지 않는다.
            new_norm = _normalize_url(new_url)
            dup_slot = accepted_urls.get(new_norm)
            if dup_slot is None:
                for i, art in enumerate(existing):
                    if i in replaced_idx:
                        continue
                    if _normalize_url(art.get("url", "")) == new_norm:
                        dup_slot = i + 1
                        break
            if dup_slot is not None:
                print(f"⚠️  기사 {num}번 교체 취소 — {dup_slot}번과 같은 기사예요: {new_url}")
                failed_replacements.append((num, f"{dup_slot}번과 중복"))
                continue
            accepted_urls[new_norm] = num

            print(f"\n🔄 기사 {num}번 교체: {new_url}")
            new_art = summarize_single_article(new_url)
            if not new_art:
                print(f"  ❌ 요약 실패, 기존 기사 유지")
                failed_replacements.append((num, "요약 실패(응답 없음 반복)"))
                continue

            # 저품질 결과로 멀쩡한 기존 기사를 덮어쓰지 않도록 가드.
            # 본문 접근 불가(URL 추론)·요약 품질 미달이면 교체 취소하고 기존 유지.
            if new_art.get("_needs_manual_patch") or new_art.get("_inferred_from_url"):
                # 프록시 폴백까지 실패한 뒤라 자동으로는 더 손쓸 수 없다 → 알림에 대응 방법을 박는다.
                reason = ("본문 접근 불가 · 수동 교체 필요" if new_art.get("_inferred_from_url")
                          else "요약 품질 미달")
                print(f"  ⚠️  {reason} — 기존 기사 유지 (교체 취소)")
                print(f"      → 폴백 5단계 전부 실패. 이 사이트는 자동 스크랩이 안 됩니다.")
                failed_replacements.append((num, reason))
                continue

            # 썸네일 다운로드
            html = fetch_page(new_url)
            thumb_b64 = find_thumbnail(new_url, html)

            # 교체로 밀려나는 기존 기사를 '버려진 기사'로 기록 (향후 재추천 방지).
            # 같은 URL로 재교체하는 경우(자기 교체)는 제외.
            old_art = existing[idx]
            old_url = (old_art.get("url") or "").strip()
            if old_url and old_url != new_url.strip():
                rejected_this_run.append({"url": old_url, "title": (old_art.get("title_ko") or "").strip()})
                picked_this_run.append({"url": new_url.strip(), "title": (new_art.get("title_ko") or "").strip()})

            new_art["thumbnail_b64"] = thumb_b64
            new_art["article_num"] = num
            existing[idx] = new_art
            print(f"  ✅ 교체 완료: {new_art.get('title_ko', '(제목 없음)')}")

        # 버려진 기사·고른 기사 일괄 기록
        append_rejected_articles(rejected_this_run)
        append_picked_articles(picked_this_run)

        # 번호 재정렬
        for i, art in enumerate(existing, 1):
            art["article_num"] = i

        enriched = existing

        # 교체 실패 내역을 GITHUB_OUTPUT으로 흘려보냄 — 워크플로우 커밋 메시지·카웍 알림에서
        # "성공"으로만 뜨고 실패가 조용히 묻히는 사고를 막기 위함.
        github_output = os.environ.get("GITHUB_OUTPUT")
        if github_output and failed_replacements:
            summary = "; ".join(f"{n}번({reason})" for n, reason in failed_replacements)
            print(f"\n⚠️  교체 실패: {summary}")
            with open(github_output, "a", encoding="utf-8") as f:
                f.write(f"replace_failed=true\n")
                f.write(f"replace_failed_summary={summary}\n")
    else:
        # ── 일반 모드 ──
        # 1. 웹 리서치 발굴(1순위) + 피드·서핏 스캔(보조) → 합산
        web_candidates = discover_web_candidates()
        candidates = merge_candidates(web_candidates, scan_priority_sites())
        before = len(candidates)
        candidates = [c for c in candidates
                      if not is_kakao_related(c.get("url"), c.get("final_url"), c.get("title_hint"), c.get("summary_hint"))]
        if before != len(candidates):
            print(f"  ⛔ 카카오 관련 후보 {before - len(candidates)}개 제외 (2026-10-14 리체 지시)")
        print(f"\n📋 총 {len(candidates)}개 후보 기사 수집")
        # 2. Claude API로 기사 선정 + 요약
        articles = curate_with_claude(candidates)

        # 기사 수 검증 — 여유분은 enrich 단계에서 ARTICLE_COUNT개까지만 채움
        if len(articles) < ARTICLE_COUNT:
            print(f"⚠️  중복 제거 후 {len(articles)}개 — 요청 {ARTICLE_COUNT}개 미달 가능")

        # 3. 각 기사 상세 + 썸네일 (차단 도메인 건너뛰며 본문 + 예비 개수만큼 채움)
        enriched = enrich_articles(articles, ARTICLE_COUNT + RESERVE_COUNT)

        # 4. 본문을 읽고 제목·요약 작성 (선정 단계는 URL·피드 요약만 봤다). 예비 기사도 같은 호출로.
        enriched = summarize_articles(enriched)
        kept = [a for a in enriched if not is_kakao_related(
            a.get("url"), a.get("final_url"), a.get("title_ko"), a.get("one_line"), a.get("summary_1"))]
        if len(kept) != len(enriched):
            dropped = [a.get("title_ko", "")[:40] for a in enriched if a not in kept]
            print(f"  ⛔ 요약 후 카카오 관련 {len(dropped)}개 제외: {dropped}")
            for i, a in enumerate(kept, 1):
                a["article_num"] = i
        enriched = ensure_design_slots(kept, "요약 후")
        for i, a in enumerate(enriched, 1):
            a["article_num"] = i
        # 선정이 '독자가 넣을 가능성 높은 순'이라 앞 ARTICLE_COUNT개가 본문, 나머지가 예비
        enriched, reserves = enriched[:ARTICLE_COUNT], enriched[ARTICLE_COUNT:]

    # 4. HTML 생성
    html_content = generate_html(enriched)

    # 5. 파일 저장
    if not TEST_MODE:
        # index.html로 저장 (GitHub Pages 메인) — 테스트 모드에서는 건드리지 않음.
        # 루트는 최신 날짜의 미러라, 썸네일 상대 경로에 날짜 폴더를 붙여야 같은 파일을 가리킨다.
        output_path = "index.html"
        with open(output_path, "w", encoding="utf-8") as f:
            f.write(root_mirror_html(html_content, TODAY.strftime("%Y-%m-%d")))
        print(f"\n💾 저장 완료: {output_path}")
    else:
        print(f"\n🧪 [TEST MODE] root index.html 변경 없음")

    # 날짜별 아카이브 저장 (기존 레포 구조: YYYY-MM-DD/index.html)
    # TEST_MODE일 경우 test/ 폴더에만 저장하고 root index.html은 덮어쓰지 않음
    if TEST_MODE:
        archive_dir = "test"
        os.makedirs(archive_dir, exist_ok=True)
        archive_path = f"{archive_dir}/index.html"
        with open(archive_path, "w", encoding="utf-8") as f:
            f.write(html_content)
        print(f"🧪 [TEST MODE] 저장 완료: {archive_path} (root index.html 변경 없음)")
        write_thumbnails(enriched, archive_dir)
        if reserves is not None:
            _m = _INTRO_RE.search(html_content)
            write_reserves(reserves, archive_dir, _m.group(2).strip() if _m else "")
    else:
        archive_dir = TODAY.strftime("%Y-%m-%d")
        os.makedirs(archive_dir, exist_ok=True)
        archive_path = f"{archive_dir}/index.html"
        with open(archive_path, "w", encoding="utf-8") as f:
            f.write(html_content)
        print(f"💾 아카이브 저장: {archive_path}")
        write_thumbnails(enriched, archive_dir)
        if reserves is not None:
            _m = _INTRO_RE.search(html_content)
            write_reserves(reserves, archive_dir, _m.group(2).strip() if _m else "")

    # 썸네일 실패 기사 목록
    failed = [a["article_num"] for a in enriched if not a.get("thumbnail_b64")]
    if failed:
        print(f"\n⚠️  썸네일 미확보 기사: {failed}")
        print("   → 수동으로 이미지를 제공하거나 placeholder가 표시됩니다.")

    # 수동 패치 필요 기사 목록
    manual_patch = [a["article_num"] for a in enriched if a.get("_needs_manual_patch")]
    if manual_patch:
        print(f"\n🚨 수동 패치 필요 기사: {manual_patch}")
        print("   → 본문 접근 불가 사이트입니다. Cowork에서 수동으로 요약을 입력해주세요.")
        for a in enriched:
            if a.get("_needs_manual_patch"):
                print(f"   기사 {a['article_num']}번: {a['url']}")

    print("\n" + "=" * 60)
    print("✅ 큐레이션 완료!")
    if manual_patch:
        print(f"⚠️  수동 패치 필요: {len(manual_patch)}개 기사")
    print("=" * 60)


if __name__ == "__main__":
    main()
