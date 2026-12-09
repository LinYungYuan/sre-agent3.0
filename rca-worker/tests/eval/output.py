import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))


def final_output(instance):
    response = instance.get("response", {})
    if isinstance(response, str):
        return json.loads(response)
    text = "".join(part.get("text", "") for part in response.get("parts", []))
    return json.loads(text)
