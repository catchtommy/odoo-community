# -*- coding: utf-8 -*-
from ast import literal_eval

from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestInactiveTutorHidden(TransactionCase):
    """Tutors whose status is Inactive must not be offered for new assignments."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.category = cls.env['subject.category'].create({'name': 'Inactive Tutor Cat'})
        cls.subject = cls.env['subject.master'].create({
            'name': 'Inactive Tutor Maths',
            'category_id': cls.category.id,
        })
        cls.active_tutor = cls._make_tutor('Active Tutor', 'active')
        cls.inactive_tutor = cls._make_tutor('Inactive Tutor', 'inactive')

    @classmethod
    def _make_tutor(cls, name, status):
        tutor = cls.env['tutor.profile'].create({
            'name': name,
            'phone': '5550505',
            'status': status,
            'subject_ids': [(6, 0, [cls.subject.id])],
        })
        cls.env['tutor.subject.rate'].create({
            'tutor_id': tutor.id,
            'category_id': cls.category.id,
            'subject_id': cls.subject.id,
            'standard_hourly_rate': 10.0,
            'effective_from': '2026-01-01',
        })
        return tutor

    def test_eligible_tutors_excludes_inactive(self):
        eligible = self.env['tutor.profile'].get_eligible_tutors(
            self.category, self.subject, '2026-06-01')
        self.assertIn(self.active_tutor, eligible)
        self.assertNotIn(self.inactive_tutor, eligible)

    def test_course_eligible_tutors_excludes_inactive(self):
        course = self.env['course.master'].create({
            'name': 'Inactive Tutor Course',
            'category_id': self.category.id,
            'subject_id': self.subject.id,
        })
        self.assertIn(self.active_tutor, course.eligible_tutor_ids)
        self.assertNotIn(self.inactive_tutor, course.eligible_tutor_ids)

    def test_tutor_pickers_exclude_inactive(self):
        for model in ('course.master', 'class.schedule', 'class.schedule.occurrence'):
            domain = literal_eval(self.env[model]._fields['tutor_id'].domain)
            found = self.env['tutor.profile'].search(
                domain + [('id', 'in', (self.active_tutor | self.inactive_tutor).ids)])
            self.assertEqual(found, self.active_tutor, model)

    def test_existing_assignment_kept(self):
        """Making a tutor inactive must not drop them from existing courses."""
        course = self.env['course.master'].create({
            'name': 'Existing Course',
            'category_id': self.category.id,
            'subject_id': self.subject.id,
            'tutor_id': self.active_tutor.id,
        })
        self.active_tutor.status = 'inactive'
        self.assertEqual(course.tutor_id, self.active_tutor)
        self.assertIn(self.active_tutor, course.tutor_ids)
