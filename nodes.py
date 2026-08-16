"""
Magic Hour nodes for ComfyUI.

Puts Magic Hour's hosted video/image models -- Sora 2, Veo 3.1, Kling 3.0,
Seedance, MiniMax H3 -- plus face swap into a ComfyUI graph. These models can't
run locally, so this fills the gap between a local pipeline and frontier video.

Docs: https://docs.magichour.ai   Free API key: https://magichour.ai/developer
"""

import io
import os
import time

import numpy as np
import requests
import torch
from PIL import Image

API_BASE = "https://api.magichour.ai/v1"


# --------------------------------------------------------------- model catalog
#
# Labels carry three things the API won't tell you until it rejects you:
# the plan you need, what the model is good at, and (implicitly) the cost.
# Picking a model you can't use is the single most common way a new user
# concludes "this node is broken", so it's worth the long strings.
#
# Verified Aug 2026 against docs.magichour.ai/api-reference/video-projects/*
# and the model picker in the Magic Hour web app.

VIDEO_MODELS = [
    # free plan
    "wan-2.2 · free · physics & camera motion",
    "ltx-2.3 · free · fastest, best for iterating",
    "minimax-h3 · free · native audio",
    # paid plans
    "seedance-1.5 · paid · smooth, precise motion",
    "kling-2.6 · paid · action & motion blur",
    "kling-3.0 · paid · best cinematic, up to 4k",
    "veo3.1-lite · paid · veo quality, cheaper",
    "seedance-2.0-mini · paid · fast & consistent",
    "veo3.1 · paid · highest realism & detail",
    "veo3.1-audio · paid · veo + native audio",
    "sora-2 · paid · creative, viral-style clips",
    "seedance-2.0 · paid · reference-to-video control",
    "seedance-2.5 · paid · best quality",
]

IMAGE_MODELS = [
    "default",
    "gpt-image-2",
    "nano-banana-pro",
    "seedream-5-pro",
    "flux-2-klein",
    "z-image-turbo",
    "qwen-edit",
]

# Resolution is gated by plan, not by model: free 576px, Creator 1024px,
# Pro 1472px, Business 4096px. Video resolutions are named by height, so the
# mapping below falls straight out of those caps.
RESOLUTIONS = [
    "480p (free)",
    "720p (creator+)",
    "1080p (pro+)",
    "4k (business)",
]

RESOLUTION_ORDER = ["480p", "720p", "1080p", "4k"]

FREE_MODELS = {"wan-2.2", "ltx-2.3", "minimax-h3"}

# durations = every clip length the model accepts, in seconds
# max_resolution = ceiling imposed by the model itself (separate from your plan)
# credits_per_sec = so we can show cost before spending anything
MODEL_CONSTRAINTS = {
    "wan-2.2": {"durations": [3, 4, 5, 6, 7, 8, 9, 10, 15], "credits_per_sec": 24},
    "ltx-2.3": {
        "durations": list(range(1, 11)) + [15, 20, 25, 30],
        "credits_per_sec": 24,
    },
    "minimax-h3": {
        "durations": list(range(1, 11)) + [15, 20, 25, 30],
        "max_resolution": "1080p",
        "credits_per_sec": 24,
    },
    "seedance-1.5": {"durations": list(range(4, 13)), "credits_per_sec": 30},
    "kling-2.6": {"durations": [5, 10], "credits_per_sec": 36},
    "kling-3.0": {"durations": list(range(3, 16)), "credits_per_sec": 48},
    "veo3.1-lite": {
        "durations": [4, 6, 8, 16, 24, 32, 40, 48, 56],
        "credits_per_sec": 48,
    },
    "seedance-2.0-mini": {
        "durations": list(range(4, 16)),
        "max_resolution": "720p",
        "credits_per_sec": 96,
    },
    "veo3.1": {"durations": [4, 6, 8, 16, 24, 32, 40, 48, 56], "credits_per_sec": 96},
    "veo3.1-audio": {
        "durations": [4, 6, 8, 16, 24, 32, 40, 48, 56],
        "credits_per_sec": 96,
    },
    "sora-2": {
        "durations": [4, 8, 12, 24, 36, 48, 60],
        "max_resolution": "720p",
        "credits_per_sec": 120,
    },
    "seedance-2.0": {
        "durations": list(range(4, 16)),
        "max_resolution": "720p",
        "credits_per_sec": 144,
    },
    "seedance-2.5": {
        "durations": list(range(4, 31)),
        "max_resolution": "720p",
        "credits_per_sec": 288,
    },
}


# Every clip length any model accepts. The dropdown starts from this full list
# and the bundled JS narrows it to the selected model's subset. Keeping the
# superset here means the node still works (via snapping) if the JS never loads.
ALL_DURATIONS = [
    str(d)
    for d in sorted({d for r in MODEL_CONSTRAINTS.values() for d in r["durations"]})
]


