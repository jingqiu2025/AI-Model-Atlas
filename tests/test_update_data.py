r"""atlas 数据更新器的离网单元测试（标准库 unittest，不联网、不碰真实数据）。

覆盖：
- 转义 JSON 的平衡扫描解析（含 effort 变体不误登记为发布）
- 价格提取：缺价格必须是 null，不能变成 0 或编造
- 同 slug 取最高 progressIndex 变体及其价格
- 合并只导入种子快照之后的新模型，且不覆盖已有价格
- 「前后 120 天邻域中位偏差 > 90 丢弃分数」规则与边界
- 原子写入、内容不变不改 mtime
- 目录骤减/过少的拒绝覆盖闸门
- 抓取计划的优先级

    python -m unittest discover -s tests -v
"""

import json
import sys
import tempfile
import time
import unittest
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

SCRIPTS_DIR = Path(__file__).resolve().parents[1] / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import update_data  # noqa: E402
import local_update  # noqa: E402
import seed_from_registry  # noqa: E402


def embedded_page(*objects) -> str:
    """模拟 AA：把 JSON 数组塞进脚本字符串，引号被反斜杠转义。"""
    body = json.dumps(list(objects), ensure_ascii=False)
    return '<html><script>self.__next_f.push([1,"' + body.replace('"', '\\"') + '"])</script></html>'


def release_record(slug="demo-model", name="Demo Model", released="2026-01-10", creator="DemoLab", deprecated=False):
    return {
        "slug": slug,
        "name": name,
        "releaseDate": released,
        "deprecated": deprecated,
        "modelNames": [name + " (High)", name + " (Low)"],
        "creator": {"slug": creator.lower(), "name": creator},
    }


def variant(
    slug="demo-model",
    release_slug="demo-model",
    release_name="Demo Model",
    score=200.0,
    input_price=1.5,
    output_price=6.0,
    blended=2.1,
    effort="high",
    released="2026-01-10",
    creator="DemoLab",
    context=1000000,
    open_weights=False,
):
    obj = {
        "slug": slug,
        "name": release_name + " (" + effort + ")",
        "releaseDate": released,
        "progressIndex": score,
        "contextWindowTokens": context,
        "isOpenWeights": open_weights,
        "effort": {"slug": effort, "label": effort, "level": 60},
        "release": {"slug": release_slug, "name": release_name},
        "creator": {"slug": creator.lower(), "name": creator},
    }
    if input_price is not None:
        obj["price1mInputTokens"] = input_price
    if output_price is not None:
        obj["price1mOutputTokens"] = output_price
    if blended is not None:
        obj["price1mBlended7To2To1"] = blended
    return obj


class TestParsing(unittest.TestCase):
    def test_parses_escaped_json_and_prices(self):
        high = variant(score=210.0, input_price=1.5, output_price=6.0, effort="high")
        low = variant(slug="demo-model-low", score=180.0, input_price=1.5, output_price=6.0, effort="low")
        page = embedded_page(release_record(), high, low, {"progressIndex": "Progress Index"})
        catalog, variants = update_data.parse_page(page)

        self.assertIn("demo-model", catalog)
        self.assertEqual(catalog["demo-model"]["name"], "Demo Model")
        self.assertEqual(catalog["demo-model"]["creator"], "DemoLab")
        self.assertEqual(catalog["demo-model"]["released"], "2026-01-10")
        self.assertNotIn("demo-model-low", catalog, "effort 变体不能登记成发布")

        own = [item for item in variants if item["slug"] == "demo-model"]
        self.assertEqual(len(own), 2)
        best = update_data.pick_best_variant(own)
        self.assertAlmostEqual(best["score"], 210.0)
        self.assertEqual(best["effort"], "high")
        self.assertEqual(best["input_price"], 1.5)
        self.assertEqual(best["output_price"], 6.0)
        self.assertEqual(best["blended_price"], 2.1)

    def test_missing_price_stays_none(self):
        page = embedded_page(variant(input_price=None, output_price=None, blended=None))
        _catalog, variants = update_data.parse_page(page)
        best = update_data.pick_best_variant(variants)
        self.assertIsNotNone(best)
        self.assertIsNone(best["input_price"])
        self.assertIsNone(best["output_price"])
        self.assertIsNone(best["blended_price"])

    def test_pick_best_prefers_price_on_score_tie(self):
        variants = [
            {"score": 200.0, "input_price": None, "output_price": None},
            {"score": 200.0, "input_price": 1.0, "output_price": 2.0},
            {"score": 190.0, "input_price": 0.1, "output_price": 0.2},
        ]
        best = update_data.pick_best_variant(variants)
        self.assertEqual(best["input_price"], 1.0)
        self.assertIsNone(update_data.pick_best_variant([]))


