r"""Atlas 的独立数据更新器：抓 Artificial Analysis，维护本地模型与价格数据。

设计要点
--------
- **完全独立**：只用 Python 标准库，无第三方依赖，可直接放进 GitHub Actions 每天定时运行。
- 数据落两处：
    data/models.json   给人看、给脚本读的规范数据
    data.js            window.__MODEL_ATLAS__ = {...}; 供 index.html 直接 <script> 加载
  data.js 永远由 models.json 生成，不手改。
- 抓取来源（AA 页面把服务端 JSON 转义后内嵌在 HTML 里）：
    /trends 与 /models      发现模型；首屏截断时以详情页发布目录和历史对比页补充
    /models/<slug>         取该模型全部 effort 变体的分数与价格
  解析用「花括号平衡扫描 + json.JSONDecoder().raw_decode」，不依赖脆弱的正则。
- 同一 slug 取 progressIndex 最高的变体及其价格；页面没有的价格记 null，不编造。
- 保留项目的异常分规则：某模型与「前后 120 天邻域」的中位分差超过 90 就丢弃该分数
  （AA 的 IRT 估计偶尔会给出离谱值）。
- 礼貌增量：先看目录，再只抓「新 slug / 缺价格 / 超过 7 天没刷新」的模型页；
  默认最多 40 个、间隔 1.2 秒，可用 --max-fetches 调整。
- 安全闸门：在线目录总数 < 50，或比本地已有模型数骤减超过 20%，拒绝覆盖并退出码 1。
- 原子写入；内容没有变化时不动 mtime，方便 GitHub Actions 判断有没有 diff。

用法::

    python scripts/seed_from_registry.py           # 第一次：从 registry.json 建骨架
    python scripts/update_data.py                  # 日常增量（最多 40 个详情页）
    python scripts/update_data.py --max-fetches 300  # 一次性补齐价格
    python scripts/update_data.py --offline        # 不联网，只重建 data.js
    python scripts/update_data.py --check          # 只报告，不写文件
"""

from __future__ import annotations

import argparse
import json
import os
import re
import statistics
import sys
import tempfile
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from email.utils import parsedate_to_datetime
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

ATLAS_DIR = Path(__file__).resolve().parents[1]
DATA_FILE = ATLAS_DIR / "data" / "models.json"
DATA_JS = ATLAS_DIR / "data.js"

BASE_URL = "https://artificialanalysis.ai"
SOURCE_URL = BASE_URL + "/trends"
LIST_URLS = (BASE_URL + "/trends", BASE_URL + "/models")
DETAIL_URL = BASE_URL + "/models/"
METRIC = "Artificial Analysis Progress Index v1"

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

REQUEST_INTERVAL = 1.2        # 两次请求之间的礼貌间隔（秒）
REQUEST_TIMEOUT = 45          # 单次请求超时（秒）
DEFAULT_MAX_FETCHES = 40      # 日常增量默认最多抓多少个详情页
STALE_DAYS = 7                # 超过这么多天没刷新，就重新抓
OUTLIER_DAYS = 120            # 邻域半径（天）
OUTLIER_DELTA = 90.0          # 与邻域中位分的最大允许偏差
MIN_CATALOG_TOTAL = 50        # 在线目录少于这么多，判定抓取失败
MAX_CATALOG_DROP = 0.20       # 比本地模型数骤减超过 20%，拒绝覆盖

JS_MARKER = "window.__MODEL_ATLAS__"
JS_HEADER = "/* 由 scripts/update_data.py 从 data/models.json 自动生成，请勿手改。 */\n"

# 厂商配色表：固定各厂商主色，保持多图表视觉辨识度一致。
COLORS = {
    "OpenAI": "#1f8a70",
    "Anthropic": "#d1603d",
    "Google": "#3b6fb6",
    "Meta": "#7b4fa0",
    "DeepSeek": "#3f3d9e",
    "Kimi": "#8a3fa0",
    "MiniMax": "#c0437e",
    "Z AI": "#2f7d5b",
    "SpaceXAI": "#c98a2e",
    "Alibaba": "#b3403a",
    "Tencent": "#2b6f8f",
    "Mistral": "#6b7280",
    "NVIDIA": "#2f7d32",
    "Amazon": "#9a6b1f",
    "Institute of Foundation Models": "#5f6b7a",
    "Thinking Machines": "#5a5a5a",
    "InclusionAI": "#7a5c1f",
    "Reflection": "#4f6b5a",
    "Upstage": "#6a4f8f",
    "Microsoft": "#2b5f8f",
    "xAI": "#c98a2e",
}
DEFAULT_COLOR = "#8a8f98"

