/** @odoo-module **/

import { listView } from "@web/views/list/list_view";
import { ListController } from "@web/views/list/list_controller";
import { registry } from "@web/core/registry";
import { useService } from "@web/core/utils/hooks";
import { serializeDateTime } from "@web/core/l10n/dates";
import { SelectMenu } from "@web/core/select_menu/select_menu";
import { onWillStart, useState } from "@odoo/owl";

const { DateTime } = luxon;

/**
 * Virtual Classroom › Virtual Meetings: a custom filter bar (Course,
 * Student, Tutor, Platform, From / To date) in place of the standard
 * search bar, like the Students / Tutors lists.
 */
export class VirtualClassListController extends ListController {
    setup() {
        super.setup();
        this.orm = useService("orm");
        this.classFilters = useState({
            courseId: "",
            student: "",
            tutorId: "",
            provider: "",
            dateFrom: "",
            dateTo: "",
            courses: [],
            tutors: [],
            providers: [],
        });
        onWillStart(async () => {
            const options = await this.orm.call(
                "virtual.classroom.session", "get_class_filter_options", []);
            Object.assign(this.classFilters, options);
        });
    }

    _dayStartUtc(isoDate, plusDays = 0) {
        // The picked day in the user's timezone, as a UTC datetime string.
        return serializeDateTime(DateTime.fromISO(isoDate).startOf("day").plus({ days: plusDays }));
    }

    /** Replaces the list's domain with the filter bar's (the standard
     * search bar is hidden). A class matches a date range if it ran in it:
     * first started before the range ends and last started after it began. */
    async applyClassFilters() {
        const f = this.classFilters;
        const domain = [];
        if (f.courseId) domain.push(["course_id", "=", parseInt(f.courseId)]);
        if (f.student.trim()) domain.push(["student_ids", "ilike", f.student.trim()]);
        if (f.tutorId) domain.push(["tutor_id", "=", parseInt(f.tutorId)]);
        if (f.provider) domain.push(["provider", "=", f.provider]);
        if (f.dateFrom) domain.push(["last_started_at", ">=", this._dayStartUtc(f.dateFrom)]);
        if (f.dateTo) domain.push(["last_started_at", "<", this._dayStartUtc(f.dateTo, 1)]);
        await this.model.load({ domain: [...(this.props.domain || []), ...domain] });
    }

    get courseChoices() {
        return this.classFilters.courses.map((c) => ({ value: c.id, label: c.name }));
    }

    get tutorChoices() {
        return this.classFilters.tutors.map((t) => ({ value: t.id, label: t.name }));
    }

    /** Searchable dropdowns (Course, Tutor): value is an id, or null when
     * cleared with the dropdown's ✕. */
    async onClassPick(key, value) {
        this.classFilters[key] = value || "";
        await this.applyClassFilters();
    }

    async onClassSelectChange(key, ev) {
        this.classFilters[key] = ev.target.value;
        await this.applyClassFilters();
    }

    onClassStudentInput(ev) {
        this.classFilters.student = ev.target.value;
    }

    async onClassStudentKeydown(ev) {
        if (ev.key === "Enter") await this.applyClassFilters();
    }

    async clearClassFilters() {
        Object.assign(this.classFilters, {
            courseId: "", student: "", tutorId: "", provider: "", dateFrom: "", dateTo: "",
        });
        await this.applyClassFilters();
    }
}

VirtualClassListController.template = "tuition_management.VirtualClassListController";
VirtualClassListController.components = { ...ListController.components, SelectMenu };

registry.category("views").add("virtual_class_list", {
    ...listView,
    Controller: VirtualClassListController,
});