class TestMerge(unittest.TestCase):
    def setUp(self):
        self.catalog = {
            "old-model": {"slug": "old-model", "name": "Old", "creator": "X", "released": "2024-01-01", "deprecated": False},
            "fresh-model": {"slug": "fresh-model", "name": "Fresh", "creator": "Y", "released": "2026-12-10", "deprecated": False},
            "dead-model": {"slug": "dead-model", "name": "Dead", "creator": "Z", "released": "2026-12-11", "deprecated": True},
        }

    def test_only_new_releases_after_seed_date(self):
        models = {}
        added = update_data.merge_catalog(models, self.catalog, since="2026-12-08")
        self.assertEqual(sorted(added), ["fresh-model"])
        self.assertEqual(models["fresh-model"]["score"], None)
        self.assertEqual(models["fresh-model"]["input_price"], None)
        self.assertEqual(models["fresh-model"]["url"], "https://artificialanalysis.ai/models/fresh-model")

    def test_existing_model_is_not_overwritten(self):
        models = {
            "fresh-model": update_data.make_model(
                "fresh-model", name="Fresh Local", creator="Y", released="2026-12-10",
                score=299.0, input_price=9.99, output_price=19.99, fetched_at="2026-12-10T00:00:00Z",
            )
        }
        added = update_data.merge_catalog(models, self.catalog, since="2026-12-08")
        self.assertEqual(added, [])
        self.assertEqual(models["fresh-model"]["score"], 299.0)
        self.assertEqual(models["fresh-model"]["input_price"], 9.99)
        self.assertEqual(models["fresh-model"]["name"], "Fresh Local")

    def test_without_since_all_active_are_added(self):
        models = {}
        added = update_data.merge_catalog(models, self.catalog, since="")
        self.assertEqual(sorted(added), ["fresh-model", "old-model"])
        self.assertNotIn("dead-model", models, "已废弃的模型不导入")


class TestOutlierFilter(unittest.TestCase):
    def test_drops_far_from_neighborhood_median(self):
        models = {}
        base = date(2026, 1, 1)
        for index in range(4):
            slug = f"normal-{index}"
            models[slug] = update_data.make_model(
                slug, released=base.isoformat(), score=100.0
            )
        models["outlier"] = update_data.make_model(
            "outlier", released=(base + timedelta(days=10)).isoformat(), score=300.0
        )
        dropped = update_data.apply_outlier_filter(models)
        self.assertEqual([item[0] for item in dropped], ["outlier"])
        self.assertIsNone(models["outlier"]["score"])
        self.assertEqual(models["normal-0"]["score"], 100.0)

    def test_boundary_and_small_neighborhood(self):
        base = date(2026, 1, 1)
        models = {}
        for index in range(3):
            models[f"normal-{index}"] = update_data.make_model(
                f"normal-{index}", released=base.isoformat(), score=100.0
            )
        models["edge"] = update_data.make_model(
            "edge", released=(base + timedelta(days=120)).isoformat(), score=300.0
        )
        models["outside"] = update_data.make_model(
            "outside", released=(base + timedelta(days=121)).isoformat(), score=300.0
        )
        dropped = {item[0] for item in update_data.apply_outlier_filter(models)}
        self.assertIn("edge", dropped, "恰好 120 天要算进邻域")
        self.assertNotIn("outside", dropped, "121 天不在邻域内，样本不足不判异常")

    def test_median_helper_needs_three_neighbours(self):
        models = {
            "a": update_data.make_model("a", released="2026-01-01", score=100.0),
            "b": update_data.make_model("b", released="2026-01-02", score=110.0),
        }
        self.assertIsNone(update_data.neighborhood_median(models, "a", date(2026, 1, 1)))


class TestHealthGuard(unittest.TestCase):
    def test_rejects_tiny_catalog(self):
        with self.assertRaises(update_data.CatalogError):
            update_data.check_catalog_health({"m%d" % i: {} for i in range(49)}, previous_total=0)

    def test_rejects_sudden_drop(self):
        catalog = {"m%d" % i: {} for i in range(100)}
        with self.assertRaises(update_data.CatalogError):
            update_data.check_catalog_health(catalog, previous_total=200)

    def test_accepts_growth_or_stable(self):
        catalog = {"m%d" % i: {} for i in range(200)}
        update_data.check_catalog_health(catalog, previous_total=100)
        update_data.check_catalog_health(catalog, previous_total=200)


