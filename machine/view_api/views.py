import base64
import hashlib
import hmac
import json
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timedelta, timezone
from functools import wraps
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from django.conf import settings
from django.core.cache import cache
from django.http import JsonResponse
from django.shortcuts import get_object_or_404
from django.views.decorators.http import require_GET, require_POST

from apps.profiles.models import LeadershipRegionPolicy, Profile
from apps.virtuals.choices import (
    DATA_DISK_MAX,
    DATA_DISK_MIN,
    DESKTOP_TYPE_SPECS,
    SYSTEM_DISK_MAX,
    SYSTEM_DISK_MIN,
    valid_disk_size,
)
from apps.virtuals.models import ActivityLog, CloudRegion, OfficeNetwork, VMProfile, VirtualMachine

ACCESS_KEY_ID = settings.ACCESS_KEY_ID
ACCESS_KEY_SECRET = settings.ACCESS_KEY_SECRET
# Used only until regions are synced, and for calls that are not tied to a desktop.
REGION_ID = settings.REGION_ID
DIRECTORY_ID = settings.DIRECTORY_ID

ECD_VERSION = "2020-09-30"
EDS_USER_VERSION = "2021-03-08"
BSS_VERSION = "2017-12-14"
WUYING_DOWNLOAD_URL = "https://www.alibabacloud.com/en/product/cloud-desktop/download-client"
WUYING_WEB_URL = "https://workspace.alibabacloud.com"
# International-site accounts keep Wuying users in Singapore; China-site accounts use eds-user.cn-shanghai.aliyuncs.com.
EDS_USER_HOST = getattr(settings, "EDS_USER_HOST", "eds-user.ap-southeast-1.aliyuncs.com")
EDS_USER_REGION = EDS_USER_HOST.split(".")[1] if EDS_USER_HOST.count(".") >= 2 else REGION_ID
# Billing API home site must match the account. International: business.ap-southeast-1.aliyuncs.com
BSS_HOST = getattr(settings, "BSS_HOST", "business.ap-southeast-1.aliyuncs.com")
BSS_REGION = BSS_HOST.split(".")[1] if BSS_HOST.count(".") >= 2 else "ap-southeast-1"
WINDOWS_11_PRO_IMAGE_ID = "desktopimage-windows-11-64-asp"
WINDOWS_11_PRO_GPU_IMAGE_ID = "desktopimage-windows-11-64-asp-gpu"
WINDOWS_LANGUAGE = "en-US"
DEFAULT_DESKTOP_TYPE = "eds.general.4c8g"
# Mainland China regions do not sell General Office. Enterprise Office is the same 4 vCPU, 8 GB size there.
MAINLAND_DESKTOP_TYPE = "eds.enterprise_office.4c8g"
REGION_WORKERS = 8
FALLBACK_POLICY_GROUP_ID = "system-all-enabled-policy"
STATUS_FROM_CLOUD = {
    "Running": "Running",
    "Stopped": "Stopped",
    "Starting": "Starting",
    "Stopping": "Stopping",
    "Pending": "Creating",
    "Rebuilding": "Creating",
    "Updating": "Upgrading",
    "Upgrading": "Upgrading",
    "FotaUpdating": "Upgrading",
    "Expired": "Error",
}
RELEASED_STATUSES = {"Deleting", "Deleted", "Releasing", "Released"}
LIVE_CLOUD_STATUSES = {
    "Running",
    "Stopped",
    "Starting",
    "Stopping",
    "Pending",
    "Rebuilding",
    "Updating",
    "Upgrading",
    "FotaUpdating",
}


def mark_desktop_released(vm_id):
    if vm_id:
        cache.set("ecd-released:{}".format(vm_id), True, 2 * 60 * 60)


def desktop_was_released(vm_id):
    if not vm_id:
        return False
    if cache.get("ecd-released:{}".format(vm_id)):
        return True
    cutoff = datetime.now(timezone.utc) - timedelta(hours=2)
    released = ActivityLog.objects.filter(
        cloud_id=vm_id,
        action="Delete",
        created__gte=cutoff,
    ).exists()
    if released:
        cache.set("ecd-released:{}".format(vm_id), True, 2 * 60 * 60)
    return released


class AlibabaApiError(Exception):
    def __init__(self, message, code=""):
        super().__init__(message)
        self.code = code


def login_required_json(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"detail": "Login required."}, status=401)
        return view(request, *args, **kwargs)

    return wrapper


def staff_required_json(view):
    @wraps(view)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({"detail": "Login required."}, status=401)
        if not (request.user.is_staff or request.user.is_superuser):
            return JsonResponse({"detail": "Admin only."}, status=403)
        return view(request, *args, **kwargs)

    return wrapper


def percent_encode(value):
    encoded = quote(str(value), safe="")
    return encoded.replace("+", "%20").replace("*", "%2A").replace("%7E", "~")


_active_region = ContextVar("alibaba_region", default="")


def current_region():
    return _active_region.get() or REGION_ID


@contextmanager
def in_region(region_id):
    token = _active_region.set(region_id or "")
    try:
        yield
    finally:
        _active_region.reset(token)


def call_ecd(action, extra=None):
    return call_alibaba("ecd", ECD_VERSION, action, extra)


def call_eds_user(action, extra=None):
    return call_alibaba("eds-user", EDS_USER_VERSION, action, extra, host=EDS_USER_HOST, region=EDS_USER_REGION)


def call_bss(action, extra=None):
    """Billing OpenAPI. Success responses use Code \"200\", unlike ECD."""
    return call_alibaba(
        "business",
        BSS_VERSION,
        action,
        extra,
        host=BSS_HOST,
        region=BSS_REGION,
        allow_code_200=True,
    )


def call_alibaba(service, version, action, extra=None, host=None, region=None, allow_code_200=False):
    region = region or current_region()
    params = {
        "Action": action,
        "Format": "JSON",
        "Version": version,
        "AccessKeyId": ACCESS_KEY_ID,
        "SignatureMethod": "HMAC-SHA1",
        "Timestamp": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "SignatureVersion": "1.0",
        "SignatureNonce": uuid.uuid4().hex,
        "RegionId": region,
    }
    if extra:
        params.update(extra)

    canonical = "&".join(
        f"{percent_encode(key)}={percent_encode(params[key])}" for key in sorted(params)
    )
    string_to_sign = f"GET&%2F&{percent_encode(canonical)}"
    digest = hmac.new(
        f"{ACCESS_KEY_SECRET}&".encode("utf-8"),
        string_to_sign.encode("utf-8"),
        hashlib.sha1,
    ).digest()
    params["Signature"] = base64.b64encode(digest).decode("utf-8")
    query = "&".join(
        f"{percent_encode(key)}={percent_encode(params[key])}" for key in sorted(params)
    )
    host = host or f"{service}.{region}.aliyuncs.com"
    request = Request(f"https://{host}/?{query}")

    try:
        with urlopen(request, timeout=20) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        try:
            payload = json.loads(raw)
        except json.JSONDecodeError:
            payload = {"Message": raw or exc.reason}
        raise AlibabaApiError(
            payload.get("Message") or "Alibaba Cloud request failed.",
            payload.get("Code") or str(exc.code),
        ) from exc
    except URLError as exc:
        raise AlibabaApiError(f"Could not reach Alibaba Cloud: {exc.reason}") from exc
    except TimeoutError as exc:
        raise AlibabaApiError("Could not reach Alibaba Cloud: timed out") from exc

    if payload.get("Success") is False:
        raise AlibabaApiError(
            payload.get("Message") or "Alibaba Cloud request failed.",
            payload.get("Code") or "",
        )
    code = payload.get("Code")
    if code and not (allow_code_200 and str(code) in {"200", "OK", "Success"}):
        raise AlibabaApiError(payload.get("Message") or "Alibaba Cloud request failed.", code)
    return payload


def parse_money_amount(value):
    if value is None:
        return None
    text = str(value).strip().replace(",", "")
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        return None


def query_account_balance():
    """Live Alibaba account balance from QueryAccountBalance."""
    payload = call_bss("QueryAccountBalance")
    data = payload.get("Data") or {}
    available = parse_money_amount(data.get("AvailableAmount"))
    cash = parse_money_amount(data.get("AvailableCashAmount"))
    credit = parse_money_amount(data.get("CreditAmount"))
    currency = (data.get("Currency") or "USD").strip().upper() or "USD"
    return {
        "available": available,
        "cash": cash,
        "credit": credit,
        "currency": currency,
        "available_raw": data.get("AvailableAmount") or "",
        "cash_raw": data.get("AvailableCashAmount") or "",
        "credit_raw": data.get("CreditAmount") or "",
    }


def _bss_items(payload):
    data = payload.get("Data") or {}
    items = ((data.get("Items") or {}).get("Item")) or data.get("Items") or []
    if isinstance(items, dict):
        items = [items]
    return data, items


def query_bill_overview(billing_cycle):
    """Product-level bill totals for one YYYY-MM cycle."""
    payload = call_bss("QueryBillOverview", {"BillingCycle": billing_cycle})
    _data, items = _bss_items(payload)
    rows = []
    outstanding = 0.0
    paid = 0.0
    after_tax = 0.0
    currency = "USD"
    for item in items:
        currency = (item.get("Currency") or currency or "USD").strip().upper() or "USD"
        row_outstanding = parse_money_amount(item.get("OutstandingAmount")) or 0.0
        row_paid = parse_money_amount(item.get("PaymentAmount")) or 0.0
        row_after_tax = parse_money_amount(item.get("AfterTaxAmount")) or 0.0
        outstanding += row_outstanding
        paid += row_paid
        after_tax += row_after_tax
        rows.append({
            "product": item.get("ProductName") or item.get("ProductCode") or "Bill",
            "detail": item.get("ProductDetail") or "",
            "outstanding": row_outstanding,
            "paid": row_paid,
            "after_tax": row_after_tax,
            "currency": currency,
        })
    return {
        "cycle": billing_cycle,
        "currency": currency,
        "outstanding": outstanding,
        "paid": paid,
        "after_tax": after_tax,
        "rows": rows,
    }


