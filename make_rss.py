import csv
import json
import os
import re
import posixpath
from urllib.parse import unquote, quote
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from email.utils import format_datetime
from urllib.parse import urljoin, urldefrag, urlparse

import requests
from bs4 import BeautifulSoup

TARGETS_FILE = 'targets.csv'
HISTORY_FILE = 'history.json'
STATE_FILE = 'monitor_state.json'
OUTPUT_DIR = 'public'
LEGACY_ID = '002'
TIMEOUT = 25
MAX_CHILDREN = 400
SESSION = requests.Session()
SESSION.headers.update({'User-Agent': 'SafetyRSSMonitor/1.0 (public-page monitoring)'})


def normalize(url):
    # Remove fragments, stray whitespace and percent-encode Japanese/spaces in paths.
    url = urldefrag(url.strip())[0]
    parts = urlparse(url)
    path = quote(unquote(parts.path).strip(), safe="/!$&'()*+,;=:@-._~%")
    return parts._replace(path=path).geturl()


def read_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def save_json(path, data):
    with open(path, 'w', encoding='utf-8') as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write('\n')


def targets():
    with open(TARGETS_FILE, encoding='utf-8-sig', newline='') as f:
        rows = list(csv.DictReader(f))
    result = []
    for row in rows:
        if row['enabled'].strip().lower() not in ('true', '1', 'yes'):
            continue
        depth = int(row['depth'])
        if depth not in (1, 2):
            raise ValueError('depth must be 1 or 2')
        url = normalize(row['url'])
        if urlparse(url).scheme != 'https':
            raise ValueError('Only HTTPS targets supported: ' + url)
        result.append({'id': row['id'].strip(), 'name': row['name'].strip(),
                       'url': url, 'depth': depth})
    return result


def fetch(url):
    response = SESSION.get(url, timeout=TIMEOUT)
    response.raise_for_status()
    if 'html' not in response.headers.get('Content-Type', '').lower():
        raise ValueError('Not HTML: ' + url)
    response.encoding = response.apparent_encoding
    return BeautifulSoup(response.text, 'html.parser')


def content_area(soup):
    # Avoid menus, footer, breadcrumb and other site-wide navigation.
    for selector in ('main', 'article', '#main', '#content', '.main', '#contents', '.contents'):
        area = soup.select_one(selector)
        if area and len(area.find_all('a', href=True)) >= 3:
            return area
    body = soup.body or soup
    for element in body.select('header, footer, nav, aside, .breadcrumb, #breadcrumb'):
        element.decompose()
    return body


def links(soup, base, host, scope=None):
    output = {}
    area = scope if scope is not None else content_area(soup)
    for a in area.find_all('a', href=True):
        href = a['href'].strip()
        if not href or href.lower().startswith(('javascript:', 'mailto:', 'tel:', '#')):
            continue
        url = normalize(urljoin(base, href))
        parsed = urlparse(url)
        if parsed.scheme != 'https' or parsed.hostname != host:
            continue
        if url == normalize(base) or re.search(r'\.(?:jpg|jpeg|png|gif|svg|css|js|zip)(?:$|\?)', parsed.path, re.I):
            continue
        text = a.get_text(' ', strip=True) or a.get('title', '').strip()
        if text and not any(w in text for w in ('ページの先頭', 'サイトマップ', 'お問い合わせ', '前のページに戻る')):
            output.setdefault(url, text[:180])
    return output


def parent_links(target, soup):
    host = urlparse(target['url']).hostname
    if target['id'] == LEGACY_ID:
        return {}
    found = links(soup, target['url'], host)
    # The MHLW index links to individual meeting pages. NPA also embeds PDF
    # documents directly on its index, which must be monitored as items.
    if target['id'] == '001':
        return {u: t for u, t in found.items()
                if urlparse(u).path.lower().endswith(('.html', '.htm'))
                and '/stf/' in urlparse(u).path}
    return found


def legacy_items(soup, base):
    found = {}
    for tr in soup.find_all('tr'):
        cells = tr.find_all(['th', 'td'], recursive=False)
        if len(cells) < 6:
            continue
        round_text = cells[0].get_text(' ', strip=True)
        if '第' not in round_text or '回' not in round_text:
            continue
        summary = ('開催日: ' + cells[1].get_text(' ', strip=True) +
                   ' / 議題: ' + cells[2].get_text(' ', strip=True))[:300]
        for col, label in ((3, '議事録／議事要旨'), (4, '資料等'), (5, '開催案内')):
            for a in cells[col].find_all('a', href=True):
                text = a.get_text(' ', strip=True)
                if not text:
                    continue
                url = normalize(urljoin(base, a['href']))
                found.setdefault(url, {'title': f'{round_text}【{label}】{text}',
                                       'description': summary})
    return found