class TestWriting(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.data_file = root / "data" / "models.json"
        self.data_js = root / "data.js"
        patches = [
            mock.patch.object(update_data, "DATA_FILE", self.data_file),
            mock.patch.object(update_data, "DATA_JS", self.data_js),
        ]
        for patcher in patches:
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_write_if_changed_keeps_mtime(self):
        target = self.data_js
        self.assertTrue(update_data.write_if_changed(target, "alpha\n"))
        old_ns = 1_600_000_000_000_000_000
        import os

        os.utime(target, ns=(old_ns, old_ns))
        self.assertFalse(update_data.write_if_changed(target, "alpha\n"))
        self.assertEqual(target.stat().st_mtime_ns, old_ns)
        self.assertTrue(update_data.write_if_changed(target, "beta\n"))
        self.assertEqual(target.read_text(encoding="utf-8"), "beta\n")
        self.assertEqual([p.name for p in target.parent.glob("*.tmp")], [], "原子写入不能留下临时文件")

    def test_save_store_builds_data_js(self):
        models = {
            "priced": update_data.make_model(
                "priced", name="Priced", creator="OpenAI", released="2026-01-01",
                score=150.0, input_price=1.0, output_price=2.0, blended_price=1.2,
                effort="high", context_window=1000, open_weights=True,
                fetched_at="2026-01-02T00:00:00Z",
            ),
            "noprice": update_data.make_model(
                "noprice", name="NoPrice", creator="Other", released="2026-01-02", score=140.0
            ),
        }
        result = update_data.save_store(models, "2026-01-03")
        self.assertTrue(result["changed"])
        self.assertEqual(result["total"], 2)
        self.assertEqual(result["priced"], 1)

        payload = update_data.read_js_payload()
        self.assertIsNotNone(payload)
        self.assertEqual(payload["meta"]["total"], 2)
        self.assertEqual(payload["meta"]["priced"], 1)
        self.assertEqual(payload["colors"], update_data.COLORS)
        self.assertEqual(payload["focus_creators"], update_data.FOCUS_CREATORS)
        self.assertEqual([list(item) for item in payload["anchors"]], [list(item) for item in update_data.HISTORY_ANCHORS])
        self.assertEqual(set(payload["models"][0]), set(update_data.MODEL_FIELDS))

        mtime_json = self.data_file.stat().st_mtime_ns
        mtime_js = self.data_js.stat().st_mtime_ns
        time.sleep(0.01)
        again = update_data.save_store(models, "2026-01-03")
        self.assertFalse(again["changed"], "内容没变时不应写文件")
        self.assertEqual(self.data_file.stat().st_mtime_ns, mtime_json)
        self.assertEqual(self.data_js.stat().st_mtime_ns, mtime_js)

    def test_seed_skeleton_has_null_prices(self):
        registry = {
            "updated": "2026-12-11",
            "models": [
                {"slug": "gpt-5", "name": "GPT-5", "creator": "OpenAI", "released": "2026-08-07", "score": 271.0},
                {"slug": "deepseek-r1", "name": "DeepSeek-R1", "creator": "DeepSeek", "released": "2025-01-20", "score": 180.0},
            ],
        }
        models = seed_from_registry.build_skeleton(registry)
        self.assertEqual(sorted(models), ["deepseek-r1", "gpt-5"])
        self.assertEqual(models["gpt-5"]["score"], 271.0)
        self.assertIsNone(models["gpt-5"]["input_price"])
        self.assertIsNone(models["gpt-5"]["fetched_at"])


class TestFetchDetails(unittest.TestCase):
    def test_page_without_variants_marks_fetched_at(self):
        page = embedded_page(release_record())
        models = {"demo-model": update_data.make_model("demo-model", released="2026-01-10", score=100.0)}
        with mock.patch.object(update_data, "fetch_page", lambda _url: page), mock.patch.object(
            update_data.time, "sleep", lambda _s: None
        ):
            fetched, empty, failures = update_data.fetch_details(models, [("demo-model", "new")], 1)
        self.assertEqual((fetched, empty, failures), (0, 1, []))
        self.assertIsNotNone(models["demo-model"]["fetched_at"], "页面无数据也要记抓取时间，7 天后再来")
        self.assertEqual(models["demo-model"]["score"], 100.0)

    def test_network_error_is_not_recorded_as_fetched(self):
        models = {"demo-model": update_data.make_model("demo-model", released="2026-01-10")}
        with mock.patch.object(update_data, "fetch_page", side_effect=OSError("SSL EOF")):
            fetched, empty, failures = update_data.fetch_details(models, [("demo-model", "new")], 1)
        self.assertEqual((fetched, empty), (0, 0))
        self.assertEqual(len(failures), 1)
        self.assertIsNone(models["demo-model"]["fetched_at"])


class TestFetchRetry(unittest.TestCase):
    def test_retries_once_then_succeeds(self):
        calls = []

        def fake_fetch(url):
            calls.append(url)
            if len(calls) == 1:
                raise OSError("SSL EOF")
            return "<html>ok</html>"

        with mock.patch.object(update_data, "fetch_text", fake_fetch), mock.patch.object(update_data.time, "sleep", lambda _s: None):
            self.assertEqual(update_data.fetch_page("https://example.test/x"), "<html>ok</html>")
        self.assertEqual(len(calls), 2)

    def test_gives_up_after_one_retry(self):
        def always_fail(url):
            raise OSError("SSL EOF")

        with mock.patch.object(update_data, "fetch_text", always_fail), mock.patch.object(update_data.time, "sleep", lambda _s: None):
            with self.assertRaises(OSError):
                update_data.fetch_page("https://example.test/x")


class TestFetchPlan(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        self.models = {
            "new": update_data.make_model("new", released="2026-12-10", score=300.0),
            "missing": update_data.make_model("missing", released="2026-12-09", score=200.0),
            "stale": update_data.make_model(
                "stale", released="2026-12-08", score=100.0, input_price=1.0, output_price=2.0,
                fetched_at="2026-12-01T00:00:00Z",
            ),
            "fresh": update_data.make_model(
                "fresh", released="2026-12-07", score=90.0, input_price=1.0, output_price=2.0,
                fetched_at="2026-12-11T00:00:00Z",
            ),
        }

    def test_priority(self):
        plan = update_data.build_fetch_plan(self.models, ["new"], self.now)
        self.assertEqual([item[0] for item in plan], ["new", "missing", "stale"])
        self.assertEqual([item[1] for item in plan], ["new", "missing_price", "stale"])

    def test_fresh_is_skipped(self):
        reasons = dict(update_data.build_fetch_plan(self.models, [], self.now))
        self.assertNotIn("fresh", reasons)
        self.assertEqual(update_data.fetch_reason(self.models["fresh"], self.now), None)
        self.assertEqual(update_data.fetch_reason(self.models["stale"], self.now), "stale")

    def test_fetched_null_price_waits_for_staleness(self):
        """AA 页面本来没有价格的模型，抓过一次后不该天天重抓。"""
        model = update_data.make_model(
            "no-price", released="2024-01-01", score=100.0, fetched_at="2026-12-10T00:00:00Z"
        )
        self.assertIsNone(update_data.fetch_reason(model, self.now))
        model["fetched_at"] = "2026-11-01T00:00:00Z"
        self.assertEqual(update_data.fetch_reason(model, self.now), "stale")


class TestDirectoryRecovery(unittest.TestCase):
    def test_merge_live_indexes_and_recheck(self):
        front = embedded_page(release_record("latest"))
        details = embedded_page(release_record("latest"), *[release_record(f"m{i}") for i in range(60)])
        history = embedded_page(*[release_record(f"m{i}") for i in range(55, 100)])
        with mock.patch.object(update_data, "fetch_page", side_effect=[details, history]) as fetch:
            catalog = update_data.discover_catalog([front], 120)
        self.assertEqual(len(catalog), 101)
        self.assertTrue(fetch.call_args_list[0].args[0].endswith("/models/latest"))
        with mock.patch.object(update_data, "fetch_page", side_effect=[details, history]):
            with self.assertRaises(update_data.CatalogError):
                update_data.discover_catalog([front], 200)

    def test_truncated_index_does_not_bypass_gate(self):
        front = embedded_page(release_record())
        with mock.patch.object(update_data, "fetch_page", return_value=front):
            with self.assertRaises(update_data.CatalogError):
                update_data.discover_catalog([front], 263)

    def test_unrelated_page_is_not_a_successful_refresh(self):
        model = update_data.make_model("wanted", score=123)
        with mock.patch.object(update_data, "fetch_page", return_value=embedded_page(release_record())):
            fetched, empty, errors = update_data.fetch_details({"wanted": model}, [("wanted", "stale")], 1)
        self.assertEqual((fetched, empty, len(errors)), (0, 0, 1))
        self.assertEqual(model["score"], 123)
        self.assertIsNone(model["fetched_at"])

    def test_new_release_gets_daily_refresh(self):
        now = datetime(2026, 12, 15, 2, 15, tzinfo=timezone.utc)
        row = update_data.make_model("new", released="2026-12-11", fetched_at="2026-12-14T15:02:00Z")
        self.assertEqual(update_data.fetch_reason(row, now), "stale")
        row["released"] = "2026-10-17"
        self.assertIsNone(update_data.fetch_reason(row, now))


class TestAnnouncements(unittest.TestCase):
    ds = "<h2>Date: 2026-12-14<a>\u200b</a></h2><h3>DeepSeek-V4.1-Flash-1214 Update</h3><p>vs DeepSeek-V4.1-Flash-1017</p>"
    gpt = ("<rss><channel><item><title>Introducing GPT‑6.3 Astra</title>"
           "<pubDate>Fri, 11 Dec 2026 19:00:00 GMT</pubDate>"
           "<link>https://openai.com/index/introducing-gpt-6-3-astra</link></item></channel></rss>")

    def test_only_official_headings_and_exact_release(self):
        ds, = update_data.deepseek_releases(self.ds)
        gpt, = update_data.openai_releases(self.gpt)
        self.assertEqual(ds["slug"], "deepseek-v4-1-flash-1214")
        self.assertEqual(gpt["slug"], "gpt-6-3-astra")
        watch = {r["slug"]: r for r in (ds, gpt)}
        models = {gpt["slug"]: {"score": 368.5}, "deepseek-v4-1-flash-1017": {"score": 321.1}}
        self.assertEqual(update_data.unscored(watch, models), [ds])
        models[ds["slug"]] = {"score": None}
        self.assertEqual(update_data.unscored(watch, models), [ds])
        models[ds["slug"]]["score"] = 330
        self.assertEqual(update_data.unscored(watch, models), [])

    def test_outage_preserves_watch_entries(self):
        ds, = update_data.deepseek_releases(self.ds)
        with mock.patch.object(update_data, "fetch_text", side_effect=[OSError("offline"), "not XML"]):
            watch, errors = update_data.release_watch([ds])
        self.assertEqual(list(watch.values()), [ds])
        self.assertEqual(len(errors), 2)


class TestLocalUpdate(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        for obj, key, path in [(local_update, "STATUS", "status.js"), (local_update, "LOCK", "guard"),
                               (update_data, "DATA_FILE", "models.json"), (update_data, "DATA_JS", "data.js")]:
            patcher = mock.patch.object(obj, key, root / path)
            patcher.start()
            self.addCleanup(patcher.stop)
        self.ds, = update_data.deepseek_releases(TestAnnouncements.ds)
        update_data.save_store({"known": update_data.make_model("known", released="2026-12-30", score=300)},
                               "2026-12-30", [self.ds])

    def test_failure_preserves_last_good_snapshot_and_status(self):
        previous = "2026-12-14T15:02:00Z"
        local_update.write_status({"success_at": previous})
        before = [p.read_bytes() for p in (update_data.DATA_FILE, update_data.DATA_JS)]
        with mock.patch.object(update_data, "fetch_text", side_effect=OSError("offline")):
            self.assertEqual(local_update.run(), 1)
        self.assertEqual(local_update.read_status()["state"], "failed")
        self.assertEqual(local_update.read_status()["success_at"], previous)
        self.assertEqual(before, [p.read_bytes() for p in (update_data.DATA_FILE, update_data.DATA_JS)])

    def test_lock_and_freshness(self):
        with mock.patch.object(update_data, "run_online") as refresh:
            with local_update.single_writer() as locked:
                self.assertTrue(locked)
                self.assertEqual(local_update.run(), 0)
            local_update.write_status({"state": "ok", "checked_at": update_data._now_iso()})
            self.assertEqual(local_update.run(True), 0)
            refresh.assert_not_called()

    def test_late_score_enters_store_and_leaves_watch(self):
        slug = self.ds["slug"]
        row = release_record(slug, self.ds["name"], self.ds["released"], "DeepSeek")
        front = embedded_page(row, *[release_record(f"old{i}") for i in range(50)])
        detail = embedded_page(row, variant(slug, slug, score=330.2))
        with mock.patch.object(update_data, "_fetch_landing", return_value=[front]), \
             mock.patch.object(update_data, "release_watch", return_value=({slug: self.ds}, [])), \
             mock.patch.object(update_data, "fetch_page", return_value=detail):
            self.assertEqual(update_data.run_online(1, False), 0)
        models, meta = update_data.load_store()
        self.assertEqual(models[slug]["score"], 330.2)
        self.assertFalse(meta.get("pending"))
        self.assertEqual(update_data.read_js_payload()["meta"], meta)

    def test_offline_rebuild_keeps_pending(self):
        self.assertEqual(update_data.run_offline(False), 0)
        self.assertEqual(update_data.read_js_payload()["meta"]["pending"], [self.ds])


if __name__ == "__main__":
    unittest.main(verbosity=2)
