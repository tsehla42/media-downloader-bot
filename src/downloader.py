import glob
import json
import os
import re
import subprocess
import shutil
import sys
import tempfile
import time

import httpx

from logging_config import details_logger as logger, get_current_request_id
from messages import MSG_FETCH_FAILED, MSG_IMAGE_POST_FETCH_FAILED
from platform_args import USER_AGENT, COMMON_YTDL_ARGS, TIKTOK_REFERER
from config import TIKTOK_COOKIES_PATH, YT_COOKIES_PATH

MAX_FILE_SIZE_MB = 50

# Format selectors — VIDEO_FORMAT_SELECTOR must match download_video()'s
# default selection: it is passed to get_metadata() for accurate pre-download
# size estimates (avoids rejecting videos whose bestvideo+bestaudio streams
# exceed 50 MB but whose MP4 fallback fits).
MAX_FILE_SIZE_BYTES = MAX_FILE_SIZE_MB * 1024 * 1024


def _build_format_selector(
    max_bytes: int, *, worst: bool = False, progressive_first: bool = False
) -> str:
    """Build a yt-dlp -f selector with codec priority for Telegram clients.

    Branch order (worst=False / best):
      1. H.264 (avc1) DASH merge — AAC audio first (size-capped, then
         uncapped), then unconstrained m4a (size-capped, then uncapped)
      2. H.264 progressive single-file — size-capped, then uncapped
      3. Any-codec (AV1/VP9) DASH merge — AAC audio first (size-capped,
         then uncapped), then unconstrained m4a (size-capped, then uncapped)
      4. Progressive single-file fallback — size-capped, then uncapped
      5. Catch-all — size-capped, then bare, so a video is always delivered

    H.264 comes first because it is the only codec every Telegram client
    decodes: iOS AVPlayer has no VP9 and most iPhones have no AV1, while
    ext=mp4 does NOT imply H.264 (Instagram DASH and YouTube AV1 ship
    other codecs in an mp4 container). On the audio side, every merge
    branch has an AAC twin (`acodec^=mp4a`, matching mp4a.40.2/.40.5 and
    excluding ec-3/ac-3/opus) before its unconstrained twin because
    iPhone cannot decode E-AC-3/AC-3 — YouTube itag 328 (audio/mp4 ec-3,
    384kbps) matches [ext=m4a] (yt-dlp derives ext from the container)
    and outranks AAC's 130k in bestaudio, so unconstrained branches merge
    a Dolby track that plays silent. The unconstrained twins stay as
    fallback so Dolby-only sources still download. TikTok is a deliberate exception:
    its formats report vcodec as "h264"/"h265" (never "avc1.*"), so the
    avc1 branches never match there and selection falls through to best
    quality — shipping HEVC 1080p (bytevc1_1080p) rather than H.264
    540p. Kept: higher resolution, smaller file, decodes on all modern
    Telegram clients. Each size-capped branch makes yt-dlp
    drop over-limit rungs and pick the best remaining one, descending the
    quality ladder (1080p too big -> 720p -> 480p -> ...) in one step;
    the uncapped twin of every branch keeps a video coming even when
    file sizes are unknown, preferring a low/broken-quality file over an
    error.

    Branch counts: 14 (normal), 12 (progressive_first).

    progressive_first (Instagram): Instagram's H.264 rendition carries no
    vcodec metadata (codec filters skip it) while its DASH ladder is
    VP9-only, so the unfiltered progressive branch must precede any
    unfiltered DASH merge.
    """
    video = "worstvideo" if worst else "bestvideo"
    audio = "worstaudio" if worst else "bestaudio"
    single = "worst" if worst else "best"

    aac = f"{audio}[ext=m4a][acodec^=mp4a]"
    m4a = f"{audio}[ext=m4a]"

    avc1_merge = [
        f"{video}[ext=mp4][vcodec^=avc1][filesize<{max_bytes}]+{aac}",
        f"{video}[ext=mp4][vcodec^=avc1]+{aac}",
        f"{video}[ext=mp4][vcodec^=avc1][filesize<{max_bytes}]+{m4a}",
        f"{video}[ext=mp4][vcodec^=avc1]+{m4a}",
    ]
    avc1_single = [
        f"{single}[ext=mp4][vcodec^=avc1][filesize<{max_bytes}]",
        f"{single}[ext=mp4][vcodec^=avc1]",
    ]
    any_merge = [
        f"{video}[ext=mp4][filesize<{max_bytes}]+{aac}",
        f"{video}[ext=mp4]+{aac}",
        f"{video}[ext=mp4][filesize<{max_bytes}]+{m4a}",
        f"{video}[ext=mp4]+{m4a}",
    ]
    any_single = [
        f"{single}[ext=mp4][filesize<{max_bytes}]",
        f"{single}[ext=mp4]",
    ]
    catch_all = [
        f"{single}[filesize<{max_bytes}]",
        single,
    ]

    if progressive_first:
        branches = avc1_merge + any_single + any_merge + catch_all
    else:
        branches = avc1_merge + avc1_single + any_merge + any_single + catch_all
    return "/".join(branches)


