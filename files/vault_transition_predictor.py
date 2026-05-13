#!/usr/bin/env python3
import os
import csv
import time
from collections import deque
from datetime import datetime

CSV_INPUT = "/root/deep_telemetry.csv"
CSV_LOG   = "/root/vault_transition_log.csv"

TARGET_CASHOUT = 1.98

START_BANK     = 10_000.0
BASE_RISK      = 0.03
MAX_RISK       = 0.10

MAX_MARTI      = 2
COOLDOWN_LOSS  = 2
COOLDOWN_ROUND = 2

POLL = 0.50
BOOTSTRAP_KEEP = 600
HIST_MAXLEN = 1000
MIN_ROWS = 25

def parse_row(line):
    p = line.strip().split(",")

    if len(p) < 8:
        return None

    try:
        return {
            "ts":      int(p[0]),
            "round":   int(p[1]),
            "crash":   float(p[2]),
            "players": int(p[4]),
            "stake":   float(p[5]),
            "cashout": float(p[7]),
        }
    except:
        return None

def load_all_rows(path):
    rows = []

    try:
        with open(path, "r", errors="ignore") as f:
            for line in f:
                r = parse_row(line)
                if r:
                    rows.append(r)
    except:
        pass

    return rows

def seed_history(path):

    hist = deque(maxlen=HIST_MAXLEN)

    rows = load_all_rows(path)

    rows = sorted(rows, key=lambda x: x["round"])

    for r in rows[-BOOTSTRAP_KEEP:]:
        hist.append(r)

    last_round = rows[-1]["round"] if rows else 0

    return hist, last_round

def follow_csv(path, start_pos):

    fh = None
    inode = None
    pos = start_pos

    while True:

        try:

            if fh is None:

                while not os.path.exists(path):
                    time.sleep(POLL)

                fh = open(path, "r", errors="ignore")

                inode = os.fstat(fh.fileno()).st_ino

                try:
                    fh.seek(pos)
                except:
                    fh.seek(0)
                    pos = 0

            line = fh.readline()

            if line:

                pos = fh.tell()

                row = parse_row(line)

                if row:
                    yield row

                continue

            try:

                st = os.stat(path)

                if st.st_ino != inode or st.st_size < pos:

                    fh.close()

                    fh = None
                    inode = None
                    pos = 0

                    continue

            except:
                pass

            time.sleep(POLL)

        except KeyboardInterrupt:
            raise

        except:

            try:
                if fh:
                    fh.close()
            except:
                pass

            fh = None
            inode = None

            time.sleep(POLL)

def compute_state(history):

    if len(history) < MIN_ROWS:
        return None

    rows = list(history)

    cp = [x["stake"] - x["cashout"] for x in rows]
    cr = [x["crash"] for x in rows]

    v5  = sum(cp[-5:])
    v10 = sum(cp[-10:])
    v20 = sum(cp[-20:])

    prev_v5 = sum(cp[-6:-1])

    slope = v5 - sum(cp[-8:-3])

    mc5 = max(cr[-5:])
    ac5 = sum(cr[-5:]) / 5.0

    consec_neg = 0

    for i in range(len(cp)-1, -1, -1):

        vv = sum(cp[max(0, i-4):i+1])

        if vv < 0:
            consec_neg += 1
        else:
            break

    flip_neg = (prev_v5 >= 0 and v5 < 0)

    return {

        "v5": v5,
        "v10": v10,
        "v20": v20,
        "prev_v5": prev_v5,
        "slope": slope,
        "mc5": mc5,
        "ac5": ac5,
        "flip_neg": flip_neg,
        "consec_neg": consec_neg,
        "recent": cr[-5:],

    }

def score_signal(s):

    score = 0

    if s["flip_neg"]:
        score += 4

    if s["consec_neg"] == 1:
        score += 4

    elif s["consec_neg"] == 2:
        score += 1

    elif s["consec_neg"] >= 3:
        score -= 3

    if s["v20"] < 0:
        score += 3

    if -4_000_000 < s["v5"] < -500_000:
        score += 3

    elif s["v5"] < -8_000_000:
        score -= 2

    if s["mc5"] < 8:
        score += 4

    elif s["mc5"] > 20:
        score -= 4

    if s["slope"] > -300_000:
        score += 2

    elif s["slope"] < -2_000_000:
        score -= 3

    if s["ac5"] < 4:
        score += 2

    return score

def classify(score):

    if score >= 15:
        return "🔥 STRIKE"

    if score >= 11:
        return "🟠 PRIME"

    if score >= 8:
        return "🟡 WATCH"

    return "⚫ SKIP"

