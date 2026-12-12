"""大きなITMプットの監視。日計から約定の主体や売買方向は決められない。"""
import datetime as dt


def other_leg(key, delta, previous, latest):
    # 同じ原資産の別プットに似た規模の増加があれば、乗り換えも疑う。
    # 同じ投資家の取引とまでは特定できない。
    if delta <= 0:
        return None
    matches = []
    for k in latest.keys() & previous.keys():
        expiry, side, strike = k.split("|")
        if side == "PUT" and k != key:
            added = latest[k] - previous[k]
            if abs(added - delta) <= delta * 0.2:
                matches.append((abs(added - delta), f"{expiry[5:]} {strike}P +{added:,}枚"))
    return min(matches)[1] if matches else None


def verdict(change, volume, moved):
    """変化は契約全体の純増減。個々の大口の残存率として扱わない。"""
    if abs(change) > volume:
        return "⚪ 保留｜出来高と不整合。行使・集計日のずれを確認"
    if moved:
        return f"🟡 乗り換え候補｜{moved}"
    if change >= volume * 0.5:
        return "🟠 建玉が大きく増加｜新規の持ち越しと整合"
    if change <= volume * 0.1:
        return "🔎 見せオプ要確認｜大幅な積み増しなし。決済の可能性も"
    return "⚪ 一部純増｜方向保留"


def screen(row, spot, cfg):
    """概算代金は日計出来高×最終値×100。個別の約定代金とは違う。"""
    if spot <= 0 or row["price"] <= 0 or row["volume"] <= 0:
        return False
    return (row["strike"] >= spot * (1 + cfg["min_itm_pct"] / 100)
            and row["price"] * row["volume"] * 100 >= cfg["min_dollars"])


def ingest(state, rows, cfg, now):
    """同日の同契約は1度だけ速報。後の巡回で日計と最終取引時刻を更新。"""
    day = now.date().isoformat()
    watch = state.setdefault("watch", {})
    seen = state.setdefault("seen_puts", {})
    for ident in list(seen):
        if ident[:10] < day:
            del seen[ident]
    alerts = []
    for row in rows:
        ticker, key = row["ticker"], row["key"]
        if row["day"] != day or key[:10] <= day:
            continue
        symbol_key = f"{ticker}:{key}"
        ident = day + ":" + symbol_key
        base = state["tickers"].get(ticker, {}).get(key)
        if base is None:
            continue
        # 早い巡回で観測した累計値からの増加だけを「終盤の増加」と表示する。
        earlier = seen.get(ident)
        old = watch.get(ident)
        if old and row["volume"] >= old["volume"]:
            old["volume"] = row["volume"]
        if old:
            continue
        # 14時前の最後の観測、またはその日最初の有効値を基準にする。
        if not earlier or now.hour < 14:
            seen[ident] = [row["volume"], now.strftime("%H:%M")]
        if now.hour < 14 or row["time"] < cfg["start_et"] or not screen(row, row["spot"], cfg):
            continue
        expiry, _, strike = key.split("|")
        dollars = row["price"] * row["volume"] * 100
        gap = (row["strike"] / row["spot"] - 1) * 100
        if earlier:
            diff = row["volume"] - earlier[0]
            estimated = diff * row["price"] * 100
            if estimated < cfg["min_dollars"] or diff < row["volume"] * 0.30:
                continue
            detail = f"{earlier[1]}以降 +{diff:,}枚・増分概算{estimated/10000:,.0f}万ドル"
        else:
            # 初めて出現した契約は以前の出来高をゼロとは決めない。
            if dollars < cfg["fallback_dollars"] or row["volume"] < max(1, base):
                continue
            estimated = 0
            detail = f"集中未確認・日計概算{dollars/10000:,.0f}万ドル"
        card = (f"**{ticker} {expiry[5:]} {strike}P**｜現物比+{gap:.1f}%\n"
                f"{detail}\n日計{row['volume']:,}枚・基準OI {base:,}枚・最終{row['time']} ET")
        alerts.append((estimated, dollars, ident, row, base, card))

    # 先に増分を確認できたもの、次に概算金額。連続巡回をまたいで上限を守る。
    tracked = [r["ticker"] for r in watch.values() if r["day"] == day]
    selected = []
    for _, _, ident, row, base, card in sorted(alerts, key=lambda x: x[:3], reverse=True):
        if len(tracked) >= cfg["daily_cap"]:
            break
        if tracked.count(row["ticker"]) >= cfg["per_symbol"]:
            continue
        tracked.append(row["ticker"])
        watch[ident] = {**row, "base": base}
        selected.append(card)
    print(f"[watch] qualified={len(alerts)} selected={len(selected)}")
    if selected:
        state["pending"].append(
            f"🟡 **見せオプ確認候補 {len(selected)}件**｜{day} 米国\n"
            "最終値による概算。買い主導・単発規模は未確認。時刻は米東部。\n\n"
            + "\n\n".join(selected))
    return len(selected)


def reconcile(state, ticker, prev, fresh, now):
    """引け後、複数行で建玉更新の形跡が出たら、対象の据え置きも判定する。"""
    watch = state.get("watch", {})
    common = prev.keys() & fresh.keys()
    changed = sum(prev[k] != fresh[k] for k in common)
    for ident, row in list(watch.items()):
        if row["ticker"] != ticker or row["day"] > now.date().isoformat():
            continue
        key = row["key"]
        expiry, _, strike = key.split("|")
        age = (now.date() - dt.date.fromisoformat(row["day"])).days
        if expiry < now.date().isoformat() or age > 5:
            result = "⚪ 更新未確認のまま追跡終了。消滅判定なし"
        elif key not in fresh or changed < 3:
            continue
        else:
            base, end = row["base"], fresh[key]
            change = end - base
            moved = other_leg(key, -change, prev, fresh)
            result = (f"OI {base:,} → {end:,}（{change:+,}枚）\n"
                      + verdict(change, row["volume"], moved))
        title = f"📋 **OI照合｜{row['day']} 米国分**\n銘柄内の更新から推定。特定の大口の残存・上下は不明。"
        line = f"\n\n**{ticker} {expiry[5:]} {strike}P**・観測出来高 {row['volume']:,}枚\n{result}"
        pending = state["pending"]
        if not pending or not pending[-1].startswith(title) or len(pending[-1]) > 1550:
            pending.append(title)
        pending[-1] += line
        del watch[ident]