VIDEO_FORMAT_SELECTOR = _build_format_selector(MAX_FILE_SIZE_BYTES)
INSTAGRAM_FORMAT_SELECTOR = _build_format_selector(
    MAX_FILE_SIZE_BYTES, progressive_first=True
)


class DownloadAuthRequired(Exception):
    """Raised when content requires platform login/cookies to access."""


class DownloadError(Exception):
    """Download failed with a user-facing message and raw technical details.

    Attributes:
        user_message: Safe message to show to the user (MSG_* constant).
        raw_error: Technical error details for logging (never shown to users).
    """
    def __init__(self, user_message: str, raw_error: str | None = None):
        self.user_message = user_message
        self.raw_error = raw_error
        super().__init__(user_message)


def _log_extra(url: str, platform: str = "") -> dict:
    """Build extra fields for structured detail logging."""
    extra = {"url": url}
    request_id = get_current_request_id()
    if request_id:
        extra["request_id"] = request_id
    if platform:
        extra["platform"] = platform
    return extra


def _find_ytdlp() -> str:
    """Find yt-dlp binary path."""
    path = shutil.which("yt-dlp")
    if not path:
        raise FileNotFoundError(
            "yt-dlp not found. Install with: uv sync"
        )
    return path


def _find_gallery_dl() -> str | None:
    """Find gallery-dl binary path.

    Checks shutil.which first, then falls back to the venv's bin/ directory
    (needed when VS Code or Docker strips the venv from PATH).
    """
    path = shutil.which("gallery-dl")
    if path:
        return path

    # Fallback: look next to the running Python executable (venv bin/ dir)
    python_dir = os.path.dirname(os.path.abspath(sys.executable))
    candidate = os.path.join(python_dir, "gallery-dl")
    if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
        return candidate

    return None


def _youtube_cookies(url: str) -> str:
    """Return YT_COOKIES_PATH for YouTube URLs when a non-empty cookies file exists."""
    if not YT_COOKIES_PATH or not os.path.isfile(YT_COOKIES_PATH):
        return ""
    if os.path.getsize(YT_COOKIES_PATH) == 0:
        return ""
    if "youtube.com" in url or "youtu.be" in url:
        return YT_COOKIES_PATH
    return ""


def get_metadata(url: str, format_selector: str | None = None, referer: str = "", cookies: str = "") -> dict | None:
    """Get video metadata via yt-dlp --dump-json.

    Args:
        format_selector: Optional yt-dlp -f flag. When set, metadata reflects
            the size of the format that will actually be downloaded (important
            for YouTube where download_video() forces MP4, not bestvideo).
        referer: Optional Referer header (e.g. for TikTok anti-bot bypass).
        cookies: Optional path to cookies file (Netscape format).
            Falls back to YT_COOKIES_PATH for YouTube URLs when not set.
    """
    try:
        args = ["--dump-json", "--no-download", *COMMON_YTDL_ARGS]
        if referer:
            args.extend(["--referer", referer])
        cookies = cookies or _youtube_cookies(url)
        if cookies and os.path.isfile(cookies):
            args.extend(["--cookies", cookies])
        if format_selector:
            args.extend(["-f", format_selector])
        args.append(url)
        result = subprocess.run(
            [_find_ytdlp(), *args],
            capture_output=True,
            text=True,
            timeout=60,
        )
        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            if "Sign in to confirm your age" in stderr:
                raise DownloadAuthRequired(stderr)
            extra = _log_extra(url)
            extra["yt_dlp_stderr"] = stderr
            logger.warning("get_metadata: yt-dlp failed (code %d)", result.returncode, extra=extra)
            return None
        return json.loads(result.stdout)
    except subprocess.TimeoutExpired:
        extra = _log_extra(url)
        logger.warning("get_metadata: timed out after 60s", extra=extra)
        return None
    except json.JSONDecodeError:
        extra = _log_extra(url)
        logger.warning("get_metadata: invalid JSON output", extra=extra)
        return None
    except FileNotFoundError:
        return None