def query_bill_statuses(billing_cycle):
    """Settlement bill rows for one YYYY-MM cycle, including PayUnclear / PayUnsettle."""
    rows = []
    page = 1
    while page <= 20:
        payload = call_bss("QueryBill", {
            "BillingCycle": billing_cycle,
            "PageNum": page,
            "PageSize": 100,
        })
        data, items = _bss_items(payload)
        for item in items:
            rows.append({
                "product": item.get("ProductName") or item.get("ProductCode") or "Bill",
                "status": item.get("Status") or "",
                "outstanding": parse_money_amount(item.get("OutstandingAmount")) or 0.0,
                "currency": (item.get("Currency") or "USD").strip().upper() or "USD",
            })
        total = int(data.get("TotalCount") or 0)
        if page * 100 >= total or not items:
            break
        page += 1
    return rows


def list_bundles():
    bundles = []
    next_token = ""
    for _ in range(20):
        extra = {"MaxResults": 100}
        if next_token:
            extra["NextToken"] = next_token
        payload = call_ecd("DescribeBundles", extra)
        bundles.extend(payload.get("Bundles") or [])
        next_token = payload.get("NextToken") or ""
        if not next_token:
            break
    return bundles


def bundle_disks(bundle):
    disks = {}
    for disk in bundle.get("Disks") or []:
        if disk.get("DiskSize") not in (None, ""):
            disks[disk.get("DiskType")] = int(disk["DiskSize"])
    return disks


def default_desktop_type(network=None):
    """The 4 vCPU, 8 GB office type this office network sells."""
    sold = network.desktop_types if network is not None else None
    if sold and DEFAULT_DESKTOP_TYPE not in sold and MAINLAND_DESKTOP_TYPE in sold:
        return MAINLAND_DESKTOP_TYPE
    return DEFAULT_DESKTOP_TYPE


def resolve_desktop_spec(profile, network=None):
    desktop_type = default_desktop_type(network)
    if profile and profile.instance_type_code and profile.instance_type_code.strip():
        desktop_type = profile.instance_type_code.strip()
    spec = DESKTOP_TYPE_SPECS.get(desktop_type)
    if not spec:
        raise AlibabaApiError(
            "This profile has no desktop type Alibaba sells. Edit the profile and pick a desktop type."
        )

    system_disk = int(profile.system_disk or 80) if profile else 80
    data_disk = int(profile.data_disk or 0) if profile else 0
    return desktop_type, spec, system_disk, data_disk


def find_windows_bundle(bundles, image_id, desktop_type, system_disk, data_disk):
    for bundle in bundles:
        if bundle.get("ImageId") != image_id:
            continue
        if bundle.get("DesktopType") != desktop_type:
            continue
        if bundle.get("Language") != WINDOWS_LANGUAGE:
            continue
        disks = bundle_disks(bundle)
        if disks.get("SYSTEM") == system_disk and disks.get("DATA", 0) == data_disk:
            return bundle.get("BundleId") or ""
    return ""


def ensure_windows_bundle(bundles, image_id, desktop_type, system_disk, data_disk):
    bundle_id = find_windows_bundle(bundles, image_id, desktop_type, system_disk, data_disk)
    if bundle_id:
        return bundle_id

    payload = call_ecd(
        "CreateBundle",
        {
            "BundleName": "win11-en-{}-s{}-d{}".format(
                desktop_type.split(".", 1)[-1].replace(".", "-"),
                system_disk,
                data_disk,
            ),
            "ImageId": image_id,
            "DesktopType": desktop_type,
            "RootDiskSizeGib": system_disk,
            "UserDiskSizeGib.1": data_disk,
            "Language": WINDOWS_LANGUAGE,
        },
    )
    bundle_id = (payload.get("BundleId") or "").strip()
    if not bundle_id:
        raise AlibabaApiError("Alibaba did not return a Windows 11 template ID.")
    return bundle_id


def desktop_id_from(payload):
    desktop_ids = payload.get("DesktopId") or []
    if isinstance(desktop_ids, str):
        desktop_ids = [desktop_ids]
    if not desktop_ids:
        raise AlibabaApiError("Alibaba did not return a desktop ID.")
    desktop_id = desktop_ids[0]
    if isinstance(desktop_id, (list, tuple)):
        desktop_id = desktop_id[0]
    return str(desktop_id).strip().strip('[]"')


def desktop_policy_id(region_id=None):
    region_id = region_id or current_region()
    region = CloudRegion.objects.filter(region_id=region_id).first()
    if region and region.policy_group_id:
        return region.policy_group_id
    if region_id == REGION_ID:
        policy_id = (getattr(settings, "POLICY_GROUP_ID", "") or "").strip()
        if policy_id and policy_id != "xxxx":
            return policy_id
    return FALLBACK_POLICY_GROUP_ID


def enabled_networks():
    return list(
        OfficeNetwork.objects.filter(region__enabled=True)
        .exclude(status="Missing")
        .select_related("region")
        .order_by("region__name", "name", "directory_id")
    )


def enabled_region_ids():
    regions = list(CloudRegion.objects.filter(enabled=True).values_list("region_id", flat=True))
    return regions or [REGION_ID]


def default_network():
    networks = enabled_networks()
    for network in networks:
        if network.directory_id == DIRECTORY_ID:
            return network
    if networks:
        return networks[0]
    if DIRECTORY_ID and DIRECTORY_ID != "xxxx":
        return OfficeNetwork.objects.filter(directory_id=DIRECTORY_ID).select_related("region").first()
    return None


def listed(payload, key, inner):
    raw = payload.get(key) or []
    if isinstance(raw, dict):
        raw = raw.get(inner) or []
    if isinstance(raw, dict):
        raw = [raw]
    return [item for item in raw if isinstance(item, dict)]


def sync_region_list():
    payload = call_ecd("DescribeRegions", {"AcceptLanguage": "en-US"})
    seen = []
    for item in listed(payload, "Regions", "Region"):
        region_id = item.get("RegionId") or ""
        if not region_id:
            continue
        region, _created = CloudRegion.objects.get_or_create(region_id=region_id)
        name = item.get("LocalName") or region_id
        if region.name != name:
            region.name = name
            region.save(update_fields=["name", "modified"])
        seen.append(region_id)
    return seen


def describe_office_sites():
    sites = []
    next_token = ""
    for _ in range(10):
        extra = {"MaxResults": 100}
        if next_token:
            extra["NextToken"] = next_token
        payload = call_ecd("DescribeOfficeSites", extra)
        sites.extend(payload.get("OfficeSites") or [])
        next_token = payload.get("NextToken") or ""
        if not next_token:
            break
    return sites


def sold_desktop_types(directory_id):
    payload = call_ecd("DescribeDesktopTypes", {"OfficeSiteId": directory_id, "OrderType": "PostPaid"})
    types = []
    for item in payload.get("DesktopTypes") or []:
        type_id = item.get("DesktopTypeId") or ""
        if type_id in DESKTOP_TYPE_SPECS and type_id not in types:
            types.append(type_id)
    return types


def describe_policy_groups():
    groups = []
    next_token = ""
    for _ in range(10):
        extra = {"MaxResults": 100}
        if next_token:
            extra["NextToken"] = next_token
        payload = call_ecd("DescribePolicyGroups", extra)
        for group in payload.get("DescribePolicyGroups") or []:
            if group.get("PolicyGroupId"):
                groups.append((group["PolicyGroupId"], group.get("Name") or group["PolicyGroupId"]))
        next_token = payload.get("NextToken") or ""
        if not next_token:
            break
    return groups


def describe_policy(policy_id):
    if not policy_id:
        return None
    next_token = ""
    for _ in range(10):
        extra = {"PolicyGroupId": policy_id, "MaxResults": 100}
        if next_token:
            extra["NextToken"] = next_token
        payload = call_ecd("DescribePolicyGroups", extra)
        for group in payload.get("DescribePolicyGroups") or []:
            if group.get("PolicyGroupId") == policy_id:
                return group
        next_token = payload.get("NextToken") or ""
        if not next_token:
            break
    # A region-free policy is stored in Alibaba's center. The desktop region
    # can miss a policy that was just copied there.
    payload = call_alibaba(
        "ecd",
        ECD_VERSION,
        "DescribeCenterPolicyList",
        {
            "PolicyGroupId.1": policy_id,
            "ResourceType": "desktop",
            "BusinessType": 1,
            "MaxResults": 20,
        },
        region="cn-shanghai",
    )
    for group in payload.get("DescribePolicyGroups") or payload.get("Policies") or []:
        if group.get("PolicyGroupId") == policy_id:
            group["ResourceRegionId"] = group.get("ResourceRegionId") or "center"
            return group
    return None


def website_access(policy):
    """How this policy treats websites. Off means every site can open."""
    empty = {"mode": "off", "domains": [], "editable": False, "name": ""}
    if not policy:
        return empty
    rules = policy.get("DomainResolveRule") or []
    if isinstance(rules, dict):
        rules = [rules]
    allows = []
    blocks = []
    catch_all_block = False
    for rule in rules:
        domain = (rule.get("Domain") or "").strip().lower()
        action = (rule.get("Policy") or "").lower()
        if not domain:
            continue
        if domain == "*" and action == "block":
            catch_all_block = True
            continue
        if action == "allow":
            allows.append(domain)
        elif action == "block":
            blocks.append(domain)
    enabled = (policy.get("DomainResolveRuleType") or "off").lower() == "on"
    if enabled and allows and catch_all_block and not blocks:
        mode, domains = "whitelist", allows
    elif enabled and blocks and not allows:
        mode, domains = "blacklist", blocks
    else:
        mode, domains = "off", []
    return {
        "mode": mode,
        "domains": domains,
        "editable": (policy.get("PolicyGroupType") or "") != "SYSTEM",
        "name": policy.get("Name") or "",
    }


def desktop_policy_id_from(desktop):
    policy_id = (desktop.get("PolicyGroupId") or "").strip()
    if policy_id:
        return policy_id
    raw = desktop.get("PolicyGroupIds") or []
    if isinstance(raw, str):
        raw = [raw]
    for item in raw:
        if isinstance(item, dict):
            item = item.get("PolicyGroupId") or ""
        item = (item or "").strip()
        if item:
            return item
    return ""


def fetch_desktop(vm):
    if not vm.vm_id:
        raise AlibabaApiError("This desktop has no Alibaba desktop ID yet.")
    with in_region(vm.region):
        payload = call_ecd("DescribeDesktops", {"DesktopId.1": vm.vm_id, "MaxResults": 1})
    desktops = payload.get("Desktops") or []
    if not desktops:
        raise AlibabaApiError("Alibaba did not return this computer.")
    return desktops[0]


