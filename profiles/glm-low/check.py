"""Check the optional GLM wire profile using a local stand-in for HTTPS."""
import io
import json
import os
from unittest.mock import patch

from sempu.providers.glm_low import BASE_URL, MODEL
from sempu.providers.openai_compat import OpenAICompatibleProvider
from sempu.types import RoutingContext, RuntimeState


def main():
    endpoint = OpenAICompatibleProvider(BASE_URL, MODEL)
    response = io.BytesIO(json.dumps({"model": MODEL, "choices": [{"finish_reason": "stop",
        "message": {"role": "assistant", "reasoning_content": "fixture", "content": "ok"}}],
        "usage": {"completion_tokens_details": {"reasoning_tokens": 1}}}).encode())
    response.status = 200
    response.headers = {}
    with patch.dict(os.environ, {"AGENT_RUNTIME_FORBID_REASONING": "false"}), patch("urllib.request.build_opener") as opener:
        opener.return_value.open.return_value = response
        result = endpoint.complete(RuntimeState("test", [{"role":"user","content":"test"}]), [],
                                   RoutingContext(reasoning_mode="on", requested_model=MODEL))
        request = opener.return_value.open.call_args.args[0]
        body = json.loads(request.data)
        assert request.full_url == BASE_URL + "/chat/completions"
        assert body["reasoning_effort"] == "low" and body["thinking"] == {"type":"enabled"}
        assert "chat_template_kwargs" not in body and result.content == "ok"
    print("GLM low request and reasoning-bearing response verified")


if __name__ == "__main__":
    main()
