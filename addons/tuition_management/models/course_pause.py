# -*- coding: utf-8 -*-
from datetime import datetime, time, timedelta

import pytz
from dateutil.relativedelta import relativedelta
from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

from .user_permission import require_permission

PAYMENT_REMINDER = 'the payment subscription must be changed manually to reflect this pause in the monthly payment.'


def _fmt_date(day):
    return day.strftime('%d %b %Y')


class CoursePause(models.Model):
    """A period, both days included, in which a course has no lessons.

    Its lessons on these days are hidden (``active`` off), not deleted, so that
    they come back exactly as they were when the pause is shortened or removed.
    Lessons a schedule generates on these days are created hidden too. Days are
    in the timezone of the lesson's schedule."""
    _name = 'course.pause'
    _description = 'Course Pause'
    _order = 'date_from desc, id desc'

    course_id = fields.Many2one('course.master', string='Course', required=True, ondelete='cascade', index=True)
    date_from = fields.Date(string='Pause From', required=True)
    date_to = fields.Date(string='Pause Until', required=True, help='Last day without classes.')
    reason = fields.Text(string='Reason')
    removed_lesson_count = fields.Integer(string='Lessons Removed', compute='_compute_removed_lesson_count')

    def _compute_removed_lesson_count(self):
        for rec in self:
            rec.removed_lesson_count = len(
                rec.course_id._lessons_between(rec.date_from, rec.date_to).filtered(lambda o: not o.active))

    @api.constrains('date_from', 'date_to')
    def _check_dates(self):
        for rec in self:
            if rec.date_to < rec.date_from:
                raise ValidationError('The last day of the pause must be on or after its first day.')


