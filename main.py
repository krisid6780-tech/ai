# -*- coding: utf-8 -*-
"""
매일 아침 IT·비즈니스 뉴스 브리핑 봇 — 3단계(자동화 워크플로우) 실습용 뼈대

구조는 딱 세 칸이다.   [수집] → [AI 가공] → [전달]
  수집: 무료 공개 RSS 3곳 (feedparser)
  가공: LLM 한 번 호출로 ① 한 줄 요약 ② 핵심 포인트 3개 ③ 실무 시사점 (OpenAI 또는 Gemini)
  전달: 텔레그램(설정 시) + 항상 Markdown 파일 저장

실행
  python main.py

API 키가 없어도 [수집]과 [파일 저장]까지는 그대로 동작한다.
(강의에서 "먼저 수집이 되는지 확인하고, 그다음 AI를 붙인다"는 순서를 보여 주기 위한 설계)
"""
from __future__ import annotations

import html
import json
import os
import re
import sys
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import feedparser
import requests
from dotenv import load_dotenv

load_dotenv()  # .env 파일이 있으면 환경변수로 올린다. 없으면 조용히 넘어간다.

# ══════════════════════════════════════════════════════════════════
# 1) 설정 — [강의 포인트] 사람이 바꾸는 값은 전부 이 블록에 모아 둔다.
#    수강생에게 "코드를 읽지 말고 이 블록만 보라"고 안내하면 된다.
# ══════════════════════════════════════════════════════════════════
KST = ZoneInfo("Asia/Seoul")

FEEDS = [
    {"name": "ZDNet Korea", "url": "https://feeds.feedburner.com/zdkorea"},
    {"name": "AI타임스", "url": "https://www.aitimes.com/rss/allArticle.xml"},
    {"name": "한국경제 IT", "url": "https://www.hankyung.com/feed/it"},
]

ITEMS_PER_FEED = int(os.getenv("ITEMS_PER_FEED", "1"))  # 피드당 몇 개까지 볼지
MAX_ITEMS = int(os.getenv("MAX_ITEMS", "1"))            # 브리핑에 넣을 최대 기사 수
TIMEOUT = 15
OUTPUT_DIR = Path(__file__).parent / "briefings"

LLM_PROVIDER = os.getenv("LLM_PROVIDER", "gemini").strip().lower()  # openai | gemini
OPENAI_MODEL = os.getenv("OPENAI_MODEL", "gpt-4o-mini")
GEMINI_MODEL = os.getenv("GEMINI_MODEL", "gemini-3.8-flash")

# [나중에 보안 봇으로 바꿀 때 수정 위치 ①] 아래 FEEDS만 갈아 끼우면 보안 뉴스 봇이 된다.
#   예: NVD CVE API(JSON) · CISA KEV(악용 중인 취약점) · GitHub Security Advisories
#   → JSON 소스는 fetch_articles()에서 한 줄 바꾸는 것으로 대응 (가이드 Part 1-9 참고)
#
# [나중에 보안 봇으로 바꿀 때 수정 위치 ②] SYSTEM_PROMPT의 출력 형식에
#   "risk_level": "상/중/하", "affected": ["영향 제품"] 항목을 추가하고
#   render_markdown()에서 그 값을 출력하면 취약점 브리핑이 된다.

SYSTEM_PROMPT = """당신은 IT·비즈니스 뉴스 브리핑 편집자입니다.
주어진 기사 목록만 근거로, 바쁜 직장인이 3분 안에 읽을 아침 브리핑을 한국어로 씁니다.

규칙:
- 기사에 없는 내용은 추측해서 쓰지 않습니다. 근거가 약하면 "확인 필요"라고 적습니다.
- 과장·홍보 문구를 빼고 사실과 영향 중심으로 씁니다.
- 각 기사의 one_line은 40자 이내 한 문장, points는 정확히 3개, insight는 실무자가 무엇을 해야 하는지 1~2문장.
- 출력은 아래 JSON 하나만. 설명 문장이나 코드블록 표시 없이 JSON만 출력합니다.

{
  "headline": "오늘 뉴스를 한 문장으로",
  "items": [
    {"title": "기사 제목", "source": "출처", "one_line": "한 줄 요약",
     "points": ["핵심1", "핵심2", "핵심3"], "insight": "실무 시사점", "url": "원문 링크"}
  ],
  "closing": "오늘의 한 줄 정리"
}"""


# ══════════════════════════════════════════════════════════════════
# 2) 수집 — [강의 포인트] RSS는 "이미 정리된 공개 데이터"라 크롤링보다 안전하고 안 깨진다.
# ══════════════════════════════════════════════════════════════════
def _clean(text: str, limit: int = 600) -> str:
    """HTML 태그·공백을 걷어내고 길이를 자른다. (피드마다 형식이 제각각이라 필수)"""
    text = re.sub(r"<[^>]+>", " ", text or "")
    text = html.unescape(text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:limit]


