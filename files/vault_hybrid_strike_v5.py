import os, time, csv
from collections import deque
from datetime import datetime
from inotify_simple import INotify, flags

CSV_INPUT  = "/root/deep_telemetry.csv"
CSV_OUTPUT = os.path.expanduser("~/lab/hybrid_trades.csv")

STARTING_BANK  = 10_000.0
BET_PCT        = 0.05          # 5% = N500 base
MAX_MARTINGALE = 6
MAX_BET        = 50_000
CASHOUT        = 1.98
CALIBRATE_N    = 500
THRESH_MULT    = -48
STATIC_THRESH  = -2_000_000

GREEN  = '\033[92m'; RED    = '\033[91m'
YELLOW = '\033[93m'; CYAN   = '\033[96m'
MAGENTA= '\033[95m'; WHITE  = '\033[97m'
RESET  = '\033[0m';  BOLD   = '\033[1m'

def read_rounds(path):
    rows, last_id = [], -1
    try:
        with open(path,'r') as f:
            for line in f:
                p = line.strip().split(',')
                if len(p) < 8: continue
                try:
                    rnd, crash = int(p[1]), float(p[2])
                    stake, cashout, players = float(p[5]), float(p[7]), int(p[4])
                except: continue
                if rnd <= last_id: continue
                last_id = rnd
                rows.append({'Round':rnd,'Crash':crash,'Stake':stake,
                             'Total_Cashout':cashout,'Players':players})
    except: pass
    return rows

def get_vault(history):
    if len(history) < 6: return None,None,None,None
    rows = list(history)
    profits_prev5 = [r['Stake']-r['Total_Cashout'] for r in rows[-6:-1]]
    vault5  = sum(profits_prev5)
    profits_prev10 = [r['Stake']-r['Total_Cashout'] for r in rows[-11:-1]]
    vault10 = sum(profits_prev10) if len(profits_prev10)>=10 else vault5
    profits_3ago = [r['Stake']-r['Total_Cashout'] for r in rows[-4:-1]]
    vault5_3ago = sum(profits_3ago) if len(profits_3ago)>=3 else 0
    slope = vault5 - vault5_3ago
    last = rows[-1]
    asp = last['Stake']/last['Players'] if last['Players']>0 else 0
    if len(rows) >= CALIBRATE_N:
        ap = [r['Stake']-r['Total_Cashout'] for r in rows[-CALIBRATE_N-1:-1]]
        threshold = max(sum(ap)/len(ap)*THRESH_MULT, -500_000)
    else: threshold = STATIC_THRESH
    return vault5,vault10,slope,asp,threshold

def signal_stage(v5,th):
    if v5 is None: return 'UNKNOWN','⬜'
    if v5 > 0: return 'CALM','🟢'
    if v5 > th*0.3: return 'WATCH','🟡'
    if v5 > th*0.7: return 'ALERT','🟠'
    if v5 > th: return 'SIGNAL','🔴'
    if v5 > th*1.5: return 'DANGER','🔴'
    return 'CRITICAL','💥'