def _duration_value(raw):
    """The widget hands back a string like '15'; the API wants a number."""
    try:
        return float(raw)
    except (TypeError, ValueError):
        return 5.0


def _model_id(label):
    """'wan-2.2 · free · physics' -> 'wan-2.2'"""
    return label.split(" ·")[0].strip()


def _resolution_id(label):
    """'720p (creator+)' -> '720p'"""
    return label.split(" ")[0].strip()


def _fit_to_model(model, end_seconds, resolution):
    """Snap the request to something this model actually accepts.

    Every model takes a different set of clip lengths, and some cap out below
    4k. Erroring on a mismatch would be technically correct and practically
    useless, so we move to the nearest legal value and say so.
    """
    rules = MODEL_CONSTRAINTS.get(model)
    if not rules:
        return end_seconds, resolution

    allowed = rules.get("durations")
    if allowed:
        best = min(allowed, key=lambda d: abs(d - end_seconds))
        if best != end_seconds:
            print(
                f"[Magic Hour] {model} doesn't do {end_seconds}s clips -- "
                f"using {best}s (valid: {allowed})."
            )
            end_seconds = best

    cap = rules.get("max_resolution")
    if cap and RESOLUTION_ORDER.index(resolution) > RESOLUTION_ORDER.index(cap):
        print(f"[Magic Hour] {model} maxes out at {cap} -- using that.")
        resolution = cap

    cps = rules.get("credits_per_sec")
    if cps:
        print(
            f"[Magic Hour] {model} · {end_seconds}s · {resolution} "
            f"= ~{int(cps * end_seconds)} credits"
        )

    return end_seconds, resolution


# ------------------------------------------------------------------- transport


def _headers(api_key):
    """Bearer auth, falling back to an env var so a shared workflow doesn't
    carry someone's key around in it."""
    key = (api_key or "").strip() or os.environ.get("MAGIC_HOUR_API_KEY", "")
    if not key:
        raise RuntimeError(
            "No Magic Hour API key. Paste one into the node or set "
            "MAGIC_HOUR_API_KEY. Free key (no card): "
            "https://magichour.ai/developer"
        )
    return {"Authorization": f"Bearer {key}", "Content-Type": "application/json"}


def _submit(endpoint, payload, api_key):
    """POST a job, return its project id."""
    resp = requests.post(
        f"{API_BASE}/{endpoint}", json=payload, headers=_headers(api_key), timeout=60
    )

    if resp.status_code == 402:
        raise RuntimeError(
            "Magic Hour: out of credits. Top up at https://magichour.ai/developer"
        )

    if resp.status_code >= 400:
        # Echo what the API said and what we sent -- a bare 422 is unreadable.
        try:
            detail = resp.json()
        except ValueError:
            detail = resp.text
        raise RuntimeError(
            f"Magic Hour rejected the request ({resp.status_code}) on /{endpoint}.\n"
            f"API said: {detail}\nWe sent: {payload}"
        )

    return resp.json()["id"]


def _submit_video(endpoint, payload, api_key):
    """Submit a video job, degrading gracefully when the plan won't allow it.

    Most people who install this are on the free plan, which caps both the model
    list and the resolution. Handing them a raw 422 makes it look like the node
    is broken, so resolution walks itself down and model refusals explain
    themselves.
    """
    while True:
        try:
            return _submit(endpoint, payload, api_key)
        except RuntimeError as err:
            message = str(err)
            if "subscription tier" not in message:
                raise

            if "Resolution" in message:
                current = payload.get("resolution")
                idx = (
                    RESOLUTION_ORDER.index(current)
                    if current in RESOLUTION_ORDER
                    else 0
                )
                if idx > 0:
                    lower = RESOLUTION_ORDER[idx - 1]
                    print(
                        f"[Magic Hour] Your plan doesn't include {current}. "
                        f"Retrying at {lower}."
                    )
                    payload["resolution"] = lower
                    continue
                raise RuntimeError(
                    "Magic Hour: your plan doesn't allow video at any resolution "
                    "this node offers. https://magichour.ai/pricing"
                ) from err

            raise RuntimeError(
                f"Magic Hour: '{payload.get('model')}' needs a paid plan. "
                f"Free accounts can use: {', '.join(sorted(FREE_MODELS))}. "
                f"https://magichour.ai/pricing"
            ) from err


