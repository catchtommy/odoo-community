# -*- coding: utf-8 -*-
import pytz

from odoo import api, fields, models
from odoo.exceptions import UserError, ValidationError
from .tz_utils import COMMON_TIMEZONES, DEFAULT_TIMEZONE, get_tz_selection
from .user_permission import require_permission


class TutorSubjectRate(models.Model):
    _name = 'tutor.subject.rate'
    _description = 'Tutor Subject Rate'
    _order = 'tutor_id, category_id, subject_id, effective_from desc'

    tutor_id = fields.Many2one('tutor.profile', string='Tutor', required=True, ondelete='cascade')
    category_id = fields.Many2one('subject.category', string='Category', required=True)
    subject_id = fields.Many2one(
        'subject.master',
        string='Subject',
        required=True,
        domain="[('category_id', '=', category_id)]",
    )
    standard_hourly_rate = fields.Float(string='Standard Hourly Rate', required=True)
    demo_rate_type = fields.Selection([
        ('percentage', 'Percentage'),
        ('custom', 'Custom'),
    ], string='Demo Rate Type', required=True, default='percentage')
    demo_percentage = fields.Float(string='Demo Percentage')
    demo_hourly_rate = fields.Float(string='Demo Hourly Rate')
    effective_from = fields.Date(string='Effective From', required=True, default=fields.Date.context_today)
    effective_to = fields.Date(string='Effective To')
    active_flag = fields.Boolean(string='Active', default=True)
    # Defaults to the tutor's company currency when the rate is created, and
    # is then kept (never recomputed): if the tutor later moves company the
    # amount is not silently relabelled in another currency. Payroll refuses
    # a rate whose currency differs from the run's; correct it here.
    currency_id = fields.Many2one(
        'res.currency', string='Currency', compute='_compute_currency_id',
        store=True, readonly=False, precompute=True, required=True)

    @api.depends('tutor_id')
    def _compute_currency_id(self):
        # Only unsaved rates follow the tutor (e.g. while picking the tutor
        # in the form); a saved rate keeps its currency.
        for rec in self.filtered(lambda r: not r.currency_id or not r._origin.id):
            rec.currency_id = rec.tutor_id.company_id.currency_id or self.env.company.currency_id

    @api.onchange('category_id')
    def _onchange_category_id(self):
        self.subject_id = False
        return {'domain': {'subject_id': [('category_id', '=', self.category_id.id)] if self.category_id else []}}

    @api.constrains(
        'tutor_id', 'category_id', 'subject_id', 'standard_hourly_rate',
        'demo_rate_type', 'demo_percentage', 'demo_hourly_rate',
        'effective_from', 'effective_to', 'active_flag',
    )
    def _check_rate_rules(self):
        for rec in self:
            if rec.tutor_id and rec.tutor_id.employment_type == 'permanent':
                raise ValidationError(
                    f'Tutor "{rec.tutor_id.name}" is on Permanent (Fixed Payroll) employment. '
                    f'Use the Fixed Pricing Matrix instead of an hourly Subject Rate.'
                )
            if rec.standard_hourly_rate < 0:
                raise ValidationError("Standard hourly rate must be 0 or greater than zero.")
            if rec.subject_id and rec.category_id and rec.subject_id.category_id != rec.category_id:
                raise ValidationError("Subject must belong to the selected category.")
            # Validate that the subject and category are assigned to the tutor profile
            if rec.tutor_id and rec.subject_id:
                allowed_subjects = rec.tutor_id.subject_ids
                if allowed_subjects and rec.subject_id not in allowed_subjects:
                    raise ValidationError(
                        f'Subject "{rec.subject_id.name}" is not assigned to tutor '
                        f'"{rec.tutor_id.name}". Please add this subject to the tutor\'s '
                        f'profile (Subjects field) before adding a pricing rate for it.'
                    )
            if rec.tutor_id and rec.category_id:
                allowed_subjects = rec.tutor_id.subject_ids
                if allowed_subjects:
                    allowed_categories = allowed_subjects.mapped('category_id')
                    if rec.category_id not in allowed_categories:
                        raise ValidationError(
                            f'Category "{rec.category_id.name}" is not associated with any subject '
                            f'assigned to tutor "{rec.tutor_id.name}". Please add a subject in '
                            f'this category to the tutor\'s profile first.'
                        )
            if rec.effective_to and rec.effective_to < rec.effective_from:
                raise ValidationError("Effective To must be on or after Effective From.")
            if rec.demo_rate_type == 'percentage':
                if rec.demo_percentage and (rec.demo_percentage < 0 or rec.demo_percentage > 100):
                    raise ValidationError("Demo percentage must be between 0 and 100.")
            if rec.demo_rate_type == 'custom':
                if rec.demo_hourly_rate < 0:
                    raise ValidationError("Demo hourly rate must be 0 or greater than zero for custom demo rates.")  
            if rec.active_flag:
                overlap_domain = [
                    ('id', '!=', rec.id),
                    ('tutor_id', '=', rec.tutor_id.id),
                    ('category_id', '=', rec.category_id.id),
                    ('subject_id', '=', rec.subject_id.id),
                    ('active_flag', '=', True),
                    ('effective_from', '<=', rec.effective_to or fields.Date.to_date('9999-12-31')),
                    '|',
                    ('effective_to', '=', False),
                    ('effective_to', '>=', rec.effective_from),
                ]
                if self.search_count(overlap_domain):
                    raise ValidationError(
                        "An active tutor/category/subject rate already exists for an overlapping date range."
                    )


