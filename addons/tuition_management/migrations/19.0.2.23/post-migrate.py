# -*- coding: utf-8 -*-
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Virtual Classroom › Virtual Meetings now lists one row per class
    (virtual.classroom.session), with when it was first and last started.

    Past lessons deliberately get no row: when they were actually started
    online was never recorded, and guessing (e.g. from the shared BBB room's
    last sync, the same for every lesson of a course) would show wrong times.
    The list fills up from the first class started after the upgrade; past
    rooms stay visible to admins under Virtual Classroom › Rooms.

    Only sessions that already exist (made by the previous versions of this
    feature, never in a database coming from 19.0.2.19 or earlier) get their
    start time filled in."""
    cr.execute("""
        UPDATE virtual_classroom_session
           SET started_at = COALESCE(recording_started_at, last_started_at, create_date)
         WHERE started_at IS NULL
    """)
    seeded = cr.rowcount
    cr.execute("""
        UPDATE virtual_classroom_session
           SET last_started_at = started_at
         WHERE last_started_at IS NULL
    """)
    _logger.info('Virtual classes: start time filled on %s existing session(s)', seeded)
