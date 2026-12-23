import logging
from datetime import date, timedelta
from odoo import fields, models, api
from odoo.exceptions import UserError
from .models import HOUR_EPS, classify_day, employee_tz, local_hour, raise_if_transaction_broken

_logger = logging.getLogger(__name__)

# Statuses that freeze a deduction: it keeps its figures until it is reset to
# Draft by hand.
FROZEN_STATES = ('posted', 'warning')
WEEKDAYS   = {'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Sunday'}

LATE_GRACE_MINUTES  = 15   # gap <= this many minutes -> quarter day (free once/month)
LATE_HALF_DAY_LIMIT = 60   # gap under 60 minutes -> half day; a full hour -> whole day

# The gaps are built out of local hours (hour + minute / 60.0), so a shortfall
# that is exactly an hour on the clock can come out of the arithmetic as
# 60.00000000000011 minutes. Comparing that against a tier limit with a bare
# <= puts the day in the tier above: a whole day instead of a half one, for the
# same hour of absence. Every tier comparison is made with this tolerance.
MINUTE_EPS = HOUR_EPS * 60.0


class Deduction(models.Model):
    _name        = 'deduction'
    _description = 'Employee Daily Deduction'
    _inherit     = ['mail.thread', 'mail.activity.mixin',
                    'time.off.balance.source.mixin']
    _rec_name    = 'employee_id'
    _order       = 'date desc, employee_id'

    employee_id   = fields.Many2one('hr.employee', string='Employee', ondelete='cascade')
    date          = fields.Date(string='Date')
    employee_rule = fields.Selection(
        related='employee_id.employee_rule',
        string='Employee Rule',
        store=True,
        readonly=True,
    )
    deducted_days = fields.Float(
        string='Deducted Days',
        compute='_compute_checks', store=True,
        help="The day's deduction read in days rather than hours: the deducted hours divided by the Company Day Hours set in Esri Configurations",
    )
    description = fields.Char(
        string='Description',
        help="A note on why the deduction was made; it is carried across to the employee's Time Off Balance line",
    )
    work_entry = fields.Many2one(
        'hr.work.entry',
        string='Work Entry',
        help="Work Entries generated for Payroll.",
    )

    state = fields.Selection(
        [
            ('draft',    'Draft'),
            ('posted',   'Posted'),
            ('warning',  'Warning'),
            ('archived', 'Archived'),
        ],
        string='Status',
        default='draft',
        required=True,
    )

    # These three are computed AND stored. They are sourced from hr.attendance
    # and hr.leave through manual search() calls, which Odoo's dependency graph
    # cannot see, so _compute_checks only fires when employee_id / date change —
    # and those never change on an existing record. _ensure_record therefore
    # recomputes them explicitly, and it is called from every path that can
    # affect the result (attendance sync, leave approval, public holidays, cron).
    # Storing them makes the values searchable, groupable and cheap to read.
    core_check = fields.Float(
        string='Core Check',
        compute='_compute_checks',
        store=True,
        help="Uncovered time within the core period",
    )
    daily_check = fields.Float(
        string='Daily Check',
        compute='_compute_checks',
        store=True,
        help="The difference between full-day hours and Actual Worked Hours",
    )
    deduction = fields.Float(
        string='Deduction',
        compute='_compute_checks',
        store=True,
        help="Deduction: The higher of Core Check and Daily Check, calculated according to the Deduction Policy configured in the settings and No deductions apply on Public holidays",
    )

    # ─── Helpers ─────────────────────────────────────────────────────────────

    @api.model
    def _get_core_window(self, employee):
        cal        = employee.resource_calendar_id
        late_limit = cal.late_check_in_limit   if cal and cal.late_check_in_limit   else 11.0
        early_lim  = cal.early_check_out_limit if cal and cal.early_check_out_limit else 15.0
        return late_limit, early_lim

    @api.model
    def _covered_intervals(self, employee, target_date):
        """
        Attendance intervals + hour-based approved leave intervals (local
        hours). Day-based leaves (no explicit hours) are returned separately
        as a plain hour amount.
        """
        intervals = []

        atts = self.env['hr.attendance'].sudo().search([
            ('employee_id',     '=', employee.id),
            ('attendance_date', '=', target_date),
        ])
        tz = employee_tz(employee)
        for att in atts:
            if not att.check_in:
                continue
            start = local_hour(att.check_in, tz)
            end   = local_hour(att.check_out, tz) if att.check_out else 24.0
            if end > start:
                intervals.append((start, end))

        dayleave_hours = 0.0
        Overtime = self.env['hr.overtime']
        # Approved leaves cover the core window.
        leaves = Overtime._get_approved_leaves(employee, target_date)
        for leave in leaves:
            start = end = 0.0
            if getattr(leave, 'request_unit_hours', False):
                try:
                    start = float(getattr(leave, 'request_hour_from', 0) or 0)
                    end   = float(getattr(leave, 'request_hour_to',   0) or 0)
                except (TypeError, ValueError):
                    start = end = 0.0
            if end > start:
                intervals.append((start, end))
            else:
                dayleave_hours += Overtime._leave_day_hours(leave)

        return intervals, dayleave_hours
    @api.model
    def _uncovered_in_window(self, intervals, win_start, win_end):
        """Length of [win_start, win_end] not covered by the given intervals."""
        clipped = []
        for start, end in intervals:
            s, e = max(start, win_start), min(end, win_end)
            if e > s:
                clipped.append((s, e))
        clipped.sort()
        covered = 0.0
        cursor  = win_start
        for s, e in clipped:
            if e <= cursor:
                continue
            covered += e - max(s, cursor)
            cursor   = max(cursor, e)
        return max((win_end - win_start) - covered, 0.0)

    @api.model
    def _day_gap(self, employee, target_date):
        """(core_check, daily_check) for one employee/date."""
        cal = employee.resource_calendar_id
        hpd = cal.daily_work_hours if cal and cal.daily_work_hours else 8.0

        win_start, win_end = self._get_core_window(employee)
        intervals, dayleave_hours = self._covered_intervals(employee, target_date)

        core = self._uncovered_in_window(intervals, win_start, win_end)
        core = max(core - dayleave_hours, 0.0)

        actual = self.env['hr.overtime']._get_actual_worked_hours_for(employee, target_date)
        daily  = max(hpd - actual, 0.0)

        return core, daily

    @api.model
    def _grace_used_this_month(self, employee, target_date):
        """True if a small gap (1-15 min) already happened earlier this month."""
        cal = employee.resource_calendar_id
        day = target_date.replace(day=1)
        while day < target_date:
            if classify_day(cal, day.strftime('%A')) == 'weekday' and \
                    not self.env['hr.overtime']._is_public_holiday(day):
                core, daily = self._day_gap(employee, day)
                # Same tolerance as the tiering in _compute_checks, so the day
                # that spends the monthly grace is exactly the day the compute
                # would have put in the grace tier.
                gap_minutes = max(core, daily) * 60.0
                if MINUTE_EPS < gap_minutes <= LATE_GRACE_MINUTES + MINUTE_EPS:
                    return True
            day += timedelta(days=1)
        return False

    # ─── Compute ─────────────────────────────────────────────────────────────

    @api.depends('employee_id', 'date')
    def _compute_checks(self):
        cfg          = self.env['esri.config'].get_config()
        quarter_rate = cfg.deduction_quarter_rate  or 0.25
        half_rate    = cfg.deduction_half_rate     or 0.5
        full_rate    = cfg.deduction_full_rate     or 1.0
        absence_rate = cfg.absence_deduction_rate  or 1.25
        company_hours = cfg.company_day_hours      or 8.0
        Overtime     = self.env['hr.overtime']

        for rec in self:
            # The deduction is worked out into a local first and written to the
            # record once at the end, so that the days always follow the hours
            # however the day turns out.
            deduction = 0.0

            if not rec.employee_id or not rec.date:
                rec.core_check  = 0.0
                rec.daily_check = 0.0
                rec.deduction   = 0.0
                rec.deducted_days = 0.0
                continue

            cal = rec.employee_id.resource_calendar_id
            hpd = cal.daily_work_hours if cal and cal.daily_work_hours else 8.0

            core, daily = self._day_gap(rec.employee_id, rec.date)
            rec.core_check  = core
            rec.daily_check = daily

            day_kind = classify_day(cal, rec.date.strftime('%A'))

            # No deduction on weekends or public holidays
            if day_kind != 'weekday' or Overtime._is_public_holiday(rec.date):
                deduction = 0.0

            # Full absence -> one day and a quarter
            # (attendance policy is still evaluated against the employee's
            # own Working Schedule hpd; only the deducted AMOUNT uses the
            # company-wide Company Day Hours)
            elif daily >= hpd - HOUR_EPS:
                deduction = absence_rate * company_hours

            else:
                gap_minutes = max(core, daily) * 60.0
                if gap_minutes <= MINUTE_EPS:
                    deduction = 0.0
                elif gap_minutes <= LATE_GRACE_MINUTES + MINUTE_EPS:
                    if self._grace_used_this_month(rec.employee_id, rec.date):
                        deduction = quarter_rate * company_hours
                    else:
                        deduction = 0.0   # free once per month
                elif gap_minutes < LATE_HALF_DAY_LIMIT - MINUTE_EPS:
                    deduction = half_rate * company_hours
                else:
                    deduction = full_rate * company_hours

            rec.deduction = deduction
            # The same deduction read in days rather than hours: the hours are
            # a rate times the company's day, so dividing by that day gives the
            # rate back - a quarter, a half, a whole day, or a day and a
            # quarter for a full absence.
            rec.deducted_days = (deduction / company_hours) if company_hours else 0.0

    # ─── Daily record creation ───────────────────────────────────────────────

    _unique_employee_date_deduction = models.Constraint(
        'UNIQUE(employee_id, date)',
        'A deduction record already exists for this employee on this date.',
    )

    @api.model
    def _ensure_record(self, employee_id, target_date):
        """
        Create the (employee, date) record if it does not exist yet, refresh its
        stored checks, and send it back to Draft when the deduction changed.

        Nothing is frozen: a record is worked out again whenever the day it
        covers changes, however old that day is.
        """
        # A day from before the reports begin is left alone: a row already
        # there is still refreshed, but no new one is opened for it.
        if not self.env['esri.config'].covers_date(target_date):
            existing = self.sudo().search([
                ('employee_id', '=', employee_id),
                ('date',        '=', target_date),
            ], limit=1)
            if not existing:
                return self.sudo().browse()

        existing = self.sudo().search([
            ('employee_id', '=', employee_id),
            ('date',        '=', target_date),
        ], limit=1)

        if not existing:
            # create() computes the stored fields on its own.
            record = self.sudo().create({
                'employee_id': employee_id,
                'date':        target_date,
            })
            self._sync_report_rows(employee_id, target_date)
            return record

        # A posted deduction, or one given a warning, is frozen: it keeps the
        # figures it had, whatever happens to the day afterwards, until someone
        # resets it to Draft by hand. The day's other reports are still
        # refreshed.
        if existing.state in FROZEN_STATES:
            self._sync_report_rows(employee_id, target_date)
            return existing

        # Read the stored value first, then recompute over it. Calling the
        # compute directly is what refreshes a stored computed field whose real
        # sources (attendance, leaves) are outside its @api.depends.
        previous = existing.deduction or 0.0
        existing._compute_checks()

        # A changed value sends the record back to Draft, so a reviewer sees
        # that what was recorded no longer matches the attendance. Only an
        # actual change resets it — the daily cron and the public holiday resync
        # re-run _ensure_record over records that did not change, and those
        # must keep their status.
        if abs(previous - (existing.deduction or 0.0)) > HOUR_EPS:
            existing.state = 'draft'

        # The day's report rows read this deduction, so they are refreshed here
        # too - their crons only ever revisit yesterday and would not otherwise
        # catch a day whose deduction has just been worked out again, whether
        # that day is today or one long past.
        self._sync_report_rows(employee_id, target_date)

        return existing

    @api.model
    def _sync_report_rows(self, employee_id, target_date):
        """
        Refresh the day's report rows.

        A report is a view of the day, never the day itself. This runs inside
        whatever saved the attendance, approved the leave or computed the
        payslip, so a report that cannot be written must not bring that down
        with it: each one goes in its own savepoint and a failure is logged and
        left there. The row stays stale; the day's real work goes through.
        """
        for model in ('attendance.report',):
            try:
                # The savepoint matters: a failed query aborts the whole
                # transaction, so catching the error without rolling back to
                # here would only move the failure to the next statement.
                with self.env.cr.savepoint():
                    self.env[model]._ensure_record(employee_id, target_date)
            except Exception as exc:
                raise_if_transaction_broken(exc)
                _logger.warning(
                    "Could not refresh %s for employee %s on %s; the row is "
                    "left as it was", model, employee_id, target_date,
                    exc_info=True,
                )

        # The day's line in the Time Off Balance report. A deduction worked
        # out again to the same figure is not written, so nothing else would
        # tell the report - and its line only appears once the day is over,
        # which is when the nightly job comes back to it.
        try:
            with self.env.cr.savepoint():
                record = self.sudo().search([
                    ('employee_id', '=', employee_id),
                    ('date',        '=', target_date),
                ], limit=1)
                if record:
                    self.env['time.off.balance'].sudo()._sync_records(record)
        except Exception as exc:
            raise_if_transaction_broken(exc)
            _logger.warning(
                "Could not refresh the Time Off Balance line for employee %s "
                "on %s; the line is left as it was", employee_id, target_date,
                exc_info=True,
            )

    @api.model
    def _create_deductions_for_date(self, target_date):
        employees = self.env['hr.employee'].sudo().search([('active', '=', True)])
        for emp in employees:
            self._ensure_record(emp.id, target_date)

    @api.model
    def _cron_create_daily_deductions(self):
        self._create_deductions_for_date(date.today() - timedelta(days=1))

    def unlink(self):
        """
        Deleting a deduction recalculates it rather than destroying the day.

        The attendance stays where it is. The record is dropped and rebuilt from
        whatever the attendance and the Working Schedule say now, so deleting it
        is how a stale figure is forced to be worked out again.
        """
        days = {
            (rec.employee_id.id, rec.date)
            for rec in self
            if rec.employee_id and rec.date
        }

        res = super().unlink()

        for employee_id, day in days:
            self._ensure_record(employee_id, day)
        return res

    @api.model
    def _recompute_deducted_days(self):
        """
        Work Deducted Days out again on every record.

        The column used to be filled by hand and was left at zero almost
        everywhere; it now follows the deducted hours. A stored column keeps
        whatever it was last given, and Odoo does not revisit rows that already
        have one, so without this the old zeros would stand.
        """
        try:
            # Posted and warned deductions keep the figures they had.
            rows = self.sudo().search([('state', 'not in', FROZEN_STATES)])
            if rows:
                self.env.add_to_compute(self._fields['deducted_days'], rows)
                rows.flush_recordset()
        except Exception as exc:
            raise_if_transaction_broken(exc)
            _logger.warning("Could not work the Deducted Days column out again",
                            exc_info=True)

    @api.model
    def _migrate_dropped_states(self):
        """
        Bring back any record left on a status that no longer exists.

        A row still carrying one would show an empty status and refuse to save,
        so it returns to Draft. Plain
        SQL because the ORM will not write a value the selection no longer has,
        nor read one back without complaining.
        """
        self.env.cr.execute(
            "UPDATE deduction SET state = 'draft' "
            "WHERE state IS NULL OR state NOT IN ('draft', 'posted', 'warning', 'archived')"
        )

    # ─── Status bar transitions ───────────────────────────────────────────────

    def action_post(self):
        self.write({'state': 'posted'})

    def action_warning(self):
        self.write({'state': 'warning'})

    def action_set_to_draft(self):
        """Back to Draft, and worked out again at once from the day as it
        stands now, since a posted deduction stopped following it."""
        self.write({'state': 'draft'})
        for rec in self:
            if rec.employee_id and rec.date:
                self._ensure_record(rec.employee_id.id, rec.date)

    def action_archive_record(self):
        self.write({'state': 'archived'})

    # ─── Placeholder actions (logic to be filled in later) ─────────────────

    def action_run_post_deduction(self):
        pass

    def action_run_work_entry(self):
        pass
