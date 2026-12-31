# -*- coding: utf-8 -*-
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Pauses no longer have a status: one that is called off is now deleted.
    Delete those called off before, or they would count as pauses again. Their
    lessons were already put back, and the course's messages keep the history."""
    cr.execute("""
        SELECT 1 FROM information_schema.columns
         WHERE table_name = 'course_pause' AND column_name = 'state'
    """)
    if cr.fetchone():
        cr.execute("DELETE FROM course_pause WHERE state = 'called_off'")
        _logger.info('Course pauses: %s called-off pause(s) deleted', cr.rowcount)