def _poll(kind, project_id, api_key, timeout=1800, interval=3, expected=60):
    """Block until the job lands. kind is 'image', 'video' or 'audio'.

    Magic Hour reports status (queued / rendering / complete) but not a
    percentage, so the progress bar is driven by elapsed time against a rough
    expectation and held at 99% until the job genuinely finishes. A bar that
    moves is worth a lot here -- rendering can take minutes, and a frozen 0%
    reads as "hung" to anyone who hasn't seen this node before.
    """
    url = f"{API_BASE}/{kind}-projects/{project_id}"
    started = time.time()
    deadline = started + timeout

    try:
        from comfy.utils import ProgressBar

        pbar = ProgressBar(100)
    except Exception:  # running outside ComfyUI
        pbar = None

    last_status = None
    shown = 0

    while time.time() < deadline:
        resp = requests.get(url, headers=_headers(api_key), timeout=30)
        resp.raise_for_status()
        data = resp.json()
        status = data.get("status")

        if status != last_status:
            print(f"[Magic Hour] {status}...")
            last_status = status

        if status == "complete":
            if pbar:
                pbar.update_absolute(100)
            print(f"[Magic Hour] done in {int(time.time() - started)}s")
            return [d["url"] for d in data.get("downloads", [])]

        if status in ("error", "canceled"):
            # Failed jobs are auto-refunded, so this costs nothing.
            raise RuntimeError(
                f"Magic Hour job {status}: {data.get('error') or 'no detail given'}"
            )

        if pbar:
            # Asymptotic: approaches but never reaches 99 while still rendering.
            elapsed = time.time() - started
            target = int(99 * (1 - pow(2.718, -elapsed / expected)))
            if target > shown:
                shown = target
                pbar.update_absolute(shown)

        time.sleep(interval)

    raise TimeoutError(
        f"Magic Hour job {project_id} didn't finish within {timeout}s. It may "
        f"still complete -- check https://magichour.ai/developer"
    )


def _urls_to_image_tensor(urls):
    """ComfyUI IMAGE is a float32 tensor, [batch, H, W, C], range 0-1."""
    frames = []
    for u in urls:
        raw = requests.get(u, timeout=300).content
        img = Image.open(io.BytesIO(raw)).convert("RGB")
        frames.append(torch.from_numpy(np.array(img).astype(np.float32) / 255.0))
    if not frames:
        raise RuntimeError("Magic Hour returned no downloads.")
    return torch.stack(frames, dim=0)


def _download_to_output(url, prefix):
    """Save the video into ComfyUI's output dir, return the path."""
    try:
        import folder_paths  # supplied by ComfyUI at runtime

        out_dir = folder_paths.get_output_directory()
    except Exception:
        out_dir = os.getcwd()

    os.makedirs(out_dir, exist_ok=True)
    path = os.path.join(out_dir, f"{prefix}_{int(time.time())}.mp4")

    with requests.get(url, stream=True, timeout=600) as r:
        r.raise_for_status()
        with open(path, "wb") as f:
            for chunk in r.iter_content(chunk_size=1 << 20):
                f.write(chunk)

    print(f"[Magic Hour] Saved {path}")
    return path


def _upload_image(tensor, api_key):
    """Push a ComfyUI IMAGE to Magic Hour, return the file path token.

    Magic Hour hands out presigned URLs; you PUT the bytes, then reference the
    returned path in the generation request.
    """
    arr = (tensor[0].cpu().numpy() * 255.0).clip(0, 255).astype(np.uint8)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="PNG")

    resp = requests.post(
        f"{API_BASE}/files/upload-urls",
        json={"items": [{"extension": "png", "type": "image"}]},
        headers=_headers(api_key),
        timeout=60,
    )
    resp.raise_for_status()
    item = resp.json()["items"][0]

    put = requests.put(item["upload_url"], data=buf.getvalue(), timeout=300)
    put.raise_for_status()
    return item["file_path"]


# ------------------------------------------------------------------------ nodes


