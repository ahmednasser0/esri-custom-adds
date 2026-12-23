import logging
from datetime import date

from odoo import fields, models, api
from odoo.tools.misc import format_date, format_datetime

from .esri_config import REPORTS_START
from .models import raise_if_transaction_broken

_logger = logging.getLogger(__name__)

# The three models a balance line can stand for, and the source value each one
# is written under.
SOURCES = {
    'hr.leave':            'time_off',
    'hr.leave.allocation': 'allocation',
    'deduction':           'deduction',
}

# The two lines that open each employee's Regular Annual year. They stand for
# no single record, so they are keyed on the employee under a model name of
# their own: employee id * 2 for the carried over days, + 1 for the year's own.
SUMMARY_MODEL = 'esri.annual.summary'
SUMMARY_SOURCES = ('carried_over', 'annual_allocation')


class TimeOffBalance(models.Model):
    _name        = 'time.off.balance'
    _description = 'Employee Time Off Balance'
    _rec_name    = 'employee_id'
    _order       = 'start_date desc, employee_id'

    employee_id = fields.Many2one(
        'hr.employee', string='Employee', required=True, ondelete='cascade',
        index=True,
    )
    employee_code = fields.Char(
        string='Employee ID',
        related='employee_id.barcode',
        store=True,
        readonly=True,
        help="The employee's badge id, taken from the Barcode field on the employee",
    )
    leave_type_id = fields.Many2one(
        'hr.leave.type',
        string='Time Off Type',
        ondelete='set null',
        help="The time off type the line is for: the type on the time off or the allocation, and for a deduction the Annual Leave Time Off Type set in Esri Configurations",
    )
    start_date = fields.Datetime(
        string='Start Date',
        help="When the time off or the allocation starts, or the day the deduction was recorded",
    )
    end_date = fields.Datetime(
        string='End Date',
        help="When the time off or the allocation ends; a deduction line has none",
    )
    start_label = fields.Char(
        string='Start Date',
        compute='_compute_date_labels',
        help="When the line starts, as it reads on screen: the day alone for an allocation or a deduction, which run in whole days and have no hour, and the day and the hour for time off",
    )
    end_label = fields.Char(
        string='End Date',
        compute='_compute_date_labels',
        help="When the line ends, as it reads on screen: the day alone for an allocation, and the day and the hour for time off. A deduction has none",
    )
    day_movement = fields.Float(
        string='Days',
        aggregator='sum',
        help="The days this line moves on its own: an allocation adds them and counts up, while time off and a deduction take them away and count down",
    )
    number_of_days = fields.Float(
        string='Number of Days',
        compute='_compute_number_of_days',
        aggregator=False,
        help="The employee's balance of this time off type once this line is counted: the Days of every line of the same employee and type up to and including this one, in the order they start",
    )
    status = fields.Char(
        string='Status',
        help="The state of the source record, as that record's own screen shows it",
    )
    description = fields.Char(
        string='Description',
        help="The description written on the source record",
    )
    source = fields.Selection(
        [
            ('time_off',          'Time Off'),
            ('allocation',        'Allocation'),
            ('deduction',         'Deduction'),
            ('carried_over',      'Carried Over'),
            ('annual_allocation', 'Annual Allocation'),
        ],
        string='Source',
        required=True,
        index=True,
        help="Which model the line was taken from",
    )

    # The line and the record it stands for. Kept so the line can be found
    # again and rewritten whenever that record changes.
    source_model = fields.Char(string='Source Model', required=True, index=True)
    source_res_id = fields.Integer(string='Source Record', required=True, index=True)
    allocation_id = fields.Many2one(
        'hr.leave.allocation',
        string='Allocation',
        compute='_compute_allocation_id',
        help="The allocation this line was taken from; open it to see the allocation itself",
    )

    active = fields.Boolean(
        default=True,
        help="Off for the two lines that open an employee's Regular Annual year, which only the Current Year filter shows: they summarise what the full history lists line by line, and shown beside it they would count those days twice",
    )
    balance_kind = fields.Selection(
        [
            ('annual',  'Regular Annual'),
            ('monthly', 'Monthly Permission'),
            ('other',   'Other'),
        ],
        string='Balance Kind',
        index=True,
        help="Which balance the line belongs to, which decides what the Current Year filter shows of it",
    )
    accrual_allocation = fields.Boolean(
        string='Accrual Allocation',
        help="On for the line of an allocation that grows through an accrual plan. Its days span every year since it began, so the Current Year filter shows the year's accrual and the days carried into it instead",
    )

    _unique_source_record = models.Constraint(
        'UNIQUE(source_model, source_res_id)',
        'A time off balance line already exists for this source record.',
    )

    @api.model
    def _current_year_domain(self):
        """
        The lines the Current Year filter shows, as a domain.

        It must say the same as the filter of that name in the search view,
        which cannot call this: the two are kept in step by hand.

        - Regular Annual: the two lines opening the year, any other allocation
          starting this year, and time off and deductions from 1 January on.
        - Monthly Permission: everything from the first of this month, since
          a month's permission ends with the month.
        - Anything else: everything from 1 January.
        """
        today = fields.Date.context_today(self)
        year_start  = fields.Datetime.to_datetime(date(today.year, 1, 1))
        month_start = fields.Datetime.to_datetime(today.replace(day=1))
        return [
            '|', '|', '|',
            ('active', '=', False),
            '&', '&', ('balance_kind', '=', 'annual'),
                      ('accrual_allocation', '=', False),
                      ('start_date', '>=', year_start),
            '&', ('balance_kind', '=', 'monthly'), ('start_date', '>=', month_start),
            '&', ('balance_kind', '=', 'other'), ('start_date', '>=', year_start),
        ]

    @api.depends('employee_id', 'leave_type_id', 'start_date', 'day_movement')
    @api.depends_context('esri_current_year')
    def _compute_number_of_days(self):
        """
        The running balance of each line's employee and time off type.

        Every line of the same employee and type is taken in the order it
        starts - lines starting together in the order they were written - and
        their Days added up to and including this one.

        Which lines count follows the view: under the Current Year filter,
        which sets esri_current_year in the context, the lines that filter
        shows; otherwise the full history, which leaves out the two lines that
        only open the year.

        Not stored on purpose: a leave added, changed or removed before a line
        moves that line's balance and every one after it, and a stored figure
        would only be put right on the line that changed. One search covers
        every line on the screen, rather than a query for each.
        """
        rows = self.filtered(lambda r: r.employee_id)
        (self - rows).number_of_days = 0.0
        if not rows:
            return

        domain = [('employee_id', 'in', rows.employee_id.ids)]
        if self.env.context.get('esri_current_year'):
            domain = domain + self._current_year_domain()
        lines = self.sudo().with_context(active_test=True).search_read(
            domain,
            ['employee_id', 'leave_type_id', 'start_date', 'day_movement'],
        )
        floor = fields.Datetime.to_datetime('1900-01-01')
        lines.sort(key=lambda l: (l['start_date'] or floor, l['id']))

        running = {}
        balance_of = {}
        for line in lines:
            key = (line['employee_id'][0],
                   line['leave_type_id'][0] if line['leave_type_id'] else False)
            running[key] = running.get(key, 0.0) + (line['day_movement'] or 0.0)
            balance_of[line['id']] = running[key]

        for rec in rows:
            rec.number_of_days = balance_of.get(rec.id, 0.0)

    @api.depends('source_model', 'source_res_id')
    def _compute_allocation_id(self):
        """The allocation an allocation line stands for, if it is still there."""
        Allocation = self.env['hr.leave.allocation']
        for rec in self:
            if rec.source_model == 'hr.leave.allocation' and rec.source_res_id:
                rec.allocation_id = Allocation.browse(rec.source_res_id).exists()
            else:
                rec.allocation_id = False

    def action_open_allocation(self):
        """Open the allocation this line was taken from, on its own form."""
        self.ensure_one()
        if not self.allocation_id:
            return False
        return self.allocation_id.get_formview_action()

    # Sources that run in whole days and carry no hour of their own.
    _DATE_ONLY_SOURCES = ('allocation', 'deduction')

    @api.depends('start_date', 'end_date', 'source')
    @api.depends_context('tz', 'lang')
    def _compute_date_labels(self):
        """
        The start and the end as they should read.

        An allocation runs from one day to another and a deduction is charged
        against a whole day; neither was given an hour, so they show the day
        alone instead of a midnight they do not mean. Time off keeps its hour,
        in the viewer's own timezone the way Odoo shows any date and time.
        """
        def label(rec, value):
            if not value:
                return False
            if rec.source in self._DATE_ONLY_SOURCES:
                return format_date(rec.env, value.date())
            return format_datetime(rec.env, value)

        for rec in self:
            rec.start_label = label(rec, rec.start_date)
            rec.end_label   = label(rec, rec.end_date)

    # ─── Reading one source record ───────────────────────────────────────────

    @api.model
    def _annual_leave_type(self):
        """The Regular Annual type: the one set in Esri Configurations, or
        failing that the leave type named Regular Annual."""
        leave_type = self.env['esri.config'].sudo().get_config().annual_leave_type_id
        if leave_type:
            return leave_type
        return self.env['hr.leave.type'].sudo().search(
            [('name', 'ilike', 'regular annual')], limit=1)

    @api.model
    def _monthly_leave_type(self):
        """The Monthly Permission type: the one set in Esri Configurations, or
        failing that the leave type named Monthly Permission."""
        leave_type = self.env['esri.config'].sudo().get_config().monthly_permission_type_id
        if leave_type:
            return leave_type
        return self.env['hr.leave.type'].sudo().search(
            [('name', 'ilike', 'monthly permission')], limit=1)

    @api.model
    def _balance_kind(self, leave_type_id):
        if leave_type_id and leave_type_id == self._annual_leave_type().id:
            return 'annual'
        if leave_type_id and leave_type_id == self._monthly_leave_type().id:
            return 'monthly'
        return 'other'

    @api.model
    def _state_label(self, record):
        """The source record's state as its own screen shows it."""
        field = record._fields.get('state')
        if not field:
            return False
        value = record.state
        if not value:
            return False
        try:
            selection = dict(field._description_selection(record.env))
            return selection.get(value, value)
        except Exception as exc:
            raise_if_transaction_broken(exc)
            return value

    @api.model
    def _first_value(self, record, names):
        """The first of names the record actually carries, or False.

        Odoo renames these between versions - an allocation's validity period
        has gone by more than one name - so the field is looked for rather
        than named once and hoped for.
        """
        for name in names:
            if name in record._fields:
                return record[name] or False
        return False

    @api.model
    def _daily_work_hours(self, employee):
        """The employee's full working day, from his Working Schedule."""
        cal = employee.resource_calendar_id
        return (cal.daily_work_hours if cal and cal.daily_work_hours else 0.0) or 8.0

    @api.model
    def _leave_days(self, leave, employee):
        """
        A leave counted in days of the employee's own working day.

        The hours the leave actually takes are what is known about it; the
        Working Schedule's Daily Work Hours say what a day is worth. Two hours
        off against an eight hour day is a quarter of a day, whatever the leave
        was booked in. Odoo's own day count is not used: it is worked out
        against the calendar's own idea of a day, which is not the one the rest
        of this module measures by.
        """
        hours = self._first_value(
            leave, ('number_of_hours', 'number_of_hours_display')) or 0.0
        try:
            hours = float(hours)
        except (TypeError, ValueError):
            hours = 0.0
        if not hours:
            return 0.0
        return hours / self._daily_work_hours(employee)

    @api.model
    def _line_values(self, record):
        """The balance line for one source record, or None when there is none."""
        model = record._name
        source = SOURCES.get(model)
        if not source:
            return None

        employee = record.employee_id
        if not employee:
            return None

        # Only approved time off and approved allocations move a balance. A
        # request still waiting, refused or cancelled has taken nothing and
        # granted nothing, so it gets no line; one that had a line and is
        # then refused loses it, because _sync_records drops a line left with
        # nothing to stand for.
        if source in ('time_off', 'allocation') and record.state != 'validate':
            return None

        values = {
            'employee_id':   employee.id,
            'source':        source,
            'source_model':  model,
            'source_res_id': record.id,
            'status':        self._state_label(record),
        }

        if source == 'deduction':
            # A deduction is only settled once its day is over: until then
            # every punch can still change it. Today's gets no line yet, and
            # one that had a line loses it; the nightly deduction job comes
            # back to yesterday and writes it then.
            if not record.date or record.date >= fields.Date.context_today(self):
                return None
            # Only a deduction still standing counts, Draft or Posted: one that
            # was archived has been set aside, so it takes nothing off the
            # balance and loses its line, and gets it back if it is reset.
            if record.state not in ('draft', 'posted'):
                return None
            days = record.deducted_days or 0.0
            # A day that was never deducted has nothing to say here, so no line
            # stands for it; one that had a line and no longer deducts anything
            # loses it, because _sync_records drops a line left with nothing.
            if not days:
                return None
            # A deduction is a single day, so it has a start and no end, and it
            # is counted against the configured annual leave type.
            values.update({
                'leave_type_id':  self._annual_leave_type().id or False,
                'start_date':     record.date or False,
                'end_date':       False,
                'day_movement': days,
                'description':    record.description or False,
            })
        else:
            if source == 'time_off':
                # Time off is counted in the employee's own working days: the
                # hours it takes over the hours his day is worth.
                days = self._leave_days(record, employee)
            else:
                days = self._first_value(
                    record, ('number_of_days_display', 'number_of_days')) or 0.0
            values.update({
                'leave_type_id':  record.holiday_status_id.id or False,
                'start_date':     self._first_value(record, ('date_from', 'start_date')),
                'end_date':       self._first_value(record, ('date_to', 'end_date')),
                'day_movement': days,
                'description':    record.name or False,
            })

        values['balance_kind'] = self._balance_kind(values.get('leave_type_id'))
        values['accrual_allocation'] = bool(
            source == 'allocation'
            and getattr(record, 'allocation_type', False) == 'accrual')

        # Unlike the daily reports, this one is a ledger, not a day: a leave
        # approved today for next month already takes those days off the
        # balance, so a line is written whatever its start, future included.
        # Time off and deductions from before the reports begin get none, with
        # two exceptions. An allocation keeps its line whenever it began, since
        # the days it granted are still being spent. And Regular Annual time
        # off keeps its line from any year, because the annual balance is the
        # allocations less every day ever taken from them: leave one year out
        # and the full history no longer adds up to what Odoo says is left.
        start = values.get('start_date')
        keep_any_date = (source == 'allocation'
                         or (source == 'time_off' and values['balance_kind'] == 'annual'))
        if (not keep_any_date and start
                and fields.Date.to_date(start) < REPORTS_START):
            return None

        # The column reads as a movement, not as a quantity: an allocation puts
        # days in and counts up, time off and a deduction take them out and
        # count down. The source always reports its own figure as a positive
        # number, so the sign is put on here rather than relied on.
        days = abs(values.get('day_movement') or 0.0)
        values['day_movement'] = days if source == 'allocation' else -days

        return values

    # ─── Writing the lines ───────────────────────────────────────────────────

    @api.model
    def _sync_records(self, records):
        """Write, rewrite or drop the balance line of each source record."""
        if not records:
            return

        model = records._name
        lines = self.sudo().search([
            ('source_model',  '=', model),
            ('source_res_id', 'in', records.ids),
        ])
        by_res_id = {line.source_res_id: line for line in lines}

        for record in records:
            line = by_res_id.get(record.id)
            values = self._line_values(record)
            if values is None:
                # Nothing to stand for any more - an employee was taken off the
                # record, say - so the line goes with it.
                if line:
                    line.sudo().unlink()
                continue
            if line:
                line.sudo().write(values)
            else:
                self.sudo().create(values)

        if model in ('hr.leave', 'hr.leave.allocation'):
            self._refresh_annual_summary(records.employee_id)

    # ─── The lines opening the Regular Annual year ───────────────────────────

    @api.model
    def _refresh_annual_summary(self, employees):
        """
        Write again the two lines that open each employee's Regular Annual
        year: the days carried into it, and the days accrued in it.

        Odoo keeps the annual balance on the allocation itself. An accrual
        allocation's days are everything it ever granted, less any carried
        over days that expired unspent, and its leaves_taken is everything
        ever taken from it; what is left is the one less the other. That
        allocation spans every year since it began, so the Current Year view
        cannot show it as it stands. In its place it shows:

        - Annual Allocation: what accrued this year, which Odoo keeps as
          yearly_accrued_amount and sets back to nothing on the carry-over
          date;
        - Carried Over: whatever else the balance holds, worked out so that
          the view adds up to the balance exactly: what is left in Odoo, less
          this year's accrual and other allocations, plus this year's time off.

        Carried Over is therefore what came into the year and is still
        standing: the days brought forward, less any that expired unspent.
        Deductions are not Odoo's and stay outside it; they still come off the
        report's balance beneath it.
        """
        employees = employees.filtered(lambda e: e)
        if not employees:
            return
        annual = self._annual_leave_type()
        Lines = self.sudo().with_context(active_test=False, esri_balance_refresh=True)
        if not annual:
            Lines.search([('source_model', '=', SUMMARY_MODEL),
                          ('employee_id', 'in', employees.ids)]).unlink()
            return

        today = fields.Date.context_today(self)
        year_start = date(today.year, 1, 1)
        year_start_dt = fields.Datetime.to_datetime(year_start)
        Allocation = self.env['hr.leave.allocation'].sudo().with_context(
            esri_balance_refresh=True)

        for employee in employees:
            try:
                with self.env.cr.savepoint():
                    allocations = Allocation.search([
                        ('employee_id',       '=', employee.id),
                        ('holiday_status_id', '=', annual.id),
                        ('state',             '=', 'validate'),
                    ])
                    existing = Lines.search([('source_model', '=', SUMMARY_MODEL),
                                             ('employee_id', '=', employee.id)])
                    if not allocations:
                        existing.unlink()
                        continue

                    left = sum((a.number_of_days or 0.0) - (a.leaves_taken or 0.0)
                               for a in allocations)
                    accrued = sum(a.yearly_accrued_amount or 0.0
                                  for a in allocations
                                  if a.allocation_type == 'accrual')

                    shown = Lines.with_context(active_test=True).search_read([
                        ('employee_id',  '=', employee.id),
                        ('balance_kind', '=', 'annual'),
                        ('source', 'in', ('time_off', 'allocation')),
                        ('accrual_allocation', '=', False),
                        ('start_date', '>=', year_start_dt),
                    ], ['day_movement'])
                    shown_days = sum(l['day_movement'] or 0.0 for l in shown)

                    carried = left - accrued - shown_days

                    by_key = {l.source_res_id: l for l in existing}
                    wanted = {
                        employee.id * 2: ('carried_over', carried,
                                          'Brought into %s, less any carried over days that expired unspent' % today.year),
                        employee.id * 2 + 1: ('annual_allocation', accrued,
                                              'Accrued in %s' % today.year),
                    }
                    for res_id, (source, days, label) in wanted.items():
                        line = by_key.pop(res_id, False)
                        if abs(days) < 0.001:
                            if line:
                                line.unlink()
                            continue
                        values = {
                            'employee_id':        employee.id,
                            'leave_type_id':      annual.id,
                            'start_date':         year_start_dt,
                            'end_date':           False,
                            'day_movement':       days,
                            'status':             False,
                            'description':        label,
                            'source':             source,
                            'source_model':       SUMMARY_MODEL,
                            'source_res_id':      res_id,
                            'active':             False,
                            'balance_kind':       'annual',
                            'accrual_allocation': False,
                        }
                        if line:
                            line.write(values)
                        else:
                            Lines.create(values)
                    for stale in by_key.values():
                        stale.unlink()
            except Exception as exc:
                raise_if_transaction_broken(exc)
                _logger.warning("Could not refresh the Regular Annual year lines "
                                "for employee %s", employee.id, exc_info=True)

    @api.model
    def _cron_refresh_annual_summary(self):
        """Every night, so the year rolls over on 1 January by itself."""
        employees = self.env['hr.leave.allocation'].sudo().search([
            ('holiday_status_id', '=', self._annual_leave_type().id),
            ('state', '=', 'validate'),
        ]).employee_id
        stale = self.sudo().with_context(active_test=False).search([
            ('source_model', '=', SUMMARY_MODEL),
            ('employee_id', 'not in', employees.ids),
        ])
        stale.unlink()
        self._refresh_annual_summary(employees)

    @api.model
    def _drop_records(self, records):
        """Remove the lines of source records that are being deleted."""
        if not records:
            return
        self.sudo().search([
            ('source_model',  '=', records._name),
            ('source_res_id', 'in', records.ids),
        ]).unlink()

    @api.model
    def _rebuild_all(self):
        """
        Write every line again from the three source models.

        Runs on install and on upgrade, so the report is complete the first
        time it is opened rather than only from the next change onwards. Each
        model goes in its own savepoint: one that cannot be read leaves the
        other two standing instead of failing the upgrade.
        """
        # This report used to be a row for every employee on every day. Those
        # rows survived the change: the table was kept, the new columns were
        # added to it empty, and the NOT NULL each one wanted could not be put
        # on a table that already held nothing in it. What is left stands for
        # no source record and shows as a line with an employee and nothing
        # else, so it goes. Plain SQL, since the ORM cannot read a row that
        # breaks the model's own rules.
        try:
            with self.env.cr.savepoint():
                self.env.cr.execute(
                    "DELETE FROM time_off_balance "
                    "WHERE source_model IS NULL OR source IS NULL"
                )
                self.env.invalidate_all()
        except Exception as exc:
            raise_if_transaction_broken(exc)
            _logger.warning("Could not clear the Time Off Balance lines left "
                            "over from the old report", exc_info=True)

        for model in SOURCES:
            try:
                with self.env.cr.savepoint():
                    if model not in self.env:
                        continue
                    records = self.env[model].sudo().search([])
                    # Lines whose source record is gone have nothing left to
                    # stand for.
                    self.sudo().search([
                        ('source_model', '=', model),
                        ('source_res_id', 'not in', records.ids),
                    ]).unlink()
                    self._sync_records(records)
            except Exception as exc:
                raise_if_transaction_broken(exc)
                _logger.warning("Could not rebuild the Time Off Balance lines "
                                "for %s", model, exc_info=True)

        self._cron_refresh_annual_summary()


