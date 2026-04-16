from flask import Flask, render_template, request, jsonify, session
from flask_cors import CORS
import os, json, uuid, hashlib, threading, time
from datetime import datetime, date, timedelta

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "stakedx-secret-2025-xK9mP3rZ")
CORS(app, supports_credentials=True)

DATABASE_URL = os.environ.get("DATABASE_URL", "")

def get_db():
    if DATABASE_URL:
        import psycopg2
        import psycopg2.extras
        conn = psycopg2.connect(DATABASE_URL)
        conn.autocommit = False
        return conn, "pg"
    else:
        import sqlite3
        conn = sqlite3.connect("stakedx.db")
        conn.row_factory = sqlite3.Row
        return conn, "sqlite"

def db_execute(conn, db_type, sql, params=()):
    if db_type == "pg":
        import psycopg2.extras
        sql = sql.replace("?", "%s")
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
    else:
        cur = conn.cursor()
    cur.execute(sql, params)
    return cur

def rows_to_list(rows, db_type):
    return [dict(r) for r in rows] if rows else []

def row_to_dict(row, db_type):
    if row is None:
        return None
    return dict(row)

def init_db():
    conn, db_type = get_db()
    try:
        stmts = [
            """CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY, email TEXT UNIQUE NOT NULL, name TEXT, password TEXT,
                balance REAL DEFAULT 0, invested REAL DEFAULT 0, profit REAL DEFAULT 0,
                ref_code TEXT, joined TEXT, status TEXT DEFAULT 'active',
                auth_provider TEXT DEFAULT 'google')""",
            """CREATE TABLE IF NOT EXISTS transactions (
                id TEXT PRIMARY KEY, user_email TEXT, type TEXT, amount REAL,
                network TEXT, ref TEXT, address TEXT, status TEXT DEFAULT 'pending', date TEXT)""",
            """CREATE TABLE IF NOT EXISTS stakes (
                id TEXT PRIMARY KEY, user_email TEXT, plan_id INTEGER, plan TEXT, emoji TEXT,
                amount REAL, daily REAL, period INTEGER, daily_earn REAL, earned REAL DEFAULT 0,
                start TEXT, start_date TEXT, days_left INTEGER, last_credited TEXT,
                status TEXT DEFAULT 'active')""",
            """CREATE TABLE IF NOT EXISTS profit_log (
                id TEXT PRIMARY KEY, user_email TEXT, stake_id TEXT, amount REAL, date TEXT)"""
        ]
        for s in stmts:
            db_execute(conn, db_type, s, ())
        conn.commit()
    finally:
        conn.close()

init_db()

PLANS = [
    {"id":1,"label":"Starter","emoji":"🥉","daily":1.2,"period":30,"min":100,"max":499,"color":"#cd7f32","bg":"linear-gradient(135deg,#3d2414,#7c4012,#cd7f32)","desc":"Starter plan — perfect for first-time investors"},
    {"id":2,"label":"Silver","emoji":"🥈","daily":1.5,"period":25,"min":200,"max":999,"color":"#9ca3af","hot":True,"bg":"linear-gradient(135deg,#1f2937,#374151,#6b7280)","desc":"Entry-level plan for new investors"},
    {"id":3,"label":"Gold","emoji":"🏆","daily":2.0,"period":20,"min":500,"max":4999,"color":"#f59e0b","bg":"linear-gradient(135deg,#1c1400,#78350f,#d97706)","desc":"Balanced returns for growing investors"},
    {"id":4,"label":"Elite","emoji":"💎","daily":2.5,"period":15,"min":1000,"max":100000,"color":"#8b5cf6","bg":"linear-gradient(135deg,#1e0a3c,#4c1d95,#7c3aed)","desc":"Maximum returns for elite investors"},
]

WALLETS = {
    "TRC20": os.environ.get("WALLET_TRC20","TQn9Y2khEsLJW1ChVWFMSMeRDow5KcbLSE"),
    "ERC20": os.environ.get("WALLET_ERC20","0x742d35Cc6634C0532925a3b844Bc454e4438f44e"),
}

ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL","admin@stakedx.com")
ADMIN_PASS  = os.environ.get("ADMIN_PASS","admin123")

def hash_pass(p):
    return hashlib.sha256(p.encode()).hexdigest()

