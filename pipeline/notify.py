"""出刊後推播：用 LINE 官方帳號（Messaging API）傳一張「焦點卡片」給自己。

卡片列出這一刊的焦點標題，點標題直接跳到網站上的那一則（`#e-<事件 ID>`），
底下一顆按鈕看整刊。推播只寫「發生什麼事」，「為什麼重要」留在網站上
（DECISIONS.md「推播改成焦點卡片」）。

GitHub Actions 在網站部署完才執行（連結才點得開）：
    uv run python -m pipeline.notify            # 傳最新一刊
    uv run python -m pipeline.notify --dry-run  # 只印出訊息（JSON），不傳

需要環境變數 LINE_CHANNEL_ACCESS_TOKEN、LINE_USER_ID（名稱見 settings.yaml 的 notify）。
沒設定就略過、結束碼 0；設定了但傳送失敗就結束碼 1，讓 Actions 亮紅燈（token 失效時才會發現）。

LINE 免費方案每月 200 則，一天兩刊約 62 則，夠用。
LINE 的 API 不是抓網頁，不走 PoliteClient（跟 LLM provider 一樣直接用 httpx）。
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Any

import httpx
from dotenv import load_dotenv

from pipeline.config import NotifySettings, load_settings
from pipeline.models import Edition, Event
from pipeline.processing.edition import list_edition_files, load_edition

log = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parent.parent
LINE_PUSH_URL = "https://api.line.me/v2/bot/message/push"
ALT_TEXT_LIMIT = 400  # 通知列和聊天列表顯示的文字
WEEKDAYS = "一二三四五六日"

# 分類名稱和顏色，跟網站一致（web/src/lib/data.ts 的 CATEGORIES、global.css 的 --c-*）
CATEGORY_STYLE = {
    "taiwan": ("台灣", "#0f9d6b"),
    "world": ("國際", "#2563eb"),
    "finance": ("財經", "#d97706"),
    "esports": ("電競", "#7c3aed"),
    "threads": ("Threads 熱議", "#db2777"),
}
ACCENT = "#2563eb"
MUTED = "#8a919c"


def edition_title(ed: Edition) -> str:
    d = date.fromisoformat(ed.edition_id[:10])
    label = "午報" if ed.edition_type == "noon" else "晚報"
    return f"{d.month}/{d.day}（{WEEKDAYS[d.weekday()]}）{label}"


def reading_minutes(ed: Edition) -> int:
    """跟網站刊頭的「約 N 分鐘」同一個算法（EditionView.astro）：每分鐘約 400 字，至少 1 分鐘。"""
    chars = sum(len(e.title_zh) + len(e.summary_zh or "") for e in ed.events)
    return max(1, round(chars / 400))


def pick_events(ed: Edition, n: int) -> list[Event]:
    """焦點（依 headlines 的順序）；沒有焦點時（例如沒經過 AI）改用重要度最高的幾則。"""
    by_id = {e.id: e for e in ed.events}
    picked = [by_id[h] for h in ed.headlines if h in by_id][:n]
    if not picked:
        picked = sorted(ed.events, key=lambda e: -e.importance)[:n]
    return picked


def edition_url(ed: Edition, settings: NotifySettings) -> str:
    return f"{settings.site_url}{ed.edition_id}.html"


def event_url(ed: Edition, ev: Event, settings: NotifySettings) -> str:
    # 網站上每張卡片的 id 是 e-<事件 ID>（EventCard.astro）
    return f"{edition_url(ed, settings)}#e-{ev.id}"


def alt_text(ed: Edition, events: list[Event]) -> str:
    """手機通知和聊天列表只看得到這段，所以直接放前幾則標題。"""
    text = f"📰 {edition_title(ed)}｜" + "／".join(e.title_zh for e in events[:3])
    return text if len(text) <= ALT_TEXT_LIMIT else text[: ALT_TEXT_LIMIT - 1] + "…"


def _event_row(ed: Edition, ev: Event, settings: NotifySettings) -> dict[str, Any]:
    label, color = CATEGORY_STYLE.get(ev.category, ("", MUTED))
    return {
        "type": "box",
        "layout": "horizontal",
        "spacing": "md",
        "action": {"type": "uri", "label": "看這則", "uri": event_url(ed, ev, settings)},
        "contents": [
            {
                "type": "box",
                "layout": "vertical",
                "flex": 1,
                "contents": [
                    {
                        "type": "text",
                        "text": f"{label}・後續" if ev.follow_up else label,
                        "size": "xxs",
                        "weight": "bold",
                        "color": color,
                    },
                    {
                        "type": "text",
                        "text": ev.title_zh,
                        "size": "sm",
                        "wrap": True,
                        "maxLines": 3,
                    },
                ],
            },
            {
                "type": "text",
                "text": "›",
                "size": "lg",
                "color": MUTED,
                "flex": 0,
                "gravity": "center",
            },
        ],
    }


def build_message(ed: Edition, settings: NotifySettings) -> dict[str, Any]:
    """LINE 的 Flex Message：刊名＋閱讀時間 → 焦點標題（可點）→ 其他幾則的分類 → 看全部。"""
    events = pick_events(ed, settings.max_headlines)
    shown = {e.id for e in events}
    rest: Counter[str] = Counter(e.category for e in ed.events if e.id not in shown)
    rest_text = "・".join(
        f"{label} {rest[c]}" for c, (label, _) in CATEGORY_STYLE.items() if rest[c]
    )
    has_why = any(e.why_it_matters for e in events)

    body: list[dict[str, Any]] = []
    for i, ev in enumerate(events):
        if i:
            body.append({"type": "separator"})
        body.append(_event_row(ed, ev, settings))
    hint = "點標題看那一則" + ("和「為什麼重要」" if has_why else "")
    if rest_text:
        hint += f"\n其他 {sum(rest.values())} 則：{rest_text}"
    body.append(
        {"type": "text", "text": hint, "size": "xxs", "color": MUTED, "wrap": True, "margin": "lg"}
    )

    bubble = {
        "type": "bubble",
        "size": "mega",
        "header": {
            "type": "box",
            "layout": "vertical",
            "paddingBottom": "0px",
            "contents": [
                {"type": "text", "text": f"📰 {edition_title(ed)}", "weight": "bold", "size": "lg"},
                {
                    "type": "text",
                    "text": f"{len(ed.events)} 則・約 {reading_minutes(ed)} 分鐘看完",
                    "size": "xs",
                    "color": MUTED,
                },
            ],
        },
        "body": {"type": "box", "layout": "vertical", "spacing": "md", "contents": body},
        "footer": {
            "type": "box",
            "layout": "vertical",
            "contents": [
                {
                    "type": "button",
                    "style": "primary",
                    "color": ACCENT,
                    "height": "sm",
                    "action": {
                        "type": "uri",
                        "label": f"看全部 {len(ed.events)} 則",
                        "uri": edition_url(ed, settings),
                    },
                }
            ],
        },
    }
    return {"type": "flex", "altText": alt_text(ed, events), "contents": bubble}


def send_line(
    message: dict[str, Any], token: str, to: str, client: httpx.Client | None = None
) -> None:
    own = client is None
    client = client or httpx.Client(timeout=20)
    try:
        r = client.post(
            LINE_PUSH_URL,
            headers={"Authorization": f"Bearer {token}"},
            json={"to": to, "messages": [message]},
        )
    finally:
        if own:
            client.close()
    if r.status_code != 200:
        # 401：token 錯或失效；400：LINE_USER_ID 錯或卡片格式不對；429：本月免費則數用完
        raise RuntimeError(f"LINE 推播失敗：HTTP {r.status_code} {r.text[:200]}")


def latest_edition(data_dir: Path) -> Edition | None:
    # 檔名排序不能用（"night" 字母序在 "noon" 前面），依日期＋午報／晚報排
    files = list_edition_files(data_dir / "editions")
    if not files:
        return None
    newest = max(files, key=lambda p: (p.stem[:10], p.stem.endswith("-night")))
    return load_edition(newest)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="出刊後推播到 LINE")
    ap.add_argument("--data-dir", type=Path, default=ROOT / "data")
    ap.add_argument("--dry-run", action="store_true", help="只印出訊息，不傳")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")

    load_dotenv(ROOT / ".env", override=False)
    settings = load_settings().notify
    if settings is None:
        log.info("settings.yaml 沒有 notify 設定，不推播")
        return 0
    ed = latest_edition(args.data_dir)
    if ed is None:
        log.info("還沒有任何一刊，不推播")
        return 0

    message = build_message(ed, settings)
    if args.dry_run:
        # 貼到 LINE 的 Flex Message Simulator 可以預覽卡片（只要 contents 那一段）
        print(message["altText"])
        print(json.dumps(message, ensure_ascii=False, indent=2))
        return 0

    token = os.environ.get(settings.line_token_env, "").strip()
    to = os.environ.get(settings.line_to_env, "").strip()
    if not token or not to:
        log.info("沒有設定 %s／%s，不推播", settings.line_token_env, settings.line_to_env)
        return 0
    try:
        send_line(message, token, to)
    except (RuntimeError, httpx.HTTPError) as e:
        log.error("%s", e)
        return 1
    log.info("已推播 %s 到 LINE", ed.edition_id)
    return 0


if __name__ == "__main__":
    sys.exit(main())
