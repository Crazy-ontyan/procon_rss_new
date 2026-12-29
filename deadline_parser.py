"""Extract JST document deadlines from the contest site and its attachments."""

import datetime as dt
import hashlib
import re
from bisect import bisect_left
from collections import Counter
from urllib.parse import urlparse

JST = dt.timezone(dt.timedelta(hours=9))
DEADLINE_WORDS = re.compile(
    r"までに\s*提出|必着|(?:締\s*(?:め\s*)?|〆\s*)切(?:\s*り)?|期\s*限|"
    r"(?:提\s*出|応\s*募|募\s*集|申\s*(?:し\s*)?込\s*み?|登\s*録)"
    r"\s*(?:受\s*付\s*)?期\s*間"
)
YEAR = r"(?:(?P<era>令\s*和)\s*(?P<era_year>元|\d{1,2})|(?P<year>\d{4}))"
YEAR_LABEL = re.compile(r"(?<!\d)" + YEAR + r"\s*年\s*(?P<fiscal>度)?")
DATE_RE = re.compile(
    r"(?<![\d/／])(?:" + YEAR + r"\s*[年/／.-]\s*)?"
    # Only allow dots and hyphens for dates with a year, not section numbers like 1.6.
    r"(?P<month>\d{1,2})\s*(?(year)[月/／.-]|[月/／])\s*(?P<day>\d{1,2})(?!\d)(?:\s*日)?"
    r"(?:\s*[（(]\s*[月火水木金土日祝](?:曜(?:日)?)?(?:[・、][月火水木金土日祝])?\s*[）)])?"
    r"(?:\s*(?:まで\s*(?:[（(【]\s*|(?=[午前後正\d時分半:：\s]{1,20}必着))|(?:の\s*)?(?:[（(【]\s*)?)"
    r"(?:(?P<noon>正午)|(?:(?P<ampm>午[前後])\s*)?"
    r"(?P<hour>\d{1,2})\s*(?P<separator>[:：時])"
    r"(?:\s*(?P<minute>\d{1,2})(?![\d年月]|[./／]\d)(?:\s*分)?|(?P<half>半))?))?"
)
RANGE_MARK = r"(?:[～〜~–—－]|-(?!>)|から)"
ARROW = r"(?:→|->|⇒)"
RANGE = re.compile(rf"\s*{RANGE_MARK}\s*(?:翌年?\s*)?")
PERIOD_SEPARATOR = re.compile(rf"\s*(?:{RANGE_MARK}|{ARROW})\s*(?:翌年?\s*)?")
SHORT_RANGE = re.compile(DATE_RE.pattern + PERIOD_SEPARATOR.pattern + r"(?=\d{1,2}\s*日)")
RESULT_LABEL = re.compile(r"\s*(?:[（(【]\s*)?(?:予選|審査|選考|合否)?結果(?:発表|通知|公表)|\s*合格発表")
RELATIVE_END = re.compile(
    rf"(?P<marker>{PERIOD_SEPARATOR.pattern})(?:{RESULT_LABEL.pattern})"
    rf"\s*の?\s*(?:前日|当日|翌日)\s*[（(]\s*(?P<end>{DATE_RE.pattern})\s*(?:※\s*\d*\s*)?[）)]"
)
LABEL_SEPARATOR = re.compile(r"(?:[\s日時]|必着|厳守)*[、，,（(）)【】\[\]]")


def explicit_year(match):
    if match.group("era"):
        era_year = 1 if match.group("era_year") == "元" else int(match.group("era_year"))
        return 2018 + era_year
    return int(match.group("year")) if match.group("year") else None


def parse_date(match, default_year):
    year = explicit_year(match)
    if year is None:
        year = default_year
    if match.group("noon"):
        hour, minute = 12, 0
    elif match.group("hour") is None:
        hour, minute = 23, 59
    else:
        if match.group("separator") != "時" and match.group("minute") is None:
            return None
        hour = int(match.group("hour"))
        minute = 30 if match.group("half") else int(match.group("minute") or 0)
        if match.group("ampm"):
            if hour > 12:
                return None
            hour = hour % 12 + (12 if match.group("ampm") == "午後" else 0)
    try:
        return dt.datetime(year, int(match.group("month")), int(match.group("day")), hour, minute, tzinfo=JST)
    except ValueError:
        return None


