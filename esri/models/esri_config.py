import logging
from datetime import date

from odoo import models, fields, api

from .models import raise_if_transaction_broken

_logger = logging.getLogger(__name__)

# The first day the daily reports cover. Nothing dated before it is written,
# by the nightly jobs or by a later change to an old day; the one exception is
# an allocation in the Time Off Balance report, which grants days still being
# spent and so keeps its line whenever it began.
REPORTS_START = date(2026, 12, 1)


class EsriConfig(models.Model):
    _name = 'esri.config'
    _description = 'Esri HR Configurations'

    name = fields.Char(default='Esri HR Configurations', readonly=True)

    overtime_rate_before_sunset = fields.Float(
        string='Overtime Rate Before Sunset',
        default=1.35,
        required=True,
        help="Hourly rate applied before sunset",
    )
    overtime_rate_after_sunset = fields.Float(
        string='Overtime Rate After Sunset',
        default=1.70,
        required=True,
        help="Hourly rate applied after sunset",
    )
    saturday_first_rate = fields.Float(
        string='Saturday First Rate (1–3 hrs)',
        default=0.5,
        required=True,
        help="The first 4 hours are rounded up to half a day.",
    )
    saturday_second_rate = fields.Float(
        string='Saturday Second Rate (4–8 hrs)',
        default=1.0,
        required=True,
        help="The Second 4 hours are rounded up to a Full day.",
    )
    friday_rate = fields.Float(
        string='Friday Rate',
        default=2.0,
        required=True,
        help="The day is calculated as a decimal value Any hours recorded on public holidays or the first weekend day are multiplied by the number of days",
    )
    overtime_cutoff = fields.Float(
        string='Overtime Cutoff Time',
        default=19.0,
        required=True,
        help="The hours are calculated as a decimal value based on a 24-hour day The maximum time considered for overtime calculation and for calculate Actual Worked Hours",
    )

    max_worked_hours = fields.Float(
        string='Max Worked Hours',
        default=12.0,
        required=True,
        help="The hours are calculated as a decimal value based on a 24-hour day The maximum number of working hours that can be recorded for an employee per day, used in the Daily Report",
    )

    overtime_request_type_id = fields.Many2one(
        'hr.leave.type',
        string='Overtime Request Time Off Type',
        ondelete='set null',
        help="The time-off type used as an additional authorization for staff and office assistant",
    )


    annual_leave_type_id = fields.Many2one(
        'hr.leave.type',
        string='Annual Leave Time Off Type',
        ondelete='set null',
        help="The time-off type a deduction line is counted against on the Time Off Balance report, normally Regular Annual Leave",
    )

    monthly_permission_type_id = fields.Many2one(
        'hr.leave.type',
        string='Monthly Permission Time Off Type',
        ondelete='set null',
        help="The time-off type the Attendance report reads the monthly permission balance from. Without it that column reads zero",
    )

    # ─── Deduction rates (fraction of the daily work hours) ─────────────────

    company_day_hours = fields.Float(
        string='Company Day Hours',
        default=8.0,
        required=True,
        help="The number of daily hours used to calculate actual deductions",
    )
    deduction_quarter_rate = fields.Float(
        string='First Tier Deduction Rate (1–15 min)',
        default=0.25,
        required=True,
        help="The day is calculated as a decimal value The deduction rate applied to daily working hours for lateness or early check-out of 1–15 minutes. For example, 0.25 represents a quarter-day deduction",
    )
    deduction_half_rate = fields.Float(
        string='Second Tier Deduction Rate (16–59 min)',
        default=0.5,
        required=True,
        help="The day is calculated as a decimal value The deduction rate applied to daily working hours for lateness or early check-out of 16–59 minutes. For example, 0.5 represents a half-day deduction",
    )
    deduction_full_rate = fields.Float(
        string='Third Tier Deduction Rate (60 min or more)',
        default=1.0,
        required=True,
        help="The day is calculated as a decimal value The deduction rate applied to daily working hours for lateness or early check-out of 60 minutes or more. For example, 1.0 represents a full-day deduction",
    )
    absence_deduction_rate = fields.Float(
        string='Absence Deduction Rate',
        default=1.25,
        required=True,
        help="The day is calculated as a decimal value The deduction rate applied to daily working hours for unauthorized absence. For example, 1.25 represents a one-and-a-quarter-day deduction",
    )

    @api.model
    def covers_date(self, target_date):
        """
        True when a daily record may be written for target_date.

        The records run from REPORTS_START up to today. Before it the reports
        are not wanted, and a day that has not happened yet has nothing to
        report: an empty attendance there would read as a full day's absence
        and be charged for one.

        Every report asks this before creating a row, so that a change
        reaching outside that stretch refreshes a row already there and
        writes no new one. A day already recorded is never refused: the
        question is only whether to begin covering a new one.
        """
        if not target_date:
            return False
        return REPORTS_START <= target_date <= fields.Date.context_today(self)

    # The daily records and the column each one dates itself by.
    _DAILY_RECORD_TABLES = (
        ('attendance_report', 'date'),
        ('deduction',         'date'),
        ('daily_report',      'date'),
        ('hr_overtime',       'date'),
    )

    @api.model
    def _purge_out_of_range_records(self):
        """
        Clear out every daily record from outside the stretch the reports
        cover: anything dated before REPORTS_START, and anything dated after
        today. In the Time Off Balance report, which is a ledger and may run
        ahead of today, only time off and deductions before REPORTS_START go;
        allocations, the year-opening lines and Regular Annual time off stay
        whenever they began.

        Plain SQL, because deleting one of these through the ORM builds it
        again - that is how a stale figure is forced to be worked out afresh -
        and here the row is meant to go. Each table goes in its own savepoint,
        so one that cannot be read leaves the others done.
        """
        today = fields.Date.context_today(self)
        for table, column in self._DAILY_RECORD_TABLES:
            try:
                with self.env.cr.savepoint():
                    self.env.cr.execute(
                        f"DELETE FROM {table} WHERE {column} > %s OR {column} < %s",
                        (today, REPORTS_START))
            except Exception as exc:
                raise_if_transaction_broken(exc)
                _logger.warning("Could not clear the out of range rows of %s",
                                table, exc_info=True)
        try:
            with self.env.cr.savepoint():
                # Allocations, the year-opening lines and Regular Annual time
                # off are kept from any year: the annual balance needs them all.
                self.env.cr.execute(
                    "DELETE FROM time_off_balance "
                    "WHERE start_date < %s AND source IN ('time_off', 'deduction') "
                    "AND NOT (source = 'time_off' AND balance_kind = 'annual')",
                    (REPORTS_START,))
        except Exception as exc:
            raise_if_transaction_broken(exc)
            _logger.warning("Could not clear the early Time Off Balance lines",
                            exc_info=True)

    @api.model
    def get_config(self):
        config = self.search([], limit=1)
        if not config:
            config = self.create({})
        return config

    @api.model_create_multi
    def create(self, vals_list):
        existing = self.search([], limit=1)
        if existing:
            existing.write(vals_list[0] if vals_list else {})
            return existing
        return super().create(vals_list)

    def unlink(self):
        raise models.UserError("لا يمكن حذف إعدادات النظام.")
