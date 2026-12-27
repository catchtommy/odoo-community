# -*- coding: utf-8 -*-
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Sessions now keep every BBB room a lesson ran in (bbb_room_ids) and
    when it was last started (last_started_at). Seed both from the single
    room and first start time stored so far."""
    cr.execute("""
        UPDATE virtual_classroom_session
           SET bbb_room_ids = ',' || bbb_meeting_id || ','
         WHERE bbb_meeting_id IS NOT NULL AND bbb_meeting_id != ''
           AND (bbb_room_ids IS NULL OR bbb_room_ids = '')
    """)
    rooms = cr.rowcount
    cr.execute("""
        UPDATE virtual_classroom_session
           SET last_started_at = recording_started_at
         WHERE last_started_at IS NULL AND recording_started_at IS NOT NULL
    """)
    _logger.info('Virtual class sessions: seeded rooms on %s, last start on %s', rooms, cr.rowcount)
