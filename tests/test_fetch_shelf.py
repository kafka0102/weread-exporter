import contextlib
import io
import unittest

from fetch_shelf import (
    accumulate_dom_books,
    apply_existing_authors,
    books_needing_author_lookup,
    books_missing_author,
    collect_books_from_json,
    drop_invalid_books,
    extract_book_id_from_href,
    format_book_line,
    is_reader_book_id,
    load_shelf_books,
    merge_books,
    merge_partial_shelf,
    observe_shelf_page,
    parse_args,
    read_shelf_rows,
    sanitize_csv_field,
    write_shelf_books,
    _total_unique,
)


class TestExtractBookIdFromHref(unittest.TestCase):
    def test_hash_reader_url(self):
        self.assertEqual(
            extract_book_id_from_href("#/reader/d31323b0813abaf26g0137c2"),
            "d31323b0813abaf26g0137c2")

    def test_full_web_url(self):
        self.assertEqual(
            extract_book_id_from_href("https://weread.qq.com/web/reader/abc123"),
            "abc123")

    def test_with_query_string(self):
        self.assertEqual(
            extract_book_id_from_href("https://weread.qq.com/#/reader/abc123?from=shelf"),
            "abc123")

    def test_non_reader_url(self):
        self.assertEqual(extract_book_id_from_href("https://weread.qq.com/web/shelf"), "")

    def test_empty_and_none(self):
        self.assertEqual(extract_book_id_from_href(""), "")
        self.assertEqual(extract_book_id_from_href(None), "")


class TestCollectBooksFromJson(unittest.TestCase):
    def test_nested_book_list(self):
        data = {"data": {"books": [
            {"bookId": "1", "title": "书一", "author": "作者甲"},
            {"bookId": "2", "title": "书二", "author": "作者乙"},
        ]}}
        out = collect_books_from_json(data)
        self.assertEqual(out["1"], {"title": "书一", "author": "作者甲"})
        self.assertEqual(out["2"], {"title": "书二", "author": "作者乙"})

    def test_book_id_snake_case(self):
        out = collect_books_from_json({"book_id": "9", "title": "X", "author": "Y"})
        self.assertEqual(out["9"], {"title": "X", "author": "Y"})

    def test_field_name_variants(self):
        out = collect_books_from_json({"bookId": "1", "bookName": "N", "authorName": "A"})
        self.assertEqual(out["1"], {"title": "N", "author": "A"})

    def test_ignores_non_book_objects(self):
        out = collect_books_from_json({"foo": [{"bar": 1}], "config": {"x": 1}})
        self.assertEqual(out, {})

    def test_accumulate_into_existing(self):
        out = {"1": {"title": "旧", "author": ""}}
        collect_books_from_json({"bookId": "2", "title": "新", "author": "Z"}, out)
        self.assertIn("1", out)
        self.assertEqual(out["2"]["author"], "Z")

    def test_empty(self):
        self.assertEqual(collect_books_from_json(None), {})
        self.assertEqual(collect_books_from_json([]), {})



    def test_does_not_clobber_title_with_empty_progress_entry(self):
        out = {}
        collect_books_from_json(
            {"bookId": "3300154203", "title": "古诗", "author": "张三"}, out)
        collect_books_from_json(
            {"bookId": "3300154203", "readUpdateTime": 1}, out)
        self.assertEqual(out["3300154203"], {"title": "古诗", "author": "张三"})

    def test_fills_missing_fields_on_later_full_entry(self):
        out = {}
        collect_books_from_json({"bookId": "1", "readUpdateTime": 1}, out)
        collect_books_from_json(
            {"bookId": "1", "title": "书", "author": "甲"}, out)
        self.assertEqual(out["1"], {"title": "书", "author": "甲"})


class TestAccumulateDomBooks(unittest.TestCase):
    def test_accumulates_unique_reader_ids(self):
        bid1 = "6b632d60813abb28bg015b4f"
        bid2 = "4f3328d0813abbac2g0186d4"
        acc = accumulate_dom_books({}, [{"id": bid1, "title": "A", "author": ""}])
        acc = accumulate_dom_books(acc, [
            {"id": bid1, "title": "A", "author": "甲"},
            {"id": bid2, "title": "B", "author": ""},
            {"id": "3300215708", "title": "数字id应丢弃", "author": ""},
        ])
        self.assertEqual(set(acc), {bid1, bid2})
        self.assertEqual(acc[bid1]["author"], "甲")
        self.assertEqual(acc[bid2]["title"], "B")


