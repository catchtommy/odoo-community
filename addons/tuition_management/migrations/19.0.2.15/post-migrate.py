# -*- coding: utf-8 -*-


def migrate(cr, version):
    # virtual.classroom.meeting.zoom_host_email is new. Zoom's create-meeting
    # response (stored in provider_payload) already carries the host's email,
    # so backfill it for existing meetings. zoom_claimed_at is left empty on
    # purpose: old meetings must never hold a host out of the free pool.
    cr.execute("""
        UPDATE virtual_classroom_meeting
           SET zoom_host_email = provider_payload->>'host_email'
         WHERE provider = 'zoom'
           AND zoom_host_email IS NULL
           AND provider_payload->>'host_email' IS NOT NULL
    """)
