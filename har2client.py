#!/usr/bin/env python
"""har2client: turn a browser HAR capture into a typed Python API client.

Reads a HAR 1.2 JSON file, keeps successful JSON API responses, groups repeated
requests into endpoint templates, infers request/response shapes, and emits a
single-file Python client using only the standard library.

Deterministic, offline, no LLM/API key. Static TypedDict annotations only;
values remain plain dict/list at runtime. Captured cookies/Authorization
headers are never embedded in the generated file.
"""

from __future__ import annotations

import argparse
import base64
import copy
import json
import keyword
import re
import sys
from urllib.parse import parse_qsl, urlsplit

__version__ = "0.1.0"
METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD")
BODY_METHODS = ("POST", "PUT", "PATCH")
UUID_RX = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
HEX_RX = re.compile(r"^[0-9a-fA-F]{16,}$")
NUM_RX = re.compile(r"^\d+$")
QUERY_BOOL = {"true": True, "false": False}
QUERY_INT = re.compile(r"^-?(0|[1-9]\d*)$")
QUERY_FLOAT = re.compile(r"^-?(0|[1-9]\d*)\.\d+$")


def _is_var_segment(seg: str) -> bool:
    return bool(NUM_RX.match(seg) or UUID_RX.match(seg) or HEX_RX.match(seg))


def _singular(word: str) -> str:
    w = word.lower()
    if w.endswith("ies") and len(w) > 3:
        w = w[:-3] + "y"
    elif w.endswith(("sses", "shes", "ches", "xes", "zes")):
        w = w[:-2]
    elif w.endswith("s") and not w.endswith("ss") and len(w) > 1:
        w = w[:-1]
    return w


def _ident(name: str, fallback: str = "value") -> str:
    s = re.sub(r"\W", "_", str(name))
    s = re.sub(r"_+", "_", s).strip("_") or fallback
    if s[0].isdigit():
        s = "_" + s
    if keyword.iskeyword(s):
        s += "_"
    return s


def _pascal(name: str) -> str:
    parts = [p for p in re.split(r"[^A-Za-z0-9]+", str(name)) if p]
    out = "".join(p[:1].upper() + p[1:] for p in parts) or "Model"
    if out[0].isdigit():
        out = "Model" + out
    return out


def template_path(path: str) -> tuple[str, list[tuple[str, str]]]:
    """'/api/users/123/posts/456' -> ('/api/users/{user_id}/posts/{post_id}', [(name, sample)])"""
    segs = path.split("/")
    params: list[tuple[str, str]] = []
    used: set[str] = set()
    for i, seg in enumerate(segs):
        if i == 0 or not _is_var_segment(seg):
            continue
        prev = next(
            (
                s
                for s in reversed(segs[:i])
                if s and not _is_var_segment(s) and not re.match(r"^v\d+$", s, re.I)
            ),
            "",
        )
        base = _singular(prev) if prev else "item"
        name = _ident(base + "_id", "item_id")
        n = 2
        while name in used:
            name = f"{_ident(base + '_id', 'item_id')}_{n}"
            n += 1
        used.add(name)
        params.append((name, seg))
        segs[i] = "{" + name + "}"
    return "/".join(segs), params


def _infer(value):
    if value is None:
        return {"type": "null"}
    if isinstance(value, bool):
        return {"type": "bool"}
    if isinstance(value, int):
        return {"type": "int"}
    if isinstance(value, float):
        return {"type": "float"}
    if isinstance(value, str):
        return {"type": "str"}
    if isinstance(value, list):
        item = None
        for v in value:
            item = merge_schema(item, _infer(v))
        return {"type": "list", "item": item or {"type": "any"}}
    if isinstance(value, dict):
        fields = {}
        for k, v in value.items():
            node = _infer(v)
            fields[str(k)] = {"node": node, "optional": v is None}
        return {"type": "object", "fields": fields}
    return {"type": "any"}


def _nullable(node):
    out = copy.deepcopy(node)
    if out["type"] != "null":
        out["nullable"] = True
    return out


