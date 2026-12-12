"""公開用。生の建玉はメモリ内だけで扱う。"""
import csv
import datetime as dt
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from monitor_oi import ET, JST, CONFIG, fetch, symbols

DATA = Path("data")
STATE = DATA / "timing.json"
LOG = DATA / "polls.csv"


def now():
    return dt.datetime.now(JST).isoformat(timespec="seconds")


def digest(items):
    return hashlib.sha256(json.dumps(items).encode()).hexdigest()


def observe(state, symbol, book, stamp):
    # 満期と売買権の組ごとに比較する。ゼロ埋め・期限切れだけでは変化にしない。
    groups = {}
    for key, value in (book or {}).items():
        group, strike = key.rsplit("|", 1)
        groups.setdefault(group, {})[strike] = value
    old = state["latest"].setdefault(symbol, {})
    comparisons = resets = 0
    changed = []
    for group, values in groups.items():
        if len(values) < 20 or not any(values.values()):
            continue
        shape = digest(sorted(values))
        fingerprint = digest(sorted(values.items()))
        previous = old.get(group)
        if previous and previous[0] == shape:
            comparisons += 1
            if previous[1] != fingerprint:
                changed.append(previous[2])
        else:
            resets += 1
        old[group] = [shape, fingerprint, stamp]
    # 異なる満期で前回成功時刻が違う場合は、区間ごとに分けて残す。
    for before in sorted(set(changed)):
        state["events"].append([symbol, before, stamp, changed.count(before)])
    return comparisons, resets, bool(changed)


def report(state, rows):
    out = ["# OI の変化を確認した時間（日本時間）", "",
           f"最終巡回 {rows[-1][1][:19].replace('T',' ')} ｜ 累計 {len(rows)} 回",
           "", "同じ銘柄で再び変化した場合も記録。時刻は取得時点。日付は検知日。",
           "", "日付 | 巡回 | 変化銘柄 | 最初の検知 | 最後の検知 | 失敗あり",
           "---|---:|---:|---|---|---:"]
    events = sorted(state["events"], key=lambda e: e[2])
    for day in sorted({r[1][:10] for r in rows} | {e[2][:10] for e in events}, reverse=True):
        polls = [r for r in rows if r[1][:10] == day]
        hits = [e for e in events if e[2][:10] == day]
        start = hits[0][2][11:19] if hits else "—"
        end = hits[-1][2][11:19] if hits else "—"
        out.append(f"{day[5:]} | {len(polls)} | {len(set(e[0] for e in hits))} | {start} | {end} | {sum(bool(r[4]) for r in polls)}")
    out += ["", "[巡回ごとの比較件数・失敗銘柄](data/polls.csv) · [測定条件](README.md)",
            "", "## 直前の旧値と初めて確認した新値", "",
            "区間が重なる銘柄は同時更新の可能性あり。取得順や欠測で時刻はずれる。",
            "", "銘柄 | 旧値確認 | 新値確認 | 間隔（分）", "---|---|---|---:"]
    for ticker, before, after, count in reversed(events):
        gap = dt.datetime.fromisoformat(after) - dt.datetime.fromisoformat(before)
        out.append(f"{ticker} | {before[5:19].replace('T',' ')} | {after[5:19].replace('T',' ')} | {gap.total_seconds()/60:.1f}")
    if not events:
        out.append("まだ変化の検知なし | — | — | —")
    return "\n".join(out) + "\n"


def main():
    start = now()
    if not "2026-12-12" <= start[:10] <= "2026-12-19":
        return 0
    DATA.mkdir(exist_ok=True)
    cfg = json.loads(CONFIG.read_text())
    state = json.loads(STATE.read_text()) if STATE.exists() else {"latest": {}, "events": []}
    today = dt.datetime.fromisoformat(start).astimezone(ET).date()

    def read(ticker):
        book = fetch(ticker, today, cfg)
        # スレッド内で取得直後に時刻を記録し、他の銘柄の完了待ちを含めない。
        return ticker, book, now()

    compared, baseline, failed, updates, resets = [], [], [], [], []
    with ThreadPoolExecutor(max_workers=2) as pool:
        for ticker, book, stamp in pool.map(read, symbols(cfg)):
            n, new, changed = observe(state, ticker, book, stamp)
            (compared if n else baseline if new else failed).append(ticker)
            if changed:
                updates.append(ticker)
            if new:
                resets.append(ticker)
    first = not LOG.exists()
    with LOG.open("a", newline="") as f:
        writer = csv.writer(f, lineterminator="\n")
        if first:
            writer.writerow(["start_jst","end_jst","compared_count","baseline_only","failed","changed","new_groups_at"])
        writer.writerow([start, now(), len(compared), *(" ".join(a) for a in (baseline, failed, updates, resets))])
    STATE.write_text(json.dumps(state, indent=1, sort_keys=True) + "\n")
    with LOG.open() as f:
        Path("REPORT.md").write_text(report(state, list(csv.reader(f))[1:]))
    print(f"compared={len(compared)} baseline={len(baseline)} failed={failed} changed={updates}")
    return 2 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
