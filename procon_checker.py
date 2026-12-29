"""高専プロコンの公式サイトから新着記事と書類締切をDiscordに通知する。"""

import datetime as dt
import hashlib
import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urljoin, urlparse

import requests
from bs4 import BeautifulSoup

from deadline_history import (
    parse_timestamp,
    update_deadline_history,
    validate_deadline_state,
)
from deadline_parser import DATE_RE, JST, explicit_year, extract_deadlines, parse_date
from procon_documents import document_text

BASE_URL = "https://www.procon.gr.jp"
NEWS_URL = urljoin(BASE_URL, "/news/")
WEBHOOK_URL = os.environ.get("WEBHOOK_URL", "").strip()
NOTICE_STATE = Path("last_notice.json")
DEADLINE_STATE = Path("deadline_state.json")
DEADLINE_RETRY_INTERVAL = dt.timedelta(hours=1)
NEWS_PATH_RE = re.compile(r"/news/(\d{4})/(\d{1,2})/(\d{1,2})/\d+/?")
MAX_DOCUMENT_BYTES = 25 * 1024 * 1024


@dataclass
class Download:
    content: bytes
    headers: dict

    @property
    def text(self):
        return self.content.decode("utf-8-sig", errors="replace")


def fetch(url, *, timeout=30):
    # Content-Length may be absent or refer to the compressed response.
    with requests.get(url, timeout=timeout, stream=True, headers={"User-Agent": "procon-deadline-checker/2.0"}) as response:
        response.raise_for_status()
        data = bytearray()
        for chunk in response.iter_content(64 * 1024):
            if len(data) + len(chunk) > MAX_DOCUMENT_BYTES:
                raise ValueError("ダウンロードが25MBを超えています")
            data.extend(chunk)
        return Download(bytes(data), dict(response.headers))


def load_json(path, default):
    try:
        with path.open("r", encoding="utf-8") as file:
            state = json.load(file)
    except FileNotFoundError:
        return default
    except json.JSONDecodeError as error:
        raise ValueError(f"{path} のJSONが壊れています。通知履歴を復元してください") from error
    if not isinstance(state, dict):
        raise TypeError(f"{path} の形式が不正です")
    return state


def save_json(path, value):
    temp = None
    try:
        with tempfile.NamedTemporaryFile(dir=path.parent, delete=False, mode="w", encoding="utf-8", newline="\n") as file:
            temp = Path(file.name)
            json.dump(value, file, ensure_ascii=False, indent=2)
            file.write("\n")
        temp.replace(path)
    finally:
        if temp is not None:
            temp.unlink(missing_ok=True)


def send_embed(title, description, color, footer):
    payload = {
        "embeds": [{"title": title, "description": description, "color": color, "footer": {"text": footer}}],
        "allowed_mentions": {"parse": []},
    }
    try:
        response = requests.post(
            WEBHOOK_URL, params={"wait": "true"}, json=payload, timeout=(5, 20), allow_redirects=False,
        )
    except (requests.RequestException, ValueError) as error:
        # requests の例外メッセージには秘密の Webhook パスが含まれることがある。
        raise RuntimeError(f"Discordへの接続に失敗しました ({type(error).__name__})") from None
    if not 200 <= response.status_code < 300:
        raise RuntimeError(f"Discordへの通知に失敗しました (HTTP {response.status_code})")


def official_link(href, base):
    try:
        parsed = urlparse(urljoin(base, href.strip()))
    except ValueError:
        return None
    if parsed.scheme not in ("https", "http") or parsed.netloc.lower() not in ("www.procon.gr.jp", "procon.gr.jp"):
        return None
    return parsed._replace(scheme="https", netloc="www.procon.gr.jp", fragment="").geturl()


def notice_key(link):
    normalized = official_link(link, "")
    if not normalized:
        return None
    parsed = urlparse(normalized)
    match = NEWS_PATH_RE.fullmatch(parsed.path)
    if not match:
        return None
    try:
        return dt.date(*map(int, match.groups())), int(parsed.path.rstrip("/").rsplit("/", 1)[-1])
    except ValueError:
        return None