class TutorFixedRate(models.Model):
    _name = 'tutor.fixed.rate'
    _description = 'Tutor Fixed Pricing Matrix'
    _order = 'tutor_id, effective_from desc'

    tutor_id = fields.Many2one('tutor.profile', string='Tutor', required=True, ondelete='cascade')
    fixed_amount = fields.Float(string='Fixed Amount', required=True)
    pay_frequency = fields.Selection([
        ('weekly', 'Weekly'),
        ('monthly', 'Monthly'),
        ('term', 'Term'),
    ], string='Pay Frequency', required=True, default='monthly')
    effective_from = fields.Date(string='Effective From', required=True, default=fields.Date.context_today)
    effective_to = fields.Date(string='Effective To')
    active_flag = fields.Boolean(string='Active', default=True)
    # Defaults to the tutor's company currency when the rate is created, and
    # is then kept (never recomputed): if the tutor later moves company the
    # amount is not silently relabelled in another currency. Payroll refuses
    # a rate whose currency differs from the run's; correct it here.
    currency_id = fields.Many2one(
        'res.currency', string='Currency', compute='_compute_currency_id',
        store=True, readonly=False, precompute=True, required=True)

    @api.depends('tutor_id')
    def _compute_currency_id(self):
        # Only unsaved rates follow the tutor (e.g. while picking the tutor
        # in the form); a saved rate keeps its currency.
        for rec in self.filtered(lambda r: not r.currency_id or not r._origin.id):
            rec.currency_id = rec.tutor_id.company_id.currency_id or self.env.company.currency_id

    @api.constrains(
        'tutor_id', 'fixed_amount', 'effective_from', 'effective_to', 'active_flag',
    )
    def _check_fixed_rate_rules(self):
        for rec in self:
            if rec.tutor_id and rec.tutor_id.employment_type != 'permanent':
                raise ValidationError(
                    f'Tutor "{rec.tutor_id.name}" is not on Permanent (Fixed Payroll) employment. '
                    f'Use the hourly Tutor Pricing Matrix instead of a Fixed Rate.'
                )
            if rec.fixed_amount < 0:
                raise ValidationError("Fixed amount must be 0 or greater than zero.")
            if rec.effective_to and rec.effective_to < rec.effective_from:
                raise ValidationError("Effective To must be on or after Effective From.")
            if rec.active_flag:
                overlap_domain = [
                    ('id', '!=', rec.id),
                    ('tutor_id', '=', rec.tutor_id.id),
                    ('active_flag', '=', True),
                    ('effective_from', '<=', rec.effective_to or fields.Date.to_date('9999-12-31')),
                    '|',
                    ('effective_to', '=', False),
                    ('effective_to', '>=', rec.effective_from),
                ]
                if self.search_count(overlap_domain):
                    raise ValidationError(
                        "An active fixed rate already exists for this tutor for an overlapping date range."
                    )