# ─────────────────────────────────────────────
#  CORE FIX 1: rowid → proper column names
#  CORE FIX 2: live balance calculation added
# ─────────────────────────────────────────────
def _calc_live_balance(email, conn, db_type):
    """
    Calculate how much profit has accrued today for active stakes
    that have NOT yet been credited (last_credited != today).
    This gives the "live" unrealised income so the balance shown
    is always up-to-date even before the daily cron runs.
    """
    today = date.today().isoformat()
    cur = db_execute(conn, db_type,
        "SELECT daily_earn, last_credited FROM stakes WHERE user_email=? AND status='active'",
        (email,))
    stakes = rows_to_list(cur.fetchall(), db_type)
    live = 0.0
    for s in stakes:
        if s.get("last_credited") != today:
            live += float(s.get("daily_earn") or 0)
    return round(live, 6)

def _safe_user(email):
    conn, db_type = get_db()
    try:
        cur = db_execute(conn, db_type, "SELECT * FROM users WHERE email=?", (email,))
        u = cur.fetchone()
        if not u: return {}
        # FIX: rowid → start / date
        cur2 = db_execute(conn, db_type,
            "SELECT * FROM stakes WHERE user_email=? ORDER BY start_date DESC", (email,))
        stakes = cur2.fetchall()
        cur3 = db_execute(conn, db_type,
            "SELECT * FROM transactions WHERE user_email=? ORDER BY date DESC LIMIT 50", (email,))
        txs = cur3.fetchall()
        d = row_to_dict(u, db_type)
        d.pop("password", None)
        d["stakes"] = rows_to_list(stakes, db_type)
        d["txs"]    = rows_to_list(txs, db_type)

        # FIX: add today's live income to balance so it never disappears on refresh
        live_income = _calc_live_balance(email, conn, db_type)
        d["live_today_income"] = live_income
        # Show real-time balance = db_balance + today's uncredited profit
        d["display_balance"] = round(float(d.get("balance", 0)) + live_income, 6)
        return d
    finally:
        conn.close()

# ─────────────────────────────────────────────
#  CORE FIX 3: proper daily profit processing
#  - credits profit to balance every day
#  - on last day: returns principal + final profit
#  - marks stake 'completed' correctly
#  - uses start_date to recalculate if cron missed days
# ─────────────────────────────────────────────
def process_daily_profits():
    conn, db_type = get_db()
    try:
        today = date.today().isoformat()
        cur = db_execute(conn, db_type, "SELECT * FROM stakes WHERE status='active'", ())
        stakes = rows_to_list(cur.fetchall(), db_type)

        for s in stakes:
            if s.get("last_credited") == today:
                continue  # already done today

            email      = s["user_email"]
            daily_earn = float(s.get("daily_earn") or 0)
            days_left  = int(s.get("days_left") or 0)
            earned     = float(s.get("earned") or 0)
            principal  = float(s.get("amount") or 0)
            last_cr    = s.get("last_credited") or s.get("start_date") or today

            # ── How many days have passed since last credit? ──
            try:
                last_dt = datetime.strptime(last_cr, "%Y-%m-%d").date()
                today_dt = datetime.strptime(today, "%Y-%m-%d").date()
                missed_days = (today_dt - last_dt).days
            except Exception:
                missed_days = 1

            if missed_days <= 0:
                continue

            # Cap missed days so we don't overpay beyond the plan period
            missed_days = min(missed_days, days_left)

            total_credit = round(daily_earn * missed_days, 6)
            new_earned   = round(earned + total_credit, 6)
            new_days_left = days_left - missed_days

            if new_days_left <= 0:
                # ── STAKE COMPLETE: return principal + final earnings ──
                db_execute(conn, db_type,
                    "UPDATE stakes SET earned=?,days_left=0,last_credited=?,status='completed' WHERE id=?",
                    (new_earned, today, s["id"]))
                # Credit: outstanding profit + original principal back to balance
                db_execute(conn, db_type,
                    "UPDATE users SET balance=balance+?, profit=profit+?, invested=CASE WHEN invested>=? THEN invested-? ELSE 0 END WHERE email=?",
                    (total_credit + principal, total_credit, principal, principal, email))
                # Single transaction record for the completed stake
                tx_id = "TX" + str(uuid.uuid4())[:8].upper()
                dt_str = datetime.now().strftime("%b %d, %Y · %I:%M %p")
                db_execute(conn, db_type,
                    "INSERT INTO transactions (id,user_email,type,amount,network,status,date) VALUES (?,?,?,?,?,?,?)",
                    (tx_id, email, "earnings", round(new_earned + principal, 6), "—", "completed", dt_str))
            else:
                # ── ONGOING: just credit today's (+ missed) profit ──
                db_execute(conn, db_type,
                    "UPDATE stakes SET earned=?,days_left=?,last_credited=? WHERE id=?",
                    (new_earned, new_days_left, today, s["id"]))
                db_execute(conn, db_type,
                    "UPDATE users SET balance=balance+?,profit=profit+? WHERE email=?",
                    (total_credit, total_credit, email))

            # Log each day individually for the profit_log table
            for i in range(missed_days):
                log_date = (datetime.strptime(today, "%Y-%m-%d") - timedelta(days=missed_days - 1 - i)).strftime("%Y-%m-%d")
                log_id = str(uuid.uuid4())
                db_execute(conn, db_type,
                    "INSERT INTO profit_log (id,user_email,stake_id,amount,date) VALUES (?,?,?,?,?)",
                    (log_id, email, s["id"], daily_earn, log_date))

        conn.commit()
        print(f"[CRON] Daily profits processed at {datetime.now()}")
    except Exception as e:
        print(f"[CRON] Error: {e}")
        try: conn.rollback()
        except: pass
    finally:
        conn.close()

