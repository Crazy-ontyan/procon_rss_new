import datetime as dt
import unittest
from types import SimpleNamespace
from unittest.mock import Mock, patch

import procon_checker as checker


class DeadlineExtractionTests(unittest.TestCase):
    def setUp(self):
        self.source = {"title": "本選実施要項", "url": "https://example.test/guide.pdf"}

    def test_extracts_last_date_from_submission_period(self):
        text = "1.6 提出書類等\n9月1日(月)17:00 締切分\n令和8年8月25日(月) 8:30 から 9月1日(月) 17:00 までの期間に提出してください。\nパンフレット原稿"
        deadlines = checker.extract_deadlines(text, self.source, 2026)
        self.assertTrue(any(item["due"] == "2026-09-01T17:00:00+09:00" for item in deadlines))
        self.assertFalse(any(item["due"].startswith("2026-08-25") for item in deadlines))

    def test_understands_reiwa_and_date_without_time(self):
        text = "予選応募期間\n令和8年5月18日（月）08:30\n～5月25日（月）17:00\n応募期限です"
        deadlines = checker.extract_deadlines(text, self.source, 2026)
        self.assertEqual(deadlines[0]["due"], "2026-05-25T17:00:00+09:00")

    def test_ignores_other_year(self):
        self.assertEqual(checker.extract_deadlines("提出締切は令和7年9月1日17:00です", self.source, 2026), [])

    def test_reminder_threshold(self):
        self.assertEqual(checker.reminder_threshold(10), 14)
        self.assertEqual(checker.reminder_threshold(7), 7)
        self.assertEqual(checker.reminder_threshold(2), 3)
        self.assertEqual(checker.reminder_threshold(0), 0)
        self.assertIsNone(checker.reminder_threshold(-1))

    def test_default_time_is_end_of_day(self):
        parsed = checker.parse_date(checker.DATE_RE.search("2026年5月25日"), 2026)
        self.assertEqual(parsed, dt.datetime(2026, 5, 25, 23, 59, tzinfo=checker.JST))

    def test_does_not_treat_section_numbers_as_dates(self):
        text = "1.5 日程 1.6 提出書類等 [1] 9月1日(火)17:00 締切分 [2] 10月2日(金)17:00 締切分 1.7 知的財産権"
        due = {item["due"] for item in checker.extract_deadlines(text, self.source, 2026)}
        self.assertEqual(due, {"2026-09-01T17:00:00+09:00", "2026-10-02T17:00:00+09:00"})

    def test_does_not_partially_match_day(self):
        text = "【参加登録・応募期間】令和8年5月18日（月）8:30 ～ 5月25日（月）17:00"
        due = [item["due"] for item in checker.extract_deadlines(text, self.source, 2026)]
        self.assertEqual(due, ["2026-05-25T17:00:00+09:00"])

    def test_associates_start_and_deadline_labels(self):
        text = "システム等の調書登録 開始：8月25日（火）8:30 締切：9月1日（火）17:00"
        due = [item["due"] for item in checker.extract_deadlines(text, self.source, 2026)]
        self.assertEqual(due, ["2026-09-01T17:00:00+09:00"])

    def test_chooses_deadline_not_later_delivery_date(self):
        text = "入力〆切日：10月5日(月)17:00まで URL システムの搬送は10月9日(金)の16:00～18:00"
        due = [item["due"] for item in checker.extract_deadlines(text, self.source, 2026)]
        self.assertEqual(due, ["2026-10-05T17:00:00+09:00"])

    def test_parses_hour_kanji_format(self):
        parsed = checker.parse_date(checker.DATE_RE.search("8月28日(金)23時59分"), 2026)
        self.assertEqual(parsed, dt.datetime(2026, 8, 28, 23, 59, tzinfo=checker.JST))

    def test_deadline_with_spaces_after_gregorian_year(self):
        text = "システム稼働開始日時：2026 年7月1日10時00分 参加登録・入金締切日：2026 年 8月28日23時59分"
        due = [item["due"] for item in checker.extract_deadlines(text, self.source, 2026)]
        self.assertEqual(due, ["2026-08-28T23:59:00+09:00"])

    def test_deadline_scan_is_throttled(self):
        now = dt.datetime(2026, 9, 2, 12, 0, tzinfo=checker.JST)
        recent = {"last_checked_at": (now - dt.timedelta(hours=23)).isoformat()}
        old = {"last_checked_at": (now - dt.timedelta(hours=24)).isoformat()}
        self.assertFalse(checker.deadline_check_due(now, recent))
        self.assertTrue(checker.deadline_check_due(now, old))
        self.assertTrue(checker.deadline_check_due(now, {}))


