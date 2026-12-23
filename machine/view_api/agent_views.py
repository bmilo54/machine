"""Endpoints used by the monitoring program inside the cloud computers, not by people."""
import json

from django.http import HttpResponse, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from apps.virtuals.agent import agent_script, device_for, record_samples


def _device(request):
    return device_for(request.headers.get("X-Agent-Desktop"), request.headers.get("X-Agent-Token"))


@require_GET
def agent_download(request):
    if _device(request) is None:
        return JsonResponse({"detail": "Unknown computer."}, status=403)
    return HttpResponse(agent_script("agent.ps1"), content_type="text/plain; charset=us-ascii")


# The program has no login cookie. Its own key takes the place of the CSRF check.
@csrf_exempt
@require_POST
def agent_report(request):
    device = _device(request)
    if device is None:
        return JsonResponse({"detail": "Unknown computer."}, status=403)
    try:
        payload = json.loads(request.body)
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        return JsonResponse({"detail": "Send a JSON object."}, status=400)
    record_samples(device, payload.get("samples"))
    return JsonResponse({"ok": True})