def _ensure_faststart(filepath: str) -> str | None:
    """Ensure video file is MP4 with moov atom at front for Telegram streaming.

    For .mp4 files: moves moov atom to front (faststart) without re-encoding.
    For non-MP4 files (webm, mkv, mov): remuxes to .mp4 with faststart.
    Returns the path to the streamable file, or None on failure.
    """
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        return filepath  # ffmpeg not available, return original

    is_mp4 = filepath.endswith(".mp4")
    tmp = filepath + ".faststart.mp4"

    try:
        if is_mp4:
            result = subprocess.run(
                [
                    ffmpeg, "-y", "-i", filepath,
                    "-c", "copy", "-movflags", "+faststart",
                    tmp,
                ],
                capture_output=True,
                text=True,
                timeout=60,
            )
        else:
            result = subprocess.run(
                [
                    ffmpeg, "-y", "-i", filepath,
                    "-c", "copy", "-movflags", "+faststart",
                    "-f", "mp4",
                    tmp,
                ],
                capture_output=True,
                text=True,
                timeout=120,
            )

        if result.returncode == 0 and os.path.isfile(tmp):
            if not is_mp4:
                new_path = os.path.splitext(filepath)[0] + ".mp4"
                os.replace(tmp, new_path)
                return new_path
            else:
                os.replace(tmp, filepath)
                return filepath
        if os.path.isfile(tmp):
            os.unlink(tmp)
    except (subprocess.TimeoutExpired, OSError):
        if os.path.isfile(tmp):
            os.unlink(tmp)
    return None


def _run_ytdlp(args: list[str], timeout: int = 300, cwd: str | None = None) -> subprocess.CompletedProcess:
    """Run yt-dlp with common flags. Returns CompletedProcess."""
    return subprocess.run(
        [_find_ytdlp(), *COMMON_YTDL_ARGS, *args],
        capture_output=True,
        text=True,
        timeout=timeout,
        cwd=cwd,
    )


def download_video(url: str, output_path: str, max_size_mb: int = MAX_FILE_SIZE_MB, platform: str = "") -> bool:
    """Download video, retrying with lower quality if too large."""
    max_bytes = max_size_mb * 1024 * 1024
    extra = _log_extra(url, platform)
    platform_args = ["--referer", TIKTOK_REFERER] if platform == "tiktok" else []
    if platform == "tiktok" and TIKTOK_COOKIES_PATH and os.path.isfile(TIKTOK_COOKIES_PATH):
        platform_args.extend(["--cookies", TIKTOK_COOKIES_PATH])
    if platform == "instagram":
        from config import IG_COOKIES_PATH
        if IG_COOKIES_PATH and os.path.isfile(IG_COOKIES_PATH):
            platform_args.extend(["--cookies", IG_COOKIES_PATH])
    yt_cookies = _youtube_cookies(url)
    if yt_cookies:
        platform_args.extend(["--cookies", yt_cookies])

    # Instagram's H.264 progressive rendition must beat its VP9 DASH ladder
    # (VP9 does not play on iPhone); other platforms exhaust avc1 before AV1.
    progressive_first = platform == "instagram"

    logger.info("download_video: running yt-dlp", extra=extra)
    result = _run_ytdlp([
        "-f", _build_format_selector(max_bytes, progressive_first=progressive_first),
        "--merge-output-format", "mp4",
        "-o", output_path,
        *platform_args,
        url,
    ])

    if result.returncode == 0:
        _apply_faststart(output_path, extra)
        logger.info("download_video: yt-dlp ok", extra=extra)
        return True

    stderr = (result.stderr or "").strip()
    extra["yt_dlp_stderr"] = stderr
    logger.info("download_video: retrying with lower quality", extra=extra)

    result = _run_ytdlp([
        "-f", _build_format_selector(max_bytes, worst=True, progressive_first=progressive_first),
        "--merge-output-format", "mp4",
        "-o", output_path,
        *platform_args,
        url,
    ])

    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        extra["yt_dlp_stderr"] = stderr
        if ("Log in for access" in stderr
            or "This content isn't available to everyone" in stderr
            or "Sign in to confirm your age" in stderr):
            raise DownloadAuthRequired(stderr)
        logger.warning("download_video: yt-dlp failed (code %d)", result.returncode, extra=extra)
    else:
        _apply_faststart(output_path, extra)
        logger.info("download_video: yt-dlp ok (fallback)", extra=extra)
    return result.returncode == 0