def policy_is_shared(vm, policy_id, policy=None):
    """True when changing this policy would also change another computer or the region default."""
    if not policy_id or policy_id == FALLBACK_POLICY_GROUP_ID:
        return True
    if policy is not None and (policy.get("PolicyGroupType") or "") == "SYSTEM":
        return True
    region = CloudRegion.objects.filter(region_id=vm.region).first()
    if region is not None and region.policy_group_id == policy_id:
        return True
    if LeadershipRegionPolicy.objects.filter(policy_group_id=policy_id).exists():
        return True
    return policy_used_by_others(policy_id, vm)


def policy_used_by_others(policy_id, vm):
    for desktop in describe_desktops():
        if (desktop.get("DesktopId") or "") == (vm.vm_id or ""):
            continue
        if desktop_policy_id_from(desktop) == policy_id:
            return True
    return False


def clone_policy(policy, name):
    policy_id = policy.get("PolicyGroupId") or ""
    if (policy.get("ResourceRegionId") or "") == "center":
        # ClonePolicyGroup cannot see a center policy and returns PolicyGroupId not found.
        payload = call_alibaba(
            "ecd",
            ECD_VERSION,
            "CloneCenterPolicy",
            {
                "PolicyGroupId": policy_id,
                "Name": name,
                "ResourceType": "desktop",
                "BusinessType": 1,
            },
            region="cn-shanghai",
        )
    else:
        payload = call_alibaba(
            "ecd",
            ECD_VERSION,
            "ClonePolicyGroup",
            {"PolicyGroupId": policy_id, "Name": name},
            region=current_region(),
        )
    new_id = (payload.get("PolicyGroupId") or "").strip()
    if not new_id:
        raise AlibabaApiError("Alibaba did not return the new policy.")
    return new_id


def discard_policy(policy_id, resource_region):
    try:
        if resource_region == "center":
            call_alibaba(
                "ecd",
                ECD_VERSION,
                "DeleteCenterPolicy",
                {
                    "PolicyGroupIds.1": policy_id,
                    "ResourceType": "desktop",
                    "BusinessType": 1,
                },
                region="cn-shanghai",
            )
            return
        call_alibaba(
            "ecd",
            ECD_VERSION,
            "DeletePolicyGroup",
            {"PolicyGroupId": policy_id},
            region=current_region(),
        )
    except AlibabaApiError:
        return


def assign_desktop_policy(vm, policy_id, resource_region=""):
    if resource_region == "center":
        # ModifyDesktopsPolicyGroup reports success and leaves a center policy in place.
        payload = call_alibaba(
            "ecd",
            ECD_VERSION,
            "ModifyResourceCenterPolicy",
            {
                "ResourceType": "desktop",
                "ProductType": "desktop",
                "ResourceRegionId": vm.region,
                "ResourceIds.1": vm.vm_id,
                "PolicyGroupType": "general",
                "PolicyGroupIds.1": policy_id,
            },
            region="cn-shanghai",
        )
        for result in payload.get("ModifyResults") or []:
            if result.get("CheckResult") is False:
                raise AlibabaApiError("Alibaba could not attach this website list to the computer.")
    else:
        with in_region(vm.region):
            payload = call_ecd(
                "ModifyDesktopsPolicyGroup",
                {"PolicyGroupId": policy_id, "DesktopId.1": vm.vm_id},
            )
        for result in payload.get("ModifyResults") or []:
            code = (result.get("Code") or "").lower()
            if code and code != "success":
                raise AlibabaApiError(result.get("Message") or "Alibaba could not change this computer's policy.")
    attached = desktop_policy_id_from(fetch_desktop(vm))
    if attached != policy_id:
        raise AlibabaApiError("Alibaba did not switch this computer onto its own website list.")


def leadership_region_policy_row(leadership, region):
    if leadership is None or region is None:
        return None
    return LeadershipRegionPolicy.objects.filter(leadership=leadership, region=region).first()


def leadership_desktop_policy_id(leadership, network):
    """Policy for a new leadership computer: their region list if they saved one, else the shared region policy."""
    network = network_or_default(network)
    row = leadership_region_policy_row(leadership, network.region if network else None)
    if row and row.policy_group_id:
        return row.policy_group_id
    region_id = network.region.region_id if network and network.region_id else None
    return desktop_policy_id(region_id)


def leadership_policy_choices(region):
    """Recording policies a leadership may pick. Hide per-computer and other leadership clones."""
    with in_region(region.region_id):
        groups = describe_policy_groups()
    choices = []
    for policy_id, name in groups:
        label = name or policy_id
        if label.startswith("sites-") or label.startswith("lead-"):
            continue
        choices.append((policy_id, label))
    return choices


def leadership_region_website_access(leadership, region):
    """Current recording policy and website list for this leadership in this region."""
    row = leadership_region_policy_row(leadership, region)
    policy_id = (row.policy_group_id if row else "") or region.policy_group_id or desktop_policy_id(region.region_id)
    source_id = ""
    if row and row.source_policy_group_id:
        source_id = row.source_policy_group_id
    else:
        source_id = region.policy_group_id or desktop_policy_id(region.region_id)
    with in_region(region.region_id):
        policy = describe_policy(policy_id)
    access = website_access(policy)
    access["own_list"] = bool(row and row.policy_group_id)
    access["policy_id"] = policy_id
    access["source_policy_id"] = source_id
    return access


def save_leadership_region_websites(leadership, region, mode, domains, source_policy_id=""):
    """Copy the chosen recording policy for this leadership, then apply websites to their computers.

    Computers that already have their own list, set on that computer, are left alone.
    The shared region policy used by other accounts is not changed.
    """
    source_id = (source_policy_id or "").strip() or region.policy_group_id or desktop_policy_id(region.region_id)
    with in_region(region.region_id):
        source = describe_policy(source_id)
    if source is None:
        raise AlibabaApiError("Alibaba did not return that recording policy.")
    source_is_system = (source.get("PolicyGroupType") or "") == "SYSTEM"
    if source_is_system and mode != "off":
        raise AlibabaApiError(
            "Alibaba's built-in policy cannot take a website list. Choose a custom recording policy first."
        )

    row = leadership_region_policy_row(leadership, region)
    policy_id = (row.policy_group_id if row else "") or ""
    policy = None
    old_policy_id = policy_id
    old_resource = ""
    if policy_id:
        with in_region(region.region_id):
            policy = describe_policy(policy_id)
        if policy is None:
            policy_id = ""
        else:
            old_resource = policy.get("ResourceRegionId") or ""

    stored_source = (row.source_policy_group_id if row else "") or ""
    if row and not stored_source:
        stored_source = region.policy_group_id or desktop_policy_id(region.region_id)
    source_changed = (not row) or stored_source != source_id
    if source_is_system:
        policy_id = source_id
        policy = source
    elif not policy_id or source_changed:
        name = "lead-{}-{}".format(leadership.pk, (source_id or region.region_id or "policy").replace("-", "")[-16:])[:32]
        with in_region(region.region_id):
            policy_id = clone_policy(source, name)
            policy = describe_policy(policy_id)
            try:
                set_website_access(policy_id, mode, domains)
            except AlibabaApiError:
                discard_policy(policy_id, (policy or source).get("ResourceRegionId") or "")
                raise
            policy = describe_policy(policy_id) or policy
    else:
        with in_region(region.region_id):
            set_website_access(policy_id, mode, domains)
            policy = describe_policy(policy_id) or policy

    LeadershipRegionPolicy.objects.update_or_create(
        leadership=leadership,
        region=region,
        defaults={
            "policy_group_id": policy_id,
            "policy_group_name": (policy or {}).get("Name") or policy_id,
            "source_policy_group_id": source_id,
            "source_policy_group_name": source.get("Name") or source_id,
        },
    )

    resource_region = (policy or source).get("ResourceRegionId") or ""
    updated = []
    skipped = []
    failed = []
    computers = VirtualMachine.objects.filter(leadership=leadership, region=region.region_id).exclude(
        vm_id=""
    ).exclude(vm_id__isnull=True)
    for vm in computers:
        try:
            cloud = fetch_desktop(vm)
            current = desktop_policy_id_from(cloud)
            if current == policy_id:
                updated.append(vm)
                continue
            if current and current == old_policy_id:
                assign_desktop_policy(vm, policy_id, resource_region)
                updated.append(vm)
                continue
            with in_region(vm.region):
                current_policy = describe_policy(current) if current else None
            if current and not policy_is_shared(vm, current, current_policy):
                skipped.append(vm)
                continue
            assign_desktop_policy(vm, policy_id, resource_region)
            updated.append(vm)
        except AlibabaApiError as exc:
            failed.append((vm, str(exc)))
    still_used = (
        CloudRegion.objects.filter(policy_group_id=old_policy_id).exists()
        or LeadershipRegionPolicy.objects.filter(policy_group_id=old_policy_id).exists()
    )
    if old_policy_id and old_policy_id != policy_id and not still_used:
        discard_policy(old_policy_id, old_resource)
    return updated, skipped, failed


def save_desktop_websites(vm, mode, domains):
    """Copy a shared policy when needed, then change the website list for this computer only."""
    refreshed = refresh_desktop(vm)
    if refreshed is None:
        raise AlibabaApiError("This computer was released on Alibaba.")
    desktop = fetch_desktop(vm)
    policy_id = desktop_policy_id_from(desktop)
    if not policy_id:
        raise AlibabaApiError("Alibaba did not return a policy for this computer.")
    with in_region(vm.region):
        policy = describe_policy(policy_id)
    if policy is None:
        raise AlibabaApiError("Alibaba did not return this computer's policy.")
    shared = policy_is_shared(vm, policy_id, policy)
    if not shared:
        with in_region(vm.region):
            set_website_access(policy_id, mode, domains)
        return policy_id
    name = "sites-{}".format((vm.vm_id or "computer").replace("ecd-", "")[:24])
    with in_region(vm.region):
        new_id = clone_policy(policy, name)
        try:
            set_website_access(new_id, mode, domains)
            assign_desktop_policy(vm, new_id, policy.get("ResourceRegionId") or "")
        except AlibabaApiError:
            discard_policy(new_id, policy.get("ResourceRegionId") or "")
            raise
    return new_id