class TimeOffBalanceSourceMixin(models.AbstractModel):
    """
    Keeps a source model's balance lines in step with it.

    Inherited by the three models rather than written out three times: every
    create, every write and every delete is mirrored into time.off.balance,
    and a mirror that fails is logged and left rather than taking the save of
    the leave, the allocation or the deduction down with it.
    """
    _name        = 'time.off.balance.source.mixin'
    _description = 'Time Off Balance Source'

    def _mirror_to_balance(self, dropping=False):
        # A refresh of the annual summary reads leaves_taken, which in Odoo can
        # write allocations on its way; those writes must not set off another
        # refresh from inside this one.
        if self.env.context.get('esri_balance_refresh'):
            return
        Balance = self.env['time.off.balance'].sudo()
        try:
            # The savepoint matters: a failed query aborts the whole
            # transaction, so catching the error without rolling back to here
            # would only move the failure to the next statement.
            with self.env.cr.savepoint():
                if dropping:
                    Balance._drop_records(self)
                else:
                    Balance._sync_records(self)
        except Exception as exc:
            raise_if_transaction_broken(exc)
            _logger.warning(
                "Could not update the Time Off Balance lines for %s %s",
                self._name, self.ids, exc_info=True,
            )

    @api.model_create_multi
    def create(self, vals_list):
        records = super().create(vals_list)
        records._mirror_to_balance()
        return records

    def write(self, vals):
        res = super().write(vals)
        self._mirror_to_balance()
        return res

    def unlink(self):
        employees = self.employee_id if 'employee_id' in self._fields else False
        self._mirror_to_balance(dropping=True)
        res = super().unlink()
        # The balance a leave or an allocation leaves behind is only known once
        # it is gone, so the year's opening lines are worked out after it.
        if employees and self._name in ('hr.leave', 'hr.leave.allocation') \
                and not self.env.context.get('esri_balance_refresh'):
            try:
                with self.env.cr.savepoint():
                    self.env['time.off.balance'].sudo()._refresh_annual_summary(employees)
            except Exception as exc:
                raise_if_transaction_broken(exc)
                _logger.warning("Could not refresh the Regular Annual year lines "
                                "after a delete", exc_info=True)
        return res


class HrLeaveBalanceSource(models.Model):
    _name    = 'hr.leave'
    _inherit = ['hr.leave', 'time.off.balance.source.mixin']


class HrLeaveAllocationBalanceSource(models.Model):
    _name    = 'hr.leave.allocation'
    _inherit = ['hr.leave.allocation', 'time.off.balance.source.mixin']
