# -*- coding: utf-8 -*-
import base64
import hashlib
import logging
import re
import time
from datetime import datetime, timezone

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

# Metadata stored on each BBB room (and copied by BBB onto its recordings), so
# a recording can be traced back to the lesson it was made for. BBB lowercases
# metadata names, so these are kept lowercase.
META_OCCURRENCE = 'tuition_occurrence_id'
META_COURSE = 'tuition_course_id'


# How long a signed recording link (and the viewing cookie the BBB server
# sets from it) works. A leaked link can be used by anyone until then.
RECORDING_LINK_HOURS = 3

# BBB record IDs: <40-hex meeting hash>-<13-digit ms timestamp>. Matches the
# pattern the BBB server's nginx (odoo-recordings.nginx) accepts.
RECORD_ID_RE = re.compile(r'^[0-9a-f]{40}-[0-9]{13}$')


def nginx_secure_link_md5(expires, record_id, secret):
    """The signature nginx's secure_link module checks with
    `secure_link_md5 "$secure_link_expires$rec_id SECRET"`: base64url of the
    binary MD5, without '=' padding."""
    digest = hashlib.md5(('%s%s %s' % (expires, record_id, secret)).encode('utf-8')).digest()
    return base64.urlsafe_b64encode(digest).decode('ascii').rstrip('=')


def normalize_server_url(url):
    """The BBB server's base URL, whichever form it was saved in: the plain
    host, or with /bigbluebutton or /bigbluebutton/api on the end (the form
    `bbb-conf --secret` prints). The API path is always added back by the
    caller, so leaving it here would double it."""
    url = (url or '').strip().rstrip('/')
    for suffix in ('/bigbluebutton/api', '/bigbluebutton'):
        if url.lower().endswith(suffix):
            url = url[:-len(suffix)].rstrip('/')
            break
    return url


def _to_int(value):
    try:
        return int((value or '').strip())
    except ValueError:
        return False


class BBBRecordingLookupError(Exception):
    """BBB couldn't be asked about a recording (unreachable, bad reply, API
    error). Never means "the recording is gone": callers must not treat it
    as a deletion."""