# ─────────────────────────────────────────────
#  CORE FIX 4: cron runs every hour (not once a day)
#  so even if server restarts, profits are never lost
# ─────────────────────────────────────────────
def start_cron():
    def _run():
        # Run immediately on startup to catch any missed days
        try:
            process_daily_profits()
        except Exception as e:
            print(f"[CRON] Startup run failed: {e}")
        while True:
            time.sleep(3600)  # check every hour
            try:
                process_daily_profits()
            except Exception as e:
                print(f"[CRON] Failed: {e}")
    threading.Thread(target=_run, daemon=True).start()

start_cron()

@app.route("/")
def index():
    return render_template("index.html", plans=json.dumps(PLANS), wallets=json.dumps(WALLETS))

@app.route("/admin")
def admin_page():
    if session.get("role") != "admin":
        return render_template("admin_login.html")
    return render_template("admin.html")

@app.route("/api/google_auth", methods=["POST"])
def google_auth():
    d = request.json
    email = d.get("email","").lower().strip()
    name  = d.get("name","")
    if not email: return jsonify({"ok":False,"msg":"Email missing"}),400
    conn, db_type = get_db()
    try:
        cur = db_execute(conn, db_type, "SELECT * FROM users WHERE email=?", (email,))
        u = cur.fetchone()
        if not u:
            uid = str(uuid.uuid4())
            ref_code = "STDK-"+str(uuid.uuid4())[:8].upper()
            joined = datetime.now().strftime("%b %Y")
            db_execute(conn, db_type,
                "INSERT INTO users (id,email,name,password,balance,invested,profit,ref_code,joined,status,auth_provider) VALUES (?,?,?,?,0,0,0,?,?,?,?)",
                (uid,email,name or email.split("@")[0],"",ref_code,joined,"active","google"))
            conn.commit()
        else:
            u = row_to_dict(u, db_type)
            if u["status"]=="suspended":
                return jsonify({"ok":False,"msg":"Account suspended"}),403
        session["email"]=email; session["role"]="user"
        return jsonify({"ok":True,"role":"user","user":_safe_user(email)})
    finally:
        conn.close()

@app.route("/api/admin_login", methods=["POST"])
def admin_login():
    d = request.json
    if d.get("password","") == ADMIN_PASS:
        session["email"]=ADMIN_EMAIL; session["role"]="admin"
        return jsonify({"ok":True})
    return jsonify({"ok":False,"msg":"Invalid credentials"}),401

@app.route("/api/logout", methods=["POST"])
def logout():
    session.clear()
    return jsonify({"ok":True})