FOCUS_CREATORS = ["OpenAI", "Anthropic", "Google", "SpaceXAI", "DeepSeek", "Kimi", "Z AI", "MiniMax"]

HISTORY_ANCHORS = [
    ("gpt-3-5-turbo", "GPT-3.5"),
    ("gpt-4", "GPT-4"),
    ("o1", "o1"),
    ("deepseek-r1", "DeepSeek-R1"),
    ("grok-4", "Grok 4"),
    ("gpt-5", "GPT-5"),
    ("kimi-k2-thinking", "Kimi K2 Thinking"),
    ("glm-4-7", "GLM-4.7"),
    ("minimax-m2-1", "MiniMax-M2.1"),
    ("claude-fable-5-2", "Fable 5.2"),
]

MODEL_FIELDS = (
    "slug",
    "name",
    "creator",
    "released",
    "score",
    "input_price",
    "output_price",
    "blended_price",
    "effort",
    "context_window",
    "open_weights",
    "url",
    "fetched_at",
)


class CatalogError(RuntimeError):
    """在线目录不可信（太少或骤减），拒绝覆盖本地数据。"""


# ---------------------------------------------------------------- 小工具


def _today() -> str:
    return datetime.now(timezone.utc).date().isoformat()


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _num(value) -> float | None:
    """把价格/分数转成 float；None 和 bool 都不算数字。"""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, (int, float)):
        return round(float(value), 4)
    if isinstance(value, str):
        try:
            return round(float(value.strip()), 4)
        except ValueError:
            return None
    return None


def _int_or_none(value) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    if isinstance(value, str):
        try:
            return int(float(value.strip()))
        except ValueError:
            return None
    return None


def _date_or_empty(value) -> str:
    text = str(value or "").strip()[:10]
    try:
        date.fromisoformat(text)
    except ValueError:
        return ""
    return text


def _release_name(name) -> str:
    """把 "GPT-5 (High)" 这类变体名还原成发布名 "GPT-5"。"""
    text = re.sub(r"\s*\([^)]*\)\s*$", "", str(name or "")).strip()
    return text or str(name or "").strip()


def _creator_name(creator) -> str:
    if isinstance(creator, dict):
        return str(creator.get("name") or creator.get("slug") or "").strip()
    return str(creator or "").strip()


# ---------------------------------------------------------------- 页面解析


def _unescape_html(html: str) -> str:
    """AA 把内嵌 JSON 的引号写成 \"，先还原成普通引号再交给 JSON 解码器。"""
    return html.replace('\\"', '"')


def _embedded_objects(text: str):
    """扫描文本中内嵌的 JSON 对象，产出 (起始下标, dict)。

    先找关键字段，再往回找最近的 "{"，用 raw_decode 尝试解析；失败就继续往左。
    这样得到的是「包含该字段的最内层对象」，不会把外层包装也当成模型。
    """
    decoder = json.JSONDecoder()
    seen: set[int] = set()
    for key in ("releaseDate", "progressIndex"):
        needle = '"%s"' % key
        pos = 0
        while True:
            hit = text.find(needle, pos)
            if hit < 0:
                break
            start = text.rfind("{", max(0, hit - 6000), hit)
            found = None
            tries = 0
            while start != -1 and tries < 60:
                try:
                    obj, end = decoder.raw_decode(text, start)
                except ValueError:
                    obj = None
                if isinstance(obj, dict) and key in obj:
                    found = (start, end, obj)
                    break
                start = text.rfind("{", max(0, hit - 6000), start)
                tries += 1
            if found is None:
                pos = hit + 1
                continue
            start, end, obj = found
            if start not in seen:
                seen.add(start)
                yield start, obj
            pos = max(end, hit + 1)


def _record_catalog(catalog: dict, obj: dict) -> None:
    slug = str(obj.get("slug") or "").strip()
    released = _date_or_empty(obj.get("releaseDate"))
    if not slug or not released:
        return
    release = obj.get("release") if isinstance(obj.get("release"), dict) else {}
    release_slug = str(release.get("slug") or "").strip()
    if release_slug and release_slug != slug:
        # 带 release 的分数对象是 effort 变体（如 gpt-5-medium），slug 不等于发布名；
        # 目录只登记发布级 slug，否则会把每个 effort 都当成一个"新模型"。
        return
    name = str(release.get("name") or "").strip() or _release_name(obj.get("name") or slug)
    creator = _creator_name(obj.get("creator")) or "Unknown"
    entry = catalog.get(slug) or {}
    # 已废弃标记只增不减：任一条记录说废弃，就按废弃处理。
    deprecated = bool(entry.get("deprecated")) or bool(obj.get("deprecated"))
    catalog[slug] = {
        "slug": slug,
        "name": entry.get("name") or name or slug,
        "creator": entry.get("creator") or creator,
        "released": entry.get("released") or released,
        "deprecated": deprecated,
    }


