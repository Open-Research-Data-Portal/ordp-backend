from django.contrib import admin
from .models import AnalysisJob, FileAnalysis, MetadataSuggestion


@admin.register(AnalysisJob)
class AnalysisJobAdmin(admin.ModelAdmin):
    list_display = ("id", "job_type", "key", "status", "attempts", "run_after", "locked_by", "created_at")
    list_filter = ("status", "job_type")
    search_fields = ("key", "locked_by")
    readonly_fields = ("created_at", "updated_at")


@admin.register(FileAnalysis)
class FileAnalysisAdmin(admin.ModelAdmin):
    list_display = ("id", "stored_object", "level", "detected_type", "status", "coverage", "created_at")
    list_filter = ("status", "level", "coverage")
    search_fields = ("checksum_sha256", "stored_object__original_filename")
    readonly_fields = ("created_at", "finished_at")


@admin.register(MetadataSuggestion)
class MetadataSuggestionAdmin(admin.ModelAdmin):
    list_display = ("id", "field_name", "dataset", "proposal", "source", "status", "created_at")
    list_filter = ("status", "source", "field_name")
    search_fields = ("field_name", "dataset__title")
    readonly_fields = ("created_at", "updated_at")

