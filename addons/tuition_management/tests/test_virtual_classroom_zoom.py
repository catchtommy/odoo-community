# -*- coding: utf-8 -*-
import itertools
from datetime import timedelta
from unittest.mock import patch, MagicMock

from odoo import fields
from odoo.exceptions import UserError
from odoo.tests.common import TransactionCase, tagged


def _response(status_code=200, json_data=None, text=''):
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.json.return_value = json_data or {}
    return resp


def _host_from_url(url):
    return url.split('/users/')[1].split('/meetings')[0]


def _token_post_side_effect(meeting_ids):
    """POST dispatch: token endpoint always succeeds; meeting-creation
    endpoint returns an incrementing meeting id from `meeting_ids`."""
    def _side_effect(url, **kwargs):
        if url == 'https://zoom.us/oauth/token':
            return _response(200, {'access_token': 'tok'})
        meeting_id = next(meeting_ids)
        return _response(200, {
            'id': meeting_id,
            'join_url': 'https://zoom.us/j/%s' % meeting_id,
            'start_url': 'https://zoom.us/s/%s' % meeting_id,
        })
    return _side_effect


def _availability_get_side_effect(states):
    """GET dispatch for the 'list live meetings' call, keyed by host_email
    embedded in the URL. `states` maps host_email -> 'free' | 'busy' | 'error'.
    Any host not in the map defaults to 'free'."""
    def _side_effect(url, **kwargs):
        state = states.get(_host_from_url(url), 'free')
        if state == 'error':
            return _response(500, text='boom')
        if state == 'busy':
            return _response(200, {'total_records': 1})
        return _response(200, {'total_records': 0})
    return _side_effect


def _master_get_side_effect(users, states):
    """GET dispatch for auto-discovery mode: /v2/users returns `users`
    (list of (email, type)); per-user live-meeting checks use `states`."""
    availability = _availability_get_side_effect(states)

    def _side_effect(url, **kwargs):
        if url == 'https://api.zoom.us/v2/users':
            return _response(200, {'users': [
                {'email': email, 'type': user_type} for email, user_type in users
            ]})
        return availability(url, **kwargs)
    return _side_effect