class CourseMasterPause(models.Model):
    _inherit = 'course.master'

    pause_ids = fields.One2many('course.pause', 'course_id', string='Pauses')
    current_pause_id = fields.Many2one(
        'course.pause', string='Current Pause', compute='_compute_current_pause',
        help='The pause running now, or else the next one.')
    pause_banner = fields.Char(compute='_compute_current_pause')
    is_paused = fields.Boolean(string='Paused Now', compute='_compute_current_pause', search='_search_is_paused')

    has_lessons_to_pause = fields.Boolean(
        compute='_compute_has_lessons_to_pause',
        help='The course has upcoming lessons. Without any, there is nothing to pause.')

    @api.depends('occurrence_ids.start_datetime', 'occurrence_ids.lesson_status', 'occurrence_ids.is_demo',
                 'occurrence_ids.active')
    def _compute_has_lessons_to_pause(self):
        upcoming = dict(self.env['class.schedule.occurrence'].sudo()._read_group([
            ('course_id', 'in', self._origin.ids), ('lesson_status', '=', 'scheduled'),
            ('is_demo', '=', False), ('start_datetime', '>=', fields.Datetime.now()),
        ], ['course_id'], ['__count']))
        for rec in self:
            rec.has_lessons_to_pause = bool(upcoming.get(rec._origin.sudo()))

    @api.depends('pause_ids.date_from', 'pause_ids.date_to',
                 'occurrence_ids.start_datetime', 'occurrence_ids.lesson_status', 'occurrence_ids.active')
    def _compute_current_pause(self):
        today = fields.Date.context_today(self)
        for rec in self:
            pause = rec.pause_ids.filtered(
                lambda p: p.date_to and p.date_to >= today).sorted('date_from')[:1]
            rec.current_pause_id = pause
            rec.is_paused = bool(pause) and pause.date_from <= today
            rec.pause_banner = False
            if pause:
                rec.pause_banner = '%s from %s until %s. %s' % (
                    'Paused' if rec.is_paused else 'Will be paused', _fmt_date(pause.date_from),
                    _fmt_date(pause.date_to), rec._first_class_text(pause.date_to))

    def _search_is_paused(self, operator, value):
        if operator != 'in':
            return NotImplemented
        today = fields.Date.context_today(self)
        paused = self.env['course.pause'].search([
            ('date_from', '<=', today), ('date_to', '>=', today)]).course_id
        domain = []
        if True in value:
            domain.append([('id', 'in', paused.ids)])
        if False in value:
            domain.append([('id', 'not in', paused.ids)])
        return fields.Domain.OR(domain)

    def _pause_ranges(self):
        """(first day, last day) of each pause of this course."""
        pauses = self.env['course.pause'].sudo().search([('course_id', 'in', self._origin.ids)])
        return [(p.date_from, p.date_to) for p in pauses]

    def _lessons_between(self, date_from, date_to):
        """This course's lessons on these days, hidden ones included, each in
        its own schedule's timezone."""
        lessons = self.env['class.schedule.occurrence'].sudo().with_context(active_test=False).search([
            ('course_id', '=', self._origin.id),
            # A day of margin each side covers every timezone.
            ('start_datetime', '>=', datetime.combine(date_from - timedelta(days=1), time.min)),
            ('start_datetime', '<', datetime.combine(date_to + timedelta(days=2), time.min)),
        ])
        return lessons.filtered(lambda o: date_from <= o._schedule_local_date() <= date_to)

    def _lessons_to_pause(self, date_from, date_to):
        """Upcoming lessons a pause removes. Lessons with a result (completed,
        cancelled, attendance marked) stay, and so do demos, which are managed
        from their demo session."""
        now = fields.Datetime.now()
        return self._lessons_between(date_from, date_to).filtered(
            lambda o: o.active and o.lesson_status == 'scheduled' and o.start_datetime >= now
            and not o.attendance_marked and not o.is_demo)

    def _lessons_to_restore(self, date_from=None, date_to=None):
        """Upcoming hidden lessons, except on the days that stay paused."""
        hidden = self.env['class.schedule.occurrence'].sudo().with_context(active_test=False).search([
            ('course_id', '=', self._origin.id), ('active', '=', False),
            ('start_datetime', '>=', fields.Datetime.now())])
        if not date_from:
            return hidden
        return hidden.filtered(lambda o: not date_from <= o._schedule_local_date() <= date_to)

    def _get_restore_clashes(self, lessons):
        """Why these hidden lessons can't return, or False: the tutor may have
        been booked elsewhere during the pause."""
        clashes = []
        for lesson in lessons:
            for clash in lesson.with_context(active_test=True)._find_tutor_time_conflicts(
                    lesson.start_datetime, lesson.stop_datetime)[:1]:
                clashes.append('• %s: %s (%s)' % (clash.tutor_id.name, clash.name, clash.lesson_time_display))
        if not clashes:
            return False
        more = '\n… and %d more.' % (len(clashes) - 5) if len(clashes) > 5 else ''
        return (
            'The lessons cannot be put back: the tutor already has other lessons at the '
            'same time.\n\n%s%s\n\nChange the tutor or time in the course\'s schedule, then try again.'
            % ('\n'.join(clashes[:5]), more))

    def _first_class_text(self, last_day, restored=None):
        """The first class after a pause ending on ``last_day``. ``restored``:
        hidden lessons that the change being previewed puts back."""
        self.ensure_one()
        lessons = self.env['class.schedule.occurrence'].sudo().search([
            ('course_id', '=', self._origin.id), ('lesson_status', '=', 'scheduled'), ('is_demo', '=', False),
            ('start_datetime', '>=', max(fields.Datetime.now(), datetime.combine(last_day, time.min))),
        ], limit=20)
        lessons = (lessons | (restored or lessons)).filtered(lambda o: o._schedule_local_date() > last_day)
        first = lessons.sorted('start_datetime')[:1]
        if not first:
            return 'There are no classes after the pause: check the end date of the course\'s schedule.'
        tz_name = first.schedule_id.timezone or 'UTC'
        local = pytz.utc.localize(first.start_datetime).astimezone(pytz.timezone(tz_name))
        return 'First class after the pause: %s (%s).' % (local.strftime('%a %d %b %Y, %H:%M'), tz_name)

    def _open_pause_wizard(self, name, model, context):
        return {
            'type': 'ir.actions.act_window', 'name': name, 'res_model': model,
            'view_mode': 'form', 'target': 'new', 'context': context,
        }

    def _check_can_pause(self):
        self.ensure_one()
        require_permission(self.env.user, 'course_edit')
        if self.status != 'active':
            raise UserError('Only an active course can be paused.')
        if self.current_pause_id:
            raise UserError('This course already has a pause from %s to %s. Use Change Pause to change it.' % (
                _fmt_date(self.current_pause_id.date_from), _fmt_date(self.current_pause_id.date_to)))
        if not self.has_lessons_to_pause:
            raise UserError('This course has no upcoming lessons, so there is nothing to pause.')

    def action_pause_course(self):
        self._check_can_pause()
        return self._open_pause_wizard('Pause Course', 'course.pause.wizard', {'default_course_id': self.id})

    def action_change_pause(self):
        self.ensure_one()
        require_permission(self.env.user, 'course_edit')
        if not self.current_pause_id:
            raise UserError('This course is not paused.')
        return self._open_pause_wizard(
            'Change Pause', 'course.pause.change.wizard', {'default_pause_id': self.current_pause_id.id})


