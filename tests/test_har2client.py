import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

import har2client as h2c


def entry(
    method,
    url,
    status=200,
    resp=None,
    mime="application/json",
    body=None,
    req_headers=None,
    resp_text=None,
):
    content = {"mimeType": mime}
    if resp_text is not None:
        content["text"] = resp_text
    elif resp is not None:
        content["text"] = json.dumps(resp)
    post = {}
    if body is not None:
        post = {"mimeType": "application/json", "text": json.dumps(body)}
    return {
        "request": {
            "method": method,
            "url": url,
            "headers": req_headers or [],
            "postData": post,
        },
        "response": {"status": status, "content": content},
    }


def sample_har():
    auth = [
        {"name": "Authorization", "value": "Bearer SUPER_SECRET_TOKEN_XYZ"},
        {"name": "Cookie", "value": "session=SECRET_COOKIE_ABC"},
    ]
    return {
        "log": {
            "version": "1.2",
            "entries": [
                entry(
                    "GET",
                    "https://api.shop.test/api/users/42/orders?limit=10&active=true",
                    resp={
                        "id": 42,
                        "name": "Ada",
                        "profile": {"tier": "gold", "score": 9.5},
                        "orders": [{"id": 1, "total": 12.5, "tags": ["new"]}],
                    },
                    req_headers=auth,
                ),
                entry(
                    "GET",
                    "https://api.shop.test/api/users/99/orders?limit=5&sort=asc",
                    resp={
                        "id": 99,
                        "name": "Lin",
                        "nickname": None,
                        "orders": [
                            {"id": 2, "total": 7, "tags": []},
                            {"id": 3, "total": 2.0, "refunded": True},
                        ],
                    },
                ),
                entry(
                    "POST",
                    "https://api.shop.test/api/users/42/orders",
                    resp={"ok": True, "order_id": 100},
                    body={"sku": "A-1", "qty": 2, "note": None},
                ),
                entry(
                    "POST",
                    "https://api.shop.test/api/users/99/orders",
                    status=201,
                    resp={"ok": True, "order_id": 101},
                    body={"sku": "B-2", "qty": 1, "gift": True},
                ),
                entry(
                    "DELETE",
                    "https://api.shop.test/api/orders/100",
                    status=204,
                    resp_text="",
                ),
                entry(
                    "GET", "https://api.shop.test/api/orders/summary", resp={"count": 3}
                ),
                entry(
                    "GET",
                    "https://api.shop.test/api/broken-auth",
                    status=401,
                    resp={"error": "unauthorized"},
                ),
                entry(
                    "GET",
                    "https://api.shop.test/static/app.js",
                    mime="application/javascript",
                    resp_text="console.log(1)",
                ),
                entry(
                    "GET", "https://cdn.other.test/assets/x.json", resp={"lib": True}
                ),
                entry(
                    "OPTIONS",
                    "https://api.shop.test/api/users",
                    resp={"allow": ["GET"]},
                ),
            ],
        }
    }