class CourseMasterTutorPricing(models.Model):
    _inherit = 'course.master'

    category_id = fields.Many2one('subject.category', string='Category')
    eligible_tutor_ids = fields.Many2many(
        'tutor.profile',
        string='Eligible Tutors',
        compute='_compute_eligible_tutors',
        store=False,
    )

    @api.onchange('category_id')
    def _onchange_category_id(self):
        self.subject_id = False
        self.tutor_id = False
        return {'domain': {'subject_id': [('category_id', '=', self.category_id.id)] if self.category_id else []}}

    @api.onchange('subject_id')
    def _onchange_subject_id_category(self):
        if self.subject_id and not self.category_id:
            self.category_id = self.subject_id.category_id
        self.tutor_id = False

    @api.depends('category_id', 'subject_id', 'start_date')
    def _compute_eligible_tutors(self):
        tutor_model = self.env['tutor.profile']
        for rec in self:
            rec.eligible_tutor_ids = tutor_model.get_eligible_tutors(
                rec.category_id,
                rec.subject_id,
                rec.start_date or fields.Date.today(),
            ) if rec.category_id and rec.subject_id else tutor_model.browse()

    @api.onchange('category_id', 'subject_id', 'eligible_tutor_ids')
    def _onchange_tutor_domain(self):
        tutor_ids = self.eligible_tutor_ids.ids
        return {'domain': {'tutor_id': [('id', 'in', tutor_ids)] if tutor_ids else []}}

    @api.constrains('category_id', 'subject_id', 'tutor_id', 'start_date')
    def _check_tutor_matches_course_matrix(self):
        for rec in self.filtered(lambda c: c.category_id and c.subject_id):
            if rec.subject_id.category_id != rec.category_id:
                raise ValidationError("Course subject must belong to the selected category.")
        for rec in self.filtered(lambda c: c.subject_id and c.tutor_id):
            if rec.subject_id not in rec.tutor_id.subject_ids:
                raise ValidationError("Selected tutor is not configured for this course subject.")

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('subject_id') and not vals.get('category_id'):
                subject = self.env['subject.master'].browse(vals['subject_id'])
                vals['category_id'] = subject.category_id.id if subject.category_id else False
        return super().create(vals_list)

    def write(self, vals):
        if vals.get('subject_id') and not vals.get('category_id'):
            subject = self.env['subject.master'].browse(vals['subject_id'])
            vals = dict(vals, category_id=subject.category_id.id if subject.category_id else False)
        return super().write(vals)


class ClassScheduleOccurrenceTutorPayment(models.Model):
    _inherit = 'class.schedule.occurrence'

    tutor_rate_used = fields.Float(string='Tutor Rate Used', readonly=True, copy=False)
    payable_hours = fields.Float(string='Payable Hours', readonly=True, copy=False)
    tutor_calculated_amount = fields.Float(string='Tutor Calculated Amount', readonly=True, copy=False)
    tutor_payment_line_id = fields.Many2one(
        'tutor.payment.line',
        string='Tutor Payment Line',
        readonly=True,
        copy=False,
        ondelete='set null',
    )
    tutor_payment_status = fields.Selection([
        ('draft', 'Draft'),
        ('approved', 'Approved'),
        ('paid', 'Paid'),
        ('rejected', 'Rejected'),
    ], string='Tutor Payment Status', readonly=True, copy=False)
    exclude_from_payroll = fields.Boolean(
        string='Exclude from Tutor Payroll',
        default=False,
        copy=False,
        help='If checked, this lesson will be excluded from tutor payroll generation. '
             'Only internal users can set this flag.',
    )

    def _check_not_in_payroll_run(self):
        """A lesson's time is what payroll pays for, so it can't change once
        the lesson is on a payroll line (any run status)."""
        lines = self.env['tutor.payment.line'].sudo().search([('lesson_id', 'in', self.ids)])
        if not lines:
            return
        line = lines[0]
        raise UserError(
            "Lesson %s is in tutor payroll run %s (%s), so its time can't be changed. "
            "Delete or regenerate the draft/preview run first; approved or paid runs "
            "can't be changed."
            % (line.lesson_id.display_name, line.payment_run_id.name,
               dict(line.payment_run_id._fields['run_status'].selection).get(
                   line.payment_run_id.run_status, line.payment_run_id.run_status)))

    def write(self, vals):
        time_fields = [f for f in ('start_datetime', 'stop_datetime') if f in vals]
        if time_fields:
            changed = self.filtered(lambda r: any(
                r[f] != fields.Datetime.to_datetime(vals[f]) for f in time_fields))
            changed._check_not_in_payroll_run()
        return super().write(vals)


