"""Monitoring tests use isolated state files and never send real notifications."""

import datetime as dt
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, Mock, patch

import requests

import procon_checker as checker


def page(html):
    return checker.Download(html.encode(), {"Content-Type": "text/html"})


class LocalMonitorTests(unittest.TestCase):
    def setUp(self):
        folder = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.notice = folder / "last_notice.json"
        self.deadline = folder / "deadline_state.json"
        self.send = Mock()
        self.enterContext(patch.multiple(
            checker, NOTICE_STATE=self.notice, DEADLINE_STATE=self.deadline,
            WEBHOOK_URL="test", send_embed=self.send,
        ))
        self.enterContext(patch.dict(os.environ, DEADLINE_CHECK_INTERVAL_HOURS="24", DEADLINE_REMINDER_DAYS="14,7,3,1,0"))
        self.now = dt.datetime(2027, 1, 1, 0, 3, tzinfo=checker.JST)

    def test_only_failed_articles_retry_after_midnight(self):
        first = page("""
            <a href="2026/12/31/131/">A</a>
            <a href="./2026/12/31/132/">B</a>
            <a href="/news/2027/1/1/133/">C</a>
        """)
        second = page("""
            <a href="/news/2026/12/31/130/">古い記事</a>
            <a href="https://WWW.PROCON.GR.JP/news/2027/01/01/133?x=1#top">C</a>
            <a href="/news/2027/1/1/133/">Cの別表記</a>
            <a href="https://example.org/news/2027/1/1/134/">外部リンク</a>
        """)
        self.send.side_effect = [RuntimeError("rate limited"), None, None, None]
        with patch.object(checker, "fetch", side_effect=[first, second, second]):
            with self.assertRaisesRegex(RuntimeError, "rate limited"):
                checker.check_latest_notice(self.now - dt.timedelta(minutes=5))
            saved = checker.load_json(self.notice, None)
            self.assertEqual(saved["title"], "B")
            self.assertEqual([n["title"] for n in saved["pending"]], ["A"])
            checker.check_latest_notice(self.now)
            checker.check_latest_notice(self.now + dt.timedelta(minutes=5))
        self.assertEqual([call.args[1].split("**")[1] for call in self.send.call_args_list], ["A", "B", "A", "C"])
        self.assertFalse(checker.load_json(self.notice, None).get("pending"))

    def test_retry_during_news_outage_and_expire_after_next_day(self):
        item = {"date": "2026/12/31", "title": "送信失敗", "link": checker.BASE_URL + "/news/2026/12/31/1/"}
        checker.save_json(self.notice, {"pending": [item]})
        with patch.object(checker, "fetch", return_value=page("<h1>メンテナンス中</h1>")):
            with self.assertRaisesRegex(RuntimeError, "お知らせ一覧"):
                checker.check_latest_notice(self.now)
            self.send.assert_called_once()
            self.assertFalse(checker.load_json(self.notice, None).get("pending"))
            checker.save_json(self.notice, {"pending": [item]})
            with self.assertRaisesRegex(RuntimeError, "お知らせ一覧"):
                checker.check_latest_notice(self.now + dt.timedelta(days=1))
            self.send.assert_called_once()

    def test_broken_json_does_not_resend_or_overwrite(self):
        for path, check in ((self.notice, checker.check_latest_notice), (self.deadline, checker.check_deadlines)):
            with self.subTest(path=path):
                path.write_text("{", encoding="utf-8")
                with self.assertRaises(ValueError), patch.object(checker, "fetch") as fetch:
                    check(self.now)
                fetch.assert_not_called()
                self.send.assert_not_called()
                self.assertEqual(path.read_bytes(), b"{")

    def test_interrupted_save_preserves_previous_state(self):
        checker.save_json(self.notice, {"old": True})
        with self.assertRaises(TypeError):
            checker.save_json(self.notice, {"new": object()})
        self.assertEqual(json.loads(self.notice.read_bytes()), {"old": True})
        self.assertEqual(list(self.notice.parent.iterdir()), [self.notice])

    def test_outage_at_year_boundary_keeps_cached_reminders(self):
        record = {
            "due": "2027-01-01T00:30:00+09:00", "notified": [1], "title": "申し込み",
            "source": checker.BASE_URL, "excerpt": "申し込み期限",
        }
        checker.save_json(self.deadline, {
            "deadlines": {"id": record}, "last_checked_at": "2026-12-31T23:50:00+09:00",
            "last_failed_scan_at": "2026-12-31T23:55:00+09:00",
        })
        with patch.object(checker, "fetch", return_value=page("<h1>一時停止中</h1>")) as fetch:
            checker.check_deadlines(self.now)
            checker.check_deadlines(self.now + dt.timedelta(minutes=5))
        fetch.assert_called_once()
        self.send.assert_called_once()
        state = checker.load_json(self.deadline, None)
        self.assertEqual(state["deadlines"]["id"]["notified"], [1, 0])
        self.assertEqual(state["last_failed_scan_at"], self.now.isoformat())
        self.assertTrue(checker.deadline_check_due(self.now + dt.timedelta(hours=1), state))

    def test_scan_retry_after_corrupt_document(self):
        checker.save_json(self.deadline, {"deadlines": {}, "source_years": {"existing": 2026}})
        home = page('<a href="/uploads/download/one">要項</a><a href="/uploads/download/two">別紙</a>')
        with patch.object(checker, "fetch", side_effect=[home, page("<html>error</html>"), page("bad")]):
            checker.check_deadlines(self.now)
        state = checker.load_json(self.deadline, None)
        self.assertEqual(state["source_years"]["existing"], 2026)
        self.assertNotIn("last_checked_at", state)
        self.assertIn("last_failed_scan_at", state)

    def test_reused_download_does_not_acquire_a_new_year(self):
        def scan(year, body, published=""):
            home = page(f"""
                <div class="date-box"><b class="date-year">{year}年</b></div>
                <dd><ul><li><a href="/uploads/download/opaque">資料</a></li></ul><p class="updata">{published}</p></dd>
            """)
            with patch.object(checker, "fetch", side_effect=[home, page(body)]), \
                    patch.object(checker, "document_text", return_value=body):
                deadlines, ok = checker.collect_deadlines(self.now.replace(year=year), hints)
            self.assertTrue(ok)
            return [item["due"] for item in deadlines]

        hints = {}
        self.assertEqual(scan(2026, "提出締切：9月1日"), ["2026-09-01T23:59:00+09:00"])
        self.assertEqual(scan(2027, "提出締切：9月1日"), [])
        self.assertEqual(scan(2027, "提出締切：9月1日", "公開日 令和9年4月1日"), ["2027-09-01T23:59:00+09:00"])
        self.assertEqual(scan(2028, "提出締切：9月2日"), ["2028-09-02T23:59:00+09:00"])

    def test_no_state_writes_in_dry_run(self):
        news = page('<a href="/news/2027/1/1/5/">新着</a>')
        home = page('<section id="top-schedule"><div class="scd-date">応募期限：2027年1月1日17時</div></section>')
        with patch.object(checker, "fetch", side_effect=[news, home]), patch.object(checker, "WEBHOOK_URL", ""):
            checker.check_latest_notice(self.now)
            checker.check_deadlines(self.now)
        self.send.assert_not_called()
        self.assertFalse(self.notice.exists() or self.deadline.exists())

    def test_custom_reminders_and_interval(self):
        with patch.dict(os.environ, DEADLINE_REMINDER_DAYS="5, 2", DEADLINE_CHECK_INTERVAL_HOURS="12"):
            self.assertIsNone(checker.reminder_threshold(6))
            self.assertEqual(checker.reminder_threshold(3), 5)
            self.assertEqual(checker.reminder_threshold(1), 2)
            for hours, due in ((-1, True), (11, False), (12, True)):
                now = self.now + dt.timedelta(days=3)
                state = {"last_checked_at": (now - dt.timedelta(hours=hours)).isoformat()}
                self.assertEqual(checker.deadline_check_due(now, state), due)

    def test_removed_deadline_is_silent_and_does_not_repeat_after_relisting(self):
        due = {"id": "same", "due": "2027-01-07T15:00:00+09:00", "source": checker.BASE_URL,
               "title": "再登録", "excerpt": "再登録締切"}
        scans = [([due], True), ([], True), ([due], True), ([due], True), ([], True)]
        with patch.object(checker, "collect_deadlines", side_effect=scans):
            for offset in (0, 1, 2, 3, 7):
                checker.check_deadlines(self.now + dt.timedelta(days=offset))
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("あと6日", self.send.call_args_list[0].args[1])
        self.assertIn("あと3日", self.send.call_args_list[1].args[1])
        state = checker.load_json(self.deadline, None)
        self.assertEqual(state["deadlines"], {})
        self.assertFalse(state.get("removed"))

    def test_reminder_after_jst_midnight_with_utc_state(self):
        record = {
            "due": "2026-12-31T16:00:00+00:00", "notified": [1], "title": "申込",
            "source": checker.BASE_URL, "excerpt": "申込期限",
        }
        checker.save_json(self.deadline, {
            "deadlines": {"id": record}, "last_checked_at": "2026-12-31T15:01:00+00:00",
        })
        with patch.object(checker, "collect_deadlines") as scan:
            checker.check_deadlines(self.now.astimezone(dt.UTC))
            checker.check_deadlines(self.now + dt.timedelta(hours=1))
            scan.assert_not_called()
        self.send.assert_called_once()
        self.assertIn("本日（2027年01月01日 01:00締切）", self.send.call_args.args[1])


