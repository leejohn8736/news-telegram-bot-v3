"""
텔레그램 뉴스 봇 (1~6회차 순환, NW / BR 분리 실행)

- MODE=NW : 30분마다 호출됨.
            · 1~5회차: 최근 30분 기사를 발송하고 누적
            · 6회차  : 기사는 따로 발송하지 않고, 마지막 기사까지 누적한 뒤
                       GitHub Actions 출력(trigger_br=true)으로 BR 실행을 요청
- MODE=BR : 누적된 기사로 AI 브리핑을 5개 메시지로 나눠 발송하고 1회차로 초기화
"""
import os
import re
import json
import time
import random
import html
import urllib.request
import urllib.parse
import urllib.error
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

MODE = os.environ.get("MODE", "NW").strip().upper()

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()
GEMINI_MODELS = ["gemini-3.8-flash", "gemini-3.6-flash"]  # 앞 모델이 실패하면 다음 모델로 시도
GEMINI_RETRIES = 3         # 모델별 시도 횟수 (503 과부하 대비)
GEMINI_RETRY_WAIT = 10     # 재시도 대기(초): 10초, 20초 순으로 늘어남
GEMINI_TIMEOUT_MS = 90000  # Gemini 1회 호출 최대 대기(밀리초)
GEMINI_MAX_SECONDS = 240   # 이 시간이 지나면 Gemini 시도를 멈추고 예비 AI로
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()  # 없으면 예비 단계 건너뜀
OPENROUTER_MODEL_COUNT = 4 # 시도할 무료 모델 수
OPENROUTER_TIMEOUT = 60    # OpenRouter 1회 호출 최대 대기(초)
AI_MAX_SECONDS = 420       # AI 단계 전체 시간 예산(초)
AI_FAIL_REASON = ""        # 브리핑 실패 사유 (대체 발송 시 메시지에 표시)

KEYWORDS = [
    "삼성전자", "증권", "금", "전쟁", "항공", "AI", "부동산", "구리", "에너지", "유가",
    "생성형 AI", "금리", "통신", "화학", "석유", "AI 반도체", "주식", "보안", "뷰티", "수혜",
    "인공지능", "현대차", "해킹", "화장품", "로봇", "반도체", "SK하이닉스", "제약주",
    "트럼프 대통령", "게임", "배터리", "한국항공우주", "바이오", "젠슨황", "2차전지", "방산",
    "데이터 센터", "엔비디아", "원전", "조선", "철강", "외교", "안보", "사이버보안", "FOMC",
    "남북", "카카오", "네이버", "헬스케어", "여행", "자율주행", "피지컬 AI", "비트코인",
    "토큰", "의료", "기아자동차", "기아차",
    "상장주", "IPO", "상장일", "상장",
]

# 키워드별 아이콘
KEYWORD_ICONS = {
    "삼성전자": "📱",
    "AI": "🤖",
    "반도체": "💾",
    "증권": "📈",
    "부동산": "🏢",
    "금리": "💰",
    "주식": "📊",
    "현대차": "🚗",
    "SK하이닉스": "🔬",
    "배터리": "🔋",
}

# 브리핑 테마 제목 앞 아이콘
THEME_ICON = "🔹"

SENT_LINKS_FILE = "sent_links.txt"
STATE_FILE = "bot_state.json"

ACTIVE_START_HOUR = 5      # 매일 오전 5시 시작 (KST)
ACTIVE_END_HOUR = 23       # 23시까지 운영 (23:59까지)
NW_ROUNDS = 5              # 1~5회차: 기사 발송
BRIEFING_CYCLE = 6         # 6회차: 브리핑 발송
MAX_STORED_LINKS = 3000
MAX_KEEP_ARTICLES = 200    # 브리핑용으로 보관할 최대 기사 수 (30건 x 5회차 + 6회차 구간 분)
LOOKBACK_SECONDS = 1800    # 최근 30분 이내 기사 수집
MAX_PER_KEYWORD = 2        # 한 회차에 키워드 하나당 최대 기사 수 (키워드 쏠림 방지)
MAX_PER_ROUND = 30         # 한 회차에 발송·누적할 최대 기사 수 (브리핑 누락 방지)
REQUEST_DELAY = 2.0        # 키워드 요청 사이 대기(초) - 구글 429 차단 방지
MAX_RETRIES = 3            # 429/일시 오류 시 재시도 횟수
RETRY_WAIT = 10            # 재시도 기본 대기(초): 10초, 20초 순으로 늘어남
FAILED_PASS_COOLDOWN = 30  # 실패한 키워드를 마지막에 다시 수집하기 전 대기(초)