def _normalize_variant(obj: dict) -> dict | None:
    score = obj.get("progressIndex")
    if isinstance(score, bool) or not isinstance(score, (int, float)):
        return None
    release = obj.get("release") if isinstance(obj.get("release"), dict) else {}
    slug = str(release.get("slug") or obj.get("slug") or "").strip()
    if not slug:
        return None
    effort = obj.get("effort") if isinstance(obj.get("effort"), dict) else {}
    open_weights = obj.get("isOpenWeights")
    return {
        "slug": slug,
        "name": str(release.get("name") or _release_name(obj.get("name")) or slug),
        "creator": _creator_name(obj.get("creator")) or "Unknown",
        "released": _date_or_empty(obj.get("releaseDate")),
        "score": round(float(score), 1),
        "input_price": _num(obj.get("price1mInputTokens")),
        "output_price": _num(obj.get("price1mOutputTokens")),
        "blended_price": _num(obj.get("price1mBlended7To2To1")),
        "effort": str(effort.get("label") or effort.get("slug") or "").strip() or None,
        "context_window": _int_or_none(obj.get("contextWindowTokens")),
        "open_weights": open_weights if isinstance(open_weights, bool) else None,
    }


def parse_page(html: str) -> tuple[dict, list[dict]]:
    """解析一个 AA 页面，返回 (目录信息, 带分数的变体列表)。"""
    text = _unescape_html(html)
    catalog: dict[str, dict] = {}
    variants: list[dict] = []
    for _start, obj in _embedded_objects(text):
        if obj.get("slug"):
            _record_catalog(catalog, obj)
        variant = _normalize_variant(obj)
        if variant:
            variants.append(variant)
    return catalog, variants


def pick_best_variant(variants: list[dict]) -> dict | None:
    """同一发布取 progressIndex 最高的变体；分数相同时优先有价格的。"""
    if not variants:
        return None
    return max(
        variants,
        key=lambda item: (
            item["score"],
            item["input_price"] is not None,
            item["output_price"] is not None,
        ),
    )


# ---------------------------------------------------------------- 模型记录


def make_model(
    slug: str,
    name: str = "",
    creator: str = "",
    released: str = "",
    score: float | None = None,
    input_price: float | None = None,
    output_price: float | None = None,
    blended_price: float | None = None,
    effort: str | None = None,
    context_window: int | None = None,
    open_weights: bool | None = None,
    fetched_at: str | None = None,
) -> dict:
    return {
        "slug": slug,
        "name": name or slug,
        "creator": creator or "Unknown",
        "released": _date_or_empty(released),
        "score": _num(score),
        "input_price": _num(input_price),
        "output_price": _num(output_price),
        "blended_price": _num(blended_price),
        "effort": effort or None,
        "context_window": _int_or_none(context_window),
        "open_weights": open_weights if isinstance(open_weights, bool) else None,
        "url": DETAIL_URL + quote(slug, safe="-._~"),
        "fetched_at": fetched_at or None,
    }


def normalize_record(raw: dict) -> dict:
    slug = str(raw.get("slug") or "").strip()
    return make_model(
        slug=slug,
        name=str(raw.get("name") or slug),
        creator=str(raw.get("creator") or "Unknown"),
        released=raw.get("released"),
        score=raw.get("score"),
        input_price=raw.get("input_price"),
        output_price=raw.get("output_price"),
        blended_price=raw.get("blended_price"),
        effort=str(raw.get("effort") or "").strip() or None,
        context_window=raw.get("context_window"),
        open_weights=raw.get("open_weights"),
        fetched_at=str(raw.get("fetched_at") or "").strip() or None,
    )


def sorted_records(models: dict[str, dict]) -> list[dict]:
    def key(item):
        return (
            item.get("released") or "9999-99-99",
            -(item.get("score") or 0.0),
            item.get("slug") or "",
        )

    return [normalize_record(models[slug]) for slug in sorted(models, key=lambda s: key(models[s]))]


