#!/usr/bin/env python3
"""
AOBE Stats — Pro trial bookkeeping + the day-6 reminder.

Two jobs, one script (run it from the repo root):

1. Reminder run (no arguments) — for every member whose 7-day
   free Pro trial is inside its last 36 hours and who has not
   been reminded yet, send the day-6 email from
   thestandardgloryshop@gmail.com: "your free week ends
   tomorrow; the charge starts the day after unless you
   cancel; here is the one-click cancel." A member is marked
   reminded ONLY after the email actually sends — a run with no
   mail configuration prints the emails it WOULD send and marks
   nothing, so a misconfigured run can never eat a reminder.
   The same run is the safety net for activation: a member with
   an active trial on record but pro still off gets pro switched
   on (the order watch remains the primary matcher; this only
   catches what it missed).

2. Mark a trial (--mark-trial EMAIL monthly|yearly) — records a
   confirmed Stripe trial checkout on the member's row: pro on,
   trial_end = now + 7 days, reminder flag reset. This is the
   operator step the order watch runs when Stripe shows a new
   "trialing" subscription; /admin/member accepts the same
   fields for callers that cannot run this script.

Mail sends over SMTP with credentials from the environment —
the same app-password pattern as the other AOBE sites:
    SMTP_HOST, SMTP_PORT (default 587), SMTP_USER, SMTP_PASS,
    SMTP_FROM (default: the support address)
For Gmail, SMTP_HOST=smtp.gmail.com and SMTP_PASS is an app
password for thestandardgloryshop@gmail.com. NEVER commit a
password to this repo; it lives in the environment only.

Scheduling: run the reminder pass daily (a Render cron job or
the operator's scheduler) — the 36-hour window plus the
reminded flag make extra runs harmless.

Run:  venv/bin/python trial_reminders.py [--mark-trial EMAIL PLAN]
"""

import os
import smtplib
import sys
from datetime import datetime, timedelta, timezone
from email.message import EmailMessage

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import app as appmod  # noqa: E402

REMIND_WINDOW = timedelta(hours=36)


def _smtp_configured():
    return bool(os.environ.get("SMTP_HOST")
                and os.environ.get("SMTP_USER")
                and os.environ.get("SMTP_PASS"))


def _send_reminder(email, trial):
    end_label = trial["end_label"]
    price = trial["price"]
    msg = EmailMessage()
    msg["From"] = os.environ.get("SMTP_FROM") or appmod.SUPPORT_EMAIL
    msg["To"] = email
    msg["Subject"] = "Your free week of AOBE Stats Pro ends tomorrow"
    msg.set_content(
        f"Hi,\n\n"
        f"Your free week of AOBE Stats Pro ends {end_label}.\n\n"
        f"On {end_label}, {price} starts on the card you saved — "
        f"unless you cancel before then. No other charge is coming, "
        f"and there is nothing else to do if you want to keep Pro.\n\n"
        f"To cancel in one click: sign in at "
        f"https://aobestats.com/account and tap the cancel button. "
        f"Or just reply to this email and we will take care of it. "
        f"Cancel in the free week and you are never charged; Pro "
        f"stays on until the free week ends either way.\n\n"
        f"Thanks for trying Pro.\n"
        f"— AOBE Stats\n")
    with smtplib.SMTP(os.environ["SMTP_HOST"],
                      int(os.environ.get("SMTP_PORT", "587")),
                      timeout=30) as smtp:
        smtp.starttls()
        smtp.login(os.environ["SMTP_USER"], os.environ["SMTP_PASS"])
        smtp.send_message(msg)


def mark_trial(email, plan):
    if plan not in appmod.TRIAL_PRICES:
        print(f"plan must be one of {sorted(appmod.TRIAL_PRICES)}")
        return 2
    email = email.strip().lower()
    end = datetime.now(timezone.utc) + timedelta(days=appmod.TRIAL_DAYS)
    conn = appmod._db()
    cur = conn.execute(
        "UPDATE users SET pro = 1, trial_end = ?, trial_plan = ?, "
        "trial_reminded = 0 WHERE email = ?",
        (end.isoformat(timespec="seconds"), plan, email))
    conn.commit()
    found = cur.rowcount > 0
    conn.close()
    if not found:
        print(f"no account with email {email} — the member must "
              f"create the free account first (same email as "
              f"checkout), then re-run.")
        return 1
    print(f"trial recorded: {email} · {plan} · free until "
          f"{end.astimezone(appmod.DENVER):%A, %B %-d} · pro on")
    return 0


def reminder_run():
    now = datetime.now(timezone.utc)
    conn = appmod._db()
    rows = conn.execute(
        "SELECT id, email, pro, trial_end, trial_plan, "
        "trial_reminded FROM users WHERE trial_end IS NOT NULL "
        "AND trial_end != ''").fetchall()
    sent = dried = activated = 0
    for row in rows:
        user = dict(row)
        trial = appmod._trial_state(user)
        if trial is None:
            continue
        if trial["active"] and not user["pro"]:
            conn.execute("UPDATE users SET pro = 1 WHERE id = ?",
                         (user["id"],))
            conn.commit()
            activated += 1
            print(f"activated pro (trial safety net): {user['email']}")
        if user["trial_reminded"]:
            continue
        if not (trial["end"] - REMIND_WINDOW <= now < trial["end"]):
            continue
        if _smtp_configured():
            try:
                _send_reminder(user["email"], trial)
            except Exception as exc:
                print(f"reminder FAILED for {user['email']}: "
                      f"{exc.__class__.__name__} — left unmarked, "
                      f"will retry next run")
                continue
            conn.execute(
                "UPDATE users SET trial_reminded = 1 WHERE id = ?",
                (user["id"],))
            conn.commit()
            sent += 1
            print(f"reminder sent: {user['email']} "
                  f"(free week ends {trial['end_label']})")
        else:
            dried += 1
            print(f"DRY RUN (no SMTP configured) — would remind "
                  f"{user['email']}: free week ends "
                  f"{trial['end_label']}, then {trial['price']} "
                  f"starts unless cancelled. NOT marked reminded.")
    conn.close()
    print(f"done: {sent} reminder(s) sent, {dried} dry-run, "
          f"{activated} activation(s)")
    return 0


def main(argv):
    if len(argv) == 3 and argv[0] == "--mark-trial":
        return mark_trial(argv[1], argv[2])
    if argv:
        print(__doc__)
        return 2
    return reminder_run()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