def _apply_faststart(output_path: str, extra: dict) -> None:
    """Apply faststart to downloaded file. Best-effort, logs on failure.

    For MP4 files: moves moov atom to front.
    For non-MP4 (webm, mkv): remuxes to MP4 with faststart.
    """
    base = output_path.replace("%(ext)s", "") if "%(ext)s" in output_path else ""
    if base:
        # yt-dlp output pattern "<id>.%(ext)s" -> base "<id>." + ext = "<id>.mp4"
        candidates = [f"{base}{ext}" for ext in ("mp4", "webm", "mkv")]
    else:
        candidates = [output_path]

    for candidate in candidates:
        if os.path.isfile(candidate):
            result = _ensure_faststart(candidate)
            if result:
                logger.info("faststart applied", extra=extra)
            else:
                logger.info("faststart skipped (ffmpeg unavailable or failed)", extra=extra)
            break


def download_audio(url: str, output_path: str) -> bool:
    """Extract audio as MP3."""
    extra = _log_extra(url)
    logger.info("download_audio: running yt-dlp", extra=extra)
    args = [
        "--extract-audio",
        "--audio-format", "mp3",
        "-o", output_path,
    ]
    yt_cookies = _youtube_cookies(url)
    if yt_cookies:
        args.extend(["--cookies", yt_cookies])
    args.append(url)
    result = _run_ytdlp(args)
    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        extra["yt_dlp_stderr"] = stderr
        logger.warning("download_audio: yt-dlp failed (code %d)", result.returncode, extra=extra)
    else:
        logger.info("download_audio: yt-dlp ok", extra=extra)
    return result.returncode == 0


def download_images(url: str, output_dir: str) -> list[str]:
    """Download images from carousel/gallery post using gallery-dl.

    Falls back to yt-dlp thumbnail extraction if gallery-dl is unavailable.
    Returns list of file paths.
    """
    # Try gallery-dl first (handles carousels well with cookies)
    from config import IG_COOKIES_PATH
    images = download_gallery_dl_images(url, output_dir, IG_COOKIES_PATH)
    if images:
        return images

    # Fallback: yt-dlp can extract thumbnails from video posts
    os.makedirs(output_dir, exist_ok=True)
    result = _run_ytdlp([
        "-o", f"{output_dir}/%(id)s.%(ext)s",
        "--write-thumbnail",
        "--no-download",
        url,
    ], timeout=60)
    if result.returncode != 0:
        return []
    return sorted(glob.glob(f"{output_dir}/*.[jp][pn]g") + glob.glob(f"{output_dir}/*.webp"))


def download_gallery_dl_images(url: str, output_dir: str, cookies: str = "") -> list[str]:
    """Download images using gallery-dl.

    Requires gallery-dl binary. Cookies needed for Instagram, not for TikTok.
    Returns list of downloaded file paths, or empty list on failure.
    """
    gd_path = _find_gallery_dl()
    if not gd_path:
        return []

    os.makedirs(output_dir, exist_ok=True)
    output_dir = os.path.abspath(output_dir)

    cmd = [gd_path, "-d", output_dir]
    if cookies:
        # Resolve to absolute path so subprocess finds it regardless of cwd
        cookies = os.path.abspath(cookies)
        if not os.path.isfile(cookies):
            return []
        cmd.extend(["--cookies", cookies])
    cmd.append(url)

    extra = _log_extra(url)
    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired as e:
        logger.warning("gallery-dl images: timed out after 60s", extra=extra)
        raise DownloadError(
            MSG_FETCH_FAILED,
            raw_error=str(e),
        ) from e

    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        extra["gallery_dl_stderr"] = stderr
        logger.warning("gallery-dl: failed (code %d)", result.returncode, extra=extra)
        return []

    images = sorted(
        glob.glob(f"{output_dir}/**/*.jpg", recursive=True)
        + glob.glob(f"{output_dir}/**/*.jpeg", recursive=True)
        + glob.glob(f"{output_dir}/**/*.png", recursive=True)
        + glob.glob(f"{output_dir}/**/*.webp", recursive=True)
    )
    return images


