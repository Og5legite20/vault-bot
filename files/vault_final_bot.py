"""
VAULT ADAPTIVE BOT — Markov State Machine + Self-Healing
Architecture:
  - Compresses vault/crash history into discrete states
  - Hunts repeatable high-WR transitions
  - Self-calibrates thresholds from rolling 500-round window
  - Bets on N+1 using signal from completed round N
  - Martingale with cooldown + state-aware position sizing
"""
import os, time, csv, json
from collections import deque, defaultdict
from datetime import datetime

CSV_INPUT      = "/root/deep_telemetry.csv"
CSV_OUTPUT     = os.path.expanduser("~/lab/final_trades.csv")
STATE_LOG      = os.path.expanduser("~/lab/state_memory.json")

STARTING_BANK  = 10_000.0
BET_PCT        = 0.05
MAX_MARTINGALE = 4
MAX_BET_PCT    = 0.15
CASHOUT        = 1.98
POLL_INTERVAL  = 0.5
COOLDOWN_AFTER = 4
COOLDOWN_ROUNDS= 3
MIN_STATE_N    = 15    # min observations before trusting a state
MIN_STATE_WR   = 0.58  # min win rate to bet on a state
CALIB_WINDOW   = 500   # rolling window for threshold calibration

# ── KNOWN HIGH-WR STATES (from backtest) ─────────────────────
# Format: state_key → (WR, N_observed)
# These are seeded from backtest and updated live
SEED_STATES = {
    "V-|T-|Q|D|L": (0.659, 41),
    "V-|T-|Q|S|L": (0.610, 35),
    "V-|T-|Q|D|M": (0.580, 28),
    "V-|T-|M|D|L": (0.620, 22),
    "V-|T-|Q|F|L": (0.590, 20),
}

def read_rounds(path):
    rows = []
    try:
        with open(path,'r') as f:
            for line in f:
                p = line.strip().split(',')
                if len(p) < 8: continue
                try:
                    rows.append({
                        'Round':         int(p[1]),
                        'Crash':         float(p[2]),
                        'Stake':         float(p[5]),
                        'Total_Cashout': float(p[7]),
                        'Players':       int(p[4]),
                    })
                except: continue
    except: pass
    return rows

def encode_state(profits, crashes, asp_val):
    """Compress last N rounds into a discrete state string."""
    if len(profits) < 10 or len(crashes) < 5:
        return None

    v5  = sum(profits[-5:])
    v10 = sum(profits[-10:])
    mc5 = max(crashes[-5:])
    ac3 = sum(crashes[-3:]) / 3
    sl  = v5 - (sum(profits[-8:-3]) if len(profits) >= 8 else 0)

    # Vault level
    if v5 > 0:            v = 'V+'
    elif v5 > -2_000_000: v = 'V~'
    else:                  v = 'V-'

    # Trend (V10)
    t = 'T-' if v10 < 0 else 'T+'

    # Max crash quiet window
    mc = 'Q' if mc5 < 8 else ('M' if mc5 < 20 else 'H')

    # Slope direction
    sl_s = 'D' if sl < -300_000 else ('F' if sl > 300_000 else 'S')

    # Avg crash last 3
    ac = 'L' if ac3 < 2.0 else ('M' if ac3 < 5.0 else 'H')

    return f"{v}|{t}|{mc}|{sl_s}|{ac}", v5, v10, mc5, ac3

def load_state_memory():
    if os.path.exists(STATE_LOG):
        try:
            with open(STATE_LOG,'r') as f:
                return json.load(f)
        except: pass
    return {k: {'wr': v[0], 'n': v[1], 'wins': int(v[0]*v[1]), 'losses': v[1]-int(v[0]*v[1])}
            for k, v in SEED_STATES.items()}

def save_state_memory(mem):
    with open(STATE_LOG,'w') as f:
        json.dump(mem, f, indent=2)

