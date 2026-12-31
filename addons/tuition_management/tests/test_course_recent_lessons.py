# -*- coding: utf-8 -*-
from datetime import datetime, timedelta

from freezegun import freeze_time
from lxml import etree

from odoo.tests.common import TransactionCase, tagged


@tagged('post_install', '-at_install')
class TestCourseRecentLessons(TransactionCase):
    """The course's Lessons tab opens on recent and upcoming lessons."""

    NOW = datetime(2026, 12, 31, 20, 0)

    def setUp(self):
        super().setUp()
        freezer = freeze_time(self.NOW)
        freezer.start()
        self.addCleanup(freezer.stop)
        self.env.user.tz = 'UTC'
        self.course = self.env['course.master'].create({'name': 'Recent Lessons Course'})
        self.old = self._lesson(self.NOW - timedelta(days=10))
        self.three_days = self._lesson(self.NOW - timedelta(days=3))
        self.yesterday = self._lesson(self.NOW - timedelta(days=1))
        self.today = self._lesson(self.NOW)
        self.next_month = self._lesson(self.NOW + timedelta(days=30))

    def _lesson(self, start, status='scheduled', course=None):
        return self.env['class.schedule.occurrence'].create({
            'name': 'Lesson %s' % start, 'course_id': (course or self.course).id, 'lesson_status': status,
            'start_datetime': start, 'stop_datetime': start + timedelta(hours=1)})

    def _recent(self):
        self.env.invalidate_all()
        return self.course.recent_occurrence_ids

    def test_old_lessons_are_left_out(self):
        self.assertEqual(self._recent(), self.yesterday | self.today | self.next_month)
        self.assertEqual(self._recent()[0], self.yesterday)
        self.assertEqual(len(self.course.occurrence_ids), 5)

    def test_window_starts_at_the_users_midnight(self):
        # 20:00 UTC on 31 Dec is 01:30 on 1 Jan in India: the window opens on
        # 30 Dec 00:00 there, 29 Dec 18:30 UTC.
        self.env.user.tz = 'Asia/Kolkata'
        before = self._lesson(datetime(2026, 12, 29, 18, 29))
        after = self._lesson(datetime(2026, 12, 29, 18, 30))
        self.assertIn(after, self._recent())
        self.assertNotIn(before, self._recent())
        self.assertEqual(self.course.older_lesson_count, 3)
        self.env.user.tz = 'UTC'
        self.assertIn(before, self._recent())

    def test_counts(self):
        self._lesson(self.NOW - timedelta(days=8), status='cancelled')
        self._lesson(self.NOW - timedelta(days=9), status='completed')
        other = self.env['course.master'].create({'name': 'Other Course'})
        self._lesson(self.NOW - timedelta(days=9), course=other)
        self.env.invalidate_all()
        self.assertEqual((self.course.older_lesson_count, self.course.older_unmarked_lesson_count), (4, 2))
        self.assertEqual((other.older_lesson_count, other.older_unmarked_lesson_count), (1, 1))
        self.old.lesson_status = 'completed'
        self.assertEqual((self.course.older_lesson_count, self.course.older_unmarked_lesson_count), (4, 1))
        new = self.env['course.master'].new({'name': 'Unsaved'})
        self.assertEqual((new.older_lesson_count, new.older_unmarked_lesson_count), (0, 0))

    def test_editing_through_the_recent_list(self):
        self.course.write({'recent_occurrence_ids': [(1, self.today.id, {'is_demo': True})]})
        self.assertTrue(self.today.is_demo)
        self.env.invalidate_all()
        self.assertEqual(len(self.course.occurrence_ids), 5)
        self.assertFalse(self.old.is_demo)

    def test_both_lists_are_the_same(self):
        arch = etree.fromstring(self.env.ref('tuition_management.view_course_master_form').arch)
        lists = []
        for name in ('recent_occurrence_ids', 'occurrence_ids'):
            node, = arch.xpath("//page[@name='lessons']/field[@name='%s']/list" % name)
            lists.append([(n.tag, dict(n.attrib)) for n in node.iter(etree.Element)])
        self.assertEqual(lists[0], lists[1])
