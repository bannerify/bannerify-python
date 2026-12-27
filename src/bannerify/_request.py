"""The one way the client sends a request and reports an error."""

import json as jsonlib
from typing import Any, Callable, Dict, Mapping, Optional

import httpx
from pydantic import BaseModel


def plain(value: Any) -> Any:
    """The value as JSON data: the Pydantic models without their None fields"""
    if isinstance(value, BaseModel):
        return value.model_dump(exclude_none=True)
    if isinstance(value, list):
        return [plain(item) for item in value]
    return value


def present(fields: Mapping[str, Any]) -> Dict[str, Any]:
    """The fields that have a value, as JSON data. An unset field is not sent."""
    return {key: plain(value) for key, value in fields.items() if value is not None}


class Requester:
    api_key: str
    base_url: str
    _client: httpx.Client

    def _request(
        self,
        method: str,
        path: str,
        *,
        result: Callable[[httpx.Response], Any],
        params: Optional[Dict[str, Any]] = None,
        json: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """Send one request. Answers 'result', read from a successful response, or 'error'.

        A render also answers 'warnings' when it did not use all of the modifications.
        """
        try:
            response = self._client.request(
                method,
                f"{self.base_url}{path}",
                params=None if params is None else present(params),
                json=None if json is None else present(json),
            )
            if response.is_success:
                warnings = response.headers.get("bannerify-warnings")
                return {
                    "result": result(response),
                    **({"warnings": jsonlib.loads(warnings)} if warnings else {}),
                }
            return self._response_error(response)
        except httpx.TimeoutException:
            return self._build_error("TIMEOUT", "Request timed out")
        except httpx.RequestError as e:
            return self._build_error("REQUEST_ERROR", str(e))
        except Exception as e:
            return self._build_error("EXCEPTION", str(e))

    def _response_error(self, response: httpx.Response) -> Dict[str, Any]:
        """The error of a refused request: the API error object, or an HTTP_ERROR"""
        if response.headers.get("content-type", "").startswith("application/json"):
            error_data = response.json()
            if "error" in error_data:
                return {"error": error_data["error"]}
        return self._build_error(
            "HTTP_ERROR", f"HTTP {response.status_code}: {response.text[:100]}"
        )

    def _build_error(self, code: str, message: str) -> Dict[str, Any]:
        """An error that the client creates itself"""
        return {
            "error": {
                "code": code,
                "message": message,
                "docs": "https://bannerify.co/docs",
            }
        }
