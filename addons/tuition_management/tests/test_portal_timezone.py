# -*- coding: utf-8 -*-
import re
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from odoo import fields, http
from odoo.tests.common import HttpCase, new_test_user, tagged

from odoo.addons.tuition_management.controllers.portal_mixin import PortalMixin


@tagged('post_install', '-at_install')
class TestPortalTimezone(HttpCase):
    """Every date and time in the portals is in the logged-in person's timezone.
    Everything here happens at 20:00 UTC: the next day, 05:00, in Tokyo."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        category = env['subject.category'].create({'name': 'TZ Cat'})
        subject = env['subject.master'].create({'name': 'TZ Maths', 'category_id': category.id})
        grade = env['grade.master'].create({'name': 'TZ Grade'})
        parent = env['parent.profile'].create({
            'name': 'TZ Parent', 'email': 'tz.parent@example.com', 'timezone': 'Asia/Tokyo'})
        cls.student = env['student.profile'].create({
            'name': 'TZ Student', 'grade_id': grade.id, 'email': 'tz.student@example.com',
            'parent_id': parent.id, 'timezone': 'Asia/Tokyo'})
        cls.tutor = env['tutor.profile'].create({
            'name': 'TZ Tutor', 'email': 'tz.tutor@example.com', 'subject_ids': [(6, 0, subject.ids)],
            'timezone': 'Asia/Tokyo'})
        for login, profile in (('tz_student', cls.student), ('tz_parent', parent), ('tz_tutor', cls.tutor)):
            # No timezone on the login itself: the profile's counts.
            new_test_user(env, login=login, password=login, groups='base.group_portal',
                          partner_id=profile.partner_id.id, tz=False)
        cls.course = env['course.master'].create({
            'name': 'TZ Course', 'subject_id': subject.id, 'tutor_id': cls.tutor.id, 'status': 'active'})
        cls.enrollment = env['course.enrollment'].create({
            'course_id': cls.course.id, 'student_id': cls.student.id})
        today = fields.Date.today()
        # Wednesday of next week, so its Tokyo day is in the same week.
        cls.day = today + timedelta(days=9 - today.weekday())
        cls.upcoming = cls._lesson(datetime.combine(cls.day, datetime.min.time()).replace(hour=20))
        cls.moment = datetime(2026, 3, 10, 20, 0)
        cls.past = cls._lesson(cls.moment, lesson_status='completed')
        env['attendance.record'].create({
            'class_schedule_occurrence_id': cls.past.id, 'student_id': cls.student.id,
            'attendance_date': cls.moment.date(), 'status': 'present'})
        cls.assignment = env['course.assignment'].create({
            'name': 'TZ Homework', 'course_id': cls.course.id, 'assignment_type': 'homework',
            'status': 'assigned', 'assigned_date': '2026-01-01'})
        env['assignment.submission'].create({
            'assignment_id': cls.assignment.id, 'student_id': cls.student.id, 'submission_date': cls.moment})
        material = env['course.study.material'].create({
            'name': 'TZ Notes', 'course_id': cls.course.id, 'student_id': cls.student.id,
            'file_name': 'n.pdf', 'file': 'JVBERi0xLjQK'})
        env.flush_all()
        for record in (cls.assignment, material):
            env.cr.execute('UPDATE %s SET create_date = %%s WHERE id = %%s' % record._table, [cls.moment, record.id])
        env.invalidate_all()

    @classmethod
    def _lesson(cls, start, **extra):
        return cls.env['class.schedule.occurrence'].create({
            'name': 'TZ Course - %s' % start.strftime('%a %b %d, %Y'), 'course_id': cls.course.id,
            'tutor_id': cls.tutor.id, 'start_datetime': start, 'stop_datetime': start + timedelta(hours=1), **extra})

    def _page(self, login, url):
        self.authenticate(login, login)
        response = self.url_open(url)
        self.assertEqual(response.status_code, 200, url)
        self.assertEqual(response.url.split('/my', 1)[1], url.split('/my', 1)[1], 'redirected')
        return response.text

    def test_pages_show_the_persons_own_time(self):
        local = self.day + timedelta(days=1)
        table = local.strftime('%a %d %b, 05:00 JST')
        course = '/my/courses/%d?week_offset=1' % self.enrollment.id
        tutor_course = '/my/tutor/courses/%d' % self.course.id
        for login, url, texts in (
            ('tz_student', course, [table, local.strftime('%a %d %b %Y, 05:00 JST')]),
            ('tz_parent', course, [table]),
            ('tz_parent', '/my/parent/children/%d' % self.student.id, ['11 Mar 2026']),
            ('tz_student', '/my/assignments', ['11 Mar 2026']),
            ('tz_student', '/my/assignments/%d' % self.assignment.id, ['11 Mar 2026 05:00 AM JST']),
            ('tz_student', '/my/study-materials', ['11 Mar 2026']),
            ('tz_parent', '/my/study-materials', ['11 Mar 2026']),
            ('tz_tutor', tutor_course, ['11 Mar 2026']),
            ('tz_tutor', tutor_course + '/lessons?week=next', [local.strftime('%a, %d %b %Y'), '05:00 AM']),
            ('tz_tutor', tutor_course + '/assignments', ['11 Mar 2026']),
            ('tz_tutor', '/my/tutor/all-assignments', ['11 Mar 2026']),
            ('tz_tutor', '/my/tutor/assignment/%d' % self.assignment.id, ['11 Mar 2026, 05:00 AM JST']),
            ('tz_tutor', '/my/tutor/lesson/%d/attendance' % self.past.id, ['Wed, 11 Mar 2026 05:00 JST']),
        ):
            with self.subTest(login=login, url=url):
                page = self._page(login, url)
                for text in texts:
                    self.assertIn(text, page)
                for utc_text in ('10 Mar 2026', 'Mar 10, 2026', self.day.strftime('%a %d %b'), ' UTC<'):
                    self.assertNotIn(utc_text, page)

    def test_today_for_new_records_is_the_tutors_day(self):
        self.authenticate('tz_tutor', 'tz_tutor')
        day = fields.Date.to_date('2026-03-11')
        with patch.object(PortalMixin, '_tz_today', lambda self: day):
            self.url_open('/my/tutor/courses/%d/progress/create' % self.course.id, data={
                'name': 'TZ Report', 'student_id': self.student.id, 'csrf_token': http.Request.csrf_token(self)})
            self.url_open('/my/tutor/courses/%d/assignments/create' % self.course.id, data={
                'name': 'TZ New Homework', 'csrf_token': http.Request.csrf_token(self)})
        report = self.env['progress.report'].search([('name', '=', 'TZ Report')])
        homework = self.env['course.assignment'].search([('name', '=', 'TZ New Homework')])
        self.assertEqual((report.report_date, homework.assigned_date), (day, day))

    def test_templates_never_format_a_stored_datetime_directly(self):
        """Stored datetimes are UTC: use fmt_dt. The ...Z form is read by scripts."""
        datetime_fields = '|'.join({
            name for model in self.env.registry.values() if model._module and
            getattr(model, '_original_module', '') == 'tuition_management'
            for name, field in model._fields.items() if field.type == 'datetime'})
        direct = re.compile(r"\b(%s)\b(\.strftime\((?!'%%Y-%%m-%%dT%%H:%%M:%%SZ')|\"(?=[\s/]*(t-options|/?>)))" % datetime_fields)
        views = Path(__file__).parent.parent / 'views'
        for path in views.glob('portal_*.xml'):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if 't-if=' in line and 'strftime' not in line and 't-options' not in line:
                    continue
                self.assertIsNone(direct.search(line), '%s:%d' % (path.name, number))
