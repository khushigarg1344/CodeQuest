
import os
import time
import requests
from dotenv import load_dotenv

load_dotenv()

JUDGE0_URL = os.getenv(
    "JUDGE0_API_URL",
    "https://ce.judge0.com"
).rstrip("/")
JUDGE0_API_KEY = os.getenv("JUDGE0_API_KEY", "").strip()
RAPIDAPI_KEY = os.getenv("RAPIDAPI_KEY", "").strip()
RAPIDAPI_HOST = os.getenv("RAPIDAPI_HOST", "judge0-ce.p.rapidapi.com").strip()

# Judge0 language IDs
LANGUAGE_IDS = {
    "python": 100,
    "java": 91,
    "cpp": 105
}


def _build_headers():
    headers = {"Content-Type": "application/json"}
    if RAPIDAPI_KEY:
        headers["X-RapidAPI-Key"] = RAPIDAPI_KEY
        headers["X-RapidAPI-Host"] = RAPIDAPI_HOST
    elif JUDGE0_API_KEY:
        headers["X-Auth-Token"] = JUDGE0_API_KEY
    return headers


def _request_with_retry(method, url, *, retries=3, backoff=1.5, **kwargs):
    last_response = None
    for attempt in range(retries):
        response = requests.request(method, url, **kwargs)
        if response.status_code in (502, 503, 504) and attempt < retries - 1:
            last_response = response
            time.sleep(backoff * (attempt + 1))
            continue
        return response
    return last_response


def execute_code(source_code: str, language: str, stdin: str = ""):
    """
    Submit code to Judge0 and return its execution result.
    """

    language = language.lower().strip()

    if language not in LANGUAGE_IDS:
        raise ValueError(
            "Unsupported language. Use Python, Java or C++."
        )

    language_id = LANGUAGE_IDS[language]
    headers = _build_headers()

    # Step 1: Submit code
    submission_url = f"{JUDGE0_URL}/submissions"

    payload = {
        "source_code": source_code,
        "language_id": language_id,
        "stdin": stdin
    }

    response = _request_with_retry(
        "POST",
        submission_url,
        params={"base64_encoded": "false", "wait": "false"},
        json=payload,
        headers=headers,
        timeout=30
    )

    if response.status_code >= 400:
        raise RuntimeError(
            f"Judge0 rejected the submission (HTTP {response.status_code}). "
            "If using the public ce.judge0.com instance, it may be down or rate-limited; "
            "configure JUDGE0_API_URL with RAPIDAPI_KEY or JUDGE0_API_KEY."
        )

    token = response.json().get("token")

    if not token:
        raise RuntimeError("Judge0 did not return a submission token.")

    # Step 2: Poll for execution result
    result_url = f"{JUDGE0_URL}/submissions/{token}"

    for _ in range(30):
        result_response = _request_with_retry(
            "GET",
            result_url,
            params={
                "base64_encoded": "false",
                "fields": "stdout,stderr,compile_output,message,status"
            },
            headers=headers,
            timeout=30
        )

        result_response.raise_for_status()
        result = result_response.json()

        status_id = result.get("status", {}).get("id")

        # 1 = In Queue, 2 = Processing
        if status_id not in (1, 2):
            return {
                "status": result.get("status", {}).get("description"),
                "status_id": status_id,
                "output": result.get("stdout"),
                "error": (
                    result.get("stderr")
                    or result.get("compile_output")
                    or result.get("message")
                ),
                "time": result.get("time"),
                "memory": result.get("memory")
            }

        time.sleep(1)

    raise TimeoutError("Code execution timed out while waiting for Judge0.")
