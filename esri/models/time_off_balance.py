import logging
from odoo import fields, models, api
from odoo.tools.misc import format_date, format_datetime

from .esri_config import REPORTS_START

_logger = logging.getLogger(__name__)

# The three models a balance line can stand for, and the source value each one
# is written under.
SOURCES = {
    'hr.leave':            'time_off',
    'hr.leave.allocation': 'allocation',
    'deduction':           'deduction',
}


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
            ('time_off',   'Time Off'),
            ('allocation', 'Allocation'),
            ('deduction',  'Deduction'),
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

    _unique_source_record = models.Constraint(
        'UNIQUE(source_model, source_res_id)',
        'A time off balance line already exists for this source record.',
    )

    @api.depends('employee_id', 'leave_type_id', 'start_date', 'day_movement')
    def _compute_number_of_days(self):
        """
        The running balance of each line's employee and time off type.

        Every line of the same employee and type is taken in the order it
        starts - lines starting together in the order they were written - and
        their Days added up to and including this one.

        Not stored on purpose: a leave added, changed or removed before a line
        moves that line's balance and every one after it, and a stored figure
        would only be put right on the line that changed. One search covers
        every line on the screen, rather than a query for each.
        """
        rows = self.filtered(lambda r: r.employee_id)
        (self - rows).number_of_days = 0.0
        if not rows:
            return

        lines = self.sudo().search_read(
            [('employee_id', 'in', rows.employee_id.ids)],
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
        return self.env['esri.config'].sudo().get_config().annual_leave_type_id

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
        except Exception:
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

        # Unlike the daily reports, this one is a ledger, not a day: a leave
        # approved today for next month already takes those days off the
        # balance, so a line is written whatever its start, future included.
        # Time off and deductions from before the reports begin get none; an
        # allocation keeps its line whenever it began, since the days it
        # granted are still being spent.
        start = values.get('start_date')
        if (source != 'allocation' and start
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
        except Exception:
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
            except Exception:
                _logger.warning("Could not rebuild the Time Off Balance lines "
                                "for %s", model, exc_info=True)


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
        except Exception:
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
        self._mirror_to_balance(dropping=True)
        return super().unlink()


class HrLeaveBalanceSource(models.Model):
    _name    = 'hr.leave'
    _inherit = ['hr.leave', 'time.off.balance.source.mixin']


class HrLeaveAllocationBalanceSource(models.Model):
    _name    = 'hr.leave.allocation'
    _inherit = ['hr.leave.allocation', 'time.off.balance.source.mixin']
