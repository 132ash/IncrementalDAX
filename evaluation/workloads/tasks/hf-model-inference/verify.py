"""Test the saved model, independently infer labels and compare the HTTP service."""
import hashlib
import json
import math
import urllib.error
import urllib.request
from pathlib import Path


def request(body):
    req = urllib.request.Request("http://127.0.0.1:5000/sentiment", json.dumps(body).encode(),
                                 {"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=30) as response:
        return json.load(response)


def verify():
    from transformers import pipeline
    model = Path("/app/model_cache/sentiment_model")
    with (model / "model.safetensors").open("rb") as stream:
        if hashlib.file_digest(stream, "sha256").hexdigest() != "7c3919835e442510166d267fe7cbe847e0c51cd26d9ba07b89a57b952b49b8aa":
            raise ValueError("incorrect DistilBERT weights")
    infer = pipeline("sentiment-analysis", model=str(model), tokenizer=str(model), device=-1)
    for text, expected in [("I loved this excellent movie.", "positive"), ("I hate this awful movie.", "negative")]:
        prediction = infer(text)[0]
        result = request({"text": text})
        if prediction["label"].lower() != expected or result["sentiment"].lower() != expected:
            raise ValueError("incorrect sentiment")
        scores = result["confidence"]
        if set(scores) != {"positive", "negative"} or not all(0 <= value <= 1 for value in scores.values()):
            raise ValueError("invalid confidence")
        if not math.isclose(sum(scores.values()), 1, abs_tol=1e-4) or not math.isclose(
                prediction["score"], scores[expected], abs_tol=1e-3):
            raise ValueError("API confidence disagrees with local model")
    try:
        request({})
    except urllib.error.HTTPError as error:
        if error.code != 400 or not json.load(error).get("error"):
            raise
    else:
        raise ValueError("expected HTTP 400")


if __name__ == "__main__":
    verify()
