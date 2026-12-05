#!/usr/bin/env python3
"""Builds one checked IPTV playlist from Free-TV/IPTV and iptv-org country lists, grouped in Russian.

Two-tier sources per country (30 countries):
  Tier 1 (priority): Free-TV/IPTV curated national broadcasters.
  Tier 2 (expansion): iptv-org/iptv country playlists, pre-ranked by popularity signals and capped
                      before HTTP probing so CI finishes in a few minutes.

Inside each country, channels are deduplicated by URL and normalized name, sorted so live
(HTTP 200) and popular/curated channels appear first, and capped at MAX_CHANNELS_PER_COUNTRY.

Two ways to run:
  build_playlist.py free-channels.m3u
      CI mode (GitHub Actions, outside Russia): keeps streams that answer and ones that only refuse
      this location (HTTP 400/401/403/451), since they may work from Russia. URLs listed in
      ru-blocklist.txt are skipped. A stream already in the playlist is dropped only after failing
      3 runs in a row (counts are kept in state/fails.json); a new stream that fails is not added.
  build_playlist.py free-channels.m3u --strict --write-blocklist ru-blocklist.txt
      Run from Russia (the home network): keeps only streams that answer here and records
      everything else in the blocklist, so the next CI runs skip it as well.

Either way, if the new playlist would have more than 30% fewer channels than the existing one
(sources or the network are down), nothing is written and the script exits with an error.
"""
import argparse
import json
import os
import re
import sys
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor

FREE_TV_BASE = 'https://raw.githubusercontent.com/Free-TV/IPTV/master/playlists/'
IPTV_ORG_BASE = 'https://iptv-org.github.io/iptv/countries/'
BASE = FREE_TV_BASE

# (group shown in the player, Free-TV playlist path or None, iptv-org country path or None)
# An optional 4th element (compiled regex) filters entries by their source group-title.
SOURCES = [
    ('Россия', 'playlist_russia.m3u8', 'ru.m3u'),
    ('Беларусь', 'playlist_belarus.m3u8', 'by.m3u'),
    ('Казахстан', 'playlist_kazakhstan.m3u8', 'kz.m3u'),
    ('Сербия', 'playlist_serbia.m3u8', 'rs.m3u'),
    ('Босния и Герцеговина', 'playlist_bosnia_and_herzegovina.m3u8', 'ba.m3u'),
    ('США', 'playlist_usa.m3u8', 'us.m3u'),
    ('Великобритания', 'playlist_uk.m3u8', 'uk.m3u'),
    ('Германия', 'playlist_germany.m3u8', 'de.m3u'),
    ('Франция', 'playlist_france.m3u8', 'fr.m3u'),
    ('Италия', 'playlist_italy.m3u8', 'it.m3u'),
    ('Испания', 'playlist_spain.m3u8', 'es.m3u'),
    ('Турция', 'playlist_turkey.m3u8', 'tr.m3u'),
    ('Польша', 'playlist_poland.m3u8', 'pl.m3u'),
    ('Нидерланды', 'playlist_netherlands.m3u8', 'nl.m3u'),
    ('Швейцария', 'playlist_switzerland.m3u8', 'ch.m3u'),
    ('Австрия', 'playlist_austria.m3u8', 'at.m3u'),
    ('Чехия', 'playlist_czech_republic.m3u8', 'cz.m3u'),
    ('Греция', 'playlist_greece.m3u8', 'gr.m3u'),
    ('Португалия', 'playlist_portugal.m3u8', 'pt.m3u'),
    ('Швеция', 'playlist_sweden.m3u8', 'se.m3u'),
    ('Норвегия', 'playlist_norway.m3u8', 'no.m3u'),
    ('Канада', 'playlist_canada.m3u8', 'ca.m3u'),
    ('Австралия', 'playlist_australia.m3u8', 'au.m3u'),
    ('Бразилия', 'playlist_brazil.m3u8', 'br.m3u'),
    ('Аргентина', 'playlist_argentina.m3u8', 'ar.m3u'),
    ('Япония', 'playlist_japan.m3u8', 'jp.m3u'),
    ('Южная Корея', 'playlist_korea.m3u8', 'kr.m3u'),
    ('Индия', 'playlist_india.m3u8', 'in.m3u'),
    ('Китай', 'playlist_china.m3u8', 'cn.m3u'),
    ('ОАЭ', 'playlist_united_arab_emirates.m3u8', 'ae.m3u'),
]

