# -*- coding: utf-8 -*-
import logging

from odoo import api, fields, models
from markupsafe import Markup

from odoo.exceptions import AccessError, UserError

from .user_permission import require_permission


_logger = logging.getLogger(__name__)


class VirtualClassroomMeeting(models.Model):
    _name = 'virtual.classroom.meeting'
    _description = 'Virtual Classroom Meeting'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'create_date desc'

    occurrence_id = fields.Many2one(
        'class.schedule.occurrence',
        string='Lesson',
        required=True,
        ondelete='cascade',
        index=True,
    )
    course_id = fields.Many2one(
        'course.master',
        string='Course',
        related='occurrence_id.course_id',
        store=True,
        index=True,
    )
    tutor_id = fields.Many2one(
        'tutor.profile',
        string='Tutor',
        related='occurrence_id.tutor_id',
        store=True,
        index=True,
    )
    provider = fields.Selection([
        ('zoom', 'Zoom'),
        ('bbb', 'BigBlueButton'),
        ('google_meet', 'Google Meet'),
    ], required=True, index=True, tracking=True)
    state = fields.Selection([
        ('draft', 'Draft'),
        ('creating', 'Creating'),
        ('ready', 'Ready'),
        ('failed', 'Failed'),
        ('expired', 'Expired'),
        ('cancelled', 'Cancelled'),
    ], default='draft', tracking=True, index=True)
    external_id = fields.Char(index=True)
    meeting_id = fields.Char(index=True)
    join_url = fields.Char(string='Participant URL')
    host_url = fields.Char(string='Host URL', groups='base.group_user')
    moderator_url = fields.Char(string='Moderator URL', groups='base.group_user')
    google_event_id = fields.Char(index=True)
    google_conference_id = fields.Char(index=True)
    provider_payload = fields.Json(groups='base.group_system')
    error_message = fields.Text(readonly=True)
    last_sync_at = fields.Datetime(readonly=True)
    expires_at = fields.Datetime()
    zoom_account_id = fields.Many2one(
        'virtual.classroom.zoom.account',
        string='Zoom Account Used',
        index=True,
        readonly=True,
    )
    zoom_host_email = fields.Char(
        string='Zoom Host',
        index=True,
        readonly=True,
        help="Zoom user the system picked automatically to host this meeting.",
    )
    zoom_claimed_at = fields.Datetime(
        string='Zoom Host Claimed At',
        readonly=True,
        help="When this meeting was created on its Zoom host. For a few minutes "
             "afterwards the host is kept out of the free pool so a second class "
             "isn't put on it before this one opens in Zoom.",
    )
    google_account_id = fields.Many2one(
        'virtual.classroom.google.account',
        string='Google Meet Account Used',
        index=True,
        readonly=True,
    )

    _uniq_occurrence_provider = models.Constraint(
        'unique(occurrence_id, provider)',
        'A meeting already exists for this lesson and provider.',
    )

    def action_retry(self):
        for meeting in self:
            self.env['virtual.classroom.service'].start_meeting(meeting.occurrence_id, meeting.provider)
        return True

    def action_mark_cancelled(self):
        self.write({'state': 'cancelled'})
        return True

    def action_force_regenerate(self):
        """Discard this meeting's remote Zoom/Google Meet room entirely and
        create a brand new one in its place — unlike Retry (which only fills
        in a failed/expired row), this also works on a 'ready' meeting, so it's
        the way to pick up a settings/config fix (e.g. a corrected Zoom
        registration setting) for a class that was already started once."""
        service = self.env['virtual.classroom.service']
        for meeting in self:
            provider = service._provider(meeting.provider)
            try:
                provider.cancel_meeting(meeting)
            except Exception as exc:
                _logger.warning(
                    'Failed to cancel old meeting %s during force-regenerate: %s',
                    meeting.id, exc,
                )
            meeting.occurrence_id.sudo().write({'virtual_meeting_id': False})
            meeting.write({
                'state': 'cancelled',
                'meeting_id': False,
                'external_id': False,
                'join_url': False,
                'host_url': False,
                'moderator_url': False,
                'google_event_id': False,
                'google_conference_id': False,
                'provider_payload': False,
                'error_message': False,
                'expires_at': False,
                'zoom_account_id': False,
                'zoom_host_email': False,
                'zoom_claimed_at': False,
                'google_account_id': False,
            })
            service.start_meeting(meeting.occurrence_id, meeting.provider)
        return True

    def _cron_expire_meetings(self):
        now = fields.Datetime.now()
        meetings = self.sudo().search([
            ('state', '=', 'ready'),
            ('provider', 'in', ('zoom', 'google_meet')),
            ('expires_at', '<=', now),
        ])
        service = self.env['virtual.classroom.service']
        for meeting in meetings:
            service.expire_meeting(meeting)