def update_state(mem, state_key, won):
    if state_key not in mem:
        mem[state_key] = {'wr': 0.5, 'n': 0, 'wins': 0, 'losses': 0}
    s = mem[state_key]
    if won:
        s['wins'] += 1
    else:
        s['losses'] += 1
    s['n'] = s['wins'] + s['losses']
    s['wr'] = s['wins'] / s['n'] if s['n'] > 0 else 0.5
    return mem

def should_bet(mem, state_key):
    if state_key not in mem:
        return False, 0.5
    s = mem[state_key]
    if s['n'] < MIN_STATE_N:
        return False, s['wr']
    return s['wr'] >= MIN_STATE_WR, s['wr']

def bet_multiplier(wr):
    """Scale bet size based on state WR confidence."""
    if wr >= 0.70: return 1.0
    if wr >= 0.65: return 0.85
    if wr >= 0.60: return 0.70
    return 0.55

def init_csv(path):
    if not os.path.exists(path):
        with open(path,'w',newline='') as f:
            csv.writer(f).writerow([
                'Time','Signal_Round','Signal_Crash','Bet_Round','Bet_Crash',
                'State','State_WR','State_N',
                'V5','V10','MC5','AC3',
                'Bet','Cashout','Result','PnL','Bankroll','Mart'
            ])

def append_trade(path, row):
    with open(path,'a',newline='') as f:
        csv.writer(f).writerow(row)

def stage_icon(v5):
    if v5 > 0:        return '🟢'
    if v5 > -1000000: return '🟡'
    if v5 > -2000000: return '🟠'
    if v5 > -4000000: return '🔴'
    return '💥'