def init_log():

    if os.path.exists(CSV_LOG):
        return

    with open(CSV_LOG, "w", newline="") as f:

        csv.writer(f).writerow([
            "Time",
            "SignalRound",
            "SignalCrash",
            "BetRound",
            "BetCrash",
            "Prediction",
            "Result",
            "Score",
            "PnL",
            "Bank",
            "V5",
            "V10",
            "V20",
            "Slope",
            "MC5",
            "ConsecNeg"
        ])

def print_banner():

    print("=" * 90)
    print("VAULT TRANSITION PREDICTOR — LIVE N+1 ENGINE")
    print("=" * 90)
    print(f"CSV INPUT : {CSV_INPUT}")
    print(f"CSV LOG   : {CSV_LOG}")
    print(f"TARGET    : {TARGET_CASHOUT}x")
    print("=" * 90)
    print()

def main():

    print_banner()

    init_log()

    hist, last_round = seed_history(CSV_INPUT)

    bank = START_BANK

    mart = 0

    wins = 0
    losses = 0
    bets = 0

    cooldown = 0
    consec_loss = 0

    pending = None

    print(f"SEEDED HISTORY : {len(hist)}")
    print(f"LIVE START     : ROUND {last_round}")
    print()

    start_pos = os.path.getsize(CSV_INPUT) if os.path.exists(CSV_INPUT) else 0

    for r in follow_csv(CSV_INPUT, start_pos):

        rnd   = r["round"]
        crash = r["crash"]

        if rnd <= last_round:
            continue

        last_round = rnd

        hist.append(r)

        ts = datetime.now().strftime("%H:%M:%S")

        # ====================================================
        # RESOLVE PENDING N+1
        # ====================================================

        if pending is not None:

            won = crash >= TARGET_CASHOUT

            if won:

                pnl = pending["bet"] * (TARGET_CASHOUT - 1)

                bank += pnl

                wins += 1

                mart = 0
                consec_loss = 0

                result = "WIN ✅"

            else:

                pnl = -pending["bet"]

                bank += pnl

                losses += 1

                consec_loss += 1

                mart = min(mart + 1, MAX_MARTI)

                result = "LOSS ❌"

                if consec_loss >= COOLDOWN_LOSS:

                    cooldown = COOLDOWN_ROUND

                    mart = 0
                    consec_loss = 0

            bets += 1

            wr = (wins / bets * 100) if bets else 0.0

            print(
                f"[RESULT] "
                f"N:{rnd:<10} "
                f"C:{crash:<6.2f}x "
                f"{result:<10} "
                f"PNL:{pnl:+.0f} "
                f"BANK:{bank:,.0f} "
                f"WR:{wr:.1f}%"
            )

            with open(CSV_LOG, "a", newline="") as f:

                csv.writer(f).writerow([

                    ts,
                    pending["signal_round"],
                    pending["signal_crash"],
                    rnd,
                    crash,
                    f">{TARGET_CASHOUT}x",
                    result,
                    pending["score"],
                    pnl,
                    bank,
                    pending["v5"],
                    pending["v10"],
                    pending["v20"],
                    pending["slope"],
                    pending["mc5"],
                    pending["consec_neg"]

                ])

            pending = None

        # ====================================================
        # ANALYZE CURRENT ROUND N
        # ====================================================

        s = compute_state(hist)

        if s is None:

            print(f"[BUILDING] R:{rnd}")

            continue

        score = score_signal(s)

        state = classify(score)

        print(
            f"[SCAN] "
            f"R:{rnd:<10} "
            f"C:{crash:<6.2f}x "
            f"{state:<12} "
            f"S:{score:<2} "
            f"V5:{s['v5']:+,.0f} "
            f"V20:{s['v20']:+,.0f} "
            f"MC5:{s['mc5']:.2f} "
            f"NEG:{s['consec_neg']}"
        )

        if cooldown > 0:

            print(f"[COOLDOWN] {cooldown} rounds remaining")

            cooldown -= 1

            continue

        # ====================================================
        # STRIKE N+1
        # ====================================================

        if score >= 15:

            risk = min(
                BASE_RISK * (2 ** mart),
                MAX_RISK
            )

            bet = min(
                bank * risk,
                bank
            )

            next_round = rnd + 1

            print(
                f"[STRIKE] "
                f"PREDICTING N+1 -> ROUND:{next_round} "
                f"TARGET:>{TARGET_CASHOUT}x "
                f"BET:{bet:,.0f} "
                f"SCORE:{score}"
            )

            pending = {

                "signal_round": rnd,
                "signal_crash": crash,

                "bet": bet,

                "score": score,

                "v5": s["v5"],
                "v10": s["v10"],
                "v20": s["v20"],
                "slope": s["slope"],
                "mc5": s["mc5"],
                "consec_neg": s["consec_neg"]

            }

        time.sleep(POLL)

if __name__ == "__main__":

    try:

        main()

    except KeyboardInterrupt:

        print("\nSTOPPED")