class TestTotalUnique(unittest.TestCase):
    def test_counts_numeric_api_ids(self):
        bid = "6b632d60813abb28bg015b4f"
        dom = [{"id": bid, "title": "A", "author": ""}]
        api = {"3300215708": {"title": "B", "author": "乙"}, bid: {"title": "A", "author": "甲"}}
        # DOM 1 + API 数字 id 1 + 与 DOM 重复的 reader id 不双计 = 2
        self.assertEqual(_total_unique(dom, api), 2)

    def test_api_only_numeric_counts(self):
        api = {"1": {"title": "A", "author": ""}, "2": {"title": "B", "author": ""}}
        self.assertEqual(_total_unique([], api), 2)

class TestIsReaderBookId(unittest.TestCase):
    def test_accepts_long_alphanumeric_ids(self):
        self.assertTrue(is_reader_book_id("6b632d60813abb28bg015b4f"))
        self.assertTrue(is_reader_book_id("4f3328d0813abbac2g0186d4"))
        self.assertTrue(is_reader_book_id("d31323b0813abaf26g0137c2"))

    def test_rejects_pure_numeric_ids(self):
        self.assertFalse(is_reader_book_id("3300215708"))
        self.assertFalse(is_reader_book_id("937571"))
        self.assertFalse(is_reader_book_id("1"))

    def test_rejects_empty_or_short(self):
        self.assertFalse(is_reader_book_id(""))
        self.assertFalse(is_reader_book_id(None))
        self.assertFalse(is_reader_book_id("abc123"))  # too short


class TestMergeBooks(unittest.TestCase):
    def test_api_preferred_for_title_and_author(self):
        bid = "6b632d60813abb28bg015b4f"
        dom = [{"id": bid, "title": "DOM脏标题", "author": ""}]
        api = {bid: {"title": "干净标题", "author": "作者甲"}}
        self.assertEqual(merge_books(dom, api),
                         [{"id": bid, "title": "干净标题", "author": "作者甲"}])

    def test_dom_fallback_when_no_api(self):
        bid = "6b632d60813abb28bg015b4f"
        dom = [{"id": bid, "title": "DOM标题", "author": ""}]
        self.assertEqual(merge_books(dom, {}),
                         [{"id": bid, "title": "DOM标题", "author": ""}])

    def test_api_only_books_appended(self):
        bid1 = "6b632d60813abb28bg015b4f"
        bid2 = "4f3328d0813abbac2g0186d4"
        dom = [{"id": bid1, "title": "A", "author": ""}]
        api = {bid1: {"title": "A", "author": "甲"},
               bid2: {"title": "B", "author": "乙"}}
        merged = merge_books(dom, api)
        self.assertEqual(len(merged), 2)
        self.assertEqual(merged[0]["id"], bid1)
        self.assertEqual(merged[1], {"id": bid2, "title": "B", "author": "乙"})

    def test_dedup_dom_duplicates(self):
        bid = "6b632d60813abb28bg015b4f"
        dom = [{"id": bid, "title": "A", "author": ""},
               {"id": bid, "title": "A", "author": ""}]
        self.assertEqual(merge_books(dom, {}),
                         [{"id": bid, "title": "A", "author": ""}])

    def test_drops_pure_numeric_ids(self):
        real = "6b632d60813abb28bg015b4f"
        dom = [{"id": real, "title": "静心诗词", "author": ""}]
        api = {
            real: {"title": "静心诗词", "author": ""},
            "3300215708": {"title": "静心诗词", "author": "拾木文化"},
        }
        merged = merge_books(dom, api)
        self.assertEqual(merged, [
            {"id": real, "title": "静心诗词", "author": "拾木文化"},
        ])

    def test_numeric_only_api_book_not_kept(self):
        api = {"3300215708": {"title": "静心诗词", "author": "拾木文化"}}
        self.assertEqual(merge_books([], api), [])

    def test_empty_inputs(self):
        self.assertEqual(merge_books([], {}), [])

    def test_skips_dom_without_id(self):
        dom = [{"id": "", "title": "x"}, {"title": "y"}]
        self.assertEqual(merge_books(dom, {}), [])