def load_store(path: Path | None = None) -> tuple[dict, dict]:
    """读取 models.json；不存在返回空。"""
    target = Path(path) if path is not None else DATA_FILE
    if not target.exists():
        return {}, {}
    data = json.loads(target.read_text(encoding="utf-8"))
    models: dict[str, dict] = {}
    for raw in data.get("models") or []:
        record = normalize_record(raw)
        if record["slug"]:
            models[record["slug"]] = record
    return models, data.get("meta") or {}


def priced_count(models) -> int:
    records = models.values() if isinstance(models, dict) else models
    return sum(1 for item in records if item.get("input_price") is not None and item.get("output_price") is not None)


# ---------------------------------------------------------------- 合并与过滤


def merge_catalog(models: dict[str, dict], catalog: dict, since: str = "") -> list[str]:
    """把目录里新增的模型补进骨架。

    since 是本地已有模型的最新发布日：只导入这之后的新模型，避免第一次更新
    就把 AA 历史上几百个旧模型/小模型全灌进来。长时间离线后仍能补齐，因为
    比较的是发布日而不是「上次运行时间」。
    """
    added: list[str] = []
    for slug, info in catalog.items():
        model = models.get(slug)
        if model is not None:
            # 已有模型只用目录补空字段，绝不覆盖抓到的价格与分数。
            if not model.get("name") or model["name"] == slug:
                model["name"] = info.get("name") or model["name"]
            if not model.get("creator") or model["creator"] == "Unknown":
                model["creator"] = info.get("creator") or model["creator"]
            if not model.get("released"):
                model["released"] = info.get("released") or ""
            continue
        released = info.get("released") or ""
        if not released:
            continue
        if info.get("deprecated"):
            continue
        if since and released < since:
            continue
        models[slug] = make_model(
            slug=slug,
            name=info.get("name") or slug,
            creator=info.get("creator") or "Unknown",
            released=released,
        )
        added.append(slug)
    return added


def neighborhood_median(models: dict[str, dict], slug: str, day: date, radius: int = OUTLIER_DAYS) -> float | None:
    neighbours = []
    for other_slug, item in models.items():
        if other_slug == slug or item.get("score") is None:
            continue
        try:
            other_day = date.fromisoformat(item.get("released") or "")
        except ValueError:
            continue
        if abs((other_day - day).days) <= radius:
            neighbours.append(float(item["score"]))
    if len(neighbours) < 3:
        return None
    return statistics.median(neighbours)


def apply_outlier_filter(models: dict[str, dict]) -> list[tuple[str, float, float]]:
    """邻域中位偏差 > 90 的分数置空；返回被丢弃的 (slug, 分数, 中位数)。"""
    dropped: list[tuple[str, float, float]] = []
    for slug, item in list(models.items()):
        if item.get("score") is None:
            continue
        try:
            day = date.fromisoformat(item.get("released") or "")
        except ValueError:
            continue
        median = neighborhood_median(models, slug, day)
        if median is None:
            continue
        if abs(float(item["score"]) - median) > OUTLIER_DELTA:
            dropped.append((slug, float(item["score"]), float(median)))
            item["score"] = None
    return dropped


def check_catalog_health(catalog: dict, previous_total: int) -> None:
    total = len(catalog)
    if total < MIN_CATALOG_TOTAL:
        raise CatalogError(f"在线目录只解析到 {total} 个模型（少于 {MIN_CATALOG_TOTAL}），拒绝覆盖")
    if previous_total and total < previous_total * (1.0 - MAX_CATALOG_DROP):
        raise CatalogError(
            f"在线目录 {total} 个，比本地 {previous_total} 个骤减超过 {int(MAX_CATALOG_DROP * 100)}%，拒绝覆盖"
        )


# ---------------------------------------------------------------- 写入


def write_if_changed(path: Path, text: str) -> bool:
    """内容相同就不写，保持 mtime；不同则临时文件 + os.replace 原子替换。"""
    target = Path(path)
    if target.exists():
        try:
            if target.read_text(encoding="utf-8") == text:
                return False
        except OSError:
            pass
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=target.name + ".", suffix=".tmp", dir=str(target.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, target)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise
    return True


def serialize_store(models: dict[str, dict], updated: str, pending=None) -> str:
    records = sorted_records(models)
    payload = {
        "meta": {
            "source": SOURCE_URL,
            "metric": METRIC,
            "updated": updated,
            "total": len(records),
            "priced": priced_count(records),
        },
        "models": records,
    }
    if pending:
        payload["meta"]["pending"] = pending
    return json.dumps(payload, ensure_ascii=False, indent=1) + "\n"


