# -*- coding: utf-8 -*-
from datetime import timedelta
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse

import requests

from odoo import fields
from odoo.exceptions import AccessError
from odoo.tests.common import HttpCase, TransactionCase, new_test_user, tagged

from odoo.addons.tuition_management.services.virtual_classroom_service import (
    RECORDING_NOT_AVAILABLE,
)

BBB_GET = 'odoo.addons.tuition_management.providers.bbb.requests.get'
PLAYBACK = 'https://bbb.example.com/playback/presentation/2.3/%s'


def _response(text):
    resp = MagicMock()
    resp.status_code = 200
    resp.text = text
    return resp


def _recording_xml(record_id, meeting_id, occurrence_id=None, start_ms=1700000000000):
    metadata = ''
    if occurrence_id is not None:
        metadata = '<metadata><tuition_occurrence_id>%s</tuition_occurrence_id></metadata>' % occurrence_id
    return (
        '<recording><recordID>%(rid)s</recordID><meetingID>%(mid)s</meetingID>'
        '<published>true</published><state>published</state>'
        '<startTime>%(start)s</startTime><endTime>%(end)s</endTime>%(meta)s'
        '<playback>'
        '<format><type>podcast</type><url>https://bbb.example.com/podcast/%(rid)s</url></format>'
        '<format><type>presentation</type><url>%(url)s</url></format>'
        '</playback></recording>'
    ) % {
        'rid': record_id, 'mid': meeting_id, 'start': start_ms, 'end': start_ms + 45 * 60 * 1000,
        'meta': metadata, 'url': PLAYBACK % record_id,
    }


def _recordings_response(*recordings):
    if not recordings:
        return _response('<response><returncode>SUCCESS</returncode><recordings/>'
                         '<messageKey>noRecordings</messageKey></response>')
    return _response('<response><returncode>SUCCESS</returncode><recordings>%s</recordings></response>'
                     % ''.join(recordings))


class FakeBBB:
    """Fake BBB API that records every call. `recordings` is the list of
    recording XML snippets the server holds; getRecordings returns the ones
    matching the recordID / meetingID asked for (it honours the meta filter
    only if `honour_meta`). `fail` makes every call raise a network error."""

    def __init__(self, recordings=(), fail=False, honour_meta=True):
        self.calls = []
        self.recordings = list(recordings)
        self.fail = fail
        self.honour_meta = honour_meta

    def __call__(self, url, **kwargs):
        action = url.split('/bigbluebutton/api/')[1].split('?')[0]
        params = {k: v[0] for k, v in parse_qs(urlparse(url).query).items() if k != 'checksum'}
        self.calls.append((action, params))
        if self.fail:
            raise requests.exceptions.ConnectionError('BBB down')
        if action == 'getMeetingInfo':
            return _response('<response><returncode>FAILED</returncode>'
                             '<messageKey>notFound</messageKey></response>')
        if action == 'getRecordings':
            matches = []
            for xml in self.recordings:
                if 'recordID' in params and '<recordID>%s</recordID>' % params['recordID'] not in xml:
                    continue
                if 'meetingID' in params and '<meetingID>%s</meetingID>' % params['meetingID'] not in xml:
                    continue
                meta = params.get('meta_tuition_occurrence_id')
                if self.honour_meta and meta and \
                        '<tuition_occurrence_id>%s</tuition_occurrence_id>' % meta not in xml:
                    continue
                matches.append(xml)
            return _recordings_response(*matches)
        return _response('<response><returncode>SUCCESS</returncode></response>')

    def actions(self, name):
        return [params for action, params in self.calls if action == name]


