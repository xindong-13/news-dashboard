"""刊別判斷、時間範圍、讀寫刊別 JSON 與 index.json。"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, time, timedelta
from pathlib import Path
from typing import Literal

from pipeline.config import EditionSettings
from pipeline.models import Edition, EditionIndex, EditionIndexEntry, EditionType
from pipeline.textutil import TAIPEI

EditionChoice = Literal["auto", "noon", "night"]
EDITION_ID_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})-(noon|night)$")


@dataclass(frozen=True)
class EditionPlan:
    edition_id: str
    edition_type: EditionType
    now: datetime  # 本次執行時間（台北時間）＝ 出刊時間 ＝ 範圍終點
    window_from: datetime
    previous_id: str | None  # 範圍起點是根據哪一刊；None 表示找不到，往回抓預設小時數


def _clock(hhmm: str) -> time:
    hh, mm = (int(x) for x in hhmm.split(":"))
    return time(hh, mm)


def is_late_night(now: datetime, settings: EditionSettings) -> bool:
    """台北時間午夜到凌晨：這時出刊算前一天的晚報。"""
    return now.astimezone(TAIPEI).time() < _clock(settings.late_night_until)


def detect_edition_type(now: datetime, settings: EditionSettings) -> EditionType:
    """依「實際執行時間」判斷刊別：凌晨算（前一天的）晚報，cutoff 之前算午報，之後算晚報。"""
    if is_late_night(now, settings):
        return "night"
    return "noon" if now.astimezone(TAIPEI).time() < _clock(settings.noon_cutoff) else "night"


def due_edition_id(now: datetime, settings: EditionSettings) -> str | None:
    """自動觸發用：現在「該出」的是哪一刊；不在任何一刊的時段內就是 None。

    午報 noon_open～noon_cutoff、晚報 night_open～午夜。觸發延遲到別的時段時，
    不會提早出下一刊，跨過午夜也不會出成隔天的刊。
    """
    now = now.astimezone(TAIPEI)
    clock = now.time()
    if _clock(settings.noon_open) <= clock < _clock(settings.noon_cutoff):
        return edition_id_for(now, "noon")
    if clock >= _clock(settings.night_open):
        return edition_id_for(now, "night")
    return None


def edition_id_for(now: datetime, edition_type: EditionType) -> str:
    return f"{now.astimezone(TAIPEI):%Y-%m-%d}-{edition_type}"


def list_edition_files(editions_dir: Path) -> list[Path]:
    return sorted(p for p in editions_dir.glob("*.json") if EDITION_ID_RE.match(p.stem))


def load_edition(path: Path) -> Edition:
    return Edition.model_validate_json(path.read_text(encoding="utf-8"))


def _previous_edition(editions_dir: Path, exclude_id: str, now: datetime) -> Edition | None:
    """找出時間在 now 之前、且不是本刊的最近一刊（同一刊重跑時不會拿自己當起點）。"""
    candidates: list[Edition] = []
    for p in reversed(list_edition_files(editions_dir)):  # 檔名可排序，新的在後
        if p.stem == exclude_id:
            continue
        try:
            ed = load_edition(p)
        except Exception:  # noqa: BLE001 - 壞掉的檔案就跳過
            continue
        if ed.window.to <= now:
            candidates.append(ed)
        if len(candidates) >= 3:
            break
    return max(candidates, key=lambda e: e.window.to, default=None)


def plan_edition(
    now: datetime, choice: EditionChoice, settings: EditionSettings, editions_dir: Path
) -> EditionPlan:
    now = now.astimezone(TAIPEI)
    etype: EditionType = detect_edition_type(now, settings) if choice == "auto" else choice
    # 凌晨出的晚報算前一天的，不然會佔掉今晚那一刊
    late = etype == "night" and is_late_night(now, settings)
    eid = edition_id_for(now - timedelta(days=1) if late else now, etype)

    prev = _previous_edition(editions_dir, eid, now)
    earliest = now - timedelta(hours=settings.max_window_hours)
    if prev is None:
        start, prev_id = now - timedelta(hours=settings.default_lookback_hours), None
    else:
        start, prev_id = max(prev.window.to.astimezone(TAIPEI), earliest), prev.edition_id
    return EditionPlan(eid, etype, now, start, prev_id)


def recent_source_urls(
    editions_dir: Path, exclude_id: str, now: datetime, days: int = 3
) -> set[str]:
    """最近幾天已經刊出過的來源網址，避免同一則新聞連續兩刊都出現。"""
    from pipeline.processing.normalize import normalize_url

    cutoff = (now - timedelta(days=days)).astimezone(TAIPEI).strftime("%Y-%m-%d")
    urls: set[str] = set()
    for p in list_edition_files(editions_dir):
        if p.stem == exclude_id or p.stem[:10] < cutoff:
            continue
        try:
            ed = load_edition(p)
        except Exception:  # noqa: BLE001
            continue
        for ev in ed.events:
            urls.update(normalize_url(s.url) for s in ev.sources)
    return urls


def previous_titles(
    editions_dir: Path, exclude_id: str, now: datetime, limit: int = 2
) -> list[str]:
    """前幾刊（在 now 之前出的、最多 limit 刊，預設剛好一整天）登過的標題，
    給最後檢查判斷「這件事登過了沒」。"""
    eds: list[Edition] = []
    for p in reversed(list_edition_files(editions_dir)):
        if p.stem == exclude_id:
            continue
        try:
            ed = load_edition(p)
        except Exception:  # noqa: BLE001
            continue
        if ed.window.to <= now:
            eds.append(ed)
        if len(eds) >= limit + 1:  # 檔名排序時同一天 night 在 noon 前面，多讀一刊再依時間挑
            break
    eds = sorted(eds, key=lambda e: e.window.to)[-limit:]
    return [ev.title_zh for ed in eds for ev in ed.events]


def write_edition(edition: Edition, data_dir: Path) -> Path:
    """寫出刊別 JSON（同一刊重跑會覆蓋）並更新 index.json。"""
    editions_dir = data_dir / "editions"
    editions_dir.mkdir(parents=True, exist_ok=True)
    path = editions_dir / f"{edition.edition_id}.json"
    # newline="\n"：Windows 上也寫 LF，和 Actions（Linux）產生的一致
    path.write_text(edition.to_json() + "\n", encoding="utf-8", newline="\n")
    update_index(data_dir / "index.json", edition)
    return path


def update_index(index_path: Path, edition: Edition) -> EditionIndex:
    if index_path.exists():
        index = EditionIndex.model_validate_json(index_path.read_text(encoding="utf-8"))
    else:
        index = EditionIndex()
    entry = EditionIndexEntry(
        edition_id=edition.edition_id,
        edition_type=edition.edition_type,
        published_at=edition.published_at,
        event_count=len(edition.events),
        degraded=edition.llm_usage.degraded,
    )
    entries = [e for e in index.editions if e.edition_id != edition.edition_id] + [entry]
    # 依刊別 ID 排序（日期＋noon 在 night 前），新的在前
    entries.sort(key=lambda e: (e.edition_id[:10], e.edition_type == "night"), reverse=True)
    index = EditionIndex(editions=entries)
    index_path.write_text(
        json.dumps(index.model_dump(mode="json"), ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    return index
