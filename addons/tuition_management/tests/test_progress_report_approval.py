# -*- coding: utf-8 -*-
from odoo.exceptions import AccessError
from odoo.tests.common import TransactionCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestProgressReportApproval(TransactionCase):
    """Submitted progress reports are listed under Approvals and can be
    approved/rejected there, only by users with the approve permission."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        category = cls.env['subject.category'].create({'name': 'PR Category'})
        subject = cls.env['subject.master'].create({'name': 'PR Maths', 'category_id': category.id})
        grade = cls.env['grade.master'].create({'name': 'PR Grade 8'})
        cls.course = cls.env['course.master'].create({
            'name': 'PR Course', 'category_id': category.id, 'subject_id': subject.id,
        })
        cls.student = cls.env['student.profile'].create({
            'name': 'PR Student', 'grade_id': grade.id, 'email': 'pr.student@example.com',
        })
        cls.portal_user = new_test_user(cls.env, login='pr_portal_tutor', groups='base.group_portal')
        cls.staff = new_test_user(cls.env, login='pr_staff', groups='base.group_user')
        cls.approver = new_test_user(
            cls.env, login='pr_approver',
            groups='base.group_user,tuition_management.group_tuition_progress_report_approve')
        cls.action = cls.env.ref('tuition_management.action_approval_progress_report')

    def _portal_report(self, name='PR Report'):
        # The tutor portal creates reports with sudo() as the portal user.
        return self.env['progress.report'].with_user(self.portal_user).sudo().create({
            'name': name, 'course_id': self.course.id, 'student_id': self.student.id,
        })

    def _pending(self):
        from odoo.tools.safe_eval import safe_eval
        return self.env['progress.report'].search(safe_eval(self.action.domain))

    def test_portal_report_is_listed_for_approval(self):
        report = self._portal_report()
        self.assertEqual(report.state, 'submitted')
        self.assertIn(report, self._pending())

    def test_approver_approves_from_list(self):
        report = self._portal_report()
        report.with_user(self.approver).action_approve()
        self.assertEqual(report.state, 'approved')
        self.assertNotIn(report, self._pending())

    def test_approver_rejects_with_reason(self):
        report = self._portal_report()
        report.with_user(self.approver).write({'rejection_reason': 'Add more detail'})
        report.with_user(self.approver).action_reject()
        self.assertEqual(report.state, 'rejected')
        self.assertEqual(report.rejection_reason, 'Add more detail')
        self.assertNotIn(report, self._pending())

    def test_staff_without_permission_cannot_approve(self):
        report = self._portal_report()
        with self.assertRaises(AccessError):
            report.with_user(self.staff).action_approve()
        with self.assertRaises(AccessError):
            report.with_user(self.staff).action_reject()
        self.assertEqual(report.state, 'submitted')

    def test_portal_tutor_cannot_self_approve(self):
        report = self._portal_report()
        with self.assertRaises(AccessError):
            report.with_user(self.portal_user).sudo().write({'state': 'approved'})

    def test_portal_tutor_can_still_edit_report(self):
        report = self._portal_report()
        report.with_user(self.portal_user).sudo().write({'comments': 'Updated by tutor'})
        self.assertEqual(report.comments, 'Updated by tutor')

    def test_admin_group_implies_permission(self):
        admin_group = self.env.ref('tuition_management.group_tuition_admin')
        self.assertIn(self.env.ref('tuition_management.group_tuition_progress_report_approve'),
                      admin_group.all_implied_ids)

    def test_menu_present(self):
        menu = self.env.ref('tuition_management.menu_tuition_approval_progress_report')
        self.assertEqual(menu.parent_id, self.env.ref('tuition_management.menu_tuition_approvals'))
        self.assertEqual(menu.action, self.action)
