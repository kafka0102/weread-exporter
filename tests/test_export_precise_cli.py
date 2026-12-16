import asyncio
import contextlib
import io
import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import export_precise
import book_json


class TestExportPreciseCli(unittest.TestCase):
    def test_parse_args_single_and_flags(self):
        args = export_precise.parse_args([
            "abc123",
            "--force",
            "--download-images",
            "--out-dir",
            "tmp/books",
            "--headless",
            "--reader-width",
            "1280",
            "--reader-height",
            "900",
            "--force-single-page",
            "--prefer-largest-screen",
        ])
        self.assertEqual(args.book, "abc123")
        self.assertTrue(args.force)
        self.assertTrue(args.download_images)
        self.assertEqual(args.out_dir, "tmp/books")
        self.assertTrue(args.headless)
        self.assertEqual(args.reader_width, 1280)
        self.assertEqual(args.reader_height, 900)
        self.assertTrue(args.force_single_page)
        self.assertTrue(args.prefer_largest_screen)

    def test_parse_args_reader_layout_defaults(self):
        args = export_precise.parse_args(["--prefer-largest-screen"])
        self.assertEqual(args.reader_width, export_precise.READER_VIEWPORT_WIDTH)
        self.assertEqual(args.reader_height, export_precise.READER_VIEWPORT_HEIGHT)
        self.assertIsNone(args.force_single_page)
        self.assertTrue(args.prefer_largest_screen)

    def test_parse_args_can_disable_force_single_page(self):
        args = export_precise.parse_args([
            "abc123", "--no-force-single-page", "--prefer-largest-screen",
        ])
        self.assertFalse(args.force_single_page)

    def test_parse_args_prefer_largest_screen_required(self):
        with contextlib.redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as cm:
                export_precise.parse_args(["abc123"])
        self.assertEqual(cm.exception.code, 2)

    def test_parse_args_empty_prints_help_and_exits_zero(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                export_precise.parse_args([])
        self.assertEqual(cm.exception.code, 0)
        out = buf.getvalue()
        for token in (
            "usage:",
            "positional arguments",
            "--force",
            "--book-type",
            "--fill-missing",
            "--prefer-largest-screen",
            "使用示例",
        ):
            self.assertIn(token, out)

    def test_parse_args_help_includes_examples(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            with self.assertRaises(SystemExit) as cm:
                export_precise.parse_args(["--help"])
        self.assertEqual(cm.exception.code, 0)
        self.assertIn("使用示例", buf.getvalue())

    def test_parse_args_can_prefer_laptop_screen(self):
        args = export_precise.parse_args(["abc123", "--no-prefer-largest-screen"])
        self.assertFalse(args.prefer_largest_screen)

    def test_parse_args_headless_default_false(self):
        args = export_precise.parse_args(["--prefer-largest-screen"])
        self.assertFalse(args.headless)

    def test_parse_args_batch_default(self):
        args = export_precise.parse_args(["--prefer-largest-screen"])
        self.assertIsNone(args.book)
        self.assertEqual(args.list_path, str(export_precise.DEFAULT_NEW_BOOKS))
        self.assertEqual(args.out_dir, str(export_precise.DEFAULT_BOOKS_DIR))
        import env_config
        self.assertEqual(export_precise.DEFAULT_BOOKS_DIR, env_config.BOOKS_DIR)

    def test_parse_args_book_type_defaults_to_poetry_dir(self):
        args = export_precise.parse_args(["--prefer-largest-screen"])
        self.assertEqual(args.book_type, export_precise.BOOK_TYPE_POETRY)
        self.assertEqual(
            args.out_dir, str(export_precise.BOOK_TYPE_DIRS["poetry"]))

    def test_parse_args_literature_type_uses_literature_dir(self):
        args = export_precise.parse_args([
            "--book-type", "literature", "--prefer-largest-screen",
        ])
        self.assertEqual(args.book_type, export_precise.BOOK_TYPE_LITERATURE)
        self.assertEqual(
            args.out_dir, str(export_precise.BOOK_TYPE_DIRS["literature"]))

    def test_parse_args_accepts_chinese_book_type(self):
        args = export_precise.parse_args([
            "--type", "文学", "--prefer-largest-screen",
        ])
        self.assertEqual(args.book_type, export_precise.BOOK_TYPE_LITERATURE)
        self.assertEqual(
            args.out_dir, str(export_precise.BOOK_TYPE_DIRS["literature"]))

    def test_parse_args_explicit_out_dir_wins_over_book_type(self):
        args = export_precise.parse_args([
            "--type", "文学", "--out-dir", "tmp/books",
            "--prefer-largest-screen",
        ])
        self.assertEqual(args.out_dir, "tmp/books")

    def test_parse_args_rejects_unknown_book_type(self):
        with self.assertRaises(SystemExit):
            export_precise.parse_args([
                "--book-type", "unknown", "--prefer-largest-screen",
            ])

    def test_book_type_search_dirs_covers_both_types(self):
        dirs = export_precise.book_type_search_dirs("literature")
        self.assertEqual(dirs[0], export_precise.BOOK_TYPE_DIRS["literature"])
        self.assertIn(export_precise.BOOK_TYPE_DIRS["poetry"], dirs)

    def test_resolve_book_id_from_url(self):
        self.assertEqual(
            export_precise.resolve_book_id("https://weread.qq.com/web/reader/abc123/"),
            "abc123",
        )
        self.assertEqual(export_precise.resolve_book_id("xyz"), "xyz")


    def test_format_elapsed(self):
        self.assertEqual(export_precise.format_elapsed(0), "0 秒")
        self.assertEqual(export_precise.format_elapsed(45), "45 秒")
        self.assertEqual(export_precise.format_elapsed(45.2), "45.2 秒")
        self.assertEqual(export_precise.format_elapsed(59.9), "59.9 秒")
        self.assertEqual(export_precise.format_elapsed(60), "1 分钟")
        self.assertEqual(export_precise.format_elapsed(90), "1.5 分钟")
        self.assertEqual(export_precise.format_elapsed(180), "3 分钟")
        self.assertEqual(export_precise.format_elapsed(125), "2.1 分钟")

    def test_export_one_skips_existing_without_force(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                out = Path(td)
                (out / "bid_旧.json").write_text("{}", encoding="utf-8")
                with mock.patch.object(export_precise, "run_session", new=mock.AsyncMock()) as rs:
                    status, msg = await export_precise.export_one_book(
                        "bid", out_dir=out, force=False)
                    self.assertEqual(status, "skipped")
                    rs.assert_not_called()
        asyncio.run(run())

    def test_export_one_skips_existing_in_other_type_dir(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                poetry = root / "books"
                literature = root / "literature"
                poetry.mkdir()
                literature.mkdir()
                (poetry / "bid_旧.json").write_text("{}", encoding="utf-8")
                with mock.patch.object(
                    export_precise, "run_session", new=mock.AsyncMock()
                ) as rs:
                    status, msg = await export_precise.export_one_book(
                        "bid",
                        out_dir=literature,
                        search_dirs=[poetry, literature],
                        force=False,
                    )
                    self.assertEqual(status, "skipped")
                    self.assertIn("bid", msg)
                    rs.assert_not_called()
        asyncio.run(run())

    def test_finalize_book_json_writes_compat_file(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            book_dir = root / "output" / "bid"
            md = book_dir / "chapters"
            raw = book_dir / "raw"
            md.mkdir(parents=True)
            raw.mkdir(parents=True)
            (md / "0001.md").write_text("# 章一\n\n正文甲。\n", encoding="utf-8")
            (raw / "0001.json").write_text(
                json.dumps({"title": "章一", "images": [], "text_len": 3}, ensure_ascii=False),
                encoding="utf-8",
            )
            out_dir = root / "books"
            path, book = export_precise.finalize_book_json(
                "bid", "测试书", "作者", book_dir, out_dir)
            self.assertTrue(path.exists())
            self.assertEqual(path.name, "bid_测试书.json")
            self.assertEqual(book["body"][0]["content"], "正文甲。")
            self.assertEqual(book["author"], "作者")
            self.assertEqual(book["press"], "")

    def test_batch_stops_on_failure(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                lst = root / "new_books.txt"
                lst.write_text("a1,书A,作A\na2,书B,作B\n", encoding="utf-8")
                out = root / "books"
                out.mkdir()

                calls = []

                async def fake_export(book_id, **kwargs):
                    calls.append(book_id)
                    if book_id == "a1":
                        raise RuntimeError("boom")
                    return "ok", "x"

                with mock.patch.object(
                    export_precise, "export_one_book", side_effect=fake_export
                ):
                    with self.assertRaises(RuntimeError):
                        await export_precise.export_batch(
                            list_path=lst, out_dir=out, force=True, book_interval=0)
                self.assertEqual(calls, ["a1"])
        asyncio.run(run())

    def test_batch_skips_existing_and_intervals(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                lst = root / "new_books.txt"
                lst.write_text("a1,书A,作A\na2,书B,作B\n", encoding="utf-8")
                out = root / "books"
                out.mkdir()
                (out / "a1_书A.json").write_text("{}", encoding="utf-8")
                sleeps = []

                async def fake_export(book_id, **kwargs):
                    return "ok", book_id

                async def fake_sleep(sec):
                    sleeps.append(sec)

                with mock.patch.object(export_precise, "export_one_book", side_effect=fake_export):
                    with mock.patch.object(export_precise.asyncio, "sleep", side_effect=fake_sleep):
                        await export_precise.export_batch(
                            list_path=lst, out_dir=out, force=False, book_interval=60)
                # only a2 pending; single book => no interval sleep after last
                self.assertEqual(sleeps, [])
        asyncio.run(run())

    def test_batch_skips_books_in_other_type_dir(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                lst = root / "new_books.txt"
                lst.write_text("a1,书A,作A\na2,书B,作B\n", encoding="utf-8")
                poetry = root / "books"
                literature = root / "literature"
                poetry.mkdir()
                literature.mkdir()
                (poetry / "a1_书A.json").write_text("{}", encoding="utf-8")
                calls = []

                async def fake_export(book_id, **kwargs):
                    calls.append(book_id)
                    return "ok", book_id

                with mock.patch.object(
                    export_precise, "export_one_book", side_effect=fake_export
                ):
                    await export_precise.export_batch(
                        list_path=lst,
                        out_dir=literature,
                        search_dirs=[poetry, literature],
                        force=False,
                        book_interval=0,
                    )
                self.assertEqual(calls, ["a2"])
        asyncio.run(run())

    def test_batch_skips_forbidden_books(self):
        async def run():
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                lst = root / "new_books.txt"
                lst.write_text("a1,书A,作A\na2,书B,作B\n", encoding="utf-8")
                out = root / "books"
                out.mkdir()
                calls = []

                async def fake_export(book_id, **kwargs):
                    calls.append(book_id)
                    return "ok", book_id

                def fake_filter(books, forbid_ids=None, forbid_path=None):
                    return [b for b in books if b[0] != "a1"], [
                        b for b in books if b[0] == "a1"
                    ]

                with mock.patch.object(
                    export_precise, "export_one_book", side_effect=fake_export
                ):
                    with mock.patch.object(
                        export_precise, "filter_forbidden_books", side_effect=fake_filter
                    ):
                        await export_precise.export_batch(
                            list_path=lst, out_dir=out, force=True, book_interval=0
                        )
                self.assertEqual(calls, ["a2"])

        asyncio.run(run())

    def test_reader_viewport_helper(self):
        vp = export_precise.reader_viewport()
        self.assertIn("width", vp)
        self.assertIn("height", vp)
        self.assertGreaterEqual(vp["width"], 1000)
        x, y = export_precise.viewport_focus_point(vp)
        self.assertGreater(x, 0)
        self.assertGreater(y, 0)

    def test_reader_viewport_overrides(self):
        vp = export_precise.reader_viewport(1280, 720)
        self.assertEqual(vp, {"width": 1280, "height": 720})

    def test_chapter_saved_requires_text_or_images(self):
        self.assertFalse(export_precise.chapter_saved(0, []))
        self.assertTrue(export_precise.chapter_saved(1, []))
        self.assertTrue(export_precise.chapter_saved(0, [{"file": "cover.jpg"}]))

    def test_page_viewport_uses_browser_inner_size(self):
        async def run():
            page = mock.AsyncMock()
            page.evaluate.return_value = {"width": 1004, "height": 477}

            vp = await export_precise.page_viewport(
                page, {"width": 1200, "height": 900})

            self.assertEqual(vp, {"width": 1004, "height": 477})

        asyncio.run(run())

    def test_ensure_configured_viewport_keeps_match(self):
        async def run():
            page = mock.AsyncMock()
            page.evaluate.return_value = {"width": 1200, "height": 900}
            desired = {"width": 1200, "height": 900}

            vp = await export_precise.ensure_configured_viewport(page, desired)

            self.assertEqual(vp, desired)
            page.set_viewport_size.assert_not_called()

        asyncio.run(run())

    def test_ensure_configured_viewport_accepts_smaller_usable_window(self):
        """有头窗口小于屏幕配置时，接受实际视口，禁止放大 CSS。"""
        async def run():
            page = mock.AsyncMock()
            page.evaluate.return_value = {"width": 1024, "height": 497}
            desired = {"width": 1920, "height": 1746}

            vp = await export_precise.ensure_configured_viewport(page, desired)

            self.assertEqual(vp, {"width": 1024, "height": 497})
            page.set_viewport_size.assert_not_called()

        asyncio.run(run())

    def test_ensure_configured_viewport_forces_tiny_window(self):
        async def run():
            page = mock.AsyncMock()
            # 过小异常视口才强制
            page.evaluate.side_effect = [
                {"width": 400, "height": 300},
                {"width": 1200, "height": 900},
            ]
            desired = {"width": 1200, "height": 900}

            with mock.patch.object(export_precise.asyncio, "sleep", new=mock.AsyncMock()):
                vp = await export_precise.ensure_configured_viewport(page, desired)

            self.assertEqual(vp, {"width": 1200, "height": 900})
            page.set_viewport_size.assert_awaited_once_with(desired)

        asyncio.run(run())

    def test_ensure_configured_viewport_falls_back_on_set_error(self):
        async def run():
            page = mock.AsyncMock()
            page.evaluate.return_value = {"width": 400, "height": 300}
            page.set_viewport_size.side_effect = RuntimeError("boom")
            desired = {"width": 1200, "height": 900}

            vp = await export_precise.ensure_configured_viewport(page, desired)

            self.assertEqual(vp, {"width": 400, "height": 300})

        asyncio.run(run())

    def test_ensure_configured_viewport_accepts_chrome_height_diff(self):
        async def run():
            page = mock.AsyncMock()
            # 宽度已达标，高度因浏览器外壳略小
            page.evaluate.return_value = {"width": 1470, "height": 762}
            desired = {"width": 1470, "height": 900}

            vp = await export_precise.ensure_configured_viewport(page, desired)

            self.assertEqual(vp, {"width": 1470, "height": 762})
            page.set_viewport_size.assert_not_called()

        asyncio.run(run())

    def test_turn_reader_page_focuses_without_clicking_content(self):
        async def run():
            page = mock.AsyncMock()
            # dismiss_reader_search / blur / focus 都会 evaluate
            page.evaluate = mock.AsyncMock(return_value=False)

            await export_precise.turn_reader_page(page)

            self.assertGreaterEqual(page.evaluate.await_count, 1)
            page.keyboard.press.assert_awaited_with("ArrowRight")
            page.mouse.click.assert_not_called()

        asyncio.run(run())

    def test_turn_reader_page_never_clicks_for_arrow2(self):
        async def run():
            page = mock.AsyncMock()
            page.evaluate = mock.AsyncMock(return_value=False)

            await export_precise.turn_reader_page(page, method="arrow2")

            self.assertEqual(page.keyboard.press.await_count, 2)
            page.keyboard.press.assert_any_await("ArrowRight")
            page.mouse.click.assert_not_called()

        asyncio.run(run())

    def test_close_reader_catalog_does_nothing_when_already_hidden(self):
        async def run():
            page = mock.Mock()
            page.keyboard.press = mock.AsyncMock()
            page.click = mock.AsyncMock()
            page.evaluate = mock.AsyncMock(return_value=False)

            closed = await export_precise.close_reader_catalog(page)

            self.assertFalse(closed)
            page.keyboard.press.assert_not_called()

        asyncio.run(run())

    def test_close_reader_catalog_uses_escape_when_still_visible(self):
        async def run():
            page = mock.Mock()
            page.keyboard.press = mock.AsyncMock()
            page.click = mock.AsyncMock()
            # 前几次 is_open=True 才会走进 Esc 流程；之后关闭
            opens = [True, True, True, False]
            page.evaluate = mock.AsyncMock(
                side_effect=lambda *a, **k: (
                    opens.pop(0) if opens else False
                )
            )

            closed = await export_precise.close_reader_catalog(page)

            self.assertTrue(closed)
            page.keyboard.press.assert_any_await("Escape")

        asyncio.run(run())

    def test_reader_layout_keeps_desktop_width_unless_forced(self):
        async def run():
            page = mock.AsyncMock()
            page.evaluate.return_value = 2
            vp = {"width": 1200, "height": 900}

            actual = await export_precise.ensure_reader_layout(
                page, vp, force_single_page=False)

            self.assertEqual(actual, vp)
            page.set_viewport_size.assert_not_called()
            page.reload.assert_not_called()

        asyncio.run(run())

    def test_reader_layout_restores_width_when_force_single_fails(self):
        async def run():
            page = mock.AsyncMock()
            # count_reader_canvases always dual-page
            page.evaluate.return_value = 2
            page.set_viewport_size = mock.AsyncMock()
            page.reload = mock.AsyncMock()
            original = {"width": 1470, "height": 900}

            with mock.patch.object(export_precise.asyncio, "sleep", new=mock.AsyncMock()):
                actual = await export_precise.ensure_reader_layout(
                    page, original, force_single_page=True)

            self.assertEqual(actual, original)
            # 收窄若干次后应恢复原始视口
            self.assertEqual(
                page.set_viewport_size.await_args_list[-1].args[0],
                original,
            )
            self.assertGreaterEqual(page.reload.await_count, 1)

        asyncio.run(run())

    def test_reader_layout_returns_narrow_when_force_succeeds(self):
        async def run():
            page = mock.AsyncMock()
            # first count=2, after narrow count=1
            page.evaluate.side_effect = [2, 1]
            page.set_viewport_size = mock.AsyncMock()
            page.reload = mock.AsyncMock()
            original = {"width": 1470, "height": 900}

            with mock.patch.object(export_precise.asyncio, "sleep", new=mock.AsyncMock()):
                actual = await export_precise.ensure_reader_layout(
                    page, original, force_single_page=True)

            self.assertEqual(actual, {"width": 720, "height": 900})
            page.set_viewport_size.assert_awaited_once_with(
                {"width": 720, "height": 900})

        asyncio.run(run())

    def test_get_last_chapter_title_prefers_raw_and_strips_hash(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            md = root / "chapters"
            raw = root / "raw"
            md.mkdir(); raw.mkdir()
            (md / "0001.md").write_text("# \n\n正文\n", encoding="utf-8")
            (raw / "0001.json").write_text(
                json.dumps({"title": "", "images": [], "text_len": 2}, ensure_ascii=False),
                encoding="utf-8",
            )
            title, idx = export_precise.get_last_chapter_title(str(md))
            self.assertEqual(idx, 1)
            # 空 title 时 normalize 后为 None
            self.assertIsNone(title)

            (raw / "0001.json").write_text(
                json.dumps({"title": "李白", "images": [], "text_len": 2}, ensure_ascii=False),
                encoding="utf-8",
            )
            (md / "0001.md").write_text("# 李白\n\n正文\n", encoding="utf-8")
            title, idx = export_precise.get_last_chapter_title(str(md))
            self.assertEqual((title, idx), ("李白", 1))


if __name__ == "__main__":
    unittest.main()


class TestHorizontalPagingMode(unittest.TestCase):
    def test_ensure_horizontal_paging_mode_clicks_only_when_vertical(self):
        async def run():
            page = mock.AsyncMock()
            # inspect geometry: first vertical, after click horizontal
            vertical = {
                "scrollHeight": 12000,
                "innerHeight": 800,
                "scrollY": 9000,
                "canvases": [{"t": -1000, "l": 300, "w": 800, "h": 2000}],
            }
            horizontal = {
                "scrollHeight": 800,
                "innerHeight": 800,
                "scrollY": 0,
                "canvases": [
                    {"t": 70, "l": 200, "w": 450, "h": 600},
                    {"t": 70, "l": 700, "w": 450, "h": 600},
                ],
            }
            page.evaluate = mock.AsyncMock(
                side_effect=[
                    vertical,
                    {"x": 1300, "y": 500},  # mode button box
                    horizontal,
                ]
            )
            page.mouse = mock.Mock()
            page.mouse.click = mock.AsyncMock()

            with mock.patch.object(export_precise.asyncio, "sleep", new=mock.AsyncMock()):
                with mock.patch.object(
                    export_precise, "force_reader_repaint", new=mock.AsyncMock()
                ):
                    mode = await export_precise.ensure_horizontal_paging_mode(page)

            self.assertEqual(mode, "horizontal")
            page.mouse.click.assert_awaited()

        asyncio.run(run())

    def test_ensure_horizontal_paging_mode_skips_click_when_already_horizontal(self):
        async def run():
            page = mock.AsyncMock()
            horizontal = {
                "scrollHeight": 800,
                "innerHeight": 800,
                "scrollY": 0,
                "canvases": [
                    {"t": 70, "l": 200, "w": 450, "h": 600},
                    {"t": 70, "l": 700, "w": 450, "h": 600},
                ],
            }
            page.evaluate = mock.AsyncMock(return_value=horizontal)
            page.mouse = mock.Mock()
            page.mouse.click = mock.AsyncMock()

            mode = await export_precise.ensure_horizontal_paging_mode(page)
            self.assertEqual(mode, "horizontal")
            page.mouse.click.assert_not_called()

        asyncio.run(run())
