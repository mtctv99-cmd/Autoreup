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

class FFmpegTimeoutError(FFmpegError):
    """Raised when an FFmpeg command times out."""
    pass
