from flask import Flask, render_template, request, jsonify, redirect, url_for, flash, g
from datetime import datetime, timedelta
import calendar as month_calendar
from cmms_database import CMmsDatabase
import os

app = Flask(__name__)
app.secret_key = 'cmms_secret_key_2026'

def get_db():
    """Get database connection for the current request"""
    db = getattr(g, '_database', None)
    if db is None:
        db = g._database = CMmsDatabase()
    return db


@app.route('/')
def index():
    """Dashboard with maintenance overview"""
    db = get_db()
    parts = db.get_all_parts()
    overdue = db.get_overdue_maintenance()
    upcoming = db.get_upcoming_maintenance(30)
    all_records = db.get_all_maintenance_records()
    downtime_count = db.get_downtime_plan_count()

    now = datetime.now()
    now_iso = now.isoformat()
    future_7 = (now + timedelta(days=7)).isoformat()

    dashboard_data = {
        'total_parts': len(parts),
        'overdue_count': len(overdue),
        'upcoming_count': len(upcoming),
        'overdue': overdue,
        'upcoming': upcoming,
        'all_records': all_records,
        'downtime_count': downtime_count,
        'open_downtime_events': db.get_open_downtime_event_count(),
        'now_iso': now_iso,
        'future_7': future_7,
        'now': now
    }

    return render_template('dashboard.html', data=dashboard_data)


@app.route('/downtime')
def downtime():
    """Calendar view of active, one-off, and recurring downtime."""
    db = get_db()
    now = datetime.now()
    try:
        month_start = datetime.strptime(request.args.get('month', ''), '%Y-%m')
    except ValueError:
        month_start = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)

    grid_start = month_start - timedelta(days=month_start.weekday())
    grid_end = grid_start + timedelta(days=42)
    schedules = db.get_downtime_schedules(grid_start, grid_end)
    by_day = {}
    for item in schedules:
        day_key = datetime.fromisoformat(item['start_at']).date().isoformat()
        by_day.setdefault(day_key, []).append(item)

    cells = []
    for offset in range(42):
        cell_date = (grid_start + timedelta(days=offset)).date()
        cells.append({
            'date': cell_date,
            'day_key': cell_date.isoformat(),
            'in_month': cell_date.month == month_start.month,
            'is_today': cell_date == now.date(),
            'events': by_day.get(cell_date.isoformat(), []),
        })

    previous_month = (month_start - timedelta(days=1)).replace(day=1)
    next_month = (month_start.replace(day=month_calendar.monthrange(month_start.year, month_start.month)[1])
                  + timedelta(days=1))
    return render_template(
        'downtime.html',
        schedules=schedules,
        events=db.get_recent_downtime_events(100),
        rules=db.get_downtime_rules(),
        parts=db.get_all_parts(),
        cells=cells,
        month_title=month_start.strftime('%B %Y'),
        selected_month=month_start.strftime('%Y-%m'),
        previous_month=previous_month.strftime('%Y-%m'),
        next_month=next_month.strftime('%Y-%m'),
        default_start=(now + timedelta(hours=1)).strftime('%Y-%m-%dT%H:%M'),
        default_detected=now.strftime('%Y-%m-%dT%H:%M'),
    )