def build_js_payload(meta: dict, records: list[dict]) -> dict:
    return {
        "meta": meta,
        "colors": dict(COLORS),
        "default_color": DEFAULT_COLOR,
        "focus_creators": list(FOCUS_CREATORS),
        "anchors": [[slug, label] for slug, label in HISTORY_ANCHORS],
        "models": records,
    }


def serialize_js(meta: dict, records: list[dict]) -> str:
    body = json.dumps(build_js_payload(meta, records), ensure_ascii=False, separators=(",", ":"))
    return JS_HEADER + JS_MARKER + " = " + body + ";\n"


def save_store(models: dict[str, dict], updated: str, pending=None) -> dict:
    records = sorted_records(models)
    meta = {
        "source": SOURCE_URL,
        "metric": METRIC,
        "updated": updated,
        "total": len(records),
        "priced": priced_count(records),
    }
    if pending:
        meta["pending"] = pending
    wrote_json = write_if_changed(DATA_FILE, serialize_store(models, updated, pending))
    wrote_js = write_if_changed(DATA_JS, serialize_js(meta, records))
    return {"total": len(records), "priced": meta["priced"], "changed": wrote_json or wrote_js}


def read_js_payload(path: Path | None = None) -> dict | None:
    target = Path(path) if path is not None else DATA_JS
    try:
        text = target.read_text(encoding="utf-8")
    except OSError:
        return None
    at = text.find(JS_MARKER)
    if at < 0:
        return None
    brace = text.find("{", at)
    if brace < 0:
        return None
    try:
        payload, _ = json.JSONDecoder().raw_decode(text[brace:])
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


# ---------------------------------------------------------------- 抓取


def fetch_text(url: str) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml",
            "Accept-Language": "en-US,en;q=0.9",
        },
    )
    with urllib.request.urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        raw = response.read()
        charset = response.headers.get_content_charset() or "utf-8"
    return raw.decode(charset, "replace")


def fetch_page(url: str) -> str:
    """抓页面；网络抖动（SSL EOF / 超时）重试一次，仍失败才抛错。"""
    try:
        return fetch_text(url)
    except (urllib.error.URLError, OSError):
        time.sleep(2.0)
        return fetch_text(url)


def _parse_time(value: str | None) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def fetch_reason(model: dict, now: datetime) -> str | None:
    """判断是否抓详情页：近 14 天发布的按 UTC 日刷新，历史型号按 7 天轮换。

    「缺价格」只针对还没成功抓过的模型：AA 不少老模型页面上本来就没有价格，
    如果永远按缺价重抓，每天的名额会被同一批模型占满。抓过一次后（fetched_at 有值）
    就按 7 天新鲜度轮换，价格仍然缺就保持 null。
    """
    fetched = _parse_time(model.get("fetched_at"))
    if fetched is None:
        if model.get("input_price") is None or model.get("output_price") is None:
            return "missing_price"
        return "stale"
    released = _date_or_empty(model.get("released"))
    recent = released and 0 <= (now.date() - date.fromisoformat(released)).days <= 14
    if (recent and now.date() > fetched.date()) or now - fetched >= timedelta(days=STALE_DAYS):
        return "stale"
    return None


def build_fetch_plan(models: dict[str, dict], new_slugs: list[str], now: datetime) -> list[tuple[str, str]]:
    new_set = set(new_slugs)
    priority = {"new": 0, "missing_price": 1, "stale": 2}
    plan: list[tuple[str, str]] = []
    for slug, model in models.items():
        reason = "new" if slug in new_set else fetch_reason(model, now)
        if reason:
            plan.append((slug, reason))
    # 新的优先，其次缺价格，最后才轮到过期刷新；同类里新发布的、分数高的先抓。
    plan.sort(
        key=lambda item: (
            priority[item[1]],
            _reverse_date(models[item[0]].get("released")),
            -(models[item[0]].get("score") or 0.0),
        )
    )
    return plan


def _reverse_date(value: str | None) -> int:
    try:
        return -date.fromisoformat(value or "").toordinal()
    except ValueError:
        return 10**9


