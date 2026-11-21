import sqlite3
import threading
import calendar
from datetime import datetime, timedelta
from pathlib import Path


class CMmsDatabase:
    _initialized_databases = set()
    _schema_lock = threading.Lock()

    def __init__(self, db_path=None):
        database_path = Path(db_path) if db_path else Path(__file__).with_name("cmms.db")
        if not database_path.is_absolute():
            database_path = Path(__file__).resolve().parent / database_path
        self.db_path = str(database_path.resolve())
        self.conn = None
        self.cursor = None
        self.init_db()

    def init_db(self):
        self.conn = sqlite3.connect(self.db_path, timeout=30)
        self.conn.execute("PRAGMA busy_timeout = 30000")
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.row_factory = sqlite3.Row
        self.cursor = self.conn.cursor()
        self.create_tables()

    def create_tables(self):
        if self.db_path in self._initialized_databases:
            return

        with self._schema_lock:
            if self.db_path in self._initialized_databases:
                return

            # WAL permits dashboard reads while a maintenance form writes. The
            # busy timeout above also lets concurrent writers wait briefly.
            self.cursor.execute("PRAGMA journal_mode = WAL")
            self.cursor.execute('''
                CREATE TABLE IF NOT EXISTS parts (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL UNIQUE,
                    description TEXT,
                    location TEXT,
                    part_number TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            self.cursor.execute('''
                CREATE TABLE IF NOT EXISTS maintenance_records (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    part_id INTEGER NOT NULL,
                    last_changed TIMESTAMP,
                    next_scheduled_change TIMESTAMP,
                    change_frequency_days INTEGER,
                    performed_by TEXT,
                    notes TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (part_id) REFERENCES parts (id)
                )
            ''')

            self.cursor.execute('''
                CREATE TABLE IF NOT EXISTS maintenance_instructions (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    part_id INTEGER NOT NULL,
                    instruction_text TEXT NOT NULL,
                    step_number INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (part_id) REFERENCES parts (id)
                )
            ''')

            self.cursor.execute('''
                CREATE TABLE IF NOT EXISTS change_history (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    part_id INTEGER NOT NULL,
                    changed_by TEXT NOT NULL,
                    changed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    reason TEXT,
                    notes TEXT
                )
            ''')

            self.cursor.execute('''
                CREATE TABLE IF NOT EXISTS downtime_schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    part_id INTEGER NOT NULL,
                    start_at TEXT NOT NULL,
                    end_at TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'CMMS Preventive Maintenance',
                    reason TEXT,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (part_id) REFERENCES parts (id)
                )
            ''')

            self.cursor.execute('''
                CREATE TABLE IF NOT EXISTS line_downtime_schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    start_at TEXT NOT NULL,
                    end_at TEXT NOT NULL,
                    source TEXT NOT NULL,
                    reason TEXT,
                    temperature REAL,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
                )
            ''')

            self.cursor.execute('''
                CREATE TABLE IF NOT EXISTS downtime_rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    part_id INTEGER NOT NULL,
                    title TEXT NOT NULL,
                    start_at TEXT NOT NULL,
                    duration_minutes INTEGER NOT NULL,
                    recurrence_every INTEGER NOT NULL DEFAULT 1,
                    recurrence_unit TEXT NOT NULL DEFAULT 'once',
                    repeat_until TEXT,
                    reason TEXT,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (part_id) REFERENCES parts (id)
                )
            ''')

            self.cursor.execute('''
                CREATE TABLE IF NOT EXISTS downtime_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    part_id INTEGER,
                    event_type TEXT NOT NULL,
                    detected_at TEXT NOT NULL,
                    resolved_at TEXT,
                    status TEXT NOT NULL,
                    source TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    temperature REAL,
                    schedule_id INTEGER,
                    created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
                    FOREIGN KEY (part_id) REFERENCES parts (id)
                )
            ''')

            self.conn.commit()
            self._initialized_databases.add(self.db_path)

    def close(self):
        if self.conn:
            try:
                if self.conn.in_transaction:
                    self.conn.rollback()
            finally:
                self.conn.close()
                self.conn = None

    def add_part(self, name, description, location, part_number):
        try:
            self.cursor.execute('''
                INSERT INTO parts (name, description, location, part_number)
                VALUES (?, ?, ?, ?)
            ''', (name, description, location, part_number))
            self.conn.commit()
            return self.cursor.lastrowid
        except sqlite3.IntegrityError:
            print(f"Part '{name}' already exists.")
            return None

    def get_all_parts(self):
        self.cursor.execute('SELECT * FROM parts ORDER BY name')
        return self.cursor.fetchall()

    def get_part(self, part_id):
        self.cursor.execute('SELECT * FROM parts WHERE id = ?', (part_id,))
        return self.cursor.fetchone()

    def get_part_id_by_name(self, name):
        self.cursor.execute('SELECT id FROM parts WHERE lower(name) = lower(?) LIMIT 1', (name,))
        row = self.cursor.fetchone()
        return row['id'] if row else None

    def update_maintenance_record(self, part_id, last_changed, change_frequency_days,
                                  performed_by, notes=None):
        next_scheduled = datetime.fromisoformat(last_changed) + timedelta(days=change_frequency_days)

        self.cursor.execute('''
            INSERT OR REPLACE INTO maintenance_records
            (part_id, last_changed, next_scheduled_change, change_frequency_days, performed_by, notes, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, CURRENT_TIMESTAMP)
        ''', (part_id, last_changed, next_scheduled.isoformat(),
              change_frequency_days, performed_by, notes))

        self.cursor.execute('''
            INSERT INTO change_history (part_id, changed_by, reason, notes)
            VALUES (?, ?, ?, ?)
        ''', (part_id, performed_by, 'Maintenance', notes))

        self.conn.commit()

    def schedule_preventive_downtime(self, part_id, start_at, end_at, reason=None):
        """Replace a part's future preventive window with the latest plan."""
        self.cursor.execute('''
            DELETE FROM downtime_schedules
            WHERE part_id = ? AND start_at > ?
        ''', (part_id, datetime.now().isoformat()))
        self.cursor.execute('''
            INSERT INTO downtime_schedules (part_id, start_at, end_at, source, reason)
            VALUES (?, ?, ?, 'CMMS Preventive Maintenance', ?)
        ''', (part_id, start_at, end_at, reason))
        self.conn.commit()

    def add_downtime_rule(self, part_id, title, start_at, duration_minutes,
                          recurrence_every=1, recurrence_unit='once',
                          repeat_until=None, reason=None):
        allowed_units = {'once', 'minutes', 'hours', 'days', 'weeks', 'months', 'years'}
        if recurrence_unit not in allowed_units:
            raise ValueError('Unsupported recurrence unit')
        self.cursor.execute('''
            INSERT INTO downtime_rules
                (part_id, title, start_at, duration_minutes, recurrence_every,
                 recurrence_unit, repeat_until, reason)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (part_id, title, start_at, duration_minutes, recurrence_every,
              recurrence_unit, repeat_until, reason))
        self.conn.commit()
        return self.cursor.lastrowid

    def delete_downtime_rule(self, rule_id):
        self.cursor.execute('DELETE FROM downtime_rules WHERE id = ?', (rule_id,))
        self.conn.commit()
        return self.cursor.rowcount > 0

    def cancel_downtime(self, schedule_type, schedule_id):
        table_by_type = {
            'maintenance': 'downtime_schedules',
            'predictive': 'line_downtime_schedules',
            'rule': 'downtime_rules',
        }
        table = table_by_type.get(schedule_type)
        if not table:
            return False
        if schedule_type == 'predictive':
            self.cursor.execute('''
                UPDATE downtime_events
                SET status = 'Window Cancelled'
                WHERE schedule_id = ? AND status = 'Window Scheduled'
            ''', (schedule_id,))
        self.cursor.execute(f'DELETE FROM {table} WHERE id = ?', (schedule_id,))
        self.conn.commit()
        return self.cursor.rowcount > 0

    def record_downtime_event(self, event_type, detected_at, reason, source,
                              part_id=None, temperature=None, schedule_id=None, status=None):
        initial_status = status or ('Active' if event_type == 'Unexpected Fault' else 'Risk Reported')
        self.cursor.execute('''
            INSERT INTO downtime_events
                (part_id, event_type, detected_at, status, source, reason, temperature, schedule_id)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (part_id, event_type, detected_at, initial_status, source,
              reason, temperature, schedule_id))
        event_id = self.cursor.lastrowid
        self.conn.commit()
        return event_id

    def resolve_downtime_event(self, event_id, resolved_at=None):
        resolved_at = resolved_at or datetime.now().isoformat()
        self.cursor.execute('''
            UPDATE downtime_events
            SET status = 'Resolved', resolved_at = ?
            WHERE id = ? AND status = 'Active'
        ''', (resolved_at, event_id))
        self.conn.commit()
        return self.cursor.rowcount > 0

    def get_recent_downtime_events(self, limit=50):
        self.cursor.execute('''
            SELECT e.*, COALESCE(p.name, 'Production line A') AS part_name
            FROM downtime_events e
            LEFT JOIN parts p ON p.id = e.part_id
            ORDER BY e.detected_at DESC
            LIMIT ?
        ''', (int(limit),))
        return self.cursor.fetchall()

    def get_open_downtime_event_count(self):
        self.cursor.execute('''
            SELECT COUNT(*) FROM downtime_events
            WHERE status IN ('Active', 'Risk Reported')
        ''')
        return self.cursor.fetchone()[0]

    def get_downtime_rules(self):
        self.cursor.execute('''
            SELECT dr.*, p.name AS part_name
            FROM downtime_rules dr
            JOIN parts p ON p.id = dr.part_id
            WHERE dr.enabled = 1
            ORDER BY dr.start_at
        ''')
        now = datetime.now()
        rules = [dict(row) for row in self.cursor.fetchall()]
        for rule in rules:
            occurrence = self._next_rule_occurrence(rule, now)
            rule['next_start_at'] = occurrence['start_at'].isoformat() if occurrence else None
            rule['next_end_at'] = occurrence['end_at'].isoformat() if occurrence else None
        return rules

    def get_downtime_plan_count(self):
        now = datetime.now().isoformat()
        self.cursor.execute('SELECT COUNT(*) FROM downtime_schedules WHERE end_at > ?', (now,))
        one_time = self.cursor.fetchone()[0]
        self.cursor.execute('SELECT COUNT(*) FROM line_downtime_schedules WHERE end_at > ?', (now,))
        predictive = self.cursor.fetchone()[0]
        self.cursor.execute('SELECT COUNT(*) FROM downtime_rules WHERE enabled = 1')
        recurring = self.cursor.fetchone()[0]
        return one_time + predictive + recurring

    @staticmethod
    def _shift_months(value, months):
        month_index = value.year * 12 + (value.month - 1) + months
        year, month_offset = divmod(month_index, 12)
        month = month_offset + 1
        day = min(value.day, calendar.monthrange(year, month)[1])
        return value.replace(year=year, month=month, day=day)

    @classmethod
    def _next_rule_occurrence(cls, rule, reference):
        start = datetime.fromisoformat(rule['start_at'])
        duration = timedelta(minutes=int(rule['duration_minutes']))
        unit = rule['recurrence_unit']
        every = max(1, int(rule['recurrence_every'] or 1))
        until = datetime.fromisoformat(rule['repeat_until']).date() if rule.get('repeat_until') else None

        if unit == 'once':
            candidates = [start]
        elif unit in {'minutes', 'hours', 'days', 'weeks'}:
            unit_seconds = {'minutes': 60, 'hours': 3600, 'days': 86400, 'weeks': 604800}[unit]
            step = timedelta(seconds=unit_seconds * every)
            if start >= reference:
                candidate = start
            else:
                elapsed = (reference - start).total_seconds()
                count = max(0, int(elapsed // step.total_seconds()))
                candidate = start + step * count
                if candidate + duration <= reference:
                    candidate += step
            candidates = [candidate]
        else:
            period_months = every if unit == 'months' else every * 12
            month_delta = (reference.year - start.year) * 12 + reference.month - start.month
            count = max(0, month_delta // period_months)
            candidate = cls._shift_months(start, count * period_months)
            while candidate + duration <= reference:
                count += 1
                candidate = cls._shift_months(start, count * period_months)
            if candidate > reference and count > 0:
                count -= 1
                candidate = cls._shift_months(start, count * period_months)
                if candidate + duration <= reference:
                    count += 1
                    candidate = cls._shift_months(start, count * period_months)
            candidates = [candidate]

        candidate = candidates[0]
        if until and candidate.date() > until:
            return None
        if candidate + duration <= reference:
            if unit == 'once':
                return None
            if unit in {'minutes', 'hours', 'days', 'weeks'}:
                candidate += step
            else:
                candidate = cls._shift_months(candidate, period_months)
            if until and candidate.date() > until:
                return None
        return {
            'start_at': candidate,
            'end_at': candidate + duration,
            'rule_id': rule['id'],
            'part_id': rule['part_id'],
            'part_name': rule['part_name'],
            'title': rule['title'],
            'source': 'CMMS downtime calendar',
            'reason': rule['reason'] or rule['title'],
            'temperature': None,
            'recurrence_every': every,
            'recurrence_unit': unit,
        }

    def get_downtime_status(self):
        now_dt = datetime.now()
        now = now_dt.isoformat()
        self.cursor.execute('''
            SELECT ds.*, p.name AS part_name FROM downtime_schedules ds
            JOIN parts p ON p.id = ds.part_id
            WHERE ds.end_at > ?
            ORDER BY ds.start_at
        ''', (now,))
        rows = [dict(row) for row in self.cursor.fetchall()]
        self.cursor.execute('''
            SELECT id, start_at, end_at, source, reason, temperature,
                   'Production line A' AS part_name
            FROM line_downtime_schedules
            WHERE end_at > ?
            ORDER BY start_at
        ''', (now,))
        rows.extend(dict(row) for row in self.cursor.fetchall())
        for rule in self.get_downtime_rules():
            occurrence = self._next_rule_occurrence(rule, now_dt)
            if occurrence:
                rows.append({
                    **occurrence,
                    'start_at': occurrence['start_at'].isoformat(),
                    'end_at': occurrence['end_at'].isoformat(),
                })
        rows.sort(key=lambda row: row['start_at'])
        active = next((row for row in rows if row['start_at'] <= now < row['end_at']), None)
        upcoming = next((row for row in rows if row['start_at'] > now), None)
        scheduled = [row for row in rows if row['start_at'] > now]
        return {'active': active, 'upcoming': upcoming, 'scheduled': scheduled}

    def get_downtime_schedules(self, window_start=None, window_end=None):
        """List windows overlapping a requested calendar range."""
        now = datetime.now()
        window_start = window_start or now
        window_end = window_end or (window_start + timedelta(days=90))
        start_iso, end_iso = window_start.isoformat(), window_end.isoformat()
        self.cursor.execute('''
            SELECT ds.id, ds.part_id, ds.start_at, ds.end_at, ds.source, ds.reason,
                   NULL AS temperature, p.name AS part_name
            FROM downtime_schedules ds
            JOIN parts p ON p.id = ds.part_id
            WHERE ds.end_at >= ? AND ds.start_at <= ?
        ''', (start_iso, end_iso))
        schedules = [dict(row) for row in self.cursor.fetchall()]
        for schedule in schedules:
            schedule['cancel_type'] = 'maintenance'
        self.cursor.execute('''
            SELECT id, NULL AS part_id, start_at, end_at, source, reason, temperature,
                   'Production line A' AS part_name
            FROM line_downtime_schedules
            WHERE end_at >= ? AND start_at <= ?
        ''', (start_iso, end_iso))
        line_schedules = [dict(row) for row in self.cursor.fetchall()]
        for schedule in line_schedules:
            schedule['cancel_type'] = 'predictive'
        schedules.extend(line_schedules)

        for rule in self.get_downtime_rules():
            occurrence = self._next_rule_occurrence(rule, window_start)
            while occurrence and occurrence['start_at'] <= window_end:
                if occurrence['end_at'] >= window_start:
                    schedules.append({
                        **occurrence,
                        'start_at': occurrence['start_at'].isoformat(),
                        'end_at': occurrence['end_at'].isoformat(),
                        'cancel_type': 'rule',
                    })
                if rule['recurrence_unit'] == 'once':
                    break
                occurrence = self._next_rule_occurrence(rule, occurrence['end_at'])

        for schedule in schedules:
            start_at = datetime.fromisoformat(schedule['start_at'])
            end_at = datetime.fromisoformat(schedule['end_at'])
            if start_at <= now < end_at:
                schedule['status'] = 'Active'
            elif start_at > now:
                schedule['status'] = 'Upcoming'
            else:
                schedule['status'] = 'Completed'
        return sorted(schedules, key=lambda schedule: schedule['start_at'])

    def schedule_predictive_line_downtime(self, temperature, reason, part_id=None):
        """Plan a preventive line window shortly after an HMI warning."""
        now = datetime.now()
        now_iso = now.isoformat()
        self.cursor.execute('''
            SELECT * FROM line_downtime_schedules
            WHERE start_at <= ? AND end_at > ? ORDER BY start_at LIMIT 1
        ''', (now_iso, now_iso))
        existing = self.cursor.fetchone()
        if existing:
            schedule_id = existing['id']
        else:
            self.cursor.execute('''
                UPDATE downtime_events
                SET status = 'Superseded by a newer warning'
                WHERE schedule_id IN (
                    SELECT id FROM line_downtime_schedules
                    WHERE source = 'HMI predictive warning' AND start_at > ?
                ) AND status = 'Window Scheduled'
            ''', (now_iso,))

            self.cursor.execute('''
                DELETE FROM line_downtime_schedules
                WHERE source = 'HMI predictive warning' AND start_at > ?
            ''', (now_iso,))

            start_at = now + timedelta(minutes=5)
            self.cursor.execute('''
                INSERT INTO line_downtime_schedules
                    (start_at, end_at, source, reason, temperature)
                VALUES (?, ?, 'HMI predictive warning', ?, ?)
            ''', (start_at.isoformat(), (start_at + timedelta(minutes=30)).isoformat(), reason, temperature))
            schedule_id = self.cursor.lastrowid
            self.conn.commit()

        event_id = self.record_downtime_event(
            'Predictive Fault Risk', now_iso, reason, 'HMI temperature monitor',
            part_id=part_id, temperature=temperature, schedule_id=schedule_id,
            status='Window Scheduled'
        )
        status = self.get_downtime_status()
        status['event'] = {'id': event_id, 'status': 'Window Scheduled'}
        return status

    def get_maintenance_record(self, part_id):
        self.cursor.execute('''
            SELECT * FROM maintenance_records WHERE part_id = ?
        ''', (part_id,))
        return self.cursor.fetchone()

    def get_all_maintenance_records(self):
        self.cursor.execute('''
            SELECT mr.*, p.name FROM maintenance_records mr
            JOIN parts p ON mr.part_id = p.id
            ORDER BY mr.next_scheduled_change
        ''')
        return self.cursor.fetchall()

    def add_instruction(self, part_id, instruction_text, step_number):
        self.cursor.execute('''
            INSERT INTO maintenance_instructions (part_id, instruction_text, step_number)
            VALUES (?, ?, ?)
        ''', (part_id, instruction_text, step_number))
        self.conn.commit()
        return self.cursor.lastrowid

    def get_instructions(self, part_id):
        self.cursor.execute('''
            SELECT * FROM maintenance_instructions
            WHERE part_id = ?
            ORDER BY step_number
        ''', (part_id,))
        return self.cursor.fetchall()

    def get_change_history(self, part_id):
        self.cursor.execute('''
            SELECT * FROM change_history
            WHERE part_id = ?
            ORDER BY changed_at DESC
        ''', (part_id,))
        return self.cursor.fetchall()

    def get_overdue_maintenance(self):
        today = datetime.now().isoformat()
        self.cursor.execute('''
            SELECT mr.*, p.name FROM maintenance_records mr
            JOIN parts p ON mr.part_id = p.id
            WHERE mr.next_scheduled_change < ?
            ORDER BY mr.next_scheduled_change
        ''', (today,))
        return self.cursor.fetchall()

    def get_upcoming_maintenance(self, days=30):
        today = datetime.now().isoformat()
        future_date = (datetime.now() + timedelta(days=days)).isoformat()
        self.cursor.execute('''
            SELECT mr.*, p.name FROM maintenance_records mr
            JOIN parts p ON mr.part_id = p.id
            WHERE mr.next_scheduled_change BETWEEN ? AND ?
            ORDER BY mr.next_scheduled_change
        ''', (today, future_date))
        return self.cursor.fetchall()