def fetch_articles(feeds: list | None = None, per_feed: int | None = None) -> list[dict]:
    """RSS에서 기사를 모아 [수집 → AI] 사이의 표준 모양(dict)으로 바꾼다."""
    feeds = feeds if feeds is not None else FEEDS
    per_feed = per_feed if per_feed is not None else ITEMS_PER_FEED
    headers = {"User-Agent": "DailyBriefingBot/1.0 (practice)"}
    per_source: list[list[dict]] = []

    for feed in feeds:
        try:
            res = requests.get(feed["url"], headers=headers, timeout=TIMEOUT)
            res.raise_for_status()
            parsed = feedparser.parse(res.content)
        except Exception as exc:  # 한 곳이 죽어도 나머지는 계속 간다
            print(f"[경고] {feed['name']} 수집 실패: {exc}", file=sys.stderr)
            continue

        items = [{
            "source": feed["name"],
            "title": _clean(e.get("title", ""), 200),
            "link": e.get("link", ""),
            "published": e.get("published", ""),
            "summary": _clean(e.get("summary", ""), 700),
        } for e in parsed.entries[:per_feed]]
        if items:
            per_source.append(items)

    # 라운드로빈: 한 피드가 브리핑을 독차지하지 않게 한 개씩 번갈아 담는다.
    picked: list[dict] = []
    seen: set[str] = set()
    for i in range(per_feed):
        for items in per_source:
            if i < len(items) and len(picked) < MAX_ITEMS:
                key = items[i]["title"][:40]
                if key and key not in seen:
                    seen.add(key)
                    picked.append(items[i])
    return picked


# ══════════════════════════════════════════════════════════════════
# 3) AI 가공 — [강의 포인트] SDK 없이 HTTP 한 번. 무슨 일이 오가는지 눈에 보인다.
# ══════════════════════════════════════════════════════════════════
class LLMConfigError(RuntimeError):
    """키가 없거나 응답 형식이 깨졌을 때 — AI 없이 파일만 저장하는 경로로 넘어간다."""


def build_user_prompt(articles: list[dict]) -> str:
    lines = [f"오늘 날짜: {datetime.now(KST):%Y-%m-%d}", "기사 목록:"]
    for i, a in enumerate(articles, 1):
        lines.append(f"\n[{i}] 출처: {a['source']}\n제목: {a['title']}\n"
                     f"요약: {a['summary'] or '(요약 없음 — 제목만으로 판단)'}\n링크: {a['link']}")
    return "\n".join(lines)


def ask_llm(system: str, user: str) -> str:
    """LLM 1회 호출. LLM_PROVIDER 한 줄로 OpenAI ↔ Gemini 를 갈아탄다."""
    if LLM_PROVIDER == "gemini":
        key = os.getenv("GEMINI_API_KEY")
        if not key:
            raise LLMConfigError("GEMINI_API_KEY 가 없습니다. .env 에 키를 넣어 주세요.")
        res = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
            params={"key": key},
            json={
                "system_instruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": user}]}],
                "generationConfig": {"temperature": 0.3, "responseMimeType": "application/json"},
            },
            timeout=90,
        )
        if res.status_code != 200:
            raise LLMConfigError(f"Gemini 오류 {res.status_code}: {res.text[:300]}")
        return res.json()["candidates"][0]["content"]["parts"][0]["text"]

    key = os.getenv("OPENAI_API_KEY")
    if not key:
        raise LLMConfigError("OPENAI_API_KEY 가 없습니다. .env 에 키를 넣어 주세요.")
    res = requests.post(
        "https://api.openai.com/v1/chat/completions",
        headers={"Authorization": f"Bearer {key}"},
        json={
            "model": OPENAI_MODEL,
            "messages": [{"role": "system", "content": system},
                         {"role": "user", "content": user}],
            "temperature": 0.3,
            "response_format": {"type": "json_object"},
        },
        timeout=90,
    )
    if res.status_code != 200:
        # 401=키 오타/결제 미등록, 429=사용 한도 — 강의에서 자주 나오는 두 오류
        raise LLMConfigError(f"OpenAI 오류 {res.status_code}: {res.text[:300]}")
    return res.json()["choices"][0]["message"]["content"]


def parse_json(text: str) -> dict | None:
    """LLM이 코드블록으로 감싸 보내는 경우까지 받아내는 방어 코드."""
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", (text or "").strip())
    start, end = text.find("{"), text.rfind("}")
    if start == -1 or end == -1:
        return None
    try:
        return json.loads(text[start:end + 1])
    except json.JSONDecodeError:
        return None


