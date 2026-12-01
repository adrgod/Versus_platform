"""
Request admission middleware: first in MIDDLEWARE so sessions, logins, axes
and every view (including GET handlers that write) run inside the gate.

The shared lock covers request handling up to the returned response. A
streaming response (music playback) keeps iterating after the lock is
released, so a long stream can never hold an update off; streaming bodies
must therefore only read.
"""

from django.http import JsonResponse

from deployment import protocol

from . import admission

READY_PATH = '/_update/ready'
RETRY_AFTER_SECONDS = 30


def maintenance_response():
    response = JsonResponse({'error': 'maintenance', 'status_url': protocol.STATUS_URL_PATH}, status=503)
    response['Retry-After'] = str(RETRY_AFTER_SECONDS)
    response['Cache-Control'] = 'no-store'
    return response


class AdmissionMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        # Only the fixed readiness probe bypasses the gate; it never writes.
        if request.path == READY_PATH and request.method in ('GET', 'HEAD'):
            return self.get_response(request)
        try:
            fd = admission.acquire()
        except admission.UpdateInProgress:
            return maintenance_response()
        try:
            return self.get_response(request)
        finally:
            admission.release(fd)

    def process_exception(self, request, exception):
        # A background job refused mid-request (maintenance began meanwhile).
        if isinstance(exception, admission.UpdateInProgress):
            return maintenance_response()
        return None