class RecordingFixtures:

    @classmethod
    def _setup_fixtures(cls):
        icp = cls.env['ir.config_parameter'].sudo()
        icp.set_param('tuition_management.bbb_server_url', 'https://bbb.example.com')
        icp.set_param('tuition_management.bbb_secret', 'secret')
        icp.set_param('tuition_management.bbb_recording_days', '30')

        cls.course = cls.env['course.master'].create({
            'name': 'Recorded Course', 'virtual_provider_default': 'bbb',
        })
        cls.other_course = cls.env['course.master'].create({
            'name': 'Old Course', 'virtual_provider_default': 'bbb',
        })
        cls.tutor = cls.env['tutor.profile'].create({'name': 'Rec Tutor', 'email': 'rec.tutor@example.com'})
        cls.lesson_tutor = cls.env['tutor.profile'].create({'name': 'Lesson Tutor', 'email': 'rec.lesson@example.com'})
        cls.tutor_user = new_test_user(cls.env, login='rec_tutor', groups='base.group_portal',
                                       partner_id=cls.tutor.partner_id.id)
        cls.lesson_tutor_user = new_test_user(cls.env, login='rec_lesson_tutor', groups='base.group_portal',
                                              partner_id=cls.lesson_tutor.partner_id.id)
        cls.staff = new_test_user(cls.env, login='rec_staff', groups='base.group_user')
        cls.viewer = new_test_user(
            cls.env, login='rec_viewer',
            groups='base.group_user,tuition_management.group_tuition_recording_view')
        cls.admin = new_test_user(cls.env, login='rec_admin', groups='base.group_user,base.group_system')
        cls.service = cls.env['virtual.classroom.service']

    @classmethod
    def _lesson(cls, name, course=None, days_ago=1, recorded=True, meeting_id='room-1', tutor=None):
        start = fields.Datetime.now() - timedelta(days=days_ago)
        vals = {
            'name': name,
            'course_id': (course or cls.course).id,
            'start_datetime': start,
            'stop_datetime': start + timedelta(hours=1),
        }
        if tutor:
            vals['tutor_id'] = tutor.id
        occ = cls.env['class.schedule.occurrence'].create(vals)
        if recorded:
            occ.write({'recording_started_at': start, 'bbb_record_meeting_id': meeting_id})
        return occ