def set_website_access(policy_id, mode, domains):
    """Blacklist blocks the listed domains. Whitelist allows only those domains."""
    policy = describe_policy(policy_id)
    if policy is None:
        raise AlibabaApiError("Alibaba did not return this policy.")
    if (policy.get("PolicyGroupType") or "") == "SYSTEM":
        raise AlibabaApiError(
            "Alibaba's built-in policy cannot take a website list. Choose a custom policy for this region first."
        )
    extra = {"PolicyGroupId": policy_id}
    if policy.get("Recording"):
        extra["Recording"] = policy["Recording"]
    if mode == "off":
        extra["DomainResolveRuleType"] = "off"
    else:
        action = "block" if mode == "blacklist" else "allow"
        extra["DomainResolveRuleType"] = "on"
        for index, domain in enumerate(domains, start=1):
            prefix = "DomainResolveRule.{}.".format(index)
            extra[prefix + "Domain"] = domain
            extra[prefix + "Policy"] = action
            extra[prefix + "Description"] = "Set from the dashboard"
        if mode == "whitelist":
            prefix = "DomainResolveRule.{}.".format(len(domains) + 1)
            extra[prefix + "Domain"] = "*"
            extra[prefix + "Policy"] = "block"
            extra[prefix + "Description"] = "Block every other website"
    # A region-independent policy lives in Alibaba's center. ModifyPolicyGroup
    # cannot see it and returns PolicyGroupId not found. ModifyCenterPolicy
    # accepts that policy only when RegionId is cn-shanghai.
    if (policy.get("ResourceRegionId") or "") == "center":
        extra["BusinessType"] = 8
        extra["ResourceType"] = "desktop"
        call_alibaba("ecd", ECD_VERSION, "ModifyCenterPolicy", extra, region="cn-shanghai")
        return
    call_ecd("ModifyPolicyGroup", extra)


SECURE_DNS_LOCK_SCRIPT = (
    "New-Item -Path 'HKLM:\\SOFTWARE\\Policies\\Google\\Chrome' -Force | Out-Null; "
    "Set-ItemProperty -Path 'HKLM:\\SOFTWARE\\Policies\\Google\\Chrome' "
    "-Name 'DnsOverHttpsMode' -Value 'off' -Type String; "
    "New-Item -Path 'HKLM:\\SOFTWARE\\Policies\\Microsoft\\Edge' -Force | Out-Null; "
    "Set-ItemProperty -Path 'HKLM:\\SOFTWARE\\Policies\\Microsoft\\Edge' "
    "-Name 'DnsOverHttpsMode' -Value 'off' -Type String; "
    "$chrome = (Get-ItemProperty -Path 'HKLM:\\SOFTWARE\\Policies\\Google\\Chrome' "
    "-Name 'DnsOverHttpsMode' -ErrorAction SilentlyContinue).DnsOverHttpsMode; "
    "$edge = (Get-ItemProperty -Path 'HKLM:\\SOFTWARE\\Policies\\Microsoft\\Edge' "
    "-Name 'DnsOverHttpsMode' -ErrorAction SilentlyContinue).DnsOverHttpsMode; "
    "Write-Output ('chrome=' + $chrome + ' edge=' + $edge); "
    "if ($chrome -ne 'off' -or $edge -ne 'off') { exit 1 }"
)


def lock_browser_secure_dns(vm):
    """Turn off Chrome and Edge Secure DNS on one Windows computer so website lists cannot be bypassed."""
    refreshed = refresh_desktop(vm)
    if refreshed is None:
        raise AlibabaApiError("This computer was released on Alibaba.")
    if not vm.vm_id:
        raise AlibabaApiError("This desktop has no Alibaba desktop ID yet.")
    if vm.status != "Running":
        raise AlibabaApiError(
            "Start this computer first. Alibaba can only lock Secure DNS while the computer is Running."
        )
    with in_region(vm.region):
        payload = call_ecd(
            "RunCommand",
            {
                "Type": "RunPowerShellScript",
                "CommandContent": SECURE_DNS_LOCK_SCRIPT,
                "ContentEncoding": "PlainText",
                "CommandRole": "system",
                "Timeout": 60,
                "DesktopId.1": vm.vm_id,
            },
        )
        invoke_id = (payload.get("InvokeId") or "").strip()
        if not invoke_id:
            raise AlibabaApiError("Alibaba did not start the Secure DNS lock.")
        deadline = time.time() + 45
        while time.time() < deadline:
            time.sleep(2)
            status_payload = call_ecd(
                "DescribeInvocations",
                {
                    "InvokeId": invoke_id,
                    "IncludeOutput": "true",
                    "IncludeInvokeDesktops": "true",
                    "ContentEncoding": "PlainText",
                    "MaxResults": 10,
                },
            )
            invocations = status_payload.get("Invocations") or []
            if not invocations:
                continue
            invocation = invocations[0]
            overall = (invocation.get("InvocationStatus") or "").strip()
            desktops = invocation.get("InvokeDesktops") or []
            desktop = desktops[0] if desktops else {}
            desktop_status = (desktop.get("InvocationStatus") or overall or "").strip()
            if desktop_status in ("Pending", "Running", "Stopping") or overall in (
                "Pending",
                "Running",
                "Stopping",
            ):
                continue
            if desktop_status == "Success" or (
                overall == "Success" and (desktop.get("ExitCode") in (0, "0", None, ""))
            ):
                output = (desktop.get("Output") or "").strip()
                if "chrome=off" in output and "edge=off" in output:
                    return invoke_id
                if desktop.get("ExitCode") in (0, "0", None, ""):
                    return invoke_id
            error = (
                desktop.get("ErrorInfo")
                or desktop.get("ErrorCode")
                or overall
                or "Alibaba could not lock Secure DNS on this computer."
            )
            raise AlibabaApiError(error)
        raise AlibabaApiError("Alibaba is still applying the Secure DNS lock. Try again in a minute.")


def start_powershell(vm, script, timeout=120):
    """Start a PowerShell script as SYSTEM in one Running computer. Returns the command ID without waiting."""
    if refresh_desktop(vm) is None:
        raise AlibabaApiError("This computer was released.")
    if not vm.vm_id or vm.status != "Running":
        raise AlibabaApiError("Start this computer first, then try again.")
    with in_region(vm.region):
        payload = call_ecd(
            "RunCommand",
            {
                "Type": "RunPowerShellScript",
                "CommandContent": base64.b64encode(script.encode("utf-8")).decode("ascii"),
                "ContentEncoding": "Base64",
                "CommandRole": "system",
                "Timeout": timeout,
                "DesktopId.1": vm.vm_id,
            },
        )
    invoke_id = (payload.get("InvokeId") or "").strip()
    if not invoke_id:
        raise AlibabaApiError("The command did not start in this computer.")
    return invoke_id


def powershell_result(vm, invoke_id):
    """Look once at a started script. Returns (finished, error text); the error is empty on success."""
    with in_region(vm.region):
        payload = call_ecd(
            "DescribeInvocations",
            {
                "InvokeId": invoke_id,
                "IncludeOutput": "true",
                "IncludeInvokeDesktops": "true",
                "ContentEncoding": "PlainText",
                "MaxResults": 10,
            },
        )
    invocations = payload.get("Invocations") or []
    if not invocations:
        return False, ""
    desktops = invocations[0].get("InvokeDesktops") or []
    desktop = desktops[0] if desktops else {}
    status = (desktop.get("InvocationStatus") or invocations[0].get("InvocationStatus") or "").strip()
    if status in ("", "Pending", "Running", "Stopping"):
        return False, ""
    if status in ("Success", "Finished") and desktop.get("ExitCode") in (0, "0", None, ""):
        return True, ""
    return True, (desktop.get("Output") or desktop.get("ErrorInfo") or desktop.get("ErrorCode") or status).strip()


def fetch_region(region_id):
    """Read one region from Alibaba. Does not touch the database, so it can run in a thread."""
    with in_region(region_id):
        sites = [site for site in describe_office_sites() if site.get("OfficeSiteId")]
        types = {}
        for site in sites:
            try:
                types[site["OfficeSiteId"]] = sold_desktop_types(site["OfficeSiteId"])
            except AlibabaApiError:
                pass
        return {"sites": sites, "types": types, "policies": dict(describe_policy_groups())}


def store_region(region, found):
    """Save what fetch_region read."""
    now = datetime.now(timezone.utc)
    seen = []
    for site in found["sites"]:
        directory_id = site["OfficeSiteId"]
        network, _created = OfficeNetwork.objects.get_or_create(
            directory_id=directory_id,
            defaults={"region": region},
        )
        network.region = region
        network.name = site.get("Name") or site.get("OfficeSiteName") or ""
        network.status = site.get("Status") or ""
        if directory_id in found["types"]:
            network.desktop_types = found["types"][directory_id]
            network.types_synced = now
        network.save()
        seen.append(directory_id)
    OfficeNetwork.objects.filter(region=region).exclude(directory_id__in=seen).update(status="Missing")
    if region.policy_group_id:
        region.policy_group_name = found["policies"].get(region.policy_group_id, "")
        region.save(update_fields=["policy_group_name", "modified"])
    return len(seen)


def sync_region(region):
    """Load the office networks of one region and the desktop types each one sells."""
    return store_region(region, fetch_region(region.region_id))


def run_in_regions(fetch, region_ids):
    """
    Call fetch(region_id) for several regions at once. Returns (region_id, result, error) in order.
    fetch must not use the database.
    """
    def run(region_id):
        try:
            with in_region(region_id):
                return region_id, fetch(region_id), None
        except AlibabaApiError as exc:
            return region_id, None, exc

    region_ids = list(region_ids)
    if len(region_ids) < 2:
        return [run(region_id) for region_id in region_ids]
    with ThreadPoolExecutor(max_workers=min(REGION_WORKERS, len(region_ids))) as pool:
        return list(pool.map(run, region_ids))


