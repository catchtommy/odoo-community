# -*- coding: utf-8 -*-
import logging

_logger = logging.getLogger(__name__)


def _column_exists(cr, table, column):
    cr.execute("""
        SELECT 1 FROM information_schema.columns
         WHERE table_name = %s AND column_name = %s
    """, (table, column))
    return bool(cr.fetchone())


def _table_exists(cr, table):
    cr.execute("SELECT 1 FROM information_schema.tables WHERE table_name = %s", (table,))
    return bool(cr.fetchone())


def migrate(cr, version):
    """Virtual-class data moves off the lesson (class.schedule.occurrence)
    onto virtual.classroom.session: the BBB room a lesson ran in, when its
    auto-recording started, its recording viewers, and the links from its
    recordings and join-log rows. The old lesson columns and relation table
    still exist here; Odoo drops them at the end of the upgrade."""
    has_room = _column_exists(cr, 'class_schedule_occurrence', 'bbb_record_meeting_id')
    has_started = _column_exists(cr, 'class_schedule_occurrence', 'recording_started_at')
    has_viewers = _table_exists(cr, 'class_occurrence_recording_viewer_rel')

    # Every lesson that has virtual-class data gets one session.
    sources = []
    if has_room or has_started:
        cond = ' OR '.join(
            ['%s IS NOT NULL' % c for c, ok in
             (('bbb_record_meeting_id', has_room), ('recording_started_at', has_started)) if ok])
        sources.append('SELECT id FROM class_schedule_occurrence WHERE %s' % cond)
    sources.append('SELECT occurrence_id FROM virtual_classroom_recording WHERE occurrence_id IS NOT NULL')
    sources.append('SELECT occurrence_id FROM virtual_classroom_join_log WHERE occurrence_id IS NOT NULL')
    if has_viewers:
        sources.append('SELECT occurrence_id FROM class_occurrence_recording_viewer_rel')

    cr.execute("""
        INSERT INTO virtual_classroom_session
               (occurrence_id, course_id, meeting_id, provider, bbb_meeting_id, recording_started_at,
                create_uid, create_date, write_uid, write_date)
        SELECT o.id, o.course_id, o.virtual_meeting_id,
               CASE WHEN %(room)s IS NOT NULL THEN 'bbb'
                    ELSE (SELECT l.provider FROM virtual_classroom_join_log l
                           WHERE l.occurrence_id = o.id AND l.provider IS NOT NULL
                           ORDER BY l.joined_at DESC LIMIT 1) END,
               %(room)s, %(started)s,
               1, now() at time zone 'UTC', 1, now() at time zone 'UTC'
          FROM class_schedule_occurrence o
         WHERE o.id IN (%(sources)s)
           AND NOT EXISTS (SELECT 1 FROM virtual_classroom_session s WHERE s.occurrence_id = o.id)
    """ % {
        'room': 'o.bbb_record_meeting_id' if has_room else 'NULL',
        'started': 'o.recording_started_at' if has_started else 'NULL',
        'sources': ' UNION '.join(sources),
    })
    _logger.info('Created %s virtual class session(s) from lesson data', cr.rowcount)

    for table in ('virtual_classroom_recording', 'virtual_classroom_join_log'):
        cr.execute("""
            UPDATE %s t SET session_id = s.id
              FROM virtual_classroom_session s
             WHERE s.occurrence_id = t.occurrence_id AND t.session_id IS NULL
        """ % table)
        _logger.info('Linked %s %s row(s) to sessions', cr.rowcount, table)
        cr.execute('SELECT count(*) FROM %s WHERE session_id IS NULL' % table)
        if not cr.fetchone()[0]:
            cr.execute('ALTER TABLE %s ALTER COLUMN session_id SET NOT NULL' % table)

    if has_viewers:
        cr.execute("""
            INSERT INTO virtual_classroom_session_viewer_rel (session_id, tutor_id)
            SELECT s.id, r.tutor_id
              FROM class_occurrence_recording_viewer_rel r
              JOIN virtual_classroom_session s ON s.occurrence_id = r.occurrence_id
            ON CONFLICT DO NOTHING
        """)
        _logger.info('Copied %s recording viewer(s) to sessions', cr.rowcount)
        # The lesson's old viewers relation is no longer used by any field.
        cr.execute('DROP TABLE class_occurrence_recording_viewer_rel')