@app.route("/api/me")
def me():
    email = session.get("email")
    if not email: return jsonify({"ok":False}),401
    if session.get("role")=="admin": return jsonify({"ok":True,"role":"admin"})
    return jsonify({"ok":True,"role":"user","user":_safe_user(email)})

@app.route("/api/deposit", methods=["POST"])
def deposit():
    email = session.get("email")
    if not email or session.get("role")!="user": return jsonify({"ok":False,"msg":"Not authenticated"}),401
    d = request.json
    amt = float(d.get("amount",0)); net = d.get("network","TRC20"); ref = d.get("ref","")
    if amt<10: return jsonify({"ok":False,"msg":"Minimum deposit is $10"}),400
    tx_id = "TX"+str(uuid.uuid4())[:8].upper()
    dt = datetime.now().strftime("%b %d, %Y · %I:%M %p")
    conn, db_type = get_db()
    try:
        db_execute(conn, db_type,
            "INSERT INTO transactions (id,user_email,type,amount,network,ref,status,date) VALUES (?,?,?,?,?,?,?,?)",
            (tx_id,email,"deposit",amt,net,ref,"pending",dt))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok":True,"tx":{"id":tx_id,"user_email":email,"type":"deposit","amount":amt,"network":net,"ref":ref,"status":"pending","date":dt}})

@app.route("/api/withdraw", methods=["POST"])
def withdraw():
    email = session.get("email")
    if not email or session.get("role")!="user": return jsonify({"ok":False,"msg":"Not authenticated"}),401
    d = request.json
    amt = float(d.get("amount",0)); addr = d.get("address",""); net = d.get("network","TRC20")
    if amt<10: return jsonify({"ok":False,"msg":"Minimum withdrawal is $10"}),400
    conn, db_type = get_db()
    try:
        cur = db_execute(conn, db_type, "SELECT * FROM users WHERE email=?", (email,))
        u = row_to_dict(cur.fetchone(), db_type)
        if not u: return jsonify({"ok":False,"msg":"User not found"}),404

        # FIX: withdrawal uses display_balance (includes live income)
        live_income  = _calc_live_balance(email, conn, db_type)
        total_avail  = round(float(u["balance"]) + live_income, 6)

        if total_avail < amt:
            return jsonify({"ok":False,"msg":f"Insufficient balance. Available: ${total_avail:.2f}"}),400

        # If user is withdrawing from live income, credit it first
        if live_income > 0:
            today = date.today().isoformat()
            # Credit all today's uncredited stakes now
            cur2 = db_execute(conn, db_type,
                "SELECT * FROM stakes WHERE user_email=? AND status='active'", (email,))
            active_stakes = rows_to_list(cur2.fetchall(), db_type)
            for s in active_stakes:
                if s.get("last_credited") != today:
                    daily_earn = float(s.get("daily_earn") or 0)
                    new_earned = float(s.get("earned") or 0) + daily_earn
                    new_days_left = int(s.get("days_left") or 0) - 1
                    if new_days_left <= 0:
                        principal = float(s.get("amount") or 0)
                        db_execute(conn, db_type,
                            "UPDATE stakes SET earned=?,days_left=0,last_credited=?,status='completed' WHERE id=?",
                            (new_earned, today, s["id"]))
                        db_execute(conn, db_type,
                            "UPDATE users SET balance=balance+?,profit=profit+?,invested=CASE WHEN invested>=? THEN invested-? ELSE 0 END WHERE email=?",
                            (daily_earn + principal, daily_earn, principal, principal, email))
                    else:
                        db_execute(conn, db_type,
                            "UPDATE stakes SET earned=?,days_left=?,last_credited=? WHERE id=?",
                            (new_earned, new_days_left, today, s["id"]))
                        db_execute(conn, db_type,
                            "UPDATE users SET balance=balance+?,profit=profit+? WHERE email=?",
                            (daily_earn, daily_earn, email))
                    log_id = str(uuid.uuid4())
                    db_execute(conn, db_type,
                        "INSERT INTO profit_log (id,user_email,stake_id,amount,date) VALUES (?,?,?,?,?)",
                        (log_id, email, s["id"], daily_earn, today))
            conn.commit()

        # Refresh balance after crediting live income
        cur3 = db_execute(conn, db_type, "SELECT balance FROM users WHERE email=?", (email,))
        u2 = row_to_dict(cur3.fetchone(), db_type)
        current_bal = float(u2["balance"])

        new_bal = round(current_bal - amt, 6)
        db_execute(conn, db_type, "UPDATE users SET balance=? WHERE email=?", (new_bal, email))
        tx_id = "TX"+str(uuid.uuid4())[:8].upper()
        dt = datetime.now().strftime("%b %d, %Y · %I:%M %p")
        db_execute(conn, db_type,
            "INSERT INTO transactions (id,user_email,type,amount,network,address,status,date) VALUES (?,?,?,?,?,?,?,?)",
            (tx_id,email,"withdrawal",amt,net,addr,"pending",dt))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok":True,"tx":{"id":tx_id,"type":"withdrawal","amount":amt,"status":"pending","date":dt},"balance":new_bal})