def open_regions(regions):
    """
    Turn on regions a leadership picked and load their office networks.
    A region without its own policy starts with the home region's policy, so new
    computers there keep the same recording and website rules.
    Returns (opened, failed) where failed is a list of (region, error).
    """
    regions = {region.region_id: region for region in regions}
    home_policy = desktop_policy_id(REGION_ID)
    opened = []
    failed = []
    for region_id, found, error in run_in_regions(fetch_region, regions):
        region = regions[region_id]
        if error is not None:
            failed.append((region, error))
            continue
        if not region.policy_group_id and home_policy != FALLBACK_POLICY_GROUP_ID and home_policy in found["policies"]:
            region.policy_group_id = home_policy
        region.enabled = True
        region.save(update_fields=["enabled", "policy_group_id", "modified"])
        store_region(region, found)
        opened.append(region)
    return opened, failed


def create_simple_office_site(region, name, cidr_block="", vpc_type="standard", enable_internet=True):
    """
    Create a convenience (SIMPLE) office network in Alibaba, then sync it locally.
    Returns the OfficeNetwork row.
    """
    if region is None or not region.enabled:
        raise AlibabaApiError("Turn on the region first, then create an office network there.")
    name = (name or "").strip()
    if len(name) < 2 or len(name) > 255:
        raise AlibabaApiError("Office network name must be 2 to 255 characters.")
    vpc_type = (vpc_type or "standard").strip().lower()
    if vpc_type not in ("standard", "basic"):
        vpc_type = "standard"
    extra = {
        "OfficeSiteName": name,
        "DesktopAccessType": "Internet",
        "EnableAdminAccess": "true",
        "EnableInternetAccess": "true" if enable_internet else "false",
        "VpcType": vpc_type,
        "AccountType": "SIMPLE",
    }
    cidr_block = (cidr_block or "").strip()
    if vpc_type == "standard":
        if not cidr_block:
            raise AlibabaApiError("Advanced office networks need a CIDR block.")
        extra["CidrBlock"] = cidr_block
    elif cidr_block:
        extra["CidrBlock"] = cidr_block
    with in_region(region.region_id):
        payload = call_ecd("CreateSimpleOfficeSite", extra)
    office_site_id = (payload.get("OfficeSiteId") or "").strip()
    if not office_site_id:
        raise AlibabaApiError("Alibaba did not return an office network ID.")
    try:
        sync_region(region)
    except AlibabaApiError:
        pass
    network = OfficeNetwork.objects.filter(directory_id=office_site_id).first()
    if network is None:
        network = OfficeNetwork.objects.create(
            region=region,
            directory_id=office_site_id,
            name=name,
            status="REGISTERING",
        )
    else:
        if name and network.name != name:
            network.name = name
            network.save(update_fields=["name", "modified"])
    return network


def migrate_desktop_to_network(vm, target_network):
    """Move one cloud desktop to another office network (MigrateDesktops)."""
    if vm is None or not vm.vm_id:
        raise AlibabaApiError("This desktop has no Alibaba desktop ID yet.")
    if target_network is None or not target_network.directory_id:
        raise AlibabaApiError("Pick a target office network.")
    if (vm.directory_id or "") == target_network.directory_id:
        return vm
    try:
        refresh_desktop(vm)
    except AlibabaApiError:
        pass
    if vm.status not in ("Stopped", "Running"):
        raise AlibabaApiError(
            "This computer is {}. Wait until it is Stopped or Running, then move it.".format(
                vm.get_status_display() if hasattr(vm, "get_status_display") else vm.status
            )
        )
    with in_region(vm.region or target_network.region.region_id):
        call_ecd(
            "MigrateDesktops",
            {
                "TargetOfficeSiteId": target_network.directory_id,
                "DesktopId.1": vm.vm_id,
            },
        )
    vm.directory_id = target_network.directory_id
    vm.region = target_network.region.region_id
    vm.save(update_fields=["directory_id", "region", "modified"])
    try:
        refresh_desktop(vm)
    except AlibabaApiError:
        pass
    return vm


def desktop_policy_name(region_id=None):
    region_id = region_id or current_region()
    policy_id = desktop_policy_id(region_id)
    cache_key = "ecd-policy-name:{}:{}".format(region_id, policy_id)
    cached = cache.get(cache_key)
    if cached:
        return cached
    try:
        with in_region(region_id):
            payload = call_ecd("DescribePolicyGroups", {"PolicyGroupId": policy_id, "MaxResults": 20})
    except AlibabaApiError:
        return policy_id
    for group in payload.get("DescribePolicyGroups") or []:
        if group.get("PolicyGroupId") == policy_id:
            name = group.get("Name") or policy_id
            cache.set(cache_key, name, 60 * 60)
            return name
    return policy_id


def listed_network_packages(payload):
    raw = payload.get("NetworkPackages") or payload.get("NetworkPackage") or []
    if isinstance(raw, dict):
        raw = raw.get("NetworkPackage") or raw.get("NetworkPackages") or []
    if isinstance(raw, dict):
        raw = [raw]
    return [item for item in raw if isinstance(item, dict)]


def network_or_default(network):
    network = network or default_network()
    if network is None:
        raise AlibabaApiError("No office network is enabled. Open Regions, turn on a region and sync it.")
    return network


def office_network_package(network=None):
    network = network_or_default(network)
    with in_region(network.region.region_id):
        payload = call_ecd("DescribeNetworkPackages", {"OfficeSiteId": network.directory_id, "MaxResults": 20})
    for package in listed_network_packages(payload):
        site = package.get("OfficeSiteId") or ""
        if site and site != network.directory_id:
            continue
        if package.get("NetworkPackageId"):
            return package
    return None


NETWORK_BUSY_STATUSES = {"Creating", "Releasing", "Updating", "Associating", "Dissociating", "Pending"}


def network_busy_key(network):
    return "ecd-network-busy:{}".format(network.directory_id)


def bandwidth_label_from(mode, mbps, charge):
    if mode != "premium":
        return "No premium"
    charge_name = "by bandwidth" if charge == "PayByBandwidth" else "by data transfer"
    return "Premium {} Mbps, {}".format(mbps, charge_name)


def mark_network_busy(network):
    cache.set(network_busy_key(network), True, 90)


def clear_network_busy(network):
    cache.delete(network_busy_key(network))


def network_is_updating(network, status, clear_settled=False):
    busy_status = (status or "") in NETWORK_BUSY_STATUSES
    key = network_busy_key(network)
    marked = bool(cache.get(key))
    if clear_settled and marked and not busy_status:
        cache.delete(key)
        marked = False
    return busy_status or marked


def bandwidth_state(network=None, clear_settled=False):
    network = network_or_default(network)
    package = office_network_package(network)
    if not package:
        return {
            "mode": "basic",
            "mbps": 10,
            "charge": "PayByTraffic",
            "label": "No premium",
            "status": "",
            "updating": network_is_updating(network, "", clear_settled=clear_settled),
        }
    charge = package.get("InternetChargeType") or "PayByTraffic"
    if charge not in ("PayByTraffic", "PayByBandwidth"):
        charge = "PayByTraffic"
    mbps = int(package.get("Bandwidth") or 10)
    status = package.get("NetworkPackageStatus") or ""
    return {
        "mode": "premium",
        "mbps": mbps,
        "charge": charge,
        "label": bandwidth_label_from("premium", mbps, charge),
        "package_id": package.get("NetworkPackageId") or "",
        "status": status,
        "updating": network_is_updating(network, status, clear_settled=clear_settled),
    }


def create_premium_bandwidth(network, peak, charge):
    payload = call_ecd("CreateNetworkPackage", {
        "Bandwidth": peak,
        "OfficeSiteId": network.directory_id,
        "PayType": "PostPaid",
        "InternetChargeType": charge,
        "AutoPay": "true",
    })
    return payload.get("NetworkPackageId") or ""


def network_package_by_id(package_id):
    payload = call_ecd("DescribeNetworkPackages", {
        "NetworkPackageId.1": package_id,
        "MaxResults": 20,
    })
    for package in listed_network_packages(payload):
        if package.get("NetworkPackageId") == package_id:
            return package
    return None


def status_blocks_action(exc):
    return "does not support" in str(exc).lower()


def release_network_package(package_id):
    """Unbind the plan, then delete it. Alibaba rejects both calls while the plan is still changing."""
    last_error = None
    unbound = False
    for _ in range(6):
        current = network_package_by_id(package_id)
        if current is None or current.get("NetworkPackageStatus") == "Released":
            return
        status = current.get("NetworkPackageStatus") or ""
        if status == "Releasing":
            time.sleep(2)
            continue
        if status == "InUse" and not unbound:
            try:
                call_ecd("DissociateNetworkPackage", {"NetworkPackageId": package_id})
                unbound = True
            except AlibabaApiError as exc:
                last_error = exc
                if not status_blocks_action(exc):
                    raise
            time.sleep(2)
            continue
        try:
            call_ecd("DeleteNetworkPackages", {"NetworkPackageId.1": package_id})
        except AlibabaApiError as exc:
            last_error = exc
            if not status_blocks_action(exc):
                raise
            time.sleep(2)
            continue
        time.sleep(1)
        if network_package_by_id(package_id) is None:
            return
    if last_error and not status_blocks_action(last_error):
        raise last_error
    raise AlibabaApiError(
        "Alibaba is still updating this bandwidth plan, so it cannot be removed yet. Wait a minute and save again."
    )


def set_office_bandwidth(network, mode, mbps, charge):
    network = network_or_default(network)
    if mode == "premium":
        peak = int(mbps or 0)
        if peak < 2 or peak > 1000:
            raise AlibabaApiError("Premium bandwidth must be 2 to 1000 Mbps.")
        if charge not in ("PayByTraffic", "PayByBandwidth"):
            charge = "PayByTraffic"
    else:
        peak = 0
        charge = "PayByTraffic"
    current = office_network_package(network)
    status = (current or {}).get("NetworkPackageStatus") or ""
    if status in NETWORK_BUSY_STATUSES:
        raise AlibabaApiError(
            "The network is still updating. Wait until the progress bar finishes before changing it again."
        )
    mark_network_busy(network)
    try:
        with in_region(network.region.region_id):
            return _apply_office_bandwidth(network, mode, peak, charge, current)
    except Exception:
        clear_network_busy(network)
        raise


