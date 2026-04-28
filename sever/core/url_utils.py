import re
from enum import Enum
from typing import Optional

class SourceType(str, Enum):
    VIDEO = "video"
    PLAYLIST = "playlist"
    SHORT_FILM = "short_film"

def detect_bilibili_source_type(url: str) -> SourceType:
    """
    Phân tích URL Bilibili để xác định loại nội dung.
    
    Ví dụ:
    - https://www.bilibili.com/video/BV1xx -> video
    - https://space.bilibili.com/123456 -> playlist (channel)
    - https://www.bilibili.com/video/BV1xx?sid=123 -> playlist (series)
    - https://www.bilibili.com/bangumi/play/ss123 -> short_film (anime/series)
    """
    if not url:
        return SourceType.VIDEO
        
    # Xử lý các link Series/Collection (Playlist)
    if any(k in url for k in ["sid=", "collectiondetail", "seriesdetail", "/lists/"]):
        return SourceType.PLAYLIST
        
    # Xử lý link Channel/User Space (Playlist)
    if "space.bilibili.com" in url:
        # Nếu link space mà có /video/BV thì vẫn là video đơn, 
        # nhưng thường link space thuần là playlist.
        if "/video/" not in url:
            return SourceType.PLAYLIST
            
    # Xử lý link Bangumi (Thường là Phim bộ/Anime -> Short Film)
    if "/bangumi/" in url or "/ss" in url or "/ep" in url:
        return SourceType.SHORT_FILM
        
    # Mặc định là Video
    return SourceType.VIDEO
