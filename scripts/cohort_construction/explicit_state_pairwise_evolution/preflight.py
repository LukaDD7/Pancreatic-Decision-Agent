"""Check the established Qwen route with a synthetic JSON request."""

from .inputs import PLAN
from ..model_api import load_boyu_settings
from ..natural_decision_probe.runner import ROOT, _checked_attempt, boyu_client, completion
from ..pairwise_evolution_pilot.execution import freeze_file, response_json


def main():
    model = PLAN["verifier_preferred"]
    route = {"provider": "boyu", "endpoint": load_boyu_settings(ROOT).chat_completions_url,
             "reported_model": model, "parameters": {"model": model, "temperature": 0, "max_tokens": 16000,
                                                     "response_format": {"type": "json_object"}}}
    folder = ROOT / "private/route-preflight-v03/qwen"
    messages = [{"role": "system", "content": "Return a JSON object."},
                {"role": "user", "content": 'Test transport with no patient data. Return {"status":"OK"}.'}]
    key = "v03/qwen/preflight"
    if (folder / "request.json").is_file():
        receipt = _checked_attempt(folder, key, route, messages)
    else:
        with boyu_client(route, read_timeout=45) as client:
            receipt = completion(folder, key, route, messages, lambda payload: client.post(route["endpoint"], json=payload))
    if receipt["status"] == "COMPLETE" and response_json(receipt["raw_assistant_text"]) == {"status": "OK"}:
        freeze_file(folder / "route.json", route)
    print(receipt["status"])


if __name__ == "__main__":
    main()