def _apply_office_bandwidth(network, mode, peak, charge, current):
    if mode != "premium":
        if current and current.get("NetworkPackageId"):
            release_network_package(current["NetworkPackageId"])
        return "No premium"
    if current is None:
        create_premium_bandwidth(network, peak, charge)
        return bandwidth_label_from("premium", peak, charge)
    package_id = current.get("NetworkPackageId")
    current_charge = current.get("InternetChargeType") or "PayByTraffic"
    current_peak = int(current.get("Bandwidth") or 0)
    if current_charge != charge:
        release_network_package(package_id)
        create_premium_bandwidth(network, peak, charge)
        return bandwidth_label_from("premium", peak, charge)
    if current_peak != peak:
        call_ecd("ModifyNetworkPackageBandwidth", {
            "NetworkPackageId": package_id,
            "Bandwidth": peak,
            "AutoPay": "true",
        })
    return bandwidth_label_from("premium", peak, charge)


def create_cloud_desktop(name, profile=None, end_user_id="", network=None, policy_group_id=""):
    if profile is not None and profile.office_network_id:
        network = profile.office_network
    network = network_or_default(network)
    with in_region(network.region.region_id):
        return _create_cloud_desktop(name, profile, end_user_id, network, policy_group_id)


def _create_cloud_desktop(name, profile, end_user_id, network, policy_group_id=""):
    desktop_type, spec, system_disk, data_disk = resolve_desktop_spec(profile, network)
    if network.desktop_types and desktop_type not in network.desktop_types:
        raise AlibabaApiError(
            "{} does not sell this desktop type. Pick a profile made for that office network.".format(network)
        )
    if not valid_disk_size(system_disk, SYSTEM_DISK_MIN, SYSTEM_DISK_MAX):
        raise AlibabaApiError(
            "This profile asks for a {} GiB system disk. Use 60 to 2040 GiB, in steps of 10. It must be greater than the 50 GiB image.".format(
                system_disk,
            )
        )
    if not valid_disk_size(data_disk, DATA_DISK_MIN, DATA_DISK_MAX, allow_zero=True):
        raise AlibabaApiError(
            "This profile asks for a {} GiB data disk. Use 50 to 2040 GiB, in steps of 10.".format(
                data_disk,
            )
        )

    image_id = WINDOWS_11_PRO_GPU_IMAGE_ID if spec["gpu"] else WINDOWS_11_PRO_IMAGE_ID
    bundle_id = ensure_windows_bundle(list_bundles(), image_id, desktop_type, system_disk, data_disk)

    extra = {
        "DesktopName": name,
        "Amount": 1,
        "OfficeSiteId": network.directory_id,
        "PolicyGroupId": policy_group_id or desktop_policy_id(network.region.region_id),
        "ChargeType": "PostPaid",
        "BundleId": bundle_id,
    }
    if end_user_id:
        extra["EndUserId.1"] = end_user_id

    payload = call_ecd("CreateDesktops", extra)
    return {
        "vm_id": desktop_id_from(payload),
        "cpu": spec["cpu"],
        "ram": spec["ram"],
        "desktop_type": desktop_type,
        "system_disk": system_disk,
        "data_disk": data_disk,
        "region": network.region.region_id,
        "directory_id": network.directory_id,
    }


BUSY_STATUSES = ("Creating", "Starting", "Stopping", "Updating", "Upgrading")
HOURS_IN_MONTH = 730


def desktop_hourly_price(desktop_type, system_disk, data_disk, region_id=None):
    if not desktop_type:
        return None
    region_id = region_id or current_region()
    cache_key = "ecd-price:v3:{}:{}:{}:{}".format(region_id, desktop_type, system_disk or 0, data_disk or 0)
    cached = cache.get(cache_key)
    if cached is not None:
        return cached
    with in_region(region_id):
        payload = call_ecd("DescribePrice", {
            "ResourceType": "Desktop",
            "InstanceType": desktop_type,
            "RootDiskSizeGib": system_disk or 80,
            "UserDiskSizeGib": data_disk or 0,
            "OsType": "Windows",
            "PeriodUnit": "Hour",
            "Period": 1,
            "Amount": 1,
        })
    price = ((payload.get("PriceInfo") or {}).get("Price") or {})
    trade = price.get("TradePrice")
    if trade in (None, ""):
        return None
    modules = []
    lines = price.get("OrderLines") or {}
    if isinstance(lines, list):
        line = lines[0] if lines else {}
    elif isinstance(lines, dict) and lines:
        line = next(iter(lines.values()))
    else:
        line = {}
    if isinstance(line, list):
        line = line[0] if line else {}
    modules = line.get("moduleInstance") or []

    def module_fee(code):
        for module in modules:
            if module.get("moduleCode") != code:
                continue
            fee = module.get("totalProductFee")
            if fee in (None, ""):
                return 0.0
            return float(fee) / 100
        return 0.0

    disk_hourly = module_fee("SystemDiskSize") + module_fee("DataDiskSize")
    compute_hourly = module_fee("DesktopType")
    hourly = float(trade)
    if compute_hourly <= 0 and disk_hourly <= 0:
        compute_hourly = hourly
        disk_hourly = 0.0
    quoted = {
        "hourly": hourly,
        "monthly": hourly * HOURS_IN_MONTH,
        "disk_hourly": disk_hourly,
        "compute_hourly": compute_hourly,
        "currency": price.get("Currency") or "USD",
    }
    cache.set(cache_key, quoted, 6 * 60 * 60)
    return quoted


def delete_cloud_desktop(vm_id, region_id=None):
    if not vm_id:
        return
    with in_region(region_id):
        call_ecd("DeleteDesktops", {"DesktopId.1": vm_id})


def rename_desktop(vm_id, name, region_id=None):
    """Push a new DesktopName to Alibaba so sync does not overwrite the local name."""
    if not vm_id:
        raise AlibabaApiError("This desktop has no Alibaba desktop ID yet.")
    name = (name or "").strip()
    if not name:
        raise AlibabaApiError("Enter a desktop name.")
    with in_region(region_id):
        call_ecd(
            "ModifyDesktopName",
            {
                "DesktopId": vm_id,
                "NewDesktopName": name,
            },
        )


def assign_desktop_user(vm_id, end_user_id="", region_id=None):
    extra = {"DesktopId": vm_id}
    if end_user_id:
        extra["EndUserId.1"] = end_user_id
    with in_region(region_id):
        call_ecd("ModifyEntitlement", extra)


def modify_desktop_spec(vm_id, desktop_type, system_disk=None, data_disk=None, region_id=None):
    extra = {"DesktopId": vm_id, "DesktopType": desktop_type}
    if system_disk is not None:
        extra["RootDiskSizeGib"] = int(system_disk)
    if data_disk is not None:
        extra["UserDiskSizeGib"] = int(data_disk)
    with in_region(region_id):
        call_ecd("ModifyDesktopSpec", extra)


WUYING_USER_STATUS = {0: "Active", 9: "Locked"}


def describe_wuying_users():
    users = {}
    next_token = ""
    for _ in range(20):
        extra = {"MaxResults": 100}
        if next_token:
            extra["NextToken"] = next_token
        payload = call_eds_user("DescribeUsers", extra)
        for user in payload.get("Users") or []:
            end_user_id = user.get("EndUserId")
            if not end_user_id:
                continue
            status = user.get("Status")
            try:
                status = int(status)
            except (TypeError, ValueError):
                pass
            users[end_user_id] = {
                "end_user_id": end_user_id,
                "email": user.get("Email") or "",
                "phone": user.get("Phone") or "",
                "name": user.get("RealNickName") or "",
                "status": WUYING_USER_STATUS.get(status, str(status) if status not in (None, "") else "Unknown"),
            }
        next_token = payload.get("NextToken") or ""
        if not next_token:
            break
    return users


def remove_wuying_user(end_user_id):
    if not end_user_id or end_user_id not in describe_wuying_users():
        return
    try:
        payload = call_eds_user("RemoveUsers", {"Users.1": end_user_id})
    except AlibabaApiError as exc:
        if "NotFound" in (exc.code or ""):
            return
        raise
    result = payload.get("RemoveUsersResult") or {}
    failed = result.get("FailedUsers") or []
    if failed:
        first = failed[0]
        raise AlibabaApiError(
            first.get("ErrorMessage") or "Alibaba did not delete the Wuying user.",
            first.get("ErrorCode") or "",
        )


def change_wuying_password(end_user_id, new_password):
    call_eds_user("ChangeUserPassword", {"EndUserId": end_user_id, "NewPassword": new_password})


def create_wuying_user(end_user_id, email, password, display_name=""):
    extra = {
        "Users.1.EndUserId": end_user_id,
        "Users.1.Email": email,
        "Users.1.OwnerType": "CreateFromManager",
        "Users.1.Password": password,
        "Password": password,
    }
    if display_name:
        extra["Users.1.RealNickName"] = display_name
    payload = call_eds_user("CreateUsers", extra)
    result = payload.get("CreateResult") or {}
    failed = result.get("FailedUsers") or []
    if failed or payload.get("AllSucceed") is False:
        first = failed[0] if failed else {}
        raise AlibabaApiError(
            first.get("ErrorMessage") or "Alibaba did not create the Wuying user.",
            first.get("ErrorCode") or "",
        )


def each_region(fetch, region_ids=None):
    """
    Run fetch(region_id) in every enabled region, several at a time. fetch must not use the database.
    One unreachable region does not hide the others.
    """
    region_ids = region_ids or enabled_region_ids()
    results = []
    errors = []
    for _region_id, found, error in run_in_regions(fetch, region_ids):
        if error is not None:
            errors.append(error)
        else:
            results.extend(found)
    if errors and len(errors) == len(region_ids):
        raise errors[0]
    return results


def desktop_region(desktop_id):
    if not desktop_id:
        return None
    return VirtualMachine.objects.filter(vm_id=desktop_id).values_list("region", flat=True).first()


def refresh_desktop(vm):
    if vm is None or not vm.vm_id:
        return vm
    with in_region(vm.region):
        payload = call_ecd("DescribeDesktops", {"DesktopId.1": vm.vm_id, "MaxResults": 1})
        desktops = payload.get("Desktops") or []
        if desktops:
            saved = apply_desktop(desktops[0])
            if saved is None:
                return None
            vm.refresh_from_db()
    return vm


def describe_recordings(start, end, desktop_id=""):
    region = desktop_region(desktop_id)
    return each_region(
        lambda region_id: _describe_recordings(start, end, desktop_id),
        [region] if region else None,
    )