def relevant_contexts(text):
    # PDF/Office layout may split a single date or label across several text runs.
    text = " ".join(text.split())
    text = re.sub(r"(?<!\d)(\d) (\d)(?= *[月日:：時分])", r"\1\2", text)
    windows = []
    for word in DEADLINE_WORDS.finditer(text):
        start, end = max(0, word.start() - 180), word.end() + 180
        if windows and start <= windows[-1][1]:
            start, _ = windows.pop()
        windows.append((start, end))
    return [_expand_period(text[start:end]) for start, end in windows]


def _expand_period(context):
    # The end and its correction can both omit the month (5月18日→25日→28日).
    for _ in range(2):
        context, count = SHORT_RANGE.subn(r"\g<0>\g<month>月", context)
        if not count:
            break
    return context


def _is_start(context, date):
    return (
        re.search(r"開始[日時:：は\s]*$", context[max(0, date.start() - 15):date.start()])
        or re.match(r"\s*(?:受付|登録|提出|応募)?開始", context[date.end():date.end() + 12])
    )


def _introduces_date(context, position):
    prefix = re.match(r"[\s:：は]*", context[position:])
    return DATE_RE.match(context, position + prefix.end()) is not None


def dates_for_deadline_word(context, word, date_matches):
    # The deadline is the nearest labelled date or the end of its own range.
    # A subsequent result announcement or delivery date must not win.
    if re.search(r"(?:問い?合わ?せ|質問)(?:の|受付)?\s*$", context[max(0, word.start() - 20):word.start()]):
        return []
    if re.match(r"[\s:：はが]*(?:未定|なし|ありません|後|間際|について)", context[word.end():word.end() + 20]):
        return []
    index = bisect_left(date_matches, word.end(), key=lambda item: item.start())
    before = date_matches[index - 1] if index else None
    after = date_matches[index] if index < len(date_matches) else None
    if before and word.start() - before.end() > 35:
        before = None
    if after and after.start() - word.end() > 100:
        after = None
    if before:
        suffix = context[before.end():word.start()]
        if _is_start(context, before) or not re.fullmatch(
            r"(?:[\s、，,（(がのにをで]|まで|もって|必着|提出|応募|申し?込み?|入力|登録)*", suffix
        ):
            before = None
    if word.group().startswith(("までに", "必着")):
        return [before] if before else []
    if after:
        prefix = context[word.end():after.start()]
        if re.fullmatch(r"(?:[\s:：、，,はがをの日時【】()（）\[\]]|必着|厳守|翌年)*", prefix):
            # 「9月1日締切、10月5日結果発表」 ends the label at the comma.
            # 「締切：9月1日」 and a period label still introduce the next date.
            if before and "間" not in word.group() and (not prefix.strip() or LABEL_SEPARATOR.match(prefix)):
                return [before]
            separator = PERIOD_SEPARATOR if "間" in word.group() else RANGE
            marker = separator.match(context, after.end())
            result = RESULT_LABEL.match(context, marker.end()) if marker else None
            if result:
                if not RANGE.fullmatch(marker.group()) and _introduces_date(context, result.end()):
                    return [after]
                return []
            if index + 1 < len(date_matches):
                following = date_matches[index + 1]
                between = context[after.end():following.start()]
                if separator.fullmatch(between):
                    label = RESULT_LABEL.match(context, following.end())
                    if label and not RANGE.fullmatch(between) and not _introduces_date(context, label.end()):
                        return [after]
                    return [following]
            if marker:
                return []  # The end of this period could not be read.
            return [after]
    return [before] if before else []


def _document_year(text, source, year):
    path = urlparse(source["url"]).path
    # Old news entries on the homepage do not determine this edition's schedule.
    if path in ("", "/") and source.get("year_hint"):
        return source["year_hint"], False
    # A heading such as 令和8年度 is also relevant in an undated, opaque download.
    dates = Counter(
        explicit for match in DATE_RE.finditer(text)
        if (explicit := explicit_year(match)) and parse_date(match, explicit)
    )
    heading = YEAR_LABEL.search(source["title"]) or YEAR_LABEL.search(text[:500])
    if heading and heading.group("fiscal"):
        return explicit_year(heading), True
    if dates:
        return dates.most_common(1)[0][0], False
    if heading:
        return explicit_year(heading), False
    upload_year = re.search(r"/uploads/(20\d{2})/", path)
    return (int(upload_year.group(1)) if upload_year else source.get("year_hint") or year), False