# ══════════════════════════════════════════════════════════════════
# 4) 전달 — 파일은 항상, 텔레그램은 설정했을 때만.
# ══════════════════════════════════════════════════════════════════
def render_markdown(data: dict | None, articles: list[dict], now: datetime | None = None) -> str:
    now = now or datetime.now(KST)
    weekday = "월화수목금토일"[now.weekday()]
    head = f"# 아침 브리핑 · {now:%Y-%m-%d} ({weekday})\n"
    if not data:
        body = ["", "> AI 요약 없이 수집 결과만 정리했습니다. `.env`에 API 키를 넣으면 요약이 붙습니다.", ""]
        for i, a in enumerate(articles, 1):
            body.append(f"{i}. **{a['title']}** — {a['source']}\n   {a['link']}")
        return head + "\n".join(body) + "\n"

    body = ["", f"> {data.get('headline', '')}", ""]
    for i, item in enumerate(data.get("items", []), 1):
        body.append(f"## {i}. {item.get('title', '')}")
        meta = " · ".join(x for x in [item.get("source", ""), item.get("url", "")] if x)
        if meta:
            body.append(f"_{meta}_")
        body.append("")
        body.append(f"- **한 줄 요약:** {item.get('one_line', '')}")
        points = item.get("points") or []
        if points:
            body.append("- **핵심 포인트:** " + " / ".join(f"{j}) {p}" for j, p in enumerate(points, 1)))
        if item.get("insight"):
            body.append(f"- **실무 시사점:** {item['insight']}")
        body.append("")
    if data.get("closing"):
        body.append(f"---\n\n**오늘의 정리:** {data['closing']}")
    return head + "\n".join(body) + "\n"


def split_text(text: str, limit: int = 3900) -> list[str]:
    """텔레그램 메시지 상한(4096자)에 맞춰 줄 단위로 자른다."""
    chunks, buf = [], ""
    for line in text.splitlines(keepends=True):
        while len(line) > limit:          # 줄 하나가 상한보다 길면 강제로 자른다
            if buf:
                chunks.append(buf)
                buf = ""
            chunks.append(line[:limit])
            line = line[limit:]
        if len(buf) + len(line) > limit:
            chunks.append(buf)
            buf = line
        else:
            buf += line
    if buf:
        chunks.append(buf)
    return chunks


def send_telegram(text: str) -> bool:
    """토큰·chat_id가 없으면 False. 있는데 실패하면 이유를 찍고 False."""
    token, chat_id = os.getenv("TELEGRAM_BOT_TOKEN"), os.getenv("TELEGRAM_CHAT_ID")
    if not token or not chat_id:
        return False
    for chunk in split_text(text):
        res = requests.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat_id, "text": chunk, "disable_web_page_preview": True},
            timeout=30,
        )
        if res.status_code != 200:
            print(f"[경고] 텔레그램 전송 실패 {res.status_code}: {res.text[:200]}", file=sys.stderr)
            return False
    return True


# ══════════════════════════════════════════════════════════════════
# 5) 실행 — 수집 → 가공 → 전달. GitHub Actions는 이 파일만 실행한다.
# ══════════════════════════════════════════════════════════════════
def main() -> int:
    now = datetime.now(KST)
    print(f"[1/3] 뉴스 수집 ({len(FEEDS)}개 피드)")
    articles = fetch_articles()
    if not articles:
        print("[중단] 수집된 기사가 없습니다. 네트워크와 RSS 주소를 확인하세요.", file=sys.stderr)
        return 1
    print(f"      → {len(articles)}건")

    print(f"[2/3] AI 요약 (provider={LLM_PROVIDER})")
    data = None
    try:
        data = parse_json(ask_llm(SYSTEM_PROMPT, build_user_prompt(articles)))
        if data is None:
            raise LLMConfigError("응답이 JSON 형식이 아닙니다. 모델을 바꿔 다시 시도해 보세요.")
        print(f"      → {len(data.get('items', []))}건 요약 완료")
    except LLMConfigError as exc:
        print(f"      [안내] AI 요약 생략 — {exc}")
        print("      → 수집 결과만으로 파일을 만듭니다 (파이프라인 확인용)")

    OUTPUT_DIR.mkdir(exist_ok=True)
    out = OUTPUT_DIR / f"{now:%Y-%m-%d}_briefing.md"
    out.write_text(render_markdown(data, articles, now), encoding="utf-8")
    print(f"[3/3] 저장: {out}")

    if send_telegram(out.read_text(encoding="utf-8")):
        print("      텔레그램 전송 완료")
    else:
        print("      텔레그램 미설정 또는 실패 → 파일로 확인 (이 상태도 정상)")

    print("\n" + out.read_text(encoding="utf-8")[:1200])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
