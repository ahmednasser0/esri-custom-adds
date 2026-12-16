import logging
from datetime import date, timedelta
from odoo import fields, models, api
from .models import classify_day, employee_tz, local_hour as _local_hour_with_seconds

_logger = logging.getLogger(__name__)


def local_hour(value, tz):
    """
    The local hour of a datetime, with its seconds dropped.

    The report reads the day by the minute: a check-in at 10:16:40 is 10:16
    and a check-out at 18:16:10 is 18:16, so two punches eight hours apart on
    the clock make eight hours, not half a minute less. Only this report reads
    it this way; the deduction and the overtime keep their own reading.
    """
    hour = _local_hour_with_seconds(value, tz)
    if not hour:
        return hour
    return int(hour * 60 + 1e-9) / 60.0


class AttendanceReport(models.Model):
    _name        = 'attendance.report'
    _description = 'Employee Attendance Report'
    _rec_name    = 'employee_id'
    _order       = 'date desc, employee_id'

    employee_id = fields.Many2one(
        'hr.employee', string='Employee', required=True, ondelete='cascade',
    )
    employee_code = fields.Char(
        string='Employee ID',
        related='employee_id.barcode',
        store=True,
        readonly=True,
        help="The employee's badge id, taken from the Barcode field on the employee",
    )
    date = fields.Date(string='Date', required=True)
    department_id = fields.Many2one(
        'hr.department',
        string='Department',
        related='employee_id.department_id',
        store=True,
        readonly=True,
    )

    # Computed AND stored. The sources - attendance, leaves, the deduction and
    # the holiday calendar - are reached by search() and so are invisible to
    # the dependency graph; _ensure_record calls the compute directly, and runs
    # on every path that can change the day.
    check_in = fields.Float(
        string='Check-in',
        compute='_compute_values', store=True,
        aggregator=False,
        help="The earliest check-in of the day on the employee's own clock, from the attendance alone",
    )
    check_out = fields.Float(
        string='Check-out',
        compute='_compute_values', store=True,
        aggregator=False,
        help="The latest check-out of the day on the employee's own clock, from the attendance alone",
    )
    first_check_in = fields.Float(
        string='First Activity',
        compute='_compute_values', store=True,
        aggregator=False,
        help="The first the day starts, on the employee's own clock: the earliest check-in, or the hour his approved time off begins when that comes first",
    )
    last_check_out = fields.Float(
        string='Last Activity',
        compute='_compute_values', store=True,
        aggregator=False,
        help="The last the day runs to, on the employee's own clock: the latest check-out, or the hour his approved time off ends when that comes later",
    )
    late_minutes = fields.Float(
        string='Late',
        compute='_compute_values', store=True,
        aggregator=False,
        help="How far the day's First Activity fell past the Late Check-in Limit on the employee's Working Schedule, or zero when it did not",
    )
    early_leave_minutes = fields.Float(
        string='Early Leave',
        compute='_compute_values', store=True,
        aggregator=False,
        help="The day's work hours less the time between the First Activity and the Last Activity and less the lateness: what is missing from the end of the day rather than the start of it",
    )
    leave_ids = fields.Many2many(
        'hr.leave',
        string='Time Off',
        compute='_compute_leave_ids',
        help="The employee's time off covering this day, whatever its status",
    )
    attendance_hours = fields.Float(
        string='Attendance Hours',
        compute='_compute_values', store=True,
        help="The time the employee was actually clocked in for: the latest check-out, counted no later than the Last Check-out Time on the Working Schedule, less the earliest check-in, with no time off in it",
    )
    activities_hours = fields.Float(
        string='Activities Hours',
        compute='_compute_values', store=True,
        help="The hours of approved time off covering this day, added up",
    )
    total_recorded_hours = fields.Float(
        string='Total Recorded Hours',
        compute='_compute_values', store=True,
        help="The Attendance Hours and the Activities Hours together: everything the day has on record",
    )
    difference = fields.Float(
        string='Difference',
        compute='_compute_values', store=True,
        aggregator=False,
        help="The day's work hours less the Total Recorded Hours: what the day is short. A day recorded past its hours reads zero",
    )
    difference_details = fields.Text(
        string='Difference Details',
        compute='_compute_values', store=True,
        help="The stretches of the day the Difference is made of, by clock time: the lateness before the day started, any gap left uncovered inside it, and what it still owed when it ended. Reads No difference when nothing is missing",
    )
    deduction_state = fields.Selection(
        [
            ('draft',    'Draft'),
            ('archived', 'Archived'),
        ],
        string='Deduction Status',
        compute='_compute_values', store=True,
        help="The status of this day's deduction record, where there is one",
    )
    daily_check = fields.Float(
        string='Daily Check',
        compute='_compute_values', store=True,
        aggregator=False,
        help="The hours missing from a full day",
    )
    deduction = fields.Float(
        string='Deduction',
        compute='_compute_values', store=True,
        help="The deduction recorded against this day, in hours",
    )
    monthly_permission = fields.Float(
        string='Permission Balance',
        compute='_compute_values', store=True,
        help="What is left of the employee's Monthly Permission for this day's month, in hours: the month's allocation less the permission taken in that month up to and including this day",
    )
    time_off_balance = fields.Float(
        string='Time Off Balance',
        compute='_compute_time_off_balance',
        aggregator=False,
        digits=(16, 2),
        help="What is left of the employee's Regular Annual leave at the end of this day, in days: the Days of every Regular Annual line in the Time Off Balance report up to and including it, allocations in and time off and deductions out",
    )
    comment = fields.Selection(
        [
            ('working_day',    'Working Day'),
            ('weekend',        'Weekend'),
            ('public_holiday', 'Public Holiday'),
        ],
        string='Comment',
        compute='_compute_values', store=True,
        help="What kind of day this is",
    )

    _unique_employee_date_attendance_report = models.Constraint(
        'UNIQUE(employee_id, date)',
        'An attendance report already exists for this employee on this date.',
    )

    # ─── Helpers ─────────────────────────────────────────────────────────────

    @api.model
    def _punch_bounds(self, employee, target_date):
        """
        The earliest check-in and the latest check-out of the day, as local
        hours, from the attendance alone. Nothing but the clock: no time off.
        """
        atts = self.env['hr.attendance'].sudo().search([
            ('employee_id',     '=', employee.id),
            ('attendance_date', '=', target_date),
        ])
        tz = employee_tz(employee)

        first_in, last_out = 0.0, 0.0
        for att in atts:
            if att.check_in:
                hour = local_hour(att.check_in, tz)
                first_in = hour if not first_in else min(first_in, hour)
            if att.check_out:
                last_out = max(last_out, local_hour(att.check_out, tz))
        return first_in, last_out

    @api.model
    def _leave_intervals(self, employee, target_date):
        """
        The hours each of the day's approved leaves runs between, as local
        hours on the employee's own clock, as a list of (from, to).

        Every approved leave covering the day counts, the Overtime Request
        type included: the day is being described here, not paid for. A leave
        still waiting for approval, or refused, is not the employee's day and
        does not count.

        A leave booked by the hour says its hours itself. One booked by the
        day carries them on its own start and end, so those are read and used
        for every day it covers - a leave that runs 9:00 to 17:00 is eight
        hours on each of its days, not twenty-four on the ones in the middle.

        This is the one place the day's time off is read. The First Check-in,
        the Last Check-out and the Activities Hours all come from it, so they
        can never tell different stories about the same leave.
        """
        leaves = self.env['hr.leave'].sudo().search([
            ('employee_id',       '=',  employee.id),
            ('request_date_from', '<=', target_date),
            ('request_date_to',   '>=', target_date),
            ('state',             '=',  'validate'),
        ])
        if not leaves:
            return []

        tz = employee_tz(employee)
        intervals = []
        for leave in leaves:
            hour_from = hour_to = 0.0

            if getattr(leave, 'request_unit_hours', False):
                try:
                    hour_from = float(leave.request_hour_from or 0.0)
                    hour_to   = float(leave.request_hour_to   or 0.0)
                except (TypeError, ValueError):
                    hour_from = hour_to = 0.0

            if hour_to <= hour_from and leave.date_from and leave.date_to:
                hour_from = local_hour(leave.date_from, tz)
                hour_to   = local_hour(leave.date_to,   tz)

            if hour_to > hour_from:
                intervals.append((hour_from, hour_to))
        return intervals

    @api.model
    def _leave_bounds(self, employee, target_date):
        """The first hour the day's time off starts and the last it runs to."""
        intervals = self._leave_intervals(employee, target_date)
        if not intervals:
            return 0.0, 0.0
        return min(i[0] for i in intervals), max(i[1] for i in intervals)

    @api.model
    def _attendance_bounds(self, employee, target_date):
        """
        The first the day starts and the last it runs to, as local hours.

        The attendance and the approved time off are read together: a day that
        begins with a morning's leave and is attended afterwards starts at the
        leave, and one attended first and left on leave runs to the end of the
        leave. Either side on its own answers for the whole day when it is the
        only one there.
        """
        first_in, last_out = self._punch_bounds(employee, target_date)
        leave_from, leave_to = self._leave_bounds(employee, target_date)
        if leave_from:
            first_in = leave_from if not first_in else min(first_in, leave_from)
        if leave_to:
            last_out = max(last_out, leave_to)

        return first_in, last_out

    @staticmethod
    def _to_minute(hours):
        """
        A number of hours rounded to the nearest whole minute.

        Punches carry seconds, so a day clocked in at 10:16:40 and out at
        18:16:10 comes out half a minute short of eight hours. On screen that
        reads 00:00, yet a figure stored that way still counts as a shortfall,
        and the Difference Details would explain a lateness or an early leave
        of nothing. Rounded here the way the screen rounds, a figure under half
        a minute is simply none.
        """
        return round((hours or 0.0) * 60.0) / 60.0

    @staticmethod
    def _hhmm(hours):
        """A number of hours as H:MM, the way the float_time widget shows it."""
        minutes = int(round((hours or 0.0) * 60))
        return '%d:%02d' % (minutes // 60, minutes % 60)

    @api.model
    def _difference_details(self, rec, cal, punch_in, punch_out, counted_out):
        """
        The clock times the row's Difference is made of, one stretch a line,
        or 'No difference' when the day is short of nothing.

        The missing time is placed where it fell, in this order, until the
        whole Difference is accounted for:

        - Late: from the Late Check-in Limit to when the day started, when it
          started after it;
        - Gap: each stretch inside the day that neither the attendance nor an
          approved time off covered;
        - Early Leave: whatever is still owed, from when the day ended onwards.

        The stretches always add up to the Difference itself.
        """
        remaining = rec.difference or 0.0
        if remaining <= 0.0:
            return 'No difference'

        fmt = self._hhmm
        lines = []

        covered = []
        if punch_in and punch_out:
            covered.append((punch_in, max(counted_out, punch_in)))
        covered += self._leave_intervals(rec.employee_id, rec.date)
        covered = sorted(i for i in covered if i[1] > i[0])

        if not covered:
            return 'No attendance or time off recorded = %s' % fmt(remaining)

        # Join the stretches that touch or overlap, so only real gaps remain.
        merged = [list(covered[0])]
        for start, end in covered[1:]:
            if start <= merged[-1][1]:
                merged[-1][1] = max(merged[-1][1], end)
            else:
                merged.append([start, end])

        def take(label, start, amount):
            nonlocal remaining
            amount = min(amount, remaining)
            if amount <= 0.0:
                return
            lines.append('%s: %s → %s = %s' % (
                label, fmt(start), fmt(start + amount), fmt(amount)))
            remaining -= amount

        day_start = merged[0][0]
        limit = cal.late_check_in_limit if cal and cal.late_check_in_limit else 11.0
        if day_start > limit:
            take('Late', limit, day_start - limit)

        for (_s, end), (start, _e) in zip(merged, merged[1:]):
            take('Gap', end, start - end)

        take('Early Leave', merged[-1][1], remaining)

        return '\n'.join(lines) or False

    @api.model
    def _day_kind(self, employee, target_date):
        if self.env['hr.overtime']._is_public_holiday(target_date):
            return 'public_holiday'
        cal = employee.resource_calendar_id
        if classify_day(cal, target_date.strftime('%A')) != 'weekday':
            return 'weekend'
        return 'working_day'

    @api.model
    def _late_and_early(self, employee, first_check_in, last_check_out):
        """
        (late, early_leave) for the day, both in hours.

        Late is how far the day's start fell past the Late Check-in Limit on
        the employee's Working Schedule, and nothing at all when it did not.

        Early leave is what the day still owes once the time between its start
        and its end, and the lateness, are taken off the full working day: the
        shortfall at the end of the day rather than at the start.

        Neither goes below zero. A day that started early is not a day owed
        back, and a day that ran over is not a day left early.
        """
        cal = employee.resource_calendar_id
        late_limit = cal.late_check_in_limit if cal and cal.late_check_in_limit else 11.0
        hpd        = cal.daily_work_hours    if cal and cal.daily_work_hours    else 8.0

        late = max(first_check_in - late_limit, 0.0) if first_check_in else 0.0

        span = last_check_out - first_check_in
        if span < 0.0:
            span = 0.0
        early = max(hpd - span - late, 0.0)
        return self._to_minute(late), self._to_minute(early)

    @api.model
    def _deduction_figures(self, employee, target_date):
        """(daily_check, deduction, state) from the day's deduction record."""
        record = self.env['deduction'].sudo().search([
            ('employee_id', '=', employee.id),
            ('date',        '=', target_date),
        ], limit=1)
        if not record:
            return 0.0, 0.0, False
        return record.daily_check or 0.0, record.deduction or 0.0, record.state or False

    @api.model
    def _activities_hours(self, employee, target_date):
        """
        The hours of approved time off covering the day, added up: each leave
        measured from where it starts to where it ends, the same reading the
        First Check-in and the Last Check-out are taken from.
        """
        return sum(end - start
                   for start, end in self._leave_intervals(employee, target_date))

    @api.model
    def _hours_per_day(self, employee):
        cal = employee.resource_calendar_id
        for value in (getattr(cal, 'hours_per_day', 0.0),
                      getattr(cal, 'daily_work_hours', 0.0)):
            if value:
                return value
        return 8.0

    @api.model
    def _allocation_hours(self, allocation, employee):
        """One allocation expressed in hours."""
        hours = getattr(allocation, 'number_of_hours_display', 0.0) or 0.0
        if hours:
            return hours
        return (allocation.number_of_days or 0.0) * self._hours_per_day(employee)

    @api.model
    def _monthly_permission_type(self):
        """
        The Monthly Permission leave type: the one set in Esri Configurations,
        or failing that the leave type named Monthly Permission.
        """
        leave_type = self.env['esri.config'].sudo().get_config().monthly_permission_type_id
        if leave_type:
            return leave_type
        return self.env['hr.leave.type'].sudo().search(
            [('name', 'ilike', 'monthly permission')], limit=1)

    @api.model
    def _monthly_permission_hours(self, employee, leave_type, target_date):
        """
        What is left of the employee's Monthly Permission for target_date's
        month, as it stands at the end of target_date, in hours.

        The allocation is the one granted for that month: every approved
        allocation of the type whose period reaches into the month. What is
        taken is the approved permission used in that month alone, from its
        first day up to target_date, so a month never pays for the one before
        it. Never less than nothing.
        """
        if not leave_type:
            return 0.0

        month_start = target_date.replace(day=1)
        month_end   = (month_start + timedelta(days=32)).replace(day=1) - timedelta(days=1)

        allocations = self.env['hr.leave.allocation'].sudo().search([
            ('employee_id',       '=', employee.id),
            ('holiday_status_id', '=', leave_type.id),
            ('state',             '=', 'validate'),
            ('date_from',        '<=', month_end),
            '|', ('date_to', '=', False), ('date_to', '>=', month_start),
        ])
        allocated = sum(self._allocation_hours(a, employee) for a in allocations)

        leaves = self.env['hr.leave'].sudo().search([
            ('employee_id',        '=', employee.id),
            ('holiday_status_id',  '=', leave_type.id),
            ('state',              '=', 'validate'),
            ('request_date_from', '>=', month_start),
            ('request_date_from', '<=', target_date),
        ])
        taken = sum(l.number_of_hours or 0.0 for l in leaves)

        return max(allocated - taken, 0.0)

    @api.model
    def _balance_hours(self, employee, leave_type, target_date):
        """
        What is left of leave_type for employee on target_date, in hours:
        everything allocated and running on that day, less everything already
        taken by then, and never less than nothing.
        """
        if not leave_type:
            return 0.0

        allocations = self.env['hr.leave.allocation'].sudo().search([
            ('employee_id',       '=', employee.id),
            ('holiday_status_id', '=', leave_type.id),
            ('state',             '=', 'validate'),
            ('date_from',        '<=', target_date),
            '|', ('date_to', '=', False), ('date_to', '>=', target_date),
        ])
        allocated = sum(self._allocation_hours(a, employee) for a in allocations)

        # A leave counts from the day it starts; one still running on
        # target_date is counted in full, the way the balance on the Time Off
        # screen already reads it.
        leaves = self.env['hr.leave'].sudo().search([
            ('employee_id',        '=', employee.id),
            ('holiday_status_id',  '=', leave_type.id),
            ('state',              '=', 'validate'),
            ('request_date_from', '<=', target_date),
        ])
        taken = sum(l.number_of_hours or 0.0 for l in leaves)

        # A balance taken past what was allocated has nothing left in it, so it
        # reads empty rather than going below zero.
        return max(allocated - taken, 0.0)

    # ─── Compute ─────────────────────────────────────────────────────────────

    @api.model
    def _annual_leave_type(self):
        """
        The Regular Annual leave type the balance column follows.

        The Annual Leave Time Off Type in Esri Configurations when it is set,
        which is also the type every deduction is counted against; failing
        that, the leave type named Regular Annual.
        """
        leave_type = self.env['esri.config'].sudo().get_config().annual_leave_type_id
        if leave_type:
            return leave_type
        return self.env['hr.leave.type'].sudo().search(
            [('name', 'ilike', 'regular annual')], limit=1)

    @api.depends('employee_id', 'date')
    def _compute_time_off_balance(self):
        """
        The running balance of the Time Off Balance report on each row's day.

        Not stored on purpose. A leave approved today for a day last week moves
        the balance of every row after it, and a stored figure would only be
        put right on the day the change landed on. Worked out when it is read,
        it is always the report's own sum.

        One search covers every row on the screen: the lines of all their
        employees up to the latest of their days, then added up per row in
        Python, rather than a query for each row.
        """
        rows = self.filtered(lambda r: r.employee_id and r.date)
        (self - rows).time_off_balance = 0.0
        if not rows:
            return

        leave_type = self._annual_leave_type()
        if not leave_type:
            rows.time_off_balance = 0.0
            return

        last_day = max(rows.mapped('date'))
        lines = self.env['time.off.balance'].sudo().search_read(
            [
                ('employee_id',   'in', rows.employee_id.ids),
                ('leave_type_id', '=',  leave_type.id),
                ('start_date',    '<',  fields.Datetime.to_datetime(last_day + timedelta(days=1))),
            ],
            ['employee_id', 'start_date', 'day_movement'],
        )

        by_employee = {}
        for line in lines:
            if not line['start_date']:
                continue
            by_employee.setdefault(line['employee_id'][0], []).append(
                (line['start_date'].date(), line['day_movement'] or 0.0))

        for rec in rows:
            rec.time_off_balance = sum(
                days for day, days in by_employee.get(rec.employee_id.id, ())
                if day <= rec.date
            )

    @api.depends('employee_id', 'date')
    def _compute_leave_ids(self):
        Leave = self.env['hr.leave'].sudo()
        for rec in self:
            if not rec.employee_id or not rec.date:
                rec.leave_ids = False
                continue
            rec.leave_ids = Leave.search([
                ('employee_id',       '=',  rec.employee_id.id),
                ('request_date_from', '<=', rec.date),
                ('request_date_to',   '>=', rec.date),
            ])

    @api.depends('employee_id', 'date')
    def _compute_values(self):
        permission_type = self._monthly_permission_type()

        for rec in self:
            if not rec.employee_id or not rec.date:
                rec.check_in = rec.check_out = 0.0
                rec.first_check_in = rec.last_check_out = 0.0
                rec.daily_check = rec.deduction = 0.0
                rec.attendance_hours = rec.activities_hours = 0.0
                rec.total_recorded_hours = rec.difference = 0.0
                rec.difference_details = False
                rec.deduction_state = False
                rec.monthly_permission = 0.0
                rec.late_minutes = rec.early_leave_minutes = 0.0
                rec.comment = False
                continue

            employee, day = rec.employee_id, rec.date

            rec.first_check_in, rec.last_check_out = self._attendance_bounds(employee, day)

            (rec.daily_check, rec.deduction,
             rec.deduction_state) = self._deduction_figures(employee, day)

            cal = employee.resource_calendar_id
            hpd = cal.daily_work_hours if cal and cal.daily_work_hours else 8.0

            punch_in, punch_out = self._punch_bounds(employee, day)
            rec.check_in, rec.check_out = punch_in, punch_out
            # The attendance is counted up to the Last Check-out Time on the
            # Working Schedule and no further: time on the clock after it is
            # not part of the working day this column measures.
            counted_out = punch_out
            if cal and cal.last_check_out:
                counted_out = min(counted_out, cal.last_check_out)
            rec.attendance_hours = (max(counted_out - punch_in, 0.0)
                                    if punch_in and punch_out else 0.0)
            rec.activities_hours = self._activities_hours(employee, day)
            rec.total_recorded_hours = rec.attendance_hours + rec.activities_hours
            # A day recorded past its hours owes nothing, so the difference
            # stops at zero rather than turning into time in hand.
            rec.difference = self._to_minute(max(hpd - rec.total_recorded_hours, 0.0))

            rec.monthly_permission = self._monthly_permission_hours(employee, permission_type, day)
            rec.late_minutes, rec.early_leave_minutes = self._late_and_early(
                employee, rec.first_check_in, rec.last_check_out)
            rec.comment = self._day_kind(employee, day)

            # A weekend or a public holiday is not a working day, so nothing
            # can be missing from it: no shortfall, and nobody left it early.
            if rec.comment != 'working_day':
                rec.difference = 0.0
                rec.early_leave_minutes = 0.0

            rec.difference_details = self._difference_details(
                rec, cal, punch_in, punch_out, counted_out)

    # ─── Daily record creation ───────────────────────────────────────────────

    @api.model
    def _ensure_record(self, employee_id, target_date):
        """Create the (employee, date) row, or refresh the one already there."""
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
            return self.sudo().create({
                'employee_id': employee_id,
                'date':        target_date,
            })

        existing._compute_values()
        return existing

    @api.model
    def _create_reports_for_date(self, target_date):
        employees = self.env['hr.employee'].sudo().search([('active', '=', True)])
        for emp in employees:
            self._ensure_record(emp.id, target_date)

    @api.model
    def _cron_create_reports(self):
        self._create_reports_for_date(date.today() - timedelta(days=1))

    @api.model
    def _recompute_day_figures(self):
        """
        Work the day's figures out again on every row.

        A stored column keeps whatever it was last given, and Odoo only fills
        one it has just added. Every column here has been worked out under a
        rule that has since changed, on a database that may already carry an
        earlier version of it, so they are all asked for again rather than
        guessed at.
        """
        try:
            rows = self.sudo().search([])
            if not rows:
                return
            for name in ('check_in', 'check_out',
                         'first_check_in', 'last_check_out',
                         'late_minutes', 'early_leave_minutes',
                         'attendance_hours', 'activities_hours',
                         'total_recorded_hours', 'difference',
                         'deduction_state', 'monthly_permission',
                         'difference_details'):
                self.env.add_to_compute(self._fields[name], rows)
            rows.flush_recordset()
        except Exception:
            _logger.warning("Could not work the Attendance report's day "
                            "figures out again", exc_info=True)

    @api.model
    def _refresh_employee_codes(self):
        """
        Work the Employee ID out again on every row.

        The column used to be filled by a compute that went looking through
        several identifier fields; it now simply follows the employee's
        barcode. A stored column keeps whatever it was last given, so rows
        written under the old rule would otherwise keep showing it.
        """
        try:
            rows = self.sudo().search([])
            if rows:
                self.env.add_to_compute(self._fields['employee_code'], rows)
                rows.flush_recordset()
        except Exception:
            _logger.warning("Could not refresh the Employee ID column",
                            exc_info=True)

    @api.model
    def _attach_to_employees_app(self):
        """
        Move the report's parent menu into the Employees app.

        The app is looked up rather than named in the xml: a menu id that has
        moved between Odoo versions stops the module loading, so the menu is
        declared on its own and placed here, and anything that goes wrong
        leaves it where it was instead of failing the upgrade.
        """
        try:
            menu = self.env.ref('esri.menu_esri_attendance_reports', raise_if_not_found=False)
            root = self.env.ref('hr.menu_hr_root', raise_if_not_found=False)
            if not root:
                # Fall back to the app menu by name.
                root = self.env['ir.ui.menu'].sudo().search([
                    ('parent_id', '=', False),
                    ('name', '=', 'Employees'),
                ], limit=1)
            if menu and root and menu.parent_id.id != root.id:
                menu.sudo().parent_id = root.id
        except Exception:
            _logger.warning("Could not move the Attendance Report menu into the "
                            "Employees app; it stays where it was declared",
                            exc_info=True)

    def unlink(self):
        """Deleting a row rebuilds it, the way the other daily records do."""
        days = {
            (rec.employee_id.id, rec.date)
            for rec in self
            if rec.employee_id and rec.date
        }
        res = super().unlink()
        for employee_id, day in days:
            self._ensure_record(employee_id, day)
        return res
