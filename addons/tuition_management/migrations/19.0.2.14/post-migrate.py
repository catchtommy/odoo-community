# -*- coding: utf-8 -*-
import logging

_logger = logging.getLogger(__name__)


def migrate(cr, version):
    # tutor.profile.company_id and tutor.payment.run.company_id are new (one
    # payroll run per company, tutors paid in their company's currency). The
    # ORM filled both with the default company; correct that from the data.
    #
    # Approved and paid runs are history: only their company is set (from
    # their currency); their summaries, lines, amounts and currency are not
    # changed.

    # A tutor linked to an HR employee belongs to the employee's company.
    cr.execute("""
        UPDATE tutor_profile t
           SET company_id = e.company_id
          FROM hr_employee e
         WHERE t.employee_id = e.id
           AND e.company_id IS NOT NULL
           AND t.company_id IS DISTINCT FROM e.company_id
    """)

    # Existing runs belong to the company whose currency they were created in
    # (the lowest-id company when several share it). Runs in a currency no
    # company uses keep the default company and their stored currency.
    cr.execute("""
        UPDATE tutor_payment_run r
           SET company_id = c.company_id
          FROM (SELECT currency_id, MIN(id) AS company_id
                  FROM res_company GROUP BY currency_id) c
         WHERE r.currency_id = c.currency_id
           AND r.company_id IS DISTINCT FROM c.company_id
    """)

    # A draft/preview run whose preview includes tutors of another company
    # would pay them in the wrong company and currency if approved. Discard
    # only those previews (their lines cascade) so they are regenerated for
    # the run's own company; previews holding only the run's company's
    # tutors are kept as they are.
    cr.execute("""
        SELECT DISTINCT r.id, r.name
          FROM tutor_payment_run r
          JOIN tutor_payment_summary s ON s.payment_run_id = r.id
          JOIN tutor_profile t ON t.id = s.tutor_id
         WHERE r.run_status IN ('draft', 'preview')
           AND t.company_id IS DISTINCT FROM r.company_id
    """)
    mixed_runs = cr.fetchall()
    if mixed_runs:
        run_ids = tuple(run_id for run_id, _name in mixed_runs)
        cr.execute("DELETE FROM tutor_payment_summary WHERE payment_run_id IN %s", [run_ids])
        cr.execute("UPDATE tutor_payment_run SET run_status = 'draft' WHERE id IN %s", [run_ids])
        _logger.warning(
            "Tutor payroll: previews of %s reset to Draft because they included tutors "
            "of another company. Generate their preview again.",
            ", ".join(name for _id, name in mixed_runs))

    # Rate currencies are left as they are (a rate keeps the currency it was
    # created in, and payroll refuses a rate in another currency than the
    # run's). List the rates that payroll will refuse, so they can be
    # corrected before the next run.
    cr.execute("""
        SELECT t.name, cur.name, ccur.name
          FROM (SELECT tutor_id, currency_id FROM tutor_subject_rate WHERE active_flag
                UNION
                SELECT tutor_id, currency_id FROM tutor_fixed_rate WHERE active_flag) r
          JOIN tutor_profile t ON t.id = r.tutor_id
          JOIN res_company c ON c.id = t.company_id
          JOIN res_currency cur ON cur.id = r.currency_id
          JOIN res_currency ccur ON ccur.id = c.currency_id
         WHERE r.currency_id IS DISTINCT FROM c.currency_id
         ORDER BY t.name
    """)
    for tutor, rate_currency, company_currency in cr.fetchall():
        _logger.warning(
            "Tutor payroll: %s has an active rate in %s but is paid in %s; "
            "correct the rate's currency before the next payroll run.",
            tutor, rate_currency, company_currency)

    # Tutors not linked to an HR employee were put in the default company.
    cr.execute("""
        SELECT c.name, COUNT(*)
          FROM tutor_profile t
          JOIN res_company c ON c.id = t.company_id
         WHERE t.employee_id IS NULL
         GROUP BY c.name
    """)
    for company, count in cr.fetchall():
        _logger.warning(
            "Tutor payroll: %s tutor(s) without an HR employee were assigned to %s; "
            "check the Company on their profiles.", count, company)