@app.route('/downtime/schedule', methods=['POST'])
def create_downtime_schedule():
    """Create a flexible one-time or recurring maintenance schedule."""
    try:
        part_id = int(request.form.get('part_id', ''))
        title = request.form.get('title', '').strip()
        start_at = datetime.fromisoformat(request.form.get('start_at', ''))
        duration = int(request.form.get('duration_minutes', ''))
        recurrence_unit = request.form.get('recurrence_unit', 'once')
        recurrence_every = int(request.form.get('recurrence_every', '1'))
        repeat_until = request.form.get('repeat_until') or None
        reason = request.form.get('reason', '').strip() or None
        if not title:
            raise ValueError('Give this maintenance window a short name.')
        if duration < 1 or duration > 10080:
            raise ValueError('Duration must be between 1 minute and 7 days.')
        if recurrence_unit not in {'once', 'minutes', 'hours', 'days', 'weeks', 'months', 'years'}:
            raise ValueError('Choose a valid repeat interval.')
        interval_limits = {
            'minutes': 999999,
            'hours': 100000,
            'days': 365000,
            'weeks': 50000,
            'months': 1200,
            'years': 500,
        }
        interval_limit = interval_limits.get(recurrence_unit, 9999)
        if recurrence_every < 1 or recurrence_every > interval_limit:
            raise ValueError(f'Repeat interval must be between 1 and {interval_limit:,} {recurrence_unit}.')
        repeat_period_minutes = {
            'minutes': 1,
            'hours': 60,
            'days': 1440,
            'weeks': 10080,
            'months': 28 * 1440,
            'years': 365 * 1440,
        }
        if (recurrence_unit != 'once'
                and duration > recurrence_every * repeat_period_minutes[recurrence_unit]):
            raise ValueError('Duration cannot be longer than the repeat interval; that would overlap the next window.')
        if recurrence_unit != 'once' and repeat_until:
            end_date = datetime.fromisoformat(repeat_until).date()
            if end_date < start_at.date():
                raise ValueError('Repeat-until must be on or after the first scheduled date.')
    except (TypeError, ValueError) as error:
        flash(f'Could not schedule downtime: {error}', 'error')
        return redirect(url_for('downtime'))

    db = get_db()
    if not db.get_part(part_id):
        flash('Choose a part that exists in the CMMS.', 'error')
        return redirect(url_for('downtime'))

    db.add_downtime_rule(
        part_id, title, start_at.isoformat(), duration, recurrence_every,
        recurrence_unit, repeat_until, reason
    )
    flash(f'Downtime schedule "{title}" was added for {db.get_part(part_id)["name"]}.', 'success')
    return redirect(url_for('downtime', month=start_at.strftime('%Y-%m')))


@app.route('/downtime/events/report', methods=['POST'])
def report_downtime_event():
    """Manually log a spontaneous risk or emergency in the CMMS."""
    try:
        part_value = request.form.get('part_id', '').strip()
        part_id = int(part_value) if part_value else None
        event_type = request.form.get('event_type', '')
        detected_at = datetime.fromisoformat(request.form.get('detected_at', ''))
        temperature_text = request.form.get('temperature', '').strip()
        temperature = float(temperature_text) if temperature_text else None
        reason = request.form.get('reason', '').strip()
        if event_type not in {'Predictive Fault Risk', 'Unexpected Fault'}:
            raise ValueError('Choose a predictive risk or unexpected fault.')
        if not reason:
            raise ValueError('Describe the risk or fault.')
    except (TypeError, ValueError) as error:
        flash(f'Could not log the event: {error}', 'error')
        return redirect(url_for('downtime'))

    db = get_db()
    if part_id is not None and not db.get_part(part_id):
        flash('Choose a part that exists in the CMMS.', 'error')
        return redirect(url_for('downtime'))
    event_id = db.record_downtime_event(
        event_type, detected_at.isoformat(), reason, 'Manual CMMS report',
        part_id=part_id, temperature=temperature
    )
    flash(f'{event_type} #{event_id} was added to the CMMS incident log.', 'success')
    return redirect(url_for('downtime'))


@app.route('/downtime/rules/<int:rule_id>/delete', methods=['POST'])
def delete_downtime_schedule(rule_id):
    deleted = get_db().delete_downtime_rule(rule_id)
    flash('Downtime schedule removed.' if deleted else 'Schedule was not found.',
          'success' if deleted else 'error')
    return redirect(url_for('downtime'))


@app.route('/downtime/cancel/<schedule_type>/<int:schedule_id>', methods=['POST'])
def cancel_downtime_window(schedule_type, schedule_id):
    """Cancel one planned window or remove its recurring schedule."""
    labels = {
        'maintenance': 'Planned maintenance window',
        'predictive': 'Predictive downtime window',
        'rule': 'Recurring downtime schedule',
    }
    label = labels.get(schedule_type)
    if not label:
        flash('Unknown downtime schedule type.', 'error')
        return redirect(url_for('downtime'))
    removed = get_db().cancel_downtime(schedule_type, schedule_id)
    if removed:
        suffix = ' and all its future occurrences' if schedule_type == 'rule' else ''
        flash(f'{label} cancelled{suffix}. The HMI will update on its next CMMS check.', 'success')
    else:
        flash(f'{label} was not found; it may already have ended or been cancelled.', 'error')
    return redirect(url_for('downtime'))


@app.route('/downtime/events/<int:event_id>/resolve', methods=['POST'])
def resolve_downtime_event(event_id):
    resolved = get_db().resolve_downtime_event(event_id)
    flash('Downtime incident marked resolved.' if resolved else 'No active incident was found.',
          'success' if resolved else 'error')
    return redirect(url_for('downtime'))


