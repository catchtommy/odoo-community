# -*- coding: utf-8 -*-
from datetime import timedelta
from unittest.mock import patch

from odoo import fields, http
from odoo.exceptions import AccessError
from odoo.tests.common import HttpCase, new_test_user, tagged

from .test_bbb_recording import BBB_GET, FakeBBB


@tagged('post_install', '-at_install')
class TestPortalPrivacy(HttpCase):
    """Portal logins see tuition records through the portal pages only.

    The pages check who is asking and then read with sudo(). Direct access would
    let any student, parent or tutor read, or change, everybody's records."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        category = cls.env['subject.category'].create({'name': 'PP Category'})
        subject = cls.env['subject.master'].create({'name': 'PP Maths', 'category_id': category.id})
        grade = cls.env['grade.master'].create({'name': 'PP Grade'})
        coordinator = new_test_user(cls.env, login='pp_coordinator', groups='base.group_user')
        cls.parent = cls.env['parent.profile'].create({'name': 'PP Parent', 'email': 'pp.parent@example.com'})
        cls.student = cls.env['student.profile'].create({
            'name': 'PP Student', 'grade_id': grade.id, 'email': 'pp.student@example.com',
            'parent_id': cls.parent.id})
        cls.tutor = cls.env['tutor.profile'].create({
            'name': 'PP Tutor', 'email': 'pp.tutor@example.com', 'subject_ids': [(6, 0, subject.ids)]})
        for login, profile in (('pp_student', cls.student), ('pp_parent', cls.parent), ('pp_tutor', cls.tutor)):
            new_test_user(cls.env, login=login, password=login, groups='base.group_portal',
                          partner_id=profile.partner_id.id)
        cls.course = cls.env['course.master'].create({
            'name': 'PP Course', 'subject_id': subject.id,
            'tutor_id': cls.tutor.id, 'coordinator_id': coordinator.id})
        cls.enrollment = cls.env['course.enrollment'].create({
            'course_id': cls.course.id, 'student_id': cls.student.id, 'status': 'active'})
        cls.assignment = cls.env['course.assignment'].create({
            'name': 'PP Homework', 'course_id': cls.course.id, 'assignment_type': 'homework',
            'status': 'assigned'})
        cls.submission = cls.env['assignment.submission'].create({
            'assignment_id': cls.assignment.id, 'student_id': cls.student.id})

    def test_no_tuition_model_is_open_to_portal_logins(self):
        own = self.env['ir.model'].search([]).filtered(
            lambda m: m.model in self.env and self.env[m.model]._original_module == 'tuition_management')
        self.assertIn('student.profile', own.mapped('model'))
        self.assertIn('assignment.submission', own.mapped('model'))
        portal = self.env.ref('base.group_portal')
        opened = self.env['ir.model.access'].search([
            ('model_id', 'in', own.ids), '|', ('group_id', 'in', portal.all_implied_ids.ids), ('group_id', '=', False)])
        self.assertFalse(opened.mapped('name'))

    def test_portal_logins_cannot_call_the_models(self):
        for login in ('pp_student', 'pp_parent', 'pp_tutor'):
            user = self.env['res.users'].search([('login', '=', login)])
            for record in (self.student, self.parent, self.tutor, self.course, self.submission):
                with self.subTest(login=login, model=record._name), self.assertRaises(AccessError):
                    record.with_user(user).read(['display_name'])
            with self.subTest(login=login), self.assertRaises(AccessError):
                self.submission.with_user(user).write({'score': 100})

    def test_pages_still_open(self):
        course, assignment = self.course.id, self.assignment.id
        pages = {
            'pp_student': ['/my', '/my/courses', '/my/courses/%s' % self.enrollment.id,
                           '/my/student/schedule', '/my/assignments', '/my/assignments/%s' % assignment,
                           '/my/study-materials', '/my/profile'],
            'pp_parent': ['/my', '/my/parent/children', '/my/parent/children/%s' % self.student.id,
                          '/my/courses/%s' % self.enrollment.id,
                          '/my/parent/schedule', '/my/parent/progress', '/my/tuition/invoices',
                          '/my/study-materials', '/my/profile'],
            'pp_tutor': ['/my', '/my/tutor/courses', '/my/tutor/courses/%s' % course, '/my/tutor/schedule',
                         '/my/tutor/courses/%s/lessons' % course, '/my/tutor/courses/%s/assignments' % course,
                         '/my/tutor/courses/%s/assignments/new' % course, '/my/tutor/assignment/%s' % assignment,
                         '/my/tutor/all-assignments', '/my/tutor/progress',
                         '/my/tutor/courses/%s/progress/new' % course, '/my/tutor/payments', '/my/profile'],
        }
        for login, urls in pages.items():
            self.authenticate(login, login)
            for url in urls:
                with self.subTest(login=login, url=url):
                    response = self.url_open(url, allow_redirects=False)
                    self.assertEqual(response.status_code, 200)

    def test_tutor_starts_and_student_joins_a_class(self):
        params = self.env['ir.config_parameter'].sudo()
        params.set_param('tuition_management.bbb_server_url', 'https://bbb.example.com')
        params.set_param('tuition_management.bbb_secret', 'secret')
        self.course.virtual_provider_default = 'bbb'
        now = fields.Datetime.now()
        lesson = self.env['class.schedule.occurrence'].create({
            'name': 'PP Lesson', 'course_id': self.course.id, 'tutor_id': self.tutor.id,
            'start_datetime': now, 'stop_datetime': now + timedelta(hours=1)})
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.authenticate('pp_tutor', 'pp_tutor')
            started = self.url_open('/my/tutor/lesson/%s/start-class' % lesson.id, allow_redirects=False,
                                    data={'csrf_token': http.Request.csrf_token(self)})
            self.authenticate('pp_student', 'pp_student')
            joined = self.url_open('/my/student/lesson/%s/join-class' % lesson.id, allow_redirects=False)
        for response in (started, joined):
            self.assertIn('https://bbb.example.com/bigbluebutton/api/join', response.headers.get('Location', ''))

    def _post(self, url, **data):
        response = self.url_open(url, data=dict(data, csrf_token=http.Request.csrf_token(self)),
                                 allow_redirects=False)
        self.assertEqual(response.status_code, 303, url)
        self.env.invalidate_all()
        return response

    def test_forms_still_save(self):
        now = fields.Datetime.now()
        lesson = self.env['class.schedule.occurrence'].create({
            'name': 'PP Past Lesson', 'course_id': self.course.id, 'tutor_id': self.tutor.id,
            'start_datetime': now - timedelta(hours=2), 'stop_datetime': now - timedelta(hours=1)})
        Assignment = self.env['course.assignment']
        Report = self.env['progress.report']

        self.authenticate('pp_tutor', 'pp_tutor')
        self._post('/my/tutor/lesson/%s/attendance/save' % lesson.id,
                   **{'status_%s' % self.student.id: 'present', 'topic_covered': 'Fractions'})
        attendance = self.env['attendance.record'].search([('class_schedule_occurrence_id', '=', lesson.id)])
        self.assertEqual((attendance.student_id, attendance.status), (self.student, 'present'))
        self.assertEqual((lesson.lesson_status, lesson.topic_covered), ('completed', 'Fractions'))

        self._post('/my/tutor/courses/%s/assignments/create' % self.course.id,
                   name='PP New', assignment_type='homework')
        created = Assignment.search([('name', '=', 'PP New'), ('course_id', '=', self.course.id)])
        self.assertEqual(len(created), 1)
        self._post('/my/tutor/assignment/%s/edit' % created.id, name='PP Renamed')
        self.assertEqual(created.name, 'PP Renamed')
        self._post('/my/tutor/assignment/%s/assign' % created.id)
        self.assertEqual(created.status, 'assigned')
        self._post('/my/tutor/assignment/%s/delete' % created.id)
        self.assertFalse(created.exists())

        self._post('/my/tutor/submission/%s/grade' % self.submission.id, score='7', feedback='Good')
        self.assertEqual((self.submission.score, self.submission.status), (7, 'completed'))

        self._post('/my/tutor/courses/%s/progress/create' % self.course.id,
                   name='PP Report', student_id=self.student.id)
        report = Report.search([('name', '=', 'PP Report'), ('student_id', '=', self.student.id)])
        self.assertEqual(len(report), 1)
        self._post('/my/tutor/progress/%s/update' % report.id, name='PP Report 2')
        self.assertEqual(report.name, 'PP Report 2')
        self._post('/my/tutor/progress/%s/delete' % report.id)
        self.assertFalse(report.exists())

        answer = self.env['ir.attachment'].create({
            'name': 'answer.txt', 'raw': b'answer',
            'res_model': 'assignment.submission', 'res_id': self.submission.id})
        self.submission.attachment_ids = answer
        self.authenticate('pp_student', 'pp_student')
        self._post('/my/assignments/%s/submission/delete-file/%s' % (self.assignment.id, answer.id))
        self.assertFalse(answer.exists())

        for login, profile in (('pp_student', self.student), ('pp_parent', self.parent), ('pp_tutor', self.tutor)):
            self.authenticate(login, login)
            self._post('/my/profile/save', city='PP City')
            self.assertEqual(profile.partner_id.city, 'PP City')

    def test_provider_box_is_hidden_from_tutors(self):
        self.course.virtual_provider_default = 'bbb'
        self.authenticate('pp_tutor', 'pp_tutor')
        page = self.url_open('/my/tutor/courses/%s' % self.course.id).text
        self.assertIn('Next Session', page)
        self.assertNotIn('Virtual Classroom Settings', page)
        self.assertNotIn('update-provider', page)
        self._post('/my/tutor/courses/%s/update-provider' % self.course.id, provider='zoom')
        self.assertEqual(self.course.virtual_provider_default, 'bbb')
