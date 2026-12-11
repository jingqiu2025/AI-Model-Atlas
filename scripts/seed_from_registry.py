r"""一次性种子迁移：把 data/models/registry.json 导入成 data/models.json 骨架。

- **只读 registry.json**：脚本前后各算一次 SHA-256，任何变化都会报错退出（绝不回写来源数据）。
- 骨架只带 slug / name / creator / released / score；价格、effort、上下文长度、
  开放权重、抓取时间全部留空，由 update_data.py 逐步补齐（缺就保持 null，不编造）。
- 分数会过一遍项目的异常分规则（前后 120 天邻域中位偏差 > 90 就丢弃），
  避免把 registry 里可能残留的离谱值带进本仓库的数据。
- 已经存在 models.json 时默认不动；确需重建骨架用 --force（会丢掉已抓到的价格）。

用法::

    python scripts/seed_from_registry.py
    python scripts/seed_from_registry.py --registry path/to/registry.json
    python scripts/seed_from_registry.py --force   # 重建骨架（价格会丢）
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import update_data as atlas  # noqa: E402


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def build_skeleton(registry: dict) -> dict[str, dict]:
    models: dict[str, dict] = {}
    for raw in registry.get("models") or []:
        slug = str(raw.get("slug") or "").strip()
        if not slug:
            continue
        models[slug] = atlas.make_model(
            slug=slug,
            name=str(raw.get("name") or slug),
            creator=str(raw.get("creator") or "Unknown"),
            released=raw.get("released"),
            score=raw.get("score"),
        )
    return models


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从 registry.json 初始化 data/models.json 数据骨架")
    parser.add_argument("--force", action="store_true", help="models.json 已存在时也重建（会丢掉已抓价格）")
    parser.add_argument(
        "--registry",
        type=Path,
        default=Path("data/models/registry.json"),
        help="registry.json 路径（默认相对当前工作目录的 data/models/registry.json）",
    )
    args = parser.parse_args(argv)
    registry_path: Path = args.registry

    if not registry_path.exists():
        print(f"[种子] 找不到 {registry_path}", file=sys.stderr)
        return 1
    if atlas.DATA_FILE.exists() and not args.force:
        existing, _meta = atlas.load_store()
        print(
            f"[种子] data/models.json 已存在（{len(existing)} 个模型），跳过。"
            "确需重建请加 --force"
        )
        return 0

    before = _sha256(registry_path)
    registry = json.loads(registry_path.read_text(encoding="utf-8"))
    models = build_skeleton(registry)
    if not models:
        print("[种子] registry.json 里没有可用模型", file=sys.stderr)
        return 1

    dropped = atlas.apply_outlier_filter(models)
    updated = str(registry.get("updated") or atlas._today())
    result = atlas.save_store(models, updated)

    after = _sha256(registry_path)
    if after != before:
        print("[种子] 严重错误：registry.json 被改动（这不应当发生）", file=sys.stderr)
        return 1

    print(
        f"[种子] 已导入 {result['total']} 个模型（registry 只读，SHA-256 未变）→ "
        f"{atlas.DATA_FILE.relative_to(atlas.ATLAS_DIR).as_posix()} 与 data.js"
    )
    print(f"[种子] 数据日期 {updated} · 有价格 {result['priced']} 个（价格待抓取）")
    if dropped:
        print("[种子] 异常分过滤丢弃：" + "、".join(f"{slug}({score:.1f})" for slug, score, _m in dropped))
    return 0


if __name__ == "__main__":
    sys.exit(main())