def merge_schema(a, b):
    """Merge two inferred schemas. Null/absent fields become optional; int+float -> float."""
    if a is None:
        return copy.deepcopy(b)
    if b is None:
        return copy.deepcopy(a)
    ta, tb = a["type"], b["type"]
    if ta == "null":
        return {"type": "null"} if tb == "null" else _nullable(b)
    if tb == "null":
        return _nullable(a)
    nullable = bool(a.get("nullable") or b.get("nullable"))
    if ta != tb:
        if {ta, tb} == {"int", "float"}:
            return {"type": "float", **({"nullable": True} if nullable else {})}
        return {"type": "any", **({"nullable": True} if nullable else {})}
    out = {"type": ta}
    if nullable:
        out["nullable"] = True
    if ta == "list":
        out["item"] = merge_schema(
            a.get("item") or {"type": "any"}, b.get("item") or {"type": "any"}
        )
    elif ta == "object":
        fa, fb = a.get("fields", {}), b.get("fields", {})
        fields = {}
        for k in sorted(set(fa) | set(fb)):
            if k in fa and k in fb:
                node = merge_schema(fa[k]["node"], fb[k]["node"])
                opt = bool(
                    fa[k].get("optional")
                    or fb[k].get("optional")
                    or node.get("type") == "null"
                )
                fields[k] = {"node": node, "optional": opt}
            else:
                src = fa.get(k) or fb.get(k)
                fields[k] = {"node": copy.deepcopy(src["node"]), "optional": True}
        out["fields"] = fields
    return out


def _query_schema(value: str):
    low = value.lower()
    if low in QUERY_BOOL:
        return {"type": "bool"}
    if QUERY_INT.match(value):
        return {"type": "int"}
    if QUERY_FLOAT.match(value):
        return {"type": "float"}
    return {"type": "str"}


class _Models:
    def __init__(self):
        self.used: set[str] = {
            "Client",
            "ApiError",
            "Any",
            "Optional",
            "TypedDict",
            "cast",
        }
        self.texts: list[str] = []

    def _unique(self, hint: str) -> str:
        base = _pascal(hint)
        name = base
        n = 2
        while name in self.used:
            name = f"{base}{n}"
            n += 1
        self.used.add(name)
        return name

    def annotation(self, node, hint: str) -> str:
        t = node.get("type", "any")
        if t in ("any", "null"):
            base = "Any"
        elif t == "bool":
            base = "bool"
        elif t == "int":
            base = "int"
        elif t == "float":
            base = "float"
        elif t == "str":
            base = "str"
        elif t == "list":
            base = f"list[{self.annotation(node.get('item') or {'type': 'any'}, hint + 'Item')}]"
        elif t == "object":
            base = self.emit_object(node, hint)
        else:
            base = "Any"
        if node.get("nullable") and base != "Any":
            base = f"Optional[{base}]"
        return base

    def emit_object(self, node, hint: str) -> str:
        name = self._unique(hint)
        body = []
        for k in sorted(node.get("fields", {})):
            f = node["fields"][k]
            fname = _ident(k, "field")
            ann = self.annotation(f["node"], name + _pascal(k))
            body.append(f"    {fname}: {ann}")
        if not body:
            body = ["    pass"]
        self.texts.append(
            f"class {name}(TypedDict, total=False):\n" + "\n".join(body) + "\n"
        )
        return name


