"""無料の遅延相場から終盤に取引されたITMプットを抽出。Webhookは扱わない。"""
import datetime as dt
import json
import math
import os
from pathlib import Path
from zoneinfo import ZoneInfo

import yfinance as yf

ET = ZoneInfo("America/New_York")


def fetch(symbol, now, cfg, books):
    asset = yf.Ticker(symbol)
    bars = asset.history(period="5d", interval="5m", auto_adjust=False)
    # 休場日、日付の古いキャッシュ、短縮取引日の引け後の古い足を混ぜない。
    bars = bars[bars.index.date == now.date()]
    if bars.empty:
        raise ValueError("no bars")
    dates = sorted({key[:10] for key in books if key[:10] > str(now.date())})
    rows = []
    n = 0
    for exp in dates[:4]:
        data = asset.option_chain(exp).puts
        if data is None or data.empty:
            continue
        n += 1
        for opt in data.itertuples():
            if opt.contractSize != "REGULAR" or not opt.contractSymbol.startswith(
                    symbol + exp[2:].replace("-", "") + "P"):
                continue
            if not all(math.isfinite(v) and v > 0 for v in (opt.strike, opt.volume, opt.lastPrice)):
                continue
            stamp = opt.lastTradeDate.astimezone(ET)
            if stamp.date() != now.date() or not 9 * 60 + 30 <= stamp.hour * 60 + stamp.minute < 960:
                continue
            # 使うのは最終取引を含む現物5分足の終値。約定時の正確な現物とは限らない。
            bar = stamp.replace(minute=stamp.minute // 5 * 5, second=0, microsecond=0)
            if bar not in bars.index:
                continue
            spot = float(bars.loc[bar, "Close"])
            if not math.isfinite(spot) or opt.strike <= spot:
                continue
            strike = f"{opt.strike:.3f}".rstrip("0").rstrip(".")
            key = f"{exp}|PUT|{strike}"
            if key in books:
                rows.append(dict(ticker=symbol, day=str(now.date()), key=key,
                                 spot=spot, strike=float(opt.strike), volume=int(opt.volume),
                                 price=float(opt.lastPrice), time=stamp.strftime("%H:%M")))
    if not n:
        raise ValueError("no expiry")
    print(f"[watch] {symbol} dates={n}/{len(dates)} traded ITM puts={len(rows)}", flush=True)
    return rows


def main():
    cfg = json.loads(Path("config.json").read_text())["put_watch"]
    books = json.loads(Path("data/oi_snapshot.json").read_text())["tickers"]
    now = dt.datetime.now(ET)
    test = os.getenv("GITHUB_EVENT_NAME") == "push"
    if test:
        # 週末も本番の読み取り処理を検証する。保存・送信はしない。
        now = now.replace(hour=17)
        while now.weekday() > 4:
            now -= dt.timedelta(days=1)
    rows, failed = [], []
    for symbol in cfg["tickers"]:
        try:
            rows.extend(fetch(symbol, now, cfg, books[symbol]))
        except Exception as exc:
            print(f"[watch] {symbol} unavailable {type(exc).__name__}", flush=True)
            failed.append(symbol)
    print(f"[watch] {now.date()} rows={len(rows)} failed={failed}")
    Path("scan.json").write_text(json.dumps(dict(rows=rows, failed=failed, date=str(now.date()))))


if __name__ == "__main__":
    main()
