# -*- coding: utf-8 -*-
import base64
from datetime import timedelta

from odoo import fields, http

from odoo.exceptions import ValidationError
from odoo.tests.common import HttpCase, TransactionCase, new_test_user, tagged

from odoo.addons.tuition_management.models.study_material import STUDY_MATERIAL_MAX_SIZE

PDF_DATA = base64.b64encode(b'%PDF-1.4 study material test')


@tagged('post_install', '-at_install')
class TestStudyMaterial(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.category = cls.env['subject.category'].create({'name': 'SM Category'})
        cls.subject = cls.env['subject.master'].create({
            'name': 'SM Maths', 'category_id': cls.category.id,
        })
        cls.grade = cls.env['grade.master'].create({'name': 'SM Grade 8'})

        cls.coordinator = new_test_user(cls.env, login='sm_coordinator', groups='base.group_user')
        cls.other_staff = new_test_user(cls.env, login='sm_other_staff', groups='base.group_user')
        cls.admin = new_test_user(cls.env, login='sm_admin', groups='base.group_user,base.group_system')

        cls.parent = cls.env['parent.profile'].create({'name': 'SM Parent', 'email': 'sm.parent@example.com'})
        cls.student = cls.env['student.profile'].create({
            'name': 'SM Student', 'grade_id': cls.grade.id,
            'parent_id': cls.parent.id, 'email': 'sm.student@example.com',
        })
        cls.other_student = cls.env['student.profile'].create({
            'name': 'SM Other Student', 'grade_id': cls.grade.id, 'email': 'sm.other@example.com',
        })
        cls.tutor = cls.env['tutor.profile'].create({
            'name': 'SM Tutor', 'email': 'sm.tutor@example.com', 'subject_ids': [(6, 0, cls.subject.ids)],
        })
        cls.other_tutor = cls.env['tutor.profile'].create({
            'name': 'SM Other Tutor', 'email': 'sm.tutor2@example.com', 'subject_ids': [(6, 0, cls.subject.ids)],
        })

        def portal_user(login, partner):
            return new_test_user(cls.env, login=login, groups='base.group_portal', partner_id=partner.id)

        cls.student_user = portal_user('sm_student', cls.student.partner_id)
        cls.parent_user = portal_user('sm_parent', cls.parent.partner_id)
        cls.other_student_user = portal_user('sm_other_student', cls.other_student.partner_id)
        cls.tutor_user = portal_user('sm_tutor', cls.tutor.partner_id)
        cls.other_tutor_user = portal_user('sm_other_tutor', cls.other_tutor.partner_id)

        cls.course = cls.env['course.master'].create({
            'name': 'SM Course', 'subject_id': cls.subject.id,
            'tutor_id': cls.tutor.id, 'coordinator_id': cls.coordinator.id,
        })
        cls.other_course = cls.env['course.master'].create({
            'name': 'SM Other Course', 'subject_id': cls.subject.id, 'tutor_id': cls.other_tutor.id,
        })
        Enrollment = cls.env['course.enrollment']
        Enrollment.create({'course_id': cls.course.id, 'student_id': cls.student.id})
        # Same course, different student: must not see the first student's files.
        Enrollment.create({'course_id': cls.course.id, 'student_id': cls.other_student.id})

        cls.material = cls.env['course.study.material'].create({
            'name': 'Workbook', 'material_type': 'workbook',
            'course_id': cls.course.id, 'student_id': cls.student.id,
            'file': PDF_DATA, 'file_name': 'workbook.pdf',
            'uploaded_by_role': 'student',
        })

    def test_portal_access_mode(self):
        m = self.material
        self.assertEqual(m._portal_access_mode(self.student_user), 'manage')
        self.assertEqual(m._portal_access_mode(self.parent_user), 'manage')
        self.assertEqual(m._portal_access_mode(self.tutor_user), 'view')
        self.assertFalse(m._portal_access_mode(self.other_tutor_user))
        self.assertFalse(m._portal_access_mode(self.other_student_user))

    def test_supporting_tutor_can_view(self):
        self.course.write({'tutor_ids': [(4, self.other_tutor.id)]})
        self.assertEqual(self.material._portal_access_mode(self.other_tutor_user), 'view')

    def test_record_rules(self):
        Material = self.env['course.study.material']
        self.assertIn(self.material, Material.with_user(self.coordinator).search([]))
        self.assertNotIn(self.material, Material.with_user(self.other_staff).search([]))
        self.assertIn(self.material, Material.with_user(self.admin).search([]))

    def test_coordinator_can_edit_and_delete(self):
        material = self.material.with_user(self.coordinator)
        material.write({'name': 'Workbook v2'})
        self.assertEqual(self.material.name, 'Workbook v2')
        material.unlink()
        self.assertFalse(self.material.exists())

    def test_file_info(self):
        self.assertEqual(self.material.file_size, len(base64.b64decode(PDF_DATA)))
        self.assertTrue(self.material.can_display_inline())

    def test_student_must_be_enrolled(self):
        with self.assertRaises(ValidationError):
            self.env['course.study.material'].create({
                'name': 'Not enrolled', 'course_id': self.other_course.id,
                'student_id': self.student.id, 'file': PDF_DATA, 'file_name': 'x.pdf',
            })

    def test_upload_validation(self):
        Material = self.env['course.study.material']
        with self.assertRaises(ValidationError):
            Material._validate_upload('script.exe', 100)
        with self.assertRaises(ValidationError):
            Material._validate_upload('book.pdf', STUDY_MATERIAL_MAX_SIZE + 1)
        with self.assertRaises(ValidationError):
            Material._validate_upload('book.pdf', 0)
        Material._validate_upload('Book.PDF', 100)  # case-insensitive extension

    def test_disallowed_file_rejected_on_record(self):
        with self.assertRaises(ValidationError):
            self.env['course.study.material'].create({
                'name': 'Bad', 'course_id': self.course.id, 'student_id': self.student.id,
                'file': PDF_DATA, 'file_name': 'page.html',
            })

    def test_coordinator_role_set_for_internal_uploads(self):
        material = self.env['course.study.material'].with_user(self.coordinator).create({
            'name': 'Coordinator upload', 'course_id': self.course.id,
            'student_id': self.student.id, 'file': PDF_DATA, 'file_name': 'notes.pdf',
        })
        self.assertEqual(material.uploaded_by_role, 'coordinator')

    def _make_lesson(self, course, hours_from_now):
        start = fields.Datetime.now() + timedelta(hours=hours_from_now)
        return self.env['class.schedule.occurrence'].create({
            'name': 'SM Lesson', 'course_id': course.id, 'tutor_id': course.tutor_id.id,
            'start_datetime': start, 'stop_datetime': start + timedelta(hours=1),
        })

    def test_link_to_lesson_of_same_course(self):
        lesson = self._make_lesson(self.course, 24)
        self.material.write({'occurrence_id': lesson.id})
        self.assertEqual(self.material.occurrence_id, lesson)
        self.assertTrue(self.material.lesson_label('Asia/Kolkata'))
        self.assertIn((lesson.id, self.material._format_lesson(lesson, 'UTC')),
                      self.material._lesson_choices(self.course, 'UTC'))

    def test_lesson_of_other_course_rejected(self):
        other_lesson = self._make_lesson(self.other_course, 24)
        with self.assertRaises(ValidationError):
            self.material.write({'occurrence_id': other_lesson.id})

    def test_lesson_choices_skip_past_lessons_but_keep_linked_one(self):
        past = self._make_lesson(self.course, -48)
        ids = [c[0] for c in self.material._lesson_choices(self.course, 'UTC')]
        self.assertNotIn(past.id, ids)
        ids = [c[0] for c in self.material._lesson_choices(self.course, 'UTC', include=past)]
        self.assertIn(past.id, ids)

    def test_action_download(self):
        action = self.material.with_user(self.coordinator).action_download()
        self.assertEqual(action['type'], 'ir.actions.act_url')
        self.assertIn('/web/content/course.study.material/%s/file/workbook.pdf' % self.material.id, action['url'])

    # ── Uploaded PDFs are compressed (visually lossless) before storage ──

    @staticmethod
    def _scan_pdf(pages=2):
        # A "phone scan": full-page photos far sharper than 200 dpi.
        import io
        from PIL import Image
        images = [Image.effect_noise((3000, 4000), 40).convert('RGB') for _ in range(pages)]
        buf = io.BytesIO()
        images[0].save(buf, 'PDF', save_all=True, append_images=images[1:], quality=95,
                       resolution=72 * 4000 / 842)
        return buf.getvalue()

    def _material(self, raw, name='scan.pdf'):
        return self.env['course.study.material'].create({
            'name': 'Scan', 'course_id': self.course.id, 'student_id': self.student.id,
            'file': base64.b64encode(raw), 'file_name': name, 'uploaded_by_role': 'student',
        })

    def test_scanned_pdf_is_compressed_and_still_opens(self):
        import io
        from pypdf import PdfReader
        raw = self._scan_pdf()
        material = self._material(raw)
        stored = base64.b64decode(material.with_context(bin_size=False).file)
        self.assertLess(len(stored), len(raw) * 0.5)
        reader = PdfReader(io.BytesIO(stored))
        self.assertEqual(len(reader.pages), 2)
        self.assertEqual(max(reader.pages[0].images[0].image.size), 2339)  # A4 at 200 dpi
        self.assertEqual(material.file_size, len(stored))

    def test_replacing_the_file_is_compressed_too(self):
        raw = self._scan_pdf(1)
        self.material.write({'file': base64.b64encode(raw), 'file_name': 'new.pdf'})
        stored = base64.b64decode(self.material.with_context(bin_size=False).file)
        self.assertLess(len(stored), len(raw) * 0.5)

    def test_document_without_photos_is_repacked(self):
        import io
        from pypdf import PdfReader, PdfWriter
        try:
            import pikepdf  # noqa: F401
        except ImportError:
            self.skipTest('pikepdf is not installed')
        writer = PdfWriter()
        for _i in range(300):
            writer.add_blank_page(595, 842)
        buf = io.BytesIO()
        writer.write(buf)
        raw = buf.getvalue()
        material = self._material(raw, 'document.pdf')
        stored = base64.b64decode(material.with_context(bin_size=False).file)
        self.assertLess(len(stored), len(raw) * 0.7)
        self.assertEqual(len(PdfReader(io.BytesIO(stored)).pages), 300)

    def test_small_or_unreadable_pdf_is_stored_as_uploaded(self):
        for raw in (base64.b64decode(PDF_DATA), b'%PDF-1.4 not really a pdf'):
            material = self._material(raw, 'plain.pdf')
            self.assertEqual(base64.b64decode(material.with_context(bin_size=False).file), raw)

    def test_other_file_types_are_untouched(self):
        raw = b'plain text notes ' * 1000
        material = self._material(raw, 'notes.txt')
        self.assertEqual(base64.b64decode(material.with_context(bin_size=False).file), raw)


@tagged('post_install', '-at_install')
class TestStudyMaterialPortalPages(HttpCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        category = cls.env['subject.category'].create({'name': 'SMP Category'})
        subject = cls.env['subject.master'].create({'name': 'SMP Maths', 'category_id': category.id})
        grade = cls.env['grade.master'].create({'name': 'SMP Grade 8'})
        cls.parent, cls.other_parent = cls.env['parent.profile'].create([
            {'name': 'SMP Parent', 'email': 'smp.parent@example.com'},
            {'name': 'SMP Other Parent', 'email': 'smp.parent2@example.com'},
        ])
        cls.child_a, cls.child_b, cls.stranger = cls.env['student.profile'].create([
            {'name': name, 'grade_id': grade.id, 'parent_id': parent.id, 'email': email}
            for name, parent, email in (
                ('SMP Child A', cls.parent, 'smp.a@example.com'),
                ('SMP Child B', cls.parent, 'smp.b@example.com'),
                ('SMP Stranger', cls.other_parent, 'smp.c@example.com'),
            )])
        cls.course = cls.env['course.master'].create({'name': 'SMP Course', 'subject_id': subject.id})
        # Both children and a stranger share one course.
        cls.enr_a, cls.enr_b, cls.enr_stranger = [
            cls.env['course.enrollment'].create({'course_id': cls.course.id, 'student_id': student.id})
            for student in (cls.child_a, cls.child_b, cls.stranger)]
        for login, partner in (('smp_student', cls.child_a.partner_id), ('smp_parent', cls.parent.partner_id)):
            new_test_user(cls.env, login=login, groups='base.group_portal', partner_id=partner.id)

    def _upload(self, enrollment, title):
        return self.url_open('/my/study-materials/upload', data={
            'csrf_token': http.Request.csrf_token(self), 'enrollment_id': enrollment.id,
            'name': title, 'material_type': 'notes', 'redirect': '/my/study-materials',
        }, files={'file': ('notes.txt', b'some notes', 'text/plain')})

    def _materials(self, title):
        return self.env['course.study.material'].search([('name', '=', title)])

    def test_course_page_has_no_section(self):
        for login in ('smp_student', 'smp_parent'):
            self.authenticate(login, login)
            page = self.url_open('/my/courses/%s' % self.enr_a.id).text
            self.assertIn('SMP Course', page)
            self.assertNotIn('id="study-materials"', page)
            self.assertEqual(page.count('href="/my/study-materials"'), 1)  # the menu

    def test_parent_uploads_per_child_and_course(self):
        self.authenticate('smp_parent', 'smp_parent')
        page = self._upload(self.enr_b, 'SMP Notes B').text
        material = self._materials('SMP Notes B')
        self.assertEqual(material.student_id, self.child_b)
        self.assertEqual(material.course_id, self.course)
        self.assertEqual(material.uploaded_by_role, 'parent')
        self.assertIn('SMP Child A', page)
        self.assertIn('SMP Child B', page)
        self.assertNotIn('SMP Stranger', page)
        # Listed once, under child B only, although both take the same course.
        self.assertEqual(page.count('/my/study-materials/%s/edit' % material.id), 1)

    def test_parent_cannot_upload_for_other_family(self):
        self.authenticate('smp_parent', 'smp_parent')
        self._upload(self.enr_stranger, 'SMP Intruder')
        self.assertFalse(self._materials('SMP Intruder'))

    def test_student_sees_only_own_courses(self):
        self.authenticate('smp_student', 'smp_student')
        page = self._upload(self.enr_a, 'SMP Notes A').text
        self.assertEqual(self._materials('SMP Notes A').uploaded_by_role, 'student')
        self.assertIn('SMP Notes A', page)
        self.assertNotIn('SMP Child B', page)

    def _upload_many(self, title, *filenames):
        return self.url_open('/my/study-materials/upload', data={
            'csrf_token': http.Request.csrf_token(self), 'enrollment_id': self.enr_a.id,
            'name': title, 'material_type': 'notes',
        }, files=[('file', (name, name.encode(), 'text/plain')) for name in filenames]).text

    def test_upload_several_files(self):
        self.authenticate('smp_student', 'smp_student')
        domain = [('student_id', '=', self.child_a.id)]
        Material = self.env['course.study.material']
        self.assertIn('2 files uploaded', self._upload_many('Algebra', 'one.txt', 'two.txt'))
        self.assertEqual(set(Material.search(domain).mapped('name')), {'Algebra - one', 'Algebra - two'})
        self.assertEqual(
            {m.file_name: base64.b64decode(m.file) for m in Material.search(domain)},
            {'one.txt': b'one.txt', 'two.txt': b'two.txt'})

        self._upload_many('', 'three.txt', 'four.txt')  # no title: file names
        self.assertEqual(Material.search_count(domain + [('name', 'in', ['three', 'four'])]), 2)

    def test_one_bad_file_uploads_nothing(self):
        self.authenticate('smp_student', 'smp_student')
        page = self._upload_many('Mixed', 'good.txt', 'bad.exe')
        self.assertIn('Nothing was uploaded', page)
        self.assertIn('bad.exe', page)
        self.assertFalse(self.env['course.study.material'].search([('student_id', '=', self.child_a.id)]))

    def test_upload_over_20_mb_in_total_is_refused(self):
        self.authenticate('smp_student', 'smp_student')
        half = b'x' * (11 * 1024 * 1024)
        page = self.url_open('/my/study-materials/upload', data={
            'csrf_token': http.Request.csrf_token(self), 'enrollment_id': self.enr_a.id,
        }, files=[('file', (name, half, 'text/plain')) for name in ('a.txt', 'b.txt')]).text
        self.assertIn('larger than 20 MB', page)
        self.assertFalse(self.env['course.study.material'].search([('student_id', '=', self.child_a.id)]))