def write_feed(path, title, homepage, entries):
    rss = ET.Element('rss', version='2.0')
    channel = ET.SubElement(rss, 'channel')
    ET.SubElement(channel, 'title').text = title
    ET.SubElement(channel, 'link').text = homepage
    ET.SubElement(channel, 'description').text = '公開ページに追加されたリンクの更新情報'
    for key, info in sorted(entries, key=lambda x: x[1]['pub_ts'], reverse=True)[:30]:
        item = ET.SubElement(channel, 'item')
        ET.SubElement(item, 'title').text = info['title']
        ET.SubElement(item, 'link').text = info['url']
        ET.SubElement(item, 'guid', isPermaLink='false').text = key
        ET.SubElement(item, 'description').text = info['description']
        dt = datetime.fromtimestamp(info['pub_ts'], tz=timezone.utc)
        ET.SubElement(item, 'pubDate').text = format_datetime(dt)
    tree = ET.ElementTree(rss)
    ET.indent(tree, space='  ')
    tree.write(path, encoding='utf-8', xml_declaration=True)


def main():
    config = targets()
    history = read_json(HISTORY_FILE, {})
    state = read_json(STATE_FILE, {})
    # Preserve existing RSS entries and their timestamps; use separate state for new monitoring.
    now = int(time.time())
    new_events = []
    successes = 0
    for target in config:
        tid = target['id']
        previous = state.get(tid, {})
        try:
            soup = fetch(target['url'])
        except (requests.RequestException, ValueError) as exc:
            print(f'WARNING parent fetch failed [{tid}]: {exc}')
            continue
        successes += 1
        host = urlparse(target['url']).hostname
        parents = parent_links(target, soup)
        current = {}
        if tid == LEGACY_ID:
            for url, data in legacy_items(soup, target['url']).items():
                current[url] = data
        else:
            for url, text in parents.items():
                current[url] = {'title': '新しい個別ページ: ' + text,
                                'description': target['name']}
        if target['depth'] == 2:
            children = {u: t for u, t in parents.items() if urlparse(u).path.lower().endswith(('.html', '.htm'))} if tid != LEGACY_ID else {
                url: data['title'] for url, data in current.items()
                if urlparse(url).path.endswith(('.html', '.htm'))}
            if len(children) > MAX_CHILDREN:
                print(f'WARNING [{tid}] too many children ({len(children)}), skipping child scan')
                children = {}
            for child_url, child_title in children.items():
                try:
                    child_soup = fetch(child_url)
                    child_links = links(child_soup, child_url, host)
                except (requests.RequestException, ValueError) as exc:
                    print(f'WARNING child fetch failed: {child_url}: {exc}')
                    continue
                for url, text in child_links.items():
                    current.setdefault(url, {'title': f'{child_title}【追加リンク】{text}',
                                             'description': f'{target["name"]} / {child_url}'})
        # A new source is baselined without emitting old links. A failed child fetch
        # does not remove previous observations, avoiding a later false alert.
        old_seen = set(previous.get('seen', []))
        # First run after this parser upgrade: baseline newly supported NPA PDF links.
        # This prevents historical PDF links from appearing as thousands of new items.
        if tid == '003' and previous.get('parser_version', 1) < 2:
            state[tid] = {'initialized': True, 'seen': sorted(old_seen | set(current)), 'parser_version': 2}
            print(f'Parser migration baseline [{tid}]: {len(current)} links')
            continue
        if not previous.get('initialized'):
            state[tid] = {'initialized': True, 'seen': sorted(current), 'parser_version': 2}
            print(f'Baseline [{tid}]: {len(current)} links')
            continue
        for url, data in current.items():
            if url not in old_seen:
                new_events.append((tid, url, data))
        state[tid] = {'initialized': True, 'seen': sorted(old_seen | set(current)), 'parser_version': 2}
    if not successes:
        raise RuntimeError('All parent pages failed; not updating state or RSS')
    # Keep original history keys and timestamps intact. Add only new events.
    for index, (tid, url, data) in enumerate(new_events):
        key = url if url not in history else f'{tid}|{url}'
        if key in history:
            continue
        history[key] = {'title': data['title'], 'description': data['description'],
                        'pub_ts': now + index, 'url': url, 'source_id': tid}
    save_json(STATE_FILE, state)
    save_json(HISTORY_FILE, history)
    os.makedirs(OUTPUT_DIR, exist_ok=True)
    combined = [(key, dict(info, url=info.get('url', key))) for key, info in history.items()]
    write_feed(os.path.join(OUTPUT_DIR, 'feed.xml'), '安全情報・審議会更新RSS',
               config[0]['url'], combined)
    for target in config:
        tid = target['id']
        entries = [(key, info) for key, info in combined
                   if info.get('source_id') == tid or (tid == LEGACY_ID and 'source_id' not in info)]
        write_feed(os.path.join(OUTPUT_DIR, f'feed-{tid}.xml'),
                   target['name'] + ' 更新情報', target['url'], entries)
    print(f'Successful parent pages: {successes}; new links: {len(new_events)}')


if __name__ == '__main__':
    main()
