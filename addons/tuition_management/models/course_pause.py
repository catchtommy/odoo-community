# -*- coding: utf-8 -*-
from datetime import datetime, time, timedelta

import pytz
from dateutil.relativedelta import relativedelta
from markupsafe import Markup

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError

from .user_permission import require_permission

DAY_FIELDS = ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday', 'sunday']


def _fmt_date(day):
    return day.strftime('%d %b %Y')


class CoursePause(models.Model):
    """A period, both days included, in which a course has no lessons. Its
    upcoming lessons are deleted when the pause is made, and none are generated
    on these days. Days are in the timezone of the lesson's schedule."""
    _name = 'course.pause'
    _description = 'Course Pause'
    _order = 'date_from desc, id desc'

    course_id = fields.Many2one('course.master', string='Course', required=True, ondelete='cascade', index=True)
    date_from = fields.Date(string='Paused From', required=True)
    date_to = fields.Date(string='Paused Until', required=True)
    reason = fields.Text(string='Reason')
    removed_lesson_count = fields.Integer(string='Lessons Removed', readonly=True)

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

    @api.depends('pause_ids.date_from', 'pause_ids.date_to')
    def _compute_current_pause(self):
        today = fields.Date.context_today(self)
        for rec in self:
            pause = rec.pause_ids.filtered(
                lambda p: p.date_to and p.date_to >= today).sorted('date_from')[:1]
            rec.current_pause_id = pause
            rec.is_paused = bool(pause) and pause.date_from <= today
            rec.pause_banner = False
            if pause:
                rec.pause_banner = '%s from %s to %s. Classes resume from %s.' % (
                    'Paused' if rec.is_paused else 'Will be paused', _fmt_date(pause.date_from),
                    _fmt_date(pause.date_to), _fmt_date(pause.date_to + timedelta(days=1)))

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

    def _pause_ranges(self, exclude=None):
        """(first day, last day) of each pause of this course."""
        pauses = self.env['course.pause'].sudo().search([
            ('course_id', 'in', self._origin.ids)])
        return [(p.date_from, p.date_to) for p in pauses if p != exclude]

    def _lessons_between(self, date_from, date_to):
        """This course's lessons on these days, each in its own schedule's timezone."""
        lessons = self.env['class.schedule.occurrence'].sudo().search([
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
            lambda o: o.lesson_status == 'scheduled' and o.start_datetime >= now
            and not o.attendance_marked and not o.is_demo)

    def _remove_paused_lessons(self, lessons):
        """Delete lessons. The course's shared BBB room belongs to one lesson
        and would be deleted with it, so hand it to a lesson that stays."""
        rooms = self.env['virtual.classroom.meeting'].sudo().search([
            ('occurrence_id', 'in', lessons.ids), ('provider', '=', 'bbb')])
        for room in rooms:
            keep = self.env['class.schedule.occurrence'].sudo().search([
                ('course_id', '=', self.id), ('id', 'not in', lessons.ids),
            ], order='start_datetime', limit=1)
            if keep:
                room.occurrence_id = keep
        lessons.unlink()

    def _lessons_to_restore(self, date_from, date_to, exclude_pause):
        """Values of the schedules' lessons on these days, as if
        ``exclude_pause`` did not exist. Days on which a schedule still has a
        lesson (e.g. one cancelled before the pause) are left alone."""
        self.ensure_one()
        paused = self._pause_ranges(exclude=exclude_pause)
        taken = {(o.schedule_id.id, o._schedule_local_date())
                 for o in self._lessons_between(date_from, date_to) if o.schedule_id}
        now = fields.Datetime.now()
        vals_list = []
        for schedule in self.sudo().schedule_ids.filtered(lambda s: s.status != 'cancelled'):
            if schedule.schedule_type == 'one_time':
                day = schedule.schedule_date
                if (day and date_from <= day <= date_to
                        and not any(f <= day <= t for f, t in paused)
                        and schedule._lesson_start_utc(day) > now):
                    found = [schedule._one_time_lesson_vals()]
                else:
                    found = []
            elif schedule.start_date and schedule.end_date:
                found = schedule._recurring_lesson_vals(
                    max(date_from, schedule.start_date), min(date_to, schedule.end_date), paused)
            else:
                found = []
            tz = pytz.timezone(schedule.timezone or 'UTC')
            vals_list += [
                v for v in found
                if (schedule.id, pytz.utc.localize(v['start_datetime']).astimezone(tz).date()) not in taken]
        return sorted(vals_list, key=lambda v: v['start_datetime'])

    def _check_restored_lessons_free(self, vals_list):
        """The tutor may have been booked elsewhere during the pause."""
        Occurrence = self.env['class.schedule.occurrence'].sudo()
        clashes = []
        for vals in vals_list:
            if not vals['tutor_id']:
                continue
            clash = Occurrence.search([
                ('tutor_id', '=', vals['tutor_id']),
                ('lesson_status', '!=', 'cancelled'),
                ('start_datetime', '<', vals['stop_datetime']),
                ('stop_datetime', '>', vals['start_datetime']),
            ], limit=1)
            if clash:
                clashes.append('• %s: %s (%s)' % (clash.tutor_id.name, clash.name, clash.lesson_time_display))
        if clashes:
            more = '\n… and %d more.' % (len(clashes) - 5) if len(clashes) > 5 else ''
            raise UserError(
                'The lessons cannot be put back: the tutor already has other lessons at the '
                'same time.\n\n%s%s\n\nChange the tutor or time in the course\'s schedule, then try again.'
                % ('\n'.join(clashes[:5]), more))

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


class ClassScheduleOccurrencePause(models.Model):
    _inherit = 'class.schedule.occurrence'

    def _schedule_local_date(self):
        """The lesson's date in its schedule's timezone."""
        self.ensure_one()
        tz = pytz.timezone(self.schedule_id.timezone or 'UTC')
        return pytz.utc.localize(self.start_datetime).astimezone(tz).date()

    @api.constrains('start_datetime', 'course_id', 'lesson_status')
    def _check_course_not_paused(self):
        """No upcoming lesson may be put on a paused day, whichever way it is
        made: one-time session, reschedule or reverted cancellation."""
        now = fields.Datetime.now()
        upcoming = self.filtered(
            lambda o: o.course_id and o.lesson_status == 'scheduled' and not o.is_demo and o.start_datetime >= now)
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
        count = len(lessons)
        pause = self.env['course.pause'].sudo().create({
            'course_id': course.id, 'date_from': date_from, 'date_to': date_to,
            'reason': reason, 'removed_lesson_count': count,
        })
        course._remove_paused_lessons(lessons)

        course.message_post(
            body=Markup(
                '<b>Course Paused</b> — %s to %s<br/>'
                'Paused by: <b>%s</b><br/>'
                'Reason: %s<br/>'
                'Lessons removed: <b>%s</b><br/>'
                'Reminder: the payment subscription must be changed manually to reflect this pause '
                'in the monthly payment.'
            ) % (_fmt_date(pause.date_from), _fmt_date(pause.date_to), self.env.user.name, reason, count),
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
    date_from = fields.Date(string='Paused From')
    resume_date = fields.Date(
        string='Classes Resume From',
        help="Lessons continue on the schedule's own weekdays from this date.")
    preview = fields.Text(compute='_compute_preview')

    @api.model
    def default_get(self, fields_list):
        res = super().default_get(fields_list)
        pause = self.env['course.pause'].browse(res.get('pause_id'))
        if pause:
            res.setdefault('date_from', pause.date_from)
            res.setdefault('resume_date', pause.date_to + timedelta(days=1))
        return res

    @api.depends('pause_id')
    def _compute_has_started(self):
        today = fields.Date.context_today(self)
        for wiz in self:
            wiz.has_started = bool(wiz.pause_id) and wiz.pause_id.date_from < today

    def _get_problem(self):
        """Why the chosen dates can't be saved, or False."""
        self.ensure_one()
        pause, today = self.pause_id, fields.Date.context_today(self)
        if not self.date_from or not self.resume_date:
            return 'Please enter both dates.'
        if self.date_from != pause.date_from:
            if self.has_started:
                return 'This pause has already started, so its start date cannot be changed.'
            if self.date_from < today:
                return 'A pause cannot start in the past.'
        if self.resume_date <= self.date_from:
            return 'Classes must resume after the pause starts. To cancel the pause, use Remove Pause.'
        if self.resume_date < today:
            return 'Classes cannot resume from a date in the past.'
        if (self.date_from, self.resume_date) == (pause.date_from, pause.date_to + timedelta(days=1)):
            return 'These are the current dates. Choose other dates to change the pause.'
        return False

    def _lessons_to_remove(self):
        return self.pause_id.course_id._lessons_to_pause(self.date_from, self.resume_date - timedelta(days=1))

    def _lessons_to_restore(self):
        """Lessons of the days that were paused and no longer are."""
        pause, one_day = self.pause_id, timedelta(days=1)
        restore = pause.course_id._lessons_to_restore
        return (
            restore(pause.date_from, min(pause.date_to, self.date_from - one_day), pause)
            + restore(max(pause.date_from, self.resume_date), pause.date_to, pause))

    @api.depends('pause_id', 'date_from', 'resume_date')
    def _compute_preview(self):
        for wiz in self:
            wiz.preview = wiz.pause_id and (wiz._get_problem() or wiz._get_preview())

    def _get_preview(self):
        day, course = self.resume_date, self.pause_id.course_id
        restored = self._lessons_to_restore()
        lines = ['Lessons removed: %d. Lessons put back: %d.' % (len(self._lessons_to_remove()), len(restored))]

        # First class after the pause: a restored lesson or one already there.
        Schedule = self.env['class.schedule'].sudo()
        candidates = []
        for vals in restored:
            tz_name = Schedule.browse(vals['schedule_id']).timezone or 'UTC'
            if pytz.utc.localize(vals['start_datetime']).astimezone(pytz.timezone(tz_name)).date() >= day:
                candidates.append((vals['start_datetime'], tz_name))
        existing = self.env['class.schedule.occurrence'].sudo().search([
            ('course_id', '=', course.id), ('lesson_status', '=', 'scheduled'), ('is_demo', '=', False),
            ('start_datetime', '>=', max(fields.Datetime.now(),
                                         datetime.combine(day - timedelta(days=1), time.min))),
        ], order='start_datetime', limit=20).filtered(lambda o: o._schedule_local_date() >= day)[:1]
        if existing:
            candidates.append((existing.start_datetime, existing.schedule_id.timezone or 'UTC'))
        if not candidates:
            lines.append('There are no classes after the pause: check the end date of the course\'s schedule.')
            return ' '.join(lines)
        start, tz_name = min(candidates)
        local = pytz.utc.localize(start).astimezone(pytz.timezone(tz_name))
        lines.append('First class after the pause: %s (%s).' % (local.strftime('%a %d %b %Y, %H:%M'), tz_name))
        if local.date() != day:
            weekly = course.sudo().schedule_ids.filtered(
                lambda s: s.schedule_type == 'recurring' and s.status != 'cancelled'
                and s.end_date and s.end_date >= day)
            weekdays = [d.capitalize() for d in DAY_FIELDS if any(weekly.mapped(d))]
            if weekdays:
                lines.append('The schedule runs on %s, so there is no class on the chosen day.' % (
                    ' and '.join(filter(None, [', '.join(weekdays[:-1]), weekdays[-1]]))))
        return ' '.join(lines)

    def _check_can_change(self):
        self.ensure_one()
        require_permission(self.env.user, 'course_edit')
        if self.pause_id.course_id.status in ('completed', 'cancelled'):
            raise UserError('The pause of a completed or cancelled course cannot be changed.')
        if self.pause_id.date_to < fields.Date.context_today(self):
            raise UserError('This pause has already ended.')

    def _log(self, course, title, details, payment):
        course.message_post(
            body=Markup('<b>%s</b><br/>Changed by: <b>%s</b><br/>%s<br/>Reminder: %s') % (
                title, self.env.user.name, details, payment),
            subtype_xmlid='mail.mt_note',
        )

    def action_confirm(self):
        self._check_can_change()
        problem = self._get_problem()
        if problem:
            raise UserError(problem)
        pause, date_to = self.pause_id.sudo(), self.resume_date - timedelta(days=1)
        course = self.pause_id.course_id
        lessons, vals_list = self._lessons_to_remove(), self._lessons_to_restore()
        removed = len(lessons)
        course._remove_paused_lessons(lessons)
        course._check_restored_lessons_free(vals_list)
        pause.write({
            'date_from': self.date_from, 'date_to': date_to,
            'removed_lesson_count': max(pause.removed_lesson_count + removed - len(vals_list), 0),
        })
        self.env['class.schedule.occurrence'].sudo().create(vals_list)
        self._log(
            course, 'Course Pause Changed',
            'Paused from %s to %s. Lessons removed: %d. Lessons put back: %d.' % (
                _fmt_date(self.date_from), _fmt_date(date_to), removed, len(vals_list)),
            'the payment subscription must be changed manually to reflect this pause in the monthly payment.')
        return {'type': 'ir.actions.act_window_close'}

    def action_remove_pause(self):
        """Put the pause's upcoming lessons back. A pause that already started
        stays in the history, ended yesterday; otherwise it is deleted."""
        self._check_can_change()
        pause, course = self.pause_id.sudo(), self.pause_id.course_id
        today = fields.Date.context_today(self)
        vals_list = course._lessons_to_restore(max(pause.date_from, today), pause.date_to, pause)
        course._check_restored_lessons_free(vals_list)
        details = 'It was from %s to %s. Lessons put back: %d.' % (
            _fmt_date(pause.date_from), _fmt_date(pause.date_to), len(vals_list))
        self._log(
            course, 'Course Pause Removed', details,
            'if the payment subscription was paused for this break, activate it again manually, '
            'otherwise the parent will not be invoiced.')
        if self.has_started:
            pause.write({
                'date_to': today - timedelta(days=1),
                'removed_lesson_count': max(pause.removed_lesson_count - len(vals_list), 0),
            })
        else:
            pause.unlink()
        self.env['class.schedule.occurrence'].sudo().create(vals_list)
        return {'type': 'ir.actions.act_window_close'}
