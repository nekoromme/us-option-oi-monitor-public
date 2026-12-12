#!/usr/bin/env python3
"""OCCで確認した建玉を前回の有効値と比較し、Discordへ通知する。Python 3.11以上。"""

import watch
import argparse
import datetime as dt
import json
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode
from urllib.request import HTTPRedirectHandler, Request, build_opener
from zoneinfo import ZoneInfo

BASE = Path(__file__).resolve().parent
SNAPSHOT = BASE / "data" / "oi_snapshot.json"
CONFIG = BASE / "config.json"
ET = ZoneInfo("America/New_York")
JST = ZoneInfo("Asia/Tokyo")
FEED = "https://marketdata.theocc.com/series-search"


def symbols(cfg):
    # 元のカテゴリ順を維持し、複数のカテゴリにある銘柄は1回だけ取得する。
    names = [s for group in cfg["categories"].values() for s in group]
    return list(dict.fromkeys(s.strip().upper() for s in names + cfg.get("tickers", [])))


def parse(text, ticker, today, cfg):
    """OCCのタブ区切り表。標準契約のみ。調整済み契約は同じ行使価格でも別物。"""
    if "Open Interest" not in text or "ProductSymbol" not in text:
        raise ValueError("OCC header missing")
    by_date = {}
    for line in text.splitlines():
        fields = line.split()
        if not fields or fields[0] != ticker:
            continue
        # 例 SOXL 2026 12 18 40 500 C P 5000 3000 25000000
        expiry = dt.date(*map(int, fields[1:4]))
        if not 0 <= (expiry - today).days <= cfg["max_days_to_expiry"]:
            continue
        if fields[6:8] != ["C", "P"]:
            continue
        whole, frac, call, put = map(int, fields[4:6] + fields[8:10])
        if min(whole, frac, call, put) < 0 or frac >= 1000:
            raise ValueError("invalid strike or OI")
        # 小数部分の単位は1/1000ドル。40.500 と 40.5 を同じキーにする。
        strike = f"{whole}.{frac:03d}".rstrip("0").rstrip(".")
        book = by_date.setdefault(expiry.isoformat(), {})
        for side, oi in (("CALL", call), ("PUT", put)):
            key = f"{expiry}|{side}|{strike}"
            if key in book and book[key] != oi:
                raise ValueError("conflicting OI")
            book[key] = oi
    result = {}
    for exp in sorted(by_date)[:cfg["max_expirations"]]:
        book = by_date[exp]
        # 満期単位で全行がゼロなら配信の切替中の可能性がある。次の巡回で再確認。
        if not any(book.values()):
            continue
        result.update(book)
    if not result:
        raise ValueError("no usable contracts")
    return result


STOP = threading.Event()


def fetch(ticker, today, cfg):
    # GitHubのUbuntuに標準搭載されたcurlでOCCの一括取得用URLを読む。
    # 子プロセスへはWebhookやトークンを渡さない。
    query = urlencode({"symbolType": "U", "symbol": ticker})
    for attempt in range(2):
        if STOP.is_set():
            return None
        result_timeout = False
        try:
            result = subprocess.run(
                ["curl", "-q", "-sS", "--max-time", "15", "--write-out", "%{http_code}",
                 f"{FEED}?{query}"], env={"PATH": os.environ["PATH"]}, capture_output=True)
            result_timeout = result.returncode == 28
            status = result.stdout[-3:]
            if status in (b"403", b"429"):
                STOP.set()
            if result.returncode or status != b"200":
                print(f"[OCC] {ticker} curl={result.returncode} HTTP={status!r}")
            else:
                return parse(result.stdout[:-3].decode("utf-8-sig"), ticker, today, cfg)
        except (OSError, ValueError, IndexError) as exc:
            print(f"[OCC] {ticker} attempt={attempt+1} {type(exc).__name__}")
        if result_timeout or STOP.is_set():
            break
        if attempt == 0:
            STOP.wait(1)
    return None


def compare(ticker, previous, current, cfg):
    """欠けた行は比較しない。明示的なゼロだけをゼロとして扱う。"""
    limits = {**cfg["default_thresholds"], **cfg["ticker_overrides"].get(ticker, {})}
    surge = cfg["surge_thresholds"]
    changes = []
    for key in previous.keys() & current.keys():
        before, after = previous[key], current[key]
        diff = after - before
        drop = (diff < 0 and before >= limits["min_prev_oi"]
                and -diff >= limits["min_drop_contracts"]
                and -diff * 100 >= before * limits["min_drop_pct"])
        rise = (cfg["alert_on_surge"] and diff >= surge["min_add_contracts"]
                and diff * 100 >= before * surge["min_add_pct"])
        if drop or rise:
            expiry, side, strike = key.split("|")
            changes.append((abs(diff), side, diff > 0, ticker, expiry, strike, before, after))
    changes.sort(reverse=True)
    return changes[:cfg["max_alerts_per_ticker"]]