class TutorPaymentEngine(models.AbstractModel):
    _name = 'tutor.payment.engine'
    _description = 'Tutor Payment Calculation Engine'

    @api.model
    def resolve_tutor_rate(self, tutor, category, subject, is_demo=False, lesson_date=None):
        lesson_date = fields.Date.to_date(lesson_date) if lesson_date else fields.Date.today()
        rate = self.env['tutor.subject.rate'].search([
            ('tutor_id', '=', tutor.id),
            ('category_id', '=', category.id),
            ('subject_id', '=', subject.id),
            ('active_flag', '=', True),
            ('effective_from', '<=', lesson_date),
            '|', ('effective_to', '=', False), ('effective_to', '>=', lesson_date),
        ], order='effective_from desc, id desc', limit=1)
        if not rate:
            raise UserError(
                "No tutor rate is configured for %s / %s / %s on %s."
                % (tutor.display_name, category.display_name, subject.display_name, lesson_date)
            )
        if not is_demo:
            return rate, rate.standard_hourly_rate
        if rate.demo_rate_type == 'percentage':
            return rate, rate.standard_hourly_rate * (rate.demo_percentage / 100.0)
        return rate, rate.demo_hourly_rate

    @api.model
    def rate_currency_mismatch(self, tutor, currency, rate):
        """A tutor must not be paid from a rate in another currency than the
        run's (no conversion is done), e.g. after the tutor moved company.
        Return a description of the mismatch, or False."""
        if rate.currency_id and rate.currency_id != currency:
            return "%s: rate in %s, run pays in %s" % (
                tutor.display_name, rate.currency_id.name, currency.name)
        return False

    @api.model
    def resolveTutorRate(self, tutor, category, subject, isDemo=False, lessonDate=None):
        return self.resolve_tutor_rate(tutor, category, subject, isDemo, lessonDate)

    @api.model
    def resolve_tutor_fixed_rate(self, tutor, on_date=None):
        on_date = fields.Date.to_date(on_date) if on_date else fields.Date.today()
        rate = self.env['tutor.fixed.rate'].search([
            ('tutor_id', '=', tutor.id),
            ('active_flag', '=', True),
            ('effective_from', '<=', on_date),
            '|', ('effective_to', '=', False), ('effective_to', '>=', on_date),
        ], order='effective_from desc, id desc', limit=1)
        if not rate:
            raise UserError(
                "No fixed pay rate is configured for %s on %s." % (tutor.display_name, on_date)
            )
        return rate, rate.fixed_amount

    @api.model
    def get_lesson_hours(self, lesson):
        start = lesson.start_datetime
        stop = lesson.stop_datetime or getattr(lesson, 'end_datetime', False)
        if not start or not stop or stop <= start:
            return 0.0
        return (stop - start).total_seconds() / 3600.0

    @api.model
    def calculate_lesson_payment(self, lesson, rate_date=None):
        course = lesson.course_id
        category = course.category_id or course.subject_id.category_id
        if not lesson.tutor_id or not course or not category or not course.subject_id:
            raise UserError("Lesson %s is missing tutor, category, or subject for payroll." % lesson.display_name)
        rate_record, hourly_rate = self.resolve_tutor_rate(
            lesson.tutor_id,
            category,
            course.subject_id,
            lesson.is_demo,
            rate_date or (lesson.start_datetime.date() if lesson.start_datetime else fields.Date.today()),
        )
        hours = self.get_lesson_hours(lesson)
        if hours <= 0:
            raise UserError("Lesson %s has no payable duration." % lesson.display_name)
        return {
            'rate_record': rate_record,
            'category': category,
            'subject': course.subject_id,
            'hours': hours,
            'rate_used': hourly_rate,
            'amount': hours * hourly_rate,
        }


