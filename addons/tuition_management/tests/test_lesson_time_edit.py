# -*- coding: utf-8 -*-
from datetime import datetime, timedelta

from odoo.exceptions import AccessError, UserError
from odoo.tests.common import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestLessonTimeEdit(TransactionCase):
    """Editing a lesson's time (not its date), and its effect on tutor payroll."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.category = cls.env['subject.category'].create({'name': 'Time Edit Cat'})
        cls.subject = cls.env['subject.master'].create({
            'name': 'Time Edit Maths',
            'category_id': cls.category.id,
        })
        cls.course = cls.env['course.master'].create({
            'name': 'Time Edit Course',
            'category_id': cls.category.id,
            'subject_id': cls.subject.id,
        })
        cls.tutor = cls.env['tutor.profile'].create({
            'name': 'Time Edit Tutor',
            'phone': '5550707',
            'subject_ids': [(6, 0, [cls.subject.id])],
        })
        cls.env['tutor.subject.rate'].create({
            'tutor_id': cls.tutor.id,
            'category_id': cls.category.id,
            'subject_id': cls.subject.id,
            'standard_hourly_rate': 20.0,
            'effective_from': '2026-01-01',
        })
        cls.lesson = cls._make_lesson(datetime(2026, 10, 10, 10, 0))

    @classmethod
    def _make_lesson(cls, start, status='completed', minutes=60):
        return cls.env['class.schedule.occurrence'].create({
            'name': 'Time Edit lesson %s' % start,
            'course_id': cls.course.id,
            'tutor_id': cls.tutor.id,
            'lesson_status': status,
            'start_datetime': start,
            'stop_datetime': start + timedelta(minutes=minutes),
        })

    def _wizard(self, lesson, hour='11', minute='00', ampm='am', duration=30, reason='Ran short'):
        action = lesson.action_edit_lesson_time()
        wizard = self.env['lesson.time.edit.wizard'].browse(action['res_id'])
        wizard.write({
            'new_lesson_hour': hour, 'new_lesson_minute': minute, 'new_lesson_ampm': ampm,
            'new_duration': duration, 'reason': reason,
        })
        return wizard

    def _make_run(self):
        return self.env['tutor.payment.run'].create({
            'payment_period_from': '2026-10-01',
            'payment_period_to': '2026-10-31',
            'payment_timezone': 'UTC',
            'company_id': self.env.company.id,
        })

    def test_wizard_prefills_current_time(self):
        action = self.lesson.action_edit_lesson_time()
        wizard = self.env['lesson.time.edit.wizard'].browse(action['res_id'])
        self.assertEqual((wizard.new_lesson_hour, wizard.new_lesson_minute, wizard.new_lesson_ampm),
                         ('10', '00', 'am'))
        self.assertEqual(wizard.new_duration, 60)

    def test_time_and_duration_change_keeps_date_and_pays_new_hours(self):
        self._wizard(self.lesson, hour='2', minute='30', ampm='pm', duration=30).action_confirm()
        self.assertEqual(self.lesson.start_datetime, datetime(2026, 10, 10, 14, 30))
        self.assertEqual(self.lesson.stop_datetime, datetime(2026, 10, 10, 15, 0))
        run = self._make_run()
        run.action_generate_preview()
        line = run.line_ids.filtered(lambda l: l.lesson_id == self.lesson)
        self.assertAlmostEqual(line.hours_worked, 0.5)
        self.assertAlmostEqual(line.amount, 10.0)

    def test_chatter_note_posted(self):
        self._wizard(self.lesson, reason='Class ran 30 minutes only').action_confirm()
        body = self.course.message_ids[:1].body
        self.assertIn('Lesson Time Changed', body)
        self.assertIn('Class ran 30 minutes only', body)

    def test_blocked_when_in_preview_run(self):
        run = self._make_run()
        run.action_generate_preview()
        with self.assertRaisesRegex(UserError, 'payroll run'):
            self.lesson.action_edit_lesson_time()
        with self.assertRaisesRegex(UserError, 'payroll run'):
            self.lesson.write({'stop_datetime': self.lesson.start_datetime + timedelta(minutes=30)})

    def test_blocked_when_in_approved_run(self):
        run = self._make_run()
        run.action_generate_preview()
        run.action_approve()
        with self.assertRaisesRegex(UserError, 'payroll run'):
            self.lesson.write({'start_datetime': self.lesson.start_datetime + timedelta(minutes=15)})

    def test_rewriting_same_time_in_run_allowed(self):
        """E.g. a demo session re-sync writes the unchanged times."""
        run = self._make_run()
        run.action_generate_preview()
        self.lesson.write({'start_datetime': self.lesson.start_datetime,
                           'stop_datetime': self.lesson.stop_datetime})

    def test_cancelled_lesson_refused(self):
        lesson = self._make_lesson(datetime(2026, 10, 12, 10, 0), status='cancelled')
        with self.assertRaises(UserError):
            lesson.action_edit_lesson_time()

    def test_scheduled_lesson_allowed(self):
        lesson = self._make_lesson(datetime(2027, 1, 5, 10, 0), status='scheduled')
        self._wizard(lesson, hour='9', duration=45).action_confirm()
        self.assertEqual(lesson.start_datetime, datetime(2027, 1, 5, 9, 0))
        self.assertEqual(lesson.stop_datetime, datetime(2027, 1, 5, 9, 45))

    def test_tutor_overlap_refused(self):
        self._make_lesson(datetime(2026, 10, 10, 11, 0))
        with self.assertRaisesRegex(UserError, 'already has a lesson'):
            self._wizard(self.lesson, hour='11', duration=30).action_confirm()

    def test_requires_permission(self):
        user = new_test_user(self.env, login='no_time_edit_user', groups='base.group_user')
        with self.assertRaises(AccessError):
            self.lesson.with_user(user).action_edit_lesson_time()

    def test_permission_group_grants_access(self):
        user = new_test_user(
            self.env, login='time_edit_user',
            groups='base.group_user,tuition_management.group_tuition_lesson_time_edit')
        self.lesson.with_user(user).action_edit_lesson_time()

    def test_demo_session_follows_lesson(self):
        demo = self.env['demo.session'].create({
            'course_id': self.course.id,
            'subject_id': self.subject.id,
            'tutor_id': self.tutor.id,
            'scheduled_datetime': datetime(2027, 1, 8, 10, 0),
            'duration_minutes': 60,
            'timezone': 'UTC',
        })
        lesson = demo.schedule_occurrence_id
        self.assertTrue(lesson)
        self._wizard(lesson, hour='3', ampm='pm', duration=30).action_confirm()
        self.assertEqual(demo.scheduled_datetime, datetime(2027, 1, 8, 15, 0))
        self.assertEqual(demo.duration_minutes, 30)
        self.assertEqual(lesson.stop_datetime, datetime(2027, 1, 8, 15, 30))