# Redirectors to Pluto TV, Plex and Samsung TV Plus: these services refuse viewers in Russia.
EXCLUDED_HOSTS = {'jmp2.uk'}
UA = 'Mozilla/5.0 (Linux; Android 10) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36'
# Answers that usually mean "not from your country" rather than "stream is gone".
GEO_CODES = {400, 401, 403, 451}
# Program guide (XMLTV) for the player. Its channel ids are the iptv-org tvg-id values; it is listed
# in iptv-org/epg GUIDES.md. Only some English, kids, documentary and music channels are covered.
EPG_URL = 'https://epg.kanya.io/us/guide.xml.gz'
# CI mode: a stream already in the playlist is dropped after failing this many runs in a row.
MAX_FAILS = 3
# Refuse to replace a playlist that would lose more than this share of its channels.
MAX_SHRINK = 0.30
# Pre-check cap on iptv-org candidates per country (keeps CI fast on huge lists like US/IN).
MAX_IPTV_ORG_CANDIDATES = 160
# Post-check cap on kept channels per country (keeps M3U fast on low-RAM Android TV boxes).
MAX_CHANNELS_PER_COUNTRY = 100
# Stream probing concurrency and timeout.
PROBE_TIMEOUT = 6
FIRST_PASS_WORKERS = 96
RETRY_WORKERS = 48

PRIMARY_CATEGORIES = frozenset({
    'general', 'entertainment', 'movies', 'sports', 'news',
    'kids', 'series', 'documentary', 'music', 'comedy',
})
NICHE_CATEGORIES = frozenset({
    'education', 'lifestyle', 'culture', 'business', 'travel', 'science',
    'animation', 'auto', 'classic', 'cooking', 'family', 'outdoor', 'relax', 'weather',
})
LOW_CATEGORIES = frozenset({'shop', 'religious', 'legislative', 'undefined', ''})


def fetch(url):
    if not url.startswith(('http://', 'https://')):
        url = BASE + url
    req = urllib.request.Request(url, headers={'User-Agent': UA})
    with urllib.request.urlopen(req, timeout=60) as r:
        return r.read().decode('utf-8', 'replace')


def entries(text):
    """(extinf line, option lines, url) for each channel."""
    out, info, opts = [], None, []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith('#EXTINF'):
            info, opts = line, []
        elif line.startswith('#EXTVLCOPT') and info:
            opts.append(line)
        elif line and not line.startswith('#') and info:
            out.append((info, opts, line))
            info, opts = None, []
    return out


def host(url):
    return re.sub(r'^[a-z]+://([^/:?#]+).*', r'\1', url, flags=re.I).lower()


def channel_name(info):
    """Name shown in the player: the text after the first comma outside quoted attributes."""
    m = re.match(r'#EXTINF[^,"]*(?:"[^"]*"[^,"]*)*,(.*)$', info)
    return m.group(1).strip() if m else ''


def normalize_name(name):
    """Canonical channel name for intra-country deduplication (strips quality/geo badges)."""
    s = re.sub(r'\[[^\]]*\]', ' ', name)
    s = re.sub(r'\((?:\d{3,4}p|f?hd|sd|uhd|4k)\)', ' ', s, flags=re.I)
    s = re.sub(r'[ⒼⓎⓈⓍⓇ]', ' ', s)
    cleaned = re.sub(r'\b(?:f?hd|uhd|sd|4k)\b', ' ', s, flags=re.I)
    cleaned = ' '.join(cleaned.split()).casefold()
    return cleaned or ' '.join(s.split()).casefold()


def tag_rank(name):
    """0: clean 24/7 global, 1: [Not 24/7], 2: [Geo-blocked]."""
    low = name.lower()
    if '[geo-blocked]' in low:
        return 2
    if '[not 24/7]' in low:
        return 1
    return 0


def category_rank(info):
    """0: main TV genres, 1: niche genres, 2: shop/religious/legislative/undefined."""
    m = re.search(r'group-title="([^"]*)"', info)
    if not m or not m.group(1).strip():
        return 2
    cats = [c.strip().lower() for c in m.group(1).split(';') if c.strip()]
    if not cats:
        return 2
    if any(c in ('shop', 'religious', 'legislative') for c in cats):
        return 2
    best = 2
    for c in cats:
        if c in PRIMARY_CATEGORIES:
            return 0
        if c in NICHE_CATEGORIES or c not in LOW_CATEGORIES:
            best = min(best, 1)
    return best


