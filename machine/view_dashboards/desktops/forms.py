"""Forms for desktops, office networks, regions, websites, and VM profiles."""
import re
from datetime import timedelta

from django import forms
from django.contrib.auth.models import User
from django.forms import formset_factory
from django.utils import timezone

from apps.profiles.models import Leadership
from apps.virtuals.choices import (
    DATA_DISK_MAX,
    DATA_DISK_MIN,
    DESKTOP_TYPE_CHOICES,
    DESKTOP_TYPE_SPECS,
    DISK_STEP,
    SPEC_CHANGE_WAIT_MINUTES,
    SPEC_DATA_MAX,
    SPEC_DATA_MIN,
    SPEC_SYSTEM_MAX,
    SPEC_SYSTEM_MIN,
    SYSTEM_DISK_MAX,
    SYSTEM_DISK_MIN,
    desktop_type_family,
    family_type_choices,
    valid_disk_size,
    valid_grown_disk,
)
from apps.virtuals.models import ActivityLog, CloudRegion, OfficeNetwork, VMProfile, VirtualMachine
from view_api.views import default_desktop_type, default_network
from view_dashboards.forms_common import (
    end_user_queryset,
    leadership_office_network_queryset,
    leadership_worker_queryset,
    office_network_queryset,
    sold_type_choices,
)

class DesktopCreateForm(forms.ModelForm):
    office_network = forms.ModelChoiceField(
        label="Office network",
        queryset=OfficeNetwork.objects.none(),
        empty_label=None,
        help_text="The region and office network the computer is created in. Only turned-on regions are listed.",
    )

    class Meta:
        model = VirtualMachine
        fields = ("name", "office_network", "user", "current_profile")

    def __init__(self, *args, leadership=None, **kwargs):
        self.leadership = leadership
        super(DesktopCreateForm, self).__init__(*args, **kwargs)
        self.fields["name"].required = True
        self.fields["name"].label = "Desktop name"
        self.fields["name"].help_text = "Windows 11 Pro. Billing is pay-as-you-go."
        if leadership is not None:
            networks = leadership_office_network_queryset(leadership)
            self.fields["office_network"].queryset = networks
            self.fields["office_network"].help_text = (
                "Only office networks in the regions you selected. Bandwidth stays with the superadmin."
            )
            if not self.is_bound and networks.exists():
                self.fields["office_network"].initial = networks.first().pk
            self.fields["user"].queryset = leadership_worker_queryset(leadership)
            self.fields["user"].help_text = "Optional. Assign a worker under this leadership account."
        else:
            self.fields["office_network"].queryset = office_network_queryset()
            if not self.is_bound:
                network = default_network()
                if network is not None:
                    self.fields["office_network"].initial = network.pk
            self.fields["user"].queryset = end_user_queryset()
            self.fields["user"].help_text = "Optional. The desktop is assigned to this user in the dashboard."
        self.fields["user"].required = False
        self.fields["current_profile"].required = False
        self.fields["current_profile"].queryset = VMProfile.objects.select_related("office_network__region").order_by("name")
        self.fields["current_profile"].label_from_instance = lambda profile: "{}{}".format(
            profile.name or "VM profile",
            " · {}".format(profile.office_network) if profile.office_network_id else "",
        )
        self.fields["current_profile"].help_text = (
            "Only profiles for the chosen office network are listed. If there is one match it is selected for you. "
            "Leave empty for 4 vCPU, 8 GB, an 80 GB system disk, and no data disk."
        )

    def clean(self):
        cleaned = super(DesktopCreateForm, self).clean()
        network = cleaned.get("office_network")
        profile = cleaned.get("current_profile")
        if self.leadership is not None and network is None:
            if not leadership_office_network_queryset(self.leadership).exists():
                self.add_error(
                    "office_network",
                    "Select at least one region first, then pick an office network in those regions.",
                )
            return cleaned
        if network is None:
            return cleaned
        if profile is not None and profile.office_network_id and profile.office_network_id != network.pk:
            self.add_error(
                "current_profile",
                "This profile is for {}. Pick a profile made for {}.".format(profile.office_network, network),
            )
        type_id = (profile.instance_type_code if profile else "") or default_desktop_type(network)
        if network.desktop_types and type_id not in network.desktop_types:
            self.add_error(
                "current_profile" if profile else "office_network",
                "{} does not sell this desktop type.".format(network),
            )
        return cleaned

    def clean_name(self):
        name = self.cleaned_data["name"].strip()
        if len(name) > 64:
            raise forms.ValidationError("Use 64 characters or fewer.")
        if name.lower().startswith(("http://", "https://")) or not name[0].isalpha():
            raise forms.ValidationError("Start the name with a letter.")
        return name