def _decode_har(har: dict):
    """Yield normalized records for 2xx JSON responses from valid http(s) requests."""
    if not isinstance(har, dict) or not isinstance(har.get("log"), dict):
        raise ValueError("不是 HAR 1.2 JSON（缺少 log.entries）")
    entries = har["log"].get("entries") or []
    out = []
    for i, e in enumerate(entries):
        if not isinstance(e, dict):
            continue
        req = e.get("request") or {}
        resp = e.get("response") or {}
        method = str(req.get("method") or "GET").upper()
        url = str(req.get("url") or "")
        sp = urlsplit(url)
        if method not in METHODS or sp.scheme not in ("http", "https") or not sp.netloc:
            continue
        try:
            status = int(resp.get("status") or 0)
        except (TypeError, ValueError):
            status = 0
        if not (200 <= status < 300):
            continue
        content = resp.get("content") or {}
        text = content.get("text")
        if text is None:
            continue
        if content.get("encoding") == "base64":
            try:
                text = base64.b64decode(text).decode("utf-8")
            except Exception:
                continue
        try:
            resp_json = json.loads(text)
        except Exception:
            continue
        mime = str(content.get("mimeType") or "").lower()
        if resp_json is None or (
            "json" not in mime and not isinstance(resp_json, (dict, list))
        ):
            continue
        req_body = None
        post = req.get("postData") or {}
        ptext = post.get("text")
        if ptext:
            pmime = str(post.get("mimeType") or "").lower()
            try:
                if "json" in pmime or ptext.lstrip().startswith(("{", "[")):
                    req_body = json.loads(ptext)
            except Exception:
                req_body = None
        query = parse_qsl(sp.query, keep_blank_values=True)
        out.append(
            {
                "index": i,
                "origin": f"{sp.scheme}://{sp.netloc}",
                "method": method,
                "path": sp.path or "/",
                "query": query,
                "body": req_body,
                "response": resp_json,
                "has_auth": bool(
                    req.get("headers")
                    and any(
                        str(h.get("name", "")).lower()
                        in ("authorization", "cookie", "proxy-authorization")
                        for h in req.get("headers") or []
                        if isinstance(h, dict)
                    )
                ),
            }
        )
    return out


