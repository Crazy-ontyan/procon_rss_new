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

    def scan(self, when, **documents):
        home = f'<div class="date-box"><span class="date-year">{when.year}</span></div>'
        home += '<section id="top-schedule"><span class="scd-date">予選 6月25日</span></section>'
        home += "".join(f'<li><a href="/uploads/download/{name}">{name}</a></li>' for name in documents)

        def fetch(url):
            if url == checker.BASE_URL:
                return page(home)
            content = documents[url.rsplit("/", 1)[1]]
            if content is None:
                raise requests.Timeout()
            return page(content)

        with patch.object(checker, "fetch", side_effect=fetch), \
                patch.object(checker, "document_text", side_effect=lambda response, url: response.text):
            checker.check_deadlines(when)
        return checker.load_json(self.deadline, None)

    def test_missing_documents_require_confirmation(self):
        self.scan(self.now, guide="提出締切：1月3日17時")
        tomorrow = self.now + dt.timedelta(days=1)
        state = self.scan(tomorrow)
        self.assertTrue(state["missing_documents"])
        self.assertEqual(len(state["deadlines"]), 1)
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("あと1日", self.send.call_args.args[1])
        self.assertEqual(self.scan(tomorrow + dt.timedelta(minutes=55)), state)
        state = self.scan(tomorrow + dt.timedelta(hours=1))
        self.assertEqual(state["deadlines"], {})
        self.assertNotIn("missing_documents", state)

    def test_restored_links_and_legacy_id_preserve_sent_reminders(self):
        guide = "提出締切：1月7日17時"
        state = self.scan(self.now, guide=guide)
        record = next(iter(state["deadlines"].values()))
        record["due"] = "2027-01-07T08:00:00+00:00"
        state["deadlines"] = {"old": record}
        checker.save_json(self.deadline, state)
        self.scan(self.now + dt.timedelta(days=1))
        state = self.scan(self.now + dt.timedelta(days=1, hours=1), guide=guide)
        self.assertNotIn("missing_documents", state)
        self.assertNotIn("old", state["deadlines"])
        self.assertEqual(next(iter(state["deadlines"].values()))["notified"], [7])
        self.send.assert_called_once()

    def test_backfill_after_midnight_is_idempotent(self):
        checker.save_json(self.notice, {"link": checker.BASE_URL + "/news/2026/12/31/10/"})
        news = page("""
            <a href="/news/2027/1/1/12/">当日</a>
            <a href="/news/2026/12/31/11/">停止中</a>
            <a href="/news/2026/12/31/10/">通知済</a>
            <a href="/news/2026/12/30/9/">対象外</a>
        """)
        with patch.object(checker, "fetch", return_value=news):
            checker.check_latest_notice(self.now)
            checker.check_latest_notice(self.now + dt.timedelta(minutes=5))
        self.assertEqual([c.args[1].split("**")[1] for c in self.send.call_args_list], ["停止中", "当日"])

    def test_correction_during_partial_scan_replaces_old_deadline_immediately(self):
        start = self.now.replace(month=8, day=15)
        change = start.replace(day=25)
        self.scan(start, guide="提出期限：9月1日17時", other="補足")
        state = self.scan(change, guide="提出期限：9月8日17時", other=None)
        self.send.assert_called_once()
        self.assertIn("あと14日（2027年09月08日", self.send.call_args.args[1])
        self.assertEqual([d["due"] for d in state["deadlines"].values()], ["2027-09-08T17:00:00+09:00"])
        self.assertEqual(state["last_failed_scan_at"], change.isoformat())
        state = self.scan(change + dt.timedelta(hours=1), guide="提出期限：9月8日17時", other="補足")
        self.assertNotIn("last_failed_scan_at", state)
        self.send.assert_called_once()

    def test_failed_source_keeps_its_own_copy_of_a_shared_deadline(self):
        start = self.now.replace(month=8, day=15)
        change = start.replace(day=25)
        self.scan(start, guide="参加登録の提出期限：9月1日17時", form="応募期限：9月1日17時")
        state = self.scan(change, guide="参加登録の提出期限：9月8日17時", form=None)
        self.assertEqual(len(state["deadlines"]), 2)
        self.assertEqual(self.send.call_count, 2)
        original, revised = (call.args[1] for call in self.send.call_args_list)
        self.assertIn("あと7日", original)
        self.assertIn("/download/form", original)
        self.assertIn("応募期限", original)
        self.assertNotIn("guide", original)
        self.assertIn("/download/guide", revised)
        self.assertNotIn("form", revised)
        state = self.scan(change + dt.timedelta(hours=1), guide="参加登録の提出期限：9月8日17時", form="訂正中")
        self.assertEqual(state["removed"], {"2027-09-01T17:00:00+09:00": [7]})
        self.assertEqual(self.send.call_count, 2)

    def test_shared_deadline_links_to_a_readable_document_first(self):
        start = self.now.replace(month=8, day=15)
        self.scan(start, guide="提出期限：9月1日17時", form="長い説明のある応募期限：9月1日17時")
        self.scan(start.replace(day=25), guide="提出期限：9月1日17時", form=None)
        self.send.assert_called_once()
        self.assertIn("/download/guide", self.send.call_args.args[1])
        self.assertIn("提出期限", self.send.call_args.args[1])

    def test_partial_scan_respects_withdrawals_and_does_not_resend_on_return(self):
        start = self.now.replace(month=8, day=18)
        self.scan(start, guide="提出期限：9月1日17時", form="応募期限：9月2日17時", other="補足")
        self.send.assert_called_once()
        state = self.scan(start.replace(day=19), guide="未定", other=None)
        self.assertEqual(state["deadlines"], {})
        self.assertEqual(state["removed"], {"2027-09-01T17:00:00+09:00": [14]})
        self.scan(start.replace(day=20), guide="提出期限：9月1日17時", other="補足")
        self.send.assert_called_once()

    def test_legacy_utc_deadline_merges_with_new_jst_source(self):
        start = self.now.replace(month=8, day=18)
        state = self.scan(start, form="提出期限：9月1日17時")
        legacy = next(iter(state["deadlines"].values()))
        legacy["due"] = "2027-09-01T08:00:00+00:00"
        checker.save_json(self.deadline, state)
        self.scan(start.replace(day=19), form=None, guide="提出期限：9月1日17時")
        # The fresh source is later withdrawn while the first is still down.
        state = self.scan(start.replace(day=25), form=None, guide="取り下げ")
        self.assertEqual(len(state["deadlines"]), 1)
        self.assertEqual(self.send.call_count, 2)
        self.assertIn("あと7日（2027年09月01日 17:00", self.send.call_args.args[1])
        self.assertIn("/download/form", self.send.call_args.args[1])
        self.assertNotIn("guide", self.send.call_args.args[1])

    def test_undated_document_remembers_year_across_delisting(self):
        old = "締切：1月5日17時"
        self.scan(self.now - dt.timedelta(days=3), guide=old)
        self.scan(self.now - dt.timedelta(days=2))
        state = self.scan(self.now, guide=old)
        self.assertEqual(state["deadlines"], {})
        self.send.assert_not_called()
        self.scan(self.now + dt.timedelta(days=1), guide="締切：2027年1月5日17時")
        self.send.assert_called_once()
        self.assertIn("あと3日", self.send.call_args.args[1])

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

    def assert_invalid_state(self, path, state, field, check):
        checker.save_json(path, state)
        original = path.read_bytes()
        with patch.object(checker, "fetch", return_value=page("お知らせはありません")) as fetch, \
                patch.object(checker, "save_json") as save:
            for minute in (0, 5):
                with self.assertRaises((ValueError, TypeError)) as error:
                    check(self.now + dt.timedelta(minutes=minute))
                self.assertIn(path.name, str(error.exception))
                self.assertIn(field, str(error.exception))
            fetch.assert_not_called()
            save.assert_not_called()
            self.send.assert_not_called()
        self.assertEqual(path.read_bytes(), original)

    def test_invalid_notice_history_does_not_drop_pending_items(self):
        item = {"title": "お知らせ", "date": "2027/01/01", "link": checker.BASE_URL + "/news/2027/1/1/1/"}
        for field, state in (
            ("links", {"links": item["link"]}),
            ("pending", {"pending": {}}),
            ("pending[1]", {"pending": [item, None]}),
            ("pending[1].link", {"pending": [item, {"title": "欠落"}]}),
            ("pending[1].link", {"pending": [item, dict(item, link="invalid")]}),
            ("pending[1].link", {"pending": [item, dict(item, link=42)]}),
            ("pending[1].title", {"pending": [item, dict(item, title=" ")]}),
            ("pending[1].date", {"pending": [item, dict(item, date="2026/12/31")]}),
        ):
            with self.subTest(field=field, state=state):
                self.assert_invalid_state(self.notice, state, field, checker.check_latest_notice)

    def test_all_deadline_history_is_checked_before_any_notification(self):
        valid = {"due": "2027-01-01T10:00:00+09:00", "title": "要項", "source": checker.BASE_URL,
                 "excerpt": "応募締切", "notified": []}
        for field, value in (
            ("notified", {}), ("notified", [False]), ("notified", ["7"]), ("notified", [-1]),
            ("due", "invalid"), ("due", "2027-01-02"), ("title", None), ("source", "invalid"),
            ("excerpt", []), ("sources", [None]),
        ):
            with self.subTest(field=field, value=value):
                invalid = dict(valid, due="2027-01-02T10:00:00+09:00")
                invalid[field] = value
                state = {"deadlines": {"first": valid, "second": invalid}, "last_checked_at": self.now.isoformat()}
                self.assert_invalid_state(self.deadline, state, "deadlines.second." + field, checker.check_deadlines)

    def test_invalid_scan_metadata_stops_before_overwriting_history(self):
        for field, value in (
            ("source_years", []), ("source_years", {"example": "2026"}),
            ("last_checked_at", "invalid"), ("last_failed_scan_at", []),
            ("removed", {"invalid": [7]}), ("removed", {"2027-01-02T10:00:00+09:00": {}}),
        ):
            with self.subTest(field=field, value=value):
                self.assert_invalid_state(self.deadline, {"deadlines": {}, field: value}, field, checker.check_deadlines)

    def test_duplicate_deadline_in_two_time_zones_does_not_send_twice(self):
        first = {"due": "2027-01-01T10:00:00+09:00", "title": "要項", "source": checker.BASE_URL,
                 "excerpt": "応募締切", "notified": []}
        second = dict(first, due="2027-01-01T01:00:00+00:00")
        state = {"deadlines": {"first": first, "second": second}, "last_checked_at": self.now.isoformat()}
        self.assert_invalid_state(self.deadline, state, "deadlines.second.due", checker.check_deadlines)

    def test_clock_is_read_after_scan_and_before_each_reminder(self):
        class Clock(dt.datetime):
            instant = self.now.replace(hour=16, minute=59, second=50)

            @classmethod
            def now(cls, tz=None):
                return cls.instant.astimezone(tz)

        def slow_scan(*args, **kwargs):
            Clock.instant += dt.timedelta(minutes=1)
            return [
                {"id": str(minute), "due": self.now.replace(hour=17, minute=minute).isoformat(),
                 "title": str(minute), "source": checker.BASE_URL, "excerpt": "提出期限"}
                for minute in (0, 1, 2)
            ], True

        def slow_delivery(*args):
            Clock.instant += dt.timedelta(seconds=80)

        self.send.side_effect = slow_delivery
        with patch.object(checker.dt, "datetime", Clock), patch.object(checker, "check_latest_notice"), \
                patch.object(checker, "collect_deadlines", side_effect=slow_scan):
            checker.main()
        self.send.assert_called_once()
        self.assertIn("17:01締切", self.send.call_args.args[1])
        saved = checker.load_json(self.deadline, None)["deadlines"]
        self.assertEqual([saved[str(k)]["notified"] for k in (0, 1, 2)], [[], [0], []])

    def test_scan_crossing_midnight_uses_new_day_for_reminder(self):
        class Clock(dt.datetime):
            instant = self.now - dt.timedelta(minutes=4)

            @classmethod
            def now(cls, tz=None):
                return cls.instant.astimezone(tz)

        def scan(*args, **kwargs):
            Clock.instant = self.now
            return [{"id": "day", "due": self.now.replace(hour=17).isoformat(),
                     "title": "申込", "source": checker.BASE_URL, "excerpt": "申込期限"}], True

        with patch.object(checker.dt, "datetime", Clock), patch.object(checker, "check_latest_notice"), \
                patch.object(checker, "collect_deadlines", side_effect=scan):
            checker.main()
        self.send.assert_called_once()
        self.assertIn("本日（2027年01月01日", self.send.call_args.args[1])
        self.assertEqual(checker.load_json(self.deadline, None)["deadlines"]["day"]["notified"], [0])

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