def get_notices():
    soup = BeautifulSoup(fetch(NEWS_URL).text, "html.parser")
    notices = {}
    article_links = 0
    for link_tag in soup.select("a[href]"):
        link = official_link(link_tag["href"], NEWS_URL)
        if not link or not NEWS_PATH_RE.fullmatch(urlparse(link).path):
            continue
        article_links += 1
        key = notice_key(link)
        title = link_tag.get_text(" ", strip=True)
        if key and title and key not in notices:
            clean_link = urlparse(link)._replace(query="").geturl()
            notices[key] = {"date": key[0].strftime("%Y/%m/%d"), "title": title, "link": clean_link}
    if not notices:
        if article_links:
            print("::warning::お知らせの日付またはタイトルを読み取れませんでした")
        elif not re.search(r"お知らせ(?:は|が)ありません", soup.get_text(strip=True)):
            raise ValueError("公式サイトのお知らせ一覧を認識できませんでした")
    return notices


def saved_notice_key(link, field):
    key = notice_key(link) if isinstance(link, str) else None
    if not key:
        raise ValueError(f"{NOTICE_STATE} の {field} が有効な記事URLではありません")
    return key


def notice_history(today):
    last = load_json(NOTICE_STATE, {}) or {}
    links = last.get("links", [])
    if not isinstance(links, list):
        raise TypeError(f"{NOTICE_STATE} の links が配列ではありません")
    if last and not links and "link" not in last and "pending" not in last:
        raise ValueError(f"{NOTICE_STATE} に記事のURLがありません")
    sent = {}
    fields = [(f"links[{index}]", link) for index, link in enumerate(links)]
    if "link" in last:
        fields.append(("link", last["link"]))
    for field, link in fields:
        key = saved_notice_key(link, field)
        if 0 <= (today - key[0]).days <= 1:
            sent[key] = link

    # Validate the entire queue before expiration, de-duplication or a write.
    queue = last.get("pending", [])
    if not isinstance(queue, list):
        raise TypeError(f"{NOTICE_STATE} の pending が配列ではありません")
    pending = {}
    for index, item in enumerate(queue):
        field = f"pending[{index}]"
        if not isinstance(item, dict):
            raise TypeError(f"{NOTICE_STATE} の {field} が不正です")
        key = saved_notice_key(item.get("link"), f"{field}.link")
        if not isinstance(item.get("title"), str) or not item["title"].strip():
            raise ValueError(f"{NOTICE_STATE} の {field}.title が不正です")
        date = item.get("date")
        if (not isinstance(date, str) or not re.fullmatch(r"\d{4}/\d{1,2}/\d{1,2}", date)
                or tuple(map(int, date.split("/"))) != (key[0].year, key[0].month, key[0].day)):
            raise ValueError(f"{NOTICE_STATE} の {field}.date が記事URLの日付と一致しません")
        # Retry a failed send even if the article has left the first page.
        if key not in sent and 0 <= (today - key[0]).days <= 1:
            pending[key] = item
    return last, sent, pending


def check_latest_notice(now=None):
    today = (now or dt.datetime.now(JST)).astimezone(JST).date()
    last, sent, pending = notice_history(today)
    failures = []
    try:
        notices = get_notices()
        yesterday = today - dt.timedelta(days=1)
        # Only backfill newer articles on an established installation.
        latest_sent = max(sent, default=(yesterday, 0))
        for key, item in notices.items():
            date = key[0]
            missed = last and date == yesterday and key > latest_sent
            if (date == today or missed) and key not in sent:
                pending[key] = item
        print(f"お知らせ一覧 {len(notices)}件、未通知 {len(pending)}件")
    except (requests.RequestException, ValueError) as error:
        failures.append(str(error))

    if not pending and last.get("pending") and WEBHOOK_URL:
        save_json(NOTICE_STATE, {**last, "pending": []})
    for key in sorted(pending):
        notice = pending[key]
        if not WEBHOOK_URL:
            print(f"WEBHOOK_URLが未設定のためDiscordへ通知しません: {notice['title']}")
            continue
        description = f"**{notice['title'][:500]}**\n**日付**: {notice['date']}\n[公式サイト]({notice['link']})"
        try:
            send_embed("高専プロコン 新着お知らせ", description, 5811194, "高専プロコンチェッカー")
        except RuntimeError as error:
            failures.append(str(error))
        else:
            del pending[key]
            sent[key] = notice["link"]
            last = {**notice, "links": list(sent.values())}
        last["pending"] = list(pending.values())
        save_json(NOTICE_STATE, last)
    if failures:
        raise RuntimeError(" / ".join(failures))


def is_downloadable_link(href, label):
    path = urlparse(href).path.lower()
    return (path.endswith((".pdf", ".docx", ".xlsx")) or "/uploads/download/" in path
            or ("wp-content/uploads/" in path and "ダウンロード" in label))