@tagged('post_install', '-at_install')
class TestBBBRecording(RecordingFixtures, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_fixtures()

    def _resolve(self, occ, fake):
        with patch(BBB_GET, side_effect=fake):
            return self.service.resolve_recording(occ)

    # ── Room creation ────────────────────────────────────────────────────

    def test_bbb_start_turns_recording_on(self):
        occ = self._lesson('Live', days_ago=0, recorded=False)
        fake = FakeBBB()
        with patch(BBB_GET, side_effect=fake):
            self.service.start_meeting(occ, 'bbb')
        create = fake.actions('create')[0]
        self.assertEqual(create['record'], 'true')
        self.assertEqual(create['autoStartRecording'], 'true')
        self.assertEqual(create['allowStartStopRecording'], 'false')
        self.assertEqual(create['meta_tuition_occurrence_id'], str(occ.id))
        self.assertEqual(create['meta_tuition_course_id'], str(self.course.id))
        self.assertTrue(occ.recording_started_at)
        self.assertEqual(occ.bbb_record_meeting_id, create['meetingID'])

    def test_second_start_keeps_first_recording_time(self):
        occ = self._lesson('Live', days_ago=0, recorded=False)
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.service.start_meeting(occ, 'bbb')
        first = occ.recording_started_at
        occ.write({'recording_started_at': first - timedelta(minutes=10)})
        first = occ.recording_started_at
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.service.start_meeting(occ, 'bbb')
        self.assertEqual(occ.recording_started_at, first)

    def test_zoom_start_is_not_recorded(self):
        occ = self._lesson('Zoom lesson', days_ago=0, recorded=False)
        self.env['virtual.classroom.zoom.account'].create({
            'name': 'Z', 'sequence': 1, 'account_id': 'a', 'client_id': 'c',
            'client_secret': 's', 'host_email': 'z@example.com',
        })
        post = MagicMock(side_effect=lambda url, **kw: MagicMock(
            status_code=200, json=MagicMock(return_value={
                'access_token': 'tok', 'id': 1,
                'join_url': 'https://zoom.us/j/1', 'start_url': 'https://zoom.us/s/1'})))
        get = MagicMock(return_value=MagicMock(status_code=200, json=MagicMock(
            return_value={'total_records': 0})))
        with patch('odoo.addons.tuition_management.providers.zoom.requests.post', post), \
             patch('odoo.addons.tuition_management.providers.zoom.requests.get', get):
            self.service.start_meeting(occ, 'zoom')
        self.assertFalse(occ.recording_started_at)
        self.assertFalse(occ.bbb_record_meeting_id)

    # ── Narrow, on-demand lookups ────────────────────────────────────────

    def test_first_lookup_is_by_lesson_then_by_record_id(self):
        occ = self._lesson('L1')
        fake = FakeBBB([_recording_xml('rec-1', 'room-1', occ.id)])
        recording, message = self._resolve(occ, fake)
        self.assertFalse(message)
        self.assertEqual(recording.playback_url, PLAYBACK % 'rec-1')
        self.assertEqual(recording.duration_minutes, 45)
        lookups = fake.actions('getRecordings')
        self.assertEqual(len(lookups), 1)
        self.assertEqual(lookups[0]['meetingID'], 'room-1')
        self.assertEqual(lookups[0]['meta_tuition_occurrence_id'], str(occ.id))
        self.assertEqual(lookups[0]['state'], 'published')

        # Within the recheck window: no BBB call at all.
        fake2 = FakeBBB([_recording_xml('rec-1', 'room-1', occ.id)])
        again, _msg = self._resolve(occ, fake2)
        self.assertEqual(again, recording)
        self.assertEqual(fake2.calls, [])

        # Later: a single recordID check.
        recording.write({'checked_at': fields.Datetime.now() - timedelta(hours=1)})
        fake3 = FakeBBB([_recording_xml('rec-1', 'room-1', occ.id)])
        again, _msg = self._resolve(occ, fake3)
        self.assertEqual(again, recording)
        self.assertEqual([set(p) for p in fake3.actions('getRecordings')], [{'recordID'}])

    def test_other_lessons_recording_in_same_room_is_ignored(self):
        occ = self._lesson('L1')
        other = self._lesson('L0')
        fake = FakeBBB([_recording_xml('rec-other', 'room-1', other.id)], honour_meta=False)
        recording, message = self._resolve(occ, fake)
        self.assertFalse(recording)
        self.assertEqual(message, RECORDING_NOT_AVAILABLE)
        self.assertFalse(self.env['virtual.classroom.recording'].search([('record_id', '=', 'rec-other')]))

    def _ms(self, dt):
        return int(dt.replace(tzinfo=__import__('datetime').timezone.utc).timestamp() * 1000)

    def test_recording_without_metadata_is_matched_by_room_and_time(self):
        # BBB 3.x keeps no custom metadata on recordings.
        occ = self._lesson('L1')
        fake = FakeBBB([_recording_xml('rec-1', 'room-1', None,
                                       start_ms=self._ms(occ.recording_started_at + timedelta(seconds=1)))],
                       honour_meta=False)
        recording, message = self._resolve(occ, fake)
        self.assertFalse(message)
        self.assertEqual(recording.record_id, 'rec-1')
        self.assertEqual(recording.occurrence_id, occ)

    def test_reused_room_without_metadata_splits_by_start_time(self):
        # Lesson A's room closed; lesson B later reused its meetingID.
        occ_a = self._lesson('A', days_ago=3)
        occ_b = self._lesson('B', days_ago=1)
        recordings = [
            _recording_xml('rec-a', 'room-1', None, start_ms=self._ms(occ_a.recording_started_at)),
            _recording_xml('rec-b', 'room-1', None, start_ms=self._ms(occ_b.recording_started_at)),
        ]
        rec_a, _msg = self._resolve(occ_a, FakeBBB(recordings, honour_meta=False))
        rec_b, _msg = self._resolve(occ_b, FakeBBB(recordings, honour_meta=False))
        self.assertEqual(rec_a.record_id, 'rec-a')
        self.assertEqual(rec_b.record_id, 'rec-b')
        self.assertEqual(occ_a.recording_ids.mapped('record_id'), ['rec-a'])

    def test_recording_from_before_the_lesson_started_is_ignored(self):
        occ = self._lesson('L1')
        fake = FakeBBB([_recording_xml('rec-old', 'room-1', None,
                                       start_ms=self._ms(occ.recording_started_at - timedelta(hours=2)))],
                       honour_meta=False)
        recording, message = self._resolve(occ, fake)
        self.assertFalse(recording)
        self.assertEqual(message, RECORDING_NOT_AVAILABLE)

    def test_not_processed_yet_stores_nothing(self):
        occ = self._lesson('L1')
        recording, message = self._resolve(occ, FakeBBB())
        self.assertFalse(recording)
        self.assertEqual(message, RECORDING_NOT_AVAILABLE)
        self.assertFalse(occ.recording_ids)
        # The next click asks BBB again.
        fake = FakeBBB([_recording_xml('rec-1', 'room-1', occ.id)])
        recording, _msg = self._resolve(occ, fake)
        self.assertTrue(recording)

    # ── Recordings deleted on BBB ────────────────────────────────────────

    def test_deleted_on_bbb_is_marked_and_hidden(self):
        occ = self._lesson('L1')
        occ.recording_viewer_tutor_ids = self.tutor
        recording, _msg = self._resolve(occ, FakeBBB([_recording_xml('rec-1', 'room-1', occ.id)]))
        recording.write({'checked_at': fields.Datetime.now() - timedelta(hours=1)})
        self.assertIn(occ, self.service.tutor_recording_lessons(self.tutor))

        gone, message = self._resolve(occ, FakeBBB())  # BBB deleted it
        self.assertFalse(gone)
        self.assertEqual(message, RECORDING_NOT_AVAILABLE)
        self.assertEqual(recording.state, 'deleted')
        self.assertNotIn(occ, self.service.tutor_recording_lessons(self.tutor))

        fake = FakeBBB()
        _rec, message = self._resolve(occ, fake)
        self.assertEqual(message, RECORDING_NOT_AVAILABLE)
        self.assertEqual(fake.calls, [])

    def test_bbb_error_never_marks_deleted(self):
        occ = self._lesson('L1')
        recording, _msg = self._resolve(occ, FakeBBB([_recording_xml('rec-1', 'room-1', occ.id)]))
        recording.write({'checked_at': fields.Datetime.now() - timedelta(hours=1)})
        result, message = self._resolve(occ, FakeBBB(fail=True))
        self.assertFalse(result)
        self.assertEqual(message, RECORDING_NOT_AVAILABLE)
        self.assertEqual(recording.state, 'available')

    def test_bbb_not_configured_is_not_available(self):
        occ = self._lesson('L1')
        self.env['ir.config_parameter'].sudo().set_param('tuition_management.bbb_secret', '')
        fake = FakeBBB()
        recording, message = self._resolve(occ, fake)
        self.assertFalse(recording)
        self.assertEqual(message, RECORDING_NOT_AVAILABLE)
        self.assertEqual(fake.calls, [])

    # ── Availability window ──────────────────────────────────────────────

    def test_window_hides_old_lessons_without_calling_bbb(self):
        self.env['ir.config_parameter'].sudo().set_param('tuition_management.bbb_recording_days', '7')
        recent = self._lesson('Recent', days_ago=2)
        old = self._lesson('Old', course=self.other_course, days_ago=10)
        (recent | old).write({'recording_viewer_tutor_ids': [(6, 0, self.tutor.ids)]})

        lessons = self.service.tutor_recording_lessons(self.tutor)
        self.assertEqual(lessons, recent)
        self.assertNotIn(self.other_course, lessons.course_id)
        self.assertTrue(recent.recording_in_retention)
        self.assertFalse(old.recording_in_retention)
        Occ = self.env['class.schedule.occurrence']
        self.assertIn(recent, Occ.search([('recording_in_retention', '=', True)]))
        self.assertNotIn(old, Occ.search([('recording_in_retention', '=', True)]))

        fake = FakeBBB([_recording_xml('rec-old', 'room-1', old.id)])
        recording, message = self._resolve(old, fake)
        self.assertFalse(recording)
        self.assertEqual(message, RECORDING_NOT_AVAILABLE)
        self.assertEqual(fake.calls, [])

    def test_window_falls_back_to_30_days(self):
        icp = self.env['ir.config_parameter'].sudo()
        for value in ('0', '', '-5', 'abc'):
            icp.set_param('tuition_management.bbb_recording_days', value)
            self.assertEqual(self.service._recording_days(), 30)

    def test_lesson_never_recorded_is_not_listed(self):
        occ = self._lesson('Not recorded', recorded=False)
        occ.recording_viewer_tutor_ids = self.tutor
        self.assertNotIn(occ, self.service.tutor_recording_lessons(self.tutor))
        self.assertFalse(occ.recording_in_retention)

    # ── Access ───────────────────────────────────────────────────────────

    def test_staff_without_permission_cannot_see_or_assign(self):
        occ = self._lesson('L1')
        self._resolve(occ, FakeBBB([_recording_xml('rec-1', 'room-1', occ.id)]))
        Recording = self.env['virtual.classroom.recording']
        with self.assertRaises(AccessError):
            Recording.with_user(self.staff).search([])
        with self.assertRaises(AccessError):
            occ.with_user(self.staff).write({'recording_viewer_tutor_ids': [(6, 0, self.tutor.ids)]})
        with self.assertRaises(AccessError):
            occ.with_user(self.staff).sudo().write({'recording_viewer_tutor_ids': [(6, 0, self.tutor.ids)]})
        with self.assertRaises(AccessError):
            occ.with_user(self.staff).action_watch_recording()

    def test_permitted_user_and_admin_can_see_and_assign(self):
        occ = self._lesson('L1')
        self._resolve(occ, FakeBBB([_recording_xml('rec-1', 'room-1', occ.id)]))
        for user in (self.viewer, self.admin):
            self.assertTrue(self.env['virtual.classroom.recording'].with_user(user).search(
                [('occurrence_id', '=', occ.id)]))
            occ.with_user(user).write({'recording_viewer_tutor_ids': [(6, 0, self.tutor.ids)]})
            self.assertEqual(occ.recording_viewer_tutor_ids, self.tutor)
            with patch(BBB_GET, side_effect=FakeBBB()):
                action = occ.with_user(user).action_watch_recording()
            self.assertEqual(action['type'], 'ir.actions.act_url')
            self.assertEqual(action['url'], PLAYBACK % 'rec-1')

    # ── Settings › Virtual Meetings ──────────────────────────────────────

    def _bbb_room(self, course):
        occ = self._lesson('Room owner', course=course, recorded=False)
        return self.env['virtual.classroom.meeting'].create({
            'occurrence_id': occ.id, 'provider': 'bbb', 'state': 'ready', 'meeting_id': 'room-1',
        })

    def test_virtual_meeting_lists_course_recorded_lessons(self):
        self.env['ir.config_parameter'].sudo().set_param('tuition_management.bbb_recording_days', '7')
        room = self._bbb_room(self.course)
        recent = self._lesson('Recent')
        self._lesson('Too old', days_ago=10)
        self._lesson('Not recorded', recorded=False)
        self._lesson('Other course', course=self.other_course)

        meeting = room.with_user(self.viewer)
        self.assertEqual(meeting.recording_lesson_ids, recent)
        self.assertEqual(meeting.recording_lesson_count, 1)
        self.assertEqual(meeting.recording_days, 7)

        dialog = recent.with_user(self.viewer).action_edit_recording_viewers()
        self.assertEqual(dialog['target'], 'new')
        self.assertEqual(dialog['res_id'], recent.id)

    def test_virtual_meeting_recordings_need_permission(self):
        room = self._bbb_room(self.course)
        with self.assertRaises(AccessError):
            room.with_user(self.staff).recording_lesson_ids
        with self.assertRaises(AccessError):
            self._lesson('L1').with_user(self.staff).action_edit_recording_viewers()

    def test_virtual_meeting_form_is_simple(self):
        from lxml import etree

        def arch_for(user):
            views = self.env['virtual.classroom.meeting'].with_user(user).get_views([(False, 'form')])
            return etree.fromstring(views['views']['form']['arch'])

        staff = arch_for(self.staff)
        self.assertFalse(staff.xpath('//header'), 'No header buttons / status bar')
        self.assertFalse(staff.xpath('//page[@name="technical"]'))
        self.assertFalse(staff.xpath('//field[@name="recording_lesson_ids"]'))
        self.assertTrue(staff.xpath('//field[@name="join_url"]'))

        viewer = arch_for(self.viewer)
        self.assertTrue(viewer.xpath('//field[@name="recording_lesson_ids"]'))
        self.assertFalse(viewer.xpath('//page[@name="technical"]'))

        admin = arch_for(self.admin)
        self.assertTrue(admin.xpath('//page[@name="technical"]'))
        self.assertFalse(admin.xpath('//header'))

    def test_watch_action_reports_not_available(self):
        occ = self._lesson('L1')
        with patch(BBB_GET, side_effect=FakeBBB()):
            action = occ.with_user(self.viewer).action_watch_recording()
        self.assertEqual(action['tag'], 'display_notification')
        self.assertEqual(action['params']['message'], RECORDING_NOT_AVAILABLE)


@tagged('post_install', '-at_install')
class TestBBBRecordingPortal(RecordingFixtures, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_fixtures()
        cls.occ = cls._lesson('Shared lesson', tutor=cls.lesson_tutor)
        cls.occ.recording_viewer_tutor_ids = cls.tutor
        cls.unrecorded = cls._lesson('Unrecorded lesson', course=cls.other_course, recorded=False)
        cls.unrecorded.recording_viewer_tutor_ids = cls.tutor

    def _get(self, url, fake):
        with patch(BBB_GET, side_effect=fake):
            return self.url_open(url, allow_redirects=False)

    def test_assigned_tutor_sees_tab_page_and_watches(self):
        self.authenticate('rec_tutor', 'rec_tutor')
        fake = FakeBBB([_recording_xml('rec-1', 'room-1', self.occ.id)])
        page = self._get('/my/tutor/recordings', fake)
        self.assertEqual(page.status_code, 200)
        self.assertIn('Recorded Course', page.text)
        self.assertNotIn('Old Course', page.text)  # assigned but never recorded
        self.assertIn('href="/my/tutor/recordings"', page.text)  # sidebar tab
        self.assertIn('/my/tutor/recordings/%s/watch' % self.occ.id, page.text)
        self.assertEqual(fake.calls, [], 'Listing must not call BBB')

        watch = self._get('/my/tutor/recordings/%s/watch' % self.occ.id, fake)
        self.assertIn(watch.status_code, (302, 303))
        self.assertEqual(watch.headers['Location'], PLAYBACK % 'rec-1')

    def test_not_available_redirects_with_message(self):
        self.authenticate('rec_tutor', 'rec_tutor')
        watch = self._get('/my/tutor/recordings/%s/watch' % self.occ.id, FakeBBB())
        self.assertIn(watch.status_code, (302, 303))
        self.assertIn('/my/tutor/recordings?vc_error=Recording', watch.headers['Location'])

    def test_unassigned_lesson_tutor_has_no_access(self):
        self.authenticate('rec_lesson_tutor', 'rec_lesson_tutor')
        fake = FakeBBB([_recording_xml('rec-1', 'room-1', self.occ.id)])
        page = self._get('/my/tutor/recordings', fake)
        self.assertIn(page.status_code, (302, 303))
        self.assertIn('/my/tutor/courses', page.headers['Location'])

        courses = self._get('/my/tutor/courses', fake)
        self.assertNotIn('href="/my/tutor/recordings"', courses.text)

        watch = self._get('/my/tutor/recordings/%s/watch' % self.occ.id, fake)
        self.assertIn(watch.status_code, (302, 303))
        self.assertNotIn('playback', watch.headers['Location'])
        self.assertEqual(fake.calls, [])
