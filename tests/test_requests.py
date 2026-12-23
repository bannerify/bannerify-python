"""Every request of testdata/requests.json, sent through the client.

The cases come from the OpenAPI spec, not from the generator of the client. A test
finds its method from the operationId, so a new endpoint needs no edit here.
"""

import json
import os
import re
import sys
import unittest

import httpx

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))

from bannerify import BannerifyClient, Modification  # noqa: E402

with open(os.path.join(os.path.dirname(__file__), "..", "testdata", "requests.json")) as f:
    TESTDATA = json.load(f)


def snake(name):
    """createImage -> create_image, s3Config -> s3_config"""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name).lower()


def send(case, options):
    """Call the method of a case. Answers the requests that it sent, and its result."""
    requests = []
    answer = case["response"]

    def handler(request):
        requests.append(request)
        if answer["contentType"] == "application/json":
            return httpx.Response(answer["status"], json=answer["body"])
        return httpx.Response(
            answer["status"],
            headers={"content-type": answer["contentType"]},
            content=answer["body"].encode(),
        )

    client = BannerifyClient(TESTDATA["apiKey"])
    client._client = httpx.Client(transport=httpx.MockTransport(handler))
    method = getattr(client, snake(case["operationId"]))
    result = method(
        *case["arguments"].values(), **{snake(key): value for key, value in options.items()}
    )
    return requests, result


class GeneratedRequestTest(unittest.TestCase):
    def check(self, case, options):
        requests, result = send(case, options)
        expected = case["request"]

        self.assertNotIn("error", result)
        self.assertEqual(1, len(requests))
        request = requests[0]
        self.assertEqual(expected["method"], request.method)
        path = request.url.raw_path.decode().split("?")[0]
        self.assertEqual(expected["path"], path)
        self.assertEqual(expected["query"], dict(request.url.params))

        if expected["body"] is None:
            self.assertEqual(b"", request.content)
            return
        body = json.loads(request.content)
        for key, value in expected["defaults"].items():
            if key in body and key not in expected["body"]:
                self.assertEqual(value, body.pop(key), key)
        self.assertEqual(expected["body"], body)

    def test_sends_the_requests_of_the_spec(self):
        for case in TESTDATA["cases"]:
            with self.subTest(operation=case["operationId"], name=case["name"]):
                self.check(case, case["options"])

    def test_sends_models_as_their_dicts(self):
        for case in TESTDATA["cases"]:
            modifications = case["options"].get("modifications")
            if modifications is None:
                continue
            with self.subTest(operation=case["operationId"], name=case["name"]):
                models = [Modification(**modification) for modification in modifications]
                self.check(case, {**case["options"], "modifications": models})

    def test_modification_has_the_fields_of_the_spec(self):
        self.assertEqual(
            sorted(TESTDATA["modificationFields"]), sorted(Modification.model_fields)
        )


if __name__ == "__main__":
    unittest.main()
