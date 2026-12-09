import os
import json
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

ACTIVE_START_HOUR = 5     # 오전 5시 시작
ACTIVE_END_HOUR = 23      # 23시까지 운영(23:59까지)
BRIEFING_CYCLE = 6        # 1~5회차 기사 발송, 6회차 브리핑 발송
MAX_STORED_LINKS = 3000
LOOKBACK_SECONDS = 1800   # 최근 30분 이내 기사 수집

KST = timezone(timedelta(hours=9))


def get_now_kst():
    return datetime.now(KST)


def is_within_active_hours(now_kst):
    return ACTIVE_START_HOUR <= now_kst.hour <= ACTIVE_END_HOUR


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
        "cycle_articles": [],  # 1~5회차에 수집된 기사만 보관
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
    state["cycle_articles"] = state["cycle_articles"][-60:]
    with open(STATE_FILE, "w", encoding="utf-8") as f:
        json.dump(state, f, ensure_ascii=False, indent=2)


def send_telegram_msg(text, use_html=True):
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        print("⚠️ 텔레그램 설정값이 없습니다.")
        return False

    url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
    payload = {
        "chat_id": TELEGRAM_CHAT_ID,
        "text": text[:4096],
        "disable_web_page_preview": True,
    }
    if use_html:
        payload["parse_mode"] = "HTML"

    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})

    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return 200 <= resp.status < 300
    except Exception as e:
        if use_html:
            print(f"⚠️ HTML 발송 실패, 일반 텍스트로 재시도: {e}")
            return send_telegram_msg(text, use_html=False)
        print(f"❌ 텔레그램 발송 오류: {e}")
        return False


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
                    title = item.split("<title>", 1)[1].split("</title>", 1)[0]
                    title = title.replace("<![CDATA[", "").replace("]]>", "").strip()

                link = ""
                if "<link>" in item and "</link>" in item:
                    link = item.split("<link>", 1)[1].split("</link>", 1)[0].strip()

                source = "언론사 미상"
                if "<source" in item and "</source>" in item:
                    source_part = item.split("<source", 1)[1].split("</source>", 1)[0]
                    if ">" in source_part:
                        source = (
                            source_part.split(">", 1)[1]
                            .replace("<![CDATA[", "")
                            .replace("]]>", "")
                            .strip()
                        )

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
    lines = [f"📰 <b>[실시간 뉴스 피드 · {step_in_cycle}/{BRIEFING_CYCLE}회차]</b>\n"]
    for item in articles_list:
        safe_title = html.escape(item["title"])
        safe_kw = html.escape(item["keyword"])
        safe_src = html.escape(item["source"])
        safe_link = html.escape(item["link"], quote=True)
        lines.append(
            f"• <b>[{safe_kw}]</b> <a href='{safe_link}'>{safe_title}</a> "
            f"<i>({safe_src}, {item['pub_time']})</i>"
        )
    return "\n".join(lines)


def generate_ai_briefing(articles_1_to_5):
    if not GEMINI_API_KEY or not articles_1_to_5:
        return None

    news_lines = [
        f"{idx}. [{item['keyword']}] {item['title']} ({item['source']}, {item['pub_time']})"
        for idx, item in enumerate(articles_1_to_5, 1)
    ]
    news_text_block = "\n".join(news_lines)

    prompt = f"""
다음은 1~5회차 동안 발송된 뉴스 목록입니다. 이 1~5회차 기사 내용만 바탕으로 텔레그램 뉴스 브리핑을 작성해 주세요.

[1~5회차 기사 목록]
{news_text_block}

[작성 조건]
1. 텔레그램 HTML 파싱이 깨지지 않도록 <b>, <i> 태그만 사용하고, 본문 내 <, > 기호는 쓰지 마세요.
2. 상단에 🤖 <b>[AI 6회차 뉴스 브리핑 · 1~5회차 요약]</b> 제목을 붙이세요.
3. 주요 테마/이슈별로 2~3문장 내외로 핵심 내용을 명확히 요약하세요.
4. 마지막에 💡 <b>핵심 인사이트</b>를 1~2문장으로 덧붙이세요.
"""

    try:
        client = genai.Client(api_key=GEMINI_API_KEY)
        response = client.models.generate_content(
            model="gemini-3.6-flash",
            contents=prompt,
        )
        return (response.text or "").strip() or None
    except Exception as e:
        print(f"❌ Gemini AI 요약 생성 실패: {e}")
        return None


def main():
    now_kst = get_now_kst()
    today_str = now_kst.strftime("%Y-%m-%d")

    print(f"🚀 뉴스 봇 실행 ({now_kst.strftime('%Y-%m-%d %H:%M:%S')} KST)...")

    if not is_within_active_hours(now_kst):
        print(f"⏸️ 운영 시간({ACTIVE_START_HOUR:02d}시~{ACTIVE_END_HOUR:02d}시 KST) 외 시각이므로 종료합니다.")
        return

    sent_links = load_sent_links()
    state = load_state(today_str)

    # 오전 5시대 첫 실행(cycle_step == 0)이 아닐 때 이전 사이클이 남아 있으면 1회차부터 시작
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

    # 1~5회차: 기사 발송 + 6회차 브리핑용 목록에 누적
    if next_step < BRIEFING_CYCLE:
        if not new_articles:
            print(f"ℹ️ {next_step}/{BRIEFING_CYCLE}회차: 신규 뉴스가 없습니다.")
            return

        list_msg = format_news_list_msg(new_articles, next_step)
        if send_telegram_msg(list_msg):
            for art in new_articles:
                sent_links.add(art["link"])
            state["cycle_step"] = next_step
            state["cycle_articles"].extend(new_articles)
            save_sent_links(sent_links)
            save_state(state)
            print(f"✅ {next_step}/{BRIEFING_CYCLE}회차 기사 {len(new_articles)}건 발송 및 누적 완료")
        return

    # 6회차: 1~5회차에 누적된 cycle_articles 내용으로 브리핑 발송 후 초기화
    articles_1_to_5 = state["cycle_articles"]
    if not articles_1_to_5:
        print(f"ℹ️ {next_step}/{BRIEFING_CYCLE}회차: 1~5회차 누적 기사가 없어 브리핑을 건너뜁니다.")
        state["cycle_step"] = 0
        state["cycle_articles"] = []
        save_state(state)
        return

    briefing = generate_ai_briefing(articles_1_to_5)
    if briefing:
        sent_ok = send_telegram_msg(briefing)
    else:
        fallback_msg = format_news_list_msg(articles_1_to_5, next_step)
        sent_ok = send_telegram_msg(fallback_msg)

    if sent_ok:
        state["cycle_step"] = 0
        state["cycle_articles"] = []
        save_state(state)
        print(f"🎉 {next_step}/{BRIEFING_CYCLE}회차 브리핑 발송 완료 (1~5회차 기사 {len(articles_1_to_5)}건 요약, 다음 실행은 1회차)")


if __name__ == "__main__":
    main()