class VirtualClassroomSession(models.Model):
    """One lesson held online: the virtual-class side of a lesson, so the
    lesson (class.schedule.occurrence) itself carries no virtual-class data.
    Created the first time the lesson is started or joined. In BBB one room
    serves every lesson of a course, so this is "this lesson, in that room":
    it holds the BBB room the lesson ran in, when auto-recording started,
    which tutors may watch its recording, and its recordings and join log."""
    _name = 'virtual.classroom.session'
    _description = 'Virtual Class Session'
    _order = 'last_started_at desc, id desc'

    occurrence_id = fields.Many2one(
        'class.schedule.occurrence', string='Lesson', required=True,
        ondelete='cascade', index=True, readonly=True)
    course_id = fields.Many2one(
        'course.master', string='Course', related='occurrence_id.course_id',
        store=True, index=True)
    tutor_id = fields.Many2one(related='occurrence_id.tutor_id', string='Teacher', store=True, index=True)
    student_ids = fields.Many2many(
        'student.profile', string='Students',
        compute='_compute_student_ids', search='_search_student_ids',
        help="Students enrolled in the lesson's course (cancelled enrollments excluded).")
    lesson_time_display = fields.Char(related='occurrence_id.lesson_time_display', string='Lesson Time')
    meeting_id = fields.Many2one(
        'virtual.classroom.meeting', string='Virtual Meeting', ondelete='set null', readonly=True)
    provider = fields.Selection([
        ('zoom', 'Zoom'),
        ('bbb', 'BigBlueButton'),
        ('google_meet', 'Google Meet'),
    ], string='Platform', readonly=True)
    state = fields.Selection(related='meeting_id.state', string='Status')
    join_url = fields.Char(related='meeting_id.join_url', string='Join Link')
    error_message = fields.Text(related='meeting_id.error_message', string='Error')
    # Room details for the class page's Technical tab (admins).
    room_external_id = fields.Char(related='meeting_id.external_id', string='Room ID')
    room_last_sync_at = fields.Datetime(related='meeting_id.last_sync_at', string='Room Last Synced')
    room_expires_at = fields.Datetime(related='meeting_id.expires_at', string='Room Expires')
    room_zoom_host_email = fields.Char(related='meeting_id.zoom_host_email', string='Zoom Host')
    room_google_account_id = fields.Many2one(related='meeting_id.google_account_id', string='Google Account')
    # Not shown: the room can be first opened days before the lesson, so the
    # class pages show last_started_at ("Started At") instead.
    started_at = fields.Datetime(
        string='First Opened', readonly=True, index=True,
        help='When this lesson was first started online (any platform).')
    bbb_meeting_id = fields.Char(string='BBB Meeting ID', readonly=True,
                                 help='The BBB room (meetingID) this lesson last ran in.')
    bbb_room_ids = fields.Char(
        string='BBB Rooms', readonly=True,
        help='Every BBB meetingID this lesson ran in, as ",id1,id2,". A lesson '
             'restarted after its room was forcibly ended or reset gets a new '
             'room ID, and its earlier recordings stay under the old one.')
    last_started_at = fields.Datetime(
        string='Started At', readonly=True, index=True,
        help='When this lesson was last started online (a tutor rejoining or '
             'restarting the class).')
    recordings_searched_at = fields.Datetime(
        string='Recordings Looked Up', readonly=True,
        help='When BBB was last asked for this lesson\'s recordings.')
    recording_started_at = fields.Datetime(
        string='Recorded', readonly=True, index=True,
        help='When this lesson was first started in BigBlueButton, with automatic '
             'recording. Not set for Zoom/Meet or for lessons started before '
             'recording was turned on.')
    viewer_tutor_ids = fields.Many2many(
        'tutor.profile',
        'virtual_classroom_session_viewer_rel',
        'session_id', 'tutor_id',
        string='Recording Viewers',
        domain=[('status', '=', 'active')],
        groups='tuition_management.group_tuition_recording_view,base.group_system',
        help="Tutors who can watch this lesson's recording in the tutor portal. "
             "Being the lesson's or course's tutor gives no access by itself.")
    recording_ids = fields.One2many('virtual.classroom.recording', 'session_id', string='Recordings',
                                    groups='tuition_management.group_tuition_recording_view,base.group_system')
    join_log_ids = fields.One2many('virtual.classroom.join.log', 'session_id', string='Join Log',
                                   groups='tuition_management.group_tuition_recording_view,base.group_system')
    class_start = fields.Datetime(string='Class Started', compute='_compute_class_times', groups='tuition_management.group_tuition_recording_view,base.group_system')
    class_end = fields.Datetime(string='Class Ended', compute='_compute_class_times', groups='tuition_management.group_tuition_recording_view,base.group_system')
    class_minutes = fields.Integer(
        string='Class Length (min)', compute='_compute_class_times', groups='tuition_management.group_tuition_recording_view,base.group_system',
        help='How long the class ran in BBB, from its recording (known once the '
             'recording has been fetched with Watch).')
    recording_in_retention = fields.Boolean(
        string='Recording Available',
        compute='_compute_recording_in_retention',
        search='_search_recording_in_retention',
        help='Auto-recording was started and the lesson is within the '
             '"Recording availability (days)" window.')

    _uniq_occurrence = models.Constraint(
        'unique(occurrence_id)',
        'This lesson already has a virtual class session.',
    )

    @api.model
    def get_class_filter_options(self):
        """Choices for the Virtual Meetings filter bar: only the courses and
        tutors that have classes, plus the platforms."""
        def options(field):
            records = self.env[self._fields[field].comodel_name].browse(
                [rec.id for (rec,) in self._read_group([(field, '!=', False)], [field])])
            return sorted(({'id': r.id, 'name': r.display_name} for r in records),
                          key=lambda o: (o['name'] or '').lower())
        return {
            'courses': options('course_id'),
            'tutors': options('tutor_id'),
            'providers': [{'id': key, 'name': label} for key, label in self._fields['provider'].selection],
        }

    @api.depends('course_id')
    def _compute_student_ids(self):
        Enrollment = self.env['course.enrollment'].sudo()
        for session in self:
            session.student_ids = Enrollment.search([
                ('course_id', '=', session.course_id.id), ('status', '!=', 'cancelled'),
            ]).student_id if session.course_id else False

    def _search_student_ids(self, operator, value):
        # e.g. "Student: Ann" -> classes of courses Ann is enrolled in.
        # Negative operators are left to the ORM, which inverts the positive one.
        if operator.startswith('not ') or operator == '!=':
            return NotImplemented
        enrollments = self.env['course.enrollment'].sudo().search([
            ('student_id', operator, value), ('status', '!=', 'cancelled'),
        ])
        return [('course_id', 'in', enrollments.course_id.ids)]

    @api.depends('occurrence_id')
    def _compute_display_name(self):
        for session in self:
            session.display_name = session.occurrence_id.display_name

    @api.depends('recording_ids.start_time', 'recording_ids.end_time', 'recording_ids.state')
    def _compute_class_times(self):
        for session in self:
            recordings = session.recording_ids.filtered(
                lambda r: r.state == 'available' and r.start_time and r.end_time)
            session.class_start = min(recordings.mapped('start_time')) if recordings else False
            session.class_end = max(recordings.mapped('end_time')) if recordings else False
            session.class_minutes = sum(recordings.mapped('duration_minutes'))

    @api.depends('recording_started_at')
    def _compute_recording_in_retention(self):
        cutoff = self.env['virtual.classroom.service']._recording_cutoff()
        for session in self:
            session.recording_in_retention = bool(
                session.recording_started_at and session.recording_started_at >= cutoff)

    def _search_recording_in_retention(self, operator, value):
        if operator not in ('=', '!=') or not isinstance(value, bool):
            raise UserError('Unsupported search on Recording Available.')
        cutoff = self.env['virtual.classroom.service']._recording_cutoff()
        in_window = [('recording_started_at', '!=', False), ('recording_started_at', '>=', cutoff)]
        if (operator == '=') == value:
            return in_window
        return ['|', ('recording_started_at', '=', False), ('recording_started_at', '<', cutoff)]

    def _bbb_room_list(self):
        """All BBB meetingIDs this lesson ran in, oldest first."""
        self.ensure_one()
        rooms = [r for r in (self.bbb_room_ids or '').split(',') if r]
        if self.bbb_meeting_id and self.bbb_meeting_id not in rooms:
            rooms.append(self.bbb_meeting_id)
        return rooms

    def write(self, vals):
        # Recording-view users may only choose the recording viewers; the
        # rest is set by the system when a lesson is started.
        if (set(vals) - {'viewer_tutor_ids'} and not self.env.su
                and not self.env.user.has_group('base.group_system')):
            raise AccessError('Only the recording viewers of a lesson can be changed.')
        if 'viewer_tutor_ids' not in vals:
            return super().write(vals)
        before = {session.id: session.viewer_tutor_ids for session in self}
        result = super().write(vals)
        # Audit who shared a recording with whom, on the course's chatter.
        for session in self:
            old, new = before[session.id], session.viewer_tutor_ids
            if old == new or not session.course_id:
                continue
            body = Markup(
                '<b>Recording Viewers updated</b> — %s<br/>Updated by: <b>%s</b>'
                '<br/>• <b>Recording Viewers:</b> %s → %s'
            ) % (session.occurrence_id.name or '—', self.env.user.name,
                 ', '.join(old.mapped('name')) or '—', ', '.join(new.mapped('name')) or '—')
            session.course_id.sudo().message_post(body=body, subtype_xmlid='mail.mt_note')
        return result

    def action_watch_recording(self):
        """Re-check the recording with BBB now (one narrow call about this
        lesson) and open it, or say it isn't available — never hand out a
        stored link that BBB may already have deleted."""
        self.ensure_one()
        require_permission(self.env.user, 'recording_view')
        service = self.env['virtual.classroom.service']
        recording, message = service.resolve_recording(self)
        if recording:
            return {
                'type': 'ir.actions.act_url',
                'url': service.recording_watch_url(recording, 'staff'),
                'target': 'new',
            }
        return {
            'type': 'ir.actions.client',
            'tag': 'display_notification',
            'params': {
                'title': 'Lesson Recording',
                'message': message,
                'type': 'warning',
                'sticky': False,
            },
        }

    def action_edit_viewers(self):
        """Small dialog to choose which tutors may watch this recording."""
        self.ensure_one()
        require_permission(self.env.user, 'recording_view')
        return {
            'type': 'ir.actions.act_window',
            'name': 'Recording Viewers — %s' % self.display_name,
            'res_model': 'virtual.classroom.session',
            'res_id': self.id,
            'view_mode': 'form',
            'views': [(self.env.ref('tuition_management.view_virtual_classroom_session_viewers_form').id, 'form')],
            'target': 'new',
        }

    def action_save_viewers(self):
        # The dialog saves the record before calling this; just close it.
        return {'type': 'ir.actions.act_window_close'}