MAX_REQUEST_DELAY = 4.0    # 429가 나면 요청 간격을 여기까지 자동으로 늘림
DELAY_STEP = 0.5           # 429 한 번마다 늘어나는 간격(초)
COLLECT_MAX_SECONDS = 360  # 뉴스 수집 최대 시간(초) - 워크플로 10분 제한 초과 방지

TELEGRAM_LIMIT = 4096
SAFE_LIMIT = 3800
BRIEFING_PARTS = 5         # 브리핑 분할 개수
DIVIDER = "━━━━━━━━━━━━━━"      # 기사 목록용 구분선
BRIEF_DIVIDER = "---"           # 브리핑 구분선
BLOCK_SEP = "@@@"          # AI 응답 블록 구분자

KST = timezone(timedelta(hours=9))


# ───────────────────────── 공통 유틸 ─────────────────────────

def get_now_kst():
    return datetime.now(KST)


def is_within_active_hours(now_kst):
    return ACTIVE_START_HOUR <= now_kst.hour <= ACTIVE_END_HOUR


def set_output(key, value):
    """GitHub Actions 단계 출력값 기록 (로컬 실행 시에는 무시)"""
    path = os.environ.get("GITHUB_OUTPUT")
    if not path:
        return
    with open(path, "a", encoding="utf-8") as f:
        f.write(f"{key}={value}\n")


def clean_text(raw):
    if not raw:
        return ""
    text = raw.replace("<![CDATA[", "").replace("]]>", "")
    for _ in range(3):  # M&amp;amp;A 처럼 여러 번 이스케이프된 경우까지 복원
        unescaped = html.unescape(text)
        if unescaped == text:
            break
        text = unescaped
    return " ".join(text.split()).strip()


def esc(text):
    """텔레그램 HTML 모드용 이스케이프"""
    return html.escape(text or "", quote=False)


def make_link(title, url):
    """클릭하면 기사로 이동하는 HTML 링크"""
    safe_url = html.escape(url or "", quote=True)
    return f'<a href="{safe_url}">{esc(title)}</a>'


# ───────────────────────── 상태 저장/로드 ─────────────────────────

def load_sent_links():
    if not os.path.exists(SENT_LINKS_FILE):
        return set()
    with open(SENT_LINKS_FILE, "r", encoding="utf-8") as f:
        return {line.strip() for line in f if line.strip()}


def save_sent_links(sent_links):
    trimmed = sorted(sent_links)[-MAX_STORED_LINKS:]
    with open(SENT_LINKS_FILE, "w", encoding="utf-8") as f:
        for link in trimmed:
            f.write(f"{link}\n")


def trim_articles(articles, limit=MAX_KEEP_ARTICLES):
    """보관 한도를 넘으면 1·5회차 기사는 지키고 나머지는 최신 기사 위주로 남깁니다."""
    if len(articles) <= limit:
        return articles
    priority_idx = [i for i, a in enumerate(articles) if a.get("round_step") in (1, 5)]
    other_idx = [i for i, a in enumerate(articles) if a.get("round_step") not in (1, 5)]
    room = max(0, limit - len(priority_idx))
    keep = set(priority_idx)
    if room:
        keep |= set(other_idx[-room:])
    return [a for i, a in enumerate(articles) if i in keep]


def load_state(today_str):
    """
    cycle_step     : 마지막으로 끝난 회차 (0~5). 5이면 다음 호출이 6회차(브리핑)
    cycle_articles : 이번 사이클에서 누적된 기사 (round_step 포함)
    """
    default_state = {
        "date": today_str,
        "cycle_step": 0,
        "cycle_articles": [],
    }
    if not os.path.exists(STATE_FILE):
        return default_state
    try:
        with open(STATE_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        if data.get("date", "") != today_str:
            return default_state
        return {
            "date": today_str,
            "cycle_step": int(data.get("cycle_step", 0)),
            "cycle_articles": list(data.get("cycle_articles", [])),
        }
    except Exception:
        return default_state


def save_state(state):
    state["cycle_articles"] = trim_articles(state["cycle_articles"])
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


# ───────────────────────── 텔레그램 발송 ─────────────────────────

def send_telegram_html(text):
    """텔레그램 HTML 모드로 발송합니다. (링크 클릭 가능)"""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ 텔레그램 설정값이 없습니다.")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text or "",
        "parse_mode": "HTML",
        "disable_web_page_preview": True,
    }

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception as e:
        print(f"❌ 텔레그램 발송 오류: {e}")
        return False