class ClassSchedulePause(models.Model):
    _inherit = 'class.schedule'

    course_pause_banner = fields.Char(related='course_id.pause_banner')


class ClassScheduleOccurrencePause(models.Model):
    _inherit = 'class.schedule.occurrence'

    # Off while the course is paused on this day. Readonly: only a pause sets
    # it, and staff get no Archive action.
    active = fields.Boolean(default=True, readonly=True, copy=False, index=True)

    def _schedule_local_date(self):
        """The lesson's date in its schedule's timezone."""
        self.ensure_one()
        tz = pytz.timezone(self.schedule_id.timezone or 'UTC')
        return pytz.utc.localize(self.start_datetime).astimezone(tz).date()

    @api.constrains('start_datetime', 'course_id', 'lesson_status', 'active')
    def _check_course_not_paused(self):
        """No upcoming lesson may be put on a paused day, whichever way it is
        made: one-time session, reschedule or reverted cancellation."""
        now = fields.Datetime.now()
        upcoming = self.filtered(
            lambda o: o.active and o.course_id and o.lesson_status == 'scheduled' and not o.is_demo and o.start_datetime >= now)
        for course, lessons in upcoming.grouped('course_id').items():
            ranges = course._pause_ranges()
            if not ranges:
                continue
            for lesson in lessons:
                day = lesson._schedule_local_date()
                for first, last in ranges:
                    if first <= day <= last:
                        raise ValidationError(
                            'The course "%s" is paused from %s to %s, so it cannot have a lesson on %s. '
                            'Choose another date, or change the pause first.'
                            % (course.name, _fmt_date(first), _fmt_date(last), _fmt_date(day)))


