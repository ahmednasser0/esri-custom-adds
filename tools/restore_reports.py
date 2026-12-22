# Rebuild the daily report rows for a stretch of past days.
#
# Run it from an Odoo shell on the database:
#
#     odoo-bin shell -d <database>
#     >>> exec(open('/home/odoo/src/user/tools/restore_reports.py').read())
#
# It is safe to run again: a day that already has its rows is worked out
# afresh, and a missing one is created. Each day is committed on its own, so a
# day that fails leaves the ones before it done.
#
# The server keeps running while this does, and both may write the same
# employee at the same moment. PostgreSQL then refuses one of them; the day is
# rolled back and tried again rather than stopping the whole run.
#
# The reports begin on REPORTS_START. To rebuild days before it, set START
# earlier: the start is moved for this shell session only. The next upgrade of
# the module clears rows before REPORTS_START again unless the code says the
# same date.

import time
from datetime import date, timedelta

from psycopg2 import OperationalError
from odoo.addons.esri.models import esri_config, time_off_balance

START = date(2026, 12, 1)
END = date.today() + timedelta(days=1)   # first day NOT rebuilt: up to today
ATTEMPTS = 5

if START < esri_config.REPORTS_START:
    esri_config.REPORTS_START = START
    time_off_balance.REPORTS_START = START


def run(label, step):
    for attempt in range(1, ATTEMPTS + 1):
        try:
            step()
            env.cr.commit()
            print("done", label)
            return True
        except OperationalError as exc:
            env.cr.rollback()
            env.invalidate_all()
            print("retry %s (%d/%d): %s" % (label, attempt, ATTEMPTS,
                                            str(exc).splitlines()[0]))
            time.sleep(2 * attempt)
    print("FAILED", label, "- run the script again later to finish it")
    return False


def one_day(day):
    def step():
        env['deduction']._create_deductions_for_date(day)
        env['hr.overtime']._create_overtime_for_date(day)
        env['daily.report']._create_daily_report_for_date(day)
        env['attendance.report']._create_reports_for_date(day)
    return step


env.cr.rollback()            # clear a transaction an earlier run left broken
failed = []
day = START
while day < END:
    if not run(str(day), one_day(day)):
        failed.append(day)
    day += timedelta(days=1)


def balance_lines():
    leaves = env['hr.leave'].sudo().search([
        ('request_date_from', '>=', START),
        ('request_date_from', '<', END),
    ])
    env['time.off.balance']._sync_records(leaves)


run("time off lines", balance_lines)
print("all done" if not failed else "finished with failed days: %s" % failed)
