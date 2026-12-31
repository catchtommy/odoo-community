# -*- coding: utf-8 -*-
import pytz
from datetime import datetime, timedelta
from odoo.http import request

# Annotating assignment files in the browser is switched off for now, for
# students and tutors: every annotated submission stores another full copy of
# the file. Files open directly in the browser or are downloaded, and students
# upload their completed work instead. Set to True to bring the annotate and
# preview pages and their buttons back.
ANNOTATION_ENABLED = False

# The "Virtual Classroom Settings" box on the tutor's course page is hidden:
# saving it is refused, because changing a course needs the "Edit Courses"
# permission. Staff change the provider on the course itself. Before setting
# this to True, let tutors save the provider (and the Google Meet link, which
# the save route ignores).
TUTOR_PROVIDER_CHANGE_ENABLED = False

# Most a user may send in one upload, all files together. The page checks it
# too: MAX_TOTAL_MB in static/src/js/portal_multi_upload.js.
UPLOAD_MAX_TOTAL_MB = 20
UPLOAD_ERRORS = {
    'too_large': 'Your files are larger than %s MB in total, so nothing was saved. '
                 'Please remove or reduce some files and try again.' % UPLOAD_MAX_TOTAL_MB,
    'empty_file': 'One of your files is empty (0 KB), so nothing was saved. '
                  'Please check the file and try again.',
}


