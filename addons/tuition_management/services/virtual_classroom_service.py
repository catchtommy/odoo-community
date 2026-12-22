# -*- coding: utf-8 -*-
import logging
from datetime import timedelta
from urllib.parse import urlparse

from odoo import fields, models
from odoo.exceptions import AccessError, UserError

from ..providers import PROVIDERS

_logger = logging.getLogger(__name__)

# Per-occurrence links (Zoom, Google Meet) are revoked this many minutes
# after the lesson's scheduled end time, so a leaked/reused link can't be
# exploited indefinitely. BigBlueButton intentionally reuses one persistent
# link per course and is not subject to this.
EXPIRY_GRACE_MINUTES = 30


class VirtualClassroomService(models.AbstractModel):
    _name = 'virtual.classroom.service'
    _description = 'Virtual Classroom Orchestration Service'

    def _provider(self, provider_code):
        provider_cls = PROVIDERS.get(provider_code)
        if not provider_cls:
            raise UserError('Unsupported classroom provider: %s' % provider_code)
        return provider_cls(self.env)

    def _lock_occurrence(self, occurrence):
        self.env.cr.execute(
            'SELECT id FROM class_schedule_occurrence WHERE id = %s FOR UPDATE',
            [occurrence.id],
        )

    def _is_manager(self):
        return (
            self.env.user.has_group('base.group_system')
            or self.env.user.has_group('base.group_erp_manager')
            or self.env.user.has_group('tuition_management.group_virtual_classroom_manager')
            or self.env.user.has_group('tuition_management.group_tuition_course_edit')
        )

    def _can_start(self, occurrence):
        if self._is_manager():
            return True
        tutor = self.env['tutor.profile'].sudo().search([
            ('partner_id', '=', self.env.user.partner_id.id),
        ], limit=1)
        if not tutor:
            return False
        course = occurrence.course_id
        # Allow the occurrence's assigned tutor, the course primary tutor,
        # or any supporting tutor in the course's tutor_ids M2M.
        return (
            occurrence.tutor_id.id == tutor.id
            or course.tutor_id.id == tutor.id
            or tutor.id in course.tutor_ids.ids
        )

    def _legacy_provider(self, course):
        legacy = course.virtual_class_platform
        return 'bbb' if legacy == 'bigbluebutton' else legacy

    def _selected_provider(self, occurrence, provider_code=False):
        """
        Provider resolution order (single source of truth = course):
        1. Explicitly passed provider_code (only used internally, never from per-session UI)
        2. Course-level virtual_provider_default  ← canonical source
        3. Legacy platform field (migration compatibility)
        4. Fallback: BigBlueButton (system default)
        """
        provider = provider_code or occurrence.course_id.virtual_provider_default
        if not provider:
            provider = self._legacy_provider(occurrence.course_id)
        if provider == 'bigbluebutton':
            provider = 'bbb'
        if not provider or provider not in PROVIDERS:
            provider = 'bbb'
        return provider

    def _ensure_meeting(self, occurrence, provider_code):
        self._lock_occurrence(occurrence)

        existing = occurrence.virtual_meeting_id
        if existing and existing.provider != provider_code and existing.state == 'ready':
            # Auto-reset the existing meeting so the provider can be switched
            existing.sudo().action_mark_cancelled()
            occurrence.sudo().write({'virtual_meeting_id': False})

        if provider_code in ('zoom', 'google_meet'):
            return self._ensure_per_occurrence_meeting(occurrence, provider_code)
        return self._ensure_shared_meeting(occurrence, provider_code)

    def _ensure_per_occurrence_meeting(self, occurrence, provider_code):
        """Zoom and Google Meet get a fresh meeting per occurrence (never
        reused across sessions) so each start picks whichever of the
        configured host accounts is currently free. Only re-used if this
        exact occurrence already has a ready meeting for this provider
        (idempotent against a double click).

        Looks up any existing meeting row for this (occurrence, provider)
        pair — not just occurrence.virtual_meeting_id — and reuses/updates
        it in place when retrying after a failure. occurrence.virtual_meeting_id
        is only ever set on success, so a prior failed attempt leaves a
        'failed' row behind without linking it; blindly creating a new row
        here would collide with the (occurrence_id, provider) unique
        constraint against that leftover row."""
        meeting = self.env['virtual.classroom.meeting'].sudo().search([
            ('occurrence_id', '=', occurrence.id),
            ('provider', '=', provider_code),
        ], limit=1)
        if meeting and meeting.state == 'ready':
            occurrence.sudo().write({'virtual_meeting_id': meeting.id})
            return meeting

        if not meeting:
            meeting = self.env['virtual.classroom.meeting'].sudo().create({
                'occurrence_id': occurrence.id,
                'provider': provider_code,
                'state': 'creating',
            })
        else:
            meeting.write({'state': 'creating', 'error_message': False})
        try:
            vals = self._provider(provider_code).create_or_get_meeting(meeting) or {}
            vals.update({'state': 'ready', 'last_sync_at': fields.Datetime.now()})
            vals.setdefault('expires_at', occurrence.stop_datetime + timedelta(minutes=EXPIRY_GRACE_MINUTES))
            meeting.write(vals)
            occurrence.sudo().write({'virtual_meeting_id': meeting.id})
        except Exception as exc:
            meeting.write({
                'state': 'failed',
                'error_message': str(exc),
                'last_sync_at': fields.Datetime.now(),
            })
            raise
        return meeting

    def _ensure_shared_meeting(self, occurrence, provider_code):
        # One room per course — search at course level, not occurrence level
        meeting = self.env['virtual.classroom.meeting'].sudo().search([
            ('course_id', '=', occurrence.course_id.id),
            ('provider', '=', provider_code),
        ], limit=1)
        if meeting and meeting.state == 'ready' and (meeting.host_url or meeting.moderator_url) and provider_code != 'bbb':
            occurrence.sudo().write({'virtual_meeting_id': meeting.id})
            return meeting

        if not meeting:
            meeting = self.env['virtual.classroom.meeting'].sudo().create({
                'occurrence_id': occurrence.id,
                'provider': provider_code,
                'state': 'creating',
            })
        else:
            # The room is shared by every lesson of the course, but only the
            # occurrence is locked above: lock the room row too, so two Starts
            # at the same time can't each create their own BBB room. Re-read
            # it after waiting, in case the other Start changed it.
            self.env.cr.execute(
                'SELECT id FROM virtual_classroom_meeting WHERE id = %s FOR UPDATE',
                [meeting.id],
            )
            meeting.invalidate_recordset()

        meeting.write({'state': 'creating', 'error_message': False})
        try:
            # The room is shared by the course's lessons: tell the provider
            # which lesson is starting (its length sets the room's limit).
            vals = self._provider(provider_code).create_or_get_meeting(meeting, occurrence=occurrence) or {}
            vals.update({'state': 'ready', 'last_sync_at': fields.Datetime.now()})
            meeting.write(vals)
            # Link meeting to occurrence; provider is resolved from course, not stored on occurrence
            occurrence.sudo().write({'virtual_meeting_id': meeting.id})
        except Exception as exc:
            meeting.write({
                'state': 'failed',
                'error_message': str(exc),
                'last_sync_at': fields.Datetime.now(),
            })
            raise

        return meeting

    def start_meeting(self, occurrence, provider_code=False):
        occurrence.ensure_one()
        if occurrence.lesson_status in ('cancelled', 'completed'):
            raise UserError('You cannot start a cancelled or completed lesson.')
        if not self._can_start(occurrence):
            raise AccessError('You cannot start this class.')

        provider_code = self._selected_provider(occurrence, provider_code)
        return self._ensure_meeting(occurrence, provider_code)

    def expire_meeting(self, meeting):
        meeting.ensure_one()
        try:
            self._provider(meeting.provider).cancel_meeting(meeting)
        except Exception as exc:
            _logger.warning('Failed to revoke external access for meeting %s: %s', meeting.id, exc)
        meeting.write({'state': 'expired'})

    def get_tutor_start_url(self, meeting, tutor=False):
        meeting.ensure_one()
        # Use the logged-in user's name (works for both tutor and admin)
        display_name = tutor.name if tutor else self.env.user.name
        return self._provider(meeting.provider).get_moderator_url(meeting, display_name)

    def _is_local_url(self, url):
        if not url:
            return False
        parsed = urlparse(url)
        return parsed.hostname in ('localhost', '127.0.0.1')

    def _legacy_join_url(self, occurrence):
        # Provider always from course
        provider = occurrence.course_id.virtual_provider_default or self._legacy_provider(occurrence.course_id)
        if provider == 'bigbluebutton':
            provider = 'bbb'
        if provider == 'bbb':
            return False
        url = occurrence.course_id.google_meet_static_url or occurrence.course_id.virtual_class_url
        if self._is_local_url(url):
            raise UserError('The configured classroom URL points to localhost. Use the lesson Join button after the tutor starts the class, or update the course URL.')
        return url

    def get_student_join_url(self, occurrence, student):
        occurrence.ensure_one()
        enrollment = self.env['course.enrollment'].sudo().search([
            ('student_id', '=', student.id),
            ('course_id', '=', occurrence.course_id.id),
            ('status', '=', 'active'),
        ], limit=1)
        if not enrollment:
            raise AccessError('You cannot join this class.')
        if occurrence.lesson_status == 'cancelled':
            raise UserError('This class has been cancelled.')

        provider_code = self._selected_provider(occurrence)
        meeting = occurrence.virtual_meeting_id
        # A previously-created meeting only stays valid if its provider still
        # matches the course's currently selected provider. If the admin has
        # since switched providers (e.g. Zoom -> Google Meet), the occurrence
        # still points at the old, still-"ready" Zoom row until the tutor next
        # starts the class (that's the only place the switch is reconciled) —
        # so without this check the student would be handed a stale Zoom link
        # even though the portal shows the new provider's name.
        if meeting and meeting.provider != provider_code:
            meeting = self.env['virtual.classroom.meeting']
        # Also check course-level meeting (one room per course — any session can reuse it).
        # Zoom and Google Meet meetings are per-occurrence, never shared across
        # sessions, so this fallback must not apply to them — otherwise a
        # student could be handed a different occurrence's join link.
        if not (meeting and meeting.state == 'ready'):
            if provider_code not in ('zoom', 'google_meet'):
                meeting = self.env['virtual.classroom.meeting'].sudo().search([
                    ('course_id', '=', occurrence.course_id.id),
                    ('provider', '=', provider_code),
                    ('state', '=', 'ready'),
                ], limit=1)
            else:
                meeting = self.env['virtual.classroom.meeting']
        if meeting and meeting.state == 'ready':
            display_name = student.name or self.env.user.name
            return self._provider(meeting.provider).get_attendee_url(meeting, display_name)

        legacy_url = self._legacy_join_url(occurrence)
        if legacy_url:
            return legacy_url

        meeting = self._ensure_meeting(occurrence, provider_code)
        display_name = student.name or self.env.user.name
        return self._provider(meeting.provider).get_attendee_url(meeting, display_name)