class MagicHourTextToVideo:
    """Prompt in, video out, on any hosted model."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"default": "", "multiline": True}),
                "model": (VIDEO_MODELS, {"default": VIDEO_MODELS[0]}),
                "end_seconds": (ALL_DURATIONS, {"default": "5"}),
                "aspect_ratio": (["16:9", "9:16", "1:1"], {"default": "16:9"}),
                "resolution": (RESOLUTIONS, {"default": RESOLUTIONS[0]}),
                "audio": ("BOOLEAN", {"default": False}),
            },
            "optional": {"api_key": ("STRING", {"default": "", "multiline": False})},
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("video_path",)
    FUNCTION = "generate"
    CATEGORY = "Magic Hour"
    # Terminal node -- the deliverable is an .mp4 on disk, so ComfyUI should run
    # it even with nothing wired downstream.
    OUTPUT_NODE = True

    def generate(
        self, prompt, model, end_seconds, aspect_ratio, resolution, audio, api_key=""
    ):
        model = _model_id(model)
        resolution = _resolution_id(resolution)
        end_seconds = _duration_value(end_seconds)
        end_seconds, resolution = _fit_to_model(model, end_seconds, resolution)

        payload = {
            "name": "ComfyUI text-to-video",
            "end_seconds": end_seconds,
            "aspect_ratio": aspect_ratio,
            "resolution": resolution,
            "model": model,
            "audio": audio,
            "style": {"prompt": prompt},
        }
        pid = _submit_video("text-to-video", payload, api_key)
        return (_download_to_output(_poll("video", pid, api_key)[0], "magichour_t2v"),)


class MagicHourImageToVideo:
    """Animate an image from anywhere in the graph."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE",),
                "prompt": ("STRING", {"default": "", "multiline": True}),
                "model": (VIDEO_MODELS, {"default": VIDEO_MODELS[0]}),
                "end_seconds": (ALL_DURATIONS, {"default": "5"}),
                "resolution": (RESOLUTIONS, {"default": RESOLUTIONS[0]}),
                "audio": ("BOOLEAN", {"default": False}),
            },
            "optional": {"api_key": ("STRING", {"default": "", "multiline": False})},
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("video_path",)
    FUNCTION = "generate"
    CATEGORY = "Magic Hour"
    OUTPUT_NODE = True

    def generate(
        self, image, prompt, model, end_seconds, resolution, audio, api_key=""
    ):
        model = _model_id(model)
        resolution = _resolution_id(resolution)
        end_seconds = _duration_value(end_seconds)
        end_seconds, resolution = _fit_to_model(model, end_seconds, resolution)

        payload = {
            "name": "ComfyUI image-to-video",
            "end_seconds": end_seconds,
            "resolution": resolution,
            "model": model,
            "audio": audio,
            "assets": {"image_file_path": _upload_image(image, api_key)},
            "style": {"prompt": prompt},
        }
        pid = _submit_video("image-to-video", payload, api_key)
        return (_download_to_output(_poll("video", pid, api_key)[0], "magichour_i2v"),)


class MagicHourImageGenerator:
    """Hosted image models -- GPT Image 2, Nano Banana Pro, Seedream, Flux."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"default": "", "multiline": True}),
                "model": (IMAGE_MODELS, {"default": "default"}),
                "image_count": ("INT", {"default": 1, "min": 1, "max": 16}),
                "aspect_ratio": (["1:1", "16:9", "9:16"], {"default": "1:1"}),
                "resolution": (
                    ["auto", "640px", "1k", "2k", "4k"],
                    {"default": "auto"},
                ),
            },
            "optional": {"api_key": ("STRING", {"default": "", "multiline": False})},
        }

    RETURN_TYPES = ("IMAGE",)
    FUNCTION = "generate"
    CATEGORY = "Magic Hour"

    def generate(
        self, prompt, model, image_count, aspect_ratio, resolution, api_key=""
    ):
        payload = {
            "name": "ComfyUI image",
            "image_count": image_count,
            "model": model,
            "aspect_ratio": aspect_ratio,
            "resolution": resolution,
            "style": {"prompt": prompt},
        }
        pid = _submit("ai-image-generator", payload, api_key)
        return (_urls_to_image_tensor(_poll("image", pid, api_key)),)


class MagicHourFaceSwapPhoto:
    """Swap a face between two images already in the graph."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {"target_image": ("IMAGE",), "source_face": ("IMAGE",)},
            "optional": {"api_key": ("STRING", {"default": "", "multiline": False})},
        }

    RETURN_TYPES = ("IMAGE",)
    FUNCTION = "swap"
    CATEGORY = "Magic Hour"

    def swap(self, target_image, source_face, api_key=""):
        payload = {
            "name": "ComfyUI face swap",
            "assets": {
                # source_file_path is only honoured in all-faces mode
                "face_swap_mode": "all-faces",
                "target_file_path": _upload_image(target_image, api_key),
                "source_file_path": _upload_image(source_face, api_key),
            },
        }
        pid = _submit("face-swap-photo", payload, api_key)
        return (_urls_to_image_tensor(_poll("image", pid, api_key)),)


NODE_CLASS_MAPPINGS = {
    "MagicHourTextToVideo": MagicHourTextToVideo,
    "MagicHourImageToVideo": MagicHourImageToVideo,
    "MagicHourImageGenerator": MagicHourImageGenerator,
    "MagicHourFaceSwapPhoto": MagicHourFaceSwapPhoto,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "MagicHourTextToVideo": "Magic Hour · Text to Video",
    "MagicHourImageToVideo": "Magic Hour · Image to Video",
    "MagicHourImageGenerator": "Magic Hour · Image Generator",
    "MagicHourFaceSwapPhoto": "Magic Hour · Face Swap (Photo)",
}