def send_messages(messages):
    """여러 메시지를 순서대로 발송합니다. 하나라도 실패하면 False."""
    total = len(messages)
    for idx, msg in enumerate(messages, 1):
        if not send_telegram_html(msg):
            return False
        if idx < total:
            time.sleep(1.0)
    return True


def pack_blocks(header, blocks, limit=SAFE_LIMIT):
    """블록들을 글자 수 한도 안에서 여러 메시지로 묶습니다. (태그가 중간에 잘리지 않음)"""
    messages = []
    current = header
    for block in blocks:
        candidate = f"{current}\n\n{block}" if current else block
        if len(candidate) > limit and current:
            messages.append(current)
            current = block
        else:
            current = candidate
    if current:
        messages.append(current)
    return messages


# ───────────────────────── 뉴스 수집 ─────────────────────────

current_delay = REQUEST_DELAY  # 실행 중 429에 따라 늘어나는 요청 간격

def fetch_rss_xml(keyword, rss_url):
    """RSS를 가져옵니다. 429/일시 오류면 대기 후 재시도하고, 끝내 실패하면 None."""
    global current_delay
    req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0"})
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            with urllib.request.urlopen(req, timeout=10) as response:
                return response.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            if e.code == 429:
                current_delay = min(current_delay + DELAY_STEP, MAX_REQUEST_DELAY)
            if e.code in (429, 500, 502, 503, 504) and attempt < MAX_RETRIES:
                wait = RETRY_WAIT * attempt
                retry_after = e.headers.get("Retry-After") if e.headers else None
                if retry_after and retry_after.isdigit():
                    wait = max(wait, min(int(retry_after), 30))
                print(f"⏳ [{keyword}] HTTP {e.code} → {wait}초 후 재시도 ({attempt}/{MAX_RETRIES - 1})")
                time.sleep(wait)
                continue
            print(f"❌ [{keyword}] 뉴스 수집 실패: HTTP Error {e.code}")
            return None
        except Exception as e:
            if attempt < MAX_RETRIES:
                time.sleep(2)
                continue
            print(f"❌ [{keyword}] 뉴스 수집 실패: {e}")
            return None
    return None


def fetch_rss_news(keyword, now_kst):
    """키워드 하나의 최근 기사를 가져옵니다. (기사 목록, 수집 성공 여부)를 돌려줍니다."""
    encoded_keyword = urllib.parse.quote(keyword)
    rss_url = f"https://news.google.com/rss/search?q={encoded_keyword}&hl=ko&gl=KR&ceid=KR:ko"

    xml_data = fetch_rss_xml(keyword, rss_url)
    if xml_data is None:
        return [], False

    articles = []
    try:
        items = xml_data.split("<item>")

        for item in items[1:]:
            pub_date_str = ""
            if "<pubDate>" in item and "</pubDate>" in item:
                pub_date_str = item.split("<pubDate>", 1)[1].split("</pubDate>", 1)[0].strip()

            is_recent = False
            pub_formatted = ""

            if pub_date_str:
                try:
                    dt = parsedate_to_datetime(pub_date_str).astimezone(KST)
                    pub_formatted = dt.strftime("%H:%M")
                    time_diff_seconds = (now_kst - dt).total_seconds()
                    if 0 <= time_diff_seconds <= LOOKBACK_SECONDS:
                        is_recent = True
                except Exception:
                    pass

            if not is_recent:
                continue

            title = ""
            if "<title>" in item and "</title>" in item:
                raw_title = item.split("<title>", 1)[1].split("</title>", 1)[0]
                title = clean_text(raw_title)

            link = ""
            if "<link>" in item and "</link>" in item:
                link = clean_text(item.split("<link>", 1)[1].split("</link>", 1)[0])

            source = "언론사 미상"
            if "<source" in item and "</source>" in item:
                source_part = item.split("<source", 1)[1].split("</source>", 1)[0]
                if ">" in source_part:
                    parsed_src = clean_text(source_part.split(">", 1)[1])
                    if parsed_src:
                        source = parsed_src

            # 구글 뉴스 제목 끝의 " - 언론사"는 따로 표시하므로 제거
            suffix = f" - {source}"
            if title.endswith(suffix):
                title = title[:-len(suffix)].strip()

            if keyword in title and link:
                articles.append({
                    "keyword": keyword,
                    "title": title,
                    "link": link,
                    "source": source,
                    "pub_time": pub_formatted,
                })
    except Exception as e:
        print(f"❌ [{keyword}] 뉴스 해석 실패: {e}")
        return [], False

    return articles, True


