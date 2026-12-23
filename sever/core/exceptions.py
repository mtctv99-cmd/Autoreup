class SeverError(Exception):
    """Base class for all sever exceptions."""
    pass

class ProfileError(SeverError):
    """Base class for profile-related errors."""
    pass

class BilibiliProfileExpiredError(ProfileError):
    """Raised when a Bilibili profile cookie is expired or invalid."""
    def __init__(self, profile_id: str, message: str = "Bilibili profile expired"):
        self.profile_id = profile_id
        super().__init__(message)

class FFmpegError(SeverError):
    """Raised when an FFmpeg command fails."""
    pass

class NVENCCapacityError(FFmpegError):
    """All slots in an eligible NVENC reservation pool were observed busy."""


class FFmpegTimeoutError(FFmpegError):
    """Raised when an FFmpeg command times out."""
    pass


class JobNotFoundError(SeverError):
    """Raised when a job is not found."""
    def __init__(self, job_id: str):
        self.job_id = job_id
        super().__init__(f"Job not found: {job_id}")


class StageNotFoundError(SeverError):
    """Raised when a stage is not found."""
    def __init__(self, job_id: str, stage: str):
        self.job_id = job_id
        self.stage = stage
        super().__init__(f"Stage {stage} not found for job {job_id}")


class InvalidTransitionError(SeverError):
    """Raised when a state transition is not allowed."""
    pass


class ConfigError(SeverError):
    """Raised when configuration is invalid."""
    pass


class QueueError(SeverError):
    """Raised on queue operation failures."""
    pass


class ResourceExhaustedError(SeverError):
    """Raised when a resource (GPU, lock, connection) is exhausted."""
    pass
