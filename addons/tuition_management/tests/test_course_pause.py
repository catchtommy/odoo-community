# -*- coding: utf-8 -*-
from datetime import datetime, time, timedelta

from odoo import fields
from odoo.exceptions import AccessError, UserError, ValidationError
from odoo.tests import Form
from odoo.tests.common import HttpCase, TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestCoursePause(TransactionCase):
    """Pausing a course hides its lessons for a period; ending the pause puts them back."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.env.user.tz = 'UTC'
        cls.category = cls.env['subject.category'].create({'name': 'Pause Cat'})
        cls.subject = cls.env['subject.master'].create({'name': 'Pause Maths', 'category_id': cls.category.id})
        cls.tutor = cls._make_tutor('Pause Tutor A')
        cls.tutor_b = cls._make_tutor('Pause Tutor B')
        cls.course = cls._make_course('Pause Course')
        cls.today = fields.Date.today()
        # A Monday at least a week away; the schedule runs Monday and Thursday.
        cls.monday = cls.today + timedelta(days=14 - cls.today.weekday())
        cls.schedule = cls._make_schedule(cls.course, cls.tutor)

    @classmethod
    def _make_tutor(cls, name):
        tutor = cls.env['tutor.profile'].create({
            'name': name, 'phone': '5550909', 'subject_ids': [(6, 0, [cls.subject.id])]})
        cls.env['tutor.subject.rate'].create({
            'tutor_id': tutor.id, 'category_id': cls.category.id, 'subject_id': cls.subject.id,
            'standard_hourly_rate': 10.0, 'effective_from': '2020-01-01'})
        return tutor

    @classmethod
    def _make_course(cls, name):
        return cls.env['course.master'].create({
            'name': name, 'category_id': cls.category.id, 'subject_id': cls.subject.id, 'status': 'active'})

    @classmethod
    def _make_schedule(cls, course, tutor, **extra):
        vals = {
            'course_id': course.id, 'tutor_id': tutor.id, 'schedule_type': 'recurring',
            'start_date': cls.today, 'end_date': cls.monday + timedelta(days=60),
            'schedule_hour': 10, 'timezone': 'UTC', 'monday': True, 'thursday': True,
        }
        vals.update(extra)
        return cls.env['class.schedule'].create(vals)

    def _day(self, offset):
        return self.monday + timedelta(days=offset)

    def _lessons(self, course=None):
        return self.env['class.schedule.occurrence'].search([('course_id', '=', (course or self.course).id)])

    def _dates(self, course=None):
        return [o._schedule_local_date() for o in self._lessons(course)]

    def _pause(self, first, last, course=None, user=None):
        wizard = self.env['course.pause.wizard'].with_user(user or self.env.user).create({
            'course_id': (course or self.course).id,
            'date_from': self._day(first), 'date_to': self._day(last), 'reason': 'Family travel'})
        wizard.action_confirm()
        return (course or self.course).pause_ids[:1]

    def _until(self, offset):
        return self._change_wizard(date_to=self._day(offset))

    def _hidden(self):
        return self.env['class.schedule.occurrence'].with_context(active_test=False).search([
            ('course_id', '=', self.course.id), ('active', '=', False)])

    def _on(self, offset):
        return self._lessons().filtered(lambda o: o._schedule_local_date() == self._day(offset))

    def _change_wizard(self, **vals):
        action = self.course.action_change_pause()
        return self.env['course.pause.change.wizard'].with_context(**action['context']).create(vals)

    def _remove_pause(self):
        self._change_wizard().action_remove_pause()

    def _one_time(self, offset, **extra):
        return self._make_schedule(
            self.course, self.tutor_b, schedule_type='one_time', monday=False, thursday=False,
            schedule_date=self._day(offset), one_time_reason='review_session', **extra)

    # ── Pausing ───────────────────────────────────────────────────────────
    def test_removes_only_the_period_both_ends_included(self):
        before = self._lessons()
        inside = before.filtered(lambda o: self._day(0) <= o.start_datetime.date() <= self._day(10))
        self.assertEqual(len(inside), 4)
        pause = self._pause(0, 10)  # Monday to the Thursday of the week after
        self.assertEqual(self._lessons(), before - inside)
        self.assertEqual(pause.removed_lesson_count, 4)
        self.assertIn(self._day(-4), self._dates())
        self.assertIn(self._day(14), self._dates())

    def test_keeps_lessons_with_a_result_and_demos(self):
        by_date = {o.start_datetime.date(): o for o in self._lessons()}
        completed, cancelled, marked = (by_date[self._day(d)] for d in (0, 3, 7))
        completed.lesson_status = 'completed'
        cancelled.with_context(allow_lesson_cancel=True).lesson_status = 'cancelled'
        grade = self.env['grade.master'].create({'name': 'Pause Grade'})
        student = self.env['student.profile'].create({'name': 'Pause Student', 'grade_id': grade.id})
        self.env['attendance.record'].create({
            'class_schedule_occurrence_id': marked.id, 'student_id': student.id,
            'attendance_date': self._day(7), 'status': 'present'})
        demo = self.env['demo.session'].create({
            'course_id': self.course.id, 'subject_id': self.subject.id, 'tutor_id': self.tutor_b.id,
            'scheduled_datetime': datetime.combine(self._day(1), time(10)), 'duration_minutes': 30,
            'timezone': 'UTC'}).schedule_occurrence_id
        gone = by_date[self._day(10)]
        self._pause(0, 10)
        self.assertEqual(len((completed | cancelled | marked | demo).exists()), 4)
        self.assertFalse(gone.active)
        # Calling it off doesn't duplicate the ones that stayed.
        self._remove_pause()
        dates = self._dates()
        self.assertEqual(len(dates), len(set(dates)))
        self.assertIn(self._day(10), dates)

    def test_days_are_in_the_schedule_timezone(self):
        """08:00 in Auckland is still the day before in UTC."""
        course = self._make_course('Pause Auckland')
        self._make_schedule(course, self.tutor_b, timezone='Pacific/Auckland', schedule_hour=8)
        self.assertIn(self._day(-1), [o.start_datetime.date() for o in self._lessons(course)])
        self._pause(0, 0, course=course)
        self.assertNotIn(self._day(0), self._dates(course))
        self.assertIn(self._day(3), self._dates(course))
        self.assertIn(self._day(-4), self._dates(course))

    def test_schedule_changes_skip_paused_days(self):
        self._pause(0, 10)
        self.schedule.write({'schedule_hour': 15})
        self.schedule.write({'tutor_id': self.tutor_b.id})
        self._make_schedule(self.course, self.tutor, tuesday=True, monday=False, thursday=False)
        dates = self._dates()
        self.assertFalse([d for d in dates if self._day(0) <= d <= self._day(10)])
        self.assertIn(self._day(14), dates)
        self.assertIn(self._day(15), dates)

    def test_no_lesson_can_be_put_on_a_paused_day(self):
        lesson = self._lessons().filtered(lambda o: o.start_datetime.date() == self._day(0))
        lesson.with_context(allow_lesson_cancel=True).lesson_status = 'cancelled'
        self._pause(0, 10)
        with self.assertRaisesRegex(ValidationError, 'is paused from'), self.cr.savepoint():
            self._one_time(2)
        with self.assertRaisesRegex(ValidationError, 'is paused from'), self.cr.savepoint():
            lesson.action_revert_cancellation()
        outside = self._lessons().filtered(lambda o: o.start_datetime.date() == self._day(14))
        wizard = self.env['cancel.lesson.wizard'].browse(outside.action_cancel_lesson()['res_id'])
        wizard.write({'reason': 'student_cancelled', 'reschedule': True, 'new_lesson_date': self._day(4)})
        with self.assertRaisesRegex(ValidationError, 'is paused from'), self.cr.savepoint():
            wizard.action_confirm_cancel()

    def test_course_with_paused_one_time_session_can_be_cancelled(self):
        self._one_time(2)
        self._pause(0, 10)
        stage = self.env['course.cancellation.stage'].search([], limit=1)
        self.course._execute_cancellation('Moved away', stage, resume_interest='no')
        self.assertEqual(self.course.status, 'cancelled')

    def test_refusals(self):
        with self.assertRaisesRegex(UserError, 'cannot start in the past'):
            self._pause((self.today - self.monday).days - 1, 0)
        with self.assertRaisesRegex(UserError, 'on or after'):
            self._pause(35, 30)
        self._pause(0, 10)
        with self.assertRaisesRegex(UserError, 'already has a pause'):
            self._pause(40, 45)  # one at a time
        with self.assertRaisesRegex(UserError, 'already has a pause'):
            self.course.action_pause_course()
        self.assertEqual(len(self.course.pause_ids), 1)

    def test_nothing_to_pause_without_upcoming_lessons(self):
        course = self._make_course('Pause Empty')
        now = fields.Datetime.now()
        def lesson(start, **extra):
            return self.env['class.schedule.occurrence'].create({
                'name': 'Lesson', 'course_id': course.id, 'tutor_id': self.tutor_b.id,
                'start_datetime': start, 'stop_datetime': start + timedelta(hours=1), **extra})
        self.assertFalse(course.has_lessons_to_pause)
        with self.assertRaisesRegex(UserError, 'no upcoming lessons'):
            course.action_pause_course()
        lesson(now - timedelta(days=2))
        lesson(now + timedelta(days=2), is_demo=True)
        lesson(now + timedelta(days=3), lesson_status='cancelled')
        self.assertFalse(course.has_lessons_to_pause)
        lesson(now + timedelta(days=4))
        self.assertTrue(course.has_lessons_to_pause)
        course.action_pause_course()

    def test_change_pause_stays_when_every_lesson_is_paused(self):
        self._pause((self.today - self.monday).days, 60)
        self.assertFalse(self.course.has_lessons_to_pause)
        self._remove_pause()
        self.assertTrue(self.course.has_lessons_to_pause)

    def test_shared_room_survives(self):
        lesson = self._lessons().filtered(lambda o: o.start_datetime.date() == self._day(0))
        room = self.env['virtual.classroom.meeting'].create({
            'occurrence_id': lesson.id, 'provider': 'bbb', 'state': 'ready'})
        self._pause(0, 10)
        self.assertFalse(lesson.active)
        self.assertTrue(room.exists())
        self._remove_pause()
        self.assertEqual(room.occurrence_id, lesson)

    # ── Changing and removing ──────────────────────────────────────────────────────────
    def test_first_class_is_shown_before_saving(self):
        original = self._dates()
        pause = self._pause(0, 24)
        wizard = self._until(8)  # a Tuesday: the next class is on Thursday
        first = self._day(10)
        self.assertIn('First class after the pause: %s, 10:00 (UTC)' % first.strftime('%a %d %b %Y'), wizard.preview)
        wizard.action_confirm()
        self.assertEqual(self._dates(), [d for d in original if d < self._day(0) or d >= first])
        self.assertEqual(pause.date_to, self._day(8))
        # Same words in the banner.
        self.assertIn('until %s. First class after the pause: %s' % (
            self._day(8).strftime('%d %b %Y'), first.strftime('%a %d %b %Y')), self.course.pause_banner)

    def test_last_day_changes_the_pause_both_ways(self):
        original = self._dates()
        def expected(first, last):
            return [d for d in original if not self._day(first) <= d <= self._day(last)]
        def count():
            pause.invalidate_recordset()
            return pause.removed_lesson_count
        pause = self._pause(0, 10)
        # Opens on the current dates, as entered; saving it unchanged is refused.
        action = self.course.action_change_pause()
        form = Form(self.env[action['res_model']].with_context(**action['context']))
        self.assertEqual((form.date_from, form.date_to), (self._day(0), self._day(10)))
        self.assertIn('Lessons removed by this pause: 4.', form.preview)
        with self.assertRaisesRegex(UserError, 'same as before'):
            form.save().action_confirm()
        # Later: longer pause.
        longer = self._until(20)
        self.assertIn('More lessons removed: 2. Lessons put back: 0.', longer.preview)
        longer.action_confirm()
        self.assertEqual(self._dates(), expected(0, 20))
        self.assertEqual((pause.date_to, count()), (self._day(20), 6))
        # Earlier: shorter pause.
        shorter = self._until(6)
        self.assertIn('More lessons removed: 0. Lessons put back: 4.', shorter.preview)
        shorter.action_confirm()
        self.assertEqual(self._dates(), expected(0, 6))
        self.assertEqual((pause.date_to, count()), (self._day(6), 2))
        self.assertEqual(self.course.current_pause_id, pause)

    def test_lessons_come_back_exactly_as_they_were(self):
        """Rescheduled, moved and edited lessons are the same ones afterwards."""
        wizard = self.env['cancel.lesson.wizard'].browse(self._on(0).action_cancel_lesson()['res_id'])
        wizard.write({'reason': 'student_cancelled', 'reschedule': True, 'new_lesson_date': self._day(2)})
        wizard.action_confirm_cancel()
        edited = self._on(3)
        edited.write({'stop_datetime': edited.stop_datetime + timedelta(minutes=30),
                      'tutor_id': self.tutor_b.id, 'exclude_from_payroll': True})
        moved = self._on(7)
        moved.write({'start_datetime': moved.start_datetime + timedelta(days=1),
                     'stop_datetime': moved.stop_datetime + timedelta(days=1)})
        fnames = ['name', 'start_datetime', 'stop_datetime', 'tutor_id', 'is_rescheduled', 'rescheduled_from_id',
                  'exclude_from_payroll', 'lesson_type', 'lesson_status']
        before = self._lessons().read(fnames)
        self._pause(0, 24)
        self.assertNotIn(self._day(2), self._dates())
        self._until(5).action_confirm()
        self._until(30).action_confirm()
        self._remove_pause()
        self.assertEqual(self._lessons().read(fnames), before)
        self.assertFalse(self._hidden())

    def test_period_without_lessons_is_refused(self):
        wizard = self.env['course.pause.wizard'].create({
            'course_id': self.course.id, 'date_from': self._day(1), 'date_to': self._day(2), 'reason': 'x'})
        self.assertIn('nothing to pause', wizard.preview)
        with self.assertRaisesRegex(UserError, 'nothing to pause'):
            wizard.action_confirm()
        self._pause(0, 10)
        with self.assertRaisesRegex(UserError, 'use Remove Pause'):
            self._change_wizard(date_from=self._day(1), date_to=self._day(2)).action_confirm()

    def test_hidden_lessons_are_left_out_of_reports_and_payroll(self):
        first, last = self._day(0), self._day(10)
        def counts():
            self.env.flush_all()
            result = []
            for table, extra in (('tuition_subject_wise_report', ' AND subject_id = %d' % self.subject.id),
                                 ('tuition_tutor_wise_report', ' AND tutor_id = %d' % self.tutor.id)):
                self.env.cr.execute(
                    'SELECT COALESCE(SUM(total_classes), 0) FROM ' + table +
                    ' WHERE report_date BETWEEN %s AND %s' + extra, (first, last))
                result.append(self.env.cr.fetchone()[0])
            return result
        self.assertEqual(counts(), [4, 4])
        self._pause(0, 10)
        self.assertEqual(counts(), [0, 0])
        self.assertFalse(self.env['class.schedule.occurrence'].search([
            ('tutor_id', '=', self.tutor.id), ('start_datetime', '>=', first), ('start_datetime', '<=', last)]))

    def test_deleting_or_cancelling_leaves_no_hidden_lessons(self):
        self._pause(0, 10)
        self.assertEqual(len(self._hidden()), 4)
        extra = self._make_schedule(self.course, self.tutor, tuesday=True, monday=False, thursday=False)
        self.assertEqual(len(self._hidden()), 6)
        extra.unlink()
        self.assertEqual(len(self._hidden()), 4)
        stage = self.env['course.cancellation.stage'].search([], limit=1)
        self.course._execute_cancellation('Moved away', stage, resume_interest='no')
        self.assertFalse(self._hidden())

    def test_hidden_one_time_session_can_be_edited(self):
        session = self._one_time(2)
        self._pause(0, 10)
        session.write({'schedule_hour': 16})
        self.assertNotIn(self._day(2), self._dates())
        self._remove_pause()
        self.assertEqual(self._on(2).start_datetime.hour, 16)

    def test_schedule_form_mentions_the_pause(self):
        self.assertFalse(self.schedule.course_pause_banner)
        self._pause(0, 10)
        self.assertIn('Will be paused', self.schedule.course_pause_banner)

    def test_lessons_cannot_be_archived_by_hand(self):
        self.assertTrue(self.env['class.schedule.occurrence'].fields_get(['active'])['active']['readonly'])

    def test_start_date_can_be_moved(self):
        original = self._dates()
        def expected(first, last):
            return [d for d in original if not self._day(first) <= d <= self._day(last)]
        pause = self._pause(0, 10)
        for first, last in (
            (-4, 10),  # starts earlier
            (7, 10),   # starts later
            (3, 24),   # both ends
            (28, 38),  # moved completely after
            (0, 10),   # and before
        ):
            with self.subTest(first=first, last=last):
                wizard = self._change_wizard(date_from=self._day(first), date_to=self._day(last))
                self.assertIn('More lessons removed', wizard.preview)
                wizard.action_confirm()
                self.assertEqual(self._dates(), expected(first, last))
                self.assertEqual((pause.date_from, pause.date_to), (self._day(first), self._day(last)))
        with self.assertRaisesRegex(UserError, 'cannot start in the past'):
            self._change_wizard(date_from=self.today - timedelta(days=1)).action_confirm()
        with self.assertRaisesRegex(UserError, 'on or after its first day'):
            self._change_wizard(date_to=self._day(-1)).action_confirm()

    def test_running_pause(self):
        """It started three days ago (moved back in the database)."""
        pause = self._pause((self.today - self.monday).days, 10)
        pause.date_from = self.today - timedelta(days=3)
        self.assertTrue(self.course.is_paused)
        with self.assertRaisesRegex(UserError, 'already started'):
            self._change_wizard(date_from=self.today).action_confirm()
        with self.assertRaisesRegex(UserError, 'use End Pause Now'):
            self._change_wizard(date_to=self.today - timedelta(days=1)).action_confirm()
        self._remove_pause()
        self.assertFalse(self.course.current_pause_id)
        self.assertFalse(self.course.pause_banner)
        self.assertEqual(pause.date_to, self.today - timedelta(days=1))  # stays in the history
        self.assertIn(self._day(0), self._dates())
        self.assertTrue(self._pause(0, 10))  # can be paused again

    def test_remove_refused_when_tutor_is_booked(self):
        self._pause(0, 10)
        self._make_schedule(self._make_course('Pause Busy'), self.tutor,
                            start_date=self._day(0), end_date=self._day(10))
        with self.assertRaisesRegex(UserError, 'cannot be put back'):
            self._remove_pause()

    def test_days_changed_during_the_pause_are_used(self):
        self._pause(0, 24)
        self.schedule.write({'monday': False, 'thursday': False, 'wednesday': True})
        self._until(6).action_confirm()
        restored = [d for d in self._dates() if self._day(0) <= d <= self._day(24)]
        self.assertEqual(restored, [self._day(9), self._day(16), self._day(23)])

    def test_call_off_restores_everything(self):
        self._one_time(2)
        original = self._dates()
        pause = self._pause(0, 24)
        self._remove_pause()
        self.assertEqual(self._dates(), original)
        self.assertFalse(pause.exists())
        self.assertFalse(self.course.current_pause_id)

    def test_freed_time_can_be_booked_and_blocks_resume(self):
        self._pause(0, 10)
        other = self._make_course('Pause Other')
        self._make_schedule(other, self.tutor, start_date=self._day(0), end_date=self._day(10))
        self.schedule.write({'schedule_duration': 45})  # still editable
        wizard = self._until(1)
        self.assertIn('already has other lessons', wizard.preview)
        with self.assertRaisesRegex(UserError, 'already has other lessons'):
            wizard.action_confirm()
        self.schedule.write({'tutor_id': self.tutor_b.id})
        wizard.action_confirm()
        self.assertIn(self._day(3), self._dates())

    # ── Form, search, access, billing ─────────────────────────────────────
    def test_wizard_form_and_banner(self):
        action = self.course.action_pause_course()
        form = Form(self.env[action['res_model']].with_context(**action['context']))
        self.assertEqual(form.date_from, self.today)
        form.date_from = self._day(0)
        form.date_to = self._day(10)
        form.reason = 'Exams'
        self.assertEqual(form.lesson_count, 4)
        self.assertIn('Lessons removed: 4. First class after the pause: ', form.preview)
        form.save().action_confirm()
        self.assertIn('Will be paused from', self.course.pause_banner)

    def test_paused_now_filter(self):
        Course = self.env['course.master']
        self._pause((self.today - self.monday).days, 0)
        other = self._make_course('Pause Not Paused')
        self.assertTrue(self.course.is_paused)
        found = Course.search([('is_paused', '=', True)])
        self.assertIn(self.course, found)
        self.assertNotIn(other, found)
        running = Course.search([('is_paused', '=', False)])
        self.assertIn(other, running)
        self.assertNotIn(self.course, running)

    def test_permission(self):
        plain = new_test_user(self.env, login='pause_plain', groups='base.group_user')
        with self.assertRaises(AccessError):
            self.course.with_user(plain).action_pause_course()
        with self.assertRaises(AccessError):
            self._pause(0, 10, user=plain)
        editor = new_test_user(
            self.env, login='pause_editor',
            groups='base.group_user,tuition_management.group_tuition_course_edit')
        pause = self._pause(0, 10, user=editor)
        self.assertEqual(pause.create_uid, editor)
        action = self.course.with_user(editor).action_change_pause()
        self.env['course.pause.change.wizard'].with_user(editor).with_context(**action['context']).create(
            {}).action_remove_pause()
        self.assertFalse(pause.exists())

    def test_billing_untouched_and_reminder_logged(self):
        grade = self.env['grade.master'].create({'name': 'Pause Grade'})
        student = self.env['student.profile'].create({'name': 'Pause Payer', 'grade_id': grade.id})
        enrollment = self.env['course.enrollment'].create({'course_id': self.course.id, 'student_id': student.id})
        sub = self.env['tuition.subscription'].create({'student_id': student.id, 'enrollment_id': enrollment.id})
        before = (sub.state, sub.next_billing_date)
        self._pause(0, 10)
        self.assertIn('payment subscription must be changed manually', self.course.message_ids[0].body)
        self._remove_pause()
        self.assertIn('activate it again', self.course.message_ids[0].body)
        self.assertEqual((sub.state, sub.next_billing_date), before)


@tagged('post_install', '-at_install')
class TestCoursePausePortal(HttpCase):

    def test_lessons_leave_every_portal_and_come_back(self):
        env = self.env
        category = env['subject.category'].create({'name': 'PausePortal Cat'})
        subject = env['subject.master'].create({'name': 'PausePortal Maths', 'category_id': category.id})
        grade = env['grade.master'].create({'name': 'PausePortal Grade'})
        parent = env['parent.profile'].create({'name': 'PausePortal Parent', 'email': 'pausep.parent@example.com'})
        student = env['student.profile'].create({
            'name': 'PausePortal Student', 'grade_id': grade.id, 'email': 'pausep.student@example.com',
            'parent_id': parent.id})
        tutor = env['tutor.profile'].create({
            'name': 'PausePortal Tutor', 'email': 'pausep.tutor@example.com', 'subject_ids': [(6, 0, subject.ids)]})
        for profile in (student, parent, tutor):
            profile.timezone = 'UTC'
        for login, profile in (('pausep_student', student), ('pausep_parent', parent), ('pausep_tutor', tutor)):
            new_test_user(env, login=login, password=login, groups='base.group_portal',
                          partner_id=profile.partner_id.id)
        course = env['course.master'].create({
            'name': 'PausePortal Course', 'subject_id': subject.id, 'tutor_id': tutor.id, 'status': 'active'})
        enrollment = env['course.enrollment'].create({'course_id': course.id, 'student_id': student.id})
        today = fields.Date.today()
        wednesday = today + timedelta(days=16 - today.weekday())  # two weeks on
        env['class.schedule'].create({
            'course_id': course.id, 'tutor_id': tutor.id, 'schedule_type': 'recurring', 'wednesday': True,
            'start_date': today, 'end_date': wednesday + timedelta(days=21),
            'schedule_hour': 12, 'timezone': 'UTC'})
        lesson = env['class.schedule.occurrence'].search([
            ('course_id', '=', course.id), ('start_datetime', '=', datetime.combine(wednesday, time(12)))])
        full = wednesday.strftime('%a, %d %b %Y')
        pages = [
            ('pausep_student', '/my/courses/%d?week_offset=2' % enrollment.id, wednesday.strftime('%a %d %b, 12:00 UTC')),
            ('pausep_parent', '/my/parent/schedule?week_offset=2', full),
            ('pausep_tutor', '/my/tutor/schedule?week=all', full),
        ]

        def check(expected):
            for login, url, shown in pages:
                self.authenticate(login, login)
                response = self.url_open(url)
                self.assertEqual(response.status_code, 200)
                with self.subTest(login=login, expected=expected):
                    self.assertEqual(shown in response.text, expected)

        check(True)
        env['course.pause.wizard'].create({
            'course_id': course.id, 'date_from': wednesday - timedelta(days=2),
            'date_to': wednesday + timedelta(days=2), 'reason': 'Exams'}).action_confirm()
        check(False)
        # An old link to a removed lesson opens nothing.
        self.assertFalse(lesson.active)
        for url in ('/my/tutor/lesson/%d/attendance', '/my/student/lesson/%d/join-class'):
            login = 'pausep_tutor' if 'tutor' in url else 'pausep_student'
            self.authenticate(login, login)
            response = self.url_open(url % lesson.id, allow_redirects=False)
            self.assertIn(response.status_code, (302, 303))
        env['course.pause.change.wizard'].with_context(**course.action_change_pause()['context']).create({
            'date_to': wednesday - timedelta(days=1), 'date_from': wednesday - timedelta(days=9)}).action_confirm()
        check(True)