@app.route("/api/stake", methods=["POST"])
def stake():
    email = session.get("email")
    if not email or session.get("role")!="user": return jsonify({"ok":False,"msg":"Not authenticated"}),401
    d = request.json
    plan_id = int(d.get("plan_id",1)); amt = float(d.get("amount",0))
    plan = next((p for p in PLANS if p["id"]==plan_id), None)
    if not plan: return jsonify({"ok":False,"msg":"Invalid plan"}),400
    if amt<plan["min"]: return jsonify({"ok":False,"msg":f"Minimum for {plan['label']} is ${plan['min']}"}),400
    conn, db_type = get_db()
    try:
        cur = db_execute(conn, db_type, "SELECT * FROM users WHERE email=?", (email,))
        u = row_to_dict(cur.fetchone(), db_type)
        if not u: return jsonify({"ok":False,"msg":"User not found"}),404

        # FIX: check display_balance (includes live income)
        live_income = _calc_live_balance(email, conn, db_type)
        total_avail = round(float(u["balance"]) + live_income, 6)
        if total_avail < amt:
            return jsonify({"ok":False,"msg":f"Insufficient balance. Available: ${total_avail:.2f}"}),400

        new_bal = round(total_avail - amt, 6)
        new_inv = round(float(u["invested"]) + amt, 6)
        daily_earn = round(amt * plan["daily"] / 100, 6)
        s_id  = str(uuid.uuid4())
        today = date.today().isoformat()
        start = datetime.now().strftime("%d %b %Y")

        # Credit live income first, then deduct stake amount
        # Set balance directly to new_bal (avoids double-count)
        db_execute(conn, db_type,
            "UPDATE users SET balance=?,invested=?,profit=profit+? WHERE email=?",
            (new_bal, new_inv, live_income, email))

        # Mark today as credited for all active stakes so cron doesn't double-pay
        db_execute(conn, db_type,
            "UPDATE stakes SET last_credited=?,earned=earned+daily_earn,days_left=days_left-1 WHERE user_email=? AND status='active' AND (last_credited IS NULL OR last_credited!=?)",
            (today, email, today))

        db_execute(conn, db_type,
            "INSERT INTO stakes (id,user_email,plan_id,plan,emoji,amount,daily,period,daily_earn,earned,start,start_date,days_left,last_credited,status) VALUES (?,?,?,?,?,?,?,?,?,0,?,?,?,?,?)",
            (s_id,email,plan_id,plan["label"],plan["emoji"],amt,plan["daily"],plan["period"],daily_earn,start,today,plan["period"],today,"active"))

        tx_id = "TX"+str(uuid.uuid4())[:8].upper()
        dt = datetime.now().strftime("%b %d, %Y · %I:%M %p")
        db_execute(conn, db_type,
            "INSERT INTO transactions (id,user_email,type,amount,network,status,date) VALUES (?,?,?,?,?,?,?)",
            (tx_id,email,"stake",amt,"—","active",dt))
        conn.commit()
    finally:
        conn.close()
    s_obj = {"id":s_id,"plan":plan["label"],"emoji":plan["emoji"],"amount":amt,"daily":plan["daily"],"period":plan["period"],"daily_earn":daily_earn,"earned":0,"start":start,"days_left":plan["period"],"status":"active","plan_id":plan_id}
    return jsonify({"ok":True,"stake":s_obj,"balance":new_bal})

