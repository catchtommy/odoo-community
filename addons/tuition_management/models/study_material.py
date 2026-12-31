# -*- coding: utf-8 -*-
"""
Course Study Materials
======================
Files (textbooks, workbooks, notes...) that a student, or the student's parent,
shares with the tutors of one of the student's courses.

Who can do what:
  * the student and the student's parent   → upload / view / edit / delete (portal)
  * the course tutors (primary + supporting) → view / download only (portal)
  * the course coordinator                  → view / edit / delete (backend, ir.rule)
  * Settings administrators                 → everything (backend, ir.rule)
Other students of the same course and other internal staff cannot see them.

The file itself is a ``Binary(attachment=True)`` field, so it is stored in the
Odoo filestore as an ``ir.attachment`` owned by the material record and is
removed together with it.
"""
import base64
import logging
import os
from datetime import timedelta
from urllib.parse import quote as url_quote

import pytz

from odoo import api, fields, models
from odoo.exceptions import ValidationError

from ..services.file_compress import compress_pdf

_logger = logging.getLogger(__name__)

STUDY_MATERIAL_MAX_SIZE_MB = 25
STUDY_MATERIAL_MAX_SIZE = STUDY_MATERIAL_MAX_SIZE_MB * 1024 * 1024
STUDY_MATERIAL_ALLOWED_EXTENSIONS = (
    'pdf', 'doc', 'docx', 'ppt', 'pptx', 'xls', 'xlsx', 'txt', 'epub',
    'jpg', 'jpeg', 'png', 'webp',
)
# Formats the browser may display inline (everything else is downloaded).
STUDY_MATERIAL_INLINE_EXTENSIONS = ('pdf', 'jpg', 'jpeg', 'png', 'webp', 'txt')