def _describe_recordings(start, end, desktop_id=""):
    extra = {
        "MaxResults": 100,
        "NeedSignedUrl": True,
        "SignedUrlExpireMinutes": 60,
        "StandardStartTime": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "StandardEndTime": end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if desktop_id:
        extra["DesktopId"] = desktop_id
    recordings = []
    next_token = ""
    for _ in range(5):
        params = dict(extra)
        if next_token:
            params["NextToken"] = next_token
        payload = call_ecd("DescribeRecordings", params)
        recordings.extend(payload.get("Recordings") or [])
        next_token = payload.get("NextToken") or ""
        if not next_token:
            break
    return recordings


def recording_signed_url(file_path):
    cache_key = "ecd-recording-url:{}".format(hashlib.sha256(file_path.encode("utf-8")).hexdigest())
    cached = cache.get(cache_key)
    if cached:
        return cached
    end = datetime.now(timezone.utc)
    start = end - timedelta(days=30)
    for item in describe_recordings(start, end):
        if (item.get("FilePath") or "") != file_path:
            continue
        signed_url = item.get("SignedUrl") or ""
        if signed_url:
            cache.set(cache_key, signed_url, 50 * 60)
        return signed_url
    return ""


def describe_desktops():
    networks = enabled_networks()
    if not networks:
        return _describe_desktops(DIRECTORY_ID if DIRECTORY_ID != "xxxx" else "")
    directories = {}
    for network in networks:
        directories.setdefault(network.region.region_id, []).append(network.directory_id)

    def fetch(region_id):
        found = []
        failures = []
        for directory_id in directories[region_id]:
            try:
                found.extend(_describe_desktops(directory_id))
            except AlibabaApiError as exc:
                failures.append(exc)
        if failures and len(failures) == len(directories[region_id]):
            raise failures[0]
        return found

    return each_region(fetch, list(directories))


def _describe_desktops(directory_id):
    desktops = []
    next_token = ""
    for _ in range(20):
        extra = {"MaxResults": 100}
        if directory_id:
            extra["DirectoryId"] = directory_id
        if next_token:
            extra["NextToken"] = next_token
        payload = call_ecd("DescribeDesktops", extra)
        desktops.extend(payload.get("Desktops") or [])
        next_token = payload.get("NextToken") or ""
        if not next_token:
            break
    for desktop in desktops:
        desktop["_region"] = current_region()
    return desktops


SIGNIN_EVENT_LABELS = {
    "CLIENT_LOGIN": "Signed in",
    "DESKTOP_CONNECT": "Opened the computer",
    "DESKTOP_DISCONNECT": "Left the computer",
}


def parse_alibaba_time(value):
    if not value:
        return None
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def describe_signin_events(start, end, end_user_id=""):
    events = []
    seen = set()
    for event in each_region(lambda region_id: _describe_client_events(
        start,
        end,
        end_user_id,
        ("CLIENT_LOGIN", "DESKTOP_CONNECT", "DESKTOP_DISCONNECT"),
    )):
        # Alibaba gives a session's connect and disconnect the same EventId.
        key = (event.get("EventType"), event["EventId"]) if event.get("EventId") else (
            event.get("EventType"), event.get("EventTime"), event.get("EndUserId"), event.get("DesktopId"),
        )
        if key in seen:
            continue
        seen.add(key)
        events.append(event)
    events.sort(key=lambda event: event.get("EventTime") or "", reverse=True)
    return events


def describe_usage_events(start, end):
    """Connect, disconnect, start, and stop events used by the payment estimate."""
    events = []
    seen = set()
    for event in each_region(lambda region_id: _describe_client_events(
        start,
        end,
        "",
        ("DESKTOP_CONNECT", "DESKTOP_DISCONNECT", "DESKTOP_START", "DESKTOP_STOP"),
    )):
        # Alibaba gives a session's connect and disconnect the same EventId.
        key = (event.get("EventType"), event["EventId"]) if event.get("EventId") else (
            event.get("EventType"), event.get("EventTime"), event.get("EndUserId"), event.get("DesktopId"),
        )
        if key in seen:
            continue
        seen.add(key)
        events.append(event)
    events.sort(key=lambda event: event.get("EventTime") or "")
    return events


def _describe_client_events(start, end, end_user_id, event_types):
    extra = {
        "StartTime": start.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "EndTime": end.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "MaxResults": 100,
    }
    for index, event_type in enumerate(event_types, start=1):
        extra["EventTypes.{}".format(index)] = event_type
    if end_user_id:
        extra["EndUserId"] = end_user_id

    events = []
    next_token = ""
    for _ in range(10):
        params = dict(extra)
        if next_token:
            params["NextToken"] = next_token
        payload = call_ecd("DescribeClientEvents", params)
        events.extend(payload.get("Events") or [])
        next_token = payload.get("NextToken") or ""
        if not next_token:
            break
    return events


def memory_gb(value):
    if value in (None, ""):
        return None
    mib = int(value)
    if mib >= 512:
        return max(1, round(mib / 1024))
    return mib


def disk_gb(desktop, disk_type):
    for disk in desktop.get("Disks") or []:
        if disk.get("DiskType") == disk_type and disk.get("DiskSize") not in (None, ""):
            return int(disk["DiskSize"])
    return None


def apply_desktop(desktop):
    vm_id = desktop.get("DesktopId")
    if not vm_id:
        return None
    cloud_status = (desktop.get("DesktopStatus") or "").strip()
    if cloud_status in RELEASED_STATUSES or (
        desktop_was_released(vm_id) and cloud_status not in LIVE_CLOUD_STATUSES
    ):
        VirtualMachine.objects.filter(vm_id=vm_id).delete()
        return None

    region_id = desktop.get("_region") or current_region()
    vm, _created = VirtualMachine.objects.get_or_create(
        vm_id=vm_id,
        defaults={"region": region_id, "status": "Creating"},
    )
    vm.name = desktop.get("DesktopName") or vm.name
    vm.region = region_id
    vm.directory_id = desktop.get("DirectoryId") or desktop.get("OfficeSiteId") or vm.directory_id
    vm.status = STATUS_FROM_CLOUD.get(cloud_status, "Error")
    if cloud_status == "FotaUpdating":
        vm.status_detail = "Alibaba is upgrading this computer's system image. Wait until that finishes, then stop or start it."
    elif vm.status == "Error":
        vm.status_detail = "Alibaba status: {}.".format(cloud_status or "not reported")
    else:
        vm.status_detail = ""
    vm.cpu = desktop.get("Cpu") if desktop.get("Cpu") is not None else vm.cpu
    ram = memory_gb(desktop.get("Memory"))
    if ram is not None:
        vm.ram = ram

    system_disk = disk_gb(desktop, "SYSTEM")
    data_disk = disk_gb(desktop, "DATA")
    if system_disk is not None:
        vm.system_disk = system_disk
    if data_disk is not None:
        vm.data_disk = data_disk

    private_ip = desktop.get("NetworkInterfaceIp")
    if private_ip:
        vm.private_ip = private_ip

    desktop_type = desktop.get("DesktopType")
    if desktop_type:
        vm.desktop_type = desktop_type
        profile = VMProfile.objects.filter(instance_type_code=desktop_type).first()
        if profile:
            vm.current_profile = profile

    started = parse_alibaba_time(desktop.get("StartTime"))
    if started:
        vm.last_start_time = started

    end_user_ids = desktop.get("EndUserIds") or []
    if isinstance(end_user_ids, str):
        end_user_ids = [end_user_ids]
    profile = Profile.objects.filter(eds_end_user_id__in=end_user_ids).select_related("user").first()
    if profile:
        vm.user = profile.user

    vm.save()
    if not vm.leadership_id:
        from apps.profiles.org import ensure_vm_leadership
        ensure_vm_leadership(vm)
    return vm


def desktop_payload(vm):
    return {
        "id": vm.id,
        "name": vm.name,
        "vm_id": vm.vm_id,
        "status": vm.status,
        "region": vm.region,
        "directory_id": vm.directory_id,
        "cpu": vm.cpu,
        "ram": vm.ram,
        "system_disk": vm.system_disk,
        "data_disk": vm.data_disk,
        "private_ip": vm.private_ip,
        "public_ip": vm.public_ip,
        "username": vm.user.username if vm.user_id else None,
    }


def visible_desktops(user):
    queryset = VirtualMachine.objects.select_related("user")
    if user.is_staff or user.is_superuser:
        return queryset
    return queryset.filter(user=user)


def can_operate(user, vm):
    return user.is_staff or user.is_superuser or vm.user_id == user.id


def client_ip(request):
    if request is None:
        return None
    return request.META.get("REMOTE_ADDR") or None


def write_log(request, vm, action, details="", old_value="", new_value="", desktop_name="", cloud_id="", region=""):
    user = None
    if request is not None and getattr(getattr(request, "user", None), "is_authenticated", False):
        user = request.user
    if vm is not None:
        desktop_name = desktop_name or (vm.name or "")
        cloud_id = cloud_id or (vm.vm_id or "")
        region = region or (vm.region or "")
    ActivityLog.objects.create(
        actor=user,
        virtual_machine=vm,
        desktop_name=(desktop_name or "")[:255],
        cloud_id=(cloud_id or "")[:200],
        region=(region or "")[:50],
        action=action or "",
        old_value=old_value or "",
        new_value=new_value or "",
        details=details or "",
        ip_address=client_ip(request),
        created_by=user,
    )


def operate_desktop(request, vm, action, ecd_action, next_status, time_field):
    if not vm.vm_id:
        raise AlibabaApiError("This desktop has no Alibaba desktop ID yet.")
    try:
        with in_region(vm.region):
            call_ecd(ecd_action, {"DesktopId.1": vm.vm_id})
    except AlibabaApiError as exc:
        write_log(request, vm, "API Error", f"{exc.code}: {exc}")
        raise
    vm.status = next_status
    update_fields = ["status", time_field, "modified"]
    if time_field == "last_start_time":
        vm.last_start_time = datetime.now(timezone.utc)
        if vm.scheduled_stop_at:
            vm.scheduled_stop_at = None
            update_fields.append("scheduled_stop_at")
    elif time_field == "last_stop_time":
        vm.last_stop_time = datetime.now(timezone.utc)
        if vm.scheduled_stop_at:
            vm.scheduled_stop_at = None
            update_fields.append("scheduled_stop_at")
    vm.save(update_fields=update_fields)
    write_log(request, vm, action, "{} requested.".format(action))
    return vm


SCHEDULED_STOP_DELAY = timedelta(minutes=5)


def schedule_desktop_stop(vm, when=None):
    """Mark a running computer to stop after the delay. Returns the due time."""
    if not vm.vm_id:
        raise AlibabaApiError("This desktop has no Alibaba desktop ID yet.")
    due = when or (datetime.now(timezone.utc) + SCHEDULED_STOP_DELAY)
    vm.scheduled_stop_at = due
    vm.save(update_fields=["scheduled_stop_at", "modified"])
    return due


def cancel_scheduled_desktop_stop(vm):
    if not vm.scheduled_stop_at:
        return False
    vm.scheduled_stop_at = None
    vm.save(update_fields=["scheduled_stop_at", "modified"])
    return True


def apply_due_scheduled_stops(limit=20):
    """Stop computers whose force-stop timer has finished. Safe to call often."""
    now = datetime.now(timezone.utc)
    due = list(
        VirtualMachine.objects.filter(
            scheduled_stop_at__isnull=False,
            scheduled_stop_at__lte=now,
        ).exclude(vm_id="").exclude(vm_id__isnull=True).order_by("scheduled_stop_at")[:limit]
    )
    stopped = 0
    skipped = 0
    errors = []
    for vm in due:
        try:
            refresh_desktop(vm)
        except AlibabaApiError:
            pass
        if vm.status == "Stopped":
            vm.scheduled_stop_at = None
            vm.save(update_fields=["scheduled_stop_at", "modified"])
            skipped += 1
            continue
        if vm.status in ("Upgrading", "Updating", "Stopping"):
            skipped += 1
            continue
        try:
            operate_desktop(None, vm, "Stop", "StopDesktops", "Stopping", "last_stop_time")
            stopped += 1
        except AlibabaApiError as exc:
            if "not running" in str(exc).lower():
                vm.status = "Stopped"
                vm.scheduled_stop_at = None
                vm.save(update_fields=["status", "scheduled_stop_at", "modified"])
                skipped += 1
            else:
                errors.append("{}: {}".format(vm.name or vm.vm_id, exc))
    return {"stopped": stopped, "skipped": skipped, "errors": errors}


def connection_ticket(vm, client_type=""):
    if not vm.vm_id:
        raise AlibabaApiError("This desktop has no Alibaba desktop ID yet.")
    if vm.status != "Running":
        raise AlibabaApiError("The desktop must be Running before a connection ticket can be issued.")

    extra = {"DesktopId": vm.vm_id}
    if client_type:
        extra["ClientType"] = client_type
    end_user_id = ""
    if vm.user_id:
        profile = Profile.objects.filter(user_id=vm.user_id).first()
        if profile and profile.eds_end_user_id:
            end_user_id = profile.eds_end_user_id
    if end_user_id:
        extra["EndUserId"] = end_user_id

    task_id = ""
    # Poll quickly; the ticket is usually ready within a second or two.
    for _ in range(25):
        params = dict(extra)
        if task_id:
            params["TaskId"] = task_id
        with in_region(vm.region):
            payload = call_ecd("GetConnectionTicket", params)
        status = payload.get("TaskStatus")
        ticket = payload.get("Ticket")
        if status == "FINISHED" and ticket:
            return ticket
        if status == "FAILED":
            raise AlibabaApiError(payload.get("TaskMessage") or "Failed to get a connection ticket.")
        task_id = payload.get("TaskId") or task_id
        time.sleep(0.3)
    raise AlibabaApiError("The connection ticket is still being prepared. Try again in a moment.")


def desktop_auth_code(vm):
    """Browser connection ticket. It lasts 10 minutes and is fetched again for each open."""
    return connection_ticket(vm, client_type="html5")


def owner_ali_uid():
    """Alibaba Cloud account ID that owns the desktops (OwnerAliUid for monitoring)."""
    cached = cache.get("alibaba-owner-ali-uid")
    if cached:
        try:
            return int(cached)
        except (TypeError, ValueError):
            pass
    override = str(getattr(settings, "OWNER_ALI_UID", "") or "").strip()
    if override:
        uid = int(override)
        cache.set("alibaba-owner-ali-uid", uid, 24 * 60 * 60)
        return uid
    payload = call_alibaba(
        "sts",
        "2015-04-01",
        "GetCallerIdentity",
        host="sts.aliyuncs.com",
        region=REGION_ID or "ap-southeast-1",
    )
    account_id = str(payload.get("AccountId") or "").strip()
    if not account_id:
        raise AlibabaApiError("Could not read the Alibaba Cloud account ID for monitoring.")
    uid = int(account_id)
    cache.set("alibaba-owner-ali-uid", uid, 24 * 60 * 60)
    return uid


def desktop_end_user_id(vm):
    if not vm.user_id:
        return ""
    profile = Profile.objects.filter(user_id=vm.user_id).first()
    if profile and profile.eds_end_user_id:
        return profile.eds_end_user_id
    return ""


def apply_coordination_for_monitoring(vm):
    """Ask Alibaba to start admin monitoring on one running desktop. Returns CoId."""
    if not vm.vm_id:
        raise AlibabaApiError("This desktop has no Alibaba desktop ID yet.")
    if vm.status != "Running":
        raise AlibabaApiError("The desktop must be Running before monitoring can start.")
    end_user_id = desktop_end_user_id(vm)
    if not end_user_id:
        raise AlibabaApiError(
            "This desktop has no Wuying user assigned. Assign a user before monitoring."
        )
    region = vm.region or current_region()
    base = {
        "Uuid": uuid.uuid4().hex.upper(),
        "CoordinatePolicyType": "FULL_CONTROL",
        "ResourceCandidates.1.ResourceType": "CLOUD_DESKTOP",
        "ResourceCandidates.1.ResourceRegionId": region,
        "ResourceCandidates.1.OwnerEndUserId": end_user_id,
        "ResourceCandidates.1.ResourceId": vm.vm_id,
        "ResourceCandidates.1.ResourceName": (vm.name or vm.vm_id)[:64],
        "ResourceCandidates.1.OwnerAliUid": owner_ali_uid(),
    }
    # Prefer force so monitoring does not wait on the end user to accept.
    payload = None
    last_error = None
    for initiator in ("ADMIN_INITIATE_FORCE", "ADMIN_INITIATE"):
        extra = dict(base)
        extra["InitiatorType"] = initiator
        try:
            with in_region(region):
                payload = call_ecd("ApplyCoordinationForMonitoring", extra)
            break
        except AlibabaApiError as exc:
            last_error = exc
            code = (exc.code or "").lower()
            message = str(exc).lower()
            if "initiator" in message or "invalid" in code or "invalidparameter" in code:
                continue
            raise
    if payload is None:
        raise last_error or AlibabaApiError("Could not start monitoring on Alibaba.")
    flows = listed(payload, "CoordinateFlowModels", "CoordinateFlowModel")
    if not flows:
        raise AlibabaApiError("Alibaba did not return a monitoring session for this desktop.")
    co_id = (flows[0].get("CoId") or "").strip()
    if not co_id:
        raise AlibabaApiError("Alibaba did not return a monitoring session ID.")
    return {
        "co_id": co_id,
        "coordinate_ticket": (flows[0].get("CoordinateTicket") or "").strip(),
        "status": (flows[0].get("CoordinateStatus") or "").strip(),
    }


def monitor_ticket(vm):
    """
    Start admin monitoring and return Web SDK assistance credentials.
    Keys: ticket, task_id, co_id.
    """
    flow = apply_coordination_for_monitoring(vm)
    co_id = flow["co_id"]
    task_id = ""
    # Same polling pattern as GetConnectionTicket; status names differ by API.
    for _ in range(30):
        params = {
            "CoId": co_id,
            "UserType": "TENANT_ADMIN",
        }
        if task_id:
            params["TaskId"] = task_id
        with in_region(vm.region):
            payload = call_ecd("GetCoordinateTicket", params)
        status = (payload.get("TaskStatus") or "").strip()
        ticket = (payload.get("Ticket") or "").strip()
        task_id = (payload.get("TaskId") or task_id or "").strip()
        if status.upper() == "FINISHED" and ticket:
            return {
                "ticket": ticket,
                "task_id": task_id,
                "co_id": (payload.get("CoId") or co_id).strip(),
            }
        if status.upper() == "FAILED":
            raise AlibabaApiError(payload.get("Message") or "Failed to get a monitoring ticket.")
        time.sleep(0.3)
    raise AlibabaApiError("The monitoring ticket is still being prepared. Try again in a moment.")


def run_desktop_action(request, pk, action, ecd_action, next_status, time_field):
    vm = get_object_or_404(VirtualMachine, pk=pk)
    if not can_operate(request.user, vm):
        return JsonResponse({"detail": "You cannot operate this desktop."}, status=403)
    try:
        operate_desktop(request, vm, action, ecd_action, next_status, time_field)
    except AlibabaApiError as exc:
        return JsonResponse({"detail": str(exc), "code": exc.code}, status=502)
    return JsonResponse(desktop_payload(vm))


@require_GET
@login_required_json
def desktop_list(request):
    desktops = [desktop_payload(vm) for vm in visible_desktops(request.user)]
    return JsonResponse({"desktops": desktops})


@require_POST
@staff_required_json
def desktop_sync(request):
    try:
        desktops = describe_desktops()
    except AlibabaApiError as exc:
        return JsonResponse({"detail": str(exc), "code": exc.code}, status=502)

    saved = []
    for desktop in desktops:
        vm = apply_desktop(desktop)
        if vm:
            saved.append(desktop_payload(vm))
    return JsonResponse({"synced": len(saved), "desktops": saved})


@require_POST
@login_required_json
def desktop_start(request, pk):
    return run_desktop_action(request, pk, "Start", "StartDesktops", "Starting", "last_start_time")


@require_POST
@login_required_json
def desktop_stop(request, pk):
    return run_desktop_action(request, pk, "Stop", "StopDesktops", "Stopping", "last_stop_time")


@require_POST
@login_required_json
def desktop_restart(request, pk):
    return run_desktop_action(request, pk, "Restart", "RebootDesktops", "Starting", "last_start_time")