# ─────────────────────────────────────────────
#  CORE FIX 5: profit_today returns live balance
# ─────────────────────────────────────────────
@app.route("/api/profit_today")
def profit_today():
    email = session.get("email")
    if not email: return jsonify({"ok":False}),401
    today = date.today().isoformat()
    conn, db_type = get_db()
    try:
        # Already-credited today from profit_log
        cur = db_execute(conn, db_type,
            "SELECT COALESCE(SUM(amount),0) as v FROM profit_log WHERE user_email=? AND date=?",
            (email, today))
        row = cur.fetchone()
        credited_today = float((dict(row) if row else {}).get("v", 0))

        # Live (not yet credited) income
        live_income = _calc_live_balance(email, conn, db_type)

        cur2 = db_execute(conn, db_type, "SELECT balance, profit FROM users WHERE email=?", (email,))
        u = row_to_dict(cur2.fetchone(), db_type)
        db_bal       = float(u["balance"] if u else 0)
        total_profit = float(u["profit"]  if u else 0)

        # today total = already credited + live pending
        today_total = round(credited_today + live_income, 6)
        display_bal = round(db_bal + live_income, 6)
    finally:
        conn.close()
    return jsonify({
        "ok": True,
        "today": today_total,
        "total_profit": total_profit,
        "display_balance": display_bal,
        "live_income": live_income
    })

@app.route("/api/transactions")
def get_txs():
    email = session.get("email")
    if not email: return jsonify({"ok":False}),401
    conn, db_type = get_db()
    try:
        # FIX: rowid → date
        cur = db_execute(conn, db_type,
            "SELECT * FROM transactions WHERE user_email=? ORDER BY date DESC LIMIT 50", (email,))
        txs = rows_to_list(cur.fetchall(), db_type)
    finally:
        conn.close()
    return jsonify({"ok":True,"txs":txs})

@app.route("/api/plans")
def get_plans():
    return jsonify({"ok":True,"plans":PLANS})

@app.route("/api/wallets")
def get_wallets():
    return jsonify({"ok":True,"wallets":WALLETS})

@app.route("/api/admin/users")
def admin_users():
    if session.get("role")!="admin": return jsonify({"ok":False}),403
    conn, db_type = get_db()
    try:
        cur = db_execute(conn, db_type,
            "SELECT id,email,name,balance,invested,profit,ref_code,joined,status,auth_provider FROM users", ())
        users = rows_to_list(cur.fetchall(), db_type)
    finally:
        conn.close()
    return jsonify({"ok":True,"users":users})

@app.route("/api/admin/transactions")
def admin_txs():
    if session.get("role")!="admin": return jsonify({"ok":False}),403
    conn, db_type = get_db()
    try:
        # FIX: rowid → date
        cur = db_execute(conn, db_type,
            "SELECT * FROM transactions ORDER BY date DESC", ())
        txs = rows_to_list(cur.fetchall(), db_type)
    finally:
        conn.close()
    return jsonify({"ok":True,"transactions":txs})

@app.route("/api/admin/stakes")
def admin_stakes():
    if session.get("role")!="admin": return jsonify({"ok":False}),403
    conn, db_type = get_db()
    try:
        # FIX: rowid → start_date
        cur = db_execute(conn, db_type,
            "SELECT * FROM stakes ORDER BY start_date DESC", ())
        stakes = rows_to_list(cur.fetchall(), db_type)
    finally:
        conn.close()
    return jsonify({"ok":True,"stakes":stakes})

@app.route("/api/admin/approve_tx", methods=["POST"])
def approve_tx():
    if session.get("role")!="admin": return jsonify({"ok":False}),403
    tid = request.json.get("tx_id")
    conn, db_type = get_db()
    try:
        cur = db_execute(conn, db_type, "SELECT * FROM transactions WHERE id=?", (tid,))
        tx = row_to_dict(cur.fetchone(), db_type)
        if not tx: return jsonify({"ok":False,"msg":"TX not found"}),404
        db_execute(conn, db_type, "UPDATE transactions SET status='completed' WHERE id=?", (tid,))
        if tx["type"]=="deposit":
            db_execute(conn, db_type,
                "UPDATE users SET balance=balance+? WHERE email=?",
                (tx["amount"], tx["user_email"]))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok":True})

