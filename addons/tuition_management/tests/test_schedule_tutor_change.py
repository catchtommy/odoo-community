# -*- coding: utf-8 -*-
from datetime import date, timedelta

from odoo import fields
from odoo.tests import Form
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestScheduleTutorChange(TransactionCase):
    """Changing the tutor on an existing schedule must not flag its future
    lessons as rescheduled."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.category = cls.env['subject.category'].create({'name': 'Tutor Change Cat'})
        cls.subject = cls.env['subject.master'].create({
            'name': 'Tutor Change Maths',
            'category_id': cls.category.id,
        })
        cls.course = cls.env['course.master'].create({
            'name': 'Tutor Change Course',
            'category_id': cls.category.id,
            'subject_id': cls.subject.id,
        })
        cls.tutor_a = cls._make_tutor('Change Tutor A')
        cls.tutor_b = cls._make_tutor('Change Tutor B')

    @classmethod
    def _make_tutor(cls, name):
        tutor = cls.env['tutor.profile'].create({
            'name': name,
            'phone': '5550606',
            'subject_ids': [(6, 0, [cls.subject.id])],
        })
        cls.env['tutor.subject.rate'].create({
            'tutor_id': tutor.id,
            'category_id': cls.category.id,
            'subject_id': cls.subject.id,
            'standard_hourly_rate': 10.0,
            'effective_from': '2020-01-01',
        })
        return tutor

    def _recurring_schedule(self, **extra):
        today = fields.Date.today()
        vals = {
            'course_id': self.course.id,
            'tutor_id': self.tutor_a.id,
            'schedule_type': 'recurring',
            'start_date': today,
            'end_date': today + timedelta(days=28),
            'schedule_hour': 10,
            'timezone': 'UTC',
            'monday': True,
            'thursday': True,
        }
        vals.update(extra)
        return self.env['class.schedule'].create(vals)

    def _future_lessons(self, schedule):
        now = fields.Datetime.now()
        return schedule.occurrence_ids.filtered(lambda o: o.start_datetime >= now)

    def _assert_not_rescheduled(self, schedule, tutor):
        lessons = self._future_lessons(schedule)
        self.assertTrue(lessons)
        for lesson in lessons:
            self.assertFalse(lesson.is_rescheduled, lesson.name)
            self.assertFalse(lesson.rescheduled_from_id, lesson.name)
            self.assertNotIn('(Rescheduled)', lesson.name)
            self.assertEqual(lesson.lesson_type, 'regular', lesson.name)
            self.assertEqual(lesson.tutor_id, tutor, lesson.name)

    def test_tutor_only_change(self):
        schedule = self._recurring_schedule()
        schedule.write({'tutor_id': self.tutor_b.id})
        self._assert_not_rescheduled(schedule, self.tutor_b)

    def test_tutor_and_time_change(self):
        schedule = self._recurring_schedule()
        schedule.write({'tutor_id': self.tutor_b.id, 'schedule_hour': 14})
        self._assert_not_rescheduled(schedule, self.tutor_b)

    def test_tutor_and_days_change(self):
        schedule = self._recurring_schedule()
        schedule.write({'tutor_id': self.tutor_b.id, 'thursday': False, 'friday': True})
        self._assert_not_rescheduled(schedule, self.tutor_b)

    def test_one_time_reschedule_switched_to_recurring(self):
        """A schedule first saved as a one-time Reschedule, then turned into a
        recurring schedule, must not flag its recurring lessons."""
        cancelled = self.env['class.schedule.occurrence'].create({
            'name': 'Cancelled lesson',
            'course_id': self.course.id,
            'tutor_id': self.tutor_a.id,
            'start_datetime': fields.Datetime.now() - timedelta(days=3),
            'stop_datetime': fields.Datetime.now() - timedelta(days=3, minutes=-60),
            'lesson_status': 'cancelled',
        })
        schedule = self.env['class.schedule'].create({
            'course_id': self.course.id,
            'tutor_id': self.tutor_a.id,
            'schedule_type': 'one_time',
            'schedule_date': fields.Date.today() + timedelta(days=2),
            'schedule_hour': 10,
            'timezone': 'UTC',
            'one_time_reason': 'reschedule',
            'rescheduled_from_id': cancelled.id,
        })
        self.assertTrue(self._future_lessons(schedule).is_rescheduled)
        today = fields.Date.today()
        schedule.write({
            'schedule_type': 'recurring',
            'tutor_id': self.tutor_b.id,
            'start_date': today,
            'end_date': today + timedelta(days=28),
            'monday': True,
            'thursday': True,
        })
        self.assertFalse(schedule.is_reschedule)
        self.assertFalse(schedule.rescheduled_from_id)
        self._assert_not_rescheduled(schedule, self.tutor_b)

    def test_form_tutor_and_time_change(self):
        """Same edit as a coordinator makes in the schedule form."""
        schedule = self._recurring_schedule()
        with Form(schedule) as form:
            form.tutor_id = self.tutor_b
            form.schedule_hour_sel = '15'
        self._assert_not_rescheduled(schedule, self.tutor_b)

    def test_form_switch_reschedule_to_recurring(self):
        cancelled = self.env['class.schedule.occurrence'].create({
            'name': 'Cancelled lesson 2',
            'course_id': self.course.id,
            'tutor_id': self.tutor_a.id,
            'start_datetime': fields.Datetime.now() - timedelta(days=3),
            'stop_datetime': fields.Datetime.now() - timedelta(days=3, minutes=-60),
            'lesson_status': 'cancelled',
        })
        schedule = self.env['class.schedule'].create({
            'course_id': self.course.id,
            'tutor_id': self.tutor_a.id,
            'schedule_type': 'one_time',
            'schedule_date': fields.Date.today() + timedelta(days=2),
            'schedule_hour': 10,
            'timezone': 'UTC',
            'one_time_reason': 'reschedule',
            'rescheduled_from_id': cancelled.id,
        })
        today = fields.Date.today()
        with Form(schedule) as form:
            form.schedule_type = 'recurring'
            form.tutor_id = self.tutor_b
            form.start_date = today
            form.end_date = today + timedelta(days=28)
            form.monday = True
        self._assert_not_rescheduled(schedule, self.tutor_b)
