"""Refresh the public FRED snapshot without losing a series on a partial outage."""
import concurrent.futures
import csv
import datetime as dt
import io
import json
import math
from pathlib import Path
import re
import subprocess
import sys
import time

IDS = ('DGS10', 'FEDFUNDS', 'UNRATE', 'CPIAUCSL', 'T10Y3M', 'BAMLH0A0HYM2', 'T10YIE', 'DFII10')
HISTORY = {'T10Y3M', 'T10YIE', 'DFII10'}
SOURCE = 'https://fred.stlouisfed.org'
START = '2005-01-01'
MAX_BYTES = 16 * 1024 * 1024


def download(url):
    result = subprocess.run(
        ['curl', '--fail', '--silent', '--show-error', '--location',
         '--proto', '=https', '--proto-redir', '=https', '--connect-timeout', '8', '--max-time', '20',
         '--max-filesize', str(MAX_BYTES), url],
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=23,
    )
    if result.returncode:
        raise OSError(result.stderr.decode('utf-8', errors='replace').strip())
    data = result.stdout
    if len(data) > MAX_BYTES:
        raise ValueError('provider response too large')
    return data.decode('utf-8-sig')


def parse_csv(text, series_id):
    records = csv.reader(io.StringIO(text))
    header = next(records, [])
    if len(header) != 2 or header[0] not in ('DATE', 'observation_date') or header[1] != series_id:
        raise ValueError('unexpected FRED CSV header')
    return records


def parse_alfred(text, series_id):
    records = csv.reader(io.StringIO(text))
    header = next(records, [])
    if (len(header) != 2 or header[0] not in ('DATE', 'observation_date')
            or not re.fullmatch(re.escape(series_id) + r'_\d{8}', header[1])):
        raise ValueError('unexpected ALFRED CSV header')
    return records


def parse_table(text, series_id):
    # The official data table includes older observations in HTML table rows
    # and subsequent observations in its extra-rows container.
    if not re.search(r'<th[^>]*>Series ID</th>\s*<td[^>]*>\s*' + re.escape(series_id) + r'\s*</td>', text):
        raise ValueError('unexpected FRED table series')
    table = re.search(r'<table\b[^>]*id="data-table-observations"[^>]*>(.*?)</table>', text, re.S)
    if not table:
        raise ValueError('missing FRED observations table')
    rows = re.findall(r'<th[^>]*>\s*(\d{4}-\d{2}-\d{2})\s*</th>\s*<td[^>]*>\s*([^<]+)</td>', table[1])
    extra = re.search(r'<div\b[^>]*id="extra-rows"[^>]*>(.*?)</div>', text, re.S)
    if extra:
        rows.extend(re.findall(r'#(\d{4}-\d{2}-\d{2})\|([^#\r\n]+)', extra[1]))
    return rows


def normalize(records, start):
    rows = {}
    for day, value in records:
        day, value = day.strip(), value.strip()
        if value in ('', '.'):
            continue
        if dt.date.fromisoformat(day).isoformat() != day:
            raise ValueError('invalid observation date')
        number = float(value)
        if not math.isfinite(number):
            raise ValueError('non-finite observation')
        if day >= start:
            rows[day] = number
    if len(rows) < 20:
        raise ValueError(f'insufficient observations: {len(rows)}')
    return rows


def fetch_series(series_id, previous=()):
    today = dt.datetime.now(dt.timezone.utc).date()
    today_floor = (today - dt.timedelta(days=800)).isoformat()
    # Re-fetch an overlap for revisions while keeping the old HMM history.
    start = min(today_floor, previous[-1][0]) if previous else START
    graph = f'{SOURCE}/graph/fredgraph.csv?id={series_id}&cosd={start}'
    full_graph = f'{SOURCE}/graph/fredgraph.csv?id={series_id}'
    alfred = f'https://alfred.stlouisfed.org/graph/alfredgraph.csv?id={series_id}'
    table = f'{SOURCE}/data/{series_id}.txt'
    last = None
    for i, (url, parse, method) in enumerate(
        ((graph, parse_csv, 'FRED CSV'), (full_graph, parse_csv, 'FRED full CSV'),
         (alfred, parse_alfred, 'ALFRED CSV'), (table, parse_table, 'FRED data table'))
    ):
        if i == 3:
            time.sleep(1)
        try:
            incoming = normalize(parse(download(url), series_id), start)
            if previous and max(incoming) < previous[-1][0]:
                raise ValueError(f'provider ends at {max(incoming)}, before saved {previous[-1][0]}')
            if series_id in HISTORY and previous:
                merged = {day: value for day, value in previous if day < start}
                merged.update(incoming)
                incoming = merged
            rows = [[day, incoming[day]] for day in sorted(incoming)]
            if series_id in HISTORY:
                latest_by_month = {row[0][:7]: row for row in rows}
                keep = {row[0]: row for row in latest_by_month.values()}
                keep.update({row[0]: row for row in rows[-3:]})
                rows = [keep[day] for day in sorted(keep)]
            else:
                rows = rows[-16:] if series_id == 'CPIAUCSL' else rows[-3:]
            print(f'{series_id}: {method}, latest {rows[-1][0]}', flush=True)
            return rows
        except (OSError, ValueError, csv.Error, subprocess.TimeoutExpired) as exc:
            last = exc
            print(f'{series_id}: {method} failed: {exc}', file=sys.stderr, flush=True)
    raise RuntimeError(f'{series_id}: all Federal Reserve endpoints failed: {last}')


def run(destination):
    snapshot = json.loads(destination.read_text(encoding='utf-8')) if destination.exists() else {}
    prior = snapshot.get('series', {})
    series, failed = {}, []
    with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
        futures = {key: pool.submit(fetch_series, key, prior.get(key, ())) for key in IDS}
        for key, job in futures.items():
            try:
                series[key] = job.result()
            except RuntimeError as exc:
                failed.append(key)
                print(f'::warning::{exc}', file=sys.stderr, flush=True)
                if key in prior:
                    series[key] = prior[key]
    if len(failed) == len(IDS) or len(series) != len(IDS):
        raise SystemExit('No complete usable refresh; leaving the previous snapshot unchanged.')
    if series == prior and failed == snapshot.get('failedSeries', []):
        print('FRED observations unchanged; leaving the snapshot untouched.')
        return
    result = {'schema': 1, 'fetchedAt': dt.datetime.now(dt.timezone.utc).isoformat(),
              'source': SOURCE + '/', 'series': series}
    if failed:
        result['failedSeries'] = failed
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_suffix(destination.suffix + '.tmp')
    temporary.write_text(json.dumps(result, separators=(',', ':'), ensure_ascii=False), encoding='utf-8')
    temporary.replace(destination)
    print(f'Refreshed {len(IDS) - len(failed)} of {len(IDS)} FRED series.')


if __name__ == '__main__':
    run(Path(sys.argv[1] if len(sys.argv) > 1 else 'data/fred-series.json'))