OFFICE_NETWORK_CIDR_CHOICES = (
    ("192.168.0.0/16", "192.168.0.0/16"),
    ("172.16.0.0/12", "172.16.0.0/12"),
    ("10.0.0.0/12", "10.0.0.0/12"),
    ("192.168.0.0/24", "192.168.0.0/24"),
    ("172.16.0.0/24", "172.16.0.0/24"),
    ("10.0.0.0/24", "10.0.0.0/24"),
)


class OfficeNetworkCreateForm(forms.Form):
    region = forms.ModelChoiceField(
        label="Region",
        queryset=CloudRegion.objects.none(),
        empty_label=None,
        help_text="The office network is created in this Alibaba region. Only turned-on regions are listed.",
    )
    name = forms.CharField(
        label="Office network name",
        min_length=2,
        max_length=255,
        help_text="Shown in the dashboard and on Alibaba. Start with a letter.",
    )
    vpc_type = forms.ChoiceField(
        label="Network type",
        choices=(
            ("standard", "Advanced"),
            ("basic", "Basic"),
        ),
        initial="standard",
        help_text="Advanced needs a CIDR block. Basic is simpler and may not need one.",
    )
    cidr_block = forms.ChoiceField(
        label="CIDR block",
        choices=OFFICE_NETWORK_CIDR_CHOICES,
        initial="192.168.0.0/16",
        required=False,
        help_text="Required for Advanced. Each office network in the same region should use a different block.",
    )
    enable_internet = forms.BooleanField(
        label="Enable internet access",
        required=False,
        initial=True,
        help_text="Turn on public internet for computers in this network. Premium bandwidth is set after create.",
    )

    def __init__(self, *args, **kwargs):
        super(OfficeNetworkCreateForm, self).__init__(*args, **kwargs)
        regions = CloudRegion.objects.filter(enabled=True).order_by("name", "region_id")
        self.fields["region"].queryset = regions
        self.fields["region"].label_from_instance = lambda region: (
            "{} ({})".format(region.name, region.region_id)
            if region.name and region.name != region.region_id
            else region.region_id
        )
        if not self.is_bound and regions.exists():
            self.fields["region"].initial = regions.first().pk

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if name.lower().startswith(("http://", "https://")):
            raise forms.ValidationError("Do not start the name with http:// or https://.")
        if name and not (name[0].isalpha() or "\u4e00" <= name[0] <= "\u9fff"):
            raise forms.ValidationError("Start the name with a letter.")
        return name

    def clean(self):
        cleaned = super(OfficeNetworkCreateForm, self).clean()
        if cleaned.get("vpc_type") == "standard" and not cleaned.get("cidr_block"):
            self.add_error("cidr_block", "Pick a CIDR block for an Advanced office network.")
        return cleaned


class OfficeNetworkMigrateForm(forms.Form):
    desktops = forms.ModelMultipleChoiceField(
        label="Computers to move",
        queryset=VirtualMachine.objects.none(),
        required=True,
        widget=forms.CheckboxSelectMultiple,
        help_text="Move these computers into another office network. Prefer Stopped computers.",
    )
    target_network = forms.ModelChoiceField(
        label="Move to office network",
        queryset=OfficeNetwork.objects.none(),
        empty_label=None,
        help_text="The computers will use this network's bandwidth plan after the move.",
    )

    def __init__(self, *args, source_network=None, **kwargs):
        super(OfficeNetworkMigrateForm, self).__init__(*args, **kwargs)
        self.source_network = source_network
        desktops = VirtualMachine.objects.none()
        targets = office_network_queryset()
        if source_network is not None:
            desktops = (
                VirtualMachine.objects.exclude(vm_id="")
                .exclude(vm_id__isnull=True)
                .filter(directory_id=source_network.directory_id)
                .order_by("name", "id")
            )
            targets = targets.exclude(pk=source_network.pk)
        self.fields["desktops"].queryset = desktops
        self.fields["desktops"].label_from_instance = lambda vm: "{} · {} ({})".format(
            vm.name or "Untitled",
            vm.get_status_display(),
            vm.vm_id,
        )
        self.fields["target_network"].queryset = targets
        if not self.is_bound and targets.exists():
            self.fields["target_network"].initial = targets.first().pk


