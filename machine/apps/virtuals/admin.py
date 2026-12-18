from django.contrib import admin
from .models import VMProfile, VirtualMachine, ActivityLog

@admin.register(VMProfile)
class VMProfileAdmin(admin.ModelAdmin):
    list_display = ('name', 'cpu', 'ram', 'system_disk', 'data_disk', 'instance_type_code')
    exclude = ('bandwidth_mode', 'bandwidth_mbps', 'internet_charge_type')
    search_fields = ('name', 'instance_type_code')

@admin.register(VirtualMachine)
class VirtualMachineAdmin(admin.ModelAdmin):
    list_display = ('name', 'vm_id', 'leadership', 'user', 'region', 'status', 'last_start_time', 'last_stop_time')
    list_filter = ('status', 'region', 'leadership__company')
    raw_id_fields = ('user', 'leadership', 'current_profile')
    search_fields = ('name', 'vm_id')
    search_fields = ('user__username', 'name', 'vm_id')

@admin.register(ActivityLog)
class ActivityLogAdmin(admin.ModelAdmin):
    list_display = ('actor', 'desktop_name', 'action', 'created')
    search_fields = ('actor__username', 'desktop_name', 'cloud_id', 'action')
