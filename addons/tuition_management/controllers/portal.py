# -*- coding: utf-8 -*-
import pytz
from odoo import http
from odoo.http import request
from odoo.addons.portal.controllers.portal import CustomerPortal
from datetime import timedelta

from .portal_mixin import PortalMixin


class TuitionPortal(CustomerPortal, PortalMixin):
    """Core portal: home counters, dashboard routing, profile, logout."""

    def _prepare_home_portal_values(self, counters):
        values = super()._prepare_home_portal_values(counters)
        partner = request.env.user.partner_id

        student = request.env['student.profile'].sudo().search([('partner_id', '=', partner.id)], limit=1)
        tutor = request.env['tutor.profile'].sudo().search([('partner_id', '=', partner.id)], limit=1)
        parent = request.env['parent.profile'].sudo().search([('partner_id', '=', partner.id)], limit=1)

        if student:
            values['is_student'] = True
            values['student_redirect'] = '/my/courses'
            if 'course_count' in counters:
                values['course_count'] = request.env['course.enrollment'].sudo().search_count([
                    ('student_id', '=', student.id), ('status', '=', 'active'),
                ])
            if 'assignment_count' in counters:
                course_ids = request.env['course.enrollment'].sudo().search([
                    ('student_id', '=', student.id), ('status', '=', 'active'),
                ]).mapped('course_id').ids
                values['assignment_count'] = request.env['course.assignment'].sudo().search_count([
                    ('course_id', 'in', course_ids), ('status', 'in', ['assigned']),
                ])
        if tutor:
            values['is_tutor'] = True
            values['tutor_redirect'] = '/my/tutor/courses'
            if 'tutor_course_count' in counters:
                values['tutor_course_count'] = request.env['course.master'].sudo().search_count([
                    ('tutor_id', '=', tutor.id), ('status', '=', 'active'),
                ])
        if parent:
            values['is_parent'] = True
            if 'child_count' in counters:
                values['child_count'] = len(parent.student_ids)

        return values

    # ──────────────────────────────────────────────
    # DASHBOARD / HOME
    # ──────────────────────────────────────────────

    def _lesson_slot_values(self, slots):
        """Template values for the Previous / Current / Next class card."""
        slot_times = {}
        for lesson in slots.values():
            if lesson:
                slot_times[lesson.id] = '%s – %s' % (
                    self._fmt_dt(lesson.start_datetime, '%a %d %b, %H:%M'),
                    self._fmt_dt(lesson.stop_datetime, '%H:%M %Z') if lesson.stop_datetime else '')
        return {
            'lesson_slots': slots,
            'slot_times': slot_times,
            'previous_rejoinable': request.env['virtual.classroom.service'].lesson_rejoinable(slots['previous']),
        }

    @http.route(['/my', '/my/home', '/my/dashboard'], type='http', auth='user', website=True)
    def home(self, **kw):
        partner = request.env.user.partner_id
        student = self._get_student()
        tutor = self._get_tutor()
        parent = self._get_parent()

        values = {
            'user': request.env.user,
            'is_student': bool(student),
            'is_tutor': bool(tutor),
            'is_parent': bool(parent),
        }

        today = self._tz_today()

        if student:
            enrollments = request.env['course.enrollment'].sudo().search([
                ('student_id', '=', student.id), ('status', '=', 'active')])
            course_ids = enrollments.mapped('course_id').ids
            assignments = request.env['course.assignment'].sudo().search([
                ('course_id', 'in', course_ids), ('status', 'in', ['assigned'])])
            invoices = request.env['account.move'].sudo().search([
                ('partner_id', '=', partner.id),
                ('move_type', '=', 'out_invoice'),
                ('payment_state', '!=', 'paid'),
                ('state', '=', 'posted'),
            ])
            total_sessions = request.env['attendance.record'].sudo().search_count([
                ('student_id', '=', student.id)])
            present_sessions = request.env['attendance.record'].sudo().search_count([
                ('student_id', '=', student.id), ('status', '=', 'present')])
            attendance_rate = ('%d%%' % round(present_sessions * 100 / total_sessions)) if total_sessions else '—'
            # Previous / current / next class across the student's courses
            # (back-to-back classes of different subjects): the student picks
            # which one to join.
            student_slots = request.env['virtual.classroom.service'].student_lesson_slots(course_ids)
            values.update(self._lesson_slot_values(student_slots))
            start_of_week = today - timedelta(days=today.weekday())
            end_of_week = start_of_week + timedelta(days=6)
            week_start_utc, week_end_utc = self._tz_date_bounds(start_of_week, end_of_week)
            week_lesson_count = request.env['class.schedule.occurrence'].sudo().search_count([
                ('course_id', 'in', course_ids),
                ('start_datetime', '>=', week_start_utc),
                ('start_datetime', '<=', week_end_utc),
            ])
            upcoming_sessions = request.env['class.schedule.occurrence'].sudo().search([
                ('course_id', 'in', course_ids),
                ('lesson_status', '=', 'scheduled'),
                *request.env['virtual.classroom.service'].lesson_not_over_domain(),
            ], order='start_datetime asc', limit=15)
            upcoming_sessions = request.env['virtual.classroom.service'].order_lessons_for_now(upcoming_sessions)
            # The running class is always listed first (highlighted), even once
            # attendance has been saved, so it can be joined from here too.
            current_session = student_slots['current']
            upcoming_sessions = (current_session | (upcoming_sessions - current_session))[:5]
            session_times = {}
            for session in upcoming_sessions:
                session_times[session.id] = self._fmt_dt(session.start_datetime, '%a %d %b, %H:%M %Z')
            values.update({
                'student': student,
                'course_count': len(enrollments),
                'pending_assignments': len(assignments),
                'unpaid_invoices': len(invoices),
                'amount_due': sum(invoices.mapped('amount_residual')),
                'attendance_rate': attendance_rate,
                'recent_courses': enrollments[:5],
                'upcoming_assignments': assignments[:5],
                'today': today,
                'week_lesson_count': week_lesson_count,
                'upcoming_sessions': upcoming_sessions,
                'session_times': session_times,
                'current_session_id': current_session.id,
                'starts_soon': request.env['virtual.classroom.service'].lessons_starting_soon(
                    upcoming_sessions | student_slots['next']),
                'join_locked': request.env['virtual.classroom.service'].student_join_locked(
                    upcoming_sessions | student_slots['next']),
                'dashboard_refresh_in': request.env['virtual.classroom.service'].dashboard_refresh_in(
                    upcoming_sessions | student_slots['previous'] | student_slots['current'] | student_slots['next']),
            })
            return request.render('tuition_management.portal_student_dashboard', values)

        if tutor:
            courses = request.env['course.master'].sudo().search([('tutor_id', '=', tutor.id)])
            today_start_utc, today_end_utc = self._tz_date_bounds(today, today)
            today_sessions = request.env['class.schedule.occurrence'].sudo().search_count([
                ('tutor_id', '=', tutor.id),
                ('start_datetime', '>=', today_start_utc),
                ('start_datetime', '<=', today_end_utc),
            ])
            student_ids = request.env['course.enrollment'].sudo().search([
                ('course_id', 'in', courses.ids), ('status', '=', 'active')
            ]).mapped('student_id').ids
            start_of_week = today - timedelta(days=today.weekday())
            end_of_week = start_of_week + timedelta(days=6)
            week_start_utc, week_end_utc = self._tz_date_bounds(start_of_week, end_of_week)
            this_week_lesson_count = request.env['class.schedule.occurrence'].sudo().search_count([
                ('tutor_id', '=', tutor.id),
                ('start_datetime', '>=', week_start_utc),
                ('start_datetime', '<=', week_end_utc),
            ])
            _, next_week_end_utc = self._tz_date_bounds(today + timedelta(days=7), today + timedelta(days=7))
            upcoming_lessons = request.env['class.schedule.occurrence'].sudo().search([
                ('tutor_id', '=', tutor.id),
                *request.env['virtual.classroom.service'].lesson_not_over_domain(),
                ('start_datetime', '<=', next_week_end_utc),
            ], order='start_datetime asc', limit=20)
            # Running / starting-soon classes first, then later ones.
            upcoming_lessons = request.env['virtual.classroom.service'].order_lessons_for_now(upcoming_lessons)
            # Previous / current / next class (home page card). The running
            # class is always listed first (highlighted) so it can be started
            # from the upcoming list too.
            tutor_slots = request.env['virtual.classroom.service'].tutor_lesson_slots(tutor)
            current_lesson = tutor_slots['current']
            upcoming_lessons = (current_lesson | (upcoming_lessons - current_lesson))[:10]
            # Pre-format lesson times in the tutor's timezone for the template
            lesson_times = {}
            for lesson in upcoming_lessons:
                lesson_times[lesson.id] = self._fmt_dt(lesson.start_datetime, '%a %d %b %Y, %H:%M %Z')
            values.update(self._lesson_slot_values(tutor_slots))
            values.update({
                'tutor': tutor,
                'tutor_course_count': len(courses),
                'today_sessions': today_sessions,
                'total_students': len(set(student_ids)),
                'tutor_courses': courses,
                'this_week_lesson_count': this_week_lesson_count,
                'upcoming_lessons': upcoming_lessons,
                'lesson_times': lesson_times,
                'current_lesson_id': current_lesson.id,
                'starts_soon': request.env['virtual.classroom.service'].lessons_starting_soon(
                    upcoming_lessons | tutor_slots['next']),
                'dashboard_refresh_in': request.env['virtual.classroom.service'].dashboard_refresh_in(
                    upcoming_lessons | tutor_slots['previous'] | tutor_slots['current'] | tutor_slots['next']),
                'user_tz': self._get_user_tz(),
            })
            return request.render('tuition_management.portal_tutor_home_dashboard', values)

        if parent:
            child_data = []
            total_enrollments = 0
            all_course_ids = []
            for child in parent.student_ids:
                enrollments = request.env['course.enrollment'].sudo().search([
                    ('student_id', '=', child.id), ('status', '=', 'active')])
                total_enrollments += len(enrollments)
                all_course_ids += enrollments.mapped('course_id').ids
                child_data.append({'student': child, 'enrollments': enrollments})
            child_partners = parent.student_ids.mapped('partner_id').ids
            all_partners = list(set([parent.partner_id.id] + child_partners)) if parent.partner_id else child_partners
            invoices = request.env['account.move'].sudo().search([
                ('partner_id', 'in', all_partners),
                ('move_type', '=', 'out_invoice'),
                ('payment_state', '!=', 'paid'),
                ('state', '=', 'posted'),
            ])
            # Next upcoming session across all children — informational only, no join option for parents.
            next_session = request.env['class.schedule.occurrence'].sudo().search([
                ('course_id', 'in', all_course_ids),
                ('lesson_status', '=', 'scheduled'),
                *request.env['virtual.classroom.service'].lesson_not_over_domain(),
            ], order='start_datetime asc', limit=10)
            next_session = request.env['virtual.classroom.service'].order_lessons_for_now(next_session)[:1]
            next_session_dt_str = (
                self._fmt_dt(next_session.start_datetime, '%a %d %b %Y, %H:%M %Z')
                if next_session else '—'
            )
            next_session_student = None
            if next_session:
                enr = request.env['course.enrollment'].sudo().search([
                    ('course_id', '=', next_session.course_id.id),
                    ('student_id', 'in', parent.student_ids.ids),
                    ('status', '=', 'active'),
                ], limit=1)
                next_session_student = enr.student_id if enr else None
            values.update({
                'child_count': len(parent.student_ids),
                'child_data': child_data,
                'total_enrollments': total_enrollments,
                'unpaid_invoices': len(invoices),
                'amount_due': sum(invoices.mapped('amount_residual')),
                'next_session': next_session,
                'next_session_dt_str': next_session_dt_str,
                'next_session_student': next_session_student,
            })
            return request.render('tuition_management.portal_parent_dashboard', values)

        return super().home(**kw)

    # ──────────────────────────────────────────────
    # LOGOUT
    # ──────────────────────────────────────────────

    @http.route(['/my/logout'], type='http', auth='public', website=True)
    def portal_logout(self, **kw):
        request.session.logout(keep_db=True)
        return request.redirect('/web/login')

    # ──────────────────────────────────────────────
    # PROFILE
    # ──────────────────────────────────────────────

    @http.route(['/my/profile'], type='http', auth='user', website=True)
    def portal_my_profile(self, **kw):
        user = request.env.user
        partner = user.partner_id
        student = self._get_student()
        tutor = self._get_tutor()
        parent = self._get_parent()
        countries = request.env['res.country'].sudo().search([], order='name asc')
        return request.render('tuition_management.portal_user_profile', {
            'user': user,
            'is_student': bool(student),
            'is_tutor': bool(tutor),
            'is_parent': bool(parent),
            'partner': partner,
            'countries': countries,
            'success': kw.get('success'),
            'error': kw.get('error'),
            'page_name': 'settings',
            'csrf_token': request.csrf_token(),
        })

    @http.route(['/my/profile/save'], type='http', auth='user', website=True,
                methods=['POST'], csrf=True)
    def portal_profile_save(self, **kw):
        user = request.env.user
        partner = user.partner_id

        email    = (kw.get('email')    or '').strip()
        phone    = (kw.get('phone')    or '').strip()
        street   = (kw.get('street')   or '').strip()
        street2  = (kw.get('street2')  or '').strip()
        city     = (kw.get('city')     or '').strip()
        zip_code = (kw.get('zip')      or '').strip()
        new_password     = (kw.get('new_password')     or '').strip()
        confirm_password = (kw.get('confirm_password') or '').strip()

        # Build partner update dict from submitted fields
        partner_vals = {}
        if email:
            partner_vals['email'] = email
        if phone:
            partner_vals['phone'] = phone
        partner_vals['street']  = street
        partner_vals['street2'] = street2
        partner_vals['city']    = city
        partner_vals['zip']     = zip_code
        country_id = kw.get('country_id')
        if country_id:
            try:
                partner_vals['country_id'] = int(country_id)
            except (ValueError, TypeError):
                pass
        if partner_vals:
            partner.sudo().write(partner_vals)

        if new_password:
            if len(new_password) < 6:
                return request.redirect('/my/profile?error=Password must be at least 6 characters.')
            if new_password != confirm_password:
                return request.redirect('/my/profile?error=Passwords do not match.')
            try:
                user.sudo().write({'password': new_password})
            except Exception as e:
                return request.redirect(f'/my/profile?error=Failed to update password: {e}')

        return request.redirect('/my/profile?success=1')