def event_year(soup):
    # Date boxes are repeated for desktop/mobile. Do not infer the year from news dates.
    for selector in (".date-box .date-year", ".org-box"):
        years = {int(value) for node in soup.select(selector) for value in re.findall(r"20\d{2}", node.get_text(strip=True))}
        if len(years) == 1:
            return years.pop()
    return None


def discover_sources(year):
    soup = BeautifulSoup(fetch(BASE_URL).text, "html.parser")
    site_year = event_year(soup)
    sources = [{"url": BASE_URL, "title": f"高専プロコン公式ページ ({site_year or year})",
                "year_hint": site_year, "text": soup.get_text("\n", strip=True)}]
    seen = {BASE_URL}
    for link in soup.select("a[href]"):
        href = official_link(link["href"], BASE_URL)
        if not href or href in seen:
            continue
        label = link.get_text(" ", strip=True)
        for parent in link.parents:
            if parent.name not in ("li", "dd", "div"):
                continue
            parent_label = parent.get_text(" ", strip=True)
            if len(label) < len(parent_label) <= 250:
                label = parent_label
                break
        if not is_downloadable_link(href, label):
            continue
        match = re.search(r"/uploads/(20\d{2})/", urlparse(href).path)
        if match and int(match.group(1)) < year - 1:
            continue
        seen.add(href)
        group = link.find_parent("dd")
        published = group.select_one(".updata") if group else None
        date = DATE_RE.search(published.get_text(" ", strip=True)) if published else None
        publication_year = explicit_year(date) if date and parse_date(date, year) else None
        sources.append({"url": href, "title": label or Path(urlparse(href).path).name,
                        "published_year": publication_year, "year_hint": publication_year or site_year})
    if len(sources) == 1 and not soup.select_one("#top-schedule .scd-date"):
        raise ValueError("公式トップのスケジュールと資料一覧を認識できませんでした")
    return sources


def download_text(source):
    if "text" in source:
        return source["text"]
    response = fetch(source["url"])
    return document_text(response, source["url"])


def group_deadlines(deadlines, failed_urls):
    # Keep the evidence for each document even when Discord gets one reminder.
    by_due = {}
    for item in deadlines:
        by_due.setdefault(item["due"], []).append(item)

    grouped = []
    for due, items in sorted(by_due.items()):
        # Prefer a working link, then the longest available context.
        primary = max(items, key=lambda item: (item["source"] not in failed_urls, len(item["excerpt"])))
        titles = dict.fromkeys([primary["title"], *(item["title"] for item in items)])
        deadline = {**primary, "title": " / ".join(list(titles)[:3])}
        if len(items) > 1:
            deadline["sources"] = [
                {field: item[field] for field in ("source", "title", "excerpt")} for item in items
            ]
        if not WEBHOOK_URL:
            print(f"抽出日時 {due} {deadline['title']}")
        grouped.append(deadline)
    return grouped


class MissingDocuments(ValueError):
    """The schedule is visible but all document links have disappeared."""


def collect_deadlines(now, source_years=None, *, previous=None, confirm_missing=False):
    deadlines = []
    failed_urls = set()
    current_years = {}
    sources = discover_sources(now.year)
    if len(sources) == 1 and not confirm_missing and previous:
        if any(item["source"] != BASE_URL
               for record in previous.values() if parse_timestamp(record["due"]) >= now
               for item in record.get("sources", [record])):
            raise MissingDocuments("資料リンクがすべて消失したため再確認します")

    for source in sources:
        try:
            text = download_text(source)
            if source_years is not None and "text" not in source and text:
                # A download may survive a site redesign or be replaced at the same URL.
                fingerprint = hashlib.sha256("".join(text.split()).encode()).hexdigest()[:20]
                hint = source.get("published_year") or source_years.get(fingerprint) or source.get("year_hint") or now.year
                current_years[fingerprint] = hint
                source = {**source, "year_hint": hint}
            found = extract_deadlines(text, source, now.year)
            deadlines.extend(found)
            print(f"締切候補 {len(found)}件: {source['title']}")
        except (requests.RequestException, ValueError, OSError) as error:
            print(f"資料を読み取れませんでした: {source['url']} ({error})")
            failed_urls.add(source["url"])
    if source_years is not None:
        # An unchanged, undated file can disappear and return in a later edition.
        source_years.update(current_years)

    # Only unavailable documents get a fallback. A successful, empty document
    # or a removed link must be allowed to withdraw its old deadline immediately.
    if failed_urls and previous:
        for key, record in previous.items():
            # Fresh dates use JST; older files may use UTC for the same instant.
            due = parse_timestamp(record["due"]).isoformat()
            for item in record.get("sources", [record]):
                if item["source"] in failed_urls:
                    deadlines.append({"id": key, "due": due, "source": item["source"],
                                      "title": item["title"], "excerpt": item["excerpt"]})
    return group_deadlines(deadlines, failed_urls), not failed_urls