# 建玉には買い手と売り手がいる。観測できない「どちらが主導か」を
# 勝手に決めず、注目していた大口が単独で動いた場合の読みを両方示す。
GUIDE = {
    ("PUT", False): ("プット減", "🟢 下落への保険を減らしたなら強気寄り", "🔴 プット売りの撤退なら弱気寄り"),
    ("CALL", False): ("コール減", "🟢 コール売りの撤退なら強気寄り", "🔴 上昇狙いの買いを閉じたなら弱気寄り"),
    ("PUT", True): ("プット増", "🟢 売り主導なら強気寄り", "🔴 買い主導なら弱気・保険の可能性"),
    ("CALL", True): ("コール増", "🟢 買い主導なら強気寄り", "🔴 売り主導なら弱気寄り"),
}


def format_alerts(changes, stamp):
    """スマホで契約、変化率、前後の枚数を読みやすいように2行ずつ並べる。"""
    count = len({change[3] for change in changes})
    title = "OI急減" if not any(row[2] for row in changes) else "OI変化"
    header = (f"🔔 **{title}｜{count}銘柄・{len(changes)}件**\n"
              f"{stamp} 巡回・前回取得比\n"
              "⚪ **方向保留**｜色は大口の行動別の仮説\n"
              "■ は変化率の大きさ（50%・70%で1段増）")
    pages = []
    body = header
    for group, (label, bull, bear) in GUIDE.items():
        rows = sorted((r for r in changes if r[1:3] == group), reverse=True)
        if not rows:
            continue
        subtitle = f"\n\n**{label}｜{len(rows)}件**\n{bull}\n{bear}"
        for index, (size, side, growth, ticker, expiry, strike, before, after) in enumerate(rows):
            # 変化率のバーは価格の方向や予想の確度とは独立。ゼロからの増加は別枠。
            if before:
                level = 1 + (size * 100 >= before * 50) + (size * 100 >= before * 70)
                bar = "■" * level + "□" * (3 - level)
                rate = f"{(after-before) / before:+.1%}"
            else:
                bar, rate = "───", "0枚から増加"
            date = expiry[5:].replace("-", "/") if expiry[:4] == stamp[:4] else expiry
            card = (f"\n\n**{ticker}　{date} {strike}{side[0]}**\n"
                    f"{bar} **{rate}**（{after-before:+,}枚）\n"
                    f"OI　{before:,} → {after:,}枚")
            piece = (subtitle if index == 0 else "") + card
            # 絵文字を2単位として数え、長い通知も各ページに凡例を残す。
            if len((body + piece).encode("utf-16-le")) // 2 > 1850:
                pages.append(body)
                body = header + subtitle + card
            else:
                body += piece
    if body != header:
        pages.append(body)
    return pages


# 予定された時刻で判定する。GitHubの起動遅延で巡回範囲を間違えないため。
FAST = {"37 7-10 * * 2-6", "7 8,10,12,14,16,18 * * 2-6",
        "17,27,37,47,57 11-20 * * 2-6"}


def collect(cfg, state, now, getter=fetch, fast=False):
    today = now.astimezone(ET).date()
    stamp = now.astimezone(JST).strftime("%Y-%m-%d %H:%M JST")
    names = symbols(cfg)
    if not names:
        raise ValueError("no tickers configured")
    books = state["tickers"]
    initial = not books
    failed, lines = [], []
    # 重点銘柄を先に取得し、同じ契約のOIが変わっていたらその回に残りも調べる。
    # 期限切れや新しい満期が増えたことだけで「更新済み」とは判定しない。
    priority = set(cfg.get("put_watch", {}).get("tickers", []))
    priority.update(row["ticker"] for row in state.get("watch", {}).values())
    first = [t for t in names if t in priority]
    rest = [t for t in names if t not in priority]
    cache = {}
    with ThreadPoolExecutor(max_workers=2) as pool:
        if fast and first and not initial:
            cache = dict(zip(first, pool.map(lambda t: getter(t, today, cfg), first)))
            changed = any(data and any(k in books.get(t, {}) and books[t][k] != v
                                       for k, v in data.items()) for t, data in cache.items())
            print(f"[poll] priority={len(first)} change={changed}")
            names = first + rest if changed else first
        def read(t):
            return cache[t] if t in cache else getter(t, today, cfg)
        data_by_name = dict(zip(names, pool.map(read, names)))
        # 回線が一時的に止まった銘柄は、ほかの銘柄の取得が終わってから再試行。
        retry = [t for t in names if not data_by_name[t]]
        if retry and getter is fetch and not STOP.is_set() and len(retry) <= 10:
            print(f"[OCC] retry after batch {retry}", flush=True)
            for t, book in zip(retry, pool.map(lambda t: getter(t, today, cfg), retry)):
                data_by_name[t] = book
        for ticker, fresh in data_by_name.items():
            if not fresh:
                failed.append(ticker)
                continue
            prev = books.get(ticker, {})
            kept = {key: value for key, value in prev.items() if key[:10] >= today.isoformat()}
            # 片側が一斉にゼロの場合も、消滅扱いせずその側だけ従来値を残す。
            for group in {key.rsplit("|", 1)[0] for key in fresh}:
                part = [k for k in fresh if k.startswith(group + "|")]
                if not any(fresh[k] for k in part) and any(kept.get(k) for k in part):
                    print(f"[OCC] {ticker} {group} all zero, keeping previous values")
                    for k in part:
                        del fresh[k]
            if not fresh:
                failed.append(ticker)
                continue
            watch.reconcile(state, ticker, kept, fresh, now.astimezone(ET))
            alerts = compare(ticker, kept, fresh, cfg)
            lines.extend(alerts)
            books[ticker] = {**kept, **fresh}
            print(f"[OCC] {ticker} contracts={len(fresh)} alerts={len(alerts)}")
    ok = len(names) - len(failed)
    print(f"[SUMMARY] {stamp} OCC={ok}/{len(names)} alerts={len(lines)} failed={failed}")
    if not ok:
        raise RuntimeError("OCC全銘柄で取得失敗。前回値を保持")
    # 初回だけは全銘柄そろった時点を起点にする。不完全な初期化を成功扱いしない。
    if initial and failed:
        raise RuntimeError("初回データが不足。未保存のまま再試行を待ちます")
    messages = state["pending"]
    if initial:
        messages.append(f"📌 OI監視開始｜OCC {ok}銘柄の初回値を保存済み（{stamp}）")
    elif lines:
        messages.extend(format_alerts(lines, stamp))
    elif cfg["notify_when_empty"] and not failed:
        messages.append(f"OI急変なし（{stamp}）")
    return failed


