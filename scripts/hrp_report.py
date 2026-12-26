"""HeroRips (HRP) daily report.

Posts a standalone HRP message to the daily report channel, separate from the GOATbox
report. Metrics follow Quentin's HRP asks (2026-11-05): onboarding funnel, ARPPU, CVR,
CAC, W0/W1/W2, APD and packs per payer.

Definitions
- Gross revenue: completed purchases that day (Quentin, 2026-12-24).
- WDs requested: withdrawals requested that day, whatever happened to them later.
- WDs approved: withdrawals released for payout that day (status moved to PROCESSING), whatever
  day they were requested. A payout that came back to the player's balance is left out.
  Both WD figures use amount_gross, the Credits that leave the balance before the payout fee.
- Claims: cards claimed for shipping that day, at card value. Shipping fees are left out.
- Net revenue (Quentin, 2026-12-24): gross minus WDs approved minus claims. It can go below zero.
  Same formula and figures as Klaudia's daily KPI post in #monetization.
- Gross margin: net revenue / gross revenue.
- Refunds: USD refunds that settled that day, whatever day the refunded purchase was made. They
  are not part of net revenue, so they get their own line: count, users, original purchase
  dates, and any amount above the original purchase (card and Google Pay refunds include a fee).
- ARPPU: gross / payers for the day. Refunds belong to earlier days' payers, so they are left out.
- CVR: payers / DAU for the day; registration to payer conversion lives in the funnel.
- APD (average purchase days): distinct UTC days with a purchase, averaged over every
  HRP payer up to the report date.
- Packs per payer: packs opened (boxes_opened_count) by paying users, divided by them.
- Retention: Quentin's windows, as in the GBX report: W0 = active on days 1-6 after
  registering, W1 = 7-13, W2 = 14-20. The cohort rolls daily (Niv, 2026-12-17): the latest
  7 registration days (UTC) whose window has finished by the report date, so W0 covers
  registrations 12 to 6 days before it, W1 19 to 13, W2 26 to 20.
- Returning players and payers (Niv, 2026-12-06): yesterday's logged-in users split into
  new (registered that day) and returning (registered earlier), returning by days since
  signup, past payers (first purchase before the day) who logged in and who bought again,
  revenue from them, first purchases by new vs returning players, and payers with 2+
  purchases that day. Same 7d average as the rest of the post (the 6 days before).
- CAC: not available until HRP ad spend reaches BigQuery. Only the GOATbox Meta account
  is synced and processing_data.ad_account_brand is empty.
"""
import os
import re
import sys
import datetime
from google.cloud import bigquery
from slack_sdk import WebClient

# ── Config ────────────────────────────────────────────────────────────────────
SLACK_TOKEN   = os.environ["SLACK_BOT_TOKEN"]
CHANNEL_ID    = "C0B3KS5KNTC"
ERROR_USER_ID = "U0B0ZF5D6F9"

BRAND    = "herorips"
LAUNCH   = "2026-10-22"  # first HRP registration
PROJECT  = "goatbox-prod.processing_data"
INTERNAL = f"`{PROJECT}.internal_users`"
EVENTS   = "`goatbox-prod.source_data.events`"  # no brand column; always joined to HRP users
TREND_DAYS = 7

slack = WebClient(token=SLACK_TOKEN)
bq    = bigquery.Client()
DATE  = os.environ.get("REPORT_DATE") or (datetime.date.today() - datetime.timedelta(days=1)).isoformat()

# Every processing_data.flat_* reference becomes a brand-filtered subquery.
FLAT_TABLE = re.compile(r"`goatbox-prod\.processing_data\.flat_\w+`")

def q(sql):
    sql = FLAT_TABLE.sub(lambda m: f"(SELECT * FROM {m.group(0)} WHERE brand = '{BRAND}')", sql)
    sql = sql.replace("DATE_FILTER", DATE)
    return [dict(r) for r in bq.query(sql).result()]

def not_internal(alias=""):
    return f"{alias}user_id NOT IN (SELECT user_id FROM {INTERNAL} WHERE user_id IS NOT NULL)"

def send_error(msg):
    try:
        slack.chat_postMessage(channel=ERROR_USER_ID, text=f":warning: *HRP daily report failed ({DATE})*\n{msg}")
    except Exception:
        print(f"[send_error] Slack notification failed. Original error: {msg}", file=sys.stderr)