@app.route('/parts')
def parts():
    """View all parts"""
    db = get_db()
    parts_list = db.get_all_parts()
    parts_with_records = []

    for part in parts_list:
        record = db.get_maintenance_record(part['id'])
        parts_with_records.append({
            'part': part,
            'record': record
        })

    return render_template('parts.html', parts=parts_with_records)


@app.route('/parts/add', methods=['GET', 'POST'])
def add_part():
    """Add new part"""
    db = get_db()
    if request.method == 'POST':
        name = request.form.get('name')
        description = request.form.get('description')
        location = request.form.get('location')
        part_number = request.form.get('part_number')

        part_id = db.add_part(name, description, location, part_number)
        if part_id:
            flash(f'Part "{name}" added successfully!', 'success')
            return redirect(url_for('parts'))
        else:
            flash(f'Part "{name}" already exists!', 'error')

    return render_template('add_part.html')


@app.route('/parts/<int:part_id>')
def view_part(part_id):
    """View part details and history"""
    db = get_db()
    part = db.get_part(part_id)
    if not part:
        flash('Part not found', 'error')
        return redirect(url_for('parts'))

    record = db.get_maintenance_record(part_id)
    instructions = db.get_instructions(part_id)
    history = db.get_change_history(part_id)

    return render_template('part_detail.html',
                         part=part,
                         record=record,
                         instructions=instructions,
                         history=history)


@app.route('/parts/<int:part_id>/edit', methods=['GET', 'POST'])
def edit_part(part_id):
    """Edit part details"""
    db = get_db()
    part = db.get_part(part_id)
    if not part:
        flash('Part not found', 'error')
        return redirect(url_for('parts'))

    if request.method == 'POST':
        description = request.form.get('description')
        location = request.form.get('location')

        db.cursor.execute('''
            UPDATE parts SET description = ?, location = ? WHERE id = ?
        ''', (description, location, part_id))
        db.conn.commit()

        flash(f'Part "{part["name"]}" updated successfully!', 'success')
        return redirect(url_for('view_part', part_id=part_id))

    return render_template('edit_part.html', part=part)


@app.route('/maintenance')
def maintenance():
    """View all maintenance records"""
    db = get_db()
    records = db.get_all_maintenance_records()
    return render_template('maintenance.html', records=records)


@app.route('/maintenance/record/<int:part_id>', methods=['GET', 'POST'])
def record_maintenance(part_id):
    """Record maintenance for a part"""
    db = get_db()
    part = db.get_part(part_id)
    if not part:
        flash('Part not found', 'error')
        return redirect(url_for('parts'))

    if request.method == 'POST':
        last_changed = request.form.get('last_changed')
        frequency = int(request.form.get('frequency', 90))
        performed_by = request.form.get('performed_by')
        notes = request.form.get('notes')

        db.update_maintenance_record(
            part_id, last_changed, frequency, performed_by, notes
        )

        # Plan a 30-minute preventive window one day before the next due date.
        # If that lead time has passed, keep the schedule actionable in 5 minutes.
        next_due = datetime.fromisoformat(last_changed) + timedelta(days=frequency)
        window_start = max(next_due - timedelta(days=1), datetime.now() + timedelta(minutes=5))
        window_end = window_start + timedelta(minutes=30)
        db.schedule_preventive_downtime(
            part_id, window_start.isoformat(), window_end.isoformat(),
            f"Preventive maintenance due {next_due.date().isoformat()}"
        )

        flash(
            f'Maintenance recorded for "{part["name"]}". Preventive downtime '
            f'scheduled from {window_start:%Y-%m-%d %H:%M} to {window_end:%H:%M}.',
            'success'
        )
        return redirect(url_for('view_part', part_id=part_id))

    record = db.get_maintenance_record(part_id)
    today = datetime.now().date().isoformat()

    return render_template('record_maintenance.html',
                         part=part,
                         record=record,
                         today=today)


@app.route('/instructions/<int:part_id>')
def view_instructions(part_id):
    """View maintenance instructions for a part"""
    db = get_db()
    part = db.get_part(part_id)
    if not part:
        flash('Part not found', 'error')
        return redirect(url_for('parts'))

    instructions = db.get_instructions(part_id)
    return render_template('instructions.html', part=part, instructions=instructions)


@app.route('/instructions/<int:part_id>/add', methods=['GET', 'POST'])
def add_instruction(part_id):
    """Add maintenance instruction"""
    db = get_db()
    part = db.get_part(part_id)
    if not part:
        flash('Part not found', 'error')
        return redirect(url_for('parts'))

    if request.method == 'POST':
        instruction_text = request.form.get('instruction_text')
        step_number = int(request.form.get('step_number', 1))

        db.add_instruction(part_id, instruction_text, step_number)
        flash('Instruction added!', 'success')
        return redirect(url_for('view_instructions', part_id=part_id))

    instructions = db.get_instructions(part_id)
    next_step = len(instructions) + 1

    return render_template('add_instruction.html',
                         part=part,
                         next_step=next_step)