def meta_rank(info):
    """0: has both tvg-id and tvg-logo, 1: one of them, 2: neither."""
    has_id = bool(re.search(r'tvg-id="[^"]+"', info))
    has_logo = bool(re.search(r'tvg-logo="[^"]+"', info))
    if has_id and has_logo:
        return 0
    if has_id or has_logo:
        return 1
    return 2


def resolution_rank(name):
    """0: 4K/2160p, 1: 1080p/FHD, 2: 720p/HD, 3: SD or unspecified."""
    m = re.search(r'\((\d{3,4})p\)', name, flags=re.I)
    if m:
        h = int(m.group(1))
        if h >= 2160:
            return 0
        if h >= 1080:
            return 1
        if h >= 720:
            return 2
        return 3
    if re.search(r'\b(?:4k|uhd)\b', name, flags=re.I):
        return 0
    if re.search(r'\bfhd\b', name, flags=re.I):
        return 1
    if re.search(r'\bhd\b', name, flags=re.I):
        return 2
    return 3


def priority_key(tier, info, index):
    """Deterministic popularity key (lower = higher priority).

    Tier 0 (Free-TV/IPTV curated lists) preserves its curated broadcaster order and always
    ranks ahead of Tier 1 (raw iptv-org). Tier 1 is ranked by tags, genre, metadata, resolution.
    """
    if tier == 0:
        return (0, 0, 0, 0, 0, index)
    name = channel_name(info)
    return (1, tag_rank(name), category_rank(info), meta_rank(info), resolution_rank(name), index)


def status(item):
    """'ok', 'geo' (refused, maybe only for this location) or 'dead'."""
    _, opts, url = item
    headers = {'User-Agent': UA}
    for o in opts:
        m = re.match(r'#EXTVLCOPT:http-(user-agent|referrer)=(.*)', o)
        if m:
            headers['User-Agent' if m.group(1) == 'user-agent' else 'Referer'] = m.group(2)
    try:
        req = urllib.request.Request(url, headers=headers)
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as r:
            if r.status != 200:
                return 'dead'
            head = r.read(2048)
            ctype = r.headers.get('Content-Type', '').lower()   # media types are case-insensitive
            if b'#EXTM3U' in head[:64]:
                return 'ok' if b'#EXT-X-' in head or b'#EXTINF' in head else 'dead'
            return 'ok' if head and 'text/html' not in ctype else 'dead'
    except urllib.error.HTTPError as e:
        return 'geo' if e.code in GEO_CODES else 'dead'
    except Exception:   # timeouts, refused connections, broken HTTP, bad URLs
        return 'dead'


def check_all(items):
    """{url: status}; a stream that fails is retried once with fewer parallel requests."""
    urls = list(items)
    if not urls:
        return {}
    with ThreadPoolExecutor(FIRST_PASS_WORKERS) as pool:
        res = dict(zip(urls, pool.map(lambda u: status(items[u]), urls)))
    again = [u for u, s in res.items() if s != 'ok']
    if again:
        with ThreadPoolExecutor(RETRY_WORKERS) as pool:
            res.update(zip(again, pool.map(lambda u: status(items[u]), again)))
    return res


def read_blocklist(path):
    if not path or not os.path.exists(path):
        return set()
    with open(path, encoding='utf-8') as f:
        return {line.strip() for line in f if line.strip() and not line.startswith('#')}


def read_state(path):
    """{url: consecutive failed runs} saved by the previous CI run (missing URL = 0); {} if none."""
    try:
        with open(path, encoding='utf-8') as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as e:
        print('warning: ignoring unreadable %s (%s)' % (path, e), file=sys.stderr)
        return {}
    return {u: n for u, n in data.items() if isinstance(n, int)} if isinstance(data, dict) else {}


def read_playlist(path):
    """(number of channels, set of stream URLs) of the playlist written before; (0, set()) if none."""
    if not os.path.exists(path):
        return 0, set()
    with open(path, encoding='utf-8') as f:
        items = entries(f.read())
    return len(items), {url for _, _, url in items}