def usd(v):
    v = float(v or 0)
    return f"-${abs(v):,.2f}" if v < 0 else f"${v:,.2f}"

def pct(part, whole):
    return f"{part / whole * 100:.0f}%" if whole else "n/a"

def ratio(a, b, fmt="{:.1f}"):
    return fmt.format(a / b) if b else "n/a"

def delta(today, avg):
    if avg <= 0:
        return ""
    if avg < 1:  # % change off a near-zero base is noise while HRP is this small
        return f" (7d avg {avg:,.1f})"
    shown = f"{avg:,.1f}" if avg < 100 else f"{avg:,.0f}"
    return f" (7d avg {shown}, {(today - avg) / avg * 100:+.0f}%)"

def plural(n, word):
    return f"{n} {word}" + ("" if n == 1 else "s")

def clean_slug(s):
    return (s or "unknown").replace("-shop-item", "").replace("-", " ").title()

WINDOW = f"DATE(event_timestamp) BETWEEN DATE_SUB(DATE 'DATE_FILTER', INTERVAL {TREND_DAYS - 1} DAY) AND DATE 'DATE_FILTER'"

# ── Queries ───────────────────────────────────────────────────────────────────
try:
    # Daily spine for the trailing 7 days: revenue, payers, DAU, registrations, packs.
    trend = q(f"""
        WITH spine AS (
          SELECT d FROM UNNEST(GENERATE_DATE_ARRAY(
            DATE_SUB(DATE 'DATE_FILTER', INTERVAL {TREND_DAYS - 1} DAY), DATE 'DATE_FILTER')) d
        ),
        pur AS (
          SELECT DATE(event_timestamp) d, COUNT(DISTINCT user_id) payers, COUNT(*) txns,
                 SUM(amount_usd) gross
          FROM `{PROJECT}.flat_purchase_events`
          WHERE {WINDOW} AND {not_internal()} GROUP BY 1
        ),
        ref AS (
          SELECT DATE(event_timestamp) d, SUM(amount) refunds
          FROM `{PROJECT}.flat_payment_refunded`
          WHERE {WINDOW} AND status = 'succeeded' AND currency = 'USD' AND {not_internal()} GROUP BY 1
        ),
        wd AS (
          SELECT withdrawal_id, user_id, requested_date, amount_gross, coins_restored
          FROM `{PROJECT}.withdrawal_fact`
          WHERE brand = '{BRAND}' AND {not_internal()}
        ),
        wd_req AS (
          SELECT requested_date d, COUNT(*) n, COUNT(DISTINCT user_id) users, SUM(amount_gross) usd
          FROM wd GROUP BY 1
        ),
        released AS (
          SELECT withdrawal_id, DATE(MIN(event_timestamp)) d
          FROM `{PROJECT}.flat_withdrawal_events`
          WHERE event_name = 'withdrawal_status_changed' AND to_status = 'PROCESSING' GROUP BY 1
        ),
        wd_app AS (
          SELECT released.d, COUNT(*) n, COUNT(DISTINCT user_id) users, SUM(amount_gross) usd
          FROM released JOIN wd USING (withdrawal_id)
          WHERE NOT wd.coins_restored GROUP BY 1
        ),
        claims AS (
          SELECT DATE(event_timestamp) d, COUNT(*) n, COUNT(DISTINCT user_id) users, SUM(card_value) usd
          FROM `{PROJECT}.flat_external_claim_placed`
          WHERE {WINDOW} AND {not_internal()} GROUP BY 1
        ),
        dau AS (
          SELECT DATE(event_timestamp) d, COUNT(DISTINCT user_id) dau
          FROM `{PROJECT}.flat_login_events`
          WHERE {WINDOW} AND {not_internal()} GROUP BY 1
        ),
        reg AS (
          SELECT DATE(event_timestamp) d, COUNT(DISTINCT user_id) regs
          FROM `{PROJECT}.flat_registration_events`
          WHERE {WINDOW} AND {not_internal()} GROUP BY 1
        ),
        packs AS (
          SELECT DATE(event_timestamp) d, SUM(boxes_opened_count) packs, COUNT(DISTINCT user_id) openers
          FROM `{PROJECT}.flat_box_events`
          WHERE {WINDOW} AND {not_internal()} GROUP BY 1
        ),
        payer_packs AS (
          SELECT DATE(b.event_timestamp) d, SUM(b.boxes_opened_count) packs
          FROM `{PROJECT}.flat_box_events` b
          WHERE DATE(b.event_timestamp) BETWEEN DATE_SUB(DATE 'DATE_FILTER', INTERVAL {TREND_DAYS - 1} DAY) AND DATE 'DATE_FILTER'
            AND {not_internal('b.')}
            AND EXISTS (SELECT 1 FROM `{PROJECT}.flat_purchase_events` p
                        WHERE p.user_id = b.user_id AND DATE(p.event_timestamp) = DATE(b.event_timestamp))
          GROUP BY 1
        )
        SELECT spine.d AS day,
               IFNULL(pur.payers, 0) payers, IFNULL(pur.txns, 0) txns,
               ROUND(IFNULL(pur.gross, 0), 2) gross, ROUND(IFNULL(ref.refunds, 0), 2) refunds,
               IFNULL(wd_req.n, 0) wd_req_n, IFNULL(wd_req.users, 0) wd_req_users,
               ROUND(IFNULL(wd_req.usd, 0), 2) wd_req_usd,
               IFNULL(wd_app.n, 0) wd_app_n, IFNULL(wd_app.users, 0) wd_app_users,
               ROUND(IFNULL(wd_app.usd, 0), 2) wd_app_usd,
               IFNULL(claims.n, 0) claims_n, IFNULL(claims.users, 0) claims_users,
               ROUND(IFNULL(claims.usd, 0), 2) claims_usd,
               ROUND(IFNULL(pur.gross, 0) - IFNULL(wd_app.usd, 0) - IFNULL(claims.usd, 0), 2) net,
               IFNULL(dau.dau, 0) dau, IFNULL(reg.regs, 0) regs,
               IFNULL(packs.packs, 0) packs, IFNULL(packs.openers, 0) openers,
               IFNULL(payer_packs.packs, 0) payer_packs
        FROM spine
        LEFT JOIN pur USING (d) LEFT JOIN ref USING (d) LEFT JOIN dau USING (d)
        LEFT JOIN wd_req USING (d) LEFT JOIN wd_app USING (d) LEFT JOIN claims USING (d)
        LEFT JOIN reg USING (d) LEFT JOIN packs USING (d) LEFT JOIN payer_packs USING (d)
        ORDER BY day
    """)

    # Refunds that settled on the report day, matched to the purchase they reverse (Niv, 2026-12-07).
    # payment_id and purchase_id are ULIDs minted together, so their first 8 characters match.
    refunds = q(f"""
        WITH r AS (
          SELECT refund_id, ANY_VALUE(user_id) user_id, ANY_VALUE(payment_id) payment_id, ANY_VALUE(amount) amount
          FROM `{PROJECT}.flat_payment_refunded`
          WHERE DATE(event_timestamp) = DATE 'DATE_FILTER' AND status = 'succeeded' AND currency = 'USD'
            AND {not_internal()}
          GROUP BY 1
        )
        SELECT r.refund_id, r.user_id, r.amount, p.amount_usd orig_usd, DATE(p.event_timestamp) orig_day
        FROM r LEFT JOIN `{PROJECT}.flat_purchase_events` p
          ON p.user_id = r.user_id AND SUBSTR(p.purchase_id, 1, 8) = SUBSTR(r.payment_id, 1, 8)
    """)

    # Onboarding funnel by registration cohort. A step counts if reached by end of DATE.
    funnel = q(f"""
        WITH reg AS (
          SELECT user_id, DATE(MIN(event_timestamp)) rd
          FROM `{PROJECT}.flat_registration_events`
          WHERE {not_internal()} GROUP BY 1
          HAVING rd <= DATE 'DATE_FILTER'
        ),
        upto AS (SELECT TIMESTAMP_ADD(TIMESTAMP(DATE 'DATE_FILTER'), INTERVAL 1 DAY) AS t),
        verified AS (
          SELECT DISTINCT user_id FROM {EVENTS}
          WHERE event_name = 'email_verified' AND event_timestamp < (SELECT t FROM upto)
            AND DATE(event_timestamp) >= DATE '{LAUNCH}'
        ),
        opened AS (SELECT DISTINCT user_id FROM `{PROJECT}.flat_box_events` WHERE event_timestamp < (SELECT t FROM upto)),
        shop AS (SELECT DISTINCT user_id FROM `{PROJECT}.flat_shop_opened_events` WHERE event_timestamp < (SELECT t FROM upto)),
        started AS (SELECT DISTINCT user_id FROM `{PROJECT}.flat_purchase_initiated_events` WHERE event_timestamp < (SELECT t FROM upto)),
        walled AS (SELECT DISTINCT user_id FROM `{PROJECT}.flat_purchase_blocked_events` WHERE event_timestamp < (SELECT t FROM upto)),
        aml_ok AS (
          SELECT DISTINCT user_id FROM `{PROJECT}.flat_aml_events`
          WHERE event_name = 'aml_completed' AND aml_status = 'APPROVED' AND event_timestamp < (SELECT t FROM upto)
        ),
        paid AS (
          SELECT user_id, COUNT(DISTINCT DATE(event_timestamp)) pdays
          FROM `{PROJECT}.flat_purchase_events` WHERE event_timestamp < (SELECT t FROM upto) GROUP BY 1
        ),
        cohorts AS (
          SELECT 'yday' c, user_id FROM reg WHERE rd = DATE 'DATE_FILTER'
          UNION ALL SELECT '7d', user_id FROM reg WHERE rd > DATE_SUB(DATE 'DATE_FILTER', INTERVAL {TREND_DAYS} DAY)
          UNION ALL SELECT 'all', user_id FROM reg
        )
        SELECT c,
               COUNT(*) registered,
               COUNTIF(user_id IN (SELECT user_id FROM verified)) verified,
               COUNTIF(user_id IN (SELECT user_id FROM opened))   opened,
               COUNTIF(user_id IN (SELECT user_id FROM shop))     shop,
               COUNTIF(user_id IN (SELECT user_id FROM started))  started,
               COUNTIF(user_id IN (SELECT user_id FROM walled))   walled,
               COUNTIF(user_id IN (SELECT user_id FROM aml_ok))   aml_ok,
               COUNTIF(user_id IN (SELECT user_id FROM paid))     paid,
               COUNTIF(user_id IN (SELECT user_id FROM paid WHERE pdays >= 2)) repeat_days
        FROM cohorts GROUP BY c
    """)
    funnel = {r["c"]: r for r in funnel}

    # Lifetime payer economics up to DATE: ARPPU, APD, packs per payer, purchases per payer.
    lifetime = q(f"""
        WITH p AS (
          SELECT user_id, COUNT(*) txns, SUM(amount_usd) gross, COUNT(DISTINCT DATE(event_timestamp)) pdays
          FROM `{PROJECT}.flat_purchase_events`
          WHERE DATE(event_timestamp) <= DATE 'DATE_FILTER' AND {not_internal()} GROUP BY 1
        ),
        ref AS (
          SELECT SUM(amount) refunds FROM `{PROJECT}.flat_payment_refunded`
          WHERE DATE(event_timestamp) <= DATE 'DATE_FILTER' AND status = 'succeeded' AND currency = 'USD'
            AND {not_internal()}
        ),
        packs AS (
          SELECT user_id, SUM(boxes_opened_count) packs FROM `{PROJECT}.flat_box_events`
          WHERE DATE(event_timestamp) <= DATE 'DATE_FILTER' GROUP BY 1
        )
        SELECT COUNT(*) payers, SUM(txns) txns, ROUND(SUM(gross), 2) gross,
               ROUND(IFNULL((SELECT refunds FROM ref), 0), 2) refunds,
               SUM(pdays) pdays, COUNTIF(pdays >= 2) multi_day,
               IFNULL(SUM(packs.packs), 0) packs
        FROM p LEFT JOIN packs USING (user_id)
    """)[0]

    # Returning players and payers, one row per day of the trend window (Niv, 2026-12-06).
    returning = q(f"""
        WITH spine AS (
          SELECT d FROM UNNEST(GENERATE_DATE_ARRAY(
            DATE_SUB(DATE 'DATE_FILTER', INTERVAL {TREND_DAYS - 1} DAY), DATE 'DATE_FILTER')) d
        ),
        reg AS (
          SELECT user_id, DATE(MIN(event_timestamp)) rd FROM `{PROJECT}.flat_registration_events`
          WHERE {not_internal()} GROUP BY 1
        ),
        pur AS (
          SELECT user_id, DATE(event_timestamp) d, COUNT(*) n, SUM(amount_usd) usd
          FROM `{PROJECT}.flat_purchase_events`
          WHERE DATE(event_timestamp) <= DATE 'DATE_FILTER' AND {not_internal()} GROUP BY 1, 2
        ),
        firstp AS (SELECT user_id, MIN(d) fd FROM pur GROUP BY 1),
        act AS (
          SELECT DISTINCT user_id, DATE(event_timestamp) d FROM `{PROJECT}.flat_login_events`
          WHERE {WINDOW} AND user_id IS NOT NULL AND {not_internal()}
        ),
        day_act AS (
          SELECT a.d, COUNT(*) dau, COUNTIF(r.rd = a.d) new_act,
                 COUNTIF(DATE_DIFF(a.d, r.rd, DAY) BETWEEN 1 AND 6) ra1,
                 COUNTIF(DATE_DIFF(a.d, r.rd, DAY) BETWEEN 7 AND 13) ra7,
                 COUNTIF(DATE_DIFF(a.d, r.rd, DAY) >= 14) ra14,
                 COUNTIF(f.fd < a.d) pp_back
          FROM act a LEFT JOIN reg r USING (user_id) LEFT JOIN firstp f USING (user_id) GROUP BY 1
        ),
        day_pur AS (
          SELECT p.d, COUNT(*) payers, ROUND(SUM(p.usd), 2) gross,
                 COUNTIF(f.fd < p.d) rep_payers, ROUND(SUM(IF(f.fd < p.d, p.usd, 0)), 2) rep_usd,
                 COUNTIF(f.fd = p.d AND r.rd = p.d) ftp_new,
                 COUNTIF(f.fd = p.d AND (r.rd < p.d OR r.rd IS NULL)) ftp_ret,
                 COUNTIF(p.n >= 2) multi
          FROM pur p JOIN firstp f USING (user_id) LEFT JOIN reg r USING (user_id)
          WHERE p.d >= DATE_SUB(DATE 'DATE_FILTER', INTERVAL {TREND_DAYS - 1} DAY) GROUP BY 1
        ),
        base AS (SELECT s.d, COUNTIF(f.fd < s.d) pp_base FROM spine s CROSS JOIN firstp f GROUP BY 1)
        SELECT spine.d AS day,
               IFNULL(dau, 0) dau, IFNULL(new_act, 0) new_act, IFNULL(ra1, 0) ra1, IFNULL(ra7, 0) ra7,
               IFNULL(ra14, 0) ra14, IFNULL(pp_back, 0) pp_back, IFNULL(pp_base, 0) pp_base,
               IFNULL(payers, 0) payers, IFNULL(gross, 0) gross, IFNULL(rep_payers, 0) rep_payers,
               IFNULL(rep_usd, 0) rep_usd, IFNULL(ftp_new, 0) ftp_new, IFNULL(ftp_ret, 0) ftp_ret,
               IFNULL(multi, 0) multi
        FROM spine LEFT JOIN day_act USING (d) LEFT JOIN day_pur USING (d) LEFT JOIN base USING (d)
        ORDER BY day
    """)

    by_product = q(f"""
        SELECT product_slug, COUNT(*) txns, COUNT(DISTINCT user_id) payers, ROUND(SUM(amount_usd), 2) rev
        FROM `{PROJECT}.flat_purchase_events`
        WHERE DATE(event_timestamp) = 'DATE_FILTER' AND {not_internal()}
        GROUP BY 1 ORDER BY rev DESC
    """)

    # Retention by rolling 7-day registration cohort, for all registrants and for payers.
    retention = q(f"""
        WITH reg AS (
          SELECT user_id, DATE(MIN(event_timestamp)) rd
          FROM `{PROJECT}.flat_registration_events`
          WHERE {not_internal()} GROUP BY 1
          HAVING rd BETWEEN DATE_SUB(DATE 'DATE_FILTER', INTERVAL 26 DAY)
                        AND DATE_SUB(DATE 'DATE_FILTER', INTERVAL 6 DAY)
        ),
        payers AS (
          SELECT DISTINCT user_id FROM `{PROJECT}.flat_purchase_events`
          WHERE DATE(event_timestamp) <= DATE 'DATE_FILTER'
        ),
        act AS (
          SELECT DISTINCT e.user_id, DATE(e.event_timestamp) d
          FROM {EVENTS} e JOIN reg USING (user_id)
          WHERE e.event_name IN ('login_completed', 'boxes_opened', 'shop_opened', 'assets_sold',
                                 'purchase_initiated', 'purchase_completed', 'payment_attempt_failed',
                                 'purchase_blocked_aml_required', 'purchase_blocked_aml_rejected',
                                 'aml_submitted', 'id_verification_completed', 'proof_of_address_completed',
                                 'email_verified', 'order_created', 'basket_created', 'claim_shipping_paid',
                                 'offer_accepted', 'offer_dismissed', 'promo_code_claimed',
                                 'withdrawal_requested', 'challenge_started')
            AND DATE(e.event_timestamp) BETWEEN DATE '{LAUNCH}' AND DATE 'DATE_FILTER'
        ),
        u AS (
          SELECT r.user_id, DIV(DATE_DIFF(DATE 'DATE_FILTER', r.rd, DAY) - 6, 7) n,
                 r.user_id IN (SELECT user_id FROM payers) is_payer,
                 LOGICAL_OR(DATE_DIFF(a.d, r.rd, DAY) BETWEEN 1 AND 6)   q0,
                 LOGICAL_OR(DATE_DIFF(a.d, r.rd, DAY) BETWEEN 7 AND 13)  q1,
                 LOGICAL_OR(DATE_DIFF(a.d, r.rd, DAY) BETWEEN 14 AND 20) q2
          FROM reg r LEFT JOIN act a USING (user_id)
          GROUP BY 1, 2, 3
        )
        SELECT n, COUNT(*) regs, COUNTIF(q0) w0, COUNTIF(q1) w1, COUNTIF(q2) w2,
               COUNTIF(is_payer) payers, COUNTIF(is_payer AND q0) pw0,
               COUNTIF(is_payer AND q1) pw1, COUNTIF(is_payer AND q2) pw2
        FROM u GROUP BY n
    """)