def collect_new_articles(now_kst, sent_links):
    """
    키워드별로 신규 기사를 모으되, 한 키워드에 쏠리지 않게 합니다.
    - 키워드 사이에 REQUEST_DELAY초 간격을 두어 구글 429 차단을 피함
    - 실패한 키워드는 마지막에 한 번 더 수집
    - 키워드 순서를 매번 섞어서 앞쪽 키워드가 중복 기사를 독점하지 않게 함
    - 키워드당 최신 기사 MAX_PER_KEYWORD건까지만 선택
    - 선택된 기사를 키워드 번갈아가며(라운드로빈) 배열
    - 한 회차 최대 MAX_PER_ROUND건까지만 사용 (앞에서부터)
    """
    keywords = KEYWORDS[:]
    random.shuffle(keywords)

    fetched = {}
    failed = []
    deadline = time.time() + COLLECT_MAX_SECONDS
    for idx, keyword in enumerate(keywords):
        if time.time() > deadline:
            print(f"⏱️ 수집 시간 초과: 남은 키워드 {len(keywords) - idx}개는 이번 회차에서 건너뜁니다.")
            break
        if idx > 0:
            time.sleep(current_delay + random.uniform(0, 0.5))
        articles, ok = fetch_rss_news(keyword, now_kst)
        if ok:
            fetched[keyword] = articles
        else:
            failed.append(keyword)

    # 실패한 키워드 재수집 (1회)
    if failed and time.time() + FAILED_PASS_COOLDOWN < deadline:
        print(f"🔁 수집 실패 {len(failed)}개 키워드를 {FAILED_PASS_COOLDOWN}초 후 다시 시도합니다: {', '.join(failed)}")
        time.sleep(FAILED_PASS_COOLDOWN)
        still_failed = []
        for idx, keyword in enumerate(failed):
            if time.time() > deadline:
                still_failed.extend(failed[idx:])
                break
            if idx > 0:
                time.sleep(current_delay * 2)
            articles, ok = fetch_rss_news(keyword, now_kst)
            if ok:
                fetched[keyword] = articles
            else:
                still_failed.append(keyword)
        failed = still_failed
    if failed:
        print(f"⚠️ 끝내 수집하지 못한 키워드 {len(failed)}개: {', '.join(failed)}")

    per_keyword = {}
    seen_in_run = set()
    for keyword in keywords:
        candidates = sorted(
            fetched.get(keyword, []),
            key=lambda a: a["pub_time"],
            reverse=True,
        )
        picked = []
        for article in candidates:
            if len(picked) >= MAX_PER_KEYWORD:
                break
            link = article["link"]
            if link in sent_links or link in seen_in_run:
                continue
            seen_in_run.add(link)
            picked.append(article)
        per_keyword[keyword] = picked

    mixed = []
    for i in range(MAX_PER_KEYWORD):
        for keyword in keywords:
            if i < len(per_keyword[keyword]):
                mixed.append(per_keyword[keyword][i])
    return deduplicate_articles(mixed)[:MAX_PER_ROUND]


def deduplicate_articles(articles):
    unique = []
    seen_links = set()
    seen_titles = set()
    for art in articles:
        link = art.get("link", "")
        title = art.get("title", "").strip()
        if link in seen_links or title in seen_titles:
            continue
        seen_links.add(link)
        seen_titles.add(title)
        unique.append(art)
    return unique


# ───────────────────────── NW: 기사 목록 메시지 ─────────────────────────

def format_news_list_msgs(articles_list, label):
    """기사 목록 (줄간격 넓게, 아이콘, 제목 클릭 시 기사 이동)"""
    header = f"📰 <b>실시간 뉴스 피드 · {esc(label)}</b>\n{DIVIDER}"
    blocks = []
    for item in articles_list:
        icon = KEYWORD_ICONS.get(item["keyword"], "📌")
        blocks.append(
            f"{icon} <b>[{esc(item['keyword'])}]</b>\n"
            f"{make_link(item['title'], item['link'])}\n"
            f"🕒 {esc(item['source'])} · {esc(item['pub_time'])}"
        )
    return pack_blocks(header, blocks)


