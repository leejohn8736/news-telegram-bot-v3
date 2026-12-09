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

SENT_LINKS_FILE = "sent_links.txt"
STATE_FILE = "bot_state.json"

ACTIVE_START_HOUR = 5     # 매일 오전 5시 시작
ACTIVE_END_HOUR = 23      # 23시까지 운영(23:59까지)
BRIEFING_CYCLE = 6        # 1~5회차 기사 발송, 6회차 브리핑 발송
MAX_STORED_LINKS = 3000
LOOKBACK_SECONDS = 1800   # 최근 30분 이내 기사 수집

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


def send_telegram_plain(text):
    """HTML 태그 파싱 경고 없이 텔레그램 메시지를 발송합니다."""
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ 텔레그램 설정값이 없습니다.")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": (text or "")[:4096],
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


def split_into_2_or_3_parts(text):
    """메시지를 2~3개 파트로 깔끔하게 나눕니다."""
    text = (text or "").strip()
    if not text:
        return []

    blocks = [b.strip() for b in text.split("\n\n") if b.strip()]
    if len(blocks) < 2:
        lines = [ln.strip() for ln in text.split("\n") if ln.strip()]
        if len(lines) < 2:
            mid = max(1, len(text) // 2)
            return [text[:mid].strip(), text[mid:].strip()]
        mid = len(lines) // 2
        return ["\n".join(lines[:mid]).strip(), "\n".join(lines[mid:]).strip()]

    target_parts = 3 if len(text) > 1400 and len(blocks) >= 3 else 2

    parts = [""] * target_parts
    total_chars = sum(len(b) for b in blocks)
    ideal_per_part = max(1, total_chars // target_parts)

    part_idx = 0
    for block in blocks:
        candidate = f"{parts[part_idx]}\n\n{block}" if parts[part_idx] else block
        if (
            part_idx < target_parts - 1
            and parts[part_idx]
            and len(candidate) > ideal_per_part
        ):
            part_idx += 1
            candidate = block
        parts[part_idx] = candidate

    non_empty = [p.strip() for p in parts if p.strip()]
    while len(non_empty) < 2:
        longest_idx = max(range(len(non_empty)), key=lambda i: len(non_empty[i]))
        target_str = non_empty[longest_idx]
        sub_blocks = [sb.strip() for sb in target_str.split("\n\n") if sb.strip()]
        if len(sub_blocks) >= 2:
            cut = max(1, len(sub_blocks) // 2)
            left = "\n\n".join(sub_blocks[:cut]).strip()
            right = "\n\n".join(sub_blocks[cut:]).strip()
        else:
            half = max(1, len(target_str) // 2)
            left = target_str[:half].strip()
            right = target_str[half:].strip()
        non_empty[longest_idx:longest_idx + 1] = [left, right]

    return non_empty[:3]


def send_in_2_or_3_parts(full_text):
    parts = split_into_2_or_3_parts(full_text)
    if not parts:
        return False

    total = len(parts)
    for idx, part in enumerate(parts, 1):
        msg = f"({idx}/{total})\n\n{part}"
        if not send_telegram_plain(msg):
            return False
        if idx < total:
            time.sleep(1.0)
    return True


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


def format_news_list_msg(articles_list, step_in_cycle):
    """1~5회차 발송용 목록"""
    lines = [f"📰 [실시간 뉴스 피드 · {step_in_cycle}/{BRIEFING_CYCLE}회차]\n"]
    for item in articles_list:
        lines.append(f"• [{item['keyword']}] {item['title']} - {item['source']} ({item['pub_time']})")
    return "\n".join(lines)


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
    """1회차와 5회차 뉴스를 우선 기억·반영해 지정된 형식으로 브리핑 본문을 생성합니다."""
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
1회차와 5회차 뉴스를 우선적으로 기억하고 핵심 축으로 삼아, 아래 [출력 형식 예시]와 정확히 같은 형식으로 텔레그램 브리핑 본문을 작성해 주세요.

[1회차 · 5회차 우선 기억 뉴스]
{priority_block}

[2~4회차 참고 뉴스]
{context_block}

[출력 형식 예시]
🤖 [AI 실시간 뉴스 브리핑]
(실시간 주요 기술, 산업 및 경제 동향 요약)

🛡️ 1. 첫 번째 핵심 테마 제목
핵심 내용을 2~3문장으로 매끄럽고 명확하게 요약합니다.

🏙️ 2. 두 번째 핵심 테마 제목
• 소항목1: 구체적 내용 요약.
• 소항목2: 구체적 내용 요약.

💻 3. 세 번째 핵심 테마 제목
• 소항목1: 구체적 내용 요약.
• 소항목2: 구체적 내용 요약.

🚗 4. 네 번째 핵심 테마 제목
핵심 내용을 2~3문장으로 매끄럽고 명확하게 요약합니다.

---
💡 [Quick Insight]
1회차와 5회차 흐름을 중심으로 시장·산업 시사점을 2문장 내외로 정리합니다.

[작성 규칙]
1. 1회차와 5회차 뉴스의 핵심 이슈를 반드시 반영하고 강조하세요.
2. HTML 태그(<, >)나 마크다운 기호(*, **, # 등)는 절대 쓰지 말고 깔끔한 일반 텍스트로 작성하세요.
3. 섹션은 4개 내외로 구성하고, 마지막에 --- 구분선 뒤 💡 [Quick Insight]로 마무리하세요.
4. '📌 관련 기사 링크:' 섹션은 코드가 뒤에 자동으로 붙이므로 직접 쓰지 마세요.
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


def build_links_section(articles):
    lines = ["📌 관련 기사 링크:"]
    for item in articles:
        lines.append(f"• {item['title']} - {item['source']}")
    return "\n".join(lines)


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

        list_msg = format_news_list_msg(new_articles, next_step)
        if send_telegram_plain(list_msg):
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

    # 6회차: 1~5회차 누적 기사로 지정 포맷 브리핑 + 관련 기사 링크 발송(길면 2~3분할)
    articles_1_to_5 = deduplicate_articles(state["cycle_articles"])
    if not articles_1_to_5:
        print(f"ℹ️ {next_step}/{BRIEFING_CYCLE}회차: 1~5회차 누적 기사가 없어 브리핑을 건너뜁니다.")
        state["cycle_step"] = 0
        state["cycle_articles"] = []
        save_state(state)
        return

    ai_briefing = generate_ai_briefing(articles_1_to_5)
    links_block = build_links_section(articles_1_to_5)

    if ai_briefing:
        full_briefing = f"{ai_briefing}\n\n{links_block}"
        sent_ok = send_in_2_or_3_parts(full_briefing)
    else:
        fallback_msg = f"{format_news_list_msg(articles_1_to_5, next_step)}\n\n{links_block}"
        sent_ok = send_in_2_or_3_parts(fallback_msg)

    if sent_ok:
        state["cycle_step"] = 0
        state["cycle_articles"] = []
        save_state(state)
        print(f"🎉 {next_step}/{BRIEFING_CYCLE}회차 브리핑 발송 완료 (1~5회차 기사 {len(articles_1_to_5)}건 요약)")


if __name__ == "__main__":
    main()
