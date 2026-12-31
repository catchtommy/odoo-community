# -*- coding: utf-8 -*-
from odoo import http


class TuitionStatus(http.Controller):

    @http.route('/tuition/status', auth='public', type='jsonrpc')
    def status(self):
        return {'status': 'ok', 'message': 'Tuition Management API is running'}
