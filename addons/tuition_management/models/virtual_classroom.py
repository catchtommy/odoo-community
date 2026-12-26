# -*- coding: utf-8 -*-
import logging

from odoo import api, fields, models
from odoo.exceptions import UserError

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

    # BBB lesson recordings. One BBB row is the course's shared room, so its
    # recordings are the course's lessons that were auto-recorded inside the
    # "Recording availability (days)" window. Database only — no BBB call.
    recording_lesson_ids = fields.Many2many(
        'class.schedule.occurrence',
        string='Lesson Recordings',
        compute='_compute_recording_lesson_ids',
        groups='tuition_management.group_tuition_recording_view,base.group_system',
    )
    recording_lesson_count = fields.Integer(
        string='Recorded Lessons',
        compute='_compute_recording_lesson_ids',
        groups='tuition_management.group_tuition_recording_view,base.group_system',
    )

    _uniq_occurrence_provider = models.Constraint(
        'unique(occurrence_id, provider)',
        'A meeting already exists for this lesson and provider.',
    )

    def _recording_lessons_domain(self):
        self.ensure_one()
        return [
            ('course_id', '=', self.course_id.id),
            ('recording_in_retention', '=', True),
        ]

    @api.depends('course_id', 'provider')
    def _compute_recording_lesson_ids(self):
        Occurrence = self.env['class.schedule.occurrence'].sudo()
        for meeting in self:
            lessons = Occurrence
            if meeting.provider == 'bbb' and meeting.course_id:
                lessons = Occurrence.search(
                    meeting._recording_lessons_domain(), order='recording_started_at desc')
            meeting.recording_lesson_ids = lessons
            meeting.recording_lesson_count = len(lessons)

    def action_open_lesson_recordings(self):
        """List this BBB room's recorded lessons, with Watch Recording and
        an editable Recording Viewers column."""
        self.ensure_one()
        require_permission(self.env.user, 'recording_view')
        if self.provider != 'bbb':
            raise UserError('Lesson recordings are only made for BigBlueButton classes.')
        return {
            'type': 'ir.actions.act_window',
            'name': 'Lesson Recordings — %s' % (self.course_id.display_name or ''),
            'res_model': 'class.schedule.occurrence',
            'view_mode': 'list',
            'views': [(self.env.ref('tuition_management.view_occurrence_recording_list').id, 'list')],
            'domain': self._recording_lessons_domain(),
            'context': {'create': False, 'delete': False},
        }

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


class VirtualClassroomRecording(models.Model):
    """A BigBlueButton recording of one lesson, found on demand (when someone
    clicks Watch) — never by scanning the BBB server. The BBB server deletes
    recordings on its own schedule, so a row is only a pointer: the playback
    URL is checked with BBB again before anyone is sent to it, and a row BBB
    no longer has is marked 'deleted' and hidden."""
    _name = 'virtual.classroom.recording'
    _description = 'Lesson Recording'
    _order = 'start_time desc, id desc'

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
        meeting = service.start_meeting(self.occurrence_id, provider)
        url = service.get_tutor_start_url(meeting, self.occurrence_id.tutor_id)
        if not url:
            raise UserError('Virtual classroom was created, but no launch URL was returned.')
        return {
            'type': 'ir.actions.act_url',
            'url': url,
            'target': 'new',
        }
