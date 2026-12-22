# -*- coding: utf-8 -*-
import hashlib
import logging
import time
import requests
import xml.etree.ElementTree as ET
from urllib.parse import urlencode
from urllib.parse import urlparse

from odoo.exceptions import UserError

from .base import VirtualClassroomProvider

_logger = logging.getLogger(__name__)

# Extra time a BBB room stays open after the lesson's scheduled length, so a
# lesson that overruns isn't cut off.
BBB_EXTRA_MINUTES = 60


class BBBProvider(VirtualClassroomProvider):
    code = 'bbb'

    def _api_url(self, action, params):
        server_url = (self._param('bbb_server_url') or '').rstrip('/')
        secret = self._param('bbb_secret')
        self._require_config({'Server URL': server_url, 'Secret': secret}, 'BigBlueButton')
        parsed_url = urlparse(server_url)
        if parsed_url.scheme not in ('http', 'https') or not parsed_url.netloc:
            raise UserError('BBB Server URL must include http:// or https:// and a hostname.')
        if parsed_url.hostname in ('localhost', '127.0.0.1'):
            raise UserError('BBB Server URL must be the public BigBlueButton server URL, not localhost.')

        query = urlencode(params)
        checksum = hashlib.sha1((action + query + secret).encode('utf-8')).hexdigest()
        return '%s/bigbluebutton/api/%s?%s&checksum=%s' % (server_url, action, query, checksum)

    def _join_url(self, meeting_id, password, full_name):
        return self._api_url('join', {
            'fullName': full_name or 'Participant',
            'meetingID': meeting_id,
            'password': password,
            'redirect': 'true',
        })

    def _room_duration(self, occurrence):
        """Minutes the BBB room may run: the lesson's scheduled length plus
        BBB_EXTRA_MINUTES. BBB counts it from when the meeting actually
        starts, i.e. when the first person (tutor or student) joins, so a
        lesson started late still gets its full length + 1h. Leaving and
        rejoining doesn't restart it while the room stays open."""
        length = 60
        if occurrence.start_datetime and occurrence.stop_datetime:
            length = int((occurrence.stop_datetime - occurrence.start_datetime).total_seconds() / 60)
        return max(length, 1) + BBB_EXTRA_MINUTES

    def create_or_get_meeting(self, meeting, occurrence=None):
        # The room is shared by every lesson of the course; `occurrence` is
        # the lesson being started (the row's own occurrence_id is whichever
        # lesson first created the room, which only fixes the passwords).
        occurrence = occurrence or meeting.occurrence_id
        moderator_password = 'mod-%s' % meeting.occurrence_id.id
        attendee_password = 'att-%s' % meeting.occurrence_id.id
        duration = self._room_duration(occurrence)
        meeting_id = self._resolve_meeting_id(meeting, moderator_password, duration)

        try:
            response = requests.get(self._api_url('create', {
                'name': occurrence.name,
                'meetingID': meeting_id,
                'moderatorPW': moderator_password,
                'attendeePW': attendee_password,
                'duration': duration,
            }), timeout=20)
        except requests.exceptions.RequestException as exc:
            # A network-level failure (timeout, connection refused, DNS,
            # etc.) previously propagated as a bare requests exception,
            # which the portal controllers don't catch (they only catch
            # AccessError/UserError) — it surfaced as an unhandled 500
            # instead of the friendly "vc_error" banner. Wrapping it here
            # makes BBB being unreachable behave the same as any other
            # configuration/room error.
            raise UserError('Could not reach the BBB server: %s' % exc)
        if response.status_code >= 400:
            raise UserError('BBB room creation failed: %s' % response.text[:300])

        root = ET.fromstring(response.text)
        if root.findtext('returncode') != 'SUCCESS':
            raise UserError('BBB room creation failed: %s' % (root.findtext('message') or response.text[:300]))

        moderator_url = self._join_url(
            meeting_id, moderator_password, occurrence.tutor_id.name or self.env.user.name)
        attendee_url = self._join_url(meeting_id, attendee_password, 'Student')
        return {
            'external_id': meeting_id,
            'meeting_id': meeting_id,
            'host_url': moderator_url,
            'moderator_url': moderator_url,
            'join_url': attendee_url,
            'provider_payload': {
                'meetingID': meeting_id,
                'moderatorPW': moderator_password,
                'attendeePW': attendee_password,
            },
        }

    def get_attendee_url(self, meeting, display_name):
        payload = meeting.provider_payload or {}
        meeting_id = payload.get('meetingID') or meeting.meeting_id
        password = payload.get('attendeePW') or 'att-%s' % meeting.occurrence_id.id
        if not meeting_id or not password:
            return meeting.join_url
        return self._join_url(meeting_id, password, display_name)

    def get_moderator_url(self, meeting, display_name):
        payload = meeting.provider_payload or {}
        meeting_id = payload.get('meetingID') or meeting.meeting_id
        password = payload.get('moderatorPW') or 'mod-%s' % meeting.occurrence_id.id
        if not meeting_id or not password:
            return meeting.host_url or meeting.moderator_url
        return self._join_url(meeting_id, password, display_name)

    def cancel_meeting(self, meeting):
        """Actually end the room on the BBB server (kicking anyone still in
        it), rather than the base no-op — used by Reset Virtual Classroom
        (action_force_regenerate) so a genuinely-still-alive room is really
        torn down before a fresh one is created in its place, not just
        forgotten about on our side while it keeps running on BBB."""
        payload = meeting.provider_payload or {}
        meeting_id = payload.get('meetingID') or meeting.meeting_id
        password = payload.get('moderatorPW') or 'mod-%s' % meeting.occurrence_id.id
        if not meeting_id:
            return True
        return self._end_meeting(meeting_id, password)

    def _resolve_meeting_id(self, meeting, moderator_password, duration):
        """Return the meetingID to create the course room under.

        The course room is reused across lessons, and BBB's create call
        returns a room that already exists under that ID unchanged: with the
        time limit (and start time) of the lesson it was created for, and even
        if it was forcibly ended (joins then fail until BBB forgets it). So
        the live room is checked on every Start:

        - new room (none stored, e.g. after Reset Virtual Classroom): new ID;
        - not on the server (closed normally): reuse the ID;
        - forcibly ended but still held by BBB: new ID;
        - people in it: reuse it, so a lesson in progress is never cut short
          (e.g. the tutor rejoining after a dropped connection);
        - empty, already set up for this lesson's time limit: reuse it;
        - empty, set up for another lesson: end it and use a new ID; if
          ending fails, reuse it so the class isn't split across two rooms;
        - can't be checked: reuse the ID (change nothing).

        A new ID is time-stamped, so it can never be one BBB just ended.
        """
        fresh_id = 'tuition-occ-%s-%s' % (meeting.occurrence_id.id, int(time.time()))
        meeting_id = meeting.meeting_id
        if not meeting_id:
            return fresh_id
        info = self._live_meeting_info(meeting_id)
        if info is None or not info['exists']:
            return meeting_id
        if info['ended']:
            return fresh_id
        if info['participants']:
            return meeting_id
        if info['duration'] == duration:
            return meeting_id
        payload = meeting.provider_payload or {}
        if self._end_meeting(meeting_id, payload.get('moderatorPW') or moderator_password):
            return fresh_id
        _logger.warning('Could not end BBB room %s to set it up for a new lesson; keeping it.', meeting_id)
        return meeting_id

    def _live_meeting_info(self, meeting_id):
        """{'exists', 'ended', 'duration', 'participants'} for the room under
        meeting_id on the BBB server, or None if it couldn't be checked."""
        try:
            response = requests.get(self._api_url('getMeetingInfo', {
                'meetingID': meeting_id,
            }), timeout=10)
            root = ET.fromstring(response.text)
        except (requests.exceptions.RequestException, ET.ParseError) as exc:
            _logger.warning('BBB getMeetingInfo failed for %s: %s', meeting_id, exc)
            return None
        if root.findtext('returncode') != 'SUCCESS':
            if root.findtext('messageKey') == 'notFound':
                return {'exists': False, 'ended': False, 'duration': 0, 'participants': 0}
            _logger.warning('BBB getMeetingInfo for %s returned %s', meeting_id,
                            root.findtext('message') or root.findtext('messageKey'))
            return None

        def _int(tag):
            try:
                return int(root.findtext(tag) or 0)
            except ValueError:
                return 0
        return {
            'exists': True,
            'ended': (root.findtext('hasBeenForciblyEnded') or '').strip().lower() == 'true',
            'duration': _int('duration'),
            'participants': _int('participantCount'),
        }

    def _end_meeting(self, meeting_id, password):
        try:
            response = requests.get(self._api_url('end', {
                'meetingID': meeting_id,
                'password': password,
            }), timeout=10)
        except requests.exceptions.RequestException as exc:
            _logger.warning('BBB end-meeting request failed for %s: %s', meeting_id, exc)
            return False
        try:
            root = ET.fromstring(response.text)
        except ET.ParseError:
            return False
        # returncode=FAILED here typically just means "wasn't running
        # anyway" (e.g. already ended/deleted) — not worth raising over,
        # this is best-effort cleanup either way.
        return root.findtext('returncode') == 'SUCCESS'
