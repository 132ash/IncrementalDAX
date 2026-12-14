"""Run the pinned Terminal-Bench checks offline, without installing a test runner."""
import runpy


def verify(path="/tests/test_outputs.py"):
    tests = runpy.run_path(path)
    tests["test_model_downloaded"]()
    tests["test_flask_api_running"]()
    tests["test_sentiment_endpoint"]()
    tests["test_api_error_handling"]()


if __name__ == "__main__":
    verify()
