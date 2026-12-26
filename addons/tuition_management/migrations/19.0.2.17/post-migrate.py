# -*- coding: utf-8 -*-
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    # Lessons of a recurring schedule are regular lessons. Some were left
    # flagged "Rescheduled" after coordinators edited the schedule (e.g. changed
    # the tutor). Real reschedules always link the cancelled lesson they
    # replace (rescheduled_from_id), so only unlinked, still-scheduled lessons
    # are cleared; completed/cancelled lessons are history and left alone.
    cr.execute("""
        UPDATE class_schedule_occurrence o
           SET is_rescheduled = FALSE
          FROM class_schedule s
         WHERE o.schedule_id = s.id
           AND s.schedule_type = 'recurring'
           AND o.is_rescheduled
           AND o.rescheduled_from_id IS NULL
           AND o.lesson_status = 'scheduled'
    """)
    _logger.info("Cleared wrong 'Rescheduled' flag on %s recurring lesson(s)", cr.rowcount)

    # A recurring schedule is never a reschedule: drop flags left over from
    # when it was a one-time "Reschedule" session.
    cr.execute("""
        UPDATE class_schedule
           SET is_reschedule = FALSE,
               rescheduled_from_id = NULL
         WHERE schedule_type = 'recurring'
           AND (is_reschedule OR rescheduled_from_id IS NOT NULL)
    """)
    _logger.info("Cleared stale reschedule flags on %s recurring schedule(s)", cr.rowcount)