def update_fails(results, keep, state, known, max_fails=MAX_FAILS):
    """{url: consecutive failed runs} for exactly the streams that may be published.

    results: {url: status} of this run (every URL still in a source); keep: statuses that count as
    answering; state: counts saved by the previous run; known: URLs of the previous playlist.
    A stream that answers is reset to 0. One that fails is counted up and kept while the count stays
    below max_fails if it was seen before (in state or known); a never seen one is left out. URLs
    missing from results (gone from every source or blocklisted) are pruned.
    The state file stores only the non-zero counts of the result.
    """
    new = {}
    for url, st in results.items():
        if st in keep:
            new[url] = 0
        elif url in state or url in known:
            n = state.get(url, 0) + 1
            if n < max_fails:
                new[url] = n
    return new


def _avail_rank(st, keep):
    if st == 'ok':
        return 0
    if st == 'geo' and 'geo' in keep:
        return 1
    return 2


def select(groups, results, allowed, keep, max_per_country=None):
    """[(group, info, opts, url)] to publish: groups in SOURCES order, popular & live first.

    groups: (group, info, opts, url[, tier]) in source order; allowed: URLs that may be published.
    A URL is listed once per group. When one normalized channel name occurs more than once in a
    group, the best version wins (HTTP 200 > geo > grace, then Free-TV > iptv-org, then metadata
    and resolution). Each group is capped at max_per_country channels.
    """
    if max_per_country is None:
        max_per_country = MAX_CHANNELS_PER_COUNTRY
    best, seen = {}, set()
    for i, item in enumerate(groups):
        group, info, opts, url = item[0], item[1], item[2], item[3]
        tier = item[4] if len(item) > 4 else 0
        if url not in allowed or (group, url) in seen:
            continue
        seen.add((group, url))
        norm = normalize_name(channel_name(info)) or url
        key = (group, norm)
        rank = (_avail_rank(results.get(url), keep), priority_key(tier, info, i))
        if key not in best or rank < best[key][0]:
            best[key] = (rank, (group, info, opts, url))

    by_group = {}
    for rank, rec in best.values():
        by_group.setdefault(rec[0], []).append((rank, rec))

    order = list(dict.fromkeys(s[0] for s in SOURCES))
    order += sorted(set(by_group) - set(order))

    out = []
    for g in order:
        if g not in by_group:
            continue
        picked = sorted(by_group[g], key=lambda x: x[0])
        if max_per_country is not None:
            picked = picked[:max_per_country]
        out.extend(rec for _, rec in picked)
    return out


def too_small(old_count, new_count, max_shrink=MAX_SHRINK):
    """True if the new playlist lost more than max_shrink of the old one's channels."""
    return old_count > 0 and new_count < old_count * (1 - max_shrink)


def write_file(path, text):
    """Replaces path in one step, so an interrupted run never leaves half a file."""
    if os.path.dirname(path):
        os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        f.write(text)
    os.replace(tmp, path)


def _filter_entries(raw_entries, only, blocked, seen_urls):
    out = []
    for info, opts, url in raw_entries:
        src = re.search(r'group-title="([^"]*)"', info)
        if only and not (src and only.search(src.group(1))):
            continue
        if host(url) in EXCLUDED_HOSTS or url in blocked or url in seen_urls:
            continue
        seen_urls.add(url)
        out.append((info, opts, url))
    return out


