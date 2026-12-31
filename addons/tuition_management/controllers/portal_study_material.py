# -*- coding: utf-8 -*-
"""Portal routes for course study materials.

Students and parents upload / edit / delete the student's materials against a
course enrollment; course tutors may only view / download them. Every route
works in sudo() after an explicit check through
``course.study.material._portal_access_mode`` (or the enrollment ownership
check for uploads), like the other portal controllers of this module.
"""
import logging
from urllib.parse import urlencode

from odoo import http
from odoo.exceptions import AccessError, ValidationError
from odoo.http import request

from .portal_mixin import UPLOAD_ERRORS, PortalMixin

_logger = logging.getLogger(__name__)


class StudyMaterialPortal(http.Controller, PortalMixin):

    # ──────────────────────────────────────────────
    # HELPERS
    # ──────────────────────────────────────────────

    def _resolve_enrollment(self, enrollment_id):
        """Return (enrollment, role) when the current user is the enrolled
        student ('student') or that student's parent ('parent') and the
        enrollment is active; otherwise (None, None)."""
        try:
            enrollment_id = int(enrollment_id)
        except (TypeError, ValueError):
            return None, None
        enrollment = request.env['course.enrollment'].sudo().browse(enrollment_id)
        if not enrollment.exists() or enrollment.status != 'active':
            return None, None
        partner = request.env.user.partner_id
        student = enrollment.student_id
        if student.partner_id == partner:
            return enrollment, 'student'
        if student.parent_id and student.parent_id.partner_id == partner:
            return enrollment, 'parent'
        return None, None

    def _get_material(self, material_id, required_mode='manage'):
        """Return the material if the current user has ``required_mode``
        ('manage' or 'view') on it, else None."""
        material = request.env['course.study.material'].sudo().browse(material_id)
        if not material.exists():
            return None
        mode = material._portal_access_mode(request.env.user)
        if required_mode == 'view' and mode in ('view', 'manage'):
            return material
        if required_mode == 'manage' and mode == 'manage':
            return material
        return None

    def _safe_redirect_url(self, url, default='/my/study-materials'):
        """Only allow redirects back into the portal (no open redirect)."""
        if not url or not url.startswith('/my/') or url.startswith('//') or '\\' in url:
            return default
        return url.split('?', 1)[0]

    def _redirect_with_msg(self, url, msg, error=False):
        params = {'sm_msg': msg}
        if error:
            params['sm_err'] = 1
        return request.redirect('%s?%s' % (url, urlencode(params)))

    def _material_types(self):
        return request.env['course.study.material']._fields['material_type'].selection

    def _clean_vals(self, kw):
        valid_types = dict(self._material_types())
        material_type = kw.get('material_type')
        try:
            occurrence_id = int(kw.get('occurrence_id') or 0) or False
        except (TypeError, ValueError):
            occurrence_id = False
        # The lesson is checked against the material's course by a model constraint.
        return {
            'name': (kw.get('name') or '').strip()[:200],
            'material_type': material_type if material_type in valid_types else 'other',
            'description': (kw.get('description') or '').strip(),
            'occurrence_id': occurrence_id,
        }

    # ──────────────────────────────────────────────
    # OVERVIEW (student: own courses; parent: all children's courses)
    # ──────────────────────────────────────────────

    @http.route(['/my/study-materials'], type='http', auth='user', website=True)
    def portal_study_materials(self, **kw):
        student = self._get_student()
        parent = self._get_parent()
        if not student and not parent:
            return request.redirect('/my')
        students = student | parent.student_ids
        enrollments = request.env['course.enrollment'].sudo().search([
            ('student_id', 'in', students.ids), ('status', '=', 'active'),
        ]).sorted(lambda e: (e.student_id.name or '', e.course_id.name or ''))
        materials = request.env['course.study.material'].sudo().search([
            ('student_id', 'in', students.ids),
            ('course_id', 'in', enrollments.mapped('course_id').ids),
        ])
        user_tz = self._get_user_tz()
        Material = request.env['course.study.material']
        lesson_choices_by_enrollment = [
            (enr, Material._lesson_choices(enr.course_id, user_tz)) for enr in enrollments
        ]
        groups = []
        for enr in enrollments:
            groups.append({
                'enrollment': enr,
                'course': enr.course_id,
                'materials': materials.filtered(
                    lambda m, e=enr: m.course_id == e.course_id and m.student_id == e.student_id),
            })
        try:
            selected_enrollment_id = int(kw.get('enrollment_id') or 0)
        except (TypeError, ValueError):
            selected_enrollment_id = 0
        return request.render('tuition_management.portal_study_materials', {
            'fmt_dt': self._dt_formatter(),
            'user': request.env.user,
            **self._get_role_flags(student=student, parent=parent),
            # A parent sees which child each course belongs to.
            'show_student': bool(parent),
            'enrollments': enrollments,
            'groups': groups,
            'material_count': len(materials),
            'material_types': self._material_types(),
            'selected_enrollment_id': selected_enrollment_id,
            'lesson_choices_by_enrollment': lesson_choices_by_enrollment,
            'user_tz': user_tz,
            'page_name': 'study_materials',
            'page_title': 'Study Materials',
        })

    # ──────────────────────────────────────────────
    # UPLOAD
    # ──────────────────────────────────────────────

    @http.route(['/my/study-materials/upload'], type='http', auth='user',
                website=True, methods=['POST'], csrf=True)
    def portal_study_material_upload(self, enrollment_id=None, **kw):
        back = self._safe_redirect_url(kw.get('redirect'))
        enrollment, role = self._resolve_enrollment(enrollment_id)
        if not enrollment:
            return self._redirect_with_msg(back, 'Please choose one of your active courses.', error=True)

        vals = self._clean_vals(kw)
        uploaded_files, upload_error = self._get_uploads('file')
        if upload_error:
            return self._redirect_with_msg(back, UPLOAD_ERRORS[upload_error], error=True)
        if not uploaded_files:
            return self._redirect_with_msg(back, 'Please choose a file to upload.', error=True)
        Material = request.env['course.study.material'].sudo()
        title = vals['name']
        vals_list = []
        # One material per file. All or nothing: a file that isn't accepted
        # leaves none of the others behind.
        for uploaded_file in uploaded_files:
            try:
                filename, data = Material._encode_upload(uploaded_file)
            except ValidationError as e:
                return self._redirect_with_msg(
                    back, 'Nothing was uploaded. "%s": %s' % (uploaded_file.filename, e.args[0]), error=True)
            name = filename.rsplit('.', 1)[0]
            if title:
                name = title if len(uploaded_files) == 1 else '%s - %s' % (title, name)
            vals_list.append({
                **vals,
                'name': name,
                'course_id': enrollment.course_id.id,
                'student_id': enrollment.student_id.id,
                'file': data,
                'file_name': filename,
                'uploaded_by_id': request.env.user.id,
                'uploaded_by_role': role,
            })
        try:
            with request.env.cr.savepoint():
                Material.create(vals_list)
        except ValidationError as e:
            return self._redirect_with_msg(back, str(e.args[0] if e.args else e), error=True)
        if len(vals_list) == 1:
            return self._redirect_with_msg(back, '"%s" uploaded.' % vals_list[0]['name'])
        return self._redirect_with_msg(back, '%d files uploaded.' % len(vals_list))

    # ──────────────────────────────────────────────
    # EDIT / UPDATE / DELETE
    # ──────────────────────────────────────────────

    @http.route(['/my/study-materials/<int:material_id>/edit'], type='http', auth='user', website=True)
    def portal_study_material_edit(self, material_id, **kw):
        material = self._get_material(material_id, 'manage')
        if not material:
            return request.redirect('/my')
        back = self._safe_redirect_url(kw.get('redirect'))
        return request.render('tuition_management.portal_study_material_edit', {
            'user': request.env.user,
            **self._get_role_flags(),
            'material': material,
            'material_types': self._material_types(),
            'lesson_choices': material._lesson_choices(
                material.course_id, self._get_user_tz(), include=material.occurrence_id),
            'back_url': back,
            'page_name': 'study_materials',
            'page_title': 'Edit Study Material',
        })

    @http.route(['/my/study-materials/<int:material_id>/update'], type='http', auth='user',
                website=True, methods=['POST'], csrf=True)
    def portal_study_material_update(self, material_id, **kw):
        material = self._get_material(material_id, 'manage')
        if not material:
            return request.redirect('/my')
        back = self._safe_redirect_url(kw.get('redirect'))
        edit_url = '/my/study-materials/%d/edit' % material.id
        vals = self._clean_vals(kw)
        if not vals['name']:
            return self._redirect_with_msg(edit_url, 'The title is required.', error=True)
        upload_error = self._get_uploads('file')[1]
        if upload_error:
            return self._redirect_with_msg(edit_url, UPLOAD_ERRORS[upload_error], error=True)
        uploaded_file = kw.get('file')
        try:
            if uploaded_file and getattr(uploaded_file, 'filename', None):
                filename, data = material._encode_upload(uploaded_file)
                vals.update({'file': data, 'file_name': filename})
            material.write(vals)
        except ValidationError as e:
            return self._redirect_with_msg(edit_url, str(e.args[0] if e.args else e), error=True)
        return self._redirect_with_msg(back, '"%s" updated.' % material.name)

    @http.route(['/my/study-materials/<int:material_id>/delete'], type='http', auth='user',
                website=True, methods=['POST'], csrf=True)
    def portal_study_material_delete(self, material_id, **kw):
        material = self._get_material(material_id, 'manage')
        if not material:
            return request.redirect('/my')
        back = self._safe_redirect_url(kw.get('redirect'))
        name = material.name
        material.unlink()
        return self._redirect_with_msg(back, '"%s" deleted.' % name)

    # ──────────────────────────────────────────────
    # DOWNLOAD / VIEW
    # ──────────────────────────────────────────────

    @http.route(['/my/study-materials/<int:material_id>/download'], type='http', auth='user')
    def portal_study_material_download(self, material_id, inline=None, **kw):
        material = self._get_material(material_id, 'view')
        if not material:
            # Internal users (coordinator / admin) go through the ACL + record rules.
            user = request.env.user
            candidate = request.env['course.study.material'].browse(material_id)
            if user.share or not candidate.exists():
                raise request.not_found()
            try:
                candidate.check_access('read')
            except AccessError:
                raise request.not_found()
            material = candidate.sudo()
        as_attachment = not (inline and material.can_display_inline())
        stream = request.env['ir.binary']._get_stream_from(
            material, 'file', filename=material.file_name or material.name)
        return stream.get_response(as_attachment=as_attachment)
