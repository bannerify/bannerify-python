"""Bannerify Client for Python"""

import hashlib
import hmac
import json
import time
from typing import Any, ContextManager, Dict, Iterator, List, Optional, Union
from urllib.parse import quote, quote_plus

import httpx

from ._request import plain, present
from ._version import __version__
from .api import CREATE_IMAGE_FORMATS, GeneratedApi
from .models import Modification

VIDEO_FORMATS = {"m3u8", "mp4"}

# The waits in seconds before each new read of a video whose stream dropped.
RECONNECT_DELAYS = (1.0, 2.0, 4.0, 8.0)


def _encode_form(value: str) -> str:
    """Encode a string like JavaScript's URLSearchParams.

    The server rebuilds the signed text with URLSearchParams. quote_plus differs
    for "*", which URLSearchParams keeps, and "~", which URLSearchParams encodes.
    """
    return quote_plus(value, safe="*").replace("~", "%7E")


def _encode_query(params: Dict[str, str]) -> str:
    """Join the parameters sorted by name, each key and value encoded like URLSearchParams."""
    return "&".join(
        f"{_encode_form(key)}={_encode_form(value)}" for key, value in sorted(params.items())
    )


def _modifications_json(
    modifications: Union[List[Union[Modification, Dict[str, Any]]], Dict[str, Any]],
) -> str:
    """The modifications as compact JSON"""
    return json.dumps(plain(modifications), separators=(",", ":"))


def _read_events(response: httpx.Response) -> Iterator[Dict[str, Any]]:
    """The JSON of each 'data' field of a server-sent event stream"""
    data: List[str] = []
    for line in response.iter_lines():
        if line.startswith("data:"):
            data.append(line[5:].strip())
        elif line == "" and data:
            yield json.loads("\n".join(data))
            data = []