def main():
    print("=" * 72)
    print("  VAULT FINAL BOT — MARKOV STATE MACHINE + SELF-HEALING")
    print(f"  States: compressed vault/crash history → discrete transitions")
    print(f"  Signal: fires on high-WR states (≥{MIN_STATE_WR:.0%}) with ≥{MIN_STATE_N} samples")
    print(f"  Bet   : placed on N+1 after analyzing completed round N")
    print(f"  Cash  : {CASHOUT}x | Bank: N{STARTING_BANK:,.0f} | Risk: {MAX_BET_PCT*100:.0f}% max")
    print("=" * 72)

    init_csv(CSV_OUTPUT)
    mem    = load_state_memory()

    bank   = STARTING_BANK
    mart   = 0
    base   = bank * BET_PCT
    seen   = set()
    hist   = deque(maxlen=600)
    bets   = 0
    wins   = 0
    total_pnl  = 0.0
    consec = 0
    cool   = 0
    pending = None

    existing = read_rounds(CSV_INPUT)
    for r in existing:
        seen.add(r['Round'])
        hist.append(r)
    print(f"  Seeded {len(existing)} rounds | State memory: {len(mem)} states loaded\n")

    print(f"  {'TIME':8} | {'ROUND':>10} | {'CRASH':>6} | ST | {'STATE':<22} | {'WR':>5} | {'V5':>12} | ACTION")
    print("  " + "─" * 112)

    while True:
        all_r = read_rounds(CSV_INPUT)
        new_r = [r for r in all_r if r['Round'] not in seen]

        for r in sorted(new_r, key=lambda x: x['Round']):
            seen.add(r['Round'])
            hist.append(r)

            ts    = datetime.now().strftime('%H:%M:%S')
            crash = r['Crash']
            rnd   = r['Round']

            rows    = list(hist)
            profits = [x['Stake'] - x['Total_Cashout'] for x in rows]
            crashes = [x['Crash'] for x in rows]
            asp_val = rows[-1]['Stake'] / rows[-1]['Players'] if rows[-1]['Players'] > 0 else 0

            enc = encode_state(profits, crashes, asp_val)
            if enc is None:
                print(f"  {ts:8} | {rnd:>10} | {crash:>5.2f}x | ⬜ | building history...")
                continue

            state_key, v5, v10, mc5, ac3 = enc
            icon = stage_icon(v5)

            # ── STEP 1: RESOLVE PENDING BET ──────────────────
            if pending is not None:
                won    = crash >= CASHOUT
                bet_sz = pending['bet']
                pstate = pending['state_key']

                # Update state memory
                mem = update_state(mem, pstate, won)
                save_state_memory(mem)

                if won:
                    p      = bet_sz * (CASHOUT - 1)
                    bank  += p
                    wins  += 1
                    mart   = 0
                    consec = 0
                    cool   = 0
                    base   = min(bank * BET_PCT, bank * MAX_BET_PCT)
                    tag    = f"✅ WIN  +N{p:,.0f}"
                    result = 'WIN'
                else:
                    p      = -bet_sz
                    bank  += p
                    consec += 1
                    result = 'LOSS'
                    if consec >= COOLDOWN_AFTER:
                        mart   = 0
                        consec = 0
                        cool   = COOLDOWN_ROUNDS
                        base   = min(bank * BET_PCT, bank * MAX_BET_PCT)
                        tag    = f"❌ LOSS -N{abs(p):,.0f} 🔄RESET"
                    else:
                        mart = min(mart + 1, MAX_MARTINGALE)
                        tag  = f"❌ LOSS -N{abs(p):,.0f} M{mart}"

                bets      += 1
                total_pnl += p
                ps    = mem.get(pstate, {})
                ps_wr = ps.get('wr', 0)
                ps_n  = ps.get('n', 0)

                print(f"  {ts:8} | {rnd:>10} | {crash:>5.2f}x | {icon} | {pstate:<22} | {ps_wr:>4.0%} | {pending['v5']:>+11,.0f} | RESOLVE → {tag} | Bank:N{bank:,.0f}")

                append_trade(CSV_OUTPUT, [
                    ts,
                    pending['signal_round'], pending['signal_crash'],
                    rnd, crash,
                    pstate, f"{ps_wr:.3f}", ps_n,
                    f"{pending['v5']:.0f}", f"{pending['v10']:.0f}",
                    f"{pending['mc5']:.2f}", f"{pending['ac3']:.2f}",
                    f"{bet_sz:.2f}", CASHOUT, result,
                    f"{p:.2f}", f"{bank:.2f}", mart
                ])

                pending = None

                if bets % 10 == 0:
                    wr = wins/bets*100
                    active_states = sum(1 for s in mem.values() if s['n'] >= MIN_STATE_N and s['wr'] >= MIN_STATE_WR)
                    print(f"\n  ── [{bets} bets] WR:{wr:.1f}% | Net:N{total_pnl:+,.0f} | Bank:N{bank:,.0f} | Active states:{active_states} ──\n")

                if bank <= 0:
                    print("\n  BANKROLL BUSTED.")
                    save_state_memory(mem)
                    return

            # ── STEP 2: EVALUATE STATE FOR N+1 ───────────────
            can_bet, state_wr = should_bet(mem, state_key)
            state_n = mem.get(state_key, {}).get('n', 0)

            print(f"  {ts:8} | {rnd:>10} | {crash:>5.2f}x | {icon} | {state_key:<22} | {state_wr:>4.0%} | {v5:>+11,.0f} | ", end="")

            if cool > 0:
                cool -= 1
                print(f"⏸ COOL({cool}) Bank:N{bank:,.0f}")
                continue

            if not can_bet:
                reason = f"n={state_n}<{MIN_STATE_N}" if state_n < MIN_STATE_N else f"WR={state_wr:.0%}<{MIN_STATE_WR:.0%}"
                print(f"⏭ SKIP ({reason})")
                continue

            # ── SIGNAL: BET ON N+1 ────────────────────────────
            mult   = bet_multiplier(state_wr)
            bet_sz = min(base * (2**mart) * mult, bank * MAX_BET_PCT, bank)

            print(f"📌 BET N{bet_sz:,.0f} on R:{rnd+1} [WR:{state_wr:.0%} n={state_n}]")

            pending = {
                'signal_round': rnd,
                'signal_crash': crash,
                'bet':          bet_sz,
                'state_key':    state_key,
                'v5':           v5,
                'v10':          v10,
                'mc5':          mc5,
                'ac3':          ac3,
            }

        time.sleep(POLL_INTERVAL)

if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        save_state_memory(mem)
        print("\n\n  Bot stopped. State memory saved.")
