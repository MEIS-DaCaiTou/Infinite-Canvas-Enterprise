"""Seedream 5.5 model rules, independent of suppliers, HTTP and task storage."""
from copy import deepcopy
import re

NATIVE_MODEL = "doubao-seedream-5-5-261028"
FAMILY = "seedream-5.5"
RESOLUTIONS = ["1K", "1.5K", "2K"]
SINGLE_IMAGE_SIZE_RULES = {"min_pixels": 921600, "max_pixels": 4624220, "max_aspect": 16}


def image_profile(*, layers=False):
    profile = {
        "model_family": FAMILY, "mode": "pixel", "supports_quality": False,
        "supports_mask": False, "supports_background": not layers,
        "supports_auto_size": layers, "supports_custom_size": not layers,
        "supports_layer_options": True, "resolutions": list(RESOLUTIONS),
        "supports_layer_limit": True, "supports_layer_text_recognition": True,
        "supports_empty_layer_prompt": True,
        "max_references": 1 if layers else 10,
    }
    if layers:
        profile.update(min_references=1, layer_output=True)
    else:
        profile["size_rules"] = SINGLE_IMAGE_SIZE_RULES
        profile["layer_profile"] = image_profile(layers=True)
    return deepcopy(profile)


def validate_request(size, references, *, layers=False, model_name="Seedream 5.5"):
    """Do not snap user dimensions, trim references or invent a layer count."""
    count = len(references)
    if layers and count != 1:
        raise ValueError("图层拆分需要一张原图")
    if not layers and count > 10:
        raise ValueError(f"{model_name} 最多支持 10 张参考图")
    raw = str(size or "").strip()
    if raw.upper() in RESOLUTIONS or (layers and raw.lower() == "auto"):
        return raw.upper() if raw.lower() != "auto" else "auto"
    if layers:
        raise ValueError("图层拆分尺寸请选择 auto、1K、1.5K 或 2K")
    match = re.fullmatch(r"([1-9]\d*)x([1-9]\d*)", raw)
    if not match:
        raise ValueError(f"{model_name} 请选择 1K、1.5K、2K 或填写宽×高像素")
    width, height = map(int, match.groups())
    rules = SINGLE_IMAGE_SIZE_RULES
    if not rules["min_pixels"] <= width * height <= rules["max_pixels"]:
        raise ValueError(f"{model_name} 图片总像素须为 {rules['min_pixels']}–{rules['max_pixels']}")
    if max(width, height) > min(width, height) * rules["max_aspect"]:
        raise ValueError(f"{model_name} 图片长短边比例不能超过 {rules['max_aspect']}:1")
    return raw