except Exception as e:
    send_error(f"BigQuery failed:\n```{e}```")
    raise

# ── Build message ─────────────────────────────────────────────────────────────
today = trend[-1]
prior = trend[:-1]
def avg(key):
    return sum(float(r[key]) for r in prior) / len(prior) if prior else 0.0

net, payers, txns, dau = float(today["net"]), int(today["payers"]), int(today["txns"]), int(today["dau"])
gross, ref_usd = float(today["gross"]), float(today["refunds"])
arppu_7d = sum(float(r["gross"]) for r in trend) / max(1, sum(int(r["payers"]) for r in trend))

def refunds_line():
    """Refunds settled on the report day. Net revenue does not subtract them."""
    if not ref_usd:
        return "*Refunds* · none settled"
    users = len({r["user_id"] for r in refunds})
    days = sorted({r["orig_day"] for r in refunds if r["orig_day"]})
    fmt = lambda d: d.strftime("%b %-d")
    when = ("" if not days else f", for purchases made {fmt(days[0])}" if len(days) == 1
            else f", for purchases made {fmt(days[0])} to {fmt(days[-1])}")
    matched = [r for r in refunds if r["orig_usd"] is not None]
    extra = sum(float(r["amount"]) - float(r["orig_usd"]) for r in matched)
    extra_txt = f", incl. {usd(extra)} above the original purchase amounts" if extra >= 0.01 else ""
    return (f"*Refunds* · {usd(ref_usd)}, not taken off net revenue "
            f"({plural(len(refunds), 'refund')} to {plural(users, 'user')}{when}{extra_txt})")