class TransportTests(unittest.TestCase):
    def test_discord_accepts_success_without_parsing_response(self):
        for status in (200, 204):
            with self.subTest(status=status), patch.object(checker.requests, "post", return_value=Mock(status_code=status)) as post:
                checker.send_embed("通知", "内容", 123, "原本")
                post.assert_called_once()
                options = post.call_args.kwargs
                self.assertTrue(options["timeout"])
                self.assertFalse(options["allow_redirects"])
                self.assertEqual(options["params"]["wait"], "true")
                self.assertEqual(options["json"]["allowed_mentions"]["parse"], [])
                self.assertEqual(options["json"]["embeds"][0]["description"], "内容")

    def test_discord_failure_does_not_expose_webhook_or_repeat_post(self):
        secret = "https://discord.example/secret"
        with patch.object(checker, "WEBHOOK_URL", secret), patch.object(checker.requests, "post") as post:
            post.side_effect = [requests.Timeout(secret), Mock(status_code=429), Mock(status_code=302)]
            for message in ("Timeout", "429", "302"):
                with self.assertRaisesRegex(RuntimeError, message) as error:
                    checker.send_embed("通知", "内容", 123, "原本")
                self.assertNotIn(secret, str(error.exception))
            self.assertEqual(post.call_count, 3)

    def test_streaming_limit_stops_even_without_content_length(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.iter_content.return_value = iter([b"abc", b"def", b"unused"])
        with (patch.object(checker.requests, "get", return_value=response),
              patch.object(checker, "MAX_DOCUMENT_BYTES", 5), self.assertRaises(ValueError)):
            checker.fetch(checker.BASE_URL)
        self.assertEqual(next(response.iter_content.return_value), b"unused")
        response.__exit__.assert_called_once()

    def test_failure_in_news_does_not_block_deadlines(self):
        with patch.object(checker, "check_latest_notice", side_effect=ValueError("news failed")), \
                patch.object(checker, "check_deadlines") as check:
            with self.assertRaisesRegex(SystemExit, "news failed"):
                checker.main()
            check.assert_called_once()


if __name__ == "__main__":
    unittest.main()