def apply_variant(model: dict, variant: dict, fetched_at: str) -> None:
    model["score"] = variant["score"]
    model["input_price"] = variant["input_price"]
    model["output_price"] = variant["output_price"]
    model["blended_price"] = variant["blended_price"]
    model["effort"] = variant["effort"]
    model["context_window"] = variant["context_window"]
    model["open_weights"] = variant["open_weights"]
    model["fetched_at"] = fetched_at
    if not model.get("name") or model["name"] == model["slug"]:
        model["name"] = variant.get("name") or model["name"]
    if not model.get("creator") or model["creator"] == "Unknown":
        model["creator"] = variant.get("creator") or model["creator"]
    if not model.get("released"):
        model["released"] = variant.get("released") or ""


def fetch_details(models: dict[str, dict], plan: list[tuple[str, str]], max_fetches: int, interval: float = REQUEST_INTERVAL):
    """按计划抓详情页；返回 (取到数据数, 页面无数据数, 网络失败列表)。"""
    fetched = 0
    empty = 0
    failures: list[tuple[str, str]] = []
    todo = plan[: max(0, max_fetches)]
    for index, (slug, reason) in enumerate(todo, 1):
        url = DETAIL_URL + quote(slug, safe="-._~")
        try:
            html = fetch_page(url)
            _catalog, variants = parse_page(html)
            own = [item for item in variants if item["slug"] == slug]
            best = pick_best_variant(own)
            if best is None and slug not in _catalog:
                raise ValueError("详情页未找到对应发布记录")
            if best is None:
                # 页面能打开、只是没有该模型的分数/价格：记下抓取时间，
                # 按新旧模型的刷新周期再试，不伪装成网络失败。
                models[slug]["fetched_at"] = _now_iso()
                empty += 1
                print(f"[{index}/{len(todo)}] {slug} 页面无分数数据（{reason}，按周期重试）")
            else:
                apply_variant(models[slug], best, _now_iso())
                fetched += 1
                print(
                    f"[{index}/{len(todo)}] {slug} 分数 {best['score']:.1f} · "
                    f"输入 {best['input_price']} / 输出 {best['output_price']} · {best['effort'] or '默认'}"
                )
        except (urllib.error.URLError, OSError, ValueError) as exc:
            failures.append((slug, str(exc)))
            print(f"[{index}/{len(todo)}] {slug} 抓取失败：{exc}")
        if index < len(todo):
            time.sleep(interval)
    return fetched, empty, failures


# ---------------------------------------------------------------- 主流程


def _catalog_from_pages(pages: list[str]) -> dict:
    catalog: dict[str, dict] = {}
    for html in pages:
        page_catalog, _variants = parse_page(html)
        for slug, info in page_catalog.items():
            current = catalog.get(slug)
            if current is None:
                catalog[slug] = info
            else:
                current["deprecated"] = current.get("deprecated") or info.get("deprecated")
                if not current.get("name") or current["name"] == slug:
                    current["name"] = info.get("name") or current["name"]
                if not current.get("creator") or current["creator"] == "Unknown":
                    current["creator"] = info.get("creator") or current["creator"]
    return catalog


def _fetch_landing() -> list[str]:
    pages: list[str] = []
    errors: list[str] = []
    for url in LIST_URLS:
        try:
            pages.append(fetch_text(url))
            print(f"[目录] 已读取 {url}（{len(pages[-1])} 字符）")
        except (urllib.error.URLError, OSError) as exc:
            errors.append(f"{url}: {exc}")
            print(f"[目录] 读取失败 {url}：{exc}", file=sys.stderr)
    if not pages:
        raise RuntimeError("趋势页和模型页都读取失败：" + "；".join(errors))
    return pages


def discover_catalog(pages: list[str], previous_total: int) -> dict:
    """首屏有时仅展示精选模型；从详情页发布选择器及对比页补齐，仍按线上记录验收。"""
    catalog = _catalog_from_pages(pages)
    try:
        check_catalog_health(catalog, previous_total)
        return catalog
    except CatalogError as exc:
        print(f"[目录] 首屏不完整：{exc}；尝试补充发布目录")

    candidates = sorted(catalog.values(), key=lambda row: row["released"], reverse=True)
    for row in [r for r in candidates if not r["deprecated"] and re.fullmatch(r"[A-Za-z0-9._-]+", r["slug"])][:2]:
        try:
            page = fetch_page(DETAIL_URL + row["slug"])
            releases, _ = parse_page(page)
            if row["slug"] in releases and len(releases) >= MIN_CATALOG_TOTAL:
                pages = [*pages, page]
                print(f"[目录] 详情页 {row['slug']}：{len(releases)} 个发布")
                break
        except (OSError, ValueError) as exc:
            print(f"[目录] 详情索引不可用：{exc}", file=sys.stderr)
    else:
        raise CatalogError("无法验证 AA 发布目录，保留原数据")
    # 独立的历史对比页含旧款发布。不要用本地库或无日期的站点地图凑足数量。
    try:
        pages.append(fetch_page(BASE_URL + "/models/open-source"))
    except (OSError, ValueError) as exc:
        print(f"[目录] 历史对比页不可用：{exc}", file=sys.stderr)
    catalog = _catalog_from_pages(pages)
    check_catalog_health(catalog, previous_total)
    return catalog


