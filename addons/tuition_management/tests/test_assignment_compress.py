# -*- coding: utf-8 -*-
import base64
import io

from PIL import Image
from pypdf import PdfReader

from odoo import http
from odoo.tests.common import HttpCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestAssignmentCompress(HttpCase):
    """PDFs uploaded to assignments by tutors and students are compressed."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        category = cls.env['subject.category'].create({'name': 'AC Category'})
        subject = cls.env['subject.master'].create({'name': 'AC Maths', 'category_id': category.id})
        grade = cls.env['grade.master'].create({'name': 'AC Grade'})
        coordinator = new_test_user(cls.env, login='ac_coordinator', groups='base.group_user')
        cls.student = cls.env['student.profile'].create({
            'name': 'AC Student', 'grade_id': grade.id, 'email': 'ac.student@example.com'})
        tutor = cls.env['tutor.profile'].create({
            'name': 'AC Tutor', 'email': 'ac.tutor@example.com', 'subject_ids': [(6, 0, subject.ids)]})
        for login, profile in (('ac_student', cls.student), ('ac_tutor', tutor)):
            new_test_user(cls.env, login=login, password=login, groups='base.group_portal',
                          partner_id=profile.partner_id.id)
        cls.course = cls.env['course.master'].create({
            'name': 'AC Course', 'subject_id': subject.id,
            'tutor_id': tutor.id, 'coordinator_id': coordinator.id})
        cls.env['course.enrollment'].create({
            'course_id': cls.course.id, 'student_id': cls.student.id, 'status': 'active'})
        cls.assignment = cls.env['course.assignment'].create({
            'name': 'AC Homework', 'course_id': cls.course.id,
            'assignment_type': 'homework', 'status': 'assigned'})
        # A one-page "phone scan", far sharper than 200 dpi
        cls.scan = cls._scan_pdf(95)

    @staticmethod
    def _scan_pdf(quality):
        buf = io.BytesIO()
        Image.effect_noise((3000, 4000), 40).convert('RGB').save(
            buf, 'PDF', quality=quality, resolution=72 * 4000 / 842)
        return buf.getvalue()

    def _post(self, login, url, data=None, files=None):
        self.authenticate(login, login)
        response = self.url_open(
            url, data=dict(data or {}, csrf_token=http.Request.csrf_token(self)),
            files=files, allow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.env.invalidate_all()

    def _assert_compressed(self, attachment, original=None):
        self.assertEqual(len(attachment), 1)
        self.assertEqual(attachment.mimetype, 'application/pdf')
        self.assertLess(len(attachment.raw), len(original or self.scan) * 0.5)
        self.assertEqual(len(PdfReader(io.BytesIO(attachment.raw)).pages), 1)

    def test_tutor_create_with_several_files(self):
        self._post('ac_tutor', '/my/tutor/courses/%s/assignments/create' % self.course.id,
                   {'name': 'AC New', 'assignment_type': 'homework', 'description': 'x'},
                   [('attachment', ('scan.pdf', self.scan, 'application/pdf')),
                    ('attachment', ('notes.txt', b'plain notes', 'text/plain'))])
        atts = self.env['course.assignment'].search([('name', '=', 'AC New')]).attachment_ids
        self._assert_compressed(atts.filtered(lambda a: a.name == 'scan.pdf'))
        self.assertEqual(atts.filtered(lambda a: a.name == 'notes.txt').raw, b'plain notes')

    def test_tutor_edit(self):
        self._post('ac_tutor', '/my/tutor/assignment/%s/edit' % self.assignment.id,
                   {'name': 'AC Homework'},
                   [('attachment', ('scan.pdf', self.scan, 'application/pdf'))])
        self._assert_compressed(self.assignment.attachment_ids)

    def _submission(self):
        return self.env['assignment.submission'].search([
            ('assignment_id', '=', self.assignment.id), ('student_id', '=', self.student.id)])

    def test_student_submission(self):
        self._post('ac_student', '/my/assignments/%s/submit' % self.assignment.id,
                   files=[('submission_file', ('scan.pdf', self.scan, 'application/pdf'))])
        self._assert_compressed(self._submission().attachment_ids)

    def test_student_annotated_pdf(self):
        # Sent as a base64 form field, which Odoo limits to 10 MB
        # (max_form_memory_size), i.e. a PDF of about 7.5 MB.
        scan = self._scan_pdf(85)
        self.assertLess(len(scan), 7 * 1024 * 1024)
        self._post('ac_student', '/my/assignments/%s/submit' % self.assignment.id, {
            'annotated_image': 'data:application/pdf;base64,' + base64.b64encode(scan).decode()})
        self._assert_compressed(self._submission().attachment_ids, scan)