class RolloverTests(unittest.TestCase):
    def test_next_year_and_cross_year_period(self):
        source = {"title": "応募要領", "url": "https://example.test/uploads/2026/guide.pdf"}
        for text in ("提出締切：令和9年1月7日17:00", "応募期間：令和8年12月27日 ～ 1月7日17:00"):
            with self.subTest(text=text):
                dates = checker.extract_deadlines(text, source, 2026)
                self.assertEqual([item["due"] for item in dates], ["2027-01-07T17:00:00+09:00"])

    def test_old_document_does_not_gain_a_new_year(self):
        source = {"title": "旧応募要領", "url": "https://example.test/uploads/2026/guide.pdf"}
        self.assertEqual(checker.extract_deadlines("提出締切：5月25日17:00", source, 2027), [])
        source["url"] = "https://example.test/uploads/download/opaque"
        self.assertEqual(checker.extract_deadlines("開催日：令和8年10月10日\n提出締切：9月1日17:00", source, 2027), [])


    def test_undated_download_uses_official_event_year(self):
        response = SimpleNamespace(text="""
            <div class="date-box"><span class="date-year">2026</span></div>
            <div class="date-box"><span class="date-year">2026</span></div>
            <li>予選通過チームへのお知らせ <a href="/uploads/download/opaque">PDFダウンロード</a></li>
        """)
        with patch.object(checker, "fetch", return_value=response):
            page, download = checker.discover_sources(2027)
        text = "提出締切：9月1日17:00"
        self.assertEqual(page["year_hint"], 2026)
        self.assertEqual(checker.extract_deadlines(text, download, 2027), [])
        self.assertEqual(checker.extract_deadlines(text, download, 2026)[0]["due"], "2026-09-01T17:00:00+09:00")
        explicit = checker.extract_deadlines("提出締切：令和9年1月7日17:00", download, 2026)
        self.assertEqual(explicit[0]["due"], "2027-01-07T17:00:00+09:00")

    def test_refreshes_documents_at_year_boundary(self):
        now = dt.datetime(2027, 1, 1, 0, 5, tzinfo=checker.JST)
        self.assertTrue(checker.deadline_check_due(now, {"last_checked_at": "2026-12-31T23:55:00+09:00"}))