class OfficeNetworkForm(forms.Form):
    bandwidth_mode = forms.ChoiceField(
        label="Plan",
        choices=(
            ("basic", "No premium"),
            ("premium", "Premium"),
        ),
        initial="basic",
        widget=forms.RadioSelect,
    )
    bandwidth_mbps = forms.IntegerField(
        label="Peak (Mbps)",
        min_value=2,
        max_value=1000,
        initial=10,
        widget=forms.NumberInput(attrs={"step": 1, "min": 2, "max": 1000, "class": "form-control"}),
    )
    internet_charge_type = forms.ChoiceField(
        label="Billing",
        choices=(
            ("PayByTraffic", "Pay by data transfer"),
            ("PayByBandwidth", "Pay by bandwidth"),
        ),
        initial="PayByTraffic",
        widget=forms.Select(attrs={"class": "form-select"}),
    )

    def __init__(self, *args, bandwidth=None, **kwargs):
        super(OfficeNetworkForm, self).__init__(*args, **kwargs)
        self.fields["bandwidth_mode"].guide = BANDWIDTH_GUIDE
        self.fields["internet_charge_type"].guide = BANDWIDTH_BILLING_GUIDE
        if bandwidth and not self.is_bound:
            self.fields["bandwidth_mode"].initial = bandwidth.get("mode") or "basic"
            self.fields["bandwidth_mbps"].initial = bandwidth.get("mbps") or 10
            self.fields["internet_charge_type"].initial = bandwidth.get("charge") or "PayByTraffic"

    def clean(self):
        cleaned = super(OfficeNetworkForm, self).clean()
        if cleaned.get("bandwidth_mode") != "premium":
            cleaned["bandwidth_mbps"] = 10
            cleaned["internet_charge_type"] = "PayByTraffic"
            self._errors.pop("bandwidth_mbps", None)
            self._errors.pop("internet_charge_type", None)
            return cleaned
        peak = cleaned.get("bandwidth_mbps")
        if peak is not None and (peak < 2 or peak > 1000):
            self.add_error("bandwidth_mbps", "Use 2 to 1000 Mbps.")
        return cleaned


class RegionSelectForm(forms.Form):
    regions = forms.ModelMultipleChoiceField(
        label="Regions in use",
        queryset=CloudRegion.objects.none(),
        required=False,
        widget=forms.CheckboxSelectMultiple,
        help_text="Tick every region you create computers in. Saving loads each ticked region's office networks and desktop types from Alibaba.",
    )

    def __init__(self, *args, **kwargs):
        super(RegionSelectForm, self).__init__(*args, **kwargs)
        self.fields["regions"].queryset = CloudRegion.objects.exclude(
            name__icontains="closed down", enabled=False,
        ).order_by("name", "region_id")
        self.fields["regions"].label_from_instance = lambda region: (
            "{} ({})".format(region.name, region.region_id) if region.name and region.name != region.region_id
            else region.region_id
        )
        if not self.is_bound:
            self.fields["regions"].initial = list(CloudRegion.objects.filter(enabled=True).values_list("pk", flat=True))

    def clean_regions(self):
        chosen = self.cleaned_data["regions"]
        chosen_ids = {region.pk for region in chosen}
        blocked = []
        for region in CloudRegion.objects.filter(enabled=True).exclude(pk__in=chosen_ids):
            count = VirtualMachine.objects.filter(region=region.region_id).exclude(vm_id="").count()
            if count:
                blocked.append("{} still has {} computer{}".format(region, count, "" if count == 1 else "s"))
        if blocked:
            raise forms.ValidationError(
                "{}. Delete them first or keep the region ticked.".format("; ".join(blocked))
            )
        if not chosen:
            raise forms.ValidationError("Tick at least one region.")
        return chosen


WEBSITE_GUIDE = [
    {
        "title": "Blacklist.",
        "text": "Type the site people open, such as youtube.com. The dashboard also covers www and the other addresses that site uses. One row per website.",
    },
    {
        "title": "Whitelist.",
        "text": "Only the listed sites open. Everything else is blocked, so include every site the work needs.",
    },
    {
        "title": "Who it covers.",
        "text": "This is the shared list. It applies to new computers and to computers that do not have their own list yet. Open a computer and choose Websites to give that computer a different list.",
    },
    {
        "title": "Keep the list working.",
        "text": "On each computer, open the detail page and choose Lock Secure DNS while it is Running. That stops Chrome and Edge from looking up websites on their own and walking around the list.",
    },
]

DESKTOP_WEBSITE_GUIDE = [
    {
        "title": "Blacklist.",
        "text": "Type the site people open, such as youtube.com. The dashboard also covers www and the other addresses that site uses. One row per website.",
    },
    {
        "title": "Whitelist.",
        "text": "Only the listed sites open. Everything else is blocked, so include every site the work needs.",
    },
    {
        "title": "This computer only.",
        "text": "Saving changes this computer and leaves the others as they are. The first save copies the shared list. A blacklist and a whitelist cannot be used together.",
    },
    {
        "title": "Keep the list working.",
        "text": "After you save, open this computer's detail page and choose Lock Secure DNS while it is Running. Close Chrome and Edge once after that. Do the same on every computer that uses a website list.",
    },
]