def flow(label, key, word):
    """One money-out figure with its count and users, e.g. WDs approved · $50.00 (2 WDs, 1 user)."""
    n = int(today[f"{key}_n"])
    detail = f" ({plural(n, word)}, {plural(int(today[f'{key}_users']), 'user')})" if n else ""
    return f"*{label}* · {usd(today[f'{key}_usd'])}{detail}"

gross_7d, net_7d = (sum(float(r[k]) for r in trend) for k in ("gross", "net"))

lines = [
    f"\U0001f9b8 *HeroRips Daily Report — {DATE}*",
    "",
    f"*{usd(gross)}* gross revenue{delta(gross, avg('gross'))}  ·  *{txns}* txns  ·  *{payers}* payers{delta(payers, avg('payers'))}",
    f"{flow('WDs requested', 'wd_req', 'WD')}  ·  {flow('WDs approved', 'wd_app', 'WD')}  ·  {flow('Claims', 'claims', 'card')}",
    f"*{usd(net)}* net revenue, gross − WDs approved − claims (7d avg {usd(avg('net'))})  ·  "
    f"*{pct(net, gross)}* gross margin, net / gross (7d {pct(net_7d, gross_7d)})",
    refunds_line(),
    f"*{usd(gross / payers) if payers else 'n/a'}* ARPPU, gross (7d {usd(arppu_7d)})  ·  "
    f"*{pct(payers, dau)}* CVR (payers / DAU)  ·  *{dau}* DAU{delta(dau, avg('dau'))}",
    f"*CAC* · n/a, HRP ad spend isn't connected to BigQuery yet",
]