class Har2ClientTest(unittest.TestCase):
    def test_template_path_and_ident(self):
        tmpl, params = h2c.template_path(
            "/api/users/123/orders/550e8400-e29b-41d4-a716-446655440000/items/abcdef0123456789"
        )
        self.assertEqual(tmpl, "/api/users/{user_id}/orders/{order_id}/items/{item_id}")
        self.assertEqual([p[0] for p in params], ["user_id", "order_id", "item_id"])
        self.assertEqual(h2c.template_path("/api/v1/search")[0], "/api/v1/search")
        self.assertEqual(h2c._ident("class"), "class_")
        self.assertEqual(h2c._ident("1st-value"), "_1st_value")
        self.assertEqual(h2c._singular("categories"), "category")
        self.assertEqual(h2c._singular("address"), "address")

    def test_schema_inference_and_merge(self):
        a = h2c._infer(
            {"id": 1, "score": 2, "nickname": None, "tags": ["a"], "meta": {"x": True}}
        )
        b = h2c._infer(
            {"id": 2, "score": 2.5, "tags": [], "meta": {"y": 1}, "extra": "new"}
        )
        m = h2c.merge_schema(a, b)
        self.assertEqual(m["type"], "object")
        f = m["fields"]
        self.assertEqual(f["id"]["node"]["type"], "int")
        self.assertEqual(f["score"]["node"]["type"], "float")
        self.assertEqual(f["nickname"]["node"]["type"], "null")
        self.assertTrue(f["nickname"]["optional"])
        self.assertTrue(f["extra"]["optional"])
        self.assertFalse(f["id"]["optional"])
        self.assertEqual(f["tags"]["node"]["type"], "list")
        self.assertEqual(f["meta"]["node"]["type"], "object")
        self.assertTrue(f["meta"]["node"]["fields"]["y"]["optional"])
        self.assertEqual(
            h2c.merge_schema({"type": "int"}, {"type": "str"})["type"], "any"
        )
        self.assertEqual(h2c._query_schema("-3")["type"], "int")
        self.assertEqual(h2c._query_schema("true")["type"], "bool")
        self.assertEqual(h2c._query_schema("1.5")["type"], "float")

    def test_build_client_shapes_and_safety(self):
        source, stats = h2c.build_client(sample_har())
        self.assertEqual(stats["har_json_2xx"], 6)
        self.assertEqual(
            stats["kept_requests"], 5
        )  # primary origin only, 2xx JSON only
        self.assertEqual(stats["endpoints"], 3)
        self.assertEqual(stats["primary_origin"], "https://api.shop.test")
        self.assertGreaterEqual(stats["models"], 5)
        self.assertEqual(stats["auth_headers_not_embedded"], 1)
        # secrets from HAR headers must not leak into generated code
        self.assertNotIn("SUPER_SECRET_TOKEN_XYZ", source)
        self.assertNotIn("SECRET_COOKIE_ABC", source)
        self.assertNotIn("cdn.other.test", source)
        # triggers / permissive annotations / helpers
        for needle in (
            "from __future__ import annotations",
            "class ApiError(RuntimeError):",
            "TypedDict, total=False",
            "urlopen(",
            "def _url(",
            "def _request(",
            "self._request('GET', f\"/api/users/{quote(user_id, safe='')}/orders\"",
        ):
            self.assertIn(needle, source)
        ns = {}
        exec(compile(source, "<generated>", "exec"), ns)
        cls = ns["Client"]
        # method names derived from method+path+param
        self.assertTrue(hasattr(cls, "get_users_orders_user_id"))
        self.assertTrue(hasattr(cls, "post_users_orders_user_id"))
        self.assertTrue(hasattr(cls, "get_orders_summary"))
        # response/body models merged across samples: nickname optional, score float, gift optional
        self.assertIn("class GetUsersOrdersUserIdResponseOrdersItem", source)
        self.assertIn("nickname: Any", source)
        self.assertIn("gift: bool", source)
        self.assertIn("body: Optional[PostUsersOrdersUserIdBody] = None", source)
        # compile passes for both py_compile-style and our CLI
        compile(source, "generated.py", "exec")

    def test_generated_client_runtime_with_fake_urlopen(self):
        source, _ = h2c.build_client(sample_har(), client_name="ShopClient")
        ns = {}
        exec(compile(source, "<generated>", "exec"), ns)
        calls = []

        class FakeResp:
            def __init__(self, payload):
                self.payload = payload

            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return json.dumps(self.payload).encode("utf-8")

        def fake_urlopen(req, timeout=None):
            calls.append(
                (req.method, req.full_url, req.data, dict(req.header_items()), timeout)
            )
            if req.method == "DELETE":
                return FakeResp(None)  # not reached in this test
            if "/summary" in req.full_url:
                return FakeResp({"count": 3})
            return FakeResp({"id": 42, "orders": []})

        ns["urlopen"] = fake_urlopen
        client = ns["ShopClient"](headers={"X-Test": "1"}, timeout=9)
        result = client.get_users_orders_user_id("42", limit=10, active=True)
        self.assertEqual(result, {"id": 42, "orders": []})
        method, url, data, headers, timeout = calls[-1]
        self.assertEqual(method, "GET")
        self.assertEqual(
            url, "https://api.shop.test/api/users/42/orders?active=true&limit=10"
        )
        self.assertIsNone(data)
        self.assertEqual(headers.get("X-test"), "1")
        self.assertEqual(timeout, 9)
        post = client.post_users_orders_user_id("42", body={"sku": "A-1", "qty": 1})
        method, url, data, headers, timeout = calls[-1]
        self.assertEqual(method, "POST")
        self.assertEqual(url, "https://api.shop.test/api/users/42/orders")
        self.assertEqual(json.loads(data.decode("utf-8")), {"sku": "A-1", "qty": 1})
        self.assertEqual(headers.get("Content-type"), "application/json")
        # sorted query false bool and int/str; None query values are omitted
        client.get_users_orders_user_id("42", active=False, limit=3)
        self.assertEqual(
            calls[-1][1],
            "https://api.shop.test/api/users/42/orders?active=false&limit=3",
        )
        summary = client.get_orders_summary()
        self.assertEqual(calls[-1][1], "https://api.shop.test/api/orders/summary")
        self.assertEqual(summary, {"count": 3})
        # non-2xx from urlopen raises ApiError with body
        from urllib.error import HTTPError
        import io

        def err_urlopen(req, timeout=None):
            raise HTTPError(
                req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"detail":"missing"}')
            )

        ns["urlopen"] = err_urlopen
        with self.assertRaises(ns["ApiError"]) as cm:
            client.get_orders_summary()
        self.assertEqual(cm.exception.status, 404)
        self.assertIn("missing", cm.exception.body)

    def test_errors_and_skips(self):
        with self.assertRaises(ValueError):
            h2c.build_client({})
        with self.assertRaises(ValueError):
            h2c.build_client(
                {
                    "log": {
                        "entries": [
                            entry(
                                "GET",
                                "https://x.test/a",
                                mime="text/html",
                                resp_text="<html>hi</html>",
                            )
                        ]
                    }
                }
            )
        # all JSON responses are 500 -> skipped
        with self.assertRaises(ValueError):
            h2c.build_client(
                {
                    "log": {
                        "entries": [
                            entry("GET", "https://x.test/a", status=500, resp={"e": 1})
                        ]
                    }
                }
            )

    def test_base64_response_content_is_decoded(self):
        import base64

        e = entry(
            "GET", "https://api.x.test/v1/things/7", resp={"id": 7, "name": "b64"}
        )
        raw = json.dumps({"id": 7, "name": "b64"}).encode()
        e["response"]["content"] = {
            "mimeType": "application/json",
            "encoding": "base64",
            "text": base64.b64encode(raw).decode(),
        }
        src, stats = h2c.build_client({"log": {"entries": [e]}})
        self.assertEqual(stats["endpoints"], 1)
        self.assertIn("def get_v1_things_thing_id", src)
        self.assertIn("id: int", src)

    def test_sanitized_query_and_path_names(self):
        har = {
            "log": {
                "entries": [
                    entry(
                        "GET",
                        "https://api.x.test/v1/search?sort-by=created&api-key=abc&limit=2",
                        resp={"items": []},
                    ),
                    entry(
                        "GET",
                        "https://api.x.test/v1/search?sort-by=name&limit=5",
                        resp={"items": [{"id": 1}]},
                    ),
                ]
            }
        }
        src, _ = h2c.build_client(har, "ApiClient")
        self.assertIn("sort_by: Optional[str] = None", src)
        self.assertIn("api_key: Optional[str] = None", src)
        self.assertIn("'sort-by': sort_by", src)
        self.assertIn("'api-key': api_key", src)
        ns = {}
        exec(compile(src, "<g>", "exec"), ns)
        client = ns["ApiClient"]()
        seen = []

        class R:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return b'{"items": []}'

        ns["urlopen"] = lambda req, timeout=None: seen.append(req.full_url) or R()
        client.get_v1_search(sort_by="name", limit=5)
        self.assertEqual(seen[-1], "https://api.x.test/v1/search?limit=5&sort-by=name")

    def test_cli_writes_file_and_reports(self):
        with tempfile.TemporaryDirectory() as td:
            hp = os.path.join(td, "capture.har")
            op = os.path.join(td, "client.py")
            with open(hp, "w", encoding="utf-8") as f:
                json.dump(sample_har(), f)
            r = subprocess.run(
                [
                    sys.executable,
                    str(Path(h2c.__file__)),
                    hp,
                    "-o",
                    op,
                    "--name",
                    "ShopClient",
                ],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("wrote", r.stderr)
            code = Path(op).read_text(encoding="utf-8")
            self.assertIn("class ShopClient:", code)
            r2 = subprocess.run(
                [sys.executable, "-m", "py_compile", op],
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            # stdout mode emits only the python source; no secret
            r3 = subprocess.run(
                [sys.executable, str(Path(h2c.__file__)), hp],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            self.assertTrue(r3.stdout.startswith("# Generated by har2client"))
            self.assertNotIn("SUPER_SECRET_TOKEN_XYZ", r3.stdout)
            # bad input -> exit 2 with message
            bad = os.path.join(td, "bad.har")
            Path(bad).write_text("not json", encoding="utf-8")
            r4 = subprocess.run(
                [sys.executable, str(Path(h2c.__file__)), bad],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(r4.returncode, 2)
            self.assertIn("读不了 HAR", r4.stderr)
            empty = os.path.join(td, "empty.har")
            Path(empty).write_text(
                json.dumps({"log": {"entries": []}}), encoding="utf-8"
            )
            r5 = subprocess.run(
                [sys.executable, str(Path(h2c.__file__)), empty],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=30,
            )
            self.assertEqual(r5.returncode, 2)

    def test_path_static_braces_and_no_params(self):
        src, _ = h2c.build_client(
            {
                "log": {
                    "entries": [
                        entry(
                            "GET",
                            "https://api.x.test/v1/report/{weird}",
                            resp={"ok": True},
                        )
                    ]
                }
            }
        )
        self.assertIn("'/v1/report/{weird}'", src.replace('"', "'"))
        ns = {}
        exec(compile(src, "<g>", "exec"), ns)
        # no crash at import


if __name__ == "__main__":
    unittest.main()
