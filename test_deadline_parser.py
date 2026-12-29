import unittest

from deadline_parser import extract_deadlines


class DeadlineParserTests(unittest.TestCase):
    def dates(self, text, year=2027, **hints):
        source = {"title": "応募要領", "url": "https://example.test/uploads/download/opaque", **hints}
        return [item["due"] for item in extract_deadlines(text, source, year)]

    def test_zero_padded_and_full_width_dates(self):
        for date in ("2027/01/09 17:00", "2027-01-09 17:00", "令和９年０１月０９日（土）１７：００"):
            with self.subTest(date=date):
                self.assertEqual(self.dates(f"提出締め切り：{date}"), ["2027-01-09T17:00:00+09:00"])

    def test_japanese_times(self):
        for clock, expected in (("17時", "17:00"), ("午後５時半", "17:30"), ("正午", "12:00"), ("午前0時05分", "00:05")):
            with self.subTest(clock=clock):
                self.assertEqual(self.dates(f"1月5日（火）の{clock}が提出期限"), [f"2027-01-05T{expected}:00+09:00"])

    def test_only_valid_dates_and_times(self):
        for date in ("2027年13月10日", "2027年2月29日", "2027/05/100", "2027/05/01 17:60", "2027/05/01 25:00"):
            with self.subTest(date=date):
                self.assertEqual(self.dates(f"提出期限：{date}"), [])
        self.assertEqual(self.dates("提出期限：令和１０年２月２９日"), ["2028-02-29T23:59:00+09:00"])

    def test_period_ends_before_result_announcement(self):
        text = "予選応募期間\n令和9年5月18日8:30\n～\n5月25日17:00\n予選審査 6月5日\n本選10月9日"
        self.assertEqual(self.dates(text), ["2027-05-25T17:00:00+09:00"])

    def test_result_date_after_a_labelled_deadline_is_not_a_deadline(self):
        for text in (
            "応募期間：8月25日～9月1日17:00 結果発表：10月5日",
            "応募期間：8月25日→9月1日17:00 結果発表：10月5日",
            "応募期間：9月1日17:00→10月5日17:00結果発表",
            "応募期間：9月1日17:00→結果発表10月5日",
            "9月1日17:00締切、10月5日17:00結果発表",
            "9月1日17:00締切（10月5日17:00結果発表）",
            "9月1日17:00締切。10月5日17:00結果発表",
            "9月1日17時締切日、10月5日17時結果発表",
            "9月1日17時締切（翌年1月5日17時結果発表）",
            "9月1日17時締切厳守（10月5日結果発表）",
            "9月1日17時が提出期限， 10月5日17時結果発表",
            "締切：9月1日17:00、10月5日17:00結果発表",
            "開始：8月25日17:00 締切：9月1日17:00",
            "公開日：8月25日17時、応募締切日：9月1日17時",
            "開始：8月25日17時 締切（9月1日17時）",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.dates(text), ["2027-09-01T17:00:00+09:00"])

    def test_each_explicit_deadline_survives_a_comma(self):
        self.assertEqual(self.dates("9月1日17:00締切、10月5日17:00締切"),
                         ["2027-09-01T17:00:00+09:00", "2027-10-05T17:00:00+09:00"])

    def test_revised_deadline_and_unrelated_arrow(self):
        for text in ("応募期間：5月18日 → 25日17時 → 28日17時に延長",
                     "提出締切：5月25日 -> 5月28日17時に延長",
                     "応募期間：5月1日～5月25日17時→5月28日17時に延長",
                     "提出締切：5月25日17時 → 5月28日17時に変更",
                     "提出期限：5月25日17時（旧）→5月28日17時（新）"):
            self.assertEqual(self.dates(text), ["2027-05-28T17:00:00+09:00"])
        self.assertEqual(self.dates("提出期限：5月25日17時 → 5月28日結果発表"),
                         ["2027-05-25T17:00:00+09:00"])

    def test_correction_to_earlier_month(self):
        self.assertEqual(self.dates("提出締切：2027年6月5日→5月28日に訂正"),
                         ["2027-05-28T23:59:00+09:00"])

    def test_extension_into_next_year(self):
        text = "提出締切：2027年12月28日→1月5日に延長"
        for year in (2027, 2028):
            self.assertEqual(self.dates(text, year), ["2028-01-05T23:59:00+09:00"])

    def test_separate_event_after_until(self):
        self.assertEqual(self.dates("提出締切：5月25日まで\n17時から説明会"),
                         ["2027-05-25T23:59:00+09:00"])

    def test_submission_instructions_and_arrival_time(self):
        for text in ("応募期間：5月18日から25日まで（17時必着）",
                     "提出締切：5月25日まで 17時必着", "5月25日まで 17時必着",
                     "5月25日17時までに提出してください", "5月25日17時必着"):
            self.assertEqual(self.dates(text), ["2027-05-25T17:00:00+09:00"])

    def test_same_month_day_only_end(self):
        self.assertEqual(self.dates("提出期間：5月18日から結果発表の前日（5/25）17:00まで"),
                         ["2027-05-25T17:00:00+09:00"])
        period = "5月18日から結果発表の前日（5月25日）"
        self.assertEqual(self.dates("提出期間：" + period + "\n17時に説明会を開催"),
                         ["2027-05-25T23:59:00+09:00"])
        self.assertEqual(self.dates("提出期間：" + period + "17時です"), ["2027-05-25T17:00:00+09:00"])
        self.assertEqual(self.dates("提出期間：" + period + "17時（旧）→5月28日17時（新）"),
                         ["2027-05-28T17:00:00+09:00"])
        self.assertEqual(self.dates(period + "までに提出"), ["2027-05-25T23:59:00+09:00"])
        self.assertEqual(self.dates("提出期間：" + period + "→5月28日に延長"), ["2027-05-28T23:59:00+09:00"])
        self.assertEqual(self.dates("提出期間：" + period + "まで（17時必着）"), ["2027-05-25T17:00:00+09:00"])
        self.assertEqual(self.dates("提出期間：5月18日から結果発表の前日（5月25日）まで"),
                         ["2027-05-25T23:59:00+09:00"])
        self.assertEqual(self.dates("提出期間：5月18日から結果発表の前日（5月25日※）まで"),
                         ["2027-05-25T23:59:00+09:00"])
        self.assertEqual(self.dates("提出期間：5月18日から結果発表の前日（5月25日）\n17時から説明会"),
                         ["2027-05-25T23:59:00+09:00"])
        self.assertEqual(self.dates("提出期間：5月18日から結果発表の前日まで"), [])
        self.assertEqual(self.dates("提出期間：5月18日から結果発表の前日（5月25日）17時まで"),
                         ["2027-05-25T17:00:00+09:00"])
        self.assertEqual(self.dates("提出期間：2027年12月18日から結果発表の前日（1月5日）まで"),
                         ["2028-01-05T23:59:00+09:00"])

        for arrow in ("->", "→", "⇒"):
            self.assertEqual(self.dates(f"応募期間：5月18日 {arrow} 5月25日"), ["2027-05-25T23:59:00+09:00"])
            self.assertEqual(self.dates(f"応募期間：5月18日 {arrow} 25日17時"), ["2027-05-25T17:00:00+09:00"])

        self.assertEqual(self.dates("募集期間：5月18日（火）～25日（火）17時"), ["2027-05-25T17:00:00+09:00"])

    def test_cross_year_period_is_stable_after_new_year(self):
        for text in (
            "応募期間 令和９年１２月２５日 〜 翌年１月６日（木）１７時",
            "受付開始：2027年12月25日 9時 締切：1月6日 17時",
            "2027年12月25日受付開始、提出期限は1月6日 17時",
        ):
            with self.subTest(text=text):
                self.assertEqual(self.dates(text), ["2028-01-06T17:00:00+09:00"])
                self.assertEqual(self.dates(text, 2028), ["2028-01-06T17:00:00+09:00"])

    def test_fiscal_year_heading_does_not_roll_forward_with_site(self):
        for heading in ("令和8年度大会", "2026年度 本選実施要項"):
            with self.subTest(heading=heading):
                self.assertEqual(self.dates(f"{heading}\n提出期限：9月1日", year_hint=2027), [])
                self.assertEqual(self.dates("提出期限：1月5日", title=heading), ["2027-01-05T23:59:00+09:00"])

    def test_old_news_dates_do_not_override_homepage_schedule_year(self):
        text = "お知らせ 2026年10月15日 講評 2026年10月10日 本選結果\n応募期間：5月18日～5月25日17時"
        self.assertEqual(
            self.dates(text, url="https://www.procon.gr.jp", year_hint=2027),
            ["2027-05-25T17:00:00+09:00"],
        )

    def test_registration_period_split_by_pdf_line_break(self):
        text = "再登録受\n付期間は、7 月 22 日(水)8:30～7 月 29 日(水)17:00 です。8月18日まで質問可。"
        self.assertEqual(self.dates(text, 2026), ["2026-07-29T17:00:00+09:00"])

    def test_split_office_runs_and_next_set_of_documents(self):
        text = "【申し込み期限： 8 月 2 8 日( 月 ) 2 3 : 59 】 9 月 2 5 日〜 10 月 2 日に提出する書類"
        self.assertEqual(self.dates(text), ["2027-08-28T23:59:00+09:00"])

    def test_no_question_deadline_or_sponsor_only_date(self):
        text = (
            "問い合わせ締め切り：令和９年５月８日（金）１７：００まで\n"
            "入金締切日：2027年8月28日23時59分 ＜協賛企業のみ：9月16日23時59分＞\n"
            "※システム締め切り後、個別にお問い合わせください。"
        )
        self.assertEqual(self.dates(text), ["2027-08-28T23:59:00+09:00"])

    def test_unrelated_dates_and_unannounced_deadline(self):
        text = "公開日 2027年4月1日 応募期間：未定。締切後に審査結果を公開します。見学会 7月3日"
        self.assertEqual(self.dates(text), [])

    def test_excerpt_keeps_each_date_visible_once(self):
        source = {"title": "要項", "url": "https://example.test/guide.pdf"}
        text = "前文" * 300 + "9月1日17:00締切及び10月2日17:00締切。9月1日17:00締切。" + "付録" * 300
        items = extract_deadlines(text, source, 2027)
        self.assertEqual([item["due"] for item in items], ["2027-09-01T17:00:00+09:00", "2027-10-02T17:00:00+09:00"])
        for item, date in zip(items, ("9月1日", "10月2日")):
            self.assertIn(date, item["excerpt"][:350])


if __name__ == "__main__":
    unittest.main()