class TutorPaymentRun(models.Model):
    _name = 'tutor.payment.run'
    _description = 'Tutor Payroll Run'
    _inherit = ['mail.thread', 'mail.activity.mixin']
    _order = 'payment_period_from desc, id desc'

    name = fields.Char(string='Reference', required=True, copy=False, readonly=True, default='New')
    payment_period_from = fields.Date(string='Period From', required=True, tracking=True)
    payment_period_to = fields.Date(string='Period To', required=True, tracking=True)
    payment_timezone = fields.Selection(
        selection=get_tz_selection,
        string='Timezone',
        required=True,
        tracking=True,
        default=lambda self: self._default_payment_timezone(),
        help='Period dates are measured in this timezone. Use the same timezone for '
             'consecutive runs: changing it can leave lessons near the boundary out of both runs.',
    )
    run_status = fields.Selection([
        ('draft', 'Draft'),
        ('preview', 'Preview'),
        ('approved', 'Approved'),
        ('paid', 'Paid'),
    ], string='Status', default='draft', required=True, tracking=True)
    summary_ids = fields.One2many('tutor.payment.summary', 'payment_run_id', string='Tutor Summaries')
    line_ids = fields.One2many('tutor.payment.line', 'payment_run_id', string='Payment Lines')
    total_tutors = fields.Integer(string='Total Tutors', compute='_compute_totals', store=True)
    total_hours = fields.Float(string='Total Hours', compute='_compute_totals', store=True)
    total_gross_pay = fields.Float(string='Total Gross Pay', compute='_compute_totals', store=True)
    created_by = fields.Many2one('res.users', string='Created By', default=lambda self: self.env.user, readonly=True)
    created_date = fields.Datetime(string='Created Date', default=fields.Datetime.now, readonly=True)
    company_id = fields.Many2one(
        'res.company',
        string='Company',
        required=True,
        tracking=True,
        default=lambda self: self.env.company,
        help="Only tutors of this company are included, and the run is paid in its currency.",
    )
    # The currency the run is paid in: taken from the company when the
    # company is set, then kept, so a later change of the company's currency
    # doesn't relabel past runs (the company is locked once approved).
    currency_id = fields.Many2one(
        'res.currency', string='Currency', compute='_compute_currency_id',
        store=True, readonly=True, precompute=True)

    @api.depends('company_id')
    def _compute_currency_id(self):
        for rec in self:
            rec.currency_id = rec.company_id.currency_id
    approved_by = fields.Many2one('res.users', string='Approved By', readonly=True)
    approved_date = fields.Datetime(string='Approved Date', readonly=True)
    paid_by = fields.Many2one('res.users', string='Paid By', readonly=True)
    paid_date = fields.Datetime(string='Paid Date', readonly=True)

    def _default_payment_timezone(self):
        # res.users.tz accepts names outside pytz.common_timezones (e.g. Asia/Calcutta),
        # which this field's selection would reject.
        user_tz = self.env.user.tz
        if user_tz in {value for value, _label in COMMON_TIMEZONES}:
            return user_tz
        return DEFAULT_TIMEZONE

    @api.depends('summary_ids.gross_pay', 'summary_ids.regular_hours', 'summary_ids.demo_hours', 'summary_ids.tutor_id')
    def _compute_totals(self):
        for rec in self:
            rec.total_tutors = len(rec.summary_ids.mapped('tutor_id'))
            rec.total_hours = sum(rec.summary_ids.mapped('regular_hours')) + sum(rec.summary_ids.mapped('demo_hours'))
            rec.total_gross_pay = sum(rec.summary_ids.mapped('gross_pay'))

    @api.constrains('payment_period_from', 'payment_period_to', 'company_id')
    def _check_period(self):
        for rec in self:
            if rec.payment_period_from and rec.payment_period_to and rec.payment_period_to < rec.payment_period_from:
                raise ValidationError("Payment Period To must be on or after Payment Period From.")
            duplicate = self.search([
                ('id', '!=', rec.id),
                ('payment_period_from', '=', rec.payment_period_from),
                ('payment_period_to', '=', rec.payment_period_to),
                ('company_id', '=', rec.company_id.id),
            ], limit=1)
            if duplicate and not self.env.context.get('allow_duplicate_payroll_run'):
                raise ValidationError(
                    f"A tutor payroll run already exists for {rec.company_id.name} for this period "
                    f"(Ref: {duplicate.name}). "
                    f"Please open the existing run instead of creating a new one."
                )

    @api.model_create_multi
    def create(self, vals_list):
        for vals in vals_list:
            if vals.get('name', 'New') == 'New':
                vals['name'] = self.env['ir.sequence'].next_by_code('tutor.payment.run') or 'New'
        return super().create(vals_list)

    @api.model
    def generate_tutor_payroll_run(self, start_date, end_date, company_id=False):
        vals = {
            'payment_period_from': start_date,
            'payment_period_to': end_date,
        }
        if company_id:
            vals['company_id'] = company_id
        run = self.create(vals)
        run.action_generate_preview()
        return run

    @api.model
    def generateTutorPayrollRun(self, startDate, endDate, companyId=False):
        return self.generate_tutor_payroll_run(startDate, endDate, companyId)

    @api.model
    def finalize_tutor_payments(self, run_id):
        run = self.browse(run_id).exists()
        if not run:
            raise UserError("Payroll run not found.")
        run.action_approve()
        return run

    @api.model
    def finalizeTutorPayments(self, runId):
        return self.finalize_tutor_payments(runId)

    def action_generate_preview(self):
        for run in self:
            require_permission(self.env.user, 'tutor_payroll_generate')
            if run.run_status not in ('draft', 'preview'):
                raise UserError("Only Draft or Preview runs can be regenerated.")
            run.summary_ids.unlink()
            lessons = run._find_payable_lessons()
            if not lessons:
                raise UserError(
                "No completed payable lessons were found for %s tutors in this period."
                % run.company_id.name)
            summaries_by_tutor = {}
            currency_mismatches = []
            engine = self.env['tutor.payment.engine']
            for lesson in lessons:
                tutor = lesson.tutor_id
                summary = summaries_by_tutor.get(tutor.id)
                if not summary:
                    summary = self.env['tutor.payment.summary'].create({
                        'payment_run_id': run.id,
                        'tutor_id': tutor.id,
                    })
                    summaries_by_tutor[tutor.id] = summary
                if tutor.employment_type == 'permanent':
                    course = lesson.course_id
                    category = course.category_id or course.subject_id.category_id
                    hours = engine.get_lesson_hours(lesson)
                    if hours <= 0:
                        raise UserError("Lesson %s has no payable duration." % lesson.display_name)
                    self.env['tutor.payment.line'].create({
                        'payment_run_id': run.id,
                        'tutor_payment_summary_id': summary.id,
                        'lesson_id': lesson.id,
                        'category_id': category.id,
                        'subject_id': course.subject_id.id,
                        'hours_worked': hours,
                        'rate_used': 0.0,
                        'amount': 0.0,
                        'demo_flag': lesson.is_demo,
                        'is_fixed_payroll': True,
                    })
                else:
                    calc = engine.calculate_lesson_payment(lesson, rate_date=run._lesson_local_date(lesson))
                    mismatch = engine.rate_currency_mismatch(tutor, run.currency_id, calc['rate_record'])
                    if mismatch and mismatch not in currency_mismatches:
                        currency_mismatches.append(mismatch)
                    self.env['tutor.payment.line'].create({
                        'payment_run_id': run.id,
                        'tutor_payment_summary_id': summary.id,
                        'lesson_id': lesson.id,
                        'category_id': calc['category'].id,
                        'subject_id': calc['subject'].id,
                        'hours_worked': calc['hours'],
                        'rate_used': calc['rate_used'],
                        'amount': calc['amount'],
                        'demo_flag': lesson.is_demo,
                        'tutor_rate_id': calc['rate_record'].id,
                    })
            for tutor_id, summary in summaries_by_tutor.items():
                tutor = self.env['tutor.profile'].browse(tutor_id)
                if tutor.employment_type == 'permanent':
                    fixed_rate, amount = engine.resolve_tutor_fixed_rate(tutor, run.payment_period_to)
                    mismatch = engine.rate_currency_mismatch(tutor, run.currency_id, fixed_rate)
                    if mismatch and mismatch not in currency_mismatches:
                        currency_mismatches.append(mismatch)
                    summary.write({
                        'fixed_pay_amount': amount,
                        'tutor_fixed_rate_id': fixed_rate.id,
                    })
            if currency_mismatches:
                # Reported together so every rate can be fixed in one go.
                raise UserError(
                    "Some tutors' pay rates are in a different currency from this payroll run. "
                    "Correct the currency (or amount) on these rates, then generate the preview again:\n- %s"
                    % "\n- ".join(currency_mismatches))
            run.write({'run_status': 'preview'})
        return True

    def _lesson_local_date(self, lesson):
        """The lesson's calendar date in this run's timezone."""
        self.ensure_one()
        tz = pytz.timezone(self.payment_timezone)
        return pytz.utc.localize(lesson.start_datetime).astimezone(tz).date()

    def _find_payable_lessons(self):
        self.ensure_one()
        start_dt, end_dt = self.env['tuition.date.range.wizard.mixin']._local_dates_to_utc(
            fields.Date.to_date(self.payment_period_from),
            fields.Date.to_date(self.payment_period_to),
            self.payment_timezone,
        )
        paid_line_lessons = self.env['tutor.payment.line'].search([
            ('lesson_id', '!=', False),
            ('payment_run_id.run_status', 'in', ['approved', 'paid']),
        ]).mapped('lesson_id').ids
        existing_preview_lessons = self.env['tutor.payment.line'].search([
            ('payment_run_id', '!=', self.id),
            ('payment_run_id.run_status', 'in', ['draft', 'preview']),
            ('lesson_id', '!=', False),
        ]).mapped('lesson_id').ids
        excluded_ids = list(set(paid_line_lessons + existing_preview_lessons))
        domain = [
            ('lesson_status', '=', 'completed'),
            ('tutor_id', '!=', False),
            # One run per company: only this company's tutors are paid here.
            ('tutor_id.company_id', '=', self.company_id.id),
            ('course_id', '!=', False),
            ('start_datetime', '>=', start_dt),
            ('start_datetime', '<', end_dt),
            ('exclude_from_payroll', '=', False),
        ]
        if excluded_ids:
            domain.append(('id', 'not in', excluded_ids))
        return self.env['class.schedule.occurrence'].search(domain, order='tutor_id, start_datetime')

    def action_approve(self):
        require_permission(self.env.user, 'tutor_payroll_approve')
        for run in self:
            if run.run_status != 'preview':
                raise UserError("Only Preview runs can be approved.")
            if not run.line_ids:
                raise UserError("Generate payroll preview before approval.")
            paid_lessons = self.env['tutor.payment.line'].search([
                ('payment_run_id', '!=', run.id),
                ('payment_run_id.run_status', 'in', ['approved', 'paid']),
                ('lesson_id', 'in', run.line_ids.mapped('lesson_id').ids),
            ], limit=1)
            if paid_lessons:
                raise UserError("One or more lessons in this run are already attached to an approved or paid run.")
            run.line_ids.filtered(lambda line: line.payment_status == 'draft').write({'payment_status': 'approved'})
            run.summary_ids.write({'payment_status': 'approved'})
            run.line_ids._sync_lesson_payment_snapshot()
            run.write({
                'run_status': 'approved',
                'approved_by': self.env.user.id,
                'approved_date': fields.Datetime.now(),
            })
        return True

    def action_mark_paid(self):
        for run in self:
            if run.run_status != 'approved':
                raise UserError("Only Approved runs can be marked Paid.")
            run.line_ids.with_context(payroll_finalize_write=True).write({'payment_status': 'paid'})
            run.summary_ids.write({'payment_status': 'paid'})
            run.line_ids._sync_lesson_payment_snapshot()
            run.write({
                'run_status': 'paid',
                'paid_by': self.env.user.id,
                'paid_date': fields.Datetime.now(),
            })
        return True

    def action_reset_to_draft(self):
        for run in self:
            if run.run_status not in ('draft', 'preview'):
                raise UserError("Only Draft or Preview runs can be reset.")
            run.summary_ids.unlink()
            run.write({'run_status': 'draft'})
        return True

    def write(self, vals):
        protected_fields = {'payment_period_from', 'payment_period_to', 'payment_timezone', 'company_id'}
        if protected_fields & set(vals):
            locked = self.filtered(lambda run: run.run_status in ('approved', 'paid'))
            if locked:
                raise UserError(
                    "The period, timezone and company of approved or paid payroll runs cannot be changed.")
        stale = self.browse()
        if 'company_id' in vals:
            # A preview built for another company's tutors (and currency) is
            # no longer valid: drop it so it has to be regenerated.
            stale = self.filtered(lambda run: run.summary_ids and run.company_id.id != vals['company_id'])
        res = super().write(vals)
        if stale:
            stale.summary_ids.unlink()
            super(TutorPaymentRun, stale).write({'run_status': 'draft'})
        return res

    def unlink(self):
        if self.filtered(lambda run: run.run_status in ('approved', 'paid')):
            raise UserError("Approved or paid payroll runs cannot be deleted.")
        return super().unlink()


