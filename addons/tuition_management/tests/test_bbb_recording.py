# -*- coding: utf-8 -*-
from datetime import timedelta
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs, urlparse
import time

import requests

from odoo import fields
from odoo.exceptions import AccessError, UserError
from odoo.tests.common import HttpCase, TransactionCase, new_test_user, tagged

from odoo.addons.tuition_management.services.virtual_classroom_service import (
    RECORDING_NOT_AVAILABLE,
)

BBB_GET = 'odoo.addons.tuition_management.providers.bbb.requests.get'
PLAYBACK = 'https://bbb.example.com/playback/presentation/2.3/%s'
# A real-format BBB record ID (signed links only accept these).
REAL_RID = '029229ce150cb3008730779fdfe206bac47ccb90-1798327026359'
LINK_SECRET = 'test-link-secret'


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
                if 'meetingID' in params and not any(
                        '<meetingID>%s</meetingID>' % mid in xml for mid in params['meetingID'].split(',')):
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
            cls.S(occ).write({'recording_started_at': start, 'bbb_meeting_id': meeting_id, 'provider': 'bbb'})
        return occ

    @classmethod
    def S(cls, occ):
        """The lesson's virtual class session (created on first use)."""
        return cls.env['virtual.classroom.service']._session(occ)


@tagged('post_install', '-at_install')
class TestBBBRecording(RecordingFixtures, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_fixtures()

    def _resolve(self, occ, fake):
        with patch(BBB_GET, side_effect=fake):
            return self.service.resolve_recording(self.S(occ))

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
        self.assertEqual(create['guestPolicy'], 'ALWAYS_ACCEPT')  # no lobby
        self.assertEqual(create['meta_tuition_occurrence_id'], str(occ.id))
        self.assertEqual(create['meta_tuition_course_id'], str(self.course.id))
        session = self.S(occ)
        self.assertTrue(session.recording_started_at)
        self.assertEqual(session.bbb_meeting_id, create['meetingID'])
        self.assertEqual(session.provider, 'bbb')

    def test_second_start_keeps_first_recording_time(self):
        occ = self._lesson('Live', days_ago=0, recorded=False)
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.service.start_meeting(occ, 'bbb')
        session = self.S(occ)
        session.write({'recording_started_at': session.recording_started_at - timedelta(minutes=10)})
        first = session.recording_started_at
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.service.start_meeting(occ, 'bbb')
        self.assertEqual(session.recording_started_at, first)
        self.assertEqual(self.env['virtual.classroom.session'].search_count([('occurrence_id', '=', occ.id)]), 1)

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
        session = self.env['virtual.classroom.session'].search([('occurrence_id', '=', occ.id)])
        self.assertFalse(session.recording_started_at)
        self.assertFalse(session.bbb_meeting_id)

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
                                       start_ms=self._ms(self.S(occ).recording_started_at + timedelta(seconds=1)))],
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
            _recording_xml('rec-a', 'room-1', None, start_ms=self._ms(self.S(occ_a).recording_started_at)),
            _recording_xml('rec-b', 'room-1', None, start_ms=self._ms(self.S(occ_b).recording_started_at)),
        ]
        rec_a, _msg = self._resolve(occ_a, FakeBBB(recordings, honour_meta=False))
        rec_b, _msg = self._resolve(occ_b, FakeBBB(recordings, honour_meta=False))
        self.assertEqual(rec_a.record_id, 'rec-a')
        self.assertEqual(rec_b.record_id, 'rec-b')
        self.assertEqual(self.S(occ_a).recording_ids.mapped('record_id'), ['rec-a'])

    def test_recording_from_before_the_lesson_started_is_ignored(self):
        occ = self._lesson('L1')
        fake = FakeBBB([_recording_xml('rec-old', 'room-1', None,
                                       start_ms=self._ms(self.S(occ).recording_started_at - timedelta(hours=2)))],
                       honour_meta=False)
        recording, message = self._resolve(occ, fake)
        self.assertFalse(recording)
        self.assertEqual(message, RECORDING_NOT_AVAILABLE)

    def test_not_processed_yet_stores_nothing(self):
        occ = self._lesson('L1')
        recording, message = self._resolve(occ, FakeBBB())
        self.assertFalse(recording)
        self.assertEqual(message, RECORDING_NOT_AVAILABLE)
        self.assertFalse(self.S(occ).recording_ids)
        # The next click asks BBB again.
        fake = FakeBBB([_recording_xml('rec-1', 'room-1', occ.id)])
        recording, _msg = self._resolve(occ, fake)
        self.assertTrue(recording)

    # ── Lesson restarted in a new room ───────────────────────────────────

    def test_start_keeps_every_room_the_lesson_ran_in(self):
        occ = self._lesson('Live', days_ago=0, recorded=False)
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.service.start_meeting(occ, 'bbb')
        session = self.S(occ)
        first_room = session.bbb_meeting_id
        self.assertEqual(session.bbb_room_ids, ',%s,' % first_room)
        self.assertTrue(session.last_started_at)
        # The course room was reset: the next Start gets a new room ID.
        session.write({'bbb_meeting_id': 'room-old', 'bbb_room_ids': ',room-old,'})
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.service.start_meeting(occ, 'bbb')
        self.assertEqual(session._bbb_room_list(), ['room-old', session.bbb_meeting_id])

    def _restarted_lesson(self):
        """L1 recorded rec-1 in room-1 (known), then was restarted in room-2
        after rec-1 ended, which made rec-2."""
        occ = self._lesson('L1')
        session = self.S(occ)
        started = session.recording_started_at
        rec1 = _recording_xml('rec-1', 'room-1', None, start_ms=self._ms(started))
        self._resolve(occ, FakeBBB([rec1], honour_meta=False))
        restart = started + timedelta(hours=1)
        session.write({'recordings_searched_at': started + timedelta(minutes=50)})  # before the restart
        session.write({'bbb_meeting_id': 'room-2', 'bbb_room_ids': ',room-1,room-2,',
                       'last_started_at': restart})
        rec2 = _recording_xml('rec-2', 'room-2', None, start_ms=self._ms(restart))
        return occ, [rec1, rec2]

    def test_restart_in_new_room_finds_the_new_recording(self):
        occ, recordings = self._restarted_lesson()
        fake = FakeBBB(recordings, honour_meta=False)
        recording, message = self._resolve(occ, fake)
        self.assertFalse(message)
        self.assertEqual(recording.record_id, 'rec-2')
        self.assertEqual([p['meetingID'] for p in fake.actions('getRecordings')], ['room-1,room-2'])
        self.assertEqual(sorted(self.S(occ).recording_ids.mapped('record_id')), ['rec-1', 'rec-2'])
        self.assertEqual(self.S(occ).class_minutes, 90)

    def test_restart_lookup_is_throttled_while_a_recording_is_available(self):
        occ, recordings = self._restarted_lesson()
        self._resolve(occ, FakeBBB([recordings[0]], honour_meta=False))  # rec-2 not processed yet
        fake = FakeBBB(recordings, honour_meta=False)
        recording, _msg = self._resolve(occ, fake)
        self.assertEqual(recording.record_id, 'rec-1')
        self.assertEqual(fake.calls, [], 'Looked up again within the recheck window')
        self.S(occ).write({'recordings_searched_at': fields.Datetime.now() - timedelta(hours=1)})
        recording, _msg = self._resolve(occ, fake)
        self.assertEqual(recording.record_id, 'rec-2')

    def test_restart_after_deleted_recording_looks_up_again(self):
        occ, recordings = self._restarted_lesson()
        self.S(occ).recording_ids.write({'state': 'deleted'})
        recording, message = self._resolve(occ, FakeBBB([recordings[1]], honour_meta=False))
        self.assertFalse(message)
        self.assertEqual(recording.record_id, 'rec-2')

    def test_other_lesson_started_later_in_old_room_keeps_its_recording(self):
        occ, _recordings = self._restarted_lesson()
        later = self._lesson('L2', days_ago=0, meeting_id='room-1')
        later_start = self.S(later).recording_started_at
        fake = FakeBBB([_recording_xml('rec-l2', 'room-1', None, start_ms=self._ms(later_start))],
                       honour_meta=False)
        self.S(occ).write({'recordings_searched_at': False})
        self.S(occ).recording_ids.write({'state': 'deleted'})
        recording, _msg = self._resolve(occ, fake)
        self.assertFalse(recording)
        recording, _msg = self._resolve(later, fake)
        self.assertEqual(recording.record_id, 'rec-l2')

    def test_course_start_uses_nearest_lesson_not_oldest(self):
        course = self.env['course.master'].create({'name': 'Nearest', 'virtual_provider_default': 'bbb'})
        now = fields.Datetime.now()

        def lesson(name, start):
            return self.env['class.schedule.occurrence'].create({
                'name': name, 'course_id': course.id,
                'start_datetime': start, 'stop_datetime': start + timedelta(hours=1)})

        lesson('Leftover', now - timedelta(days=60))
        past = lesson('Past', now - timedelta(days=4))
        future = lesson('Future', now + timedelta(days=3))
        self.assertEqual(course._nearest_scheduled_lesson(), future)
        future.start_datetime = now + timedelta(days=5)
        future.stop_datetime = future.start_datetime + timedelta(hours=1)
        self.assertEqual(course._nearest_scheduled_lesson(), past)
        running = lesson('Running', now - timedelta(minutes=50))
        lesson('Soon', now + timedelta(minutes=20))
        self.assertEqual(course._nearest_scheduled_lesson(), running)
        with patch(BBB_GET, side_effect=FakeBBB()):
            course.with_user(self.admin).action_start_virtual_class()
        self.assertTrue(self.S(running).recording_started_at)

    # ── Recordings deleted on BBB ────────────────────────────────────────

    def test_deleted_on_bbb_is_marked_and_hidden(self):
        occ = self._lesson('L1')
        self.S(occ).viewer_tutor_ids = self.tutor
        recording, _msg = self._resolve(occ, FakeBBB([_recording_xml('rec-1', 'room-1', occ.id)]))
        recording.write({'checked_at': fields.Datetime.now() - timedelta(hours=1)})
        self.assertIn(self.S(occ), self.service.tutor_recording_sessions(self.tutor))

        gone, message = self._resolve(occ, FakeBBB())  # BBB deleted it
        self.assertFalse(gone)
        self.assertEqual(message, RECORDING_NOT_AVAILABLE)
        self.assertEqual(recording.state, 'deleted')
        self.assertNotIn(self.S(occ), self.service.tutor_recording_sessions(self.tutor))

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
        (self.S(recent) | self.S(old)).write({'viewer_tutor_ids': [(6, 0, self.tutor.ids)]})

        sessions = self.service.tutor_recording_sessions(self.tutor)
        self.assertEqual(sessions, self.S(recent))
        self.assertNotIn(self.other_course, sessions.course_id)
        self.assertTrue(self.S(recent).recording_in_retention)
        self.assertFalse(self.S(old).recording_in_retention)
        Session = self.env['virtual.classroom.session']
        self.assertIn(self.S(recent), Session.search([('recording_in_retention', '=', True)]))
        self.assertNotIn(self.S(old), Session.search([('recording_in_retention', '=', True)]))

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
        self.S(occ).viewer_tutor_ids = self.tutor
        self.assertNotIn(self.S(occ), self.service.tutor_recording_sessions(self.tutor))
        self.assertFalse(self.S(occ).recording_in_retention)

    # ── Access ───────────────────────────────────────────────────────────

    def test_staff_without_permission_cannot_see_or_assign(self):
        occ = self._lesson('L1')
        self._resolve(occ, FakeBBB([_recording_xml('rec-1', 'room-1', occ.id)]))
        Recording = self.env['virtual.classroom.recording']
        with self.assertRaises(AccessError):
            Recording.with_user(self.staff).search([])
        with self.assertRaises(AccessError):
            self.S(occ).with_user(self.staff).write({'viewer_tutor_ids': [(6, 0, self.tutor.ids)]})
        # Staff see the class list, but not who may watch or the recordings.
        self.assertIn(self.S(occ), self.env['virtual.classroom.session'].with_user(self.staff).search([]))
        for field in ('viewer_tutor_ids', 'recording_ids', 'join_log_ids', 'class_minutes'):
            with self.assertRaises(AccessError):
                self.S(occ).with_user(self.staff).read([field])
        with self.assertRaises(AccessError):
            self.S(occ).with_user(self.staff).action_watch_recording()

    def test_recording_viewers_can_only_change_viewers(self):
        session = self.S(self._lesson('L1'))
        for field, value in (('recording_started_at', fields.Datetime.now()),
                             ('bbb_meeting_id', 'room-x'), ('bbb_room_ids', ',room-x,')):
            with self.assertRaises(AccessError):
                session.with_user(self.viewer).write({field: value})
        session.with_user(self.admin).write({'bbb_meeting_id': 'room-x'})
        self.assertEqual(session.bbb_meeting_id, 'room-x')

    def test_inactive_tutor_sees_no_recordings(self):
        occ = self._lesson('L1')
        self.S(occ).viewer_tutor_ids = self.tutor
        self.assertTrue(self.service.tutor_recording_sessions(self.tutor))
        self.tutor.status = 'inactive'
        self.assertFalse(self.service.tutor_recording_sessions(self.tutor))
        self.assertFalse(self.env['virtual.classroom.session'].search(
            self.service._tutor_recording_domain(self.tutor)))

    def test_permitted_user_and_admin_can_see_and_assign(self):
        occ = self._lesson('L1')
        self._resolve(occ, FakeBBB([_recording_xml('rec-1', 'room-1', occ.id)]))
        for user in (self.viewer, self.admin):
            self.assertTrue(self.env['virtual.classroom.recording'].with_user(user).search(
                [('occurrence_id', '=', occ.id)]))
            self.S(occ).with_user(user).write({'viewer_tutor_ids': [(6, 0, self.tutor.ids)]})
            self.assertEqual(self.S(occ).viewer_tutor_ids, self.tutor)
            with patch(BBB_GET, side_effect=FakeBBB()):
                action = self.S(occ).with_user(user).action_watch_recording()
            self.assertEqual(action['type'], 'ir.actions.act_url')
            self.assertEqual(action['url'], PLAYBACK % 'rec-1')

    # ── Private recordings: signed Watch links ──────────────────────────

    def test_signature_matches_nginx_secure_link(self):
        """Same value nginx computes for secure_link_md5
        "$secure_link_expires$rec_id SECRET" (base64url MD5, no padding)."""
        from odoo.addons.tuition_management.providers.bbb import nginx_secure_link_md5
        import base64
        import hashlib
        expected = base64.urlsafe_b64encode(hashlib.md5(
            ('1800000000%s %s' % (REAL_RID, LINK_SECRET)).encode()).digest()).decode().rstrip('=')
        self.assertEqual(nginx_secure_link_md5(1800000000, REAL_RID, LINK_SECRET), expected)
        self.assertNotIn('=', expected)
        self.assertEqual(len(expected), 22)

    def test_watch_hands_out_signed_link_and_logs_it(self):
        from odoo.addons.tuition_management.providers.bbb import nginx_secure_link_md5
        self.env['ir.config_parameter'].sudo().set_param(
            'tuition_management.bbb_recording_link_secret', LINK_SECRET)
        occ = self._lesson('L1')
        self._resolve(occ, FakeBBB([_recording_xml(REAL_RID, 'room-1', occ.id)]))
        before = int(time.time())
        with patch(BBB_GET, side_effect=FakeBBB()):
            action = self.S(occ).with_user(self.viewer).action_watch_recording()
        url = urlparse(action['url'])
        self.assertEqual((url.scheme, url.netloc, url.path),
                         ('https', 'bbb.example.com', '/odoo-recording/%s' % REAL_RID))
        query = {k: v[0] for k, v in parse_qs(url.query).items()}
        expires = int(query['expires'])
        self.assertTrue(before + 3 * 3600 <= expires <= int(time.time()) + 3 * 3600)
        self.assertEqual(query['md5'], nginx_secure_link_md5(expires, REAL_RID, LINK_SECRET))
        log = self.env['virtual.classroom.join.log'].search([('occurrence_id', '=', occ.id)])
        self.assertEqual(log.action, 'watch')
        self.assertEqual(log.role, 'staff')
        self.assertEqual(log.user_id, self.viewer)
        self.assertEqual(log.recording_id.record_id, REAL_RID)
        self.assertEqual(log.provider, 'bbb')

    def test_watch_without_secret_uses_plain_link(self):
        occ = self._lesson('L1')
        self._resolve(occ, FakeBBB([_recording_xml(REAL_RID, 'room-1', occ.id)]))
        with patch(BBB_GET, side_effect=FakeBBB()):
            action = self.S(occ).with_user(self.viewer).action_watch_recording()
        self.assertEqual(action['url'], PLAYBACK % REAL_RID)

    def test_signed_link_refuses_unexpected_record_id(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'tuition_management.bbb_recording_link_secret', LINK_SECRET)
        provider = self.service._provider('bbb')
        for bad in ('rec-1', '../etc/passwd', REAL_RID + '/x', REAL_RID.upper()):
            with self.assertRaises(UserError):
                provider.signed_playback_url(bad, PLAYBACK % bad)

    # ── Virtual Classroom › Virtual Meetings (one row per class) ─────────

    def test_every_started_class_is_listed(self):
        course = self.env['course.master'].create({'name': 'Listed', 'virtual_provider_default': 'bbb'})
        now = fields.Datetime.now()
        lessons = self.env['class.schedule.occurrence'].create([{
            'name': 'Lesson %s' % i, 'course_id': course.id,
            'start_datetime': now + timedelta(days=i), 'stop_datetime': now + timedelta(days=i, hours=1),
        } for i in (1, 2)])
        with patch(BBB_GET, side_effect=FakeBBB()):
            for lesson in lessons:
                self.service.start_meeting(lesson, 'bbb')
        # One shared BBB room for the course, but a class row per lesson.
        self.assertEqual(len(lessons.mapped('virtual_meeting_id')), 1)
        action = self.env.ref('tuition_management.action_virtual_classroom_classes')
        self.assertEqual(action.res_model, 'virtual.classroom.session')
        rows = self.env['virtual.classroom.session'].with_user(self.staff).search([('course_id', '=', course.id)])
        self.assertEqual(rows.occurrence_id, lessons)
        self.assertTrue(all(r.started_at and r.last_started_at for r in rows))
        self.assertEqual(rows[0].occurrence_id, lessons[1], 'Newest first')

    def test_class_list_search_filters(self):
        grade = self.env['grade.master'].create({'name': 'Filter Grade'})
        ann = self.env['student.profile'].create({'name': 'Ann Filter', 'grade_id': grade.id,
                                                   'email': 'ann.filter@example.com'})
        bob = self.env['student.profile'].create({'name': 'Bob Filter', 'grade_id': grade.id,
                                                   'email': 'bob.filter@example.com'})
        self.env['course.enrollment'].create({'course_id': self.course.id, 'student_id': ann.id})
        self.env['course.enrollment'].create({'course_id': self.other_course.id, 'student_id': bob.id,
                                              'status': 'cancelled'})
        mine = self.S(self._lesson('Mine', tutor=self.tutor))
        other = self.S(self._lesson('Other', course=self.other_course))
        Session = self.env['virtual.classroom.session'].with_user(self.staff)
        self.assertEqual(mine.student_ids, ann)
        found = Session.search([('student_ids', 'ilike', 'Ann Filter')])
        self.assertIn(mine, found)
        self.assertNotIn(other, found)
        self.assertNotIn(other, Session.search([('student_ids', 'ilike', 'Bob Filter')]),
                         'Cancelled enrollments are ignored')
        self.assertEqual(Session.search([('tutor_id', '=', self.tutor.id)]), mine)
        self.assertIn(other, Session.search([('course_id', 'ilike', 'Old Course')]))
        self.assertIn(mine, Session.search([('provider', '=', 'bbb')]))
        groups = Session.read_group([('id', 'in', (mine | other).ids)], ['tutor_id'], ['tutor_id'])
        self.assertEqual(len(groups), 2)

    def test_class_filter_bar_options(self):
        self._lesson('With tutor', tutor=self.tutor)
        self._lesson('Not started yet', course=self.other_course, recorded=False)
        options = self.env['virtual.classroom.session'].with_user(self.staff).get_class_filter_options()
        self.assertIn({'id': self.course.id, 'name': self.course.display_name}, options['courses'])
        self.assertIn({'id': self.tutor.id, 'name': self.tutor.display_name}, options['tutors'])
        self.assertNotIn(self.lesson_tutor.id, [t['id'] for t in options['tutors']])
        self.assertEqual({p['id'] for p in options['providers']}, {'bbb', 'zoom', 'google_meet'})
        arch = self.env.ref('tuition_management.view_virtual_classroom_session_list').arch
        self.assertIn('js_class="virtual_class_list"', arch)

    def test_portal_keeps_lesson_until_it_is_over(self):
        """A lesson stays on the portal home pages (with Join / Start) while
        it runs and up to 30 minutes after its scheduled end, so a student
        or tutor whose connection dropped can get back in."""
        now = fields.Datetime.now()
        Occ = self.env['class.schedule.occurrence']

        def lesson(name, start_min, length_min=60):
            start = now + timedelta(minutes=start_min)
            return Occ.create({'name': name, 'course_id': self.course.id, 'start_datetime': start,
                               'stop_datetime': start + timedelta(minutes=length_min)})

        future = lesson('Later today', 120)
        running = lesson('Running', -20)
        overrun = lesson('Just ended', -80)       # ended 20 min ago
        over = lesson('Long over', -100)          # ended 40 min ago
        found = Occ.search([('course_id', '=', self.course.id)]
                           + self.service.lesson_not_over_domain(), order='start_datetime asc')
        self.assertEqual(found & (future | running | overrun | over), overrun | running | future)
        self.assertEqual(found[:1], overrun, 'The lesson in progress comes first')

    def test_back_to_back_lessons_pick_the_current_one(self):
        now = fields.Datetime.now()
        Occ = self.env['class.schedule.occurrence']

        def lesson(name, start_min, length_min=60):
            start = now + timedelta(minutes=start_min)
            return Occ.create({'name': name, 'course_id': self.course.id, 'start_datetime': start,
                               'stop_datetime': start + timedelta(minutes=length_min)})

        def first(*lessons):
            return self.service.order_lessons_for_now(Occ.browse([l.id for l in lessons]))[:1]

        # A 5:00-6:00 and B 6:00-7:00, now 6:10: B (running), not A (just ended).
        a, b = lesson('A', -70), lesson('B', -10)
        self.assertEqual(first(a, b), b)
        # A ended 10 min ago, C starts in 10 min: C (starting soon).
        c = lesson('C', 10)
        self.assertEqual(first(a, c), c)
        # A ended 10 min ago, D starts in 2 hours: A (rejoin an overrunning class).
        d = lesson('D', 120)
        self.assertEqual(first(a, d), a)
        # Still in A (ends in 5 min), B starts in 5 min: A until it ends.
        a2, b2 = lesson('A2', -55), lesson('B2', 5)
        self.assertEqual(first(a2, b2), a2)
        # Overlapping: the later-started running class.
        e = lesson('E', -30)
        self.assertEqual(first(lesson('Early', -50), e), e)

    def test_tutor_previous_current_next_slots(self):
        now = fields.Datetime.now()
        Occ = self.env['class.schedule.occurrence']
        tutor = self.env['tutor.profile'].create({'name': 'Slot Tutor', 'email': 'slot.tutor@example.com'})

        def lesson(name, start_min, length_min=60, **extra):
            start = now + timedelta(minutes=start_min)
            return Occ.create(dict({'name': name, 'course_id': self.course.id, 'tutor_id': tutor.id,
                                    'start_datetime': start,
                                    'stop_datetime': start + timedelta(minutes=length_min)}, **extra))

        lesson('Two days ago', -48 * 60)
        lesson('Earlier today', -6 * 60)
        previous = lesson('Previous', -70)               # ended 10 min ago
        current = lesson('Current', -10)
        nxt = lesson('Next', 50)
        lesson('Later', 3 * 60)
        lesson('Cancelled next', 20, lesson_status='cancelled')
        lesson('Next week', 7 * 24 * 60)
        slots = self.service.tutor_lesson_slots(tutor)
        self.assertEqual((slots['previous'], slots['current'], slots['next']), (previous, current, nxt))

        # No time limit: last class 2 days ago, next one in a week.
        quiet = self.env['tutor.profile'].create({'name': 'Quiet Tutor', 'email': 'quiet.tutor@example.com'})

        def quiet_lesson(name, days):
            start = now + timedelta(days=days)
            return Occ.create({'name': name, 'course_id': self.course.id, 'tutor_id': quiet.id,
                               'start_datetime': start, 'stop_datetime': start + timedelta(hours=1)})

        old, far = quiet_lesson('Old', -2), quiet_lesson('Far', 7)
        slots = self.service.tutor_lesson_slots(quiet)
        self.assertEqual((slots['previous'], slots['current'], slots['next']), (old, Occ.browse(), far))

    def test_restart_keeps_first_start_and_moves_last_start(self):
        occ = self._lesson('Live', days_ago=0, recorded=False)
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.service.start_meeting(occ, 'bbb')
        session = self.S(occ)
        session.write({'started_at': session.started_at - timedelta(hours=1),
                       'last_started_at': session.last_started_at - timedelta(hours=1)})
        first, last = session.started_at, session.last_started_at
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.service.start_meeting(occ, 'bbb')
        self.assertEqual(session.started_at, first)
        self.assertGreater(session.last_started_at, last)

    def test_viewers_dialog(self):
        recent = self._lesson('Recent')
        dialog = self.S(recent).with_user(self.viewer).action_edit_viewers()
        self.assertEqual(dialog['target'], 'new')
        self.assertEqual(dialog['res_model'], 'virtual.classroom.session')
        self.assertEqual(dialog['res_id'], self.S(recent).id)
        with self.assertRaises(AccessError):
            self.S(recent).with_user(self.staff).action_edit_viewers()

    def test_class_pages_show_only_the_latest_start(self):
        """The room can be first opened days before the lesson: list and form
        show only the latest start, as "Started At"."""
        from lxml import etree
        Session = self.env['virtual.classroom.session']
        for xmlid, kind in (('view_virtual_classroom_session_form', 'form'),
                            ('view_virtual_classroom_session_list', 'list')):
            views = Session.get_views([(self.env.ref('tuition_management.%s' % xmlid).id, kind)])
            arch = etree.fromstring(views['views'][kind]['arch'])
            self.assertFalse(arch.xpath('//field[@name="started_at"]'), xmlid)
            self.assertEqual(arch.xpath('//field[@name="last_started_at"]/@string'), ['Started At'], xmlid)

    def test_class_page_is_simple(self):
        from lxml import etree

        def arch_for(user):
            views = self.env['virtual.classroom.session'].with_user(user).get_views(
                [(self.env.ref('tuition_management.view_virtual_classroom_session_form').id, 'form')])
            return etree.fromstring(views['views']['form']['arch'])

        staff = arch_for(self.staff)
        self.assertFalse(staff.xpath('//header'), 'No header buttons / status bar')
        self.assertFalse(staff.xpath('//page[@name="technical"]'))
        self.assertFalse(staff.xpath('//button[@name="action_watch_recording"]'))
        self.assertFalse(staff.xpath('//field[@name="join_log_ids"]'))
        self.assertTrue(staff.xpath('//field[@name="join_url"]'))

        viewer = arch_for(self.viewer)
        self.assertTrue(viewer.xpath('//button[@name="action_watch_recording"]'))
        self.assertTrue(viewer.xpath('//field[@name="join_log_ids"]'))
        self.assertFalse(viewer.xpath('//page[@name="technical"]'))

        admin = arch_for(self.admin)
        self.assertTrue(admin.xpath('//page[@name="technical"]'))
        self.assertFalse(admin.xpath('//header'))

    def test_watch_action_reports_not_available(self):
        occ = self._lesson('L1')
        with patch(BBB_GET, side_effect=FakeBBB()):
            action = self.S(occ).with_user(self.viewer).action_watch_recording()
        self.assertEqual(action['tag'], 'display_notification')
        self.assertEqual(action['params']['message'], RECORDING_NOT_AVAILABLE)


