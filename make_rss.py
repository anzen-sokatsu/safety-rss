import json
import os
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime
from urllib.parse import urljoin

import requests
from bs4 import BeautifulSoup

# 監視対象のURL
TARGET_URL = "https://www.mhlw.go.jp/stf/shingi/shingi-rousei_126972.html"

# 監視する表の列番号（0始まり：3=議事録／議事要旨、4=資料等、5=開催案内）
TARGET_COLS = {
    3: "議事録／議事要旨",
    4: "資料等",
    5: "開催案内",
}

HISTORY_FILE = "history.json"
OUTPUT_DIR = "public"
OUTPUT_FILE = os.path.join(OUTPUT_DIR, "feed.xml")


def fetch_items():
    res = requests.get(TARGET_URL, timeout=30)
    res.raise_for_status()
    res.encoding = res.apparent_encoding
    soup = BeautifulSoup(res.text, "html.parser")

    items = []
    seen_in_page = set()

    for tr in soup.find_all("tr"):
        cells = tr.find_all(["th", "td"])
        # 6列未満の行や、「第〇回」の行以外はスキップ
        if len(cells) < 6:
            continue

        round_text = cells[0].get_text(" ", strip=True)
        if "第" not in round_text or "回" not in round_text:
            continue

        # 開催日と議題を説明文用に取得
        date_text = cells[1].get_text(" ", strip=True)
        agenda_text = cells[2].get_text(" ", strip=True)
        summary = f"開催日: {date_text} / 議題: {agenda_text}"

        # 4〜6列目（議事録／議事要旨、資料等、開催案内）のリンクをすべて取得
        for col_idx, col_label in TARGET_COLS.items():
            for a in cells[col_idx].find_all("a", href=True):
                link_text = a.get_text(strip=True)
                if not link_text:
                    continue

                full_url = urljoin(TARGET_URL, a["href"])
                if full_url in seen_in_page:
                    continue
                seen_in_page.add(full_url)

                title = f"{round_text}【{col_label}】{link_text}"
                items.append({
                    "url": full_url,
                    "title": title,
                    "description": summary[:300],
                })

    return items


def main():
    if os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "r", encoding="utf-8") as f:
            history = json.load(f)
    else:
        history = {}

    found_items = fetch_items()
    now_ts = int(datetime.now(timezone.utc).timestamp())

    if not history:
        # 初回実行時は既存項目を過去の時刻で登録（初回の一斉通知を防止）
        base_ts = now_ts - len(found_items) - 10
    else:
        max_ts = max(v["pub_ts"] for v in history.values())
        base_ts = max(now_ts, int(max_ts) + 1)

    offset = 0
    updated = False
    for item in reversed(found_items):
        if item["url"] not in history:
            history[item["url"]] = {
                "title": item["title"],
                "description": item["description"],
                "pub_ts": base_ts + offset,
            }
            offset += 1
            updated = True

    if updated or not os.path.exists(HISTORY_FILE):
        with open(HISTORY_FILE, "w", encoding="utf-8") as f:
            json.dump(history, f, ensure_ascii=False, indent=2)

    # 新しい順に最大30件をRSS（XML）へ出力
    sorted_entries = sorted(
        history.items(), key=lambda kv: kv[1]["pub_ts"], reverse=True
    )[:30]

    rss = ET.Element("rss", version="2.0")
    channel = ET.SubElement(rss, "channel")
    ET.SubElement(channel, "title").text = "労働政策審議会（安全衛生分科会）更新情報"
    ET.SubElement(channel, "link").text = TARGET_URL
    ET.SubElement(channel, "description").text = "議事録・資料・開催案内の公開を自動検知するRSS"

    for url, info in sorted_entries:
        item_el = ET.SubElement(channel, "item")
        ET.SubElement(item_el, "title").text = info["title"]
        ET.SubElement(item_el, "link").text = url
        guid = ET.SubElement(item_el, "guid", isPermaLink="true")
        guid.text = url
        ET.SubElement(item_el, "description").text = info["description"]
        dt = datetime.fromtimestamp(info["pub_ts"], tz=timezone.utc)
        ET.SubElement(item_el, "pubDate").text = format_datetime(dt)

    os.makedirs(OUTPUT_DIR, exist_ok=True)
    tree = ET.ElementTree(rss)
    ET.indent(tree, space="  ")
    tree.write(OUTPUT_FILE, encoding="utf-8", xml_declaration=True)


if __name__ == "__main__":
    main()