@tagged('post_install', '-at_install')
class TestVirtualClassroomZoom(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.course = cls.env['course.master'].create({
            'name': 'Algebra 101',
            'virtual_provider_default': 'zoom',
        })
        cls.service = cls.env['virtual.classroom.service']
        now = fields.Datetime.now()

        def make_occurrence(name):
            return cls.env['class.schedule.occurrence'].create({
                'name': name,
                'course_id': cls.course.id,
                'start_datetime': now,
                'stop_datetime': now + timedelta(hours=1),
            })

        cls.make_occurrence = staticmethod(make_occurrence)

    def _make_account(self, name, sequence, host_email):
        return self.env['virtual.classroom.zoom.account'].create({
            'name': name,
            'sequence': sequence,
            'account_id': '%s-account' % name,
            'client_id': '%s-client' % name,
            'client_secret': '%s-secret' % name,
            'host_email': host_email,
        })

    def test_zoom_creates_new_meeting_per_occurrence(self):
        # Two hosts: the first one is claimed by Lesson A until it opens in Zoom.
        self._make_account('Account1', 10, 'acc1@example.com')
        self._make_account('Account2', 20, 'acc2@example.com')
        occ_a = self.make_occurrence('Lesson A')
        occ_b = self.make_occurrence('Lesson B')

        with patch('odoo.addons.tuition_management.providers.zoom.requests.post') as post, \
             patch('odoo.addons.tuition_management.providers.zoom.requests.get') as get:
            post.side_effect = _token_post_side_effect(itertools.count(1))
            get.side_effect = _availability_get_side_effect({})

            meeting_a = self.service.start_meeting(occ_a, 'zoom')
            meeting_b = self.service.start_meeting(occ_b, 'zoom')

        self.assertNotEqual(meeting_a.id, meeting_b.id)
        self.assertEqual(meeting_a.occurrence_id, occ_a)
        self.assertEqual(meeting_b.occurrence_id, occ_b)
        self.assertEqual(meeting_a.course_id, meeting_b.course_id)
        self.assertNotEqual(meeting_a.join_url, meeting_b.join_url)
        # Zoom keeps its waiting room: the tutor admits students.
        created = [c.kwargs['json'] for c in post.call_args_list
                   if '/meetings' in c.args[0] and 'json' in c.kwargs]
        self.assertTrue(created)
        for payload in created:
            self.assertTrue(payload['settings']['waiting_room'])
            self.assertFalse(payload['settings']['join_before_host'])

    def test_zoom_availability_scan_skips_busy_accounts(self):
        occ = self.make_occurrence('Lesson')
        acc1 = self._make_account('Account1', 10, 'acc1@example.com')
        acc2 = self._make_account('Account2', 20, 'acc2@example.com')

        with patch('odoo.addons.tuition_management.providers.zoom.requests.post') as post, \
             patch('odoo.addons.tuition_management.providers.zoom.requests.get') as get:
            post.side_effect = _token_post_side_effect(itertools.count(1))
            get.side_effect = _availability_get_side_effect({'acc1@example.com': 'busy'})

            meeting = self.service.start_meeting(occ, 'zoom')

        self.assertEqual(meeting.zoom_account_id, acc2)

    def test_zoom_all_accounts_busy_raises_usererror(self):
        occ = self.make_occurrence('Lesson')
        self._make_account('Account1', 10, 'acc1@example.com')

        with patch('odoo.addons.tuition_management.providers.zoom.requests.post') as post, \
             patch('odoo.addons.tuition_management.providers.zoom.requests.get') as get:
            post.side_effect = _token_post_side_effect(itertools.count(1))
            get.side_effect = _availability_get_side_effect({'acc1@example.com': 'busy'})

            with self.assertRaises(UserError):
                self.service.start_meeting(occ, 'zoom')

    def test_zoom_retry_after_failure_reuses_meeting_row(self):
        # A failed attempt leaves a 'failed' meeting row unlinked from
        # occurrence.virtual_meeting_id (that link is only set on success).
        # Retrying must reuse/update that row instead of blindly creating a
        # new one, which would collide with the (occurrence_id, provider)
        # unique constraint against the leftover failed row.
        occ = self.make_occurrence('Lesson')
        self._make_account('Account1', 10, 'acc1@example.com')

        with patch('odoo.addons.tuition_management.providers.zoom.requests.post') as post, \
             patch('odoo.addons.tuition_management.providers.zoom.requests.get') as get:
            post.side_effect = _token_post_side_effect(itertools.count(1))
            get.side_effect = _availability_get_side_effect({'acc1@example.com': 'busy'})
            with self.assertRaises(UserError):
                self.service.start_meeting(occ, 'zoom')

        with patch('odoo.addons.tuition_management.providers.zoom.requests.post') as post, \
             patch('odoo.addons.tuition_management.providers.zoom.requests.get') as get:
            post.side_effect = _token_post_side_effect(itertools.count(1))
            get.side_effect = _availability_get_side_effect({})
            meeting = self.service.start_meeting(occ, 'zoom')

        self.assertEqual(meeting.state, 'ready')
        count = self.env['virtual.classroom.meeting'].search_count([
            ('occurrence_id', '=', occ.id), ('provider', '=', 'zoom'),
        ])
        self.assertEqual(count, 1)

    def test_zoom_account_check_error_is_skipped(self):
        occ = self.make_occurrence('Lesson')
        acc1 = self._make_account('Account1', 10, 'acc1@example.com')
        acc2 = self._make_account('Account2', 20, 'acc2@example.com')

        with patch('odoo.addons.tuition_management.providers.zoom.requests.post') as post, \
             patch('odoo.addons.tuition_management.providers.zoom.requests.get') as get:
            post.side_effect = _token_post_side_effect(itertools.count(1))
            get.side_effect = _availability_get_side_effect({'acc1@example.com': 'error'})

            meeting = self.service.start_meeting(occ, 'zoom')

        self.assertEqual(meeting.zoom_account_id, acc2)
        self.assertTrue(acc1.last_check_error)

    def test_bbb_reuse_unaffected(self):
        occ_a = self.make_occurrence('Lesson A')
        occ_b = self.make_occurrence('Lesson B')
        self.env['ir.config_parameter'].sudo().set_param(
            'tuition_management.bbb_server_url', 'https://bbb.example.com/bigbluebutton/')
        self.env['ir.config_parameter'].sudo().set_param('tuition_management.bbb_secret', 'secret')

        bbb_ok = _response(200, text='<response><returncode>SUCCESS</returncode></response>')
        with patch('odoo.addons.tuition_management.providers.bbb.requests.get', return_value=bbb_ok):
            meeting_a = self.service.start_meeting(occ_a, 'bbb')
            meeting_b = self.service.start_meeting(occ_b, 'bbb')

        self.assertEqual(meeting_a, meeting_b)
        count = self.env['virtual.classroom.meeting'].search_count([
            ('course_id', '=', self.course.id), ('provider', '=', 'bbb'),
        ])
        self.assertEqual(count, 1)

    def _bbb_side_effect(self, calls, info=None, end_ok=True):
        """Fake BBB API. `info` is (duration, participants, forcibly_ended)
        or (duration, participants, forcibly_ended, occurrence_id metadata)
        for getMeetingInfo, or None for notFound."""
        def _side_effect(url, **kwargs):
            action = url.split('/bigbluebutton/api/')[1].split('?')[0]
            calls.append((action, url))
            if action == 'getMeetingInfo':
                if info is None:
                    return _response(200, text=(
                        '<response><returncode>FAILED</returncode>'
                        '<messageKey>notFound</messageKey></response>'))
                metadata = ''
                if len(info) > 3:
                    metadata = '<metadata><tuition_occurrence_id>%s</tuition_occurrence_id></metadata>' % info[3]
                return _response(200, text=(
                    '<response><returncode>SUCCESS</returncode><duration>%s</duration>'
                    '<participantCount>%s</participantCount>'
                    '<hasBeenForciblyEnded>%s</hasBeenForciblyEnded>%s</response>' % (info[:3] + (metadata,))))
            if action == 'end' and not end_ok:
                return _response(200, text='<response><returncode>FAILED</returncode></response>')
            return _response(200, text='<response><returncode>SUCCESS</returncode></response>')
        return _side_effect

    def _setup_bbb(self):
        self.env['ir.config_parameter'].sudo().set_param(
            'tuition_management.bbb_server_url', 'https://bbb.example.com')
        self.env['ir.config_parameter'].sudo().set_param('tuition_management.bbb_secret', 'secret')

    def _existing_bbb_meeting(self, occ):
        room_id = 'tuition-occ-%s' % occ.id
        return self.env['virtual.classroom.meeting'].create({
            'occurrence_id': occ.id,
            'provider': 'bbb',
            'state': 'ready',
            'meeting_id': room_id,
            'provider_payload': {
                'meetingID': room_id,
                'moderatorPW': 'mod-%s' % occ.id,
                'attendeePW': 'att-%s' % occ.id,
            },
        })

    def _bbb_calls(self, func, **kwargs):
        calls = []
        with patch('odoo.addons.tuition_management.providers.bbb.requests.get',
                   side_effect=self._bbb_side_effect(calls, **kwargs)):
            result = func()
        return result, calls

    def _start_bbb(self, occ, **kwargs):
        meeting, calls = self._bbb_calls(lambda: self.service.start_meeting(occ, 'bbb'), **kwargs)
        return meeting, [action for action, _url in calls], calls[-1][1]

    def test_bbb_server_url_with_api_path_is_not_doubled(self):
        for saved in ('https://bbb.example.com', 'https://bbb.example.com/',
                      'https://bbb.example.com/bigbluebutton', 'https://bbb.example.com/bigbluebutton/',
                      'https://bbb.example.com/bigbluebutton/api', 'https://bbb.example.com/bigbluebutton/api/'):
            self.env['ir.config_parameter'].sudo().set_param('tuition_management.bbb_server_url', saved)
            self.env['ir.config_parameter'].sudo().set_param('tuition_management.bbb_secret', 'secret')
            _meeting, _actions, create_url = self._start_bbb(self.make_occurrence('Lesson %s' % saved))
            self.assertTrue(create_url.startswith('https://bbb.example.com/bigbluebutton/api/create?'), create_url)

    def test_bbb_room_limit_is_lesson_length_plus_one_hour(self):
        self._setup_bbb()
        occ = self.make_occurrence('Lesson A')  # 60-minute lesson
        meeting, actions, create_url = self._start_bbb(occ)
        self.assertEqual(actions, ['create'])
        self.assertIn('duration=120', create_url)
        # Time-stamped, so never an ID that BBB has just ended (e.g. on Reset).
        self.assertTrue(meeting.meeting_id.startswith('tuition-occ-%s-' % occ.id))
        self.assertEqual(meeting.provider_payload['meetingID'], meeting.meeting_id)

    def test_bbb_shared_room_uses_the_started_lessons_length(self):
        self._setup_bbb()
        occ_a = self.make_occurrence('Lesson A')
        self._existing_bbb_meeting(occ_a)
        occ_b = self.make_occurrence('Lesson B')
        occ_b.stop_datetime = occ_b.start_datetime + timedelta(minutes=90)
        meeting, actions, create_url = self._start_bbb(occ_b, info=('120', '0', 'false'))
        # Empty room set up for the 60-minute lesson: replaced for this one.
        self.assertEqual(actions, ['getMeetingInfo', 'end', 'create'])
        self.assertIn('duration=150', create_url)
        self.assertNotEqual(meeting.meeting_id, 'tuition-occ-%s' % occ_a.id)

    def test_bbb_closed_room_reuses_id(self):
        self._setup_bbb()
        occ = self.make_occurrence('Lesson A')
        self._existing_bbb_meeting(occ)
        meeting, actions, _url = self._start_bbb(occ, info=None)
        self.assertEqual(actions, ['getMeetingInfo', 'create'])
        self.assertEqual(meeting.meeting_id, 'tuition-occ-%s' % occ.id)

    def test_bbb_empty_room_with_same_limit_is_reused(self):
        self._setup_bbb()
        occ = self.make_occurrence('Lesson A')
        self._existing_bbb_meeting(occ)
        meeting, actions, _url = self._start_bbb(occ, info=('120', '0', 'false', occ.id))
        self.assertEqual(actions, ['getMeetingInfo', 'create'])
        self.assertEqual(meeting.meeting_id, 'tuition-occ-%s' % occ.id)

    def test_bbb_empty_room_reused_when_server_drops_metadata(self):
        # BBB 3.x keeps no custom metadata: the lesson the room was created
        # for is taken from what Odoo stored when creating it.
        self._setup_bbb()
        occ = self.make_occurrence('Lesson A')
        room = self._existing_bbb_meeting(occ)
        room.provider_payload = dict(room.provider_payload, occurrenceId=occ.id)
        meeting, actions, _url = self._start_bbb(occ, info=('120', '0', 'false'))
        self.assertEqual(actions, ['getMeetingInfo', 'create'])
        self.assertEqual(meeting.meeting_id, 'tuition-occ-%s' % occ.id)
        self.assertEqual(meeting.provider_payload['occurrenceId'], occ.id)

    def test_bbb_empty_room_of_another_lesson_is_replaced(self):
        # Same time limit, but the room was created for (and records under)
        # another lesson: this lesson gets its own room and recording.
        self._setup_bbb()
        occ_a = self.make_occurrence('Lesson A')
        self._existing_bbb_meeting(occ_a)
        occ_b = self.make_occurrence('Lesson B')
        meeting, actions, _url = self._start_bbb(occ_b, info=('120', '0', 'false', occ_a.id))
        self.assertEqual(actions, ['getMeetingInfo', 'end', 'create'])
        self.assertNotEqual(meeting.meeting_id, 'tuition-occ-%s' % occ_a.id)

    def test_bbb_empty_room_without_metadata_is_replaced(self):
        # A room opened before recording was turned on isn't recording, so
        # it's replaced rather than reused.
        self._setup_bbb()
        occ = self.make_occurrence('Lesson A')
        self._existing_bbb_meeting(occ)
        meeting, actions, _url = self._start_bbb(occ, info=('120', '0', 'false'))
        self.assertEqual(actions, ['getMeetingInfo', 'end', 'create'])
        self.assertNotEqual(meeting.meeting_id, 'tuition-occ-%s' % occ.id)

    def test_bbb_room_in_use_is_never_reset(self):
        # e.g. the tutor rejoining after a dropped connection.
        self._setup_bbb()
        occ = self.make_occurrence('Lesson A')
        self._existing_bbb_meeting(occ)
        meeting, actions, _url = self._start_bbb(occ, info=('0', '3', 'false'))
        self.assertNotIn('end', actions)
        self.assertEqual(meeting.meeting_id, 'tuition-occ-%s' % occ.id)

    def test_bbb_room_kept_when_end_fails(self):
        self._setup_bbb()
        occ = self.make_occurrence('Lesson A')
        self._existing_bbb_meeting(occ)
        meeting, _actions, _url = self._start_bbb(occ, info=('0', '0', 'false'), end_ok=False)
        self.assertEqual(meeting.meeting_id, 'tuition-occ-%s' % occ.id)

    def test_bbb_forcibly_ended_room_gets_new_id(self):
        # e.g. the tutor clicked End Meeting and starts again straight away.
        self._setup_bbb()
        occ = self.make_occurrence('Lesson A')
        self._existing_bbb_meeting(occ)
        meeting, actions, _url = self._start_bbb(occ, info=('120', '0', 'true'))
        self.assertEqual(actions, ['getMeetingInfo', 'create'])
        self.assertNotEqual(meeting.meeting_id, 'tuition-occ-%s' % occ.id)

    def test_student_join_url_does_not_reuse_other_occurrence_zoom_meeting(self):
        self._make_account('Account1', 10, 'acc1@example.com')
        self._make_account('Account2', 20, 'acc2@example.com')
        occ_a = self.make_occurrence('Lesson A')
        occ_b = self.make_occurrence('Lesson B')
        grade = self.env['grade.master'].create({'name': 'Grade 8 Zoom Test'})
        partner = self.env['res.partner'].create({'name': 'Sam Student Contact'})
        student = self.env['student.profile'].create({
            'name': 'Sam Student', 'partner_id': partner.id, 'grade_id': grade.id,
        })
        self.env['course.enrollment'].create({
            'student_id': student.id,
            'course_id': self.course.id,
            'status': 'active',
        })

        with patch('odoo.addons.tuition_management.providers.zoom.requests.post') as post, \
             patch('odoo.addons.tuition_management.providers.zoom.requests.get') as get:
            post.side_effect = _token_post_side_effect(itertools.count(1))
            get.side_effect = _availability_get_side_effect({})

            self.service.start_meeting(occ_a, 'zoom')
            join_url_b = self.service.get_student_join_url(occ_b, student)

        self.assertEqual(join_url_b, 'https://zoom.us/j/2')
        self.assertNotEqual(occ_a.virtual_meeting_id, occ_b.virtual_meeting_id)

    def test_zoom_meeting_gets_expires_at_set(self):
        self._make_account('Account1', 10, 'acc1@example.com')
        occ = self.make_occurrence('Lesson')

        with patch('odoo.addons.tuition_management.providers.zoom.requests.post') as post, \
             patch('odoo.addons.tuition_management.providers.zoom.requests.get') as get:
            post.side_effect = _token_post_side_effect(itertools.count(1))
            get.side_effect = _availability_get_side_effect({})
            meeting = self.service.start_meeting(occ, 'zoom')

        self.assertEqual(meeting.expires_at, occ.stop_datetime + timedelta(minutes=30))

    def test_zoom_cron_expires_past_due_meeting_and_revokes_access(self):
        self._make_account('Account1', 10, 'acc1@example.com')
        occ = self.make_occurrence('Lesson')

        with patch('odoo.addons.tuition_management.providers.zoom.requests.post') as post, \
             patch('odoo.addons.tuition_management.providers.zoom.requests.get') as get:
            post.side_effect = _token_post_side_effect(itertools.count(1))
            get.side_effect = _availability_get_side_effect({})
            meeting = self.service.start_meeting(occ, 'zoom')

        meeting.write({'expires_at': fields.Datetime.now() - timedelta(minutes=1)})

        with patch('odoo.addons.tuition_management.providers.zoom.requests.post') as post, \
             patch('odoo.addons.tuition_management.providers.zoom.requests.delete') as delete:
            post.side_effect = _token_post_side_effect(itertools.count(100))
            delete.return_value = _response(200, {})
            self.env['virtual.classroom.meeting']._cron_expire_meetings()

        self.assertEqual(meeting.state, 'expired')
        self.assertTrue(delete.called)

    def test_zoom_cron_leaves_not_yet_due_meeting_untouched(self):
        self._make_account('Account1', 10, 'acc1@example.com')
        occ = self.make_occurrence('Lesson')

        with patch('odoo.addons.tuition_management.providers.zoom.requests.post') as post, \
             patch('odoo.addons.tuition_management.providers.zoom.requests.get') as get:
            post.side_effect = _token_post_side_effect(itertools.count(1))
            get.side_effect = _availability_get_side_effect({})
            meeting = self.service.start_meeting(occ, 'zoom')

        with patch('odoo.addons.tuition_management.providers.zoom.requests.delete') as delete:
            self.env['virtual.classroom.meeting']._cron_expire_meetings()

        self.assertEqual(meeting.state, 'ready')
        self.assertFalse(delete.called)

    def test_constraint_unique_occurrence_provider(self):
        occ = self.make_occurrence('Lesson')
        self.env['virtual.classroom.meeting'].create({
            'occurrence_id': occ.id, 'provider': 'zoom', 'state': 'ready',
        })
        with self.assertRaises(Exception):
            with self.env.cr.savepoint():
                self.env['virtual.classroom.meeting'].create({
                    'occurrence_id': occ.id, 'provider': 'zoom', 'state': 'ready',
                })

    # ------------------------------------------------------------------
    # Concurrent classes across several Zoom hosts
    # ------------------------------------------------------------------

    def _start_all(self, occurrences, get_side_effect):
        with patch('odoo.addons.tuition_management.providers.zoom.requests.post') as post, \
             patch('odoo.addons.tuition_management.providers.zoom.requests.get') as get:
            post.side_effect = _token_post_side_effect(itertools.count(1))
            get.side_effect = get_side_effect
            return [self.service.start_meeting(occ, 'zoom') for occ in occurrences]

    def _make_four_accounts(self):
        return [
            self._make_account('Account%s' % i, i * 10, 'acc%s@example.com' % i)
            for i in range(1, 5)
        ]

    def test_zoom_back_to_back_starts_use_different_hosts(self):
        # Zoom reports nobody as live (no tutor has opened Zoom yet), but each
        # new class must still land on a different host.
        self._make_four_accounts()
        occs = [self.make_occurrence('Lesson %s' % i) for i in range(4)]
        meetings = self._start_all(occs, _availability_get_side_effect({}))

        hosts = [m.zoom_host_email for m in meetings]
        self.assertEqual(hosts, ['acc1@example.com', 'acc2@example.com',
                                 'acc3@example.com', 'acc4@example.com'])
        self.assertTrue(all(m.zoom_claimed_at for m in meetings))

    def test_zoom_fifth_concurrent_class_raises(self):
        self._make_four_accounts()
        occs = [self.make_occurrence('Lesson %s' % i) for i in range(4)]
        self._start_all(occs, _availability_get_side_effect({}))

        with self.assertRaises(UserError) as ctx:
            self._start_all([self.make_occurrence('Lesson 5')], _availability_get_side_effect({}))
        self.assertIn('All 4 Zoom hosts', str(ctx.exception))

    def test_zoom_host_free_again_once_class_ended_in_zoom(self):
        # Lesson A opened in Zoom (claim window over) and has now ended, so
        # Zoom reports acc1 as not live: it is reused straight away.
        self._make_four_accounts()
        meeting_a, = self._start_all([self.make_occurrence('Lesson A')], _availability_get_side_effect({}))
        meeting_a.write({'zoom_claimed_at': fields.Datetime.now() - timedelta(minutes=11)})

        meeting_b, = self._start_all([self.make_occurrence('Lesson B')], _availability_get_side_effect({}))
        self.assertEqual(meeting_b.zoom_host_email, 'acc1@example.com')

    def test_zoom_host_still_live_after_claim_window_is_skipped(self):
        self._make_four_accounts()
        meeting_a, = self._start_all([self.make_occurrence('Lesson A')], _availability_get_side_effect({}))
        meeting_a.write({'zoom_claimed_at': fields.Datetime.now() - timedelta(minutes=11)})

        meeting_b, = self._start_all(
            [self.make_occurrence('Lesson B')],
            _availability_get_side_effect({'acc1@example.com': 'busy'}),
        )
        self.assertEqual(meeting_b.zoom_host_email, 'acc2@example.com')

    def test_zoom_completed_lesson_releases_claim(self):
        self._make_four_accounts()
        occ_a = self.make_occurrence('Lesson A')
        self._start_all([occ_a], _availability_get_side_effect({}))
        occ_a.write({'lesson_status': 'completed'})

        meeting_b, = self._start_all([self.make_occurrence('Lesson B')], _availability_get_side_effect({}))
        self.assertEqual(meeting_b.zoom_host_email, 'acc1@example.com')

    def _set_master_config(self):
        icp = self.env['ir.config_parameter'].sudo()
        icp.set_param('tuition_management.zoom_account_id', 'master-account')
        icp.set_param('tuition_management.zoom_client_id', 'master-client')
        icp.set_param('tuition_management.zoom_client_secret', 'master-secret')
        icp.set_param('tuition_management.zoom_host_email', 'info@example.com')

    def test_zoom_master_auto_discovery_spreads_classes_over_users(self):
        # No Zoom Accounts rows: users are discovered from the master app.
        self._set_master_config()
        users = [
            ('basic@example.com', 1),
            ('tutor1@example.com', 2),
            ('info@example.com', 2),
            ('tutor2@example.com', 2),
        ]
        occs = [self.make_occurrence('Lesson %s' % i) for i in range(4)]
        meetings = self._start_all(occs, _master_get_side_effect(users, {}))

        # Preferred host first, then the other licensed users, Basic last.
        self.assertEqual([m.zoom_host_email for m in meetings], [
            'info@example.com', 'tutor1@example.com',
            'tutor2@example.com', 'basic@example.com',
        ])
        self.assertFalse(any(m.zoom_account_id for m in meetings))

        with self.assertRaises(UserError):
            self._start_all([self.make_occurrence('Lesson 5')], _master_get_side_effect(users, {}))