# Onboarding funnel
steps = [
    ("registered",  "Registered"),
    ("verified",    "Verified email"),
    ("opened",      "Opened a pack"),
    ("shop",        "Opened shop"),
    ("started",     "Started a purchase"),
    ("walled",      "Blocked at AML wall at checkout"),
    ("aml_ok",      "Passed AML (any time)"),
    ("paid",        "Purchased (reg → payer CVR)"),
    ("repeat_days", "Purchased on 2+ days"),
]
y, w, a = funnel.get("yday", {}), funnel.get("7d", {}), funnel.get("all", {})
lines += ["", f"*Onboarding Funnel* · registered yesterday / last 7d / since launch ({LAUNCH})", ""]
for key, label in steps:
    def cell(c):
        n, base = int(c.get(key, 0) or 0), int(c.get("registered", 0) or 0)
        return f"{n}" if key == "registered" else f"{n} ({pct(n, base)})"
    lines.append(f"• *{label}* · {cell(y)} / {cell(w)} / {cell(a)}")
lines.append("_A step counts if the user reached it by the end of the report day._")

# Payer economics
lt_payers = int(lifetime["payers"] or 0)
lt_rev = float(lifetime["gross"] or 0) - float(lifetime["refunds"] or 0)  # gross less refunds, not net revenue
packs_7d = sum(int(r["payer_packs"]) for r in trend)
payer_days_7d = sum(int(r["payers"]) for r in trend)
lines += ["", "*Payer Economics*", ""]
lines.append(f"• *Packs per payer* · {ratio(int(today['payer_packs']), payers, '{:.0f}')} yesterday · "
             f"{ratio(packs_7d, payer_days_7d, '{:.0f}')} 7d · "
             f"{ratio(int(lifetime['packs'] or 0), lt_payers, '{:.0f}')} lifetime")
