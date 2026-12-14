# Compare the Time Off Balance report with Odoo's own Regular Annual balance.
#
# Run it from an Odoo shell on the database, after the esri module is upgraded:
#
#     odoo-bin shell -d <database>
#     >>> exec(open('/home/odoo/src/user/tools/verify_time_off_balance.py').read())
#
# It reads only; it writes nothing.
#
# For every employee with an approved Regular Annual allocation it adds up the
# report twice - under the Current Year filter, and over the full history with
# the filters cleared - and sets each beside what Odoo says is left: the sum of
# number_of_days less leaves_taken over those allocations. Deductions are left
# out of both report totals, since they are not part of Odoo's balance and come
# off the report's on purpose.

Balance = env['time.off.balance'].sudo()
annual = Balance._annual_leave_type()
if not annual:
    raise SystemExit("No Regular Annual type: set Annual Leave Time Off Type in Esri Configurations")

allocations = env['hr.leave.allocation'].sudo().search([
    ('holiday_status_id', '=', annual.id),
    ('state', '=', 'validate'),
])
current_year = Balance._current_year_domain()

rows = []
for employee in allocations.employee_id:
    mine = allocations.filtered(lambda a: a.employee_id == employee)
    odoo_left = sum((a.number_of_days or 0.0) - (a.leaves_taken or 0.0) for a in mine)

    base = [
        ('employee_id', '=', employee.id),
        ('leave_type_id', '=', annual.id),
        ('source', '!=', 'deduction'),
    ]
    year_lines = Balance.search_read(base + current_year, ['source', 'day_movement'])
    history = Balance.search_read(base, ['day_movement'])

    year_total = sum(l['day_movement'] or 0.0 for l in year_lines)
    history_total = sum(l['day_movement'] or 0.0 for l in history)
    carried = sum(l['day_movement'] or 0.0 for l in year_lines if l['source'] == 'carried_over')

    rows.append({
        'employee': employee.name,
        'allocations': len(mine),
        'odoo': odoo_left,
        'year': year_total,
        'history': history_total,
        'carried': carried,
        'year_ok': abs(year_total - odoo_left) < 0.01,
        'history_ok': abs(history_total - odoo_left) < 0.01,
    })

print("%-30s %5s %9s %9s %9s %9s  %s" % (
    'Employee', 'Alloc', 'Odoo', 'CurYear', 'History', 'Carried', 'Result'))
for r in sorted(rows, key=lambda r: (r['year_ok'] and r['history_ok'], r['employee'])):
    result = 'OK' if r['year_ok'] and r['history_ok'] else (
        'YEAR MISMATCH' if not r['year_ok'] else 'HISTORY MISMATCH')
    print("%-30s %5d %9.2f %9.2f %9.2f %9.2f  %s" % (
        r['employee'][:30], r['allocations'], r['odoo'], r['year'],
        r['history'], r['carried'], result))

year_bad = sum(1 for r in rows if not r['year_ok'])
history_bad = sum(1 for r in rows if not r['history_ok'])
print()
print("Employees checked:           %d" % len(rows))
print("Current Year mismatches:     %d" % year_bad)
print("Full History mismatches:     %d" % history_bad)
print("With days carried over:      %d" % sum(1 for r in rows if abs(r['carried']) > 0.001))
print("With more than 1 allocation: %d" % sum(1 for r in rows if r['allocations'] > 1))