RESERVED_WEBSITE_DOMAINS = (
    "gws.aliyun",
    "aliyun.com",
    "alicdn.com",
    "aliyunpds.com",
    "aliyuncds.com",
    "aliyuncs.com",
)


def normalize_website(line):
    text = (line or "").strip().lower()
    if "://" in text:
        text = text.split("://", 1)[1]
    text = text.split("/")[0].split("?")[0].split(":")[0]
    return text


def valid_website(domain):
    if domain.startswith("*."):
        name = domain[2:]
    else:
        name = domain
    if not name or "*" in name or " " in name:
        return False
    labels = name.split(".")
    if len(labels) < 2:
        return False
    for label in labels:
        if not label or label.startswith("-") or label.endswith("-"):
            return False
        if not re.fullmatch(r"[a-z0-9-]+", label):
            return False
    return True


def reserved_website(domain):
    name = domain[2:] if domain.startswith("*.") else domain
    return any(name == item or name.endswith("." + item) for item in RESERVED_WEBSITE_DOMAINS)


class RegionPolicyForm(forms.Form):
    policy_group_id = forms.ChoiceField(
        label="Recording policy",
        choices=[],
        required=False,
        help_text="Applied to new computers in this region. Policies only work in their own region.",
    )
    website_mode = forms.ChoiceField(
        label="Website access",
        choices=(
            ("off", "No restriction"),
            ("blacklist", "Blacklist these websites"),
            ("whitelist", "Whitelist these websites"),
        ),
        initial="off",
        help_text="Type the website, such as youtube.com. www and the site's other addresses are included.",
    )

    def __init__(self, *args, policies=None, **kwargs):
        super(RegionPolicyForm, self).__init__(*args, **kwargs)
        self.fields["policy_group_id"].choices = [("", "Alibaba default policy")] + list(policies or [])
        self.fields["website_mode"].guide = WEBSITE_GUIDE


class LeadershipRegionWebsiteForm(forms.Form):
    policy_group_id = forms.ChoiceField(
        label="Recording policy",
        choices=[],
        required=False,
        help_text="Used by your computers in this region. Other accounts keep their own recording policy.",
    )
    website_mode = forms.ChoiceField(
        label="Website access",
        choices=(
            ("off", "No restriction"),
            ("blacklist", "Blacklist these websites"),
            ("whitelist", "Whitelist these websites"),
        ),
        initial="off",
        help_text="Type the website, such as youtube.com. www and the site's other addresses are included. This list is for your computers in this region. Other accounts are not changed.",
    )

    def __init__(self, *args, policies=None, **kwargs):
        super(LeadershipRegionWebsiteForm, self).__init__(*args, **kwargs)
        self.fields["policy_group_id"].choices = [("", "Alibaba default policy")] + list(policies or [])
        self.fields["website_mode"].guide = DESKTOP_WEBSITE_GUIDE


class DesktopWebsiteForm(forms.Form):
    website_mode = forms.ChoiceField(
        label="Website access",
        choices=(
            ("off", "No restriction"),
            ("blacklist", "Blacklist these websites"),
            ("whitelist", "Whitelist these websites"),
        ),
        initial="off",
        help_text="Type the website, such as youtube.com. www and the site's other addresses are included. Other computers are not changed.",
    )

    def __init__(self, *args, **kwargs):
        super(DesktopWebsiteForm, self).__init__(*args, **kwargs)
        self.fields["website_mode"].guide = DESKTOP_WEBSITE_GUIDE


class WebsiteRuleForm(forms.Form):
    domain = forms.CharField(
        label="Website",
        required=False,
        max_length=253,
        widget=forms.TextInput(attrs={
            "placeholder": "youtube.com",
            "class": "form-control",
            "autocomplete": "off",
        }),
    )


WebsiteRuleFormSet = formset_factory(
    WebsiteRuleForm,
    extra=1,
    can_delete=True,
    max_num=299,
    validate_max=True,
)


YOUTUBE_WEBSITES = (
    "youtube.com",
    "*.youtube.com",
    "youtu.be",
    "*.googlevideo.com",
)


def website_root(domain):
    name = domain[2:] if domain.startswith("*.") else domain
    if name.startswith("www."):
        name = name[4:]
    return name


def expand_websites(domains):
    """Turn a normal website name into every address that site actually uses."""
    expanded = []
    for domain in domains:
        root = website_root(domain)
        if root in ("youtube.com", "youtu.be", "googlevideo.com", "youtube-nocookie.com"):
            additions = YOUTUBE_WEBSITES
        elif domain.startswith("*."):
            additions = (domain[2:], domain)
        else:
            additions = (domain, "*." + domain)
        for item in additions:
            if item not in expanded:
                expanded.append(item)
    return expanded


