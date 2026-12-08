"""Native text locating for explicitly configured official Alibaba endpoints.

Only the image-text operation uses this adapter. Other providers and ordinary
chat keep their original transport; there is no fallback or second paid call.
https://www.alibabacloud.com/help/en/model-studio/qwen-vl-ocr-api-reference
"""
import base64
from io import BytesIO
import json
import math
import re
from urllib.parse import urlsplit

from fastapi import HTTPException
from PIL import Image


PATH = '/api/v1/services/aigc/multimodal-generation/generation'


def endpoint(provider):
    """Use the configured official host, never send an existing key elsewhere."""
    try:
        url = urlsplit(provider.get('base_url') or '')
        official = url.hostname in {'dashscope.aliyuncs.com', 'dashscope-intl.aliyuncs.com'} or bool(
            re.fullmatch(r'[a-zA-Z0-9-]+\.(?:cn-beijing|ap-southeast-1|us-east-1)\.maas\.aliyuncs\.com', url.hostname or ''))
        if (not official or url.scheme != 'https' or url.username or url.password or url.port not in {None, 443}
                or url.query or url.fragment or url.path.rstrip('/') not in {'', '/compatible-mode/v1', '/api/v1', PATH}):
            return None
        return f'https://{url.netloc}{PATH}'
    except ValueError:
        return None


def request_body(model, image_url):
    """Read the exact transmitted image dimensions before the paid request."""
    try:
        header, encoded = image_url.split(',', 1)
        if not header.startswith('data:image/') or not header.endswith(';base64') or len(image_url) > 10_000_000:
            raise ValueError
        data = base64.b64decode(encoded, validate=True)
        with Image.open(BytesIO(data)) as image:
            width, height = image.size
        if min(width, height) <= 10 or max(width, height) / min(width, height) > 200 or width * height > 15_680_000:
            raise ValueError
    except (ValueError, TypeError, AttributeError, OSError):
        raise HTTPException(400, '专用文字定位需要可读取的原图：宽高大于 10 像素、总像素不超过 1568 万，编码后不超过 10 MB；原图会保留。') from None
    return {'model': model, 'input': {'messages': [{'role': 'user', 'content': [{
        'image': image_url, 'enable_rotate': False, 'min_pixels': 3072, 'max_pixels': 15_680_000,
    }]}]}, 'parameters': {'ocr_options': {'task': 'advanced_recognition'}}}, (width, height)


def _number(value):
    return isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)


def _points(word, width, height):
    location = word.get('location')
    if location is not None:
        if not isinstance(location, list) or len(location) != 8 or not all(_number(n) for n in location):
            return None
        points = list(zip(location[::2], location[1::2]))
    else:
        rect = word.get('rotate_rect')
        if not isinstance(rect, list) or len(rect) != 5 or not all(_number(n) for n in rect):
            return None
        cx, cy, w, h, angle = rect
        if w <= 0 or h <= 0 or abs(angle) > 90:
            return None
        cos, sin = math.cos(math.radians(angle)), math.sin(math.radians(angle))
        # Rotate in pixels first. Normalizing a non-square image before rotating
        # changes the angle and shifts the corners.
        points = [(cx + x*w/2*cos - y*h/2*sin, cy + x*w/2*sin + y*h/2*cos)
                  for x, y in [(-1, -1), (1, -1), (1, 1), (-1, 1)]]
    return [{'x': x/width*1000, 'y': y/height*1000} for x, y in points]


def result_text(raw, dimensions):
    """Keep native evidence in the original text receipt, not a second journal.

    Missing/truncated/malformed positions stay invalid for image_text.result_error;
    the human-readable content is never substituted for native positioning.
    """
    output = raw.get('output') if isinstance(raw, dict) else None
    choices = output.get('choices') if isinstance(output, dict) else None
    choice = choices[0] if isinstance(choices, list) and choices and isinstance(choices[0], dict) else {}
    message = choice.get('message')
    content = message.get('content') if isinstance(message, dict) else None
    parts = [p for p in content if isinstance(p, dict)] if isinstance(content, list) else []
    results = [p['ocr_result'] for p in parts if isinstance(p.get('ocr_result'), dict)]
    words = results[0].get('words_info') if len(results) == 1 else None
    lines = None
    if isinstance(words, list) and len(words) <= 200 and choice.get('finish_reason') == 'stop':
        lines = [{'text': word.get('text'), 'points': _points(word, *dimensions)} if isinstance(word, dict) else {}
                 for word in words]
    evidence = [{key: word[key] for key in ('text', 'location', 'rotate_rect') if key in word}
                if isinstance(word, dict) else {} for word in words[:201]] if isinstance(words, list) else None
    return json.dumps({'coordinate_system': 'normalized_1000', 'lines': lines,
        'recognition_source': {'method': 'dashscope_advanced_recognition', 'width': dimensions[0], 'height': dimensions[1],
                               'words_info': evidence, 'texts': [p['text'][:32000] for p in parts if isinstance(p.get('text'), str)],
                               'request_id': raw.get('request_id') if isinstance(raw, dict) and isinstance(raw.get('request_id'), str) else None,
                               'finish_reason': choice.get('finish_reason')}}, ensure_ascii=False)