@app.route('/alerts')
def alerts():
    """View maintenance alerts"""
    db = get_db()
    overdue = db.get_overdue_maintenance()
    upcoming = db.get_upcoming_maintenance(30)
    upcoming_critical = db.get_upcoming_maintenance(7)

    alerts_data = {
        'overdue': overdue,
        'upcoming_7days': upcoming_critical,
        'upcoming_30days': upcoming
    }

    return render_template('alerts.html', data=alerts_data)


@app.route('/history/<int:part_id>')
def view_history(part_id):
    """View change history for a part"""
    db = get_db()
    part = db.get_part(part_id)
    if not part:
        flash('Part not found', 'error')
        return redirect(url_for('parts'))

    history = db.get_change_history(part_id)
    return render_template('history.html', part=part, history=history)


@app.route('/api/parts')
def api_parts():
    """API endpoint for parts data"""
    db = get_db()
    parts = db.get_all_parts()
    return jsonify([dict(p) for p in parts])


@app.route('/api/maintenance-status')
def api_maintenance_status():
    """API endpoint for maintenance status"""
    db = get_db()
    overdue = db.get_overdue_maintenance()
    upcoming = db.get_upcoming_maintenance(30)

    return jsonify({
        'overdue_count': len(overdue),
        'upcoming_count': len(upcoming),
        'total_overdue': len(overdue)
    })


@app.route('/api/downtime/status')
def api_downtime_status():
    """Current and next CMMS downtime window for the production HMI."""
    return jsonify(get_db().get_downtime_status())


@app.route('/api/downtime/predictive', methods=['POST'])
def api_predictive_downtime():
    """Schedule a future preventive window when the HMI predicts a fault."""
    payload = request.get_json(silent=True) or {}
    try:
        temperature = float(payload['temperature'])
    except (KeyError, TypeError, ValueError):
        return jsonify({'error': 'A numeric temperature is required.'}), 400

    reason = str(payload.get('reason') or 'HMI temperature trend predicts a fault')[:240]
    db = get_db()
    part_id = db.get_part_id_by_name(str(payload.get('part_name') or ''))
    status = db.schedule_predictive_line_downtime(temperature, reason, part_id)
    return jsonify(status), 201


@app.route('/api/downtime/events', methods=['GET', 'POST'])
def api_record_downtime_event():
    """Record an unexpected HMI fault as a standalone CMMS incident."""
    if request.method == 'GET':
        return jsonify([dict(event) for event in get_db().get_recent_downtime_events(100)])
    payload = request.get_json(silent=True) or {}
    try:
        temperature = float(payload['temperature'])
    except (KeyError, TypeError, ValueError):
        return jsonify({'error': 'A numeric temperature is required.'}), 400
    reason = str(payload.get('reason') or 'Unexpected HMI fault')[:300]
    db = get_db()
    part_id = db.get_part_id_by_name(str(payload.get('part_name') or ''))
    event_id = db.record_downtime_event(
        'Unexpected Fault', datetime.now().isoformat(), reason, 'HMI fault monitor',
        part_id=part_id, temperature=temperature
    )
    return jsonify({'event_id': event_id, 'status': 'Active'}), 201


@app.route('/api/downtime/events/<int:event_id>/resolve', methods=['POST'])
def api_resolve_downtime_event(event_id):
    if not get_db().resolve_downtime_event(event_id):
        return jsonify({'error': 'Active incident not found.'}), 404
    return jsonify({'event_id': event_id, 'status': 'Resolved'})


@app.teardown_appcontext
def close_db(error):
    """Close database connection for this request"""
    db = getattr(g, '_database', None)
    if db is not None:
        db.close()


if __name__ == '__main__':
    print("\n" + "="*60)
    print("Ball Pen Production Line - CMMS Web Application")
    print("="*60)
    print("\nStarting web server...")
    print("Open your browser and go to: http://localhost:5000")
    print("\nPress Ctrl+C to stop the server")
    print("="*60 + "\n")

    # The Werkzeug reloader starts a second process. Keeping it off avoids
    # multiple Flask processes contending for the same SQLite file.
    app.run(debug=True, host='localhost', port=5000, use_reloader=False)