def display_websites(domains):
    """Show one row for a site, not the extra addresses added on save."""
    remaining = []
    for domain in domains:
        if domain not in remaining:
            remaining.append(domain)
    shown = []
    if set(YOUTUBE_WEBSITES) <= set(remaining):
        shown.append("youtube.com")
        remaining = [domain for domain in remaining if domain not in YOUTUBE_WEBSITES]
    seen = set()
    for domain in remaining:
        root = website_root(domain)
        if root in seen:
            continue
        seen.add(root)
        shown.append(root if root in remaining else domain)
    return shown


def website_domains(formset):
    """Domains to save. None means a row is invalid."""
    domains = []
    failed = False
    for item in formset:
        if not hasattr(item, "cleaned_data"):
            failed = True
            continue
        if item.cleaned_data.get("DELETE"):
            continue
        raw = item.cleaned_data.get("domain") or ""
        domain = normalize_website(raw)
        if not domain or domain in domains:
            continue
        if not valid_website(domain):
            item.add_error("domain", "Use a domain such as youtube.com or *.youtube.com.")
            failed = True
            continue
        if reserved_website(domain):
            item.add_error("domain", "Alibaba always allows {}, so a rule for it has no effect.".format(domain))
            failed = True
            continue
        domains.append(domain)
    if failed:
        return None
    return expand_websites(domains)


class DesktopSpecForm(forms.Form):
    desktop_type = forms.ChoiceField(
        label="Desktop type",
        choices=[],
        help_text="CPU, memory, and GPU change together. A computer stays in its own family.",
    )
    system_disk = forms.IntegerField(
        label="System disk (GiB)",
        help_text="Can only grow, in steps of 10 GiB. Alibaba accepts 80 to 500 GiB when you change it.",
    )
    data_disk = forms.IntegerField(
        label="Data disk (GiB)",
        help_text="Can only grow, in steps of 10 GiB. Leave 0 if this computer has no data disk.",
    )

    def __init__(self, desktop, *args, **kwargs):
        self.desktop = desktop
        super(DesktopSpecForm, self).__init__(*args, **kwargs)
        family = desktop_type_family(desktop.desktop_type)
        choices = family_type_choices(desktop.desktop_type)
        network = OfficeNetwork.objects.filter(directory_id=desktop.directory_id).first()
        if network is not None and network.desktop_types:
            sold = set(network.desktop_types) | {desktop.desktop_type}
            choices = [
                (group, [option for option in options if option[0] in sold])
                for group, options in choices
            ]
            choices = [(group, options) for group, options in choices if options]
        if choices:
            self.fields["desktop_type"].choices = choices
            self.fields["desktop_type"].initial = desktop.desktop_type
        else:
            self.fields["desktop_type"].choices = [("", "Sync this desktop from Alibaba first")]
            self.fields["desktop_type"].disabled = True
        data_floor = SPEC_DATA_MIN.get(family, SPEC_DATA_MIN["office"])
        self.fields["system_disk"].initial = desktop.system_disk
        self.fields["data_disk"].initial = desktop.data_disk
        self.fields["system_disk"].widget.attrs.update({
            "step": DISK_STEP,
            "min": desktop.system_disk or SPEC_SYSTEM_MIN,
            "max": max(SPEC_SYSTEM_MAX, desktop.system_disk or 0),
        })
        self.fields["data_disk"].widget.attrs.update({
            "step": DISK_STEP,
            "min": desktop.data_disk or 0,
            "max": max(SPEC_DATA_MAX, desktop.data_disk or 0),
        })
        self.fields["data_disk"].help_text = (
            "Can only grow, in steps of 10 GiB. A new data disk starts at {} GiB and can reach {} GiB. "
            "Keep the current size, including 0, to leave the disk unchanged."
        ).format(data_floor, SPEC_DATA_MAX)

    def clean(self):
        cleaned = super(DesktopSpecForm, self).clean()
        desktop = self.desktop
        family = desktop_type_family(desktop.desktop_type)
        type_id = cleaned.get("desktop_type") or desktop.desktop_type
        system_disk = cleaned.get("system_disk")
        data_disk = cleaned.get("data_disk")
        if system_disk is None or data_disk is None:
            return cleaned
        if not desktop.vm_id:
            raise forms.ValidationError("This desktop has no Alibaba computer yet.")
        if not desktop.desktop_type or desktop.desktop_type not in DESKTOP_TYPE_SPECS:
            raise forms.ValidationError("Sync this desktop from Alibaba so its type is known, then change it.")
        if desktop.status in ("Upgrading", "Updating"):
            raise forms.ValidationError(
                "This computer is still updating. Wait until the progress bar finishes before changing it again."
            )
        if desktop.status != "Stopped":
            raise forms.ValidationError(
                "Stop this computer first. It is currently {}.".format(desktop.get_status_display())
            )
        if type_id != desktop.desktop_type and desktop_type_family(type_id) != family:
            self.add_error("desktop_type", "Stay in the same family. This computer can only move to another size in its own list.")
        data_floor = SPEC_DATA_MIN.get(family, SPEC_DATA_MIN["office"])
        if not valid_grown_disk(system_disk, desktop.system_disk, SPEC_SYSTEM_MIN, SPEC_SYSTEM_MAX):
            self.add_error(
                "system_disk",
                "Keep {} GiB, or grow it to {}–{} GiB in steps of 10. Disks cannot shrink.".format(
                    desktop.system_disk, max(SPEC_SYSTEM_MIN, desktop.system_disk or 0), SPEC_SYSTEM_MAX,
                ),
            )
        if not valid_grown_disk(data_disk, desktop.data_disk, data_floor, SPEC_DATA_MAX):
            self.add_error(
                "data_disk",
                "Keep {} GiB, or grow it from {} GiB up to {} GiB in steps of 10. Disks cannot shrink.".format(
                    desktop.data_disk, max(data_floor, (desktop.data_disk or 0) + DISK_STEP if desktop.data_disk else data_floor), SPEC_DATA_MAX,
                ),
            )
        changed = (
            type_id != desktop.desktop_type
            or system_disk != desktop.system_disk
            or data_disk != desktop.data_disk
        )
        if not changed and not self.errors:
            raise forms.ValidationError("Change the desktop type or a disk size.")
        if changed and desktop.pk:
            recent = ActivityLog.objects.filter(virtual_machine=desktop, action="Resize").order_by("-created").first()
            if recent and timezone.now() - recent.created < timedelta(minutes=SPEC_CHANGE_WAIT_MINUTES):
                raise forms.ValidationError("Wait 5 minutes between specification changes.")
        cleaned["desktop_type"] = type_id
        return cleaned