class TestBooksMissingAuthor(unittest.TestCase):
    def test_filters_empty_and_whitespace(self):
        books = [
            {"id": "1", "title": "A", "author": "甲"},
            {"id": "2", "title": "B", "author": ""},
            {"id": "3", "title": "C", "author": "  "},
            {"id": "4", "title": "D"},
        ]
        missing = books_missing_author(books)
        self.assertEqual([b["id"] for b in missing], ["2", "3", "4"])

    def test_preserves_order_and_identity(self):
        books = [
            {"id": "1", "title": "A", "author": ""},
            {"id": "2", "title": "B", "author": "乙"},
            {"id": "3", "title": "C", "author": ""},
        ]
        missing = books_missing_author(books)
        self.assertIs(missing[0], books[0])
        self.assertIs(missing[1], books[2])




class TestApplyExistingAuthors(unittest.TestCase):
    def test_fills_only_empty(self):
        books = [
            {"id": "1", "title": "A", "author": ""},
            {"id": "2", "title": "B", "author": "新"},
        ]
        apply_existing_authors(books, {"1": "旧甲", "2": "旧乙"})
        self.assertEqual(books[0]["author"], "旧甲")
        self.assertEqual(books[1]["author"], "新")



class TestShelfTxtFormat(unittest.TestCase):
    def test_sanitize_replaces_commas(self):
        self.assertEqual(sanitize_csv_field("甲,乙"), "甲 乙")
        self.assertEqual(sanitize_csv_field(""), "")
        self.assertEqual(sanitize_csv_field(None), "")

    def test_format_book_line(self):
        line = format_book_line({
            "id": "1",
            "title": "书,名",
            "author": "作,者",
        })
        self.assertEqual(line, "1,书 名,作 者")

    def test_write_shelf_books(self):
        import tempfile
        import os
        books = [
            {"id": "1", "title": "A,B", "author": "C"},
            {"id": "2", "title": "D", "author": "E,F"},
        ]
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "shelf_books.txt")
            write_shelf_books(path, books)
            with open(path, encoding="utf-8") as f:
                content = f.read()
        self.assertEqual(content, "1,A B,C\n2,D,E F\n")


def _rid(n):
    """合法 reader id：含字母且长度 >= 16。"""
    return f"b{n:015d}"


