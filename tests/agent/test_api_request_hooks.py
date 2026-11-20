"""The request-options hook must not copy private provider inputs."""

from agent.api_request_hooks import ApiRequestHooksMixin


def test_request_hook_options_do_not_copy_private_request_fields():
    hooks = ApiRequestHooksMixin()
    request = {
        "max_tokens": 240, "temperature": 0.3, "top_p": "a private string",
        "headers": {"example": "internal"}, "tools": [{"description": "private"}],
        "messages": [{"role": "user", "content": "private"}],
    }
    assert hooks._api_request_options_for_hook(request) == {"max_tokens": 240, "temperature": 0.3}
    assert hooks._api_request_payload_for_hook(request)["body"]["headers"] == "<redacted>"
