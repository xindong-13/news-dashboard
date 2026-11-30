"""出刊推播：訊息內容、最新一刊的判斷、LINE API 呼叫（不連網路）。"""

import json

import httpx
import pytest

from pipeline.config import NotifySettings
from pipeline.models import Edition
from pipeline.notify import build_message, latest_edition, send_line

SETTINGS = NotifySettings(site_url="https://example.github.io/news/")


def _edition(eid: str, briefing=(), headlines=()) -> Edition:
    events = [
        {
            "id": f"evt_00{i}",
            "category": "taiwan",
            "importance": 3,
            "title_zh": f"標題{i}",
            "sources": [{"name": "中央社", "url": f"https://cna/{i}", "language": "zh-TW"}],
        }
        for i in range(1, 4)
    ]
    return Edition.model_validate(
        {
            "edition_id": eid,
            "edition_type": "night" if eid.endswith("night") else "noon",
            "published_at": f"{eid[:10]}T20:00:00+08:00",
            "window": {"from": f"{eid[:10]}T12:00:00+08:00", "to": f"{eid[:10]}T20:00:00+08:00"},
            "briefing": list(briefing),
            "headlines": list(headlines),
            "events": events,
        }
    )


def _texts(node) -> list[str]:
    """把卡片裡所有文字依序收集起來。"""
    if isinstance(node, dict):
        out = [node["text"]] if node.get("type") == "text" else []
        for v in node.values():
            out += _texts(v)
        return out
    if isinstance(node, list):
        return [t for v in node for t in _texts(v)]
    return []


def _uris(node) -> list[str]:
    if isinstance(node, dict):
        out = [node["uri"]] if "uri" in node else []
        for v in node.values():
            out += _uris(v)
        return out
    if isinstance(node, list):
        return [u for v in node for u in _uris(v)]
    return []


def test_card_lists_headlines_with_deep_links_not_briefing():
    ed = _edition("2026-11-22-night", briefing=["導讀不該出現"], headlines=["evt_002", "evt_001"])
    msg = build_message(ed, SETTINGS)
    assert msg["type"] == "flex"
    texts = _texts(msg["contents"])
    assert "📰 11/22（日）晚報" in texts
    assert "3 則・約 1 分鐘看完" in texts
    assert texts.index("標題2") < texts.index("標題1")
    assert not any("導讀不該出現" in t for t in texts)
    assert any("其他 1 則：台灣 1" in t for t in texts)  # 沒列出來的那則
    base = "https://example.github.io/news/2026-11-22-night.html"
    assert _uris(msg["contents"]) == [f"{base}#e-evt_002", f"{base}#e-evt_001", base]
    assert msg["altText"] == "📰 11/22（日）晚報｜標題2／標題1"


def test_card_without_headlines_uses_most_important():
    ed = _edition("2026-11-23-noon")
    ed.events[2].importance = 5
    msg = build_message(ed, NotifySettings(site_url="https://x/", max_headlines=1))
    assert msg["altText"] == "📰 11/23（一）午報｜標題3"
    assert _uris(msg["contents"])[0] == "https://x/2026-11-23-noon.html#e-evt_003"


def test_latest_edition_night_after_noon(tmp_path):
    d = tmp_path / "editions"
    d.mkdir()
    for eid in ["2026-11-21-night", "2026-11-22-noon", "2026-11-22-night"]:
        (d / f"{eid}.json").write_text(_edition(eid).to_json(), encoding="utf-8")
    assert latest_edition(tmp_path).edition_id == "2026-11-22-night"


def test_send_line_request_and_errors():
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen["auth"] = req.headers["authorization"]
        seen["body"] = json.loads(req.content)
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(handler)) as c:
        send_line({"type": "text", "text": "你好"}, "tok", "U123", client=c)
    assert seen["auth"] == "Bearer tok"
    assert seen["body"] == {"to": "U123", "messages": [{"type": "text", "text": "你好"}]}

    with httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(401))) as c:
        with pytest.raises(RuntimeError, match="401"):
            send_line({"type": "text", "text": "你好"}, "bad", "U123", client=c)