def main():
    os.system('clear')
    print(f"{CYAN}{'='*85}{RESET}")
    print(f"{BOLD}  HYBRID STRIKE BOT V5 — Fixed 5% Base Stake (N500){RESET}")
    print(f"  Cash:{CASHOUT}x | Bank:N{STARTING_BANK:,.0f} | Base Bet:N{STARTING_BANK*BET_PCT:,.0f} | Mart Cap:{MAX_MARTINGALE}")
    print(f"{CYAN}{'='*85}{RESET}")

    bank=STARTING_BANK; mart=0
    base = bank * BET_PCT   # fixed at N500
    seen=set(); hist=deque(maxlen=600)
    bets=wins=0; pnl_total=0.0; pending=None

    while not os.path.exists(CSV_INPUT):
        time.sleep(3)

    for r in read_rounds(CSV_INPUT):
        seen.add(r['Round']); hist.append(r)
    print(f"  Seeded {len(seen)} rounds. Bot ACTIVE.\n")

    print(f"  {'TIME':8} │ {'ROUND':>8} │ {'CRASH':>6} │ {'VAULT5':>12} │ "
          f"{'STAGE':<9} │ L1 L2 L3 L4 │ {'ACTION':>40}")
    print("  " + "─"*110)

    inotify = INotify()
    inotify.add_watch(CSV_INPUT, flags.MODIFY)

    while True:
        for _ in inotify.read(): pass
        all_r = read_rounds(CSV_INPUT)
        new = sorted([r for r in all_r if r['Round'] not in seen], key=lambda x:x['Round'])
        for r in new:
            seen.add(r['Round']); hist.append(r)
            ts=datetime.now().strftime('%H:%M:%S'); crash=r['Crash']; rnd=r['Round']

            # RESOLVE
            if pending:
                res = 'WIN' if crash >= CASHOUT else 'LOSS'
                sz = pending['bet_size']
                if res == 'WIN':
                    pnl=sz*(CASHOUT-1); bank+=pnl; wins+=1; mart=0
                    base = bank * BET_PCT   # recalc base from new bankroll
                    tag = f"{GREEN}✅ WIN +N{pnl:,.0f}{RESET}"
                else:
                    pnl=-sz; bank+=pnl
                    mart=mart+1 if mart<MAX_MARTINGALE else 0
                    if mart==0: base = bank * BET_PCT
                    tag = f"{RED}❌ LOSS -N{abs(pnl):,.0f}{RESET}"
                bets+=1; pnl_total+=pnl

                v5_str = f"{pending['vault5']:+,.0f}" if pending['vault5'] is not None else "N/A"
                print(f"  {pending['ts']:8} │ {rnd:>8} │ {crash:>5.2f}x │ {v5_str:>12} │ "
                      f"{pending['stage_icon']}{pending['stage']:<8} │ "
                      f"{'✅' if pending['l1'] else '❌'}  {'✅' if pending['l2'] else '❌'}  "
                      f"{'✅' if pending['l3'] else '❌'}  {'✅' if pending['l4'] else '❌'} │ "
                      f"{RED}🛑 {tag}{RESET}  Bank:{CYAN}N{bank:,.0f}{RESET} M:{mart}")

                pending=None
                if bank<=0: print(f"\n{RED}  BUSTED.{RESET}"); return
                continue

            # ANALYSE
            v5,v10,slope,asp,th = get_vault(hist)
            stage,icon = (signal_stage(v5,th) if v5 is not None else ('UNKNOWN','⬜'))
            v5_str = f"{v5:+,.0f}" if v5 is not None else "    N/A     "
            l1 = v5 < th if v5 is not None else False
            l2 = l1 and slope < -300_000
            l3 = l2 and v10 < 0
            l4 = l3 and asp > 400

            l1c = f"{GREEN}✅{RESET}" if l1 else f"{RED}❌{RESET}"
            l2c = f"{GREEN}✅{RESET}" if l2 else f"{RED}❌{RESET}"
            l3c = f"{GREEN}✅{RESET}" if l3 else f"{RED}❌{RESET}"
            l4c = f"{GREEN}✅{RESET}" if l4 else f"{RED}❌{RESET}"

            if not l1:
                action = f"{YELLOW}⏭  SKIP – vault safe{RESET}"
            else:
                # Martingale bet = base * 2^mart, capped at MAX_BET
                bet_sz = min(base * (2**mart), bank, MAX_BET)
                lvl = "L4" if l4 else "L3" if l3 else "L2" if l2 else "L1"
                action = f"{MAGENTA}🚨 AUTHORIZE {lvl} → BET N{bet_sz:,.0f} on NEXT round{RESET}"
                pending = {'bet_size':bet_sz,'signal_round':rnd,
                           'vault5':v5,'stage':stage,'stage_icon':icon,'ts':ts,
                           'l1':l1,'l2':l2,'l3':l3,'l4':l4}

            print(f"  {ts:8} │ {rnd:>8} │ {crash:>5.2f}x │ {v5_str:>12} │ "
                  f"{icon}{stage:<8} │ {l1c}  {l2c}  {l3c}  {l4c} │ {action}")

if __name__=="__main__":
    try: main()
    except KeyboardInterrupt: print(f"\n{GREEN}  Bot stopped.{RESET}")
