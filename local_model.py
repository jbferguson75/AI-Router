"""Structured requests to model weights installed on the local Ollama server."""

import json
import re

import httpx


LOCAL_BLOB = re.compile(r"(?im)^FROM .*[\\/]blobs[\\/]sha256[-:][0-9a-f]{64}(?:\"|\s|$)")


def structured_chat(model, capability, schema, message):
    timeout = 300 if capability == "vision" else 90
    with httpx.Client(base_url="http://127.0.0.1:11434", timeout=timeout, trust_env=False) as client:
        response = client.post("/api/show", json={"model": model}, timeout=10)
        response.raise_for_status()
        info = response.json()
        if (info.get("remote_host") or info.get("remote_model")
                or capability not in (info.get("capabilities") or [])
                or not LOCAL_BLOB.search(info.get("modelfile") or "")):
            raise ValueError(f"Choose an installed local Ollama model with {capability} support.")
        response = client.post("/api/chat", json={
            "model": model, "stream": False, "format": schema,
            "options": {"temperature": 0}, "messages": [message],
        })
        response.raise_for_status()
    return json.loads(response.json()["message"]["content"])
