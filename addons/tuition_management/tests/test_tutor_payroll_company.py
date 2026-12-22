# -*- coding: utf-8 -*-
from datetime import datetime, timedelta

from odoo.exceptions import UserError, ValidationError
from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestTutorPayrollCompany(TransactionCase):
    """One payroll run per company; tutors are paid in their company's currency."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.company_a = cls.env.company
        other_currency = cls.env['res.currency'].with_context(active_test=False).search(
            [('id', '!=', cls.company_a.currency_id.id)], limit=1)
        other_currency.active = True
        cls.company_b = cls.env['res.company'].create({
            'name': 'Payroll Company B',
            'currency_id': other_currency.id,
        })
        cls.env.user.company_ids |= cls.company_b

        cls.category = cls.env['subject.category'].create({'name': 'Payroll Co'})
        cls.subject = cls.env['subject.master'].create({
            'name': 'Payroll Co Maths',
            'category_id': cls.category.id,
        })
        cls.course = cls.env['course.master'].create({
            'name': 'Payroll Co Course',
            'category_id': cls.category.id,
            'subject_id': cls.subject.id,
        })
        cls.tutor_a = cls._make_tutor('Payroll Tutor A', cls.company_a)
        cls.tutor_b = cls._make_tutor('Payroll Tutor B', cls.company_b)
        cls.lesson_a = cls._make_lesson(cls.tutor_a, datetime(2026, 10, 10, 10, 0))
        cls.lesson_b = cls._make_lesson(cls.tutor_b, datetime(2026, 10, 10, 12, 0))

    @classmethod
    def _make_tutor(cls, name, company):
        tutor = cls.env['tutor.profile'].create({
            'name': name,
            'phone': '5550404',
            'company_id': company.id,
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

    @classmethod
    def _make_lesson(cls, tutor, start):
        return cls.env['class.schedule.occurrence'].create({
            'name': 'Payroll Co lesson %s' % tutor.name,
            'course_id': cls.course.id,
            'tutor_id': tutor.id,
            'lesson_status': 'completed',
            'start_datetime': start,
            'stop_datetime': start + timedelta(hours=1),
        })

    def _make_run(self, company):
        return self.env['tutor.payment.run'].create({
            'payment_period_from': '2026-10-01',
            'payment_period_to': '2026-10-31',
            'payment_timezone': 'UTC',
            'company_id': company.id,
        })

    def test_tutor_currency_follows_company(self):
        self.assertEqual(self.tutor_b.currency_id, self.company_b.currency_id)
        self.assertEqual(self.tutor_b.tutor_subject_rate_ids.currency_id, self.company_b.currency_id)

    def test_run_only_includes_its_company_tutors(self):
        lessons_a = self._make_run(self.company_a)._find_payable_lessons()
        self.assertIn(self.lesson_a, lessons_a)
        self.assertNotIn(self.lesson_b, lessons_a)

    def test_run_and_summaries_use_company_currency(self):
        run = self._make_run(self.company_b)
        run.action_generate_preview()
        self.assertEqual(run.summary_ids.tutor_id, self.tutor_b)
        self.assertEqual(run.currency_id, self.company_b.currency_id)
        self.assertEqual(run.summary_ids.currency_id, self.company_b.currency_id)

    def test_one_run_per_company_per_period(self):
        self._make_run(self.company_a)
        self._make_run(self.company_b)  # same period, other company: allowed
        with self.assertRaises(ValidationError):
            self._make_run(self.company_a)

    def test_changing_company_discards_preview(self):
        run = self._make_run(self.company_a)
        run.action_generate_preview()
        run.company_id = self.company_b
        self.assertFalse(run.summary_ids)
        self.assertEqual(run.run_status, 'draft')

    def test_company_locked_once_approved(self):
        run = self._make_run(self.company_a)
        run.action_generate_preview()
        run.action_approve()
        with self.assertRaises(UserError):
            run.company_id = self.company_b

    def test_rate_keeps_currency_when_tutor_moves_company(self):
        rate = self.tutor_a.tutor_subject_rate_ids
        old_currency = rate.currency_id
        self.tutor_a.company_id = self.company_b
        self.assertEqual(rate.currency_id, old_currency)
        # The tutor's unpaid lesson now belongs to company B's run, which
        # must refuse to pay it from a rate in company A's currency.
        run = self._make_run(self.company_b)
        with self.assertRaisesRegex(UserError, 'Payroll Tutor A'):
            run.action_generate_preview()

    def test_rate_currency_not_recomputed_when_tutor_rewritten(self):
        rate = self.tutor_a.tutor_subject_rate_ids
        old_currency = rate.currency_id
        self.tutor_a.company_id = self.company_b
        rate.tutor_id = self.tutor_a  # e.g. an import rewriting the same tutor
        self.assertEqual(rate.currency_id, old_currency)
        rate.currency_id = self.company_b.currency_id  # admin corrects it
        self.assertEqual(rate.currency_id, self.company_b.currency_id)

    def test_run_currency_kept_when_company_currency_changes(self):
        run = self._make_run(self.company_b)
        old_currency = run.currency_id
        self.company_b.currency_id = self.company_a.currency_id
        self.assertEqual(run.currency_id, old_currency)

    def test_portal_totals_by_currency(self):
        from odoo.addons.tuition_management.controllers.portal_tutor import TutorPortal
        totals = TutorPortal._payment_totals_by_currency(None, [], 'amount_total', self.tutor_b)
        self.assertEqual(totals, [(self.company_b.currency_id, 0.0)])