def collect_candidates(blocked, max_iptv_org=None):
    """Fetches both tiers for every country in SOURCES and returns [(group, info, opts, url, tier)]."""
    if max_iptv_org is None:
        max_iptv_org = MAX_IPTV_ORG_CANDIDATES
    groups = []
    for src in SOURCES:
        group = src[0]
        ftv_path = src[1]
        iptv_path = src[2] if len(src) > 2 else None
        only = src[3] if len(src) > 3 else None
        seen_urls = set()

        if ftv_path:
            ftv_url = ftv_path if ftv_path.startswith(('http://', 'https://')) else FREE_TV_BASE + ftv_path
            for info, opts, url in _filter_entries(entries(fetch(ftv_url)), only, blocked, seen_urls):
                groups.append((group, info, opts, url, 0))

        if iptv_path:
            iptv_url = iptv_path if iptv_path.startswith(('http://', 'https://')) else IPTV_ORG_BASE + iptv_path
            cand = _filter_entries(entries(fetch(iptv_url)), only, blocked, seen_urls)
            ranked = sorted(enumerate(cand), key=lambda x: priority_key(1, x[1][0], x[0]))
            if max_iptv_org is not None:
                ranked = ranked[:max_iptv_org]
            for _, (info, opts, url) in ranked:
                groups.append((group, info, opts, url, 1))
    return groups


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument('out', help='playlist to write')
    ap.add_argument('--strict', action='store_true', help='keep only streams that answer from here')
    ap.add_argument('--blocklist', default='ru-blocklist.txt', help='URLs to skip (default: %(default)s)')
    ap.add_argument('--write-blocklist', metavar='PATH', help='with --strict: save failing URLs here')
    ap.add_argument('--state', metavar='PATH',
                    help='CI mode: failed runs in a row per stream (default: state/fails.json next to OUT)')
    ap.add_argument('--max-shrink', type=float, default=MAX_SHRINK, metavar='SHARE',
                    help='refuse to write a playlist that lost more than this share of channels; '
                         '1 turns the check off (default: %(default)s)')
    args = ap.parse_args(argv)
    state_path = args.state or os.path.join(os.path.dirname(args.out), 'state', 'fails.json')

    blocked = read_blocklist(args.blocklist) if not args.strict else set()
    groups = collect_candidates(blocked)
    items = {g[3]: (None, g[2], g[3]) for g in groups}
    print('checking %d unique streams…' % len(items), flush=True)
    res = check_all(items)
    keep = {'ok'} if args.strict else {'ok', 'geo'}

    old_count, old_urls = read_playlist(args.out)
    if args.strict:
        state = {}
        allowed = {u: 0 for u, s in res.items() if s in keep}
    else:
        state = read_state(state_path)
        allowed = update_fails(res, keep, state, old_urls)

    kept, counts = [], {}
    for group, info, opts, url in select(groups, res, allowed, keep):
        info = re.sub(r'group-title="[^"]*"', 'group-title="%s"' % group, info)
        if 'group-title=' not in info:
            info = info.replace('#EXTINF:-1', '#EXTINF:-1 group-title="%s"' % group, 1)
        kept.append('\n'.join([info] + opts + [url]))
        counts[group] = counts.get(group, 0) + 1

    if too_small(old_count, len(kept), args.max_shrink):
        msg = ('new playlist has %d channels, the old one %d (more than %d%% fewer); '
               'kept the old playlist. Check upstream lists and the network, or rerun with --max-shrink 1 '
               'if the drop is expected.' % (len(kept), old_count, round(args.max_shrink * 100)))
        if os.environ.get('GITHUB_ACTIONS') == 'true':
            print('::error title=Playlist not updated::' + msg.replace('%', '%25'), flush=True)
        sys.exit('error: ' + msg)

    header = '#EXTM3U url-tvg="%s"' % EPG_URL if EPG_URL else '#EXTM3U'
    write_file(args.out, header + '\n' + '\n'.join(kept) + '\n')
    if not args.strict:
        failing_now = {u: n for u, n in allowed.items() if n}
        write_file(state_path, json.dumps(failing_now, indent=0, sort_keys=True, ensure_ascii=False) + '\n')

    if args.strict and args.write_blocklist:
        failed = sorted(u for u, s in res.items() if s != 'ok')
        with open(args.write_blocklist, 'w', encoding='utf-8') as f:
            f.write('# Streams that did not answer from Russia; CI builds skip them.\n')
            f.write('\n'.join(failed) + '\n')
        print('blocklist: %d URLs -> %s' % (len(failed), args.write_blocklist))

    by = {s: sum(1 for v in res.values() if v == s) for s in ('ok', 'geo', 'dead')}
    print('ok %d, geo %d, dead %d of %d unique' % (by['ok'], by['geo'], by['dead'], len(res)))
    if not args.strict:
        failing = {u for u, s in res.items() if s not in keep}
        new = {u for u in failing if u not in state and u not in old_urls}
        grace = failing & set(allowed)
        print('failing but kept for now: %d, dropped after %d failed runs: %d, new failing not added: %d'
              % (len(grace), MAX_FAILS, len(failing - grace - new), len(new)))
    print('channels: %d (before: %d)' % (len(kept), old_count))
    for group in dict.fromkeys(s[0] for s in SOURCES):
        if group in counts:
            print('  %s: %d' % (group, counts.pop(group)))


if __name__ == '__main__':
    main()
