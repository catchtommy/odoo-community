# -*- coding: utf-8 -*-
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    """Files students submitted were stored without a link to their submission
    (res_id empty), so in the backend only the student who uploaded them and
    admins could open them. Link them; no file is changed or removed."""
    cr.execute("""
        UPDATE ir_attachment att
           SET res_id = rel.submission_id
          FROM assignment_submission_attachment_rel rel
         WHERE rel.attachment_id = att.id
           AND att.res_model = 'assignment.submission'
           AND COALESCE(att.res_id, 0) = 0
    """)
    _logger.info('Assignment submissions: %s file(s) linked to their submission', cr.rowcount)