# ───────────────────────── BR: AI 브리핑 ─────────────────────────

def build_prompt(articles):
    round_1_5_items = [a for a in articles if a.get("round_step") in (1, 5)]
    other_items = [a for a in articles if a.get("round_step") not in (1, 5)]

    priority_lines = [
        f"{idx}. [핵심·{item.get('round_step', '?')}회차][{item['keyword']}] "
        f"{item['title']} ({item['source']}, {item['pub_time']})"
        for idx, item in enumerate(round_1_5_items, 1)
    ]
    context_lines = [
        f"{idx}. [참고·{item.get('round_step', '?')}회차][{item['keyword']}] "
        f"{item['title']} ({item['source']}, {item['pub_time']})"
        for idx, item in enumerate(other_items, 1)
    ]

    priority_block = "\n".join(priority_lines) if priority_lines else "(1·5회차 수집 기사 없음)"
    context_block = "\n".join(context_lines) if context_lines else "(2~4회차 기사 없음)"

    prompt = f"""
당신은 실시간 뉴스 요약 에디터입니다.
1회차와 5회차 뉴스를 우선적으로 기억하고 핵심 축으로 삼아, 아래 규칙대로 짧고 읽기 쉬운 텔레그램 브리핑을 작성해 주세요.

[1회차 · 5회차 우선 기억 뉴스]
{priority_block}

[2~4회차 및 기타 참고 뉴스]
{context_block}

[출력 형식]
정확히 6개의 블록으로 작성하고, 블록 사이에는 {BLOCK_SEP} 만 적힌 줄을 넣으세요.

블록 1 (도입):
- 한 문장. 오늘 뉴스 흐름을 소개하며 핵심 키워드 2~3개를 **굵게** 표시
  예) 주요 실시간 뉴스를 바탕으로 정리한 **핵심 기술, 매크로, 시장 동향** 브리핑입니다.

블록 2~5 (핵심 테마 4개):
- 첫 줄: 테마 제목만 한 줄 (이모지·번호·기호 없이, 30자 이내)
- 이어서 • 로 시작하는 소항목 정확히 2줄, 각 소항목은 1~2문장
- 소항목마다 핵심 구절 1~2곳을 **굵게** 표시

블록 6 (오늘의 인사이트):
- 제목 줄 없이 본문만 2문장 이내, 핵심 구절 1~2곳을 **굵게** 표시
- 1회차와 5회차 흐름을 중심으로 시장·산업 시사점 정리

[작성 규칙]
1. 1회차와 5회차 뉴스의 핵심 이슈를 반드시 반영하세요.
2. 굵게 표시는 오직 별표 두 개(**이렇게**)로만 하세요. HTML 태그와 다른 마크다운(#, ---, 단일 *)은 쓰지 마세요.
3. 전체 제목, 인사말, 구분선, 링크 섹션은 쓰지 마세요. (코드가 자동으로 붙입니다)
4. 기사 내용에 근거해 간결하게 쓰고, 불필요한 수식어는 줄이세요.
"""
    return prompt


def generate_with_gemini(prompt, deadline):
    global AI_FAIL_REASON
    if not GEMINI_API_KEY:
        AI_FAIL_REASON = "GEMINI_API_KEY가 비어 있음"
        print(f"❌ {AI_FAIL_REASON}")
        return None
    try:
        from google import genai  # NW 모드에서는 패키지가 없어도 동작하도록 지연 import
    except Exception as e:
        AI_FAIL_REASON = f"google-genai 불러오기 실패: {e}"[:200]
        print(f"❌ {AI_FAIL_REASON}")
        return None

    client = genai.Client(api_key=GEMINI_API_KEY, http_options={"timeout": GEMINI_TIMEOUT_MS})
    for model_name in GEMINI_MODELS:
        for attempt in range(1, GEMINI_RETRIES + 1):
            if time.time() > deadline:
                print("⏱️ Gemini 시간 예산 초과 → 예비 AI로 넘어갑니다.")
                return None
            try:
                response = client.models.generate_content(
                    model=model_name,
                    contents=prompt,
                )
                raw = (response.text or "").strip()
                if raw:
                    print(f"✅ AI 생성 성공: {model_name}")
                    return html.unescape(raw)
                AI_FAIL_REASON = f"{model_name} 빈 응답"
                print(f"❌ Gemini 빈 응답 ({model_name}, {attempt}/{GEMINI_RETRIES})")
            except Exception as e:
                AI_FAIL_REASON = f"{model_name} {type(e).__name__}: {str(e)[:150]}"
                print(f"❌ Gemini AI 요약 생성 실패 ({model_name}, {attempt}/{GEMINI_RETRIES}): {e}")
            if attempt < GEMINI_RETRIES:
                time.sleep(GEMINI_RETRY_WAIT * attempt)
    return None