@tagged('post_install', '-at_install')
class TestClassJoinLog(RecordingFixtures, TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_fixtures()
        grade = cls.env['grade.master'].create({'name': 'Join Log Grade'})
        cls.student = cls.env['student.profile'].create({
            'name': 'Join Student', 'grade_id': grade.id, 'email': 'join.student@example.com'})
        cls.env['course.enrollment'].create({
            'course_id': cls.course.id, 'student_id': cls.student.id, 'status': 'active'})
        cls.course.tutor_id = cls.tutor
        cls.occ = cls._lesson('Today', days_ago=0, recorded=False, tutor=cls.tutor)

    def _logs(self):
        return self.env['virtual.classroom.join.log'].search([('occurrence_id', '=', self.occ.id)])

    def test_tutor_start_and_student_join_are_logged(self):
        fake = FakeBBB()
        with patch(BBB_GET, side_effect=fake):
            service = self.service.with_user(self.tutor_user)
            meeting = service.sudo().start_meeting(self.occ, 'bbb')
            tutor_url = self.service.with_user(self.tutor_user).get_tutor_start_url(
                meeting, self.tutor, occurrence=self.occ)
            student_url = self.service.get_student_join_url(self.occ, self.student)
        self.assertIn('userID=tutor-%s' % self.tutor.id, tutor_url)
        self.assertIn('userID=student-%s' % self.student.id, student_url)

        logs = self._logs()
        by_role = {log.role: log for log in logs}
        self.assertEqual(set(by_role), {'tutor', 'student'})
        self.assertEqual(by_role['tutor'].tutor_id, self.tutor)
        self.assertEqual(by_role['tutor'].user_id, self.tutor_user)
        self.assertEqual(by_role['tutor'].bbb_user_id, 'tutor-%s' % self.tutor.id)
        self.assertEqual(by_role['student'].student_id, self.student)
        self.assertEqual(by_role['student'].person_name, 'Join Student')
        self.assertTrue(all(log.joined_at and log.provider == 'bbb' for log in logs))
        self.assertTrue(all(log.meeting_id == meeting for log in logs))

    def test_student_first_goes_straight_in(self):
        """No waiting for the tutor: a student who joins first opens the
        class and goes straight in; the class is listed as started."""
        fake = FakeBBB()
        with patch(BBB_GET, side_effect=fake):
            url = self.service.get_student_join_url(self.occ, self.student)
        self.assertIn('/join?', url)
        self.assertIn('guest=false', url)
        self.assertEqual(len(fake.actions('create')), 1)
        session = self.S(self.occ)
        self.assertTrue(session.started_at and session.last_started_at)
        self.assertEqual(self._logs().role, 'student')

    def test_student_reopens_closed_bbb_room(self):
        """Odoo still has the course room as "ready" after BBB closed it: the
        student's Join reopens it (create) instead of sending them to a room
        that no longer exists."""
        with patch(BBB_GET, side_effect=FakeBBB()):
            meeting = self.service.start_meeting(self.occ, 'bbb')
        self.assertEqual(meeting.state, 'ready')
        fake = FakeBBB()  # getMeetingInfo: notFound — BBB closed the room
        with patch(BBB_GET, side_effect=fake):
            url = self.service.get_student_join_url(self.occ, self.student)
        self.assertEqual(len(fake.actions('create')), 1, 'Room reopened')
        self.assertIn('/join?', url)

    def test_finished_lesson_cannot_be_reopened(self):
        """A lesson marked completed whose time (+ grace) is over is not
        restarted (and recorded again) by an old Join / Start link."""
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.service.start_meeting(self.occ, 'bbb')
        now = fields.Datetime.now()
        self.occ.write({'lesson_status': 'completed',
                        'start_datetime': now - timedelta(hours=3),
                        'stop_datetime': now - timedelta(hours=2)})
        fake = FakeBBB()  # BBB closed the room
        with patch(BBB_GET, side_effect=fake):
            with self.assertRaises(UserError):
                self.service.get_student_join_url(self.occ, self.student)
            with self.assertRaises(UserError):
                self.service.start_meeting(self.occ, 'bbb')
        self.assertFalse(fake.actions('create'))

    def test_class_marked_completed_midway_can_be_reopened(self):
        """Attendance saved early marks the lesson completed; if the room
        then drops out while the class is still in its time, the tutor and
        the student can reopen it."""
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.service.start_meeting(self.occ, 'bbb')
        self.occ.lesson_status = 'completed'
        fake = FakeBBB()  # BBB closed the room midway
        with patch(BBB_GET, side_effect=fake):
            url = self.service.get_student_join_url(self.occ, self.student)
            self.service.start_meeting(self.occ, 'bbb')
        self.assertIn('/join?', url)
        self.assertTrue(fake.actions('create'), 'Room reopened')

    def test_student_joins_open_bbb_room_without_recreating_it(self):
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.service.start_meeting(self.occ, 'bbb')
        open_room = MagicMock(status_code=200, text=(
            '<response><returncode>SUCCESS</returncode><hasBeenForciblyEnded>false</hasBeenForciblyEnded>'
            '<participantCount>1</participantCount><duration>120</duration></response>'))
        calls = []

        def bbb(url, **kw):
            calls.append(url.split('/api/')[1].split('?')[0])
            return open_room
        with patch(BBB_GET, side_effect=bbb):
            url = self.service.get_student_join_url(self.occ, self.student)
        self.assertEqual(calls, ['getMeetingInfo'])
        self.assertIn('/join?', url)

    def test_staff_start_is_logged_as_staff(self):
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.occ.with_user(self.admin).action_start_virtual_class()
        log = self._logs()
        self.assertEqual(log.role, 'staff')
        self.assertEqual(log.user_id, self.admin)
        self.assertEqual(log.bbb_user_id, 'staff-%s' % self.admin.id)

    def test_logging_failure_never_blocks_joining(self):
        with patch(BBB_GET, side_effect=FakeBBB()), \
             patch.object(type(self.env['virtual.classroom.join.log']), 'create', side_effect=ValueError('boom')):
            meeting = self.service.start_meeting(self.occ, 'bbb')
            url = self.service.get_tutor_start_url(meeting, self.tutor, occurrence=self.occ)
        self.assertTrue(url)
        self.assertFalse(self._logs())

    def test_join_log_on_class_page_needs_permission(self):
        with patch(BBB_GET, side_effect=FakeBBB()):
            meeting = self.service.start_meeting(self.occ, 'bbb')
            self.service.get_tutor_start_url(meeting, self.tutor, occurrence=self.occ)
        session = self.S(self.occ)
        self.assertEqual(session.with_user(self.viewer).join_log_ids, self._logs())
        with self.assertRaises(AccessError):
            session.with_user(self.staff).read(['join_log_ids'])
        with self.assertRaises(AccessError):
            self.env['virtual.classroom.join.log'].with_user(self.staff).search([])

    def test_class_length_comes_from_recording(self):
        session = self.S(self.occ)
        session.write({'recording_started_at': fields.Datetime.now(), 'bbb_meeting_id': 'room-1'})
        with patch(BBB_GET, side_effect=FakeBBB([_recording_xml('rec-1', 'room-1', self.occ.id)])):
            self.service.resolve_recording(session)
        session = session.with_user(self.viewer)
        self.assertEqual(session.class_minutes, 45)
        self.assertTrue(session.class_start < session.class_end)

    def test_lesson_model_has_no_virtual_class_fields(self):
        # Virtual-class data lives on virtual.classroom.session, not the lesson.
        lesson_fields = self.env['class.schedule.occurrence']._fields
        for name in ('recording_started_at', 'bbb_record_meeting_id', 'recording_ids',
                     'recording_viewer_tutor_ids', 'recording_in_retention'):
            self.assertNotIn(name, lesson_fields)

    def test_join_log_belongs_to_session(self):
        with patch(BBB_GET, side_effect=FakeBBB()):
            self.service.launch_tutor_url(self.occ, 'bbb', tutor=self.tutor)
        log = self._logs()
        self.assertEqual(log.session_id, self.S(self.occ))
        self.assertEqual(log.occurrence_id, self.occ)
        self.assertEqual(self.S(self.occ).join_log_ids, log)


@tagged('post_install', '-at_install')
class TestBBBRecordingPortal(RecordingFixtures, HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_fixtures()
        cls.occ = cls._lesson('Shared lesson', tutor=cls.lesson_tutor)
        cls.S(cls.occ).viewer_tutor_ids = cls.tutor
        cls.unrecorded = cls._lesson('Unrecorded lesson', course=cls.other_course, recorded=False)
        cls.S(cls.unrecorded).viewer_tutor_ids = cls.tutor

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
        self.assertIn('/my/tutor/recordings/%s/watch' % self.S(self.occ).id, page.text)
        self.assertEqual(fake.calls, [], 'Listing must not call BBB')

        watch = self._get('/my/tutor/recordings/%s/watch' % self.S(self.occ).id, fake)
        self.assertIn(watch.status_code, (302, 303))
        self.assertEqual(watch.headers['Location'], PLAYBACK % 'rec-1')

    def test_portal_watch_signed_link_logged_as_tutor(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'tuition_management.bbb_recording_link_secret', LINK_SECRET)
        self.authenticate('rec_tutor', 'rec_tutor')
        fake = FakeBBB([_recording_xml(REAL_RID, 'room-1', self.occ.id)])
        watch = self._get('/my/tutor/recordings/%s/watch' % self.S(self.occ).id, fake)
        self.assertIn(watch.status_code, (302, 303))
        self.assertTrue(watch.headers['Location'].startswith(
            'https://bbb.example.com/odoo-recording/%s?md5=' % REAL_RID))
        log = self.env['virtual.classroom.join.log'].search([('occurrence_id', '=', self.occ.id)])
        self.assertEqual((log.action, log.role, log.tutor_id), ('watch', 'tutor', self.tutor))

    def test_not_available_redirects_with_message(self):
        self.authenticate('rec_tutor', 'rec_tutor')
        watch = self._get('/my/tutor/recordings/%s/watch' % self.S(self.occ).id, FakeBBB())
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

        watch = self._get('/my/tutor/recordings/%s/watch' % self.S(self.occ).id, fake)
        self.assertIn(watch.status_code, (302, 303))
        self.assertNotIn('playback', watch.headers['Location'])
        self.assertEqual(fake.calls, [])


@tagged('post_install', '-at_install')
class TestPortalLessonInProgress(RecordingFixtures, HttpCase):
    """The portal keeps a lesson that has started (and not yet ended) on the
    home pages, with its Join / Start button."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls._setup_fixtures()
        grade = cls.env['grade.master'].create({'name': 'In Progress Grade'})
        cls.student = cls.env['student.profile'].create({
            'name': 'Late Student', 'grade_id': grade.id, 'email': 'late.student@example.com'})
        cls.student_user = new_test_user(cls.env, login='late_student', groups='base.group_portal',
                                         partner_id=cls.student.partner_id.id)
        cls.env['course.enrollment'].create({'course_id': cls.course.id, 'student_id': cls.student.id})
        cls.course.tutor_id = cls.tutor
        start = fields.Datetime.now() - timedelta(minutes=20)
        cls.running = cls.env['class.schedule.occurrence'].create({
            'name': 'Running lesson', 'course_id': cls.course.id, 'tutor_id': cls.tutor.id,
            'start_datetime': start, 'stop_datetime': start + timedelta(hours=1)})

    def test_student_home_shows_running_lesson_with_join(self):
        self.authenticate('late_student', 'late_student')
        page = self.url_open('/my')
        self.assertEqual(page.status_code, 200)
        self.assertIn('tm-slot tm-slot-current', page.text, 'Running class is highlighted')
        self.assertIn('/my/student/lesson/%s/join-class' % self.running.id, page.text)

    def test_student_back_to_back_classes_of_different_subjects(self):
        # Maths ended 5 min ago, English running now, Science next week.
        now = fields.Datetime.now()
        Occ = self.env['class.schedule.occurrence']
        english = self.env['course.master'].create({'name': 'English B2B', 'virtual_provider_default': 'bbb'})
        science = self.env['course.master'].create({'name': 'Science B2B', 'virtual_provider_default': 'zoom'})
        for course in (english, science):
            self.env['course.enrollment'].create({'course_id': course.id, 'student_id': self.student.id})

        def lesson(course, start_min, name):
            start = now + timedelta(minutes=start_min)
            return Occ.create({'name': name, 'course_id': course.id, 'start_datetime': start,
                               'stop_datetime': start + timedelta(minutes=60)})

        self.running.unlink()
        maths = lesson(self.course, -65, 'Maths')
        eng = lesson(english, -5, 'English')
        sci = lesson(science, 7 * 24 * 60, 'Science')
        slots = self.env['virtual.classroom.service'].student_lesson_slots(
            (self.course | english | science).ids)
        self.assertEqual((slots['previous'], slots['current'], slots['next']), (maths, eng, sci))

        self.authenticate('late_student', 'late_student')
        page = self.url_open('/my').text
        for occ in (maths, eng, sci):  # Maths can still be rejoined (ended 5 min ago)
            self.assertIn('/my/student/lesson/%s/join-class' % occ.id, page)
        # Science (next week) has a Join button both in the card's Next slot
        # and in its Upcoming Sessions row, locked until 15 minutes before it starts.
        self.assertGreaterEqual(page.count('/my/student/lesson/%s/join-class' % sci.id), 2)
        self.assertNotIn(' href="/my/student/lesson/%s/join-class"' % sci.id, page)
        self.assertGreaterEqual(page.count('data-join-href="/my/student/lesson/%s/join-class"' % sci.id), 2)
        self.assertIn(' href="/my/student/lesson/%s/join-class"' % eng.id, page)
        self.assertNotIn('Waiting Room', page)
        self.assertIn('Join Class', page)

    def test_student_join_opens_15_minutes_before_class(self):
        now = fields.Datetime.now()
        Occ = self.env['class.schedule.occurrence']
        service = self.env['virtual.classroom.service']

        def lesson(start_min, name):
            start = now + timedelta(minutes=start_min)
            return Occ.create({'name': name, 'course_id': self.course.id, 'start_datetime': start,
                               'stop_datetime': start + timedelta(minutes=60)})

        later = lesson(40, 'In forty minutes')
        soon = lesson(10, 'In ten minutes')
        locked = service.student_join_locked(later | soon | self.running)
        self.assertEqual(list(locked), [later.id], 'Only the class more than 15 minutes away is locked')
        with self.assertRaisesRegex(UserError, '15 minutes before it starts'):
            service.get_student_join_url(later, self.student)
        # Both are highlighted as starting within the hour.
        self.assertEqual(service.lessons_starting_soon(later | soon | self.running), {later.id: 40, soon.id: 10})

        self.running.unlink()
        self.authenticate('late_student', 'late_student')
        page = self.url_open('/my').text
        self.assertIn(' href="/my/student/lesson/%s/join-class"' % soon.id, page)
        self.assertIn('data-join-href="/my/student/lesson/%s/join-class"' % later.id, page)
        self.assertIn('tm-row-soon', page)
        self.assertIn('Starts in 40 min', page)
        self.assertIn('Starts in 10 min', page)
        # The page reloads itself when the 10-minute class starts.
        refresh_in = service.dashboard_refresh_in(later | soon)
        self.assertTrue(10 * 60 - 60 < refresh_in <= 10 * 60 + 1, refresh_in)
        self.assertIn('id="tm-dashboard-refresh"', page)
        self.assertEqual(service.dashboard_refresh_in(Occ), 0, 'Nothing ahead: no reload')

    def test_course_page_join_points_at_running_class(self):
        # During a running class the course page's Join button must open that
        # class, not next week's lesson (which students may not join yet).
        now = fields.Datetime.now()
        start = now + timedelta(days=7)
        next_week = self.env['class.schedule.occurrence'].create({
            'name': 'Next week', 'course_id': self.course.id,
            'start_datetime': start, 'stop_datetime': start + timedelta(hours=1)})
        enrollment = self.env['course.enrollment'].search([
            ('course_id', '=', self.course.id), ('student_id', '=', self.student.id)])
        self.authenticate('late_student', 'late_student')

        page = self.url_open('/my/courses/%s' % enrollment.id).text
        self.assertIn(' href="/my/student/lesson/%s/join-class"' % self.running.id, page)
        self.assertNotIn('/my/student/lesson/%s/join-class' % next_week.id, page)

        # Attendance saved (completed): still the running class.
        self.running.lesson_status = 'completed'
        page = self.url_open('/my/courses/%s' % enrollment.id).text
        self.assertIn(' href="/my/student/lesson/%s/join-class"' % self.running.id, page)

        # After the class: next week's lesson, locked until 15 minutes before.
        self.running.write({'start_datetime': now - timedelta(hours=3),
                            'stop_datetime': now - timedelta(hours=2)})
        page = self.url_open('/my/courses/%s' % enrollment.id).text
        self.assertIn('data-join-href="/my/student/lesson/%s/join-class"' % next_week.id, page)
        self.assertNotIn(' href="/my/student/lesson/%s/join-class"' % next_week.id, page)

    def test_tutor_pages_show_running_lesson_with_start(self):
        self.authenticate('rec_tutor', 'rec_tutor')
        course_page = self.url_open('/my/tutor/courses/%s' % self.course.id)
        self.assertEqual(course_page.status_code, 200)
        self.assertIn('/my/tutor/lesson/%s/start-class' % self.running.id, course_page.text)
        home = self.url_open('/my')
        self.assertEqual(home.status_code, 200)
        self.assertIn('/my/tutor/lesson/%s/start-class' % self.running.id, home.text)
        self.assertIn('tm-slot tm-slot-current', home.text, 'Running class is highlighted')
        self.assertIn('No upcoming class scheduled.', home.text)

    def test_tutor_card_rejoins_class_marked_completed_midway(self):
        """Attendance saved during the class marks it completed: the card
        still offers Start / Rejoin while it runs, Completed once it's over."""
        self.authenticate('rec_tutor', 'rec_tutor')
        self.running.lesson_status = 'completed'
        home = self.url_open('/my')
        self.assertIn('/my/tutor/lesson/%s/start-class' % self.running.id, home.text)
        now = fields.Datetime.now()
        self.running.write({'start_datetime': now - timedelta(hours=3),
                            'stop_datetime': now - timedelta(hours=2)})
        home = self.url_open('/my')
        self.assertNotIn('/my/tutor/lesson/%s/start-class' % self.running.id, home.text)
        self.assertIn('Completed', home.text)

    def test_tutor_previous_slot_rejoin_only_while_it_may_run_over(self):
        self.authenticate('rec_tutor', 'rec_tutor')
        Occ = self.env['class.schedule.occurrence']
        now = fields.Datetime.now()
        self.running.write({'start_datetime': now + timedelta(days=1),
                            'stop_datetime': now + timedelta(days=1, hours=1)})
        just_ended = Occ.create({'name': 'Just ended', 'course_id': self.course.id, 'tutor_id': self.tutor.id,
                                 'start_datetime': now - timedelta(minutes=70),
                                 'stop_datetime': now - timedelta(minutes=10)})
        home = self.url_open('/my')
        self.assertIn('/my/tutor/lesson/%s/start-class' % just_ended.id, home.text)
        just_ended.write({'start_datetime': now - timedelta(days=3),
                          'stop_datetime': now - timedelta(days=3, hours=-1)})
        home = self.url_open('/my')
        self.assertNotIn('/my/tutor/lesson/%s/start-class' % just_ended.id, home.text)
        self.assertIn('Ended', home.text)