def _changed_reason(previous: dict[str, dict], current: dict[str, dict]) -> bool:
    return json.dumps(sorted_records(previous), ensure_ascii=False, sort_keys=True) != json.dumps(
        sorted_records(current), ensure_ascii=False, sort_keys=True
    )


def run_offline(check: bool) -> int:
    models, meta = load_store()
    if not models:
        print("[离线] data/models.json 不存在，先运行 seed_from_registry.py", file=sys.stderr)
        return 1
    if check:
        print(
            f"[检查] 本地 {len(models)} 个模型 · 有价格 {priced_count(models)} 个 · "
            f"数据日期 {meta.get('updated') or '—'}"
        )
        return 0
    before = {slug: dict(item) for slug, item in models.items()}
    dropped = apply_outlier_filter(models)
    changed = _changed_reason(before, models)
    updated = _today() if changed else (meta.get("updated") or _today())
    result = save_store(models, updated, meta.get("pending"))
    print(
        f"[离线] {'已重建' if result['changed'] else '无变化'} · {result['total']} 个模型 · "
        f"有价格 {result['priced']} 个 · {updated}"
    )
    if dropped:
        print(f"[离线] 异常分过滤丢弃 {len(dropped)} 条")
    return 0


DEEPSEEK_NEWS = "https://api-docs.deepseek.com/updates/"
OPENAI_NEWS = "https://openai.com/news/rss.xml"


def announcement(name: str, creator: str, day: str, link: str) -> dict:
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
    return {"slug": slug, "name": name, "creator": creator, "released": day, "source": link}


def deepseek_releases(html: str) -> list[dict]:
    # 只读日期下的发布标题，避免把正文的对照组或导航栏也识别为新模型。
    result = []
    day = ""
    for level, body in re.findall(r"<h([23])\b[^>]*>(.*?)</h\1>", html, re.S | re.I):
        title = re.sub(r"<[^>]+>", "", body).replace("\u200b", "").strip()
        if level == "2":
            day = _date_or_empty(title.removeprefix("Date:").strip())
            continue
        match = re.fullmatch(r"(DeepSeek[- ]V\d+(?:\.\d+)*(?:[- ](?:Flash|Pro|Lite|Max|\d{4}))*)(?: Update| Release)?", title, re.I)
        if day and match:
            result.append(announcement(match[1].replace("-", " "), "DeepSeek", day, DEEPSEEK_NEWS + "#date-" + day))
    return result


def openai_releases(xml: str) -> list[dict]:
    result = []
    for item in ET.fromstring(xml).findall("./channel/item"):
        title = re.sub("[‑–‐]", "-", item.findtext("title", ""))
        model = re.fullmatch(r"Introducing (GPT-\d+(?:\.\d+)?)(?: ([A-Za-z]+)(?: and ([A-Za-z]+))?)?", title)
        link = item.findtext("link", "")
        if not model or not link.startswith("https://openai.com/index/"):
            continue
        try:
            day = parsedate_to_datetime(item.findtext("pubDate", "")).date().isoformat()
        except (TypeError, ValueError, OverflowError):
            continue
        for suffix in [model[2] or "", model[3]]:
            if suffix is not None:
                result.append(announcement((model[1] + " " + suffix).strip(), "OpenAI", day, link))
    return result


def release_watch(previous: list[dict]) -> tuple[dict, list[str]]:
    # 仅首次发现时限制公告年龄；暂时断网或公告滚出列表不会删除旧的待测项。
    watch = {r["slug"]: r for r in previous}
    warnings = []
    today = date.fromisoformat(_today())
    for url, parse in [(DEEPSEEK_NEWS, deepseek_releases), (OPENAI_NEWS, openai_releases)]:
        try:
            rows = parse(fetch_text(url))
            if not rows:
                raise ValueError("未识别到发布标题")
            for row in rows:
                if 0 <= (today - date.fromisoformat(row["released"])).days <= 14:
                    watch[row["slug"]] = row
        except (OSError, ValueError, ET.ParseError) as exc:
            warnings.append(url)
            print(f"[公告] {url} 暂不可用：{exc}，沿用缓存", file=sys.stderr)
    return watch, warnings