def reminder_threshold(days_left):
    days = {int(v) for v in os.environ.get("DEADLINE_REMINDER_DAYS", "14,7,3,1,0").split(",")}
    if min(days) < 0:
        raise ValueError("DEADLINE_REMINDER_DAYS には0以上の日数を指定してください")
    return min((day for day in days if 0 <= days_left <= day), default=None)


def state_timestamp(state, key):
    return parse_timestamp(state[key]) if key in state else None


def deadline_check_due(now, state):
    now = now.astimezone(JST)
    interval = dt.timedelta(hours=int(os.environ.get("DEADLINE_CHECK_INTERVAL_HOURS", "24")))
    if interval < dt.timedelta():
        raise ValueError("DEADLINE_CHECK_INTERVAL_HOURS には0以上の時間を指定してください")
    attempted_at = state_timestamp(state, "last_failed_scan_at")
    if attempted_at and attempted_at <= now and attempted_at.year == now.year:
        return now >= attempted_at + min(DEADLINE_RETRY_INTERVAL, interval)
    checked_at = state_timestamp(state, "last_checked_at")
    return (checked_at is None or checked_at > now or checked_at.year != now.year
            or now >= checked_at + interval)


def refresh_deadlines(now, state):
    records = state["deadlines"]
    try:
        deadlines, complete = collect_deadlines(
            now, state.setdefault("source_years", {}), previous=records,
            confirm_missing=state.get("missing_documents") is True,
        )
    except (requests.RequestException, ValueError) as error:
        print(f"::warning::公式ページを確認できませんでした。保存済みの締切を維持します: {error}")
        if isinstance(error, MissingDocuments):
            state["missing_documents"] = True
        state["last_failed_scan_at"] = now.isoformat()
        return

    state.pop("missing_documents", None)
    update_deadline_history(state, deadlines, now)
    if complete:
        state["last_checked_at"] = now.isoformat()
        state.pop("last_failed_scan_at", None)
        print(f"資料走査完了、締切 {len(deadlines)}件")
    else:
        print("::warning::取得失敗した資料のみ前回の締切を維持して再試行します")
        state["last_failed_scan_at"] = now.isoformat()


def check_deadlines(now=None):
    # An explicit time freezes a replay. Live runs may cross a deadline or
    # midnight during a scan or while sending a previous reminder.
    def current_time():
        return now.astimezone(JST) if now is not None else dt.datetime.now(JST)

    state = load_json(DEADLINE_STATE, {"deadlines": {}})
    validate_deadline_state(state, DEADLINE_STATE)
    started = current_time()
    changed = deadline_check_due(started, state)
    if changed:
        refresh_deadlines(started, state)

    failures = []
    for record in sorted(state["deadlines"].values(), key=lambda item: item["due"]):
        due = parse_timestamp(record["due"])
        current = current_time()
        days_left = (due.date() - current.date()).days
        threshold = None if due < current else reminder_threshold(days_left)
        if threshold is None or threshold in record["notified"]:
            continue
        when = "本日" if days_left == 0 else f"あと{days_left}日"
        description = (
            f"**{when}（{due.strftime('%Y年%m月%d日 %H:%M')}締切）**\n"
            f"**資料**: {record['title']}\n> {record['excerpt'][:350]}\n[締切が記載された資料]({record['source']})"
        )
        print(f"締切通知: {record['title']} / {when}")
        if not WEBHOOK_URL:
            print(description)
            continue
        try:
            send_embed("⏰ 高専プロコン 書類締切のお知らせ", description, 15105570, "必ず原本も確認してください")
        except RuntimeError as error:
            failures.append(str(error))
            continue
        record["notified"].append(threshold)
        save_json(DEADLINE_STATE, state)
        changed = False
    if changed and WEBHOOK_URL:
        save_json(DEADLINE_STATE, state)
    if failures:
        raise RuntimeError(" / ".join(failures))


def main():
    failures = []
    for name, checker in (("news", check_latest_notice), ("deadlines", check_deadlines)):
        try:
            checker()
        except Exception as error:  # noqa: BLE001 - one monitor must not prevent the other from running
            failures.append(f"{name}: {error}")
            print(f"{name}の確認に失敗しました: {error}")
    if failures:
        raise SystemExit(" / ".join(failures))


if __name__ == "__main__":
    main()
