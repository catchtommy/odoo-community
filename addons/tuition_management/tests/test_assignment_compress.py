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
        self._post('ac_student', '/my/assignments/%s/submit' % self.assignment.id,
                   files=[('annotated_file', ('annotated.pdf', self.scan, 'application/pdf'))])
        self._assert_compressed(self._submission().attachment_ids)

    def test_student_annotated_pdf_over_form_field_limit(self):
        # Sent as a file, so Odoo's 10 MB limit for form fields
        # (max_form_memory_size) must not apply.
        big = self.scan + b'\n%' + b'x' * (14 * 1024 * 1024 - len(self.scan))
        self._post('ac_student', '/my/assignments/%s/submit' % self.assignment.id,
                   files=[('annotated_file', ('annotated.pdf', big, 'application/pdf'))])
        self.assertEqual(len(self._submission().attachment_ids), 1)

    def test_student_annotated_file_counts_towards_the_limit(self):
        half = b'%PDF' + b'x' * (11 * 1024 * 1024)
        self._post('ac_student', '/my/assignments/%s/submit' % self.assignment.id, files=[
            ('submission_file', ('a.pdf', half, 'application/pdf')),
            ('annotated_file', ('annotated.pdf', half, 'application/pdf'))])
        self.assertFalse(self._submission())

    def test_student_annotated_image_named_after_source(self):
        buf = io.BytesIO()
        Image.new('RGB', (40, 40), 'white').save(buf, 'JPEG')
        source = self.env['ir.attachment'].create({'name': 'sheet.png', 'raw': b'x'})
        self.assignment.attachment_ids = source
        self._post('ac_student', '/my/assignments/%s/submit' % self.assignment.id,
                   {'source_attachment_id': source.id},
                   [('annotated_file', ('annotated.jpg', buf.getvalue(), 'image/jpeg'))])
        attachment = self._submission().attachment_ids
        self.assertEqual((attachment.name, attachment.mimetype), ('sheet.jpg', 'image/jpeg'))
        self.assertEqual(self._submission().submitted_resource_ids, source)

    def test_student_annotated_other_type_is_ignored(self):
        self._post('ac_student', '/my/assignments/%s/submit' % self.assignment.id,
                   files=[('annotated_file', ('x.html', b'<b>x</b>', 'text/html'))])
        self.assertFalse(self._submission().attachment_ids)

    def test_student_annotated_pdf_from_previous_script(self):
        # Pages opened before the update send a base64 form field.
        scan = self._scan_pdf(85)
        self._post('ac_student', '/my/assignments/%s/submit' % self.assignment.id, {
            'annotated_image': 'data:application/pdf;base64,' + base64.b64encode(scan).decode()})
        self._assert_compressed(self._submission().attachment_ids, scan)

    def test_annotation_switched_off(self):
        """Students view / download the tutor's file, then upload their own."""
        source = self.env['ir.attachment'].create({
            'name': 'sheet.pdf', 'raw': self.scan, 'mimetype': 'application/pdf'})
        self.assignment.attachment_ids = source
        self.authenticate('ac_student', 'ac_student')
        page_url = '/my/assignments/%s' % self.assignment.id
        annotate_url = '%s/annotate/%s' % (page_url, source.id)
        page = self.url_open(page_url).text
        self.assertNotIn('/annotate/', page)
        self.assertIn('name="submission_file"', page)

        view_url = '/web/content/%s?access_token=%s' % (source.id, source.access_token)
        self.assertIn('href="%s"' % view_url, page)
        view = self.url_open(view_url)
        self.assertEqual(view.content, self.scan)
        self.assertTrue(view.headers['Content-Disposition'].startswith('inline'))
        download = self.url_open(view_url + '&download=true')
        self.assertTrue(download.headers['Content-Disposition'].startswith('attachment'))

        old_link = self.url_open(annotate_url, allow_redirects=False)
        self.assertEqual(old_link.status_code, 303)
        self.assertTrue(old_link.headers['Location'].endswith(page_url))

    def test_annotation_switched_off_for_tutor(self):
        """Tutors open their own files and the student's directly."""
        Attachment = self.env['ir.attachment']
        source, answer = Attachment.create([
            {'name': name, 'raw': self.scan, 'mimetype': 'application/pdf'}
            for name in ('sheet.pdf', 'answer.pdf')])
        self.assignment.attachment_ids = source
        self.env['assignment.submission'].create({
            'assignment_id': self.assignment.id, 'student_id': self.student.id,
            'status': 'submitted', 'attachment_ids': [(6, 0, answer.ids)]})
        self.authenticate('ac_tutor', 'ac_tutor')
        page_url = '/my/tutor/assignment/%s' % self.assignment.id
        page = self.url_open(page_url).text
        self.assertNotIn('/preview/', page)
        for attachment in (source, answer):
            view_url = '/web/content/%s?access_token=%s' % (attachment.id, attachment.access_token)
            self.assertIn('href="%s"' % view_url, page)
            view = self.url_open(view_url)
            self.assertEqual(view.content, self.scan)
            self.assertTrue(view.headers['Content-Disposition'].startswith('inline'))

        old_link = self.url_open('%s/preview/%s' % (page_url, source.id), allow_redirects=False)
        self.assertEqual(old_link.status_code, 303)
        self.assertTrue(old_link.headers['Location'].endswith(page_url))
