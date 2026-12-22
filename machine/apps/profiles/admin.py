from django.contrib import admin

from .models import Company, Leadership, Profile


@admin.register(Company)
class CompanyAdmin(admin.ModelAdmin):
    list_display = ("name", "slug", "is_active", "created")
    search_fields = ("name", "slug")
    prepopulated_fields = {"slug": ("name",)}


@admin.register(Leadership)
class LeadershipAdmin(admin.ModelAdmin):
    list_display = ("display_name", "user", "company", "is_active", "created")
    list_filter = ("company", "is_active")
    search_fields = ("display_name", "user__username", "company__name")
    raw_id_fields = ("user", "company")


@admin.register(Profile)
class ProfileAdmin(admin.ModelAdmin):
    list_display = ("user", "leadership")
    list_filter = ("leadership__company",)
    search_fields = ("user__username",)
    raw_id_fields = ("user", "leadership")
    exclude = ("eds_end_user_id", "wuying_password")
