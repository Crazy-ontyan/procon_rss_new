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


def check_latest_notice(now):
    today = now.astimezone(JST).date()
    last = load_json(NOTICE_STATE, {}) or {}
    links = last.get("links", []) + ([last["link"]] if "link" in last else [])
    if last and not links and "pending" not in last:
        raise ValueError(f"{NOTICE_STATE} に記事のURLがありません")
    sent = {}
    for link in links:
        key = notice_key(link)
        if not key:
            raise ValueError(f"{NOTICE_STATE} の記事URLが不正です")
        if key[0] == today:
            sent[key] = link
    # Reattempt only known failures on the next JST day. Never backfill old articles.
    pending = {key: item for item in last.get("pending", [])
               if (key := notice_key(item["link"])) and key not in sent and 0 <= (today - key[0]).days <= 1}
    failures = []
    try:
        notices = get_notices()
        pending.update((key, item) for key, item in notices.items() if key[0] == today and key not in sent)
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


def collect_deadlines(now, source_years=None):
    deadlines = []
    complete = True
    current_years = {}
    for source in discover_sources(now.year):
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
            complete = False
    if source_years is not None:
        if complete:
            source_years.clear()
        source_years.update(current_years)

    grouped = {}
    for deadline in deadlines:
        due = deadline["due"]
        if due not in grouped:
            grouped[due] = deadline
            grouped[due]["titles"] = [deadline["title"]]
            continue
        current = grouped[due]
        if deadline["title"] not in current["titles"]:
            current["titles"].append(deadline["title"])
        if len(deadline["excerpt"]) > len(current["excerpt"]):
            current["excerpt"] = deadline["excerpt"]
            current["source"] = deadline["source"]
            current["titles"].remove(deadline["title"])
            current["titles"].insert(0, deadline["title"])
        current["title"] = " / ".join(current["titles"][:3])
    if not WEBHOOK_URL:
        for due, item in sorted(grouped.items()):
            print(f"抽出日時 {due} {item['title']}")
    return sorted(grouped.values(), key=lambda d: d["due"]), complete


def reminder_threshold(days_left):
    days = {int(v) for v in os.environ.get("DEADLINE_REMINDER_DAYS", "14,7,3,1,0").split(",")}
    if min(days) < 0:
        raise ValueError("DEADLINE_REMINDER_DAYS には0以上の日数を指定してください")
    return min((day for day in days if 0 <= days_left <= day), default=None)


def state_timestamp(state, key):
    try:
        value = dt.datetime.fromisoformat(state.get(key))
    except (TypeError, ValueError):
        return None
    return value.astimezone(JST) if value.tzinfo else value.replace(tzinfo=JST)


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
        deadlines, complete = collect_deadlines(now, state.setdefault("source_years", {}))
    except (requests.RequestException, ValueError) as error:
        print(f"公式ページを確認できませんでした: {error}")
        deadlines, complete = [], False

    # An announcement can be taken down for correction, then posted again.
    # Remember its sent thresholds until the due time, without sending while absent.
    removed = {due: sent for due, sent in state.get("removed", {}).items() if dt.datetime.fromisoformat(due) >= now}
    discovered_ids = set()
    for deadline in deadlines:
        key = deadline["id"]
        discovered_ids.add(key)
        if key not in records:
            records[key] = {"notified": removed.pop(deadline["due"], [])}
        record = records[key]
        record.update({field: deadline[field] for field in ("due", "title", "source", "excerpt")})
    if complete:
        for key in records.keys() - discovered_ids:
            previous = records.pop(key)
            due = state_timestamp(previous, "due")
            if due and due >= now and previous["notified"]:
                removed[due.isoformat()] = previous["notified"]
        state["last_checked_at"] = now.isoformat()
        state.pop("last_failed_scan_at", None)
        print(f"資料走査完了、締切 {len(records)}件")
    else:
        print("::warning::資料走査が未完了です。保存済みの締切を維持して再試行します")
        state["last_failed_scan_at"] = now.isoformat()
    if removed:
        state["removed"] = removed
    else:
        state.pop("removed", None)


def check_deadlines(now):
    now = now.astimezone(JST)
    state = load_json(DEADLINE_STATE, {"deadlines": {}})
    if not isinstance(state.get("deadlines"), dict):
        raise TypeError(f"{DEADLINE_STATE} の締切履歴の形式が不正です")
    changed = deadline_check_due(now, state)
    if changed:
        refresh_deadlines(now, state)

    failures = []
    for record in sorted(state["deadlines"].values(), key=lambda item: item["due"]):
        due = state_timestamp(record, "due")
        if not due:
            raise ValueError(f"{DEADLINE_STATE} の締切日時が不正です")
        days_left = (due.date() - now.date()).days
        threshold = None if due < now else reminder_threshold(days_left)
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
    now = dt.datetime.now(JST)
    failures = []
    for name, checker in (("news", check_latest_notice), ("deadlines", check_deadlines)):
        try:
            checker(now)
        except Exception as error:  # noqa: BLE001 - one monitor must not prevent the other from running
            failures.append(f"{name}: {error}")
            print(f"{name}の確認に失敗しました: {error}")
    if failures:
        raise SystemExit(" / ".join(failures))


if __name__ == "__main__":
    main()