class VirtualMachineForm(forms.ModelForm):
    office_network = forms.ModelChoiceField(
        label="Office network",
        queryset=OfficeNetwork.objects.none(),
        empty_label=None,
        required=False,
        help_text="Moving a cloud computer to another office network uses Alibaba MigrateDesktops. Prefer Stopped.",
    )

    class Meta:
        model = VirtualMachine
        fields = ("name", "office_network", "user", "current_profile", "leadership")

    def __init__(self, *args, leadership=None, allow_network_move=True, **kwargs):
        self.leadership = leadership
        self.allow_network_move = allow_network_move
        super(VirtualMachineForm, self).__init__(*args, **kwargs)
        if leadership is not None:
            users = leadership_worker_queryset(
                leadership,
                include_user_id=self.instance.user_id if self.instance.pk else None,
            )
        else:
            users = end_user_queryset()
            if self.instance.pk and self.instance.user_id and self.instance.user_id not in users.values_list("pk", flat=True):
                users = User.objects.filter(pk=self.instance.user_id) | users
        self.fields['user'].queryset = users.order_by("username")
        self.fields['current_profile'].queryset = VMProfile.objects.select_related("office_network").order_by('name')
        self.fields['current_profile'].label_from_instance = lambda profile: "{}{}".format(
            profile.name or "VM profile",
            " · {}".format(profile.office_network) if profile.office_network_id else "",
        )
        if not allow_network_move and "office_network" in self.fields:
            del self.fields["office_network"]
        else:
            if leadership is not None:
                networks = leadership_office_network_queryset(
                    leadership,
                    include_directory_id=self.instance.directory_id if self.instance.pk else None,
                )
                self.fields["office_network"].help_text = (
                    "Assign this computer to an office network in your selected regions. "
                    "Premium bandwidth and Mbps stay with the superadmin."
                )
            else:
                networks = office_network_queryset()
                if self.instance.pk and self.instance.directory_id:
                    networks = (
                        networks | OfficeNetwork.objects.filter(directory_id=self.instance.directory_id)
                    ).distinct()
            self.fields["office_network"].queryset = networks
            if self.instance.pk and self.instance.directory_id and not self.is_bound:
                current = OfficeNetwork.objects.filter(directory_id=self.instance.directory_id).first()
                if current is not None:
                    self.fields["office_network"].initial = current.pk
            if not self.instance.vm_id:
                self.fields["office_network"].help_text = (
                    "This computer has no cloud ID yet, so the office network cannot be changed here."
                )
                self.fields["office_network"].disabled = True
        if 'name' in self.fields:
            self.fields['name'].label = "Desktop name"
            self.fields['name'].help_text = "Saved here and on Alibaba, so sync keeps this name."
        if "leadership" in self.fields:
            if leadership is not None:
                # Leadership accounts cannot reassign ownership away from themselves.
                del self.fields["leadership"]
            else:
                self.fields["leadership"].required = False
                self.fields["leadership"].queryset = Leadership.objects.filter(is_active=True).select_related("company").order_by(
                    "company__name", "display_name", "user__username"
                )
                self.fields["leadership"].help_text = "Which leadership account owns this computer."

    def clean_name(self):
        name = (self.cleaned_data.get("name") or "").strip()
        if not name:
            raise forms.ValidationError("Enter a desktop name.")
        if len(name) > 64:
            raise forms.ValidationError("Use 64 characters or fewer.")
        if name.lower().startswith(("http://", "https://")) or not name[0].isalpha():
            raise forms.ValidationError("Start the name with a letter.")
        return name

    def clean(self):
        cleaned = super(VirtualMachineForm, self).clean()
        network = cleaned.get("office_network")
        profile = cleaned.get("current_profile")
        if (
            network is not None
            and profile is not None
            and profile.office_network_id
            and profile.office_network_id != network.pk
        ):
            self.add_error(
                "current_profile",
                "This profile is for {}. Pick a profile for {} or change the office network.".format(
                    profile.office_network, network,
                ),
            )
        return cleaned