class NoRedirect(HTTPRedirectHandler):
    # 秘密情報を含むURLと通知内容を他の送信先へ転送しない。
    def redirect_request(self, *args, **kwargs):
        return None


def webhook():
    url = os.getenv("DISCORD_WEBHOOK_URL", "").strip()
    if not re.fullmatch(r"https://(?:(?:canary|ptb)\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/\d+/[\w.-]+", url):
        raise RuntimeError("DISCORD_WEBHOOK_URL が未設定、または形式が不正です")
    return url


def send(message):
    data = json.dumps({"content": message, "allowed_mentions": {"parse": []}}).encode()
    request = Request(webhook() + "?wait=true", data=data, headers={
        "Content-Type": "application/json", "User-Agent": "OptionOIMonitor/1.0"})
    for attempt in range(3):
        try:
            with build_opener(NoRedirect).open(request, timeout=15) as response:
                if response.status in (200, 204):
                    print("[Discord] 配信成功")
                    return
                status = response.status
        except HTTPError as exc:
            status = exc.code
            if status == 429 and attempt < 2:
                try:
                    delay = float(exc.headers.get("Retry-After", "4"))
                except ValueError:
                    delay = 4
                time.sleep(min(45, max(delay, 1)))
                continue
        except Exception:
            # HTTP例外にはWebhookの全文が含まれることがある。例外自体は記録しない。
            status = "通信エラー"
        raise RuntimeError(f"Discord送信失敗（{status}）") from None


def save(state):
    SNAPSHOT.parent.mkdir(exist_ok=True)
    tmp = SNAPSHOT.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, sort_keys=True, indent=1) + "\n",
                   encoding="utf-8")
    tmp.replace(SNAPSHOT)


def deliver(state):
    # スナップショットをpushした後に送る。途中まで成功した分を再送しない。
    while state["pending"]:
        send(state["pending"][0])
        state["pending"].pop(0)
        save(state)


def main():
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group()
    for arg in ("test-notify", "dry-run", "deliver"):
        group.add_argument("--" + arg, action="store_true")
    args = parser.parse_args()
    cfg = json.loads(CONFIG.read_text(encoding="utf-8"))
    if not args.dry_run:
        webhook()
    if args.test_notify:
        send(f"✅ OIモニター 接続テスト成功｜{len(symbols(cfg))}銘柄・OCC")
        return
    state = (json.loads(SNAPSHOT.read_text(encoding="utf-8")) if SNAPSHOT.exists()
             else {"source": "OCC", "tickers": {}, "pending": []})
    if state.get("source") != "OCC":
        raise RuntimeError("異なるデータソースとの比較を停止")
    if args.deliver:
        deliver(state)
        return
    if state["pending"] and not args.dry_run:
        raise RuntimeError("前回の未送信通知を先に処理してください")
    if Path("scan.json").exists():
        report = json.loads(Path("scan.json").read_text())
        now = dt.datetime.now(ET)
        if args.dry_run:
            now = dt.datetime.combine(dt.date.fromisoformat(report["date"]), dt.time(17), ET)
        if str(now.date()) != report["date"]:
            raise RuntimeError("監視日の不一致")
        count = watch.ingest(state, report["rows"], cfg["put_watch"], now)
        print(f"[watch] candidates={count} failed={report['failed']}")
        failed = report["failed"]
    else:
        failed = collect(cfg, state, dt.datetime.now(ET), fast=os.getenv("POLL_CRON") in FAST)
    if not args.dry_run:
        save(state)
    if failed:
        # 有効銘柄は保存・通知しつつ、Actions上で一部失敗を示す。
        sys.exit(2)


if __name__ == "__main__":
    try:
        main()
    except RuntimeError as error:
        sys.exit(str(error))
