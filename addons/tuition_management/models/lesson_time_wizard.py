# -*- coding: utf-8 -*-
from datetime import datetime, time, timedelta

import pytz
from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import UserError

from .user_permission import require_permission

EDITABLE_LESSON_STATUSES = ('scheduled', 'completed')


class LessonTimeEditWizard(models.TransientModel):
    """Change the start time and/or duration of one lesson, keeping its date.

    Tutor payroll pays a lesson for stop_datetime - start_datetime, so the new
    duration is what the tutor is paid for. The time is locked once the lesson
    is in a payroll run (see ClassScheduleOccurrenceTutorPayment.write)."""
    _name = 'lesson.time.edit.wizard'
    _description = 'Edit Lesson Time'

    occurrence_id = fields.Many2one('class.schedule.occurrence', string='Lesson', required=True)
    # Time is entered in the lesson's own timezone (as in the Cancel Lesson
    # wizard), not the browser's.
    lesson_timezone = fields.Char(string='Lesson Timezone', compute='_compute_lesson_info')
    lesson_time_display = fields.Char(related='occurrence_id.lesson_time_display', string='Current Lesson Time')
    current_duration = fields.Integer(string='Current Duration (Minutes)', compute='_compute_lesson_info')
    new_lesson_hour = fields.Selection([(str(h), str(h)) for h in range(1, 13)], string='Hour')
    new_lesson_minute = fields.Selection([('%02d' % m, '%02d' % m) for m in range(60)], string='Minute')
    new_lesson_ampm = fields.Selection([('am', 'AM'), ('pm', 'PM')], string='AM/PM')
    new_duration = fields.Integer(string='Duration (Minutes)')
    reason = fields.Char(string='Reason',
                         help='Why the time changed, e.g. "Class ran 30 minutes only". Logged on the course.')
    new_start = fields.Datetime(string='New Start (UTC)', compute='_compute_new_times')
    new_stop = fields.Datetime(string='New End (UTC)', compute='_compute_new_times')

    @api.depends('occurrence_id')
    def _compute_lesson_info(self):
        for wiz in self:
            occ = wiz.occurrence_id
            wiz.lesson_timezone = occ._get_lesson_tz_name() if occ else 'UTC'
            wiz.current_duration = occ._lesson_duration_minutes() if occ else 0

    def _tz(self):
        try:
            return pytz.timezone(self.lesson_timezone or 'UTC')
        except pytz.UnknownTimeZoneError:
            return pytz.utc

    @api.depends('occurrence_id', 'new_lesson_hour', 'new_lesson_minute', 'new_lesson_ampm',
                 'new_duration', 'lesson_timezone')
    def _compute_new_times(self):
        for wiz in self:
            occ = wiz.occurrence_id
            if not (occ.start_datetime and wiz.new_lesson_hour and wiz.new_lesson_minute
                    and wiz.new_lesson_ampm):
                wiz.new_start = wiz.new_stop = False
                continue
            tz = wiz._tz()
            # The date stays the lesson's own local date; only the time changes.
            local_date = pytz.utc.localize(occ.start_datetime).astimezone(tz).date()
            hour = int(wiz.new_lesson_hour) % 12 + (12 if wiz.new_lesson_ampm == 'pm' else 0)
            naive = datetime.combine(local_date, time(hour, int(wiz.new_lesson_minute)))
            wiz.new_start = tz.localize(naive).astimezone(pytz.utc).replace(tzinfo=None)
            wiz.new_stop = wiz.new_start + timedelta(minutes=wiz.new_duration or 0)

    def _fmt_local(self, dt):
        return pytz.utc.localize(dt).astimezone(self._tz()).strftime('%d %b %Y %I:%M %p')

    def action_confirm(self):
        self.ensure_one()
        require_permission(self.env.user, 'lesson_time_edit')
        occ = self.occurrence_id
        occ._check_lesson_time_editable()
        if not self.new_start:
            raise UserError('Please select the hour, minute and AM/PM for the lesson.')
        if not 5 <= (self.new_duration or 0) <= 600:
            raise UserError('The duration must be between 5 and 600 minutes.')
        if not (self.reason or '').strip():
            raise UserError('Please enter the reason for the time change.')
        if self.new_start == occ.start_datetime and self.new_stop == occ.stop_datetime:
            raise UserError('The new time and duration are the same as the current ones.')

        conflicts = occ._find_tutor_time_conflicts(self.new_start, self.new_stop)
        if conflicts:
            lines = '\n'.join('• %s (%s)' % (c.name or '?', c.lesson_time_display or '')
                              for c in conflicts[:5])
            raise UserError(
                'Tutor %s already has a lesson at that time:\n\n%s\n\n'
                'Please choose a different time.' % (occ.tutor_id.name, lines))

        old_start, old_stop = occ.start_datetime, occ.stop_datetime
        old_minutes = occ._lesson_duration_minutes()
        occ.with_context(allow_lesson_time_edit=True).write({
            'start_datetime': self.new_start,
            'stop_datetime': self.new_stop,
        })
        # A demo lesson's time is driven by its demo session; keep it in step so
        # a later edit of the demo doesn't push the old time back.
        demo = self.env['demo.session'].sudo().search(
            [('schedule_occurrence_id', '=', occ.id)], limit=1)
        if demo:
            demo.with_context(from_lesson_sync=True).write({
                'scheduled_datetime': self.new_start,
                'duration_minutes': self.new_duration,
            })

        if occ.course_id:
            occ.course_id.message_post(
                body=Markup(
                    '<b>Lesson Time Changed</b> — %s<br/>'
                    'Changed by: <b>%s</b><br/>'
                    '• <b>Time:</b> %s (%s min) → %s (%s min), %s<br/>'
                    '• <b>Reason:</b> %s'
                ) % (
                    occ.name or '—', self.env.user.name,
                    self._fmt_local(old_start) if old_start else '—', old_minutes,
                    self._fmt_local(self.new_start), self.new_duration,
                    self.lesson_timezone, self.reason.strip(),
                ),
                subtype_xmlid='mail.mt_note',
            )
        return {'type': 'ir.actions.act_window_close'}