def _due_year(context, match, start, document_year, fiscal):
    month = int(match.group("month"))
    if start:
        between = context[start.end():match.start()]
        if PERIOD_SEPARATOR.fullmatch(between) or (len(between) <= 35 and _is_start(context, start)):
            start_month = int(start.group("month"))
            start_year = explicit_year(start) or document_year + (fiscal and start_month <= 3)
            return start_year + (month < start_month or "翌" in between)
    if context[max(0, match.start() - 5):match.start()].rstrip().endswith("翌年"):
        return document_year + 1
    return document_year + (fiscal and month <= 3)


def _revisions(context, matches):
    # Resolve corrections after selecting the labelled date or period end.
    revisions = {}
    for old, new in zip(matches, matches[1:]):
        between = context[old.end():new.start()]
        if not re.fullmatch(r"\s*(?:[（(]旧[）)]\s*)?" + ARROW + r"\s*(?:翌年\s*)?", between):
            continue
        suffix = context[new.end():new.end() + 16]
        if re.match(r"\s*(?:[（(]新[）)]|(?:に|へ)?(?:変更|延長|訂正))", suffix):
            revisions[old] = new
    return revisions


def _explicit_period(match):
    # Keep offsets for the source excerpt while parsing the parenthesized
    # date and any trailing time as an ordinary range end.
    prefix = match["marker"].ljust(match.start("end") - match.start())
    normalized = (prefix + match["end"]).ljust(len(match[0]))
    # An adjacent clock can belong to the next event. Require a deadline
    # cue for an external time followed by prose, but keep date-only links.
    trailing = match.string[match.end():]
    candidate = DATE_RE.match(normalized + trailing, match.start("end") - match.start())
    if candidate and candidate.end() > len(normalized):
        suffix = candidate.string[candidate.end():]
        if not re.match(rf"\s*(?:$|[。．、，,）)】]|です|となります|[（(]旧[）)]|まで|必着|厳守|締|〆|提出|期限|{ARROW})", suffix):
            return normalized[:-1] + match[0][-1]
    return normalized


def extract_deadlines(text, source, year):
    deadlines, seen = [], set()
    contexts = relevant_contexts(text)
    if not contexts:
        return []
    document_year, fiscal = _document_year(text, source, year)
    for original in contexts:
        context = RELATIVE_END.sub(_explicit_period, original)
        matches = list(DATE_RE.finditer(context))
        revisions = _revisions(context, matches)
        previous = dict(zip(matches[1:], matches))
        for word in DEADLINE_WORDS.finditer(context):
            for match in dates_for_deadline_word(context, word, matches):
                default_year = _due_year(context, match, previous.get(match), document_year, fiscal)
                while match in revisions:
                    revised = revisions[match]
                    between = context[match.end():revised.start()]
                    old_month = int(match.group("month"))
                    new_month = int(revised.group("month"))
                    extension = re.match(r"\s*(?:に|へ)?延長", context[revised.end():])
                    crosses_year = "翌年" in between or (new_month < old_month and extension is not None)
                    default_year = (explicit_year(match) or default_year) + crosses_year
                    match = revised
                due = parse_date(match, default_year)
                if not due or not year <= due.year <= year + 1 or due in seen:
                    continue
                seen.add(due)
                # Keep the actual date visible even in the shortened Discord excerpt.
                excerpt = original[max(0, match.start() - 150):match.end() + 150]
                # One reminder per JST due time, even across edits and multiple sources.
                fingerprint = hashlib.sha256(due.isoformat().encode()).hexdigest()[:20]
                deadlines.append({
                    "id": fingerprint, "due": due.isoformat(), "title": source["title"][:200],
                    "source": source["url"], "excerpt": excerpt,
                })
    return deadlines