def download_gallery_dl_video(url: str, output_dir: str) -> str | None:
    """Download video using gallery-dl.

    Args:
        url: The URL to download from.
        output_dir: Directory to download into (gallery-dl creates subdirs).

    Returns:
        Downloaded video file path, or None on failure.
    """
    gd_path = _find_gallery_dl()
    if not gd_path:
        return None

    os.makedirs(output_dir, exist_ok=True)
    output_dir = os.path.abspath(output_dir)

    cmd = [gd_path, "-d", output_dir, url]
    extra = _log_extra(url)

    try:
        result = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            timeout=60,
        )
    except subprocess.TimeoutExpired as e:
        logger.warning("gallery-dl video: timed out after 60s", extra=extra)
        raise DownloadError(
            MSG_FETCH_FAILED,
            raw_error=str(e),
        ) from e

    if result.returncode != 0:
        stderr = (result.stderr or "").strip()
        extra["gallery_dl_stderr"] = stderr
        logger.warning("gallery-dl video: failed (code %d)", result.returncode, extra=extra)
        return None

    # Find downloaded video files
    video_extensions = ["*.mp4", "*.webm", "*.mkv", "*.mov"]
    videos = []
    for ext in video_extensions:
        videos.extend(glob.glob(f"{output_dir}/**/{ext}", recursive=True))

    if not videos:
        logger.warning("gallery-dl video: no video files found in %s", output_dir, extra=extra)
        return None

    # Return the largest video found, apply faststart
    video_path = max(videos, key=os.path.getsize)
    return _ensure_faststart(video_path)


_REHYDRATION_RE = re.compile(
    r'__UNIVERSAL_DATA_FOR_REHYDRATION__" type="application/json">(.*?)</script>',
    re.S,
)


def _resolve_tiktok_url(url: str) -> str:
    """Follow TikTok short-link redirects and return the final URL.

    Transient network hiccups previously caused photo posts to be
    misclassified as non-photo and fall into the doomed video flow, so
    this retries HEAD up to 3 times with backoff, then tries a streaming
    GET (some edges hang on HEAD but answer GET). Raises httpx.HTTPError
    only after every attempt failed.
    """
    headers = {"User-Agent": USER_AGENT}
    last_exc: httpx.HTTPError | None = None
    for attempt in range(3):
        if attempt:
            time.sleep(0.5 * attempt)
        try:
            with httpx.Client(timeout=15.0, follow_redirects=True, headers=headers) as client:
                response = client.head(url)
                return str(response.url)
        except httpx.HTTPError as exc:
            last_exc = exc
    try:
        with httpx.Client(timeout=15.0, follow_redirects=True, headers=headers) as client:
            with client.stream("GET", url) as response:
                return str(response.url)
    except httpx.HTTPError as exc:
        last_exc = exc
    raise last_exc


def _parse_tiktok_photo_urls(tmp_dir: str) -> list[str]:
    """Extract imagePost gallery URLs from yt-dlp --write-pages dumps."""
    urls: list[str] = []
    for dump in sorted(glob.glob(os.path.join(tmp_dir, "*"))):
        try:
            with open(dump, encoding="utf-8", errors="ignore") as f:
                html = f.read()
        except OSError:
            continue
        match = _REHYDRATION_RE.search(html)
        if not match:
            continue
        try:
            scope = json.loads(match.group(1)).get("__DEFAULT_SCOPE__", {})
        except json.JSONDecodeError:
            continue
        item = (
            scope.get("webapp.video-detail", {})
            .get("itemInfo", {})
            .get("itemStruct")
        )
        if not item or "imagePost" not in item:
            continue
        for image in item["imagePost"].get("images", []):
            url_list = image.get("imageURL", {}).get("urlList") or []
            if url_list:
                urls.append(url_list[0])
    return urls