class PortalMixin:
    """Shared helper methods for all portal controllers."""

    def _get_uploads(self, *fields):
        """Return (files, error) for all files sent in ``fields``. ``error`` is
        '', or the UPLOAD_ERRORS key saying why none of them may be saved."""
        files = [f for field in fields
                 for f in request.httprequest.files.getlist(field) if f.filename]
        sizes = []
        for file in files:
            sizes.append(file.seek(0, 2))
            file.seek(0)
        if sum(sizes) > UPLOAD_MAX_TOTAL_MB * 1024 * 1024:
            return files, 'too_large'
        if not all(sizes):
            return files, 'empty_file'
        return files, ''

    def _upload_error_message(self):
        """Message for the ?upload_error=<key> a refused upload redirects with."""
        return UPLOAD_ERRORS.get(request.params.get('upload_error'), '')

    def _get_student(self):
        return request.env['student.profile'].sudo().search(
            [('partner_id', '=', request.env.user.partner_id.id)], limit=1)

    def _get_tutor(self):
        return request.env['tutor.profile'].sudo().search(
            [('partner_id', '=', request.env.user.partner_id.id)], limit=1)

    def _get_parent(self):
        return request.env['parent.profile'].sudo().search(
            [('partner_id', '=', request.env.user.partner_id.id)], limit=1)

    def _get_role_flags(self, student=None, tutor=None, parent=None):
        return {
            'is_student': bool(student if student is not None else self._get_student()),
            'is_tutor':   bool(tutor   if tutor   is not None else self._get_tutor()),
            'is_parent':  bool(parent  if parent  is not None else self._get_parent()),
        }

    def _get_user_tz(self):
        """
        Return the user's timezone string.
        Priority: profile timezone field (Users → <role> → Timezone)
                  → Odoo system user tz → UTC.
        """
        profile = self._get_student() or self._get_tutor() or self._get_parent()
        if profile and hasattr(profile, 'timezone') and profile.timezone:
            return profile.timezone
        if request.env.user.tz:
            return request.env.user.tz
        return 'UTC'

    def _user_pytz(self):
        """Return a pytz timezone object for the current user."""
        try:
            return pytz.timezone(self._get_user_tz())
        except Exception:
            return pytz.UTC

    def _tz_today(self):
        """Return today's date object in the user's timezone."""
        return datetime.now(self._user_pytz()).date()

    def _tz_week_bounds(self, week_offset=0):
        """
        Return (start_utc, end_utc, monday_local, sunday_local, week_label).
        Day boundaries are Mon 00:00 → Sun 23:59:59 in the user's timezone,
        then converted to naive UTC for Odoo ORM queries.
        """
        user_tz = self._user_pytz()
        local_today = datetime.now(user_tz).date()
        monday = local_today - timedelta(days=local_today.weekday()) + timedelta(weeks=week_offset)
        sunday = monday + timedelta(days=6)

        start_utc = (user_tz.localize(datetime(monday.year, monday.month, monday.day, 0, 0, 0))
                     .astimezone(pytz.UTC).replace(tzinfo=None))
        end_utc   = (user_tz.localize(datetime(sunday.year, sunday.month, sunday.day, 23, 59, 59))
                     .astimezone(pytz.UTC).replace(tzinfo=None))

        week_label = '%s — %s' % (monday.strftime('%d %b'), sunday.strftime('%d %b %Y'))
        if week_offset == 0:
            week_label = 'This Week (%s)' % week_label

        return start_utc, end_utc, monday, sunday, week_label

    def _tz_month_bounds(self, month_offset=0):
        """
        Return (start_utc, end_utc, first_day_local, last_day_local, month_label)
        for the calendar month `month_offset` months from the current one,
        with 00:00/23:59:59 boundaries in the user's timezone.
        """
        user_tz = self._user_pytz()
        local_today = datetime.now(user_tz).date()
        month_index = local_today.month - 1 + month_offset
        year = local_today.year + month_index // 12
        month = month_index % 12 + 1
        first_day = local_today.replace(year=year, month=month, day=1)
        if month == 12:
            next_month_first = first_day.replace(year=year + 1, month=1, day=1)
        else:
            next_month_first = first_day.replace(month=month + 1, day=1)
        last_day = next_month_first - timedelta(days=1)

        start_utc = (user_tz.localize(datetime(first_day.year, first_day.month, first_day.day, 0, 0, 0))
                     .astimezone(pytz.UTC).replace(tzinfo=None))
        end_utc   = (user_tz.localize(datetime(last_day.year, last_day.month, last_day.day, 23, 59, 59))
                     .astimezone(pytz.UTC).replace(tzinfo=None))

        month_label = first_day.strftime('%B %Y')
        if month_offset == 0:
            month_label = 'This Month (%s)' % month_label

        return start_utc, end_utc, first_day, last_day, month_label

    def _tz_date_bounds(self, start_date, end_date):
        """
        Return (start_utc, end_utc) as naive UTC datetimes for an arbitrary
        date range with 00:00/23:59:59 boundaries in the user's timezone.
        """
        user_tz = self._user_pytz()
        start_utc = (user_tz.localize(datetime(start_date.year, start_date.month, start_date.day, 0, 0, 0))
                     .astimezone(pytz.UTC).replace(tzinfo=None))
        end_utc   = (user_tz.localize(datetime(end_date.year, end_date.month, end_date.day, 23, 59, 59))
                     .astimezone(pytz.UTC).replace(tzinfo=None))
        return start_utc, end_utc

    def _to_user_tz(self, dt):
        """Convert a naive UTC datetime to the user's timezone."""
        if not dt:
            return dt
        utc_dt = pytz.UTC.localize(dt) if dt.tzinfo is None else dt
        return utc_dt.astimezone(self._user_pytz())

    def _dt_formatter(self):
        """``fmt_dt(datetime, format)`` for the templates: a stored (UTC) datetime
        as text in the user's timezone. Never call strftime on one directly in a
        portal template. The timezone is looked up once, so it is fine in loops."""
        user_tz = self._user_pytz()

        def fmt_dt(dt, fmt='%d %b %Y'):
            return pytz.UTC.localize(dt).astimezone(user_tz).strftime(fmt) if dt else '—'
        return fmt_dt

    def _fmt_dt(self, dt, fmt='%a %d %b %Y, %H:%M %Z'):
        """Convert UTC datetime to user timezone and return a formatted string."""
        local = self._to_user_tz(dt)
        if not local:
            return '—'
        return local.strftime(fmt)
