# -*- coding: utf-8 -*-
import logging
from datetime import timedelta

from odoo import SUPERUSER_ID, api, fields

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Pauses used to delete their lessons and now hide them. Add the hidden
    lessons of the pauses that haven't ended, so that changing or removing one
    puts its lessons back."""
    env = api.Environment(cr, SUPERUSER_ID, {})
    today = fields.Date.today()
    # A day of margin covers every timezone; lessons already past are skipped.
    pauses = env['course.pause'].search([('date_to', '>=', today - timedelta(days=1))])
    for pause in pauses.filtered(lambda p: p.course_id.status not in ('completed', 'cancelled')):
        kept = {(o.schedule_id.id, o._schedule_local_date())
                for o in pause.course_id._lessons_between(pause.date_from, pause.date_to)}
        vals_list = []
        for schedule in pause.course_id.schedule_ids.filtered(lambda s: s.status != 'cancelled'):
            if schedule.schedule_type == 'one_time':
                day = schedule.schedule_date
                if (day and pause.date_from <= day <= pause.date_to and (schedule.id, day) not in kept
                        and schedule._lesson_start_utc(day) > fields.Datetime.now()):
                    vals_list.append(dict(schedule._one_time_lesson_vals(), active=False))
            elif schedule.start_date and schedule.end_date:
                day = max(pause.date_from, schedule.start_date)
                while day <= min(pause.date_to, schedule.end_date):
                    if (schedule.id, day) not in kept:
                        vals_list += schedule._recurring_lesson_vals(day, day)
                    day += timedelta(days=1)
        env['class.schedule.occurrence'].create(vals_list)
        _logger.info('Course pause %s: %s hidden lesson(s) added', pause.id, len(vals_list))
    # Now counted from the hidden lessons.
    cr.execute("ALTER TABLE course_pause DROP COLUMN IF EXISTS removed_lesson_count")
