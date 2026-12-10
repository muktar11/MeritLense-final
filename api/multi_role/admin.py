from django.contrib import admin

from .models import MultiRoleAssessment, MultiRoleAssessmentRole


class MultiRoleAssessmentRoleInline(admin.TabularInline):
    model = MultiRoleAssessmentRole
    extra = 0
    can_delete = False
    fields = ("position", "role_code", "role_name", "session", "overlap_avoided_codes", "overlap_kept_codes")
    readonly_fields = fields


@admin.register(MultiRoleAssessment)
class MultiRoleAssessmentAdmin(admin.ModelAdmin):
    list_display = ("public_id", "candidate", "organization", "language", "answer_language", "status", "created_at")
    # answer_language = the candidate's display language: the monthly check
    # in docs/multi_role/LANGUAGE_ISSUE_LOG.md filters on it.
    list_filter = ("status", "language", "answer_language")
    search_fields = ("public_id", "candidate__first_name", "candidate__last_name", "roles__role_code")
    readonly_fields = ("public_id", "overlap_register_version", "cancelled_at", "created_at", "updated_at")
    raw_id_fields = ("candidate", "organization", "created_by")
    inlines = [MultiRoleAssessmentRoleInline]