class VirtualClassroomRecording(models.Model):
    """A BigBlueButton recording of one lesson, found on demand (when someone
    clicks Watch) — never by scanning the BBB server. The BBB server deletes
    recordings on its own schedule, so a row is only a pointer: the playback
    URL is checked with BBB again before anyone is sent to it, and a row BBB
    no longer has is marked 'deleted' and hidden."""
    _name = 'virtual.classroom.recording'
    _description = 'Lesson Recording'
    _order = 'start_time desc, id desc'

    session_id = fields.Many2one(
        'virtual.classroom.session', string='Session', required=True,
        ondelete='cascade', index=True, readonly=True)
    occurrence_id = fields.Many2one(
        'class.schedule.occurrence', string='Lesson',
        related='session_id.occurrence_id', store=True, index=True)
    course_id = fields.Many2one(
        'course.master', string='Course',
        related='session_id.course_id', store=True, index=True)
    record_id = fields.Char(string='BBB Record ID', required=True, readonly=True)
    meeting_id = fields.Char(string='BBB Meeting ID', readonly=True)
    playback_url = fields.Char(string='Playback URL', readonly=True)
    start_time = fields.Datetime(readonly=True)
    end_time = fields.Datetime(readonly=True)
    duration_minutes = fields.Integer(
        string='Duration (min)', compute='_compute_duration_minutes')
    state = fields.Selection([
        ('available', 'Available'),
        ('deleted', 'Deleted on BBB'),
    ], default='available', required=True, readonly=True, index=True)
    checked_at = fields.Datetime(
        string='Last Checked', readonly=True,
        help='When BBB last confirmed this recording exists.')

    _uniq_record_id = models.Constraint(
        'unique(record_id)',
        'This BBB recording is already linked to a lesson.',
    )

    @api.depends('start_time', 'end_time')
    def _compute_duration_minutes(self):
        for rec in self:
            if rec.start_time and rec.end_time and rec.end_time > rec.start_time:
                rec.duration_minutes = int((rec.end_time - rec.start_time).total_seconds() // 60)
            else:
                rec.duration_minutes = 0


class VirtualClassroomJoinLog(models.Model):
    """Join log: one row each time someone opens a class from Odoo (tutor /
    staff Start, student Join) or opens its recording (Watch), at the exact
    time they clicked. Separate from the lesson's own attendance
    (attendance_ids / Mark Attendance). Recorded on Odoo's side only — BBB
    isn't asked, so leave times aren't known."""
    _name = 'virtual.classroom.join.log'
    _description = 'Virtual Class Join Log'
    _order = 'joined_at desc, id desc'
    _rec_name = 'person_name'

    session_id = fields.Many2one(
        'virtual.classroom.session', string='Session', required=True,
        ondelete='cascade', index=True, readonly=True)
    occurrence_id = fields.Many2one(
        'class.schedule.occurrence', string='Lesson',
        related='session_id.occurrence_id', store=True, index=True)
    course_id = fields.Many2one(
        'course.master', string='Course',
        related='session_id.course_id', store=True, index=True)
    meeting_id = fields.Many2one(
        'virtual.classroom.meeting', string='Virtual Meeting', ondelete='set null', readonly=True)
    provider = fields.Selection([
        ('zoom', 'Zoom'),
        ('bbb', 'BigBlueButton'),
        ('google_meet', 'Google Meet'),
    ], string='Platform', readonly=True)
    role = fields.Selection([
        ('tutor', 'Tutor'),
        ('student', 'Student'),
        ('staff', 'Staff'),
    ], required=True, readonly=True)
    action = fields.Selection([
        ('join', 'Joined class'),
        ('watch', 'Watched recording'),
    ], string='What', required=True, default='join', readonly=True)
    recording_id = fields.Many2one(
        'virtual.classroom.recording', string='Recording', readonly=True, ondelete='set null')
    person_name = fields.Char(string='Person', readonly=True)
    user_id = fields.Many2one('res.users', string='User', readonly=True, ondelete='set null')
    tutor_id = fields.Many2one('tutor.profile', string='Tutor', readonly=True, ondelete='set null')
    student_id = fields.Many2one('student.profile', string='Student', readonly=True, ondelete='set null')
    bbb_user_id = fields.Char(string='BBB User ID', readonly=True,
                              help='The userID sent to BBB, so BBB reports match this person.')
    joined_at = fields.Datetime(
        string='Joined At', required=True, readonly=True, index=True,
        default=fields.Datetime.now)


class VirtualClassroomStartWizard(models.TransientModel):
    _name = 'virtual.classroom.start.wizard'
    _description = 'Start Virtual Classroom Wizard'

    occurrence_id = fields.Many2one(
        'class.schedule.occurrence',
        string='Lesson',
        required=True,
        readonly=True,
    )
    # Provider is resolved from the course — not chosen per session
    provider = fields.Selection(
        related='occurrence_id.course_id.virtual_provider_default',
        string='Provider',
        readonly=True,
    )

    def action_start_class(self):
        self.ensure_one()
        # Resolve provider exclusively from course
        provider = self.occurrence_id.course_id.virtual_provider_default or 'bbb'
        service = self.env['virtual.classroom.service']
        url = service.launch_tutor_url(self.occurrence_id, provider, tutor=self.occurrence_id.tutor_id)
        if not url:
            raise UserError('Virtual classroom was created, but no launch URL was returned.')
        return {
            'type': 'ir.actions.act_url',
            'url': url,
            'target': 'new',
        }
