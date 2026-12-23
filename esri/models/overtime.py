from datetime import date, datetime, time, timedelta
from odoo import fields, models, api
from odoo.exceptions import UserError
from .models import HOUR_EPS, classify_day, employee_tz, local_hour

WEEKDAYS = {'Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Sunday'}


class Overtime(models.Model):
    _name        = 'hr.overtime'
    _description = 'Employee Daily Overtime'
    _inherit     = ['mail.thread', 'mail.activity.mixin']
    _rec_name    = 'employee_id'
    _order       = 'date desc, employee_id'

    employee_id    = fields.Many2one('hr.employee', string='Employee', required=True)
    date           = fields.Date(string='Date', required=True)
    overtime_hours = fields.Float(string='Raw Overtime Hours', digits=(16, 2))
    employee_rule  = fields.Selection(
        related='employee_id.employee_rule',
        string='Employee Rule',
        store=True,
        readonly=True,
    )

    state = fields.Selection(
        [
            ('draft',    'Draft'),
            ('posted',   'Posted'),
            ('archived', 'Archived'),
        ],
        string='Status',
        default='draft',
        required=True,
    )

    # Filled in by code later, not by hand: write() turns away anything that is
    # not an internal call, so these stay read only on the form.
    posted_hours = fields.Float(
        string='Posted Hours',
        readonly=True,
        copy=False,
        help="The overtime hours carried over to payroll",
    )
    related_overtime_request_id = fields.Many2one(
        'hr.leave',
        string='Related Overtime Request',
        ondelete='set null',
        readonly=True,
        copy=False,
        help="The approved Overtime Request the hours of this record were earned against",
    )
    work_entry = fields.Many2one(
        'hr.work.entry',
        string='Work Entry',
        ondelete='set null',
        readonly=True,
        copy=False,
        help="Work Entries generated for Payroll.",
    )

    overtime_hours_before_sunset = fields.Float(
        string='Overtime Hours Before Sunset',
        compute='_compute_overtime_split',
        store=True,
    )
    overtime_hours_after_sunset = fields.Float(
        string='Overtime Hours After Sunset',
        compute='_compute_overtime_split',
        store=True,
    )
    weighted_overtime_before_sunset = fields.Float(
        string='Weighted Overtime Before Sunset',
        compute='_compute_weighted_overtime',
        store=True,
    )
    weighted_overtime_after_sunset = fields.Float(
        string='Weighted Overtime After Sunset',
        compute='_compute_weighted_overtime',
        store=True,
    )
    total_overtime_hours = fields.Float(
        string='Total Weighted Overtime',
        compute='_compute_total_overtime',
        store=True,
    )
    all_worked_hours = fields.Float(
        string='All Worked Hours',
        compute='_compute_all_worked_hours',
        store=True,
    )
    overtime_start_time = fields.Float(
        string='Overtime Start Time',
        compute='_compute_overtime_start_time',
        store=True,
        help="الوقت اللى بيبدأ منه احتساب الـ overtime فى اليوم ده: "
             "وقت الحضور الفعلى + (ساعات اليوم الكامل - ساعات الإجازة المعتمدة).",
    )
    worked_overtime = fields.Float(
        string='Worked Overtime',
        compute='_compute_worked_overtime',
        store=True,
        help="الوقت ما بين Overtime Start Time والـ Effective Check-Out "
             "(آخر انصراف بحد أقصى الـ Overtime Cutoff).",
    )

    def _get_attendance(self, rec):
        return self.env['hr.attendance'].sudo().search([
            ('employee_id',     '=', rec.employee_id.id),
            ('attendance_date', '=', rec.date),
        ], limit=1)

    def _is_office_boy(self, rec):
        return (rec.employee_id.employee_rule or '') == 'office_boy'

    @api.depends('employee_id', 'date', 'overtime_hours',
                 'overtime_start_time', 'worked_overtime')
    def _compute_overtime_split(self):
        for rec in self:
            # Weekend-first/second days use a flat rate — no before/after
            # sunset split. Exception: office boy on the weekend-second day
            # who worked MORE than a full day — the excess hours are split
            # before/after sunset.
            cal      = rec.employee_id.resource_calendar_id if rec.employee_id else False
            day_kind = classify_day(cal, rec.date.strftime('%A')) if rec.date else 'weekday'
            if rec.date and self._is_public_holiday(rec.date):
                day_kind = 'weekend_first'   # public holidays follow the weekend-first rules
            skip_day       = day_kind in ('weekend_first', 'weekend_second')
            office_boy_sat = False
            if skip_day and day_kind == 'weekend_second' and rec.employee_id and self._is_office_boy(rec):
                hpd = cal.daily_work_hours if cal and cal.daily_work_hours else 8.0
                wh  = self._overtime_hours_for(rec.employee_id, rec.date, day_kind)
                if wh > hpd:
                    skip_day       = False
                    office_boy_sat = True
            if skip_day or not rec.employee_id or not rec.date:
                rec.overtime_hours_before_sunset = 0.0
                rec.overtime_hours_after_sunset  = 0.0
                continue

            cal    = rec.employee_id.resource_calendar_id
            sunset = cal.sunset if cal and cal.sunset else 18.0

            if office_boy_sat:
                # The excess hours (overtime_hours) are the last ones worked,
                # so split them backwards from the actual check-out time.
                att      = self._get_attendance(rec)
                total_ot = rec.overtime_hours
                if att and att.check_out and total_ot:
                    checkout_local = local_hour(att.check_out, employee_tz(rec.employee_id))
                    if checkout_local > sunset:
                        after  = min(checkout_local - sunset, total_ot)
                        before = total_ot - after
                    else:
                        before = total_ot
                        after  = 0.0
                else:
                    before = total_ot or 0.0
                    after  = 0.0
            else:
                # Weekdays: before = hours between overtime start and sunset,
                # after = the rest of the worked overtime.
                start  = rec.overtime_start_time
                worked = rec.worked_overtime
                if not start or not worked:
                    rec.overtime_hours_before_sunset = 0.0
                    rec.overtime_hours_after_sunset  = 0.0
                    continue
                before = min(max(sunset - start, 0.0), worked)
                after  = worked - before

            rec.overtime_hours_before_sunset = max(before, 0.0)
            rec.overtime_hours_after_sunset  = max(after,  0.0)

    @api.depends('overtime_hours_before_sunset', 'overtime_hours_after_sunset')
    def _compute_weighted_overtime(self):
        for rec in self:
            cfg          = self.env['esri.config'].get_config()
            rate_before  = cfg.overtime_rate_before_sunset or 1.35
            rate_after   = cfg.overtime_rate_after_sunset  or 1.70
            rec.weighted_overtime_before_sunset = rec.overtime_hours_before_sunset * rate_before
            rec.weighted_overtime_after_sunset  = rec.overtime_hours_after_sunset  * rate_after

    @api.depends('weighted_overtime_before_sunset', 'weighted_overtime_after_sunset',
                 'employee_id', 'date', 'overtime_hours')
    def _compute_total_overtime(self):
        for rec in self:
            if not rec.employee_id or not rec.date:
                rec.total_overtime_hours = 0.0
                continue

            att      = self._get_attendance(rec)
            cal      = rec.employee_id.resource_calendar_id
            hpd      = cal.daily_work_hours if cal and cal.daily_work_hours else 8.0
            cfg      = self.env['esri.config'].get_config()

            day_kind = classify_day(cal, rec.date.strftime('%A'))
            # Public holidays follow the weekend-first rules for everyone
            if self._is_public_holiday(rec.date):
                day_kind = 'weekend_first'

            # No approved Overtime Request, no overtime - whatever the rule,
            # whatever the day. Hours worked without one are not counted.
            if self._skip_overtime(rec.employee_id, rec.date):
                rec.total_overtime_hours = 0.0
                continue

            if day_kind == 'weekday':
                rec.total_overtime_hours = (
                    rec.weighted_overtime_before_sunset + rec.weighted_overtime_after_sunset
                )
            elif day_kind == 'weekend_first':
                # Same rule for every employee rule: working at all on the
                # weekend-first day earns the flat Friday rate.
                worked = self._overtime_hours_for(rec.employee_id, rec.date, day_kind)
                rec.total_overtime_hours = (cfg.friday_rate or 2.0) * hpd if worked > 0 else 0.0
            elif day_kind == 'weekend_second':
                # The tiers are the same for every employee rule: a half day or
                # more earns the full-day rate, anything less earns the
                # half-day rate.
                wh = self._overtime_hours_for(rec.employee_id, rec.date, day_kind)
                saturday_first  = cfg.saturday_first_rate  or 0.5
                saturday_second = cfg.saturday_second_rate or 1.0

                if self._is_office_boy(rec) and wh > hpd:
                    # Office boy past a full day: the full-day credit, PLUS the
                    # excess hours weighted at the day/night rates by
                    # _compute_overtime_split.
                    total = saturday_second * hpd + (
                        rec.weighted_overtime_before_sunset + rec.weighted_overtime_after_sunset
                    )
                elif wh >= hpd / 2.0 - HOUR_EPS:
                    total = saturday_second * hpd
                elif wh > 0:
                    total = saturday_first  * hpd
                else:
                    total = 0.0

                rec.total_overtime_hours = total
            else:
                rec.total_overtime_hours = 0.0

    @api.depends('employee_id', 'date')
    def _compute_all_worked_hours(self):
        Attendance = self.env['hr.attendance'].sudo()
        for rec in self:
            if not rec.employee_id or not rec.date:
                rec.all_worked_hours = 0.0
                continue

            att = Attendance.search([
                ('employee_id',     '=', rec.employee_id.id),
                ('attendance_date', '=', rec.date),
            ], limit=1)
            worked = att.worked_hours if att else 0.0

            rec.all_worked_hours = worked + self._get_approved_time_off(rec)

    def _get_approved_time_off(self, rec):
        """Approved time-off hours covering rec.date for rec.employee_id."""
        return self._get_approved_time_off_for(rec.employee_id, rec.date)

    @api.model
    def _leave_day_hours(self, leave):
        """
        Hours the leave covers for a single day. Prefer the explicit
        'from'/'to' hours (independent of the employee's working calendar,
        which is required for flexible schedules where number_of_hours
        would otherwise compute to 0). Falls back to number_of_hours,
        averaged over the leave's day span, for whole-day leaves.
        """
        if getattr(leave, 'request_unit_hours', False):
            hour_from = getattr(leave, 'request_hour_from', False)
            hour_to   = getattr(leave, 'request_hour_to',   False)
            try:
                hour_from = float(hour_from) if hour_from else 0.0
                hour_to   = float(hour_to)   if hour_to   else 0.0
            except (TypeError, ValueError):
                hour_from = hour_to = 0.0
            if hour_to > hour_from:
                return hour_to - hour_from

        total_days = (leave.request_date_to - leave.request_date_from).days + 1
        return (leave.number_of_hours or 0.0) / max(total_days, 1)

    @api.model
    def _overtime_request_type_ids(self):
        """
        Ids of the Time Off Type that acts as an overtime permission, taken from
        the Esri configuration. Empty when nothing is configured, and the two
        domains below then behave as 'exclude nothing' and 'match nothing'.

        Reading it through sudo() matters: the configuration is what every
        worked-hours calculation now depends on, and an ordinary user who cannot
        read esri.config would otherwise silently get a different result.
        """
        leave_type = self.env['esri.config'].sudo().get_config().overtime_request_type_id
        return leave_type.ids

    @api.model
    def _approved_leave_domain(self, employee, target_date):
        """
        Domain for the approved leaves covering target_date that count as worked
        time. Every Time Off Type counts, except the Overtime Request type: that
        one is a permission marker, never worked time, for every employee rule.
        """
        return [
            ('employee_id',       '=',  employee.id),
            ('request_date_from', '<=', target_date),
            ('request_date_to',   '>=', target_date),
            ('state',             '=',  'validate'),
            ('holiday_status_id', 'not in', self._overtime_request_type_ids()),
        ]

    @api.model
    def _has_approved_overtime_request(self, employee, target_date):
        """True when the employee has an approved Overtime Request on that day."""
        type_ids = self._overtime_request_type_ids()
        if not type_ids:
            return False
        return bool(self.env['hr.leave'].sudo().search_count([
            ('employee_id',       '=',  employee.id),
            ('request_date_from', '<=', target_date),
            ('request_date_to',   '>=', target_date),
            ('state',             '=',  'validate'),
            ('holiday_status_id', 'in', type_ids),
        ]))

    @api.model
    def _overtime_request_hours(self, employee, target_date):
        """
        (start_hour, hours) of the approved Overtime Request covering
        target_date, for an office assistant's weekday overtime.

        The requested hours ARE the overtime. The employee files the request for
        the overtime he did, and a request for more than that is honoured as
        filed - the approval is the control, not the attendance.

        start_hour is the request's own 'from' hour when it has one, so the
        hours split around sunset where they actually fall. It comes back 0.0
        for a day-based request, and the caller then keeps the hour at which the
        full working day completes as the anchor.

        Returns (0.0, 0.0) when there is no approved request.
        """
        type_ids = self._overtime_request_type_ids()
        if not type_ids:
            return 0.0, 0.0

        leaves = self.env['hr.leave'].sudo().search([
            ('employee_id',       '=',  employee.id),
            ('request_date_from', '<=', target_date),
            ('request_date_to',   '>=', target_date),
            ('state',             '=',  'validate'),
            ('holiday_status_id', 'in', type_ids),
        ])

        hours = 0.0
        start = 0.0
        for leave in leaves:
            hours += self._leave_day_hours(leave)
            if not getattr(leave, 'request_unit_hours', False):
                continue
            try:
                hour_from = float(getattr(leave, 'request_hour_from', 0) or 0)
            except (TypeError, ValueError):
                hour_from = 0.0
            # Earliest start across several requests on the same day.
            if hour_from and (not start or hour_from < start):
                start = hour_from

        return start, hours

    @api.model
    def _request_hours(self, employee, target_date):
        """Hours of the approved Overtime Request on that day, 0.0 if none."""
        _start, requested = self._overtime_request_hours(employee, target_date)
        return max(requested, 0.0)

    # The office boy is outside the Overtime Request scheme entirely: his
    # overtime is still read straight off his attendance, on every kind of day,
    # with no request needed and a request adding nothing.
    ATTENDANCE_ONLY_RULES = ('office_boy',)

    @api.model
    def _is_attendance_only(self, employee):
        return (employee.employee_rule or '') in self.ATTENDANCE_ONLY_RULES

    @api.model
    def _request_end_hour(self, employee, target_date):
        """
        The local hour the approved Overtime Request runs to, 0.0 when it has
        no explicit window. It is what a weekend day has in place of a
        check-out, since the attendance is not counted on one.
        """
        type_ids = self._overtime_request_type_ids()
        if not type_ids:
            return 0.0

        leaves = self.env['hr.leave'].sudo().search([
            ('employee_id',       '=',  employee.id),
            ('request_date_from', '<=', target_date),
            ('request_date_to',   '>=', target_date),
            ('state',             '=',  'validate'),
            ('holiday_status_id', 'in', type_ids),
        ])
        end = 0.0
        for leave in leaves:
            if not getattr(leave, 'request_unit_hours', False):
                continue
            try:
                hour_to = float(getattr(leave, 'request_hour_to', 0) or 0)
            except (TypeError, ValueError):
                hour_to = 0.0
            end = max(end, hour_to)
        return end

    @api.model
    def _overtime_hours_for(self, employee, target_date, day_kind):
        """
        The hours the overtime is built from.

        For everyone inside the Overtime Request scheme it is the approved
        request and nothing else. The attendance never adds to it: on a weekday
        it only decides WHEN the overtime starts, through overtime_start_time,
        which is the hour the full working day completes. An employee who
        worked ten hours and filed two earns two, starting once his day was
        covered - not two for the attendance and two more for the request.

        An attendance-only rule is outside the scheme and reads its attendance:
        the hours beyond a full day on a weekday, every hour worked on a
        weekend.
        """
        if not self._is_attendance_only(employee):
            return self._request_hours(employee, target_date)

        worked = self._get_actual_worked_hours_for(employee, target_date)
        if day_kind != 'weekday':
            return worked

        cal = employee.resource_calendar_id
        hpd = cal.daily_work_hours if cal and cal.daily_work_hours else 8.0
        return max(worked - hpd, 0.0)

    @api.model
    def _skip_overtime(self, employee, target_date):
        """
        True when the day earns no overtime at all. Overtime is only earned
        against an approved Overtime Request, whatever the rule and whatever the
        kind of day — except for the attendance-only rules, which never need
        one.
        """
        if self._is_attendance_only(employee):
            return False
        return not self._has_approved_overtime_request(employee, target_date)

    @api.model
    def _get_approved_leaves(self, employee, target_date):
        """Approved leaves covering target_date."""
        return self.env['hr.leave'].sudo().search(
            self._approved_leave_domain(employee, target_date)
        )

    @api.model
    def _get_approved_time_off_for(self, employee, target_date):
        """Approved time-off hours covering target_date for the employee."""
        time_off = 0.0
        for leave in self._get_approved_leaves(employee, target_date):
            time_off += self._leave_day_hours(leave)
        return time_off

    @api.model
    def _is_public_holiday(self, target_date):
        """True when target_date falls inside a company public holiday
        (a resource.calendar.leaves entry with no specific resource)."""
        day_start = datetime.combine(target_date, time.min)
        day_end   = datetime.combine(target_date, time.max)
        return bool(self.env['resource.calendar.leaves'].sudo().search_count([
            ('resource_id', '=', False),
            ('date_from',   '<=', fields.Datetime.to_string(day_end)),
            ('date_to',     '>=', fields.Datetime.to_string(day_start)),
        ]))

    @api.model
    def _get_actual_worked_hours_for(self, employee, target_date):
        """
        Actual worked hours, same formula as the daily report:
        (worked hours + approved time off) minus the time beyond the
        overtime cutoff, capped at the configured max worked hours.
        """
        cfg       = self.env['esri.config'].get_config()
        ot_cutoff = cfg.overtime_cutoff or 19.0
        max_wh    = cfg.max_worked_hours or 12.0

        cal      = employee.resource_calendar_id
        first_ci = cal.first_check_in if cal and cal.first_check_in else 7.0
        tz       = employee_tz(employee)

        atts = self.env['hr.attendance'].sudo().search([
            ('employee_id',     '=', employee.id),
            ('attendance_date', '=', target_date),
        ])
        worked   = 0.0
        last_out = 0.0
        for att in atts:
            if not att.check_in or not att.check_out:
                continue
            checkin_local  = local_hour(att.check_in,  tz)
            checkout_local = local_hour(att.check_out, tz)
            checkin_effective = max(checkin_local, first_ci)
            worked += max(checkout_local - checkin_effective, 0.0)
            last_out = max(last_out, checkout_local)

        leaves = self._get_approved_leaves(employee, target_date)
        time_off = 0.0
        for leave in leaves:
            time_off += self._leave_day_hours(leave)
            if getattr(leave, 'request_unit_hours', False):
                hour_to = getattr(leave, 'request_hour_to', False)
                try:
                    hour_to = float(hour_to) if hour_to else 0.0
                except (TypeError, ValueError):
                    hour_to = 0.0
                last_out = max(last_out, hour_to)

        total = worked + time_off
        minus = max(last_out - ot_cutoff, 0.0)
        return min(max(total - minus, 0.0), max_wh)

    @api.depends('employee_id', 'date', 'overtime_hours')
    def _compute_overtime_start_time(self):
        """
        Walk the day's timeline (attendance intervals + approved time-off
        intervals, in chronological order) and find the exact local hour at
        which the employee completes the full daily hours (hpd). That moment
        is when overtime starts counting.

        Example: work 9:00-13:00 (4h) then approved business mission
        13:00-20:00 -> the 8th hour completes at 17:00 -> overtime starts 17:00.
        """
        Attendance = self.env['hr.attendance'].sudo()
        Leave      = self.env['hr.leave'].sudo()

        for rec in self:
            if not rec.employee_id or not rec.date:
                rec.overtime_start_time = 0.0
                continue

            # Overtime is only earned against an approved Overtime Request.
            cal      = rec.employee_id.resource_calendar_id
            if self._skip_overtime(rec.employee_id, rec.date):
                rec.overtime_start_time = 0.0
                continue

            hpd      = cal.daily_work_hours if cal and cal.daily_work_hours else 8.0
            first_ci = cal.first_check_in   if cal and cal.first_check_in   else 7.0
            last_co  = cal.last_check_out   if cal and cal.last_check_out   else 19.0
            tz       = employee_tz(rec.employee_id)

            segments = []

            # ── Attendance intervals (local hours) ──────────────────────────
            atts = Attendance.search([
                ('employee_id',     '=', rec.employee_id.id),
                ('attendance_date', '=', rec.date),
            ])
            for att in atts:
                if not att.check_in:
                    continue
                start = max(local_hour(att.check_in, tz), first_ci)
                if att.check_out:
                    end = local_hour(att.check_out, tz)
                else:
                    end = 24.0   # still checked in — open until end of day
                if end > start:
                    segments.append((start, end))

            # ── Approved time-off intervals ─────────────────────────────────
            leaves = Leave.search(
                self._approved_leave_domain(rec.employee_id, rec.date)
            )
            for leave in leaves:
                hour_from = getattr(leave, 'request_hour_from', False)
                hour_to   = getattr(leave, 'request_hour_to',   False)
                unit_hours = getattr(leave, 'request_unit_hours', False)
                start = end = 0.0
                if unit_hours and hour_from and hour_to:
                    try:
                        start, end = float(hour_from), float(hour_to)
                    except (TypeError, ValueError):
                        start = end = 0.0
                if end <= start:
                    # No explicit hours on the leave: append its daily share
                    # right after the last known segment.
                    hours = self._leave_day_hours(leave)
                    if hours <= 0:
                        continue
                    anchor = max(s[1] for s in segments) if segments else first_ci
                    start, end = anchor, anchor + hours
                # Clip the leave to the working-day window
                start = max(start, first_ci)
                end   = min(end,   last_co)
                if end > start:
                    segments.append((start, end))

            # ── Walk the timeline until hpd hours are completed ─────────────
            result      = 0.0
            segments.sort()
            accumulated = 0.0
            for start, end in segments:
                duration = end - start
                if accumulated + duration >= hpd:
                    result = start + (hpd - accumulated)
                    break
                accumulated += duration

            # The anchor stays the moment the full working day completes, for an
            # office assistant too. His request sets how MANY overtime hours
            # count, not when they start: overtime begins once the normal day is
            # covered, so a request filed from an earlier hour (part of which
            # the normal day still covers) does not drag the split earlier.
            rec.overtime_start_time = result

    @api.depends('overtime_start_time', 'employee_id', 'date')
    def _compute_worked_overtime(self):
        """
        The overtime hours on a weekday: whatever the day reaches beyond a full
        working day, counting the approved Overtime Request as time attended.

        A full day plus a two hour request earns two. Six hours plus a two hour
        request reaches eight and earns nothing. Ten hours with no request at
        all earns nothing either - overtime is only earned against a request.
        """
        for rec in self:
            if not rec.employee_id or not rec.date:
                rec.worked_overtime = 0.0
                continue

            if self._skip_overtime(rec.employee_id, rec.date):
                rec.worked_overtime = 0.0
                continue

            cal      = rec.employee_id.resource_calendar_id
            day_kind = classify_day(cal, rec.date.strftime('%A'))
            # Public holidays follow the weekend-first rules for everyone, the
            # same way _compute_total_overtime reads them. Without this a day
            # paid at the flat holiday rate is still measured as a working day
            # here, and an attendance-only employee has a full day taken off
            # the hours shown against the whole day he is paid for.
            if self._is_public_holiday(rec.date):
                day_kind = 'weekend_first'

            # Only a working day waits for the full day to be covered before
            # overtime starts; that is what overtime_start_time marks, and this
            # field drives the sunset split that goes with it. A weekend or a
            # public holiday is overtime from the first hour and is paid by its
            # own flat rule, so a day short of the full hours still has hours
            # to show.
            if day_kind == 'weekday' and not rec.overtime_start_time:
                rec.worked_overtime = 0.0
                continue

            # Nothing is subtracted from the result - on a working day
            # overtime_start_time has already placed it after the full day, and
            # on the other days every hour worked counts.
            rec.worked_overtime = self._overtime_hours_for(
                rec.employee_id, rec.date, day_kind)

    _unique_employee_date = models.Constraint(
        'UNIQUE(employee_id, date)',
        'An overtime record already exists for this employee on this date.',
    )

    # ─── Block manual create / write / unlink ────────────────────────────────

    def _is_internal_call(self):
        return self.env.context.get('overtime_sync') or self.env.su

    @api.model_create_multi
    def create(self, vals_list):
        if not self._is_internal_call():
            raise UserError("Overtime records are created automatically from attendance. You cannot create them manually.")
        return super().create(vals_list)

    def write(self, vals):
        if not self._is_internal_call():
            raise UserError("Overtime records are updated automatically from attendance. You cannot edit them manually.")
        return super().write(vals)

    def unlink(self):
        return super().unlink()

    # ─── Status bar transitions ────────────────────────────────────────────────

    @api.model
    def _migrate_dropped_states(self):
        """A record left on a status that no longer exists returns to Draft."""
        self.env.cr.execute(
            "UPDATE hr_overtime SET state = 'draft' "
            "WHERE state IS NULL OR state NOT IN ('draft', 'posted', 'archived')"
        )

    def action_post(self):
        self.with_context(overtime_sync=True).write({'state': 'posted'})

    def action_set_to_draft(self):
        """Back to Draft, and worked out again at once from the day as it
        stands now, since a posted record stopped following it."""
        self.with_context(overtime_sync=True).write({'state': 'draft'})
        for rec in self:
            if rec.employee_id and rec.date:
                self._ensure_record(rec.employee_id.id, rec.date)

    def action_archive_record(self):
        self.with_context(overtime_sync=True).write({'state': 'archived'})

    # ─── Cron ────────────────────────────────────────────────────────────────

    @api.model
    def _cron_create_daily_overtime(self):
        self._create_overtime_for_date(date.today() - timedelta(days=1))

    @api.model
    def _compute_overtime_hours_for_employee(self, emp, target_date):
        """Raw overtime hours for one employee on one date (no record write)."""
        Attendance = self.env['hr.attendance'].sudo()
        att = Attendance.search([
            ('employee_id',     '=', emp.id),
            ('attendance_date', '=', target_date),
        ], limit=1)

        cal           = emp.resource_calendar_id
        hpd           = cal.daily_work_hours if cal and cal.daily_work_hours else 8.0
        is_office_boy = (emp.employee_rule or '') == 'office_boy'

        day_kind = classify_day(cal, target_date.strftime('%A'))
        # Public holidays follow the weekend-first rules for everyone
        if self._is_public_holiday(target_date):
            day_kind = 'weekend_first'

        overtime = 0.0

        # Staff never accrue weekday overtime, and neither does an office
        # assistant without an approved Overtime Request for that day. The
        # weekend-first/second days always follow the normal weekend rules.
        # Overtime is only ever earned against an approved Overtime Request,
        # for every employee rule and every kind of day.
        if not self._skip_overtime(emp, target_date):
            if day_kind == 'weekday':
                overtime = self._overtime_hours_for(emp, target_date, day_kind)
            elif day_kind in ('weekend_first', 'weekend_second'):
                wh = self._overtime_hours_for(emp, target_date, day_kind)
                if day_kind == 'weekend_first':
                    if wh > 0:
                        overtime = hpd
                else:
                    # Same tiers for every employee rule. For the office boy
                    # past a full day this field carries only the EXCESS, which
                    # _compute_overtime_split then splits around sunset; the
                    # full-day credit itself is added in _compute_total_overtime.
                    if is_office_boy and wh > hpd:
                        overtime = wh - hpd
                    elif wh >= hpd / 2.0 - HOUR_EPS:
                        overtime = hpd
                    elif wh > 0:
                        overtime = hpd / 2.0

        return overtime

    @api.model
    def _ensure_record(self, employee_id, target_date):
        """Create/update the (employee, date) overtime record with a fresh value."""
        OT = self.with_context(overtime_sync=True)

        existing = OT.search([
            ('employee_id', '=', employee_id),
            ('date',        '=', target_date),
        ], limit=1)

        # A day from before the reports begin is left alone: a record already
        # there is still refreshed, but no new one is opened for it.
        if not existing and not self.env['esri.config'].covers_date(target_date):
            return OT.browse()

        # A posted overtime record is frozen: it keeps the hours it was posted
        # with, whatever happens to the day afterwards, until someone resets it
        # to Draft by hand.
        if existing and existing.state == 'posted':
            return existing

        emp      = self.env['hr.employee'].sudo().browse(employee_id)
        overtime = self._compute_overtime_hours_for_employee(emp, target_date)

        if existing:
            vals = {'overtime_hours': overtime}
            # A changed value sends the record back to Draft, so a reviewer
            # sees that what was posted no longer matches the attendance.
            # Only an actual change resets it — the daily cron and the public
            # holiday resync re-run _ensure_record over records that did not
            # change, and those must keep their status.
            if abs((existing.overtime_hours or 0.0) - overtime) > HOUR_EPS:
                vals['state'] = 'draft'
            existing.write(vals)
        else:
            existing = OT.create({
                'employee_id':    employee_id,
                'date':           target_date,
                'overtime_hours': overtime,
            })
        return existing

    @api.model
    def _create_overtime_for_date(self, target_date):
        employees = self.env['hr.employee'].sudo().search([('active', '=', True)])
        for emp in employees:
            self._ensure_record(emp.id, target_date)
