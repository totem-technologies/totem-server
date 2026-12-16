class RateLimitExceeded(Exception):
    def __init__(self, retry_after: int = 60):
        self.retry_after = max(1, retry_after)
