from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class TextBox:
    x: int
    y: int
    width: int
    height: int

    def valid_for(self, image_width: int, image_height: int) -> bool:
        return self.width > 0 and self.height > 0 and self.x >= 0 and self.y >= 0 and self.x + self.width <= image_width and self.y + self.height <= image_height


@dataclass(frozen=True)
class ThumbnailRequest:
    job_id: str
    content_type: str
    episode_number: int | None
    series_key: str
    cover_path: str
    title: str
    output_dir: str


@dataclass(frozen=True)
class ThumbnailLayout:
    box: TextBox
    font_size: int | None = None
    lines: tuple[str, ...] = ()


class ThumbnailService:
    def __init__(self, *, vision_detector: Any | None = None) -> None:
        self._vision_detector = vision_detector

    async def prepare_upload_thumbnail(self, request: ThumbnailRequest) -> str:
        cover = Path(request.cover_path)
        if not cover.exists():
            return request.cover_path

        target = self._target_path(request)
        if target.exists():
            return str(target)

        target.parent.mkdir(parents=True, exist_ok=True)
        text = self._hook_text(request.title)
        await self._render_thumbnail(cover, target, text)
        return str(target)

    def _target_path(self, request: ThumbnailRequest) -> Path:
        output_dir = Path(request.output_dir) if request.output_dir else Path(request.cover_path).parent
        if request.content_type in {"playlist", "short_film"} and request.series_key:
            digest = hashlib.sha1(request.series_key.encode("utf-8")).hexdigest()[:12]
            return output_dir.parent / "series_thumbnails" / f"{digest}.jpg"
        return output_dir / "upload_thumbnail.jpg"

    async def _render_thumbnail(self, source: Path, target: Path, text: str) -> None:
        from PIL import Image, ImageDraw

        with Image.open(source) as image:
            canvas = image.convert("RGB")

        width, height = canvas.size
        layout = await self._detect_vision_layout(source, width, height) or ThumbnailLayout(self._detect_local_text_box(canvas) or self._default_text_box(width, height))
        draw = ImageDraw.Draw(canvas)
        self._cover_region(canvas, layout.box)
        font, lines, line_height = self._fit_text(text, draw, layout.box, height, layout)
        self._draw_text(draw, lines, font, layout.box, line_height)
        canvas.save(target, format="JPEG", quality=92)

    def _detect_local_text_box(self, image: Any) -> TextBox | None:
        ocr_box = self._detect_ocr_text_box(image)
        if ocr_box:
            return ocr_box
        return self._detect_cv_text_box(image)

    def _detect_ocr_text_box(self, image: Any) -> TextBox | None:
        try:
            import pytesseract
        except Exception:
            return None

        try:
            data = pytesseract.image_to_data(image, output_type=pytesseract.Output.DICT)
        except Exception as exc:
            logger.debug("thumbnail OCR detection skipped: %s", exc)
            return None

        boxes: list[TextBox] = []
        for i, text in enumerate(data.get("text", [])):
            if not str(text).strip():
                continue
            try:
                confidence = float(data["conf"][i])
            except (TypeError, ValueError):
                confidence = -1
            if confidence < 35:
                continue
            boxes.append(TextBox(int(data["left"][i]), int(data["top"][i]), int(data["width"][i]), int(data["height"][i])))
        return self._merge_boxes(boxes, image.width, image.height)

    def _detect_cv_text_box(self, image: Any) -> TextBox | None:
        try:
            import cv2
            import numpy as np
        except Exception:
            return None

        rgb = np.array(image.convert("RGB"))
        height, width = rgb.shape[:2]
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)

        # Phase 1: Bottom-third edge detection (standard cover subtitles)
        bottom_box = self._detect_cv_bottom_text(gray, height, width)
        if bottom_box is not None:
            return bottom_box

        # Phase 2: Full-image color entropy (special fonts, non-standard layouts)
        return self._detect_cv_color_entropy_text(rgb, height, width)

    def _detect_cv_bottom_text(self, gray: np.ndarray, height: int, width: int) -> TextBox | None:
        import cv2
        import numpy as np

        top = int(height * 0.66)
        crop = gray[top:height]
        edges = cv2.Canny(crop, 80, 180)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 3))
        dense = cv2.dilate(edges, kernel, iterations=2)
        row_scores = dense.mean(axis=1)
        threshold = max(6.0, float(row_scores.mean() + row_scores.std() * 1.1))
        rows = np.where(row_scores > threshold)[0]
        if rows.size == 0:
            return None

        clusters = self._clusters(rows.tolist(), max_gap=10)
        clusters = [cluster for cluster in clusters if 18 <= cluster[-1] - cluster[0] + 1 <= int(height * 0.22)]
        if not clusters:
            return None
        best = max(clusters, key=lambda cluster: float(row_scores[cluster[0]: cluster[-1] + 1].mean()) * len(cluster))
        y1, y2 = best[0], best[-1]

        band = dense[max(0, y1 - 8): min(dense.shape[0], y2 + 9)]
        col_scores = band.mean(axis=0)
        cols = np.where(col_scores > max(3.0, float(col_scores.mean() + col_scores.std() * 0.7)))[0]
        if cols.size == 0:
            left, right = int(width * 0.08), int(width * 0.70)
        else:
            left, right = int(cols[0]), int(cols[-1])

        pad_x = int(width * 0.04)
        pad_y = int(height * 0.035)
        left = max(0, left - pad_x)
        right = min(width, right + pad_x)
        y = max(0, top + int(y1) - pad_y)
        bottom = min(height, top + int(y2) + pad_y)
        if right - left < width * 0.50 or bottom - y < height * 0.07:
            return None
        return TextBox(left, y, right - left, bottom - y)

    def _detect_cv_color_entropy_text(self, rgb: np.ndarray, height: int, width: int) -> TextBox | None:
        import cv2
        import numpy as np

        # Edge density (full image)
        gray = cv2.cvtColor(rgb, cv2.COLOR_RGB2GRAY)
        edges = cv2.Canny(gray, 80, 180)
        kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (9, 3))
        edge_density = cv2.dilate(edges, kernel, iterations=2).astype(np.float64) / 255.0

        # Color entropy: local hue + saturation variance
        hsv = cv2.cvtColor(rgb, cv2.COLOR_RGB2HSV)
        h_norm = hsv[:, :, 0].astype(np.float64) / 179.0
        s_norm = hsv[:, :, 1].astype(np.float64) / 255.0
        ws = 11
        k = np.ones((ws, ws), np.float64) / (ws * ws)

        def _local_var(ch: np.ndarray) -> np.ndarray:
            mean = cv2.filter2D(ch, -1, k)
            mean_sq = cv2.filter2D(ch ** 2, -1, k)
            return np.sqrt(np.maximum(mean_sq - mean ** 2, 0))

        h_var = _local_var(h_norm)
        s_var = _local_var(s_norm)
        color_entropy = h_var * s_var
        ce_max = color_entropy.max()
        if ce_max > 0:
            color_entropy /= ce_max

        # Combined score: edges + color entropy
        text_score = edge_density * 0.5 + color_entropy * 0.5

        # Mask out top 25% and bottom 12% (decorative borders / logos / watermarks)
        excl_top = int(height * 0.25)
        excl_bot = int(height * 0.12)

        # Process only the middle band where text is expected
        mid_start = int(height * 0.25)
        mid_end = height - int(height * 0.12)
        mid_text_score = text_score[mid_start:mid_end, :]
        mid_h = mid_end - mid_start

        # Row projection within the middle band
        row_scores = mid_text_score.mean(axis=1)
        local_mean = self._gaussian_smooth(row_scores, sigma=25)
        local_var_sm = self._gaussian_smooth((row_scores - local_mean) ** 2, sigma=25)
        local_std = np.sqrt(np.maximum(local_var_sm, 1e-6))
        z_scores = (row_scores - local_mean) / local_std

        for z_threshold in (0.8, 0.5):
            rows = np.where(z_scores > z_threshold)[0]
            if rows.size == 0:
                continue
            clusters = self._clusters(rows.tolist(), max_gap=10)
            clusters = [c for c in clusters if 18 <= c[-1] - c[0] + 1 <= int(mid_h * 0.35)]
            if not clusters:
                continue

            best_cluster, best_score = None, -1.0
            best_y1, best_y2 = 0, 0
            best_left, best_right = 0, 0
            for c in clusters:
                y1, y2 = c[0], c[-1]
                density = float(row_scores[y1: y2 + 1].mean())
                band = mid_text_score[y1: y2 + 1, :]
                col_mean = band.mean(axis=0)
                col_thresh = max(0.01, float(np.percentile(col_mean, 30)))
                cols_above = np.where(col_mean > col_thresh)[0]
                if cols_above.size < 10:
                    continue
                col_width = cols_above[-1] - cols_above[0]
                score = density * (y2 - y1 + 1) * col_width
                if score > best_score:
                    best_score = score
                    best_cluster = c
                    best_y1, best_y2 = y1, y2
                    best_left, best_right = int(cols_above[0]), int(cols_above[-1])

            if best_cluster is None:
                continue

            # Map back to full image coordinates
            y1_full = mid_start + best_y1
            y2_full = mid_start + best_y2

            pad_x = int(width * 0.06)
            pad_y = int(height * 0.04)
            left = max(0, best_left - pad_x)
            right = min(width, best_right + pad_x)
            y = max(0, y1_full - pad_y)
            bottom = min(height, y2_full + pad_y)
            if right - left < width * 0.30 or bottom - y < height * 0.07:
                continue
            return TextBox(left, y, right - left, bottom - y)

        return None

    def _gaussian_smooth(self, arr: np.ndarray, sigma: float) -> np.ndarray:
        try:
            from scipy.ndimage import gaussian_filter1d
            return gaussian_filter1d(arr, sigma)
        except Exception:
            kernel_size = int(sigma * 4) | 1
            kernel = cv2.getGaussianKernel(kernel_size, sigma).ravel()
            return np.convolve(arr, kernel, mode="same")

    def _clusters(self, values: list[int], *, max_gap: int) -> list[list[int]]:
        if not values:
            return []
        clusters = [[values[0]]]
        for value in values[1:]:
            if value - clusters[-1][-1] <= max_gap:
                clusters[-1].append(value)
            else:
                clusters.append([value])
        return clusters

    async def _detect_vision_layout(self, source: Path, width: int, height: int) -> ThumbnailLayout | None:
        detector = self._vision_detector
        if detector is None:
            return None
        try:
            raw = detector(str(source), width, height)
            if hasattr(raw, "__await__"):
                raw = await raw
            layout = self._parse_layout(raw)
        except Exception as exc:
            logger.debug("thumbnail vision detection skipped: %s", exc)
            return None
        if layout and layout.box.valid_for(width, height):
            return layout
        return None

    def _parse_layout(self, value: Any) -> ThumbnailLayout | None:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                return None
        box = self._parse_box(value)
        if box is None or not isinstance(value, dict):
            return ThumbnailLayout(box) if box else None
        font_size = value.get("font_size") or value.get("fontSize")
        try:
            parsed_font_size = int(font_size) if font_size is not None else None
        except (TypeError, ValueError):
            parsed_font_size = None
        raw_lines = value.get("lines")
        lines = tuple(str(line).strip() for line in raw_lines if str(line).strip()) if isinstance(raw_lines, list) else ()
        if len(lines) == 1 and box.width < 900:
            box = TextBox(max(0, box.x - 40), box.y, min(1540, box.width + 520), box.height)
        return ThumbnailLayout(box, parsed_font_size, lines)

    def _parse_box(self, value: Any) -> TextBox | None:
        if isinstance(value, str):
            try:
                value = json.loads(value)
            except json.JSONDecodeError:
                return None
        if not isinstance(value, dict):
            return None
        try:
            return TextBox(int(value["x"]), int(value["y"]), int(value["width"]), int(value["height"]))
        except (KeyError, TypeError, ValueError):
            return None

    def _merge_boxes(self, boxes: list[TextBox], image_width: int, image_height: int) -> TextBox | None:
        boxes = [box for box in boxes if box.width * box.height >= image_width * image_height * 0.0005]
        if not boxes:
            return None
        left = max(0, min(box.x for box in boxes) - int(image_width * 0.02))
        top = max(0, min(box.y for box in boxes) - int(image_height * 0.03))
        right = min(image_width, max(box.x + box.width for box in boxes) + int(image_width * 0.02))
        bottom = min(image_height, max(box.y + box.height for box in boxes) + int(image_height * 0.05))
        if (right - left) * (bottom - top) < image_width * image_height * 0.015:
            return None
        return TextBox(left, top, right - left, bottom - top)

    def _default_text_box(self, width: int, height: int) -> TextBox:
        return TextBox(int(width * 0.08), int(height * 0.72), int(width * 0.58), int(height * 0.18))

    def _cover_region(self, canvas: Any, box: TextBox) -> None:
        if self._inpaint_region(canvas, box):
            return
        self._apply_dark_gradient(canvas, box)

    def _inpaint_region(self, canvas: Any, box: TextBox) -> bool:
        try:
            import cv2
            import numpy as np
            from PIL import Image
        except Exception:
            return False

        padding_x = max(12, int(box.width * 0.025))
        padding_y = max(10, int(box.height * 0.08))
        left = max(0, box.x - padding_x)
        top = max(0, box.y - padding_y)
        right = min(canvas.width, box.x + box.width + padding_x)
        bottom = min(canvas.height, box.y + box.height + padding_y)
        if right <= left or bottom <= top:
            return False

        rgb = np.array(canvas)
        bgr = cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR)
        mask = np.zeros(bgr.shape[:2], dtype=np.uint8)
        mask[top:bottom, left:right] = 255
        radius = max(3, min(11, int(min(box.width, box.height) * 0.06)))
        result = cv2.inpaint(bgr, mask, radius, cv2.INPAINT_TELEA)
        canvas.paste(Image.fromarray(cv2.cvtColor(result, cv2.COLOR_BGR2RGB)))
        return True

    def _apply_dark_gradient(self, canvas: Any, box: TextBox) -> None:
        from PIL import Image

        padding_x = max(10, int(box.width * 0.03))
        padding_y = max(8, int(box.height * 0.10))
        overlay_box = (
            max(0, box.x - padding_x),
            max(0, box.y - padding_y),
            min(canvas.width, box.x + box.width + padding_x),
            min(canvas.height, box.y + box.height + padding_y),
        )

        overlay_width = overlay_box[2] - overlay_box[0]
        overlay_height = overlay_box[3] - overlay_box[1]
        gradient = Image.new("RGBA", (overlay_width, overlay_height), (0, 0, 0, 0))
        pixels = gradient.load()
        for y in range(overlay_height):
            vertical = 1 - abs((y / max(1, overlay_height - 1)) * 2 - 1)
            for x in range(overlay_width):
                horizontal = 1 - abs((x / max(1, overlay_width - 1)) * 2 - 1)
                alpha = int(150 * max(0.25, vertical) * max(0.35, horizontal))
                pixels[x, y] = (0, 0, 0, alpha)
        base = canvas.convert("RGBA")
        base.alpha_composite(gradient, overlay_box[:2])
        canvas.paste(base.convert("RGB"))

    def _load_font(self, size: int) -> Any:
        from PIL import ImageFont
        from sever.config.static import get_thumbnail_font_path

        candidates = [
            get_thumbnail_font_path(),
            "/usr/share/fonts/truetype/noto/NotoSans-Bold.ttf",
            "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
            "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf",
            "C:/Windows/Fonts/arialbd.ttf",
            "C:/Windows/Fonts/Arial.ttf",
        ]
        for candidate in candidates:
            if candidate and Path(candidate).exists():
                return ImageFont.truetype(candidate, size=size)
        return ImageFont.load_default()

    def _fit_text(self, text: str, draw: Any, box: TextBox, image_height: int, layout: ThumbnailLayout | None = None) -> tuple[Any, list[str], int]:
        max_width = max(1, box.width - max(16, int(box.width * 0.08)))
        max_height = max(1, box.height - max(12, int(box.height * 0.16)))
        min_size = max(24, int(image_height * 0.04))
        height_ratio = 0.68 if box.height <= image_height * 0.12 else 0.42
        max_size = max(min_size, min(int(image_height * 0.095), int(box.height * height_ratio)))
        words = text.split()

        if layout and layout.font_size and layout.lines:
            lines = list(layout.lines)
            layout_min_size = max(14, min_size // 2)
            start_size = max(layout_min_size, min(layout.font_size, max_size))
            for size in range(start_size, layout_min_size - 1, -2):
                font = self._load_font(size)
                line_height = draw.textbbox((0, 0), "Ay", font=font)[3] + max(4, int(size * 0.16))
                if self._text_fits(lines, font, draw, max_width, max_height, line_height):
                    return font, lines, line_height

        for size in range(max_size, min_size - 1, -2):
            font = self._load_font(size)
            lines = self._wrap_lines(words, font, draw, max_width)
            line_height = draw.textbbox((0, 0), "Ay", font=font)[3] + max(4, int(size * 0.16))
            if self._text_fits(lines, font, draw, max_width, max_height, line_height):
                return font, lines, line_height

        font = self._load_font(min_size)
        lines = self._wrap_lines(words, font, draw, max_width)
        line_height = draw.textbbox((0, 0), "Ay", font=font)[3] + max(4, int(min_size * 0.16))
        return font, lines, line_height

    def _text_fits(self, lines: list[str], font: Any, draw: Any, max_width: int, max_height: int, line_height: int) -> bool:
        return line_height * len(lines) <= max_height and all(draw.textbbox((0, 0), line.upper(), font=font)[2] <= max_width for line in lines)

    def _wrap_lines(self, words: list[str], font: Any, draw: Any, max_width: int) -> list[str]:
        lines: list[str] = []
        current = ""
        for word in words:
            candidate = f"{current} {word}".strip()
            if not current or draw.textbbox((0, 0), candidate.upper(), font=font)[2] <= max_width:
                current = candidate
                continue
            lines.append(current)
            current = word
        if current:
            lines.append(current)
        return lines or [""]

    def _draw_text(self, draw: Any, lines: list[str], font: Any, box: TextBox, line_height: int) -> None:
        total_height = line_height * len(lines)
        y = box.y + max(4, (box.height - total_height) // 2)
        x = box.x + max(8, int(box.width * 0.03))
        for line in lines:
            text = line.upper()
            draw.text((x + 5, y + 6), text, font=font, fill=(0, 0, 0), stroke_width=7, stroke_fill=(0, 0, 0))
            draw.text((x + 2, y + 2), text, font=font, fill=(122, 65, 0), stroke_width=5, stroke_fill=(0, 0, 0))
            draw.text((x, y), text, font=font, fill=(255, 214, 0), stroke_width=3, stroke_fill=(38, 20, 0))
            draw.text((x, y - 2), text, font=font, fill=(255, 246, 92), stroke_width=1, stroke_fill=(38, 20, 0))
            y += line_height

    def _hook_text(self, title: str) -> str:
        clean = re.sub(r"\s+", " ", title).strip(" -_|[]()")
        if not clean:
            return "SỰ THẬT BẤT NGỜ"
        words = clean.split()
        if len(words) <= 8:
            return clean
        return " ".join(words[:8])
