import os
import re
import time
import requests
from dotenv import load_dotenv

load_dotenv()

DEFAULT_JUDGE0_URL = "https://ce.judge0.com"
JUDGE0_URL = os.getenv("JUDGE0_API_URL", DEFAULT_JUDGE0_URL).rstrip("/")
JUDGE0_API_KEY = os.getenv("JUDGE0_API_KEY", "").strip()
RAPIDAPI_KEY = os.getenv("RAPIDAPI_KEY", "").strip()
RAPIDAPI_HOST = os.getenv("RAPIDAPI_HOST", "judge0-ce.p.rapidapi.com").strip()
EXECUTION_PROVIDER = os.getenv("EXECUTION_PROVIDER", "auto").strip().lower()

WANDBOX_BASE_URL = os.getenv("WANDBOX_API_URL", "https://wandbox.org").rstrip("/")

# Judge0 language IDs
LANGUAGE_IDS = {
    "python": 100,
    "java": 91,
    "cpp": 105
}

# Wandbox compiler defaults (verified against https://wandbox.org/api/list.json)
WANDBOX_COMPILERS = {
    "python": os.getenv("WANDBOX_PYTHON_COMPILER", "cpython-3.12.16"),
    "java": os.getenv("WANDBOX_JAVA_COMPILER", "openjdk-jdk-21+35"),
    "cpp": os.getenv("WANDBOX_CPP_COMPILER", "gcc-13.2.0"),
}

_wandbox_fallback_cache = {}


def _build_judge0_headers():
    headers = {"Content-Type": "application/json"}
    if RAPIDAPI_KEY:
        headers["X-RapidAPI-Key"] = RAPIDAPI_KEY
        headers["X-RapidAPI-Host"] = RAPIDAPI_HOST
    elif JUDGE0_API_KEY:
        headers["X-Auth-Token"] = JUDGE0_API_KEY
    return headers


def _request_with_retry(method, url, *, retries=2, backoff=1.5, **kwargs):
    last_response = None
    for attempt in range(retries):
        response = requests.request(method, url, **kwargs)
        if response.status_code in (502, 503, 504) and attempt < retries - 1:
            last_response = response
            time.sleep(backoff * (attempt + 1))
            continue
        return response
    return last_response


def _has_configured_judge0():
    return bool(
        RAPIDAPI_KEY
        or JUDGE0_API_KEY
        or (JUDGE0_URL and JUDGE0_URL != DEFAULT_JUDGE0_URL)
    )


def _execute_with_judge0(source_code: str, language: str, stdin: str = ""):
    language_id = LANGUAGE_IDS[language]
    headers = _build_judge0_headers()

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
        timeout=20
    )

    if response.status_code >= 400:
        raise RuntimeError(
            f"Judge0 rejected the submission (HTTP {response.status_code})."
        )

    token = response.json().get("token")
    if not token:
        raise RuntimeError("Judge0 did not return a submission token.")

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
            timeout=20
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


def _discover_wandbox_compiler(language: str):
    if language in _wandbox_fallback_cache:
        return _wandbox_fallback_cache[language]

    response = requests.get(f"{WANDBOX_BASE_URL}/api/list.json", timeout=15)
    response.raise_for_status()
    compilers = response.json()

    if language == "python":
        matches = [
            c["name"] for c in compilers
            if c.get("language") == "Python"
            and c.get("name", "").startswith("cpython-3.")
        ]
    elif language == "java":
        matches = [
            c["name"] for c in compilers
            if c.get("language") == "Java"
        ]
    else:
        matches = [
            c["name"] for c in compilers
            if c.get("language") == "C++"
            and c.get("name", "").startswith("gcc-")
            and not c.get("name", "").endswith("head")
        ]

    if not matches:
        raise RuntimeError(f"No Wandbox compiler available for {language}.")

    chosen = matches[0]
    _wandbox_fallback_cache[language] = chosen
    return chosen


def _normalize_java_for_wandbox(source_code: str) -> str:
    # Wandbox saves Java source as prog.java, so a public top-level class fails javac.
    return re.sub(
        r"(?m)^(\s*)public\s+((?:final\s+|abstract\s+)?class\s+\w+)",
        r"\1\2",
        source_code,
        count=1,
    )


def _execute_with_wandbox(source_code: str, language: str, stdin: str = ""):
    compiler = WANDBOX_COMPILERS[language]
    code_to_run = (
        _normalize_java_for_wandbox(source_code)
        if language == "java"
        else source_code
    )

    if stdin and not stdin.endswith("\n"):
        stdin = stdin + "\n"

    payload = {
        "compiler": compiler,
        "code": code_to_run,
        "stdin": stdin,
        "save": False,
    }

    compile_url = f"{WANDBOX_BASE_URL}/api/compile.json"
    response = _request_with_retry(
        "POST",
        compile_url,
        json=payload,
        timeout=45,
    )

    # If the pinned compiler name was upgraded on Wandbox, discover the current one once.
    if response.status_code == 500:
        discovered = _discover_wandbox_compiler(language)
        if discovered != compiler:
            payload["compiler"] = discovered
            WANDBOX_COMPILERS[language] = discovered
            response = _request_with_retry(
                "POST",
                compile_url,
                json=payload,
                timeout=45,
            )

    if response.status_code >= 400:
        raise RuntimeError(
            f"Wandbox execution failed (HTTP {response.status_code})."
        )

    result = response.json()
    exit_status = str(result.get("status", "")).strip()
    signal = (result.get("signal") or "").strip()
    compiler_error = (result.get("compiler_error") or result.get("compiler_output") or "").strip()
    program_output = result.get("program_output") or ""
    program_error = (result.get("program_error") or "").strip()

    if exit_status == "0" and not signal:
        return {
            "status": "Accepted",
            "status_id": 3,
            "output": program_output,
            "error": "",
            "time": None,
            "memory": None,
        }

    if compiler_error and not program_error:
        return {
            "status": "Compilation Error",
            "status_id": 6,
            "output": program_output,
            "error": compiler_error,
            "time": None,
            "memory": None,
        }

    error_detail = program_error or compiler_error
    if not error_detail:
        error_detail = (
            f"Process terminated with signal {signal}."
            if signal
            else f"Process exited with status {exit_status}."
        )

    return {
        "status": "Runtime Error",
        "status_id": 11,
        "output": program_output,
        "error": error_detail,
        "time": None,
        "memory": None,
    }


def execute_code(source_code: str, language: str, stdin: str = ""):
    """
    Execute user code using Judge0 or Wandbox (with automatic fallback).
    """

    language = language.lower().strip()

    if language not in LANGUAGE_IDS:
        raise ValueError(
            "Unsupported language. Use Python, Java or C++."
        )

    if EXECUTION_PROVIDER == "judge0":
        return _execute_with_judge0(source_code, language, stdin)

    if EXECUTION_PROVIDER == "wandbox":
        return _execute_with_wandbox(source_code, language, stdin)

    # Auto mode: prefer Judge0 only when explicitly configured with a key or custom URL;
    # otherwise use Wandbox first since the public ce.judge0.com instance returns 502.
    providers = (
        [_execute_with_judge0, _execute_with_wandbox]
        if _has_configured_judge0()
        else [_execute_with_wandbox, _execute_with_judge0]
    )

    last_error = None
    for provider in providers:
        try:
            return provider(source_code, language, stdin)
        except (requests.RequestException, TimeoutError, RuntimeError) as exc:
            last_error = exc
            continue

    raise RuntimeError(
        f"Code execution service is currently unavailable. Last error: {last_error}"
    )
