import os
import json
import time
import html
import urllib.request
import urllib.parse
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime
from google import genai

TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
GEMINI_API_KEY = os.environ.get("GEMINI_API_KEY", "").strip()

KEYWORDS = [
    "삼성전자", "AI", "반도체", "증권", "부동산",
    "금리", "주식", "현대차", "SK하이닉스", "배터리"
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

# AI가 아이콘을 빼먹었을 때 쓰는 기본 아이콘
FALLBACK_THEME_ICONS = ["🛡️", "🏙️", "💻", "🚗", "🌐"]

SENT_LINKS_FILE = "sent_links.txt"
STATE_FILE = "bot_state.json"

ACTIVE_START_HOUR = 5     # 매일 오전 5시 시작
ACTIVE_END_HOUR = 23      # 23시까지 운영(23:59까지)
BRIEFING_CYCLE = 6        # 1~5회차 기사 발송, 6회차 브리핑 발송
MAX_STORED_LINKS = 3000
LOOKBACK_SECONDS = 1800   # 최근 30분 이내 기사 수집

TELEGRAM_LIMIT = 4096     # 텔레그램 메시지 최대 길이
SAFE_LIMIT = 3800         # 태그 길이를 고려한 안전 한도
BRIEFING_PARTS = 5        # 6회차 브리핑 분할 개수
DIVIDER = "━━━━━━━━━━━━━━"
BLOCK_SEP = "@@@"         # AI 응답 블록 구분자

KST = timezone(timedelta(hours=9))


def get_now_kst():
    return datetime.now(KST)


def is_within_active_hours(now_kst):
    return ACTIVE_START_HOUR <= now_kst.hour <= ACTIVE_END_HOUR


def clean_text(raw):
    if not raw:
        return ""
    text = raw.replace("<![CDATA[", "").replace("]]>", "")
    text = html.unescape(text)
    return " ".join(text.split()).strip()


def esc(text):
    """텔레그램 HTML 모드용 이스케이프"""
    return html.escape(text or "", quote=False)


def make_link(title, url):
    """클릭하면 기사로 이동하는 HTML 링크"""
    safe_url = html.escape(url or "", quote=True)
    return f'<a href="{safe_url}">{esc(title)}</a>'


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


def load_state(today_str):
    default_state = {
        "date": today_str,
        "cycle_step": 0,       # 0 -> 첫 실행 시 1회차
        "cycle_articles": [],  # 1~5회차에 수집된 기사(round_step 포함)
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
    state["cycle_articles"] = state["cycle_articles"][-80:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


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


def fetch_rss_news(keyword, now_kst):
    encoded_keyword = urllib.parse.quote(keyword)
    rss_url = f"https://news.google.com/rss/search?q={encoded_keyword}&hl=ko&gl=KR&ceid=KR:ko"

    req = urllib.request.Request(rss_url, headers={"User-Agent": "Mozilla/5.0"})
    articles = []

    try:
        with urllib.request.urlopen(req, timeout=10) as response:
            xml_data = response.read().decode("utf-8")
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

                if keyword in title and link:
                    articles.append({
                        "keyword": keyword,
                        "title": title,
                        "link": link,
                        "source": source,
                        "pub_time": pub_formatted,
                    })
    except Exception as e:
        print(f"❌ [{keyword}] 뉴스 수집 실패: {e}")

    return articles


def format_news_list_msgs(articles_list, step_in_cycle):
    """1~5회차 발송용 목록 (줄간격 넓게, 아이콘, 제목 클릭 시 기사 이동)"""
    header = f"📰 <b>실시간 뉴스 피드 · {step_in_cycle}/{BRIEFING_CYCLE}회차</b>\n{DIVIDER}"
    blocks = []
    for item in articles_list:
        icon = KEYWORD_ICONS.get(item["keyword"], "📌")
        blocks.append(
            f"{icon} <b>[{esc(item['keyword'])}]</b>\n"
            f"{make_link(item['title'], item['link'])}\n"
            f"🕒 {esc(item['source'])} · {esc(item['pub_time'])}"
        )
    return pack_blocks(header, blocks)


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


def generate_ai_briefing(articles_1_to_5):
    """1회차와 5회차 뉴스를 우선 반영해, 5개 블록(@@@로 구분)으로 짧게 브리핑을 생성합니다."""
    if not GEMINI_API_KEY or not articles_1_to_5:
        return None

    round_1_5_items = [
        a for a in articles_1_to_5 if a.get("round_step") in (1, 5)
    ]
    other_items = [
        a for a in articles_1_to_5 if a.get("round_step") not in (1, 5)
    ]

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

[2~4회차 참고 뉴스]
{context_block}

[출력 형식]
정확히 5개의 블록으로 작성하고, 블록 사이에는 {BLOCK_SEP} 만 적힌 줄을 넣으세요.

블록 1~4 (핵심 테마):
- 첫 줄: 주제에 어울리는 이모지 1개 + 번호 + 제목 (예: 🛡️ 1. 제목)
- 이어서 2문장 이내 요약, 또는 • 소항목 최대 2개 (소항목은 각각 한 문장)
- 블록 하나당 300자 이내

블록 5 (마무리):
- 첫 줄: 💡 Quick Insight
- 이어서 1~2문장으로 1회차와 5회차 흐름 중심의 시사점

[작성 규칙]
1. 1회차와 5회차 뉴스의 핵심 이슈를 반드시 반영하세요.
2. HTML 태그(<, >)나 마크다운 기호(*, **, # 등)는 절대 쓰지 말고 일반 텍스트로 작성하세요.
3. 전체 제목, 인사말, --- 구분선, 링크 섹션은 쓰지 마세요. (코드가 자동으로 붙입니다)
4. 간결하게 쓰고, 불필요한 수식어는 줄이세요.
"""

    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        response = client.models.generate_content(
            model="gemini-3.6-flash",
            contents=prompt,
        )
        raw = (response.text or "").strip()
        if not raw:
            return None
        return html.unescape(raw)
    except Exception as e:
        print(f"❌ Gemini AI 요약 생성 실패: {e}")
        return None


def render_block(block_text, fallback_icon=None):
    """AI 블록을 텔레그램 HTML로 변환: 제목 굵게 + 줄 사이 빈 줄(넓은 줄간격)"""
    lines = [ln.strip() for ln in block_text.split("\n") if ln.strip() and ln.strip() != "---"]
    if not lines:
        return ""

    title = lines[0]

    # 제목 첫 글자가 숫자/한글/영문이면 아이콘이 없다고 보고 기본 아이콘을 붙임
    if fallback_icon and (title[0].isalnum()):
        title = f"{fallback_icon} {title}"

    body = lines[1:]
    parts = [f"<b>{esc(title)}</b>"]
    parts.extend(esc(ln) for ln in body)
    return "\n\n".join(parts)


def build_links_section(articles, max_chars):
    """관련 기사 링크: 글씨를 누르면 기사로 이동. 글자 수 한도 안에서 가능한 만큼만 담음."""
    header = "📌 <b>관련 기사 링크</b>\n<i>제목을 누르면 기사로 이동합니다</i>"
    result = header
    used = 0
    for item in articles:
        icon = KEYWORD_ICONS.get(item["keyword"], "🔗")
        line = f"{icon} {make_link(item['title'], item['link'])} <i>- {esc(item['source'])}</i>"
        candidate = f"{result}\n\n{line}"
        if len(candidate) > max_chars:
            break
        result = candidate
        used += 1

    remaining = len(articles) - used
    if remaining > 0:
        result += f"\n\n… 외 {remaining}건"
    return result


def build_briefing_messages(ai_briefing, articles):
    """AI 브리핑을 5개 메시지로 구성: 테마 1~4 각각 1개 + 마무리·링크 1개"""
    blocks = [b.strip() for b in ai_briefing.split(BLOCK_SEP) if b.strip()]
    if not blocks:
        return None

    if len(blocks) >= 2:
        theme_blocks, insight_block = blocks[:-1], blocks[-1]
    else:
        theme_blocks, insight_block = blocks, ""

    # 테마가 4개를 넘으면 마지막 테마에 합침
    if len(theme_blocks) > BRIEFING_PARTS - 1:
        extra = theme_blocks[BRIEFING_PARTS - 2:]
        theme_blocks = theme_blocks[:BRIEFING_PARTS - 2] + ["\n".join(extra)]

    messages = []
    for idx, block in enumerate(theme_blocks):
        icon = FALLBACK_THEME_ICONS[idx % len(FALLBACK_THEME_ICONS)]
        rendered = render_block(block, fallback_icon=icon)
        if not rendered:
            continue
        if idx == 0:
            rendered = f"🤖 <b>AI 실시간 뉴스 브리핑</b>\n{DIVIDER}\n\n{rendered}"
        messages.append(rendered)

    # 마지막 메시지: Quick Insight + 관련 기사 링크
    insight_html = render_block(insight_block, fallback_icon="💡") if insight_block else ""
    prefix = f"{insight_html}\n\n{DIVIDER}\n\n" if insight_html else ""
    reserved = len("(5/5)\n\n") + len(prefix) + 20
    links_html = build_links_section(articles, max_chars=TELEGRAM_LIMIT - reserved - 200)
    messages.append(f"{prefix}{links_html}")

    total = len(messages)
    return [f"<b>({i}/{total})</b>\n\n{m}" for i, m in enumerate(messages, 1)]


def main():
    now_kst = get_now_kst()
    today_str = now_kst.strftime("%Y-%m-%d")

    print(f"🚀 뉴스 봇 실행 ({now_kst.strftime('%Y-%m-%d %H:%M:%S')} KST)...")

    if not is_within_active_hours(now_kst):
        print(f"⏸️ 운영 시간({ACTIVE_START_HOUR:02d}시~{ACTIVE_END_HOUR:02d}시 KST) 외 시각이므로 종료합니다.")
        return

    sent_links = load_sent_links()
    state = load_state(today_str)

    if now_kst.hour == ACTIVE_START_HOUR and state["cycle_step"] >= BRIEFING_CYCLE:
        state["cycle_step"] = 0
        state["cycle_articles"] = []

    new_articles = []
    seen_in_run = set()

    for keyword in KEYWORDS:
        for article in fetch_rss_news(keyword, now_kst):
            link = article["link"]
            if link not in sent_links and link not in seen_in_run:
                seen_in_run.add(link)
                new_articles.append(article)

    next_step = (state["cycle_step"] % BRIEFING_CYCLE) + 1

    # 1~5회차: 기사 발송 + 회차 태그(round_step)와 함께 6회차 브리핑용 목록에 누적
    if next_step < BRIEFING_CYCLE:
        if not new_articles:
            print(f"ℹ️ {next_step}/{BRIEFING_CYCLE}회차: 신규 뉴스가 없습니다.")
            return

        list_msgs = format_news_list_msgs(new_articles, next_step)
        if send_messages(list_msgs):
            tagged_articles = [
                {**art, "round_step": next_step} for art in new_articles
            ]
            for art in new_articles:
                sent_links.add(art["link"])
            state["cycle_step"] = next_step
            state["cycle_articles"].extend(tagged_articles)
            save_sent_links(sent_links)
            save_state(state)
            print(f"✅ {next_step}/{BRIEFING_CYCLE}회차 기사 {len(new_articles)}건 발송 및 누적 완료")
        return

    # 6회차: 1~5회차 누적 기사로 브리핑을 5개 메시지로 나눠 발송
    articles_1_to_5 = deduplicate_articles(state["cycle_articles"])
    if not articles_1_to_5:
        print(f"ℹ️ {next_step}/{BRIEFING_CYCLE}회차: 1~5회차 누적 기사가 없어 브리핑을 건너뜁니다.")
        state["cycle_step"] = 0
        state["cycle_articles"] = []
        save_state(state)
        return

    ai_briefing = generate_ai_briefing(articles_1_to_5)
    messages = build_briefing_messages(ai_briefing, articles_1_to_5) if ai_briefing else None

    if not messages:
        # AI 실패 시: 기사 목록(클릭 가능)으로 대체 발송
        messages = format_news_list_msgs(articles_1_to_5, next_step)

    sent_ok = send_messages(messages)

    if sent_ok:
        state["cycle_step"] = 0
        state["cycle_articles"] = []
        save_state(state)
        print(f"🎉 {next_step}/{BRIEFING_CYCLE}회차 브리핑 발송 완료 (1~5회차 기사 {len(articles_1_to_5)}건 요약, {len(messages)}개 메시지)")


if __name__ == "__main__":
    main()
