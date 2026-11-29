class HealthCheckHostMiddleware:
    def __init__(self, get_response):
        self.get_response = get_response

    def __call__(self, request):
        if request.path_info == '/healthz/':
            request.get_host = lambda: 'healthcheck.local'
        return self.get_response(request)