# ───────────────────────── BR: OpenRouter 예비 ─────────────────────────

def get_openrouter_models():
    """지금 제공 중인 무료 텍스트 모델을 제공사가 겹치지 않게 고릅니다."""
    chosen = []
    try:
        req = urllib.request.Request("https://openrouter.ai/api/v1/models")
        with urllib.request.urlopen(req, timeout=20) as resp:
            data = json.loads(resp.read().decode("utf-8")).get("data", [])
        free = [
            m for m in data
            if m.get("id", "").endswith(":free")
            and (m.get("architecture") or {}).get("output_modalities", ["text"]) == ["text"]
        ]
        # 긴 기사 목록을 받아야 하므로 입력 한도가 큰 모델부터
        free.sort(key=lambda m: m.get("context_length") or 0, reverse=True)
        providers = set()
        for m in free:
            provider = m["id"].split("/")[0]
            if provider not in providers:
                providers.add(provider)
                chosen.append(m["id"])
            if len(chosen) >= OPENROUTER_MODEL_COUNT:
                break
    except Exception as e:
        print(f"⚠️ OpenRouter 모델 목록 조회 실패: {e}")
    chosen.append("openrouter/free")  # 마지막 예비: 무료 모델 자동 연결
    return chosen


def call_openrouter(prompt, model_name):
    payload = {"model": model_name, "messages": [{"role": "user", "content": prompt}]}
    req = urllib.request.Request(
        "https://openrouter.ai/api/v1/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {OPENROUTER_API_KEY}",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=OPENROUTER_TIMEOUT) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    if data.get("error"):
        raise RuntimeError(str(data["error"])[:200])
    return (data["choices"][0]["message"].get("content") or "").strip()


def generate_with_openrouter(prompt, deadline):
    global AI_FAIL_REASON
    if not OPENROUTER_API_KEY:
        print("⚠️ OPENROUTER_API_KEY가 비어 있어 예비 AI를 건너뜁니다.")
        return None
    for model_name in get_openrouter_models():
        if time.time() > deadline:
            print("⏱️ AI 시간 예산 초과, OpenRouter 시도를 중단합니다.")
            break
        try:
            raw = html.unescape(call_openrouter(prompt, model_name))
            # 형식(@@@ 블록)이 어긋난 답은 버리고 다음 모델 시도
            if len([b for b in raw.split(BLOCK_SEP) if b.strip()]) >= 3:
                print(f"✅ AI 생성 성공: OpenRouter {model_name}")
                return raw
            AI_FAIL_REASON = f"OpenRouter {model_name} 응답 형식 불일치"
            print(f"⚠️ {AI_FAIL_REASON}")
        except Exception as e:
            AI_FAIL_REASON = f"OpenRouter {model_name} {type(e).__name__}: {str(e)[:150]}"
            print(f"❌ {AI_FAIL_REASON}")
            time.sleep(3)
    return None


def generate_ai_briefing(articles):
    """Gemini를 먼저 쓰고, 모두 실패하면 OpenRouter 무료 모델로 브리핑을 만듭니다."""
    global AI_FAIL_REASON
    if not articles:
        AI_FAIL_REASON = "누적 기사 없음"
        return None
    prompt = build_prompt(articles)
    start = time.time()
    return (generate_with_gemini(prompt, start + GEMINI_MAX_SECONDS)
            or generate_with_openrouter(prompt, start + AI_MAX_SECONDS))


def format_inline(text):
    """텔레그램 HTML 변환: **강조**는 굵게, 나머지는 안전하게 이스케이프"""
    safe = esc(text)
    safe = re.sub(r"\*\*(.+?)\*\*", r"<b>\1</b>", safe)
    return safe.replace("**", "")


def clean_lines(block_text):
    """빈 줄·구분선 제거, 글머리표를 • 로 통일"""
    lines = []
    for ln in block_text.split("\n"):
        ln = ln.strip()
        if not ln or set(ln) <= set("-─━=_ "):
            continue
        if ln[:2] in ("- ", "* "):
            ln = "• " + ln[2:].strip()
        elif ln.startswith("•") and not ln.startswith("• "):
            ln = "• " + ln[1:].strip()
        lines.append(ln)
    return lines