class ClassScheduleOccurrenceTimeEdit(models.Model):
    _inherit = 'class.schedule.occurrence'

    def _lesson_duration_minutes(self):
        self.ensure_one()
        if self.start_datetime and self.stop_datetime and self.stop_datetime > self.start_datetime:
            return int((self.stop_datetime - self.start_datetime).total_seconds() // 60)
        return 60

    def _check_lesson_time_editable(self):
        for occ in self:
            if occ.lesson_status not in EDITABLE_LESSON_STATUSES:
                raise UserError('Only scheduled or completed lessons can have their time changed.')
            occ._check_not_in_payroll_run()

    def _find_tutor_time_conflicts(self, start, stop):
        """Other non-cancelled lessons of this lesson's tutor overlapping [start, stop)."""
        self.ensure_one()
        if not self.tutor_id:
            return self.browse()
        return self.search([
            ('id', '!=', self.id),
            ('tutor_id', '=', self.tutor_id.id),
            ('lesson_status', '!=', 'cancelled'),
            ('start_datetime', '<', stop),
            ('stop_datetime', '>', start),
        ], order='start_datetime')

    def action_edit_lesson_time(self):
        self.ensure_one()
        require_permission(self.env.user, 'lesson_time_edit')
        self._check_lesson_time_editable()
        if not self.start_datetime:
            raise UserError('This lesson has no start time to edit.')
        try:
            tz = pytz.timezone(self._get_lesson_tz_name())
        except pytz.UnknownTimeZoneError:
            tz = pytz.utc
        local_dt = pytz.utc.localize(self.start_datetime).astimezone(tz)
        wizard = self.env['lesson.time.edit.wizard'].create({
            'occurrence_id': self.id,
            'new_lesson_hour': str(local_dt.hour % 12 or 12),
            'new_lesson_minute': '%02d' % local_dt.minute,
            'new_lesson_ampm': 'am' if local_dt.hour < 12 else 'pm',
            'new_duration': self._lesson_duration_minutes(),
        })
        return {
            'type': 'ir.actions.act_window', 'name': 'Edit Lesson Time',
            'res_model': 'lesson.time.edit.wizard', 'view_mode': 'form',
            'res_id': wizard.id, 'target': 'new',
        }