class NoticeTests(unittest.TestCase):
    def test_padded_and_unpadded_paths_on_jst_date(self):
        for url_path in ("/news/2026/3/27/85/", "/news/2026/03/27/85/"):
            with self.subTest(url_path=url_path):
                now = dt.datetime(2026, 3, 26, 15, tzinfo=dt.UTC)
                response = SimpleNamespace(text=f'<a href="{url_path}">募集要項</a>')
                with patch.multiple(checker, WEBHOOK_URL="mock", fetch=Mock(return_value=response),
                                    load_json=Mock(return_value=None), save_json=Mock(), send_embed=Mock()):
                    checker.check_latest_notice(now)
                    checker.send_embed.assert_called_once()
                    checker.save_json.assert_called_once()

    def test_previous_day_duplicate_invalid_and_dry_run(self):
        now = dt.datetime(2026, 3, 27, 9, tzinfo=checker.JST)
        for path, last, webhook in (
            ("/news/2026/3/26/84/", None, "mock"),
            ("/news/2026/3/27/85/", {"link": checker.BASE_URL + "/news/2026/3/27/85/"}, "mock"),
            ("/news/2026/2/30/85/", None, "mock"),
            ("/news/2026/3/27/85/", None, None),
        ):
            with self.subTest(path=path, last=last, webhook=webhook):
                response = SimpleNamespace(text=f'<a href="{path}">募集要項</a>')
                with patch.multiple(checker, WEBHOOK_URL=webhook, fetch=Mock(return_value=response),
                                    load_json=Mock(return_value=last), save_json=Mock(), send_embed=Mock()):
                    checker.check_latest_notice(now)
                    checker.send_embed.assert_not_called()
                    checker.save_json.assert_not_called()


    def test_multiple_articles_and_legacy_duplicate(self):
        now = dt.datetime(2026, 3, 27, 9, tzinfo=checker.JST)
        response = SimpleNamespace(text="""
            <a href="/news/2026/3/26/82/">前日</a>
            <a href="/news/2026/03/27/83">既に通知済み</a>
            <a href="/news/2026/3/27/85/">募集要項</a>
            <a href="/news/2026/3/27/84/">応募書類</a>
            <a href="/news/2026/03/27/84/?ref=top">応募書類</a>
        """)
        state = {"link": checker.BASE_URL + "/news/2026/3/27/83/"}
        def save(_path, value):
            state.update(value)
        with patch.multiple(checker, WEBHOOK_URL="mock", fetch=Mock(return_value=response),
                            load_json=Mock(return_value=state), save_json=Mock(side_effect=save), send_embed=Mock()):
            checker.check_latest_notice(now)
            checker.check_latest_notice(now)
            self.assertEqual(checker.send_embed.call_count, 2)
            self.assertEqual(len(state["links"]), 3)


class DeadlineNotificationTests(unittest.TestCase):
    def setUp(self):
        self.now = dt.datetime(2027, 1, 1, 0, 5, tzinfo=checker.JST)
        self.record = {"due": "2027-01-01T08:30:00+09:00", "title": "提出", "source": "https://example.test", "excerpt": "提出締切", "notified": [1]}
        self.state = {"deadlines": {"d": self.record}, "last_checked_at": "2027-01-01T00:01:00+09:00"}

    def test_cached_same_day_reminder_without_document_scan(self):
        with patch.multiple(checker, WEBHOOK_URL="mock", load_json=Mock(return_value=self.state),
                            collect_deadlines=Mock(), save_json=Mock(), send_embed=Mock()):
            checker.check_deadlines(self.now)
            checker.check_deadlines(self.now + dt.timedelta(minutes=5))
            checker.collect_deadlines.assert_not_called()
            checker.send_embed.assert_called_once()
            checker.save_json.assert_called_once()
            self.assertEqual(self.record["notified"], [1, 0])

    def test_homepage_outage_keeps_history_and_retries(self):
        self.state.pop("last_checked_at")
        self.record["notified"].append(0)
        with patch.multiple(checker, WEBHOOK_URL="mock", load_json=Mock(return_value=self.state),
                            collect_deadlines=Mock(side_effect=[checker.requests.Timeout(), ([], True)]),
                            save_json=Mock(), send_embed=Mock()):
            checker.check_deadlines(self.now)
            self.assertEqual(self.state["deadlines"]["d"]["notified"], [1, 0])
            self.assertNotIn("last_checked_at", self.state)
            checker.check_deadlines(self.now + dt.timedelta(minutes=5))
            checker.collect_deadlines.assert_called_once()
            checker.check_deadlines(self.now + dt.timedelta(hours=1))
            self.assertEqual(self.state["deadlines"], {})
            self.assertNotIn("last_failed_scan_at", self.state)
            checker.send_embed.assert_not_called()

    def test_saves_success_when_another_notification_fails(self):
        self.state["deadlines"]["x"] = dict(self.record, due="2027-01-01T09:00:00+09:00", notified=[])
        with patch.multiple(checker, WEBHOOK_URL="mock", load_json=Mock(return_value=self.state),
                            save_json=Mock(), send_embed=Mock(side_effect=[None, RuntimeError("mock error")])):
            with self.assertRaisesRegex(RuntimeError, "mock error"):
                checker.check_deadlines(self.now)
            checker.save_json.assert_called_once()
            self.assertEqual(self.record["notified"], [1, 0])
            self.assertEqual(self.state["deadlines"]["x"]["notified"], [])



if __name__ == "__main__":
    unittest.main()