def strip_title_prefix(title):
    """AI가 붙인 이모지·번호·별표를 제거해 제목만 남김"""
    title = re.sub(r"^[^\w\[\(\"'“‘]+", "", title)
    title = re.sub(r"^\d+[\.\)]\s+", "", title)
    return title.replace("**", "").strip()


def render_intro(block_text):
    lines = clean_lines(block_text)
    return format_inline(" ".join(lines)) if lines else ""


def render_theme(block_text):
    """🔹 굵은 제목 + 소항목(• ...) — 핵심 구절은 굵게"""
    lines = clean_lines(block_text)
    if not lines:
        return ""
    title = strip_title_prefix(lines[0])
    out = [f"{THEME_ICON} <b>{esc(title)}</b>"]
    out.extend(format_inline(ln) for ln in lines[1:])
    return "\n".join(out)


def render_insight(block_text):
    """💡 [오늘의 인사이트] + 기울임 본문(핵심 구절은 굵게)"""
    lines = clean_lines(block_text)
    if lines and len(lines[0]) < 30 and ("인사이트" in lines[0] or "insight" in lines[0].lower()):
        lines = lines[1:]
    if not lines:
        return ""
    body = format_inline(" ".join(lines))
    return f"💡 <b>[오늘의 인사이트]</b>\n<i>{body}</i>"


def build_links_section(articles, max_chars):
    """관련 기사 링크: '제목 - 언론사' 글씨를 누르면 기사로 이동. 한도 안에서 가능한 만큼만 담음."""
    result = "📌 <b>관련 기사 링크:</b>"
    used = 0
    for item in articles:
        label = f"{item['title']} - {item['source']}"
        line = f"• {make_link(label, item['link'])}"
        candidate = f"{result}\n{line}"
        if len(candidate) > max_chars:
            break
        result = candidate
        used += 1

    remaining = len(articles) - used
    if remaining > 0:
        result += f"\n… 외 {remaining}건"
    return result


def build_briefing_messages(ai_briefing, articles):
    """
    브리핑을 5개 메시지로 구성
    (1) 제목+도입+테마1  (2) 테마2  (3) 테마3  (4) 테마4  (5) 오늘의 인사이트+관련 기사 링크
    AI 응답 형식이 어긋나면 None을 돌려줘서 기사 목록으로 대체 발송합니다.
    """
    blocks = [b.strip() for b in ai_briefing.split(BLOCK_SEP) if b.strip()]
    if len(blocks) < 3:
        return None

    intro_block, insight_block = blocks[0], blocks[-1]
    theme_blocks = blocks[1:-1]

    # 테마가 4개를 넘으면 마지막 테마에 합침
    max_themes = BRIEFING_PARTS - 1
    if len(theme_blocks) > max_themes:
        extra = theme_blocks[max_themes - 1:]
        theme_blocks = theme_blocks[:max_themes - 1] + ["\n".join(extra)]

    messages = []
    for idx, block in enumerate(theme_blocks):
        rendered = render_theme(block)
        if not rendered:
            continue
        if idx == 0:
            head = "🤖 <b>[AI 실시간 뉴스 브리핑]</b>"
            intro = render_intro(intro_block)
            top = f"{head}\n\n{intro}" if intro else head
            rendered = f"{top}\n\n{BRIEF_DIVIDER}\n\n{rendered}"
        messages.append(rendered)

    # 마지막 메시지: 오늘의 인사이트 + 관련 기사 링크
    insight_html = render_insight(insight_block)
    prefix = f"{insight_html}\n\n" if insight_html else ""
    links_html = build_links_section(articles, max_chars=TELEGRAM_LIMIT - len(prefix) - 40)
    messages.append(f"{prefix}{links_html}")

    total = len(messages)
    return [f"({i}/{total})\n\n{m}" for i, m in enumerate(messages, 1)]


# ───────────────────────── 모드별 실행 ─────────────────────────

