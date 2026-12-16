"""Minimal Gemini REST client shared by the vision re-read and the answerer.

- Key in the x-goog-api-key header, never in the URL (so never in logs).
- Explicit timeout per call; bounded retries with backoff on 429/5xx and
  network errors; other 4xx fail at once.
- JSON-only responses (responseMimeType=application/json), temperature 0.
Raises GeminiUnavailable on any failure; callers have a fallback.
"""

import json
import time

import httpx

API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"


class GeminiUnavailable(Exception):
    pass


def generate_json(api_key: str, model: str, parts: list[dict], timeout_seconds: float,
                  max_retries: int, system_instruction: str | None = None) -> dict | list:
    payload = {
        "contents": [{"role": "user", "parts": parts}],
        "generationConfig": {"temperature": 0, "responseMimeType": "application/json"},
    }
    if system_instruction:
        payload["systemInstruction"] = {"parts": [{"text": system_instruction}]}
    url = API_URL.format(model=model)
    headers = {"x-goog-api-key": api_key, "content-type": "application/json"}

    last_error = None
    for attempt in range(max_retries + 1):
        try:
            response = httpx.post(url, json=payload, headers=headers, timeout=timeout_seconds)
            if response.status_code == 429 or response.status_code >= 500:
                last_error = f"HTTP {response.status_code}"
            elif response.status_code != 200:
                raise GeminiUnavailable(f"HTTP {response.status_code}")   # retrying will not help
            else:
                return _parse(response.json())
        except (httpx.TimeoutException, httpx.TransportError) as error:
            last_error = type(error).__name__
        if attempt < max_retries:
            time.sleep(1.5 * (2 ** attempt))
    raise GeminiUnavailable(f"gave up after {max_retries + 1} attempts ({last_error})")


def _parse(body: dict):
    try:
        text = body["candidates"][0]["content"]["parts"][0]["text"]
        return json.loads(text)
    except (KeyError, IndexError, ValueError) as error:
        raise GeminiUnavailable(f"unexpected response shape: {type(error).__name__}") from error