def build_client(
    har: dict, client_name: str = "Client", base_url: str | None = None
) -> tuple[str, dict]:
    """Return (python_source, stats)."""
    records = _decode_har(har)
    if not records:
        raise ValueError(
            "HAR 中没有 2xx JSON 响应（需带 response.content.text 的捕获）"
        )
    origins: dict[str, int] = {}
    for r in records:
        origins[r["origin"]] = origins.get(r["origin"], 0) + 1
    primary = max(sorted(origins), key=lambda o: origins[o])
    kept = [r for r in records if r["origin"] == primary]
    endpoints: dict[tuple[str, str, str], dict] = {}
    auth_seen = sum(1 for r in kept if r["has_auth"])
    for r in kept:
        tmpl, params = template_path(r["path"])
        key = (r["method"], tmpl, "")
        ep = endpoints.get(key)
        if ep is None:
            ep = {
                "method": r["method"],
                "path": tmpl,
                "params": params,
                "count": 0,
                "queries": {},
                "query_present": {},
                "body": None,
                "body_present": 0,
                "resp": None,
            }
            endpoints[key] = ep
        ep["count"] += 1
        ep["resp"] = merge_schema(ep["resp"], _infer(r["response"]))
        qkeys = set()
        for k, v in r["query"]:
            qkeys.add(k)
            sch = _query_schema(v)
            if k not in ep["queries"]:
                ep["queries"][k] = {"node": sch, "optional": False, "present": 0}
            else:
                ep["queries"][k]["node"] = merge_schema(ep["queries"][k]["node"], sch)
            ep["queries"][k]["present"] += 1
        for k in list(ep["queries"]):
            if k not in qkeys:
                ep["queries"][k]["optional"] = True
        if r["body"] is not None:
            ep["body"] = merge_schema(ep["body"], _infer(r["body"]))
            ep["body_present"] += 1

    models = _Models()
    methods: list[str] = []
    used_methods: set[str] = set()
    for key in sorted(endpoints, key=lambda k: (endpoints[k]["path"], k[0])):
        ep = endpoints[key]
        pieces = (
            [ep["method"].lower()]
            + [
                re.sub(r"[^a-z0-9]+", "_", s.lower()).strip("_")
                for s in ep["path"].split("/")
                if s and not s.startswith("{") and s != "api"
            ]
            + [name for name, _ in ep["params"]]
        )
        mname = _ident("_".join(p for p in pieces if p), ep["method"].lower())
        n = 2
        base_m = mname
        while mname in used_methods:
            mname = f"{base_m}_{n}"
            n += 1
        used_methods.add(mname)
        hint = _pascal(mname)
        resp_ann = models.annotation(ep["resp"], hint + "Response")
        ret = "Any" if resp_ann == "Any" else resp_ann
        has_body = ep["body"] is not None or ep["method"] in BODY_METHODS
        body_ann = None
        if has_body:
            if ep["body"] is not None:
                body_ann = models.annotation(ep["body"], hint + "Body")
                if body_ann == "Any":
                    body_ann = "Any"
            else:
                body_ann = "Any"

        path_params = [(name, sample) for name, sample in ep["params"]]
        sig = ["self"] + [f"{name}: str" for name, _ in path_params]
        if has_body:
            sig.append(
                "body: Optional[Any] = None"
                if body_ann == "Any"
                else f"body: Optional[{body_ann}] = None"
            )
        kw = []
        q_pairs = []
        q_local = {}
        for orig in sorted(ep["queries"]):
            info = ep["queries"][orig]
            local = _ident(orig, "param")
            n2 = 2
            base_l = local
            while local in q_local.values():
                local = f"{base_l}_{n2}"
                n2 += 1
            q_local[orig] = local
            ann = models.annotation(info["node"], hint + _pascal(orig))
            if ann != "Any" and not ann.startswith("Optional["):
                ann = f"Optional[{ann}]"
            kw.append(f"{local}: {ann} = None")
            q_pairs.append(f"{orig!r}: {local}")
        kw.append("headers: Optional[dict[str, str]] = None")
        sig.extend(["*"] + kw)
        if path_params:
            parts = []
            for seg in ep["path"].split("/"):
                if (
                    seg.startswith("{")
                    and seg.endswith("}")
                    and seg[1:-1] in {n for n, _ in path_params}
                ):
                    parts.append("{quote(" + seg[1:-1] + ", safe='')}")
                else:
                    parts.append(
                        seg.replace("\\", "\\\\")
                        .replace('"', '\\"')
                        .replace("{", "{{")
                        .replace("}", "}}")
                    )
            path_expr = 'f"' + "/".join(parts) + '"'
        else:
            path_expr = repr(ep["path"])
        qexpr = "{" + ", ".join(q_pairs) + "}" if q_pairs else "None"
        call = f"self._request({ep['method']!r}, {path_expr}, {qexpr}"
        if has_body:
            call += ", body=body"
        call += ", headers=headers)"
        body_line = (
            f"        return cast({ret}, data)"
            if ret != "Any"
            else "        return data"
        )
        lines = [
            f"    def {mname}({', '.join(sig)}) -> {ret}:",
            f"        data = {call}",
            body_line,
            "",
        ]
        methods.append("\n".join(lines))

    cls = _ident(client_name, "Client")
    if not cls[:1].isupper():
        cls = cls[:1].upper() + cls[1:]
    if cls in models.used - {"Client"} or cls in (
        "Any",
        "Optional",
        "TypedDict",
        "cast",
    ):
        cls = cls + "Client"
    default_base = base_url or primary
    header = (
        f"# Generated by har2client {__version__} from {len(kept)} JSON API request(s) "
        f"({len(records)} JSON 2xx in HAR, {len(endpoints)} endpoint(s), primary origin {primary}).\n"
        "# Static TypedDict annotations only: runtime values are plain dict/list.\n"
        "# Captured cookies/Authorization headers are not embedded; pass secrets via headers=... at runtime.\n"
    )
    imports = (
        "from __future__ import annotations\n\n"
        "import json\n"
        "from typing import Any, Optional, TypedDict, cast\n"
        "from urllib.error import HTTPError\n"
        "from urllib.parse import quote, urlencode\n"
        "from urllib.request import Request, urlopen\n\n\n"
        "class ApiError(RuntimeError):\n"
        "    def __init__(self, status: int, body: str, url: str):\n"
        '        super().__init__(f"HTTP {status} for {url}: {body[:200]}")\n'
        "        self.status = status\n"
        "        self.body = body\n"
        "        self.url = url\n\n\n"
    )
    client_head = (
        f"class {cls}:\n"
        '    """Typed Python client generated from a HAR capture. Review endpoints before use."""\n\n'
        f"    def __init__(self, base_url: str = {default_base!r}, headers: Optional[dict[str, str]] = None, timeout: float = 30.0):\n"
        '        self.base_url = base_url.rstrip("/")\n'
        "        self.headers = dict(headers or {})\n"
        "        self.timeout = timeout\n\n"
        "    def _url(self, path: str, query: Optional[dict[str, Any]] = None) -> str:\n"
        "        url = self.base_url + path\n"
        "        if query:\n"
        "            pairs = []\n"
        "            for key, value in query.items():\n"
        "                if value is None:\n"
        "                    continue\n"
        "                if isinstance(value, bool):\n"
        '                    value = "true" if value else "false"\n'
        "                pairs.append((key, str(value)))\n"
        "            if pairs:\n"
        '                url += "?" + urlencode(pairs)\n'
        "        return url\n\n"
        "    def _request(self, method: str, path: str, query: Optional[dict[str, Any]] = None,\n"
        "                 body: Any = None, headers: Optional[dict[str, str]] = None) -> Any:\n"
        "        url = self._url(path, query)\n"
        '        hdrs = {"Accept": "application/json", **self.headers, **(headers or {})}\n'
        "        data = None\n"
        "        if body is not None:\n"
        '            data = json.dumps(body).encode("utf-8")\n'
        '            hdrs.setdefault("Content-Type", "application/json")\n'
        "        request = Request(url, data=data, headers=hdrs, method=method)\n"
        "        try:\n"
        "            with urlopen(request, timeout=self.timeout) as response:\n"
        "                raw = response.read()\n"
        "        except HTTPError as exc:\n"
        '            detail = exc.read().decode("utf-8", "replace")\n'
        "            raise ApiError(exc.code, detail, url) from None\n"
        "        if not raw:\n"
        "            return None\n"
        '        return json.loads(raw.decode("utf-8"))\n\n'
    )
    source = (
        header
        + "\n"
        + imports
        + "\n\n".join(models.texts + [client_head + "\n".join(methods).rstrip() + "\n"])
    )
    stats = {
        "har_json_2xx": len(records),
        "primary_origin": primary,
        "origins": origins,
        "kept_requests": len(kept),
        "endpoints": len(endpoints),
        "models": len(models.texts),
        "auth_headers_not_embedded": auth_seen,
        "client_class": cls,
        "methods": sorted(used_methods),
    }
    return source, stats


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8")
        except Exception:
            pass
    p = argparse.ArgumentParser(
        prog="har2client",
        description="把浏览器 HAR 里的 JSON API 调用转成单文件 typed Python 客户端（离线、标准库）。",
    )
    p.add_argument(
        "har",
        help="HAR 1.2 文件路径（DevTools Network -> Save all as HAR with content）",
    )
    p.add_argument("-o", "--out", help="输出客户端 .py 路径；不给则写到 stdout")
    p.add_argument("--name", default="Client", help="生成的客户端类名（默认 Client）")
    p.add_argument("--base-url", help="覆盖生成的默认 base_url（默认取最主要请求来源）")
    p.add_argument("--version", action="version", version=f"har2client {__version__}")
    args = p.parse_args(argv)
    try:
        with open(args.har, encoding="utf-8-sig") as f:
            har = json.load(f)
    except (OSError, ValueError) as e:
        print(f"har2client: 读不了 HAR: {e}", file=sys.stderr)
        return 2
    try:
        source, stats = build_client(har, args.name, args.base_url)
        compile(source, args.out or "<har2client>", "exec")
    except ValueError as e:
        print(f"har2client: {e}", file=sys.stderr)
        return 2
    if args.out:
        with open(args.out, "w", encoding="utf-8", newline="\n") as f:
            f.write(source)
        print(
            f"har2client: wrote {args.out} ({stats['endpoints']} endpoints, {stats['models']} models, {stats['kept_requests']} requests; omitted auth headers on {stats['auth_headers_not_embedded']} requests)",
            file=sys.stderr,
        )
    else:
        sys.stdout.write(source)
    return 0


if __name__ == "__main__":
    sys.exit(main())