class TutorPaymentSummary(models.Model):
    _name = 'tutor.payment.summary'
    _description = 'Tutor Payment Summary'
    _order = 'tutor_id'

    payment_run_id = fields.Many2one('tutor.payment.run', string='Payment Run', required=True, ondelete='cascade')
    run_status = fields.Selection(related='payment_run_id.run_status', string='Run Status', store=True)
    tutor_id = fields.Many2one('tutor.profile', string='Tutor', required=True)
    line_ids = fields.One2many('tutor.payment.line', 'tutor_payment_summary_id', string='Lesson Lines')
    regular_hours = fields.Float(string='Regular Hours', compute='_compute_amounts', store=True)
    demo_hours = fields.Float(string='Demo Hours', compute='_compute_amounts', store=True)
    regular_pay = fields.Float(string='Regular Pay', compute='_compute_amounts', store=True)
    demo_pay = fields.Float(string='Demo Pay', compute='_compute_amounts', store=True)
    fixed_pay_amount = fields.Float(string='Fixed Pay Amount')
    tutor_fixed_rate_id = fields.Many2one('tutor.fixed.rate', string='Fixed Rate Used')
    gross_pay = fields.Float(string='Gross Pay', compute='_compute_amounts', store=True)
    payment_status = fields.Selection([
        ('draft', 'Draft'),
        ('approved', 'Approved'),
        ('paid', 'Paid'),
        ('rejected', 'Rejected'),
    ], default='draft', string='Payment Status')
    currency_id = fields.Many2one(related='payment_run_id.currency_id', store=True)

    @api.depends(
        'line_ids.hours_worked', 'line_ids.amount', 'line_ids.demo_flag',
        'line_ids.payment_status', 'fixed_pay_amount',
    )
    def _compute_amounts(self):
        for rec in self:
            active_lines = rec.line_ids.filtered(lambda line: line.payment_status != 'rejected')
            regular_lines = active_lines.filtered(lambda line: not line.demo_flag and not line.is_fixed_payroll)
            demo_lines = active_lines.filtered('demo_flag')
            rec.regular_hours = sum(regular_lines.mapped('hours_worked')) + sum(
                active_lines.filtered('is_fixed_payroll').mapped('hours_worked'))
            rec.demo_hours = sum(demo_lines.mapped('hours_worked'))
            rec.regular_pay = sum(regular_lines.mapped('amount'))
            rec.demo_pay = sum(demo_lines.mapped('amount'))
            rec.gross_pay = rec.regular_pay + rec.demo_pay + rec.fixed_pay_amount