def run_nw(now_kst, today_str):
    """
    NW: 30분마다 호출.
    - 1~5회차: 기사 발송 + 누적
    - 6회차  : 기사 발송 없이 마지막 기사까지 누적 → BR 실행 요청
    """
    if not is_within_active_hours(now_kst):
        print(f"⏸️ 운영 시간({ACTIVE_START_HOUR:02d}시~{ACTIVE_END_HOUR:02d}시 KST) 외 시각이므로 종료합니다.")
        return

    sent_links = load_sent_links()
    state = load_state(today_str)
    new_articles = collect_new_articles(now_kst, sent_links)

    # ── 6회차: 브리핑 차례 ──
    if state["cycle_step"] >= NW_ROUNDS:
        # 이번 구간에 나온 기사도 브리핑에 포함(별도 발송 없음)해서 누락을 막음
        for art in new_articles:
            sent_links.add(art["link"])
            state["cycle_articles"].append({**art, "round_step": BRIEFING_CYCLE})
        save_sent_links(sent_links)
        save_state(state)
        set_output("trigger_br", "true")
        print(f"📨 NW {BRIEFING_CYCLE}/{BRIEFING_CYCLE}회차: 브리핑 차례 → BR 실행 요청 (누적 기사 {len(state['cycle_articles'])}건)")
        return

    # ── 1~5회차: 기사 발송 ──
    next_step = state["cycle_step"] + 1

    if not new_articles:
        print(f"ℹ️ NW {next_step}/{BRIEFING_CYCLE}회차: 신규 뉴스가 없습니다.")
        return

    list_msgs = format_news_list_msgs(new_articles, f"{next_step}/{BRIEFING_CYCLE}회차")
    if not send_messages(list_msgs):
        print(f"❌ NW {next_step}/{BRIEFING_CYCLE}회차 발송 실패 (상태는 저장하지 않습니다)")
        return

    for art in new_articles:
        sent_links.add(art["link"])
    state["cycle_articles"].extend({**art, "round_step": next_step} for art in new_articles)
    state["cycle_step"] = next_step
    save_sent_links(sent_links)
    save_state(state)
    print(f"✅ NW {next_step}/{BRIEFING_CYCLE}회차 기사 {len(new_articles)}건 발송 및 누적 완료")


def run_br(today_str):
    """BR: 누적된 기사로 브리핑 요약본을 5개 메시지로 발송하고 1회차로 초기화합니다."""
    state = load_state(today_str)
    articles = deduplicate_articles(state["cycle_articles"])

    if not articles:
        print("ℹ️ BR: 누적된 기사가 없어 브리핑을 건너뜁니다.")
        if state["cycle_step"] >= NW_ROUNDS:
            # 브리핑 차례인데 기사가 없으면 멈추지 않도록 새 사이클로 초기화
            state["cycle_step"] = 0
            state["cycle_articles"] = []
            save_state(state)
        return

    if state["cycle_step"] < NW_ROUNDS:
        print(f"ℹ️ 수동 실행: {state['cycle_step']}회차까지 누적된 기사 {len(articles)}건으로 브리핑합니다.")

    ai_briefing = generate_ai_briefing(articles)
    messages = build_briefing_messages(ai_briefing, articles) if ai_briefing else None

    reason = AI_FAIL_REASON
    if ai_briefing and not messages:
        reason = "AI 응답 형식 불일치 (@@@ 블록 3개 미만)"
        print(f"❌ {reason}\n--- AI 응답 앞부분 ---\n{ai_briefing[:500]}")

    if not messages:
        # AI 실패 시: 클릭 가능한 기사 목록으로 대체 발송 (실패 사유를 첫 메시지에 표시)
        messages = format_news_list_msgs(articles, f"{BRIEFING_CYCLE}/{BRIEFING_CYCLE}회차 (브리핑 대체)")
        if reason:
            messages[0] = f"⚠️ 브리핑 생성 실패 사유: {esc(reason)}\n\n{messages[0]}"

    if not send_messages(messages):
        print("❌ BR 발송 실패 (누적 기사는 유지되어 다음 호출 때 다시 시도합니다)")
        return

    state["cycle_step"] = 0
    state["cycle_articles"] = []
    save_state(state)
    print(f"🎉 BR 브리핑 발송 완료 (기사 {len(articles)}건 요약, {len(messages)}개 메시지) → 1회차로 순환")


def main():
    now_kst = get_now_kst()
    today_str = now_kst.strftime("%Y-%m-%d")
    print(f"🚀 뉴스 봇 [{MODE}] 실행 ({now_kst.strftime('%Y-%m-%d %H:%M:%S')} KST)...")

    if MODE == "NW":
        run_nw(now_kst, today_str)
    elif MODE == "BR":
        run_br(today_str)
    else:
        print(f"⚠️ 알 수 없는 MODE 값입니다: {MODE} (NW 또는 BR)")


if __name__ == "__main__":
    main()