class BBBProvider(VirtualClassroomProvider):
    code = 'bbb'

    def _api_url(self, action, params):
        server_url = normalize_server_url(self._param('bbb_server_url'))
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

    def _join_url(self, meeting_id, password, full_name, user_id=None):
        params = {
            'fullName': full_name or 'Participant',
            'meetingID': meeting_id,
            'password': password,
            'redirect': 'true',
            # Odoo users are known people, never BBB "guests" (who can be
            # held in the guest lobby).
            'guest': 'false',
        }
        if user_id:
            # Ties the person in BBB's own reports to their Odoo profile
            # (e.g. tutor-12, student-34, staff-5).
            params['userID'] = user_id
        return self._api_url('join', params)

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
        meeting_id = self._resolve_meeting_id(meeting, moderator_password, duration, occurrence)

        try:
            response = requests.get(self._api_url('create', {
                'name': occurrence.name,
                'meetingID': meeting_id,
                'moderatorPW': moderator_password,
                'attendeePW': attendee_password,
                'duration': duration,
                # Every BBB lesson is recorded from the moment the room
                # opens; the tutor can't pause or stop it.
                'record': 'true',
                'autoStartRecording': 'true',
                'allowStartStopRecording': 'false',
                # Students go straight in: no guest lobby waiting for a
                # moderator to approve them, whatever the BBB server's own
                # default guest policy is.
                'guestPolicy': 'ALWAYS_ACCEPT',
                'meta_%s' % META_OCCURRENCE: occurrence.id,
                'meta_%s' % META_COURSE: occurrence.course_id.id,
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
                # The lesson the live room was created for. Kept on our side
                # because some BBB servers (e.g. 3.x) don't keep custom
                # meta_ parameters on the room or its recordings.
                'occurrenceId': occurrence.id,
            },
        }

    def get_attendee_url(self, meeting, display_name, user_id=None):
        payload = meeting.provider_payload or {}
        meeting_id = payload.get('meetingID') or meeting.meeting_id
        password = payload.get('attendeePW') or 'att-%s' % meeting.occurrence_id.id
        if not meeting_id or not password:
            return meeting.join_url
        return self._join_url(meeting_id, password, display_name, user_id)

    def get_moderator_url(self, meeting, display_name, user_id=None):
        payload = meeting.provider_payload or {}
        meeting_id = payload.get('meetingID') or meeting.meeting_id
        password = payload.get('moderatorPW') or 'mod-%s' % meeting.occurrence_id.id
        if not meeting_id or not password:
            return meeting.host_url or meeting.moderator_url
        return self._join_url(meeting_id, password, display_name, user_id)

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

    def _resolve_meeting_id(self, meeting, moderator_password, duration, occurrence=None):
        """Return the meetingID to create the course room under.

        The course room is reused across lessons, and BBB's create call
        returns a room that already exists under that ID unchanged: with the
        time limit (and start time), recording settings and metadata of the
        lesson it was created for, and even if it was forcibly ended (joins
        then fail until BBB forgets it). So the live room is checked on every
        Start:

        - new room (none stored, e.g. after Reset Virtual Classroom): new ID;
        - not on the server (closed normally): reuse the ID;
        - forcibly ended but still held by BBB: new ID;
        - people in it: reuse it, so a lesson in progress is never cut short
          (e.g. the tutor rejoining after a dropped connection);
        - empty, created for this same lesson with this time limit: reuse it;
        - empty, created for another lesson (or before rooms were recorded,
          so with no lesson metadata): end it and use a new ID, so this
          lesson gets its own recording; if ending fails, reuse it so the
          class isn't split across two rooms;
        - can't be checked: reuse the ID (change nothing).

        A new ID is time-stamped, so it can never be one BBB just ended.
        """
        occurrence = occurrence or meeting.occurrence_id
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
        payload = meeting.provider_payload or {}
        room_occurrence = info['occurrence_id'] or payload.get('occurrenceId')
        if info['duration'] == duration and room_occurrence == occurrence.id:
            return meeting_id
        if self._end_meeting(meeting_id, payload.get('moderatorPW') or moderator_password):
            return fresh_id
        _logger.warning('Could not end BBB room %s to set it up for a new lesson; keeping it.', meeting_id)
        return meeting_id

    def is_room_open(self, meeting):
        """Whether the course room is open on the BBB server right now (a
        student can join it as is). BBB closes a room after the class, while
        Odoo still has it as "ready", so it must be reopened (create) before
        anyone can join. If BBB can't be asked, assume open (as before)."""
        payload = meeting.provider_payload or {}
        meeting_id = payload.get('meetingID') or meeting.meeting_id
        if not meeting_id:
            return False
        info = self._live_meeting_info(meeting_id)
        if info is None:
            return True
        return info['exists'] and not info['ended']

    def _live_meeting_info(self, meeting_id):
        """{'exists', 'ended', 'duration', 'participants', 'occurrence_id'}
        for the room under meeting_id on the BBB server, or None if it
        couldn't be checked."""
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
                return {'exists': False, 'ended': False, 'duration': 0,
                        'participants': 0, 'occurrence_id': False}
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
            'occurrence_id': _to_int(root.findtext('metadata/%s' % META_OCCURRENCE)),
        }

    # ── Recordings ────────────────────────────────────────────────────────
    # Always narrow lookups — one lesson or one recording per call — never a
    # scan of the server's recordings, so BBB isn't loaded by Odoo.

    def find_recordings(self, meeting_ids, occurrence_id):
        """Published recordings made in the given rooms (one meetingID or a
        list of them — BBB takes them comma-separated in one call). The
        lesson's metadata filter is sent too, but some BBB servers ignore it
        and don't keep custom metadata at all, so the caller decides which of
        these belong to the lesson. Raises BBBRecordingLookupError if BBB
        can't be asked."""
        if isinstance(meeting_ids, str):
            meeting_ids = [meeting_ids]
        meeting_ids = [m for m in (meeting_ids or []) if m]
        if not meeting_ids:
            return []
        recordings = self._get_recordings({
            'meetingID': ','.join(meeting_ids),
            'meta_%s' % META_OCCURRENCE: occurrence_id,
            'state': 'published',
        })
        return [rec for rec in recordings
                if rec['meeting_id'] in meeting_ids and rec['published'] and rec['playback_url']]

    def signed_playback_url(self, record_id, playback_url, now=None):
        """The link to open a recording. With a recording link secret set
        (Settings, shared with the BBB server's nginx), a signed link to
        /odoo-recording/<record_id> that works for RECORDING_LINK_HOURS: the
        BBB server checks it, sets a viewing cookie for that one recording and
        opens the player — no BBB / Greenlight login. Without the secret,
        BBB's plain playback link (as before)."""
        secret = (self._param('bbb_recording_link_secret') or '').strip()
        if not secret:
            return playback_url
        server_url = normalize_server_url(self._param('bbb_server_url'))
        if not server_url or not RECORD_ID_RE.match(record_id or ''):
            raise UserError('This recording cannot be opened: unexpected BigBlueButton recording ID.')
        expires = int(now if now is not None else time.time()) + RECORDING_LINK_HOURS * 3600
        return '%s/odoo-recording/%s?%s' % (server_url, record_id, urlencode({
            'md5': nginx_secure_link_md5(expires, record_id, secret),
            'expires': expires,
        }))

    def get_recording(self, record_id):
        """The recording under record_id, or None if BBB doesn't have it (any
        more) or it is no longer published. Raises BBBRecordingLookupError if
        BBB can't be asked — that is not the same as the recording being
        gone."""
        if not record_id:
            return None
        for rec in self._get_recordings({'recordID': record_id}):
            if rec['record_id'] == record_id and rec['published'] and rec['playback_url']:
                return rec
        return None

    def _get_recordings(self, params):
        try:
            url = self._api_url('getRecordings', params)
        except UserError as exc:
            raise BBBRecordingLookupError(str(exc))
        try:
            response = requests.get(url, timeout=10)
            root = ET.fromstring(response.text)
        except (requests.exceptions.RequestException, ET.ParseError) as exc:
            _logger.warning('BBB getRecordings failed (%s): %s', params, exc)
            raise BBBRecordingLookupError(str(exc))
        if root.findtext('returncode') != 'SUCCESS':
            message = root.findtext('message') or root.findtext('messageKey') or response.text[:300]
            _logger.warning('BBB getRecordings (%s) returned %s', params, message)
            raise BBBRecordingLookupError(message)
        return [self._parse_recording(node) for node in root.findall('recordings/recording')]

    @staticmethod
    def _parse_recording(node):
        def _ms_to_dt(value):
            try:
                return datetime.fromtimestamp(int(value) / 1000.0, tz=timezone.utc).replace(tzinfo=None)
            except (TypeError, ValueError):
                return False

        playback_url = False
        formats = node.findall('playback/format')
        # BBB's own player ('presentation') first, then whatever else exists.
        for fmt in sorted(formats, key=lambda f: (f.findtext('type') or '') != 'presentation'):
            url = (fmt.findtext('url') or '').strip()
            if url:
                playback_url = url
                break
        published = node.findtext('published')
        return {
            'record_id': (node.findtext('recordID') or '').strip(),
            'meeting_id': (node.findtext('meetingID') or '').strip(),
            'occurrence_id': _to_int(node.findtext('metadata/%s' % META_OCCURRENCE)),
            'published': published is None or published.strip().lower() == 'true',
            'start_time': _ms_to_dt(node.findtext('startTime')),
            'end_time': _ms_to_dt(node.findtext('endTime')),
            'playback_url': playback_url,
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