class TutorPaymentLine(models.Model):
    _name = 'tutor.payment.line'
    _description = 'Tutor Payment Line'
    _order = 'lesson_id, id'

    payment_run_id = fields.Many2one('tutor.payment.run', string='Payment Run', required=True, ondelete='cascade')
    run_status = fields.Selection(related='payment_run_id.run_status', string='Run Status', store=True)
    tutor_payment_summary_id = fields.Many2one(
        'tutor.payment.summary',
        string='Tutor Summary',
        required=True,
        ondelete='cascade',
    )
    tutor_id = fields.Many2one(related='tutor_payment_summary_id.tutor_id', string='Tutor', store=True)
    lesson_id = fields.Many2one('class.schedule.occurrence', string='Lesson', required=True, ondelete='restrict')
    category_id = fields.Many2one('subject.category', string='Category', required=True)
    subject_id = fields.Many2one('subject.master', string='Subject', required=True)
    hours_worked = fields.Float(string='Hours Worked', required=True)
    rate_used = fields.Float(string='Rate Used', required=True)
    amount = fields.Float(string='Amount', required=True)
    demo_flag = fields.Boolean(string='Demo')
    is_fixed_payroll = fields.Boolean(
        string='Fixed Payroll',
        default=False,
        help='Line belongs to a permanent tutor paid a fixed amount; hours are tracked for '
             'reporting only and do not drive this line\'s amount.',
    )
    tutor_rate_id = fields.Many2one('tutor.subject.rate', string='Rate Rule')
    payment_status = fields.Selection([
        ('draft', 'Draft'),
        ('approved', 'Approved'),
        ('paid', 'Paid'),
        ('rejected', 'Rejected'),
    ], default='draft', string='Line Status')
    adjustment_reason = fields.Char(string='Adjustment / Rejection Reason')
    currency_id = fields.Many2one(related='payment_run_id.currency_id', store=True)

    _sql_constraints = [
        ('unique_lesson_per_run', 'unique(payment_run_id, lesson_id)', 'A lesson can only appear once in a payroll run.'),
    ]

    @api.onchange('hours_worked', 'rate_used')
    def _onchange_amount(self):
        for line in self:
            line.amount = (line.hours_worked or 0.0) * (line.rate_used or 0.0)

    @api.constrains('hours_worked', 'rate_used', 'amount')
    def _check_positive_amounts(self):
        for line in self:
            if line.payment_status != 'rejected':
                if line.hours_worked <= 0:
                    raise ValidationError("Payment line hours must be greater than zero.")
                # Demo lessons may have a zero rate (free / non-chargeable demo), and
                # fixed-payroll lines are always zero-rated since pay comes from the
                # tutor summary's flat fixed_pay_amount, not the per-lesson line.
                if not line.demo_flag and not line.is_fixed_payroll and line.rate_used <= 0:
                    raise ValidationError(
                        "Payment line rate must be greater than zero for non-demo lessons.")
                if line.rate_used < 0:
                    raise ValidationError("Payment line rate cannot be negative.")
                if line.amount < 0:
                    raise ValidationError("Payment line amount cannot be negative.")

    @api.constrains('lesson_id', 'payment_run_id')
    def _check_lesson_not_paid_twice(self):
        for rec in self:
            existing = self.search([
                ('id', '!=', rec.id),
                ('lesson_id', '=', rec.lesson_id.id),
                ('payment_run_id.run_status', 'in', ['approved', 'paid']),
            ], limit=1)
            if existing and rec.payment_run_id.run_status in ('approved', 'paid', 'preview'):
                raise ValidationError("This lesson is already attached to an approved or paid payroll run.")

    def action_reject_line(self):
        for line in self:
            if line.payment_run_id.run_status not in ('draft', 'preview'):
                raise UserError("Only Draft or Preview payment lines can be rejected.")
            line.payment_status = 'rejected'
        return True

    def write(self, vals):
        protected_fields = {
            'lesson_id', 'category_id', 'subject_id', 'hours_worked',
            'rate_used', 'amount', 'demo_flag', 'tutor_rate_id', 'payment_status',
            'is_fixed_payroll',
        }
        if protected_fields & set(vals) and not self.env.context.get('payroll_finalize_write'):
            locked = self.filtered(lambda line: line.payment_run_id.run_status in ('approved', 'paid'))
            if locked:
                raise UserError("Approved or paid payroll lines cannot be edited.")
        return super().write(vals)

    def unlink(self):
        if self.filtered(lambda line: line.payment_run_id.run_status in ('approved', 'paid')):
            raise UserError("Approved or paid payroll lines cannot be deleted.")
        return super().unlink()

    def _sync_lesson_payment_snapshot(self):
        for line in self:
            if line.lesson_id:
                line.lesson_id.write({
                    'tutor_rate_used': line.rate_used,
                    'payable_hours': line.hours_worked,
                    'tutor_calculated_amount': line.amount,
                    'tutor_payment_line_id': line.id,
                    'tutor_payment_status': line.payment_status,
                })
