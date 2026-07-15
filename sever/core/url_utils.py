from enum import Enum


class SourceType(str, Enum):
    VIDEO = "video"
    PLAYLIST = "playlist"
    SHORT_FILM = "short_film"