class CoursePauseWizard(models.TransientModel):
    _name = 'course.pause.wizard'
    _description = 'Pause Course'

    course_id = fields.Many2one('course.master', string='Course', required=True, ondelete='cascade')
    date_from = fields.Date(string='Pause From')
    date_to = fields.Date(string='Pause Until', help='Last day without classes.')
    reason = fields.Text(string='Reason')
    lesson_ids = fields.Many2many('class.schedule.occurrence', string='Lessons to Remove', compute='_compute_lessons')
    lesson_count = fields.Integer(compute='_compute_lessons')
    preview = fields.Text(compute='_compute_lessons')

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        today = fields.Date.context_today(self)
        res.setdefault('date_from', today)
        res.setdefault('date_to', today + relativedelta(months=1, days=-1))
        return res

    @api.depends('course_id', 'date_from', 'date_to')
    def _compute_lessons(self):
        for wiz in self:
            valid = wiz.course_id and wiz.date_from and wiz.date_to and wiz.date_from <= wiz.date_to
            lessons = wiz.course_id._lessons_to_pause(wiz.date_from, wiz.date_to) if valid else False
            wiz.lesson_ids = lessons
            wiz.lesson_count = len(lessons or [])
            if not valid:
                wiz.preview = 'The last day of the pause must be on or after its first day.'
            elif not lessons:
                wiz.preview = 'There are no upcoming lessons in this period, so there is nothing to pause.'
            else:
                wiz.preview = 'Lessons removed: %d. %s' % (
                    len(lessons), wiz.course_id._first_class_text(wiz.date_to))

    def action_confirm(self):
        self.ensure_one()
        course, date_from, date_to = self.course_id, self.date_from, self.date_to
        course._check_can_pause()
        if not date_from or not date_to:
            raise UserError('Please enter the first and last day of the pause.')
        if date_to < date_from:
            raise UserError('The last day of the pause must be on or after its first day.')
        if date_from < fields.Date.context_today(self):
            raise UserError('A pause cannot start in the past. For lessons already missed, use Cancel Lesson.')
        reason = (self.reason or '').strip()
        if not reason:
            raise UserError('Please enter the reason for the pause.')

        lessons = course._lessons_to_pause(date_from, date_to)
        if not lessons:
            raise UserError('There are no upcoming lessons in this period, so there is nothing to pause.')
        self.env['course.pause'].sudo().create({
            'course_id': course.id, 'date_from': date_from, 'date_to': date_to, 'reason': reason})
        lessons.write({'active': False})

        course.message_post(
            body=Markup(
                '<b>Course Paused</b> — from %s until %s<br/>'
                'Paused by: <b>%s</b><br/>'
                'Reason: %s<br/>'
                'Lessons removed: <b>%s</b><br/>'
                'Reminder: %s'
            ) % (_fmt_date(date_from), _fmt_date(date_to), self.env.user.name, reason, len(lessons),
                 PAYMENT_REMINDER),
            subtype_xmlid='mail.mt_note',
        )
        return {'type': 'ir.actions.act_window_close'}