def unscored(watch: dict, models: dict) -> list[dict]:
    return sorted((row for slug, row in watch.items() if models.get(slug, {}).get("score") is None),
                  key=lambda row: (row["released"], row["slug"]), reverse=True)


def run_online(max_fetches: int, check: bool, report: dict | None = None) -> int:
    models, meta = load_store()
    if not models:
        print("[更新] data/models.json 不存在，先运行 seed_from_registry.py", file=sys.stderr)
        return 1
    previous = {slug: dict(item) for slug, item in models.items()}
    previous_total = len(models)

    try:
        pages = _fetch_landing()
    except Exception as exc:
        print(f"[更新] 目录读取失败：{exc}", file=sys.stderr)
        return 1

    try:
        catalog = discover_catalog(pages, previous_total)
    except CatalogError as exc:
        print(f"[更新] {exc}", file=sys.stderr)
        return 1

    since = max((item.get("released") or "" for item in models.values()), default="")
    # 留出补录窗口：AA 可能在更新款发布后才收录上一款。
    if since:
        since = (date.fromisoformat(since) - timedelta(days=7)).isoformat()
    watch, warnings = release_watch(meta.get("pending", []))
    added = merge_catalog(models, catalog, since=since)
    # 即使测评晚到数周，也要补录已在官方公告中跟踪的型号。
    added += merge_catalog(models, {k: catalog[k] for k in watch if k in catalog and k not in models})
    print("[公告] 待测评：" + ("、".join(r["name"] for r in unscored(watch, models)) or "无"))
    plan = build_fetch_plan(models, added, datetime.now(timezone.utc))
    missing_price = sum(1 for _slug, reason in plan if reason == "missing_price")
    stale = sum(1 for _slug, reason in plan if reason == "stale")
    print(
        f"[更新] 目录 {len(catalog)} 个发布 · 本地 {previous_total} 个 · 新增 {len(added)} 个 · "
        f"缺价 {missing_price} · 待刷新 {stale} · 本次最多抓 {min(max_fetches, len(plan))} 个"
    )
    if added:
        print("[更新] 新增：" + "、".join(sorted(added)[:12]) + ("…" if len(added) > 12 else ""))

    if check:
        print("[检查] 只报告，不写入")
        return 0

    fetched, empty, failures = fetch_details(models, plan, max_fetches)
    if plan and fetched == 0 and empty == 0:
        print("[更新] 所有详情页都抓取失败（网络错误），保留原数据", file=sys.stderr)
        return 1

    dropped = apply_outlier_filter(models)
    pending = unscored(watch, models)
    changed = _changed_reason(previous, models) or pending != meta.get("pending", [])
    updated = _today() if changed else (meta.get("updated") or _today())
    result = save_store(models, updated, pending)
    if report is not None:
        report.update(failures=len(failures), news_errors=len(warnings), total=len(models), updated=updated)
    print(
        f"[更新] {'已写入' if result['changed'] else '无变化'} · {result['total']} 个模型 · "
        f"有价格 {result['priced']} 个 · 抓取成功 {fetched} 个 · 无数据 {empty} 个 · 失败 {len(failures)} 个 · {updated}"
    )
    if dropped:
        print("[更新] 异常分过滤丢弃：" + "、".join(f"{slug}({score:.1f} vs 中位 {median:.1f})" for slug, score, median in dropped))
    if failures:
        print("[更新] 失败清单（下次会重试）：")
        for slug, reason in failures:
            print(f"  - {slug}: {reason}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="更新 atlas 的模型与价格数据（Artificial Analysis）",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument("--max-fetches", type=int, default=DEFAULT_MAX_FETCHES, help="本次最多抓多少个详情页（默认 40）")
    parser.add_argument("--offline", action="store_true", help="不联网，只用本地 models.json 重建 data.js")
    parser.add_argument("--check", action="store_true", help="只检查/报告，不写文件")
    args = parser.parse_args(argv)
    if args.max_fetches < 0:
        parser.error("--max-fetches 不能为负数")
    if args.offline:
        return run_offline(check=args.check)
    return run_online(max_fetches=args.max_fetches, check=args.check)


if __name__ == "__main__":
    sys.exit(main())