lines.append(f"• *APD* (avg purchase days per payer) · {ratio(int(lifetime['pdays'] or 0), lt_payers, '{:.2f}')} · "
             f"{int(lifetime['multi_day'] or 0)} of {lt_payers} payers bought on 2+ days")
lines.append(f"• *Purchases per payer* · {ratio(txns, payers)} yesterday · "
             f"{ratio(int(lifetime['txns'] or 0), lt_payers)} lifetime")
lines.append(f"• *Lifetime* · {usd(lt_rev)} gross after refunds from {plural(lt_payers, 'payer')} · "
             f"{usd(lt_rev / lt_payers) if lt_payers else 'n/a'} LTV per payer")
lines.append(f"• *Packs opened* · {int(today['packs']):,} by {plural(int(today['openers']), 'user')} yesterday"
             f"{delta(int(today['packs']), avg('packs'))}")

# Returning players and payers
def returning_lines(rows):
    """Slack lines for the returning block. rows: the returning query, oldest day first, report day last."""
    t, pr = rows[-1], rows[:-1]
    g = lambda r, k: float(r[k] or 0)
    s = lambda k: sum(g(r, k) for r in pr)
    p1 = lambda n, d: f"{n / d * 100:.1f}%" if d else "n/a"  # one decimal: small rates sit close together
    def rate(n, d, pn, pd, what):
        # "x% (n of d)", then the prior days as sum over sum
        out = f"*{p1(n, d)}* ({int(n):,} of {int(d):,}) {what}"
        return out + (f" (7d {p1(pn, pd)})" if pd else "")
    dau, new = g(t, "dau"), g(t, "new_act")
    ret = dau - new
    p_dau, p_new = s("dau"), s("new_act")
    back, base = g(t, "pp_back"), g(t, "pp_base")
    ret_np, p_ret_np = ret - back, (p_dau - p_new) - s("pp_back")
    out = ["", "*Returning Players and Payers* · yesterday, returning = registered before the day", ""]
    out.append(f"• *Returning players* · {rate(ret, dau, p_dau - p_new, p_dau, 'of DAU')} · "
               f"{int(new):,} new{delta(new, s('new_act') / len(pr) if pr else 0)}")
    out.append(f"• *Returning by days since signup* · 1-6d {int(g(t, 'ra1'))} · 7-13d {int(g(t, 'ra7'))} · "
               f"14d+ {int(g(t, 'ra14'))}")
    out.append(f"• *Past payers who came back* · {rate(back, base, s('pp_back'), s('pp_base'), 'of past payers')}")
    out.append(f"• *Past payers who bought again* · {rate(g(t, 'rep_payers'), back, s('rep_payers'), s('pp_back'), 'of those back')} · "
               f"{usd(g(t, 'rep_usd'))}, {p1(g(t, 'rep_usd'), g(t, 'gross'))} of gross (7d {p1(s('rep_usd'), s('gross'))})")
    out.append(f"• *First purchase, returning never-payers* · {rate(g(t, 'ftp_ret'), ret_np, s('ftp_ret'), p_ret_np, 'converted')}")
    out.append(f"• *First purchase, new registrants* · {rate(g(t, 'ftp_new'), new, s('ftp_new'), p_new, 'converted')}")
    out.append(f"• *Bought 2+ times yesterday* · {rate(g(t, 'multi'), g(t, 'payers'), s('multi'), s('payers'), 'of payers')}")
    return out