@app.route("/api/admin/reject_tx", methods=["POST"])
def reject_tx():
    if session.get("role")!="admin": return jsonify({"ok":False}),403
    tid = request.json.get("tx_id")
    conn, db_type = get_db()
    try:
        cur = db_execute(conn, db_type, "SELECT * FROM transactions WHERE id=?", (tid,))
        tx = row_to_dict(cur.fetchone(), db_type)
        if not tx: return jsonify({"ok":False,"msg":"TX not found"}),404
        if tx["type"]=="withdrawal":
            db_execute(conn, db_type,
                "UPDATE users SET balance=balance+? WHERE email=?",
                (tx["amount"], tx["user_email"]))
        db_execute(conn, db_type, "UPDATE transactions SET status='rejected' WHERE id=?", (tid,))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok":True})

@app.route("/api/admin/toggle_user", methods=["POST"])
def toggle_user():
    if session.get("role")!="admin": return jsonify({"ok":False}),403
    email = request.json.get("email")
    conn, db_type = get_db()
    try:
        cur = db_execute(conn, db_type, "SELECT status FROM users WHERE email=?", (email,))
        u = row_to_dict(cur.fetchone(), db_type)
        if not u: return jsonify({"ok":False}),404
        new_status = "suspended" if u["status"]=="active" else "active"
        db_execute(conn, db_type, "UPDATE users SET status=? WHERE email=?", (new_status,email))
        conn.commit()
    finally:
        conn.close()
    return jsonify({"ok":True,"status":new_status})

@app.route("/api/admin/update_plan", methods=["POST"])
def update_plan():
    if session.get("role")!="admin": return jsonify({"ok":False}),403
    d = request.json; pid = int(d.get("id"))
    for p in PLANS:
        if p["id"]==pid:
            p["daily"]=float(d.get("daily",p["daily"]))
            p["period"]=int(d.get("period",p["period"]))
            p["label"]=d.get("label",p["label"])
            return jsonify({"ok":True,"plan":p})
    return jsonify({"ok":False}),404

@app.route("/api/admin/update_balance", methods=["POST"])
def update_balance():
    if session.get("role")!="admin": return jsonify({"ok":False}),403
    d = request.json; email = d.get("email"); amount = float(d.get("amount",0))
    conn, db_type = get_db()
    try:
        db_execute(conn, db_type, "UPDATE users SET balance=balance+? WHERE email=?", (amount,email))
        conn.commit()
        cur = db_execute(conn, db_type, "SELECT balance FROM users WHERE email=?", (email,))
        u = row_to_dict(cur.fetchone(), db_type)
    finally:
        conn.close()
    return jsonify({"ok":True,"balance":u["balance"] if u else 0})

@app.route("/api/admin/stats")
def admin_stats():
    if session.get("role")!="admin": return jsonify({"ok":False}),403
    conn, db_type = get_db()
    try:
        def _scalar(sql):
            cur = db_execute(conn, db_type, sql, ())
            r = cur.fetchone()
            return list(dict(r).values())[0] if r else 0
        total_dep  = float(_scalar("SELECT COALESCE(SUM(amount),0) FROM transactions WHERE type='deposit' AND status='completed'"))
        pending_w  = int(_scalar("SELECT COUNT(*) FROM transactions WHERE type='withdrawal' AND status='pending'"))
        aum        = float(_scalar("SELECT COALESCE(SUM(invested),0) FROM users"))
        total_u    = int(_scalar("SELECT COUNT(*) FROM users"))
        active_u   = int(_scalar("SELECT COUNT(*) FROM users WHERE status='active'"))
        total_prof = float(_scalar("SELECT COALESCE(SUM(profit),0) FROM users"))
    finally:
        conn.close()
    return jsonify({"ok":True,"total_users":total_u,"active_users":active_u,
                    "total_deposited":total_dep,"pending_withdrawals":pending_w,
                    "aum":aum,"total_profit":total_prof})

@app.route("/api/admin/run_profits", methods=["POST"])
def run_profits_manual():
    if session.get("role")!="admin": return jsonify({"ok":False}),403
    process_daily_profits()
    return jsonify({"ok":True,"msg":"Daily profits processed"})

if __name__ == "__main__":
    port = int(os.environ.get("PORT",5000))
    app.run(host="0.0.0.0", port=port, debug=False)