class CoursePauseChangeWizard(models.TransientModel):
    """Move the start or end of a pause, or remove it. Days that are no longer
    paused get their lessons back; newly paused days lose theirs."""
    _name = 'course.pause.change.wizard'
    _description = 'Change Course Pause'

    pause_id = fields.Many2one('course.pause', string='Pause', required=True, ondelete='cascade')
    has_started = fields.Boolean(compute='_compute_has_started')
    date_from = fields.Date(string='Pause From')
    date_to = fields.Date(string='Pause Until', help='Last day without classes.')
    preview = fields.Text(compute='_compute_preview')

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        pause = self.env['course.pause'].browse(res.get('pause_id'))
        if pause:
            res.setdefault('date_from', pause.date_from)
            res.setdefault('date_to', pause.date_to)
        return res

    @api.depends('pause_id')
    def _compute_has_started(self):
        today = fields.Date.context_today(self)
        for wiz in self:
            wiz.has_started = bool(wiz.pause_id) and wiz.pause_id.date_from < today

    def _is_changed(self):
        return (self.date_from, self.date_to) != (self.pause_id.date_from, self.pause_id.date_to)

    def _get_problem(self):
        """Why the chosen dates can't be saved, or False."""
        self.ensure_one()
        pause, today = self.pause_id, fields.Date.context_today(self)
        remove = 'End Pause Now' if self.has_started else 'Remove Pause'
        if not self.date_from or not self.date_to:
            return 'Please enter the first and last day of the pause.'
        if self.date_from != pause.date_from:
            if self.has_started:
                return 'This pause has already started, so its start date cannot be changed.'
            if self.date_from < today:
                return 'A pause cannot start in the past.'
        if self.date_to < self.date_from:
            return 'The last day of the pause must be on or after its first day.'
        if self.date_to < today:
            return 'The last day of the pause cannot be in the past. To end the pause today, use %s.' % remove
        if not self._is_changed():
            return False
        course = pause.course_id
        in_period = course._lessons_between(self.date_from, self.date_to)
        if not in_period.filtered(lambda o: not o.active) and not self._lessons_to_remove():
            return 'There are no lessons in this period, so there is nothing to pause. To cancel the pause, use %s.' % remove
        return course._get_restore_clashes(self._lessons_to_restore())

    def _lessons_to_remove(self):
        return self.pause_id.course_id._lessons_to_pause(self.date_from, self.date_to)

    def _lessons_to_restore(self):
        return self.pause_id.course_id._lessons_to_restore(self.date_from, self.date_to)

    @api.depends('pause_id', 'date_from', 'date_to')
    def _compute_preview(self):
        for wiz in self:
            wiz.preview = wiz.pause_id and (wiz._get_problem() or wiz._get_preview())

    def _get_preview(self):
        restored = self._lessons_to_restore()
        if self._is_changed():
            counts = 'More lessons removed: %d. Lessons put back: %d.' % (len(self._lessons_to_remove()), len(restored))
        else:
            counts = 'Lessons removed by this pause: %d.' % self.pause_id.removed_lesson_count
        return '%s %s' % (counts, self.pause_id.course_id._first_class_text(self.date_to, restored))

    def _check_can_change(self):
        self.ensure_one()
        require_permission(self.env.user, 'course_edit')
        if self.pause_id.course_id.status in ('completed', 'cancelled'):
            raise UserError('The pause of a completed or cancelled course cannot be changed.')
        if self.pause_id.date_to < fields.Date.context_today(self):
            raise UserError('This pause has already ended.')

    def _log(self, title, details, reminder):
        self.pause_id.course_id.message_post(
            body=Markup('<b>%s</b><br/>Changed by: <b>%s</b><br/>%s<br/>Reminder: %s') % (
                title, self.env.user.name, details, reminder),
            subtype_xmlid='mail.mt_note',
        )

    def action_confirm(self):
        self._check_can_change()
        problem = self._get_problem()
        if problem:
            raise UserError(problem)
        if not self._is_changed():
            raise UserError('The dates are the same as before. Choose other dates to change the pause.')
        removed, restored = self._lessons_to_remove(), self._lessons_to_restore()
        self.pause_id.sudo().write({'date_from': self.date_from, 'date_to': self.date_to})
        removed.write({'active': False})
        restored.write({'active': True})
        self._log(
            'Course Pause Changed',
            'Paused from %s until %s. More lessons removed: %d. Lessons put back: %d.' % (
                _fmt_date(self.date_from), _fmt_date(self.date_to), len(removed), len(restored)),
            PAYMENT_REMINDER)
        return {'type': 'ir.actions.act_window_close'}

    def action_remove_pause(self):
        """Put the pause's upcoming lessons back. A pause that already started
        stays in the history, ended yesterday; otherwise it is deleted."""
        self._check_can_change()
        pause = self.pause_id.sudo()
        restored = pause.course_id._lessons_to_restore()
        clashes = pause.course_id._get_restore_clashes(restored)
        if clashes:
            raise UserError(clashes)
        self._log(
            'Course Pause Ended' if self.has_started else 'Course Pause Removed',
            'It was from %s until %s. Lessons put back: %d.' % (
                _fmt_date(pause.date_from), _fmt_date(pause.date_to), len(restored)),
            'if the payment subscription was paused for this break, activate it again manually, '
            'otherwise the parent will not be invoiced.')
        if self.has_started:
            pause.date_to = fields.Date.context_today(self) - timedelta(days=1)
        else:
            pause.unlink()
        restored.write({'active': True})
        return {'type': 'ir.actions.act_window_close'}