lines += returning_lines(returning)

# Retention
def ret(row, n, payers_only):
    base = int(row["payers"] if payers_only else row["regs"])
    kept = int(row[f"pw{n}" if payers_only else f"w{n}"])
    return f"*{kept / base * 100:.0f}%* ({kept} of {base})" if base else "n/a"

lines += ["", "*Retention* · W0 days 1-6, W1 days 7-13, W2 days 14-20 after registering", ""]
cohorts = {int(r["n"]): r for r in retention}
for n in (0, 1, 2):
    last = datetime.date.fromisoformat(DATE) - datetime.timedelta(days=6 + 7 * n)
    first = last - datetime.timedelta(days=6)
    r = cohorts.get(n)
    if not r:
        lines.append(f"• *W{n}* · no registrations {first:%b} {first.day} to {last:%b} {last.day}")
        continue
    lines.append(f"• *W{n}* · registered {first:%b} {first.day} to {last:%b} {last.day} · "
                 f"all registrants {ret(r, n, False)} · payers {ret(r, n, True)}")

# Product mix
lines += ["", "*Revenue by Product* (yesterday)", ""]
if by_product:
    for r in by_product:
        lines.append(f"• *{clean_slug(r['product_slug'])}* · {usd(r['rev'])} · "
                     f"{plural(int(r['txns']), 'txn')} · {plural(int(r['payers']), 'payer')}")
else:
    lines.append("• No purchases")

message = "\n".join(lines)

# ── Post ──────────────────────────────────────────────────────────────────────
try:
    resp = slack.chat_postMessage(channel=CHANNEL_ID, text=message)
    print(f"HRP report posted: https://secrethumans.slack.com/archives/{CHANNEL_ID}/p{resp['ts'].replace('.', '')}",
          flush=True)
except Exception as e:
    send_error(f"Slack post failed:\n```{e}```")
    raise