class CourseStudyMaterial(models.Model):
    _name = 'course.study.material'
    _description = 'Course Study Material'
    _inherit = ['mail.thread']
    _order = 'create_date desc, id desc'

    name = fields.Char(string='Title', required=True, tracking=True)
    material_type = fields.Selection([
        ('textbook', 'Textbook'),
        ('workbook', 'Workbook'),
        ('notes', 'Notes'),
        ('worksheet', 'Worksheet'),
        ('other', 'Other'),
    ], string='Type', default='textbook', required=True, tracking=True)
    description = fields.Text(string='Description')
    course_id = fields.Many2one(
        'course.master', string='Course', required=True, ondelete='cascade', index=True, tracking=True)
    student_id = fields.Many2one(
        'student.profile', string='Student', required=True, ondelete='cascade', index=True, tracking=True)
    tutor_ids = fields.Many2many(
        related='course_id.tutor_ids', string='Course Tutors', readonly=True)
    coordinator_id = fields.Many2one(
        related='course_id.coordinator_id', string='Coordinator', readonly=True)
    occurrence_id = fields.Many2one(
        'class.schedule.occurrence', string='For Lesson', ondelete='set null', index=True, tracking=True,
        domain="[('course_id', '=', course_id), ('lesson_status', '!=', 'cancelled')]",
        help='Optional: the lesson this material is meant for, so the tutor knows which file to use.')
    allowed_student_ids = fields.Many2many(
        'student.profile', compute='_compute_allowed_student_ids',
        help='Students enrolled in the course (domain helper for the backend form).')

    file = fields.Binary(string='File', attachment=True, required=True)
    file_name = fields.Char(string='File Name', tracking=True)
    file_size = fields.Integer(string='File Size (bytes)', compute='_compute_file_info')
    mimetype = fields.Char(string='Mime Type', compute='_compute_file_info')

    uploaded_by_id = fields.Many2one(
        'res.users', string='Uploaded By', default=lambda self: self.env.user, readonly=True)
    uploaded_by_role = fields.Selection([
        ('student', 'Student'),
        ('parent', 'Parent'),
        ('coordinator', 'Coordinator'),
    ], string='Uploaded As', readonly=True)

    # ──────────────────────────────────────────────
    # COMPUTES
    # ──────────────────────────────────────────────

    def _file_attachments(self):
        """Return {material_id: ir.attachment} for the stored files."""
        if not self.ids:
            return {}
        attachments = self.env['ir.attachment'].sudo().search([
            ('res_model', '=', self._name),
            ('res_field', '=', 'file'),
            ('res_id', 'in', self.ids),
        ])
        return {att.res_id: att for att in attachments}

    @api.depends('course_id')
    def _compute_allowed_student_ids(self):
        for rec in self:
            rec.allowed_student_ids = rec.course_id.sudo().enrollment_ids.mapped('student_id')

    def _compute_file_info(self):
        att_map = self._file_attachments()
        for rec in self:
            att = att_map.get(rec.id)
            rec.file_size = att.file_size if att else 0
            rec.mimetype = att.mimetype if att else False

    def _file_extension(self):
        self.ensure_one()
        return (os.path.splitext(self.file_name or '')[1] or '').lstrip('.').lower()

    def file_size_label(self):
        """Human readable size, e.g. '2.4 MB' (used by the portal templates)."""
        self.ensure_one()
        size = self.file_size or 0
        for unit in ('B', 'KB', 'MB'):
            if size < 1024:
                return '%s %s' % (int(size) if unit == 'B' else round(size, 1), unit)
            size /= 1024.0
        return '%s GB' % round(size, 1)

    def can_display_inline(self):
        self.ensure_one()
        return self._file_extension() in STUDY_MATERIAL_INLINE_EXTENSIONS

    # ──────────────────────────────────────────────
    # VALIDATION
    # ──────────────────────────────────────────────

    @api.model
    def _validate_upload(self, filename, size):
        """Raise ValidationError if the file name/size is not acceptable."""
        ext = (os.path.splitext(filename or '')[1] or '').lstrip('.').lower()
        if not filename or ext not in STUDY_MATERIAL_ALLOWED_EXTENSIONS:
            raise ValidationError(
                'File type not allowed. Allowed types: %s.'
                % ', '.join(STUDY_MATERIAL_ALLOWED_EXTENSIONS))
        if not size:
            raise ValidationError('The uploaded file is empty.')
        if size > STUDY_MATERIAL_MAX_SIZE:
            raise ValidationError(
                'The file is too large. The maximum size is %s MB.' % STUDY_MATERIAL_MAX_SIZE_MB)

    @api.constrains('file', 'file_name')
    def _check_file(self):
        for rec in self:
            data = rec.with_context(bin_size=False).file
            # base64 → decoded byte length without decoding the whole file
            size = 0
            if data:
                raw = data if isinstance(data, bytes) else data.encode()
                size = len(raw) * 3 // 4 - raw[-2:].count(b'=')
            self._validate_upload(rec.file_name, size)

    @api.constrains('course_id', 'occurrence_id')
    def _check_occurrence_course(self):
        for rec in self:
            if rec.occurrence_id and rec.occurrence_id.sudo().course_id != rec.course_id:
                raise ValidationError('The selected lesson does not belong to the course %s.' % rec.course_id.name)

    @api.constrains('course_id', 'student_id')
    def _check_student_enrolled(self):
        Enrollment = self.env['course.enrollment'].sudo()
        for rec in self:
            if not Enrollment.search_count([
                ('course_id', '=', rec.course_id.id),
                ('student_id', '=', rec.student_id.id),
            ]):
                raise ValidationError(
                    '%s is not enrolled in the course %s.' % (rec.student_id.name, rec.course_id.name))

    # ──────────────────────────────────────────────
    # CRUD
    # ──────────────────────────────────────────────

    def _compress_file_vals(self, vals, file_name):
        """Visually lossless compression of an uploaded PDF, in place in
        ``vals`` (see services/file_compress.py). Any other file type, or a
        PDF that doesn't get worthwhile smaller, is stored as uploaded."""
        data = vals.get('file')
        if not data or not (file_name or '').lower().endswith('.pdf'):
            return
        try:
            raw = base64.b64decode(data)
        except (ValueError, TypeError):
            return
        compressed, info = compress_pdf(raw)
        _logger.info('Study material "%s": PDF compression: %s', file_name, info)
        if compressed is not raw:
            vals['file'] = base64.b64encode(compressed)

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if not vals.get('uploaded_by_role') and not self.env.user.share:
                vals['uploaded_by_role'] = 'coordinator'
            self._compress_file_vals(vals, vals.get('file_name'))
        # Portal users must not be auto-subscribed as followers of a record
        # they can only reach through the portal controllers.
        return super(CourseStudyMaterial, self.with_context(mail_create_nosubscribe=True)).create(vals_list)

    def write(self, vals):
        if vals.get('file'):
            vals = dict(vals)
            self._compress_file_vals(vals, vals.get('file_name') or self[:1].file_name)
        return super().write(vals)

    # ──────────────────────────────────────────────
    # BACKEND ACTIONS
    # ──────────────────────────────────────────────

    def action_download(self):
        """Download the file from the backend list (coordinator / admin).
        /web/content checks the user's read access, so the record rules apply."""
        self.ensure_one()
        self.check_access('read')
        return {
            'type': 'ir.actions.act_url',
            'url': '/web/content/%s/%s/file/%s?download=true' % (
                self._name, self.id, url_quote(self.file_name or 'file')),
            'target': 'self',
        }

    # ──────────────────────────────────────────────
    # PORTAL ACCESS
    # ──────────────────────────────────────────────

    def _portal_access_mode(self, user=None):
        """Return 'manage', 'view' or False for a portal user.

        Single source of truth used by every portal controller route:
          * the student or the student's parent → 'manage'
          * a tutor of the course (primary or supporting) → 'view'
        """
        self.ensure_one()
        user = user or self.env.user
        partner = user.partner_id
        if not partner:
            return False
        rec = self.sudo()
        if rec.student_id.partner_id == partner:
            return 'manage'
        if rec.student_id.parent_id and rec.student_id.parent_id.partner_id == partner:
            return 'manage'
        tutors = rec.course_id.tutor_id | rec.course_id.tutor_ids
        if partner in tutors.mapped('partner_id'):
            return 'view'
        return False

    # ──────────────────────────────────────────────
    # LESSON (optional link to a schedule occurrence)
    # ──────────────────────────────────────────────

    @api.model
    def _format_lesson(self, occurrence, tz_name):
        """'Mon, 05 Jan 2027 · 04:30 PM IST' in the given timezone."""
        if not occurrence or not occurrence.start_datetime:
            return ''
        try:
            tz = pytz.timezone(tz_name or 'UTC')
        except pytz.UnknownTimeZoneError:
            tz = pytz.UTC
        local = pytz.UTC.localize(occurrence.start_datetime).astimezone(tz)
        return local.strftime('%a, %d %b %Y · %I:%M %p %Z')

    def lesson_label(self, tz_name=None):
        """Lesson date/time for the portal templates ('' when not linked)."""
        self.ensure_one()
        lesson = self.sudo().occurrence_id
        # A lesson removed by a course pause isn't shown anywhere.
        return self._format_lesson(lesson, tz_name) if lesson.active else ''

    @api.model
    def _lesson_choices(self, course, tz_name, include=None, limit=30):
        """[(occurrence_id, label)] of the course's upcoming lessons (plus
        ``include``, e.g. the lesson already linked when editing)."""
        Occurrence = self.env['class.schedule.occurrence'].sudo()
        lessons = Occurrence.search([
            ('course_id', '=', course.id),
            ('lesson_status', '!=', 'cancelled'),
            # keep a lesson that is running right now selectable
            ('start_datetime', '>=', fields.Datetime.now() - timedelta(hours=3)),
        ], order='start_datetime asc', limit=limit)
        if include and include.sudo().course_id == course:
            lessons = (include.sudo() | lessons).sorted('start_datetime')
        return [(occ.id, self._format_lesson(occ, tz_name)) for occ in lessons]

    @api.model
    def _encode_upload(self, uploaded_file):
        """Read a werkzeug FileStorage, validate it and return (filename, base64 data)."""
        filename = os.path.basename(uploaded_file.filename or '')
        raw = uploaded_file.read()
        self._validate_upload(filename, len(raw))
        return filename, base64.b64encode(raw)