class BannerifyClient(GeneratedApi):
    """Bannerify API Client
    
    A simple, developer-friendly client for the Bannerify API.
    Generate images and PDFs from templates at scale. The methods that only send a
    request are in api.py, made from the OpenAPI spec.
    
    Example:
        >>> client = BannerifyClient("your-api-key")
        >>> result = client.create_image("tpl_xxx", modifications={"title": "Hello World"})
        >>> if "result" in result:
        ...     with open("output.png", "wb") as f:
        ...         f.write(result["result"])
    """

    def __init__(
        self,
        api_key: str,
        base_url: str = "https://api.bannerify.co/v1",
        timeout: float = 60.0,
    ):
        """Initialize the Bannerify client
        
        Args:
            api_key: Your Bannerify API key
            base_url: API base URL (default: https://api.bannerify.co/v1)
            timeout: Request timeout in seconds (default: 60.0)
        """
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._client = httpx.Client(
            timeout=timeout,
            headers={
                "Authorization": f"Bearer {api_key}",
                "User-Agent": f"bannerify-python/{__version__}",
            },
        )

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_val, exc_tb):
        self.close()

    def close(self):
        """Close the HTTP client"""
        self._client.close()

    def render_video(
        self,
        template_id: str,
        modifications: Optional[Union[List[Union[Modification, Dict[str, Any]]], Dict[str, Any]]] = None,
    ) -> Iterator[Dict[str, Any]]:
        """Render a video template as an MP4 and stream the events of the render

        Each second of the video counts as one generation, and as two at 60 fps. When
        the stream drops, the client reads the same video again by its id, so the video does not render twice.

        Args:
            template_id: Template ID
            modifications: Values by layer name, or a list of modifications

        Yields:
            Event dicts: {'type': 'created', 'id', 'warnings'} with the id of the video and
            what the render does not use of the modifications,
            {'type': 'queued', 'ahead'} while the video waits for a renderer,
            {'type': 'progress', 'frame', 'totalFrames', 'progress'} while its frames render,
            then {'type': 'done', 'url'} or {'type': 'error', 'error'}
        """
        yield from self._follow_video(
            render=present(
                {
                    "apiKey": self.api_key,
                    "templateId": template_id,
                    "modifications": modifications or [],
                }
            )
        )

    def create_video(
        self,
        template_id: str,
        modifications: Optional[Union[List[Union[Modification, Dict[str, Any]]], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Start the render of a video template and answer its id at once

        The client does not send this request again, because a second request
        renders a second video. Read the video later with get_video or watch_video.

        Args:
            template_id: Template ID
            modifications: Values by layer name, or a list of modifications

        Returns:
            Dict with either 'result' (dict with 'id' and 'status': 'queued') or 'error' (dict)
        """
        return self._request(
            "POST",
            "/templates/renderVideo",
            params={"wait": "false"},
            json={
                "apiKey": self.api_key,
                "templateId": template_id,
                "modifications": modifications or [],
            },
            result=lambda response: response.json(),
        )

    def watch_video(self, video_id: str) -> Iterator[Dict[str, Any]]:
        """Stream the events of a video again, from its latest one, as render_video does

        Args:
            video_id: Video ID (e.g., 'vid_xxx'), from the 'created' event of render_video

        Yields:
            The event dicts of render_video, without 'created'
        """
        yield from self._follow_video(video_id=video_id)

    def _follow_video(
        self,
        video_id: Optional[str] = None,
        render: Optional[Dict[str, Any]] = None,
    ) -> Iterator[Dict[str, Any]]:
        """The events of a video until 'done' or 'error'

        The first request sends the render payload when there is one, else it reads the
        video by its id. When the stream drops, the client waits and reads the video
        again by its id (from 'created'). It never sends the render again, because that
        renders and bills a second video. A refused render is the last event, and so is
        a refused read, except a server error, which is tried again.
        """
        for delay in (*RECONNECT_DELAYS, None):
            try:
                with self._open_video_events(video_id, render) as response:
                    if response.status_code == 200:
                        for event in _read_events(response):
                            if event["type"] == "created":
                                video_id = event["id"]
                            yield event
                            if event["type"] in ("done", "error"):
                                return
                    elif response.status_code < 500 or render is not None:
                        response.read()
                        yield {"type": "error", **self._response_error(response)}
                        return
            except httpx.RequestError:
                pass  # The connection dropped: read the video again below.

            if video_id is None or delay is None:
                message = (
                    f"Lost the connection to the video {video_id}. Read it again with get_video."
                    if video_id
                    else "Lost the connection before the video got an id."
                )
                yield {"type": "error", **self._build_error("TIMEOUT_ERROR", message)}
                return
            time.sleep(delay)
            render = None

    def _open_video_events(
        self, video_id: Optional[str], render: Optional[Dict[str, Any]]
    ) -> ContextManager[httpx.Response]:
        """Open the event stream of a new render, or of the video video_id"""
        # A render can wait in line for minutes, so only the connection has a timeout.
        timeout = httpx.Timeout(self.timeout, read=None)
        headers = {"Accept": "text/event-stream"}
        if render is not None:
            return self._client.stream(
                "POST",
                f"{self.base_url}/templates/renderVideo",
                params={"stream": "true"},
                json=render,
                headers=headers,
                timeout=timeout,
            )
        return self._client.stream(
            "GET",
            f"{self.base_url}/videos/{quote(str(video_id), safe='')}",
            params={"apiKey": self.api_key, "stream": "true"},
            headers=headers,
            timeout=timeout,
        )

    def render_and_wait_video(
        self,
        template_id: str,
        modifications: Optional[Union[List[Union[Modification, Dict[str, Any]]], Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        """Render a video template as an MP4 and wait until it is stored

        Args:
            template_id: Template ID
            modifications: Values by layer name, or a list of modifications

        Returns:
            Dict with either 'result' (URL string of the MP4) or 'error' (dict)
        """
        warnings: List[Dict[str, Any]] = []
        for event in self.render_video(template_id, modifications):
            if event["type"] == "created":
                warnings = event.get("warnings") or []
            if event["type"] == "done":
                return {"result": event["url"], **({"warnings": warnings} if warnings else {})}
            if event["type"] == "error":
                return {"error": event["error"]}
        return self._build_error("STREAM_ENDED", "The render ended before the video was done")

    def generate_image_signed_url(
        self,
        template_id: str,
        modifications: Optional[Union[List[Union[Modification, Dict[str, Any]]], Dict[str, Any]]] = None,
        format: str = "png",
        nocache: bool = False,
        quality: Optional[int] = None,
        frame: Optional[int] = None,
    ) -> str:
        """Generate a signed URL for on-demand image generation
        
        Args:
            template_id: Template ID
            modifications: Values by layer name, or a list of modifications
            format: Output format - 'png', 'jpeg', or 'webp'
            nocache: Bypass cache
            quality: Encoder quality of jpeg and webp, from 1 to 100
            frame: For a video template: the frame of the video to draw, from 0
            
        Returns:
            The signed URL string
            
        Example:
            >>> url = client.generate_image_signed_url(
            ...     "tpl_xxx",
            ...     modifications=[{"name": "title", "text": "Dynamic"}]
            ... )
            >>> print(f"<img src='{url}' />")
        """
        params: Dict[str, str] = {}

        if format:
            normalized_format = format.lower()
            if normalized_format not in CREATE_IMAGE_FORMATS:
                raise ValueError("format must be one of: png, jpeg, webp")
            params["format"] = normalized_format

        if modifications:
            params["modifications"] = _modifications_json(modifications)

        if quality is not None:
            params["quality"] = str(quality)

        if frame is not None:
            params["frame"] = str(frame)

        if nocache:
            params["nocache"] = "true"

        return self._signed_url(template_id, params)

    def generate_video_signed_url(
        self,
        template_id: str,
        modifications: Optional[Union[List[Union[Modification, Dict[str, Any]]], Dict[str, Any]]] = None,
        format: Optional[str] = None,
        nocache: bool = False,
    ) -> str:
        """Generate a signed URL of a video template, without a request

        Args:
            template_id: Template ID of a video template
            modifications: Values by layer name, or a list of modifications
            format: 'mp4' (the default) for the video link, an MP4 that starts to
                play while the video renders, in the <video> tag of every
                browser; 'm3u8' for the same video as an HLS playlist
            nocache: Bypass cache

        Returns:
            The signed URL string

        Example:
            >>> url = client.generate_video_signed_url(
            ...     "tpl_xxx",
            ...     modifications=[{"name": "title", "text": "Dynamic"}]
            ... )
            >>> print(f"<video src='{url}' controls></video>")
        """
        params: Dict[str, str] = {}

        if format:
            normalized_format = format.lower()
            if normalized_format not in VIDEO_FORMATS:
                raise ValueError("format must be one of: m3u8, mp4")
            params["format"] = normalized_format

        if modifications:
            params["modifications"] = _modifications_json(modifications)

        if nocache:
            params["nocache"] = "true"

        return self._signed_url(template_id, params)

    def _signed_url(self, template_id: str, params: Dict[str, str]) -> str:
        """The URL of /templates/signedurl with `params`, signed with the API key"""
        params = {
            **params,
            "apiKeyHashed": hashlib.sha256(self.api_key.encode()).hexdigest(),
            "templateId": template_id,
        }

        # Generate signature: HMAC keyed with the API key, so the URL can be
        # shared without exposing anything that can sign a different one.
        query_string = _encode_query(params)
        sign = hmac.new(
            self.api_key.encode(), query_string.encode(), hashlib.sha256
        ).hexdigest()

        return f"{self.base_url}/templates/signedurl?{query_string}&sign={sign}"