DESKTOP_TYPE_GUIDE = [
    {
        "title": "General Office.",
        "text": "Everyday work: browser, Office, email, and light applications. CPU and RAM only, no GPU. Sold outside mainland China, including Singapore.",
    },
    {
        "title": "Enterprise Office.",
        "text": "The mainland China office type. CPU and RAM only, no GPU. It is not the same family as General Office, so a computer cannot move between them.",
    },
    {
        "title": "High Frequency Office.",
        "text": "A faster CPU for office work. CPU and RAM only, no GPU. Sold in some China regions, Hong Kong, and Tokyo.",
    },
    {
        "title": "Cloud Computer Graphics.",
        "text": "One size: 8 vCPU, 16 GiB memory, 4 GiB GPU. The GPU is an NVIDIA RTX 5880. It can later move up to Graphics Workstation (Ultimate).",
    },
    {
        "title": "Graphics Workstation (Ultimate).",
        "text": "Design, 3D, and video. The GPU is an NVIDIA RTX 5880, from 2 to 24 GiB.",
    },
    {
        "title": "Professional Workstation.",
        "text": "Heavy GPU and AI work. The GPU is an NVIDIA RTX 5880, from 48 GiB upward. It cannot be changed into the other graphics families.",
    },
    {
        "title": "Enterprise Graphics.",
        "text": "Graphics sizes sold in some China regions, Hong Kong, Tokyo, and Frankfurt. The GPU is an NVIDIA A10, from 2 to 8 GiB. No GPU is not an option in this family.",
    },
    {
        "title": "Graphics Workstation (Basic).",
        "text": "The lower graphics sizes. The GPU is an NVIDIA T4, from 2 to 16 GiB. It cannot be changed into an RTX 5880 computer.",
    },
]

SYSTEM_DISK_GUIDE = [
    {
        "title": "What it stores.",
        "text": "Windows and installed programs. User files can also live here, but a data disk keeps them separate.",
    },
    {
        "title": "Size.",
        "text": "60 to 2040 GiB, in steps of 10. Windows 11 Pro is a 50 GiB image, so the disk must be greater than 50 GiB.",
    },
    {
        "title": "After purchase.",
        "text": "The disk can only grow. A specification change accepts 80 to 500 GiB.",
    },
]

DATA_DISK_GUIDE = [
    {
        "title": "What it stores.",
        "text": "Extra space for files. It does not hold Windows. 0 means the computer has no data disk.",
    },
    {
        "title": "Size.",
        "text": "Use 0 for no data disk. A custom data disk is 50 to 2040 GiB, in steps of 10.",
    },
    {
        "title": "After purchase.",
        "text": "The disk can only grow, up to 1020 GiB. A new data disk starts at 20 GiB on an office computer and 40 GiB on a graphics computer.",
    },
]


BANDWIDTH_GUIDE = [
    {
        "title": "Internet.",
        "text": "A computer reaches the internet through its office network's premium bandwidth. No premium leaves it without internet.",
    },
    {
        "title": "Shared peak.",
        "text": "Each office network has one plan. Every computer in that office network shares this one peak, so two busy computers split it. Other office networks have their own plan.",
    },
    {
        "title": "Billing.",
        "text": "After you turn on premium, pick Pay by data transfer or Pay by bandwidth on Bandwidth billing. Use the i next to that field for the difference. Choosing no premium on this page removes the plan.",
    },
]

