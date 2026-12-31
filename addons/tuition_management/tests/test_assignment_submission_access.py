# -*- coding: utf-8 -*-
from lxml import html

from odoo import http
from odoo.tests.common import HttpCase, new_test_user, tagged


@tagged('post_install', '-at_install')
class TestAssignmentSubmissionAccess(HttpCase):
    """Whoever is told an assignment was submitted can open what was submitted."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        category = cls.env['subject.category'].create({'name': 'SA Category'})
        subject = cls.env['subject.master'].create({'name': 'SA Maths', 'category_id': category.id})
        grade = cls.env['grade.master'].create({'name': 'SA Grade'})
        cls.coordinator = new_test_user(cls.env, login='sa_coordinator', password='sa_coordinator',
                                        groups='base.group_user')
        cls.student = cls.env['student.profile'].create({
            'name': 'SA Student', 'grade_id': grade.id, 'email': 'sa.student@example.com'})
        tutor = cls.env['tutor.profile'].create({
            'name': 'SA Tutor', 'email': 'sa.tutor@example.com', 'subject_ids': [(6, 0, subject.ids)]})
        for login, profile in (('sa_student', cls.student), ('sa_tutor', tutor)):
            new_test_user(cls.env, login=login, password=login, groups='base.group_portal',
                          partner_id=profile.partner_id.id)
        course = cls.env['course.master'].create({
            'name': 'SA Course', 'subject_id': subject.id,
            'tutor_id': tutor.id, 'coordinator_id': cls.coordinator.id})
        cls.env['course.enrollment'].create({
            'course_id': course.id, 'student_id': cls.student.id, 'status': 'active'})
        cls.source = cls.env['ir.attachment'].create({'name': 'sheet.txt', 'raw': b'questions'})
        cls.assignment = cls.env['course.assignment'].create({
            'name': 'SA Homework', 'course_id': course.id, 'assignment_type': 'homework',
            'status': 'assigned', 'attachment_ids': [(6, 0, cls.source.ids)]})

    def _submit(self, data=None, files=None):
        self.authenticate('sa_student', 'sa_student')
        response = self.url_open(
            '/my/assignments/%s/submit' % self.assignment.id,
            data=dict(data or {}, csrf_token=http.Request.csrf_token(self)),
            files=files or [('submission_file', ('', b'', 'application/octet-stream'))])
        self.env.invalidate_all()
        return response

    def _submission(self):
        return self.env['assignment.submission'].search([('assignment_id', '=', self.assignment.id)])

    def test_tutor_and_coordinator_can_open_submitted_file(self):
        self._submit(files=[('submission_file', ('answer.txt', b'my answer', 'text/plain'))])
        attachment = self._submission().attachment_ids
        self.assertEqual(len(attachment), 1)

        self.authenticate('sa_tutor', 'sa_tutor')
        page = self.url_open('/my/tutor/assignment/%s' % self.assignment.id).text
        attachment.invalidate_recordset()
        link = '/web/content/%s?access_token=%s' % (attachment.id, attachment.access_token)
        self.assertIn(link, page)
        self.assertEqual(self.url_open(link).content, b'my answer')

        # Backend (assignment form): no token, normal access rights.
        self.authenticate('sa_coordinator', 'sa_coordinator')
        response = self.url_open('/web/content/%s' % attachment.id)
        self.assertEqual((response.status_code, response.content), (200, b'my answer'))

    def test_empty_submission_is_refused(self):
        page = self._submit().text
        self.assertFalse(self._submission())
        self.assertEqual(self.assignment.status, 'assigned')
        self.assertIn('Please choose a file', page)

    def test_empty_annotated_submission_is_refused(self):
        """The annotate page's export came out empty."""
        page = self._submit({'annotated_image': 'data:,', 'source_attachment_id': self.source.id}).text
        self.assertFalse(self._submission())
        self.assertIn('Please choose a file', page)
        self.assertNotIn('>Submitted<', page)

    def test_note_only_submission_is_marked_for_the_tutor(self):
        self._submit({'student_note': 'Done on paper'})
        self.assertEqual(self._submission().notes, 'Done on paper')
        self.authenticate('sa_tutor', 'sa_tutor')
        page = self.url_open('/my/tutor/assignment/%s' % self.assignment.id).text
        self.assertIn('Done on paper', page)
        self.assertIn('No file attached', page)

    def test_tutor_sees_a_labelled_download_button(self):
        """An icon alone is not enough: the portal doesn't load the icon font.
        Files that can't be previewed (Word...) have no other button."""
        self._submit(files=[('submission_file', ('answer.docx', b'my answer', 'application/msword'))])
        self.authenticate('sa_tutor', 'sa_tutor')
        doc = html.fromstring(self.url_open('/my/tutor/assignment/%s' % self.assignment.id).text)
        attachments = self._submission().attachment_ids | self.source
        self.assertEqual(len(attachments), 2)
        for attachment in attachments:
            link = doc.xpath('//a[starts-with(@href, "/web/content/%s?") and contains(@href, "download=true")]' % attachment.id)
            self.assertEqual([a.text_content().strip() for a in link], ['Download'])
            self.assertEqual(self.url_open(link[0].get('href')).content, attachment.raw)

    def test_student_submits_several_files_and_adds_more(self):
        self._submit(files=[
            ('submission_file', ('page1.txt', b'one', 'text/plain')),
            ('submission_file', ('page2.txt', b'two', 'text/plain'))])
        submission = self._submission()
        self.assertEqual(set(submission.attachment_ids.mapped('raw')), {b'one', b'two'})
        self.assertEqual(submission.attachment_ids.mapped('res_id'), [submission.id] * 2)

        self._submit(files=[
            ('submission_file', ('page3.txt', b'three', 'text/plain')),
            ('submission_file', ('page4.txt', b'four', 'text/plain'))])
        self.assertEqual(self._submission(), submission)
        self.assertEqual(len(submission.attachment_ids), 4)

        self.authenticate('sa_tutor', 'sa_tutor')
        page = self.url_open('/my/tutor/assignment/%s' % self.assignment.id).text
        for number in range(1, 5):
            self.assertIn('page%s.txt' % number, page)

    def test_upload_over_20_mb_in_total_is_refused(self):
        half = b'x' * (11 * 1024 * 1024)
        page = self._submit(files=[
            ('submission_file', ('a.txt', half, 'text/plain')),
            ('submission_file', ('b.txt', half, 'text/plain'))]).text
        self.assertIn('larger than 20 MB', page)
        self.assertFalse(self._submission())

        self.authenticate('sa_tutor', 'sa_tutor')
        course = self.assignment.course_id
        for url in ('/my/tutor/courses/%s/assignments/create' % course.id,
                    '/my/tutor/assignment/%s/edit' % self.assignment.id):
            page = self.url_open(url, data={
                'csrf_token': http.Request.csrf_token(self), 'name': 'SA Too Large'},
                files=[('attachment', (name, half, 'text/plain')) for name in ('a.txt', 'b.txt')]).text
            self.assertIn('larger than 20 MB', page)
        self.env.invalidate_all()
        self.assertFalse(self.env['course.assignment'].search([('name', '=', 'SA Too Large')]))
        self.assertEqual(self.assignment.attachment_ids, self.source)

        self._submit(files=[('submission_file', ('a.txt', half, 'text/plain'))])
        self.assertEqual(self._submission().attachment_ids.raw, half)

    def test_five_files_of_4_mb_are_accepted(self):
        """The limit is on the total: exactly 20 MB is still fine."""
        files = [('%s.txt' % n, b'x' * (4 * 1024 * 1024), 'text/plain') for n in range(5)]
        self._submit(files=[('submission_file', file) for file in files])
        self.assertEqual(len(self._submission().attachment_ids), 5)

        self.authenticate('sa_tutor', 'sa_tutor')
        for url, name in (
            ('/my/tutor/courses/%s/assignments/create' % self.assignment.course_id.id, 'SA Five Files'),
            ('/my/tutor/assignment/%s/edit' % self.assignment.id, 'SA Homework'),
        ):
            self.url_open(url, data={'csrf_token': http.Request.csrf_token(self), 'name': name},
                          files=[('attachment', file) for file in files])
        self.env.invalidate_all()
        created = self.env['course.assignment'].search([('name', '=', 'SA Five Files')])
        self.assertEqual(len(created.attachment_ids), 5)
        self.assertEqual(len(self.assignment.attachment_ids), 6)  # 5 new + the original

    def test_zero_byte_file_is_refused(self):
        page = self._submit({'student_note': 'See file'}, files=[
            ('submission_file', ('good.txt', b'fine', 'text/plain')),
            ('submission_file', ('empty.docx', b'', 'application/msword'))]).text
        self.assertIn('One of your files is empty', page)
        self.assertFalse(self._submission())
        self.assertEqual(self.assignment.status, 'assigned')