class TestObserveShelfPage(unittest.TestCase):
    def test_nine_known_does_not_stop(self):
        ids = [_rid(i) for i in range(9)]
        carry, stop = observe_shelf_page(set(), 0, ids, set(ids), 10)
        self.assertFalse(stop)
        self.assertEqual(carry, 9)

    def test_ten_known_on_one_page_stops(self):
        ids = [_rid(i) for i in range(10)]
        carry, stop = observe_shelf_page(set(), 0, ids, set(ids), 10)
        self.assertTrue(stop)
        self.assertEqual(carry, 10)

    def test_already_seen_page_still_stops_when_screen_is_all_known(self):
        ids = [_rid(i) for i in range(10)]
        carry, stop = observe_shelf_page(set(ids), 0, ids, set(ids), 10)
        self.assertTrue(stop)
        self.assertEqual(carry, 0)

    def test_run_broken_by_new_book(self):
        known = {_rid(i) for i in range(10)}
        ids = (
            [_rid(i) for i in range(5)]
            + [_rid(100)]
            + [_rid(i) for i in range(5, 10)]
        )
        carry, stop = observe_shelf_page(set(), 0, ids, known, 10)
        self.assertFalse(stop)
        self.assertEqual(carry, 5)

    def test_full_run_then_new_book_still_stops_next_page(self):
        ids = [_rid(i) for i in range(10)] + [_rid(100)]
        known = {_rid(i) for i in range(10)}
        carry, stop = observe_shelf_page(set(), 0, ids, known, 10)
        self.assertTrue(stop)
        self.assertEqual(carry, 0)

    def test_short_pages_accumulate_without_double_counting_overlap(self):
        known = {_rid(i) for i in range(20)}
        seen = set()
        carry, stop = observe_shelf_page(
            seen, 0, [_rid(i) for i in range(6)], known, 10)
        self.assertFalse(stop)
        self.assertEqual(carry, 6)
        # 下一屏与上一屏重叠，只计入新出现的 4 本
        carry, stop = observe_shelf_page(
            seen, carry, [_rid(i) for i in range(4, 10)], known, 10)
        self.assertTrue(stop)
        self.assertEqual(carry, 10)

    def test_same_screen_twice_does_not_inflate_streak(self):
        ids = [_rid(i) for i in range(8)]
        seen = set()
        carry, stop = observe_shelf_page(seen, 0, ids, set(ids), 10)
        self.assertFalse(stop)
        carry, stop = observe_shelf_page(seen, carry, ids, set(ids), 10)
        self.assertFalse(stop)
        self.assertEqual(carry, 8)

    def test_new_book_resets_carry_into_the_next_page(self):
        known = {_rid(i) for i in range(20)}
        seen = set()
        page1 = [_rid(i) for i in range(6)] + [_rid(100)]
        carry, stop = observe_shelf_page(seen, 0, page1, known, 10)
        self.assertFalse(stop)
        self.assertEqual(carry, 0)
        carry, stop = observe_shelf_page(
            seen, carry, [_rid(i) for i in range(6, 10)], known, 10)
        self.assertFalse(stop)
        self.assertEqual(carry, 4)

    def test_numeric_id_does_not_break_run(self):
        ids = [_rid(0), _rid(1), "3300215708", _rid(2)]
        known = {_rid(0), _rid(1), _rid(2)}
        _, stop = observe_shelf_page(set(), 0, ids, known, 3)
        self.assertTrue(stop)

    def test_disabled_or_empty_local_shelf_never_stops(self):
        ids = [_rid(i) for i in range(10)]
        seen = set()
        carry, stop = observe_shelf_page(seen, 3, ids, set(ids), 0)
        self.assertFalse(stop)
        self.assertEqual(carry, 3)
        self.assertEqual(seen, set())
        carry, stop = observe_shelf_page(set(), 0, ids, set(), 10)
        self.assertFalse(stop)
        self.assertEqual(carry, 0)


class TestMergePartialShelf(unittest.TestCase):
    def test_keeps_unfetched_tail_and_prefers_fetched_copy(self):
        fetched = [
            {"id": _rid(0), "title": "新", "author": "甲"},
            {"id": _rid(1), "title": "更新", "author": ""},
        ]
        existing = [
            {"id": _rid(1), "title": "旧", "author": "乙"},
            {"id": _rid(2), "title": "尾", "author": "丙"},
        ]
        merged = merge_partial_shelf(fetched, existing)
        self.assertEqual(
            [b["id"] for b in merged], [_rid(0), _rid(1), _rid(2)])
        self.assertEqual(merged[0]["title"], "新")
        self.assertEqual(merged[1]["title"], "更新")
        self.assertEqual(merged[1]["author"], "")
        self.assertEqual(merged[2], existing[1])

    def test_skips_duplicate_existing_ids(self):
        book = {"id": _rid(1), "title": "A", "author": ""}
        merged = merge_partial_shelf([book], [book, book])
        self.assertEqual(merged, [book])

    def test_empty_fetch_keeps_existing(self):
        existing = [{"id": _rid(1), "title": "A", "author": "甲"}]
        self.assertEqual(merge_partial_shelf([], existing), existing)
        self.assertEqual(merge_partial_shelf(None, None), [])