def _extract_tiktok_photo_urls_via_pagedump(
    video_url: str, cookies: str, extra: dict
) -> tuple[list[str], str]:
    """Run yt-dlp --write-pages and parse imagePost URLs from the dump.

    Returns (urls, error): urls is non-empty on success; error is a
    short technical description for logging when extraction fails.
    """
    tmp_dir = tempfile.mkdtemp(prefix="tiktok_pages_")
    try:
        args = ["--skip-download", "--write-pages"]
        if cookies and os.path.isfile(cookies):
            args += ["--cookies", os.path.abspath(cookies)]
        args.append(video_url)

        logger.info("tiktok photos: running yt-dlp for page dump", extra=extra)
        try:
            result = _run_ytdlp(args, timeout=60, cwd=tmp_dir)
        except (subprocess.TimeoutExpired, FileNotFoundError) as exc:
            logger.warning("tiktok photos: yt-dlp failed: %s", exc, extra=extra)
            return [], str(exc)

        if result.returncode != 0:
            stderr = (result.stderr or "").strip()
            extra["yt_dlp_stderr"] = stderr
            logger.warning("tiktok photos: yt-dlp failed (code %d)", result.returncode, extra=extra)
            return [], stderr or f"yt-dlp exited {result.returncode}"

        urls = _parse_tiktok_photo_urls(tmp_dir)
        if not urls:
            return [], "no imagePost data in page dump"
        return urls, ""
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


def _download_tiktok_images(urls: list[str], output_dir: str, extra: dict) -> list[str]:
    """Fetch image URLs into output_dir. Returns [] on any failure."""
    os.makedirs(output_dir, exist_ok=True)
    paths: list[str] = []
    try:
        with httpx.Client(timeout=30.0, headers={"User-Agent": USER_AGENT}) as client:
            for i, image_url in enumerate(urls, 1):
                response = client.get(image_url)
                response.raise_for_status()
                ext = os.path.splitext(image_url.split("?")[0])[1] or ".jpg"
                path = os.path.join(output_dir, f"tiktok_photo_{i}{ext}")
                with open(path, "wb") as f:
                    f.write(response.content)
                paths.append(path)
    except Exception as exc:
        logger.warning("tiktok photos: image download failed: %s", exc, extra=extra)
        return []
    return paths


def download_tiktok_photo_images(url: str, output_dir: str, cookies: str = "") -> list[str]:
    """Download a TikTok photo-post gallery via yt-dlp's rehydration page dump.

    yt-dlp cannot download photo galleries (its TikTok extractor does not
    even match /photo/ URLs), but its challenge-cookie page fetch retrieves
    the full __UNIVERSAL_DATA_FOR_REHYDRATION__ JSON containing the
    imagePost image URLs. This runs yt-dlp with --write-pages against the
    /video/ form of the URL, parses the dump, and downloads each image;
    gallery-dl is tried as a safety net before giving up.

    Returns:
        Downloaded file paths on success; [] when the URL is not a photo
        post (callers continue with the regular video flow).

    Raises:
        DownloadError: the URL IS a photo post, but the page-dump
        extraction and the gallery-dl fallback both failed.
    """
    extra = _log_extra(url, "tiktok")

    if "/photo/" in url:
        final_url = url
    elif "/video/" in url:
        return []
    else:
        try:
            final_url = _resolve_tiktok_url(url)
        except Exception as exc:
            logger.warning("tiktok photos: redirect resolve failed: %s", exc, extra=extra)
            return []
        if "/photo/" not in final_url:
            return []

    # yt-dlp only matches /video/ URLs; photo posts also answer on that form
    video_url = final_url.replace("/photo/", "/video/", 1)

    image_urls, last_error = _extract_tiktok_photo_urls_via_pagedump(video_url, cookies, extra)

    paths: list[str] = []
    if image_urls:
        paths = _download_tiktok_images(image_urls, output_dir, extra)

    if paths:
        logger.info("tiktok photos: downloaded %d images", len(paths), extra=extra)
        return paths

    # Known photo post with a failed page-dump path: gallery-dl safety net
    gdl_images = download_gallery_dl_images(url, output_dir, cookies)
    if gdl_images:
        logger.info("tiktok photos: rescued by gallery-dl (%d images)", len(gdl_images), extra=extra)
        return gdl_images

    logger.warning("tiktok photos: all extraction methods failed", extra=extra)
    raise DownloadError(MSG_IMAGE_POST_FETCH_FAILED, raw_error=last_error)