BANDWIDTH_BILLING_GUIDE = [
    {
        "title": "Pay by data transfer.",
        "text": "You pay for downloads into the computers (inbound traffic), such as files, Windows updates, or video. Uploading from the computer and normal browsing outbound are not charged that way. Best value for light or uneven office use.",
    },
    {
        "title": "Pay by bandwidth.",
        "text": "You pay for the peak Mbps for every hour the plan exists, even when every computer is stopped or idle. Traffic volume does not change the bill. Better only when people pull a lot of data steadily all day.",
    },
    {
        "title": "Which to pick.",
        "text": "For one customer or a few users, start with Pay by data transfer and a low peak such as 10 Mbps. Switch to Pay by bandwidth only if the monthly traffic bill stays higher than a fixed peak plan.",
    },
    {
        "title": "Changing the method.",
        "text": "Alibaba replaces the current premium plan when you switch billing method. The peak is still shared by every computer in this office network.",
    },
]


class VMProfileForm(forms.ModelForm):
    office_network = forms.ModelChoiceField(
        label="Office network",
        queryset=OfficeNetwork.objects.none(),
        empty_label=None,
        help_text="Region and office network this profile creates computers in. The desktop type list follows it.",
    )
    instance_type_code = forms.ChoiceField(
        label="Desktop type",
        choices=DESKTOP_TYPE_CHOICES,
        initial="eds.general.4c8g",
        help_text="Only the types Alibaba sells in the chosen office network. Enterprise Office and High Frequency Office are CPU and RAM only. Enterprise Graphics uses an NVIDIA A10.",
    )
    system_disk = forms.IntegerField(
        label="System disk (GiB)",
        min_value=SYSTEM_DISK_MIN,
        max_value=SYSTEM_DISK_MAX,
        initial=80,
        widget=forms.NumberInput(attrs={"step": DISK_STEP, "min": SYSTEM_DISK_MIN, "max": SYSTEM_DISK_MAX}),
        help_text="Custom purchase: 60 to 2040 GiB, in steps of 10. Windows 11 Pro is a 50 GiB image, so the disk must be greater than 50 GiB.",
    )
    data_disk = forms.IntegerField(
        label="Data disk (GiB)",
        min_value=0,
        max_value=DATA_DISK_MAX,
        initial=0,
        widget=forms.NumberInput(attrs={"step": DISK_STEP, "min": 0, "max": DATA_DISK_MAX}),
        help_text="Use 0 for no data disk, or 50 to 2040 GiB in steps of 10.",
    )

    def __init__(self, *args, **kwargs):
        super(VMProfileForm, self).__init__(*args, **kwargs)
        networks = office_network_queryset()
        if self.instance.pk and self.instance.office_network_id:
            networks = networks | OfficeNetwork.objects.filter(pk=self.instance.office_network_id)
        self.fields["office_network"].queryset = networks.distinct()
        if not self.instance.pk and not self.is_bound:
            network = default_network()
            if network is not None:
                self.fields["office_network"].initial = network.pk
        self.fields["instance_type_code"].guide = DESKTOP_TYPE_GUIDE
        self.fields["system_disk"].guide = SYSTEM_DISK_GUIDE
        self.fields["data_disk"].guide = DATA_DISK_GUIDE

    class Meta:
        model = VMProfile
        fields = (
            'name',
            'office_network',
            'instance_type_code',
            'system_disk',
            'data_disk',
        )

    def clean(self):
        cleaned = super(VMProfileForm, self).clean()
        network = cleaned.get("office_network")
        type_id = cleaned.get("instance_type_code")
        if network is not None and type_id and network.desktop_types and type_id not in network.desktop_types:
            self.add_error(
                "instance_type_code",
                "{} does not sell this desktop type. Pick one from the list for that office network.".format(network),
            )
        return cleaned

    def clean_system_disk(self):
        size = self.cleaned_data["system_disk"]
        if not valid_disk_size(size, SYSTEM_DISK_MIN, SYSTEM_DISK_MAX):
            raise forms.ValidationError("Use 60 to 2040 GiB, in steps of 10. It must be greater than the 50 GiB image.")
        return size

    def clean_data_disk(self):
        size = self.cleaned_data["data_disk"]
        if not valid_disk_size(size, DATA_DISK_MIN, DATA_DISK_MAX, allow_zero=True):
            raise forms.ValidationError("Use 0 for no data disk, or 50 to 2040 GiB in steps of 10.")
        return size

    def save(self, commit=True):
        profile = super(VMProfileForm, self).save(commit=False)
        spec = DESKTOP_TYPE_SPECS[profile.instance_type_code]
        profile.cpu = spec["cpu"]
        profile.ram = spec["ram"]
        profile.gpu = spec["gpu"]
        if commit:
            profile.save()
        return profile


WUYING_MODE_CHOICES = [
    ("create", "Create a new Wuying user in Alibaba"),
    ("link", "Link a Wuying user that already exists"),
]