class TestDropInvalidBooks(unittest.TestCase):
    def test_splits_legacy_junk_rows(self):
        good = {"id": _rid(1), "title": "书", "author": "甲"}
        junk = {"id": "主编", "title": "", "author": ""}
        kept, dropped = drop_invalid_books([good, junk])
        self.assertEqual(kept, [good])
        self.assertEqual(dropped, [junk])

    def test_numeric_short_id_is_dropped(self):
        kept, dropped = drop_invalid_books([{"id": "3300215708", "title": "x"}])
        self.assertEqual(kept, [])
        self.assertEqual([b["id"] for b in dropped], ["3300215708"])

    def test_empty_input(self):
        self.assertEqual(drop_invalid_books([]), ([], []))
        self.assertEqual(drop_invalid_books(None), ([], []))


class TestLoadShelfBooks(unittest.TestCase):
    # 线上文件里的历史脏行：旧「一行一书名」格式迁移成 ID,书名,作者 后的产物
    JUNK = ["编,,", "著,,", "主编,,", "吴夏平 张巍 张之为,,", "副主编,,"]

    def _write(self, path, lines):
        with open(path, "w", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")

    def test_missing_file_returns_empty(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(load_shelf_books(os.path.join(td, "nope.txt")), [])

    def test_read_shelf_rows_keeps_raw_junk(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "shelf_books.txt")
            self._write(path, [*self.JUNK, f"{_rid(4)},文学遗产（第1期）,编辑部"])
            rows = read_shelf_rows(path)
        self.assertEqual(len(rows), len(self.JUNK) + 1)
        self.assertEqual(rows[0], {"id": "编", "title": "", "author": ""})
        self.assertEqual(rows[-1]["id"], _rid(4))

    def test_read_shelf_rows_missing_file(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(read_shelf_rows(os.path.join(td, "nope.txt")), [])

    def test_skips_legacy_junk_rows(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "shelf_books.txt")
            self._write(path, [
                *self.JUNK[:2],
                f"{_rid(1)},飞花令·菊（中国文化·古典诗词品鉴）,素心落雪 编著",
                *self.JUNK[2:],
                f"{_rid(2)},刘禹锡研究（第四辑）,戴伟华",
            ])
            books = load_shelf_books(path)
        self.assertEqual([b["id"] for b in books], [_rid(1), _rid(2)])
        self.assertEqual(books[1]["title"], "刘禹锡研究（第四辑）")

    def test_write_back_cleans_junk_rows(self):
        import os
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "shelf_books.txt")
            self._write(path, [*self.JUNK, f"{_rid(3)},文学研究（第2卷·2）,徐兴无 王彬彬"])
            # 抓取写回：读旧文件 → 合并 → 落盘，脏行不该再出现
            merged = merge_partial_shelf([], load_shelf_books(path))
            write_shelf_books(path, merged)
            with open(path, encoding="utf-8") as f:
                content = f.read()
        self.assertEqual(content, f"{_rid(3)},文学研究（第2卷·2）,徐兴无 王彬彬\n")


class TestBooksNeedingAuthorLookup(unittest.TestCase):
    def test_skips_ids_that_cannot_open_reader(self):
        books = [
            {"id": "主编", "title": "", "author": ""},
            {"id": _rid(1), "title": "A", "author": ""},
            {"id": "3300215708", "title": "B", "author": ""},
            {"id": _rid(2), "title": "C", "author": "乙"},
        ]
        self.assertEqual(
            [b["id"] for b in books_needing_author_lookup(books)], [_rid(1)])


class TestParseArgsKnownStreak(unittest.TestCase):
    """--known-streak（最多重复多少本）必须显式指定，0 表示取全部。"""

    def test_missing_known_streak_is_rejected(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            with self.assertRaises(SystemExit) as ctx:
                parse_args([])
        self.assertNotEqual(ctx.exception.code, 0)
        self.assertIn("--known-streak", err.getvalue())

    def test_explicit_known_streak_is_honored(self):
        self.assertEqual(parse_args(["--known-streak", "50"]).known_streak, 50)

    def test_zero_means_take_everything(self):
        self.assertEqual(parse_args(["--known-streak", "0"]).known_streak, 0)

    def test_enrich_only_does_not_require_known_streak(self):
        args = parse_args(["--enrich-only"])
        self.assertTrue(args.enrich_only)
        self.assertIsNone(args.known_streak)


if __name__ == "__main__":
    unittest.main()
