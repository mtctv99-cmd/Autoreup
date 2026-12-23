"""Explicit quality failures requiring operator review after bounded repair."""
class QualityReviewError(ValueError):
    quality_state = "needs_review"
    def __init__(self, reason, segment_indices=()):
        self.reason = str(reason)
        self.segment_indices = list(segment_indices)
        super().__init__(self.reason)
