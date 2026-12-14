"""In-memory stand-in for the Zenodo API, modelled on the behaviour of sandbox.zenodo.org.

Used as an ``opener`` so no test touches the network. Notable behaviours copied from the real
service: publishing through the deposit API is immediate, a community inclusion request is
created in ``submitted`` status, and accepting it adds the community to the record.
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import urllib.error
from typing import Any
from urllib.parse import parse_qs, unquote, urlparse

HOST = "https://zenodo.test"
API = HOST + "/api"


class Response(io.BytesIO):
    def __init__(self, status: int, body: Any):
        raw = b"" if body is None else json.dumps(body).encode()
        super().__init__(raw)
        self.status = status
        self.headers: dict[str, str] = {}


class FakeZenodo:
    def __init__(
        self, communities: tuple[str, ...] = ("sip-sandbox",), token: str = "secret-token"
    ):
        self.token = token
        self.communities = set(communities)
        self.deps: dict[int, dict[str, Any]] = {}
        self.buckets: dict[str, int] = {}
        self.requests_db: dict[str, dict[str, Any]] = {}
        self.next_id = 1000
        self.calls: list[tuple[str, str]] = []
        self.auth_seen: list[str | None] = []
        self.fail: list[tuple[str, str, int]] = []  # (method, path regex, status) consumed once
        self.corrupt_upload = False
        self.timeouts: list[tuple[str, float | None]] = []

    # --- helpers -------------------------------------------------------------------------
    def _err(self, url: str, code: int, message: str = "error") -> urllib.error.HTTPError:
        body = io.BytesIO(json.dumps({"status": code, "message": message}).encode())
        return urllib.error.HTTPError(url, code, message, {}, body)  # type: ignore[arg-type]

    def _dep_json(self, d: dict[str, Any]) -> dict[str, Any]:
        out = {k: d[k] for k in ("id", "title", "state", "submitted", "metadata")}
        out["links"] = {
            "bucket": f"{API}/files/bucket-{d['id']}",
            "latest_draft": f"{API}/deposit/depositions/{d['id']}",
        }
        if d["submitted"]:
            out["doi"] = d["doi"]
            out["record_id"] = d["id"]
        return out

    def _new_dep(self) -> dict[str, Any]:
        self.next_id += 1
        i = self.next_id
        d = {
            "id": i, "title": "", "state": "unsubmitted", "submitted": False,
            "metadata": {"prereserve_doi": {"doi": f"10.5072/zenodo.{i}", "recid": i}},
            "files": {}, "doi": f"10.5072/zenodo.{i}", "communities": [],
        }  # fmt: skip
        self.deps[i] = d
        self.buckets[f"bucket-{i}"] = i
        return d

    # --- the opener ----------------------------------------------------------------------
    def __call__(self, request: Any, timeout: float | None = None) -> Response:
        method = request.get_method()
        parsed = urlparse(request.full_url)
        path = parsed.path[len("/api") :] if parsed.path.startswith("/api") else parsed.path
        query = parse_qs(parsed.query)
        self.calls.append((method, path))
        self.timeouts.append((method, timeout))
        self.auth_seen.append(request.get_header("Authorization"))
        if request.get_header("Authorization") != f"Bearer {self.token}":
            raise self._err(request.full_url, 401, "bad token")
        for i, (m, rx, status) in enumerate(self.fail):
            if m == method and re.search(rx, path):
                del self.fail[i]
                raise self._err(request.full_url, status, "injected failure")
        data = request.data
        body = None
        if isinstance(data, bytes) and data:
            body = json.loads(data)
        return self._route(method, path, query, body, data, request.full_url)

    def _route(
        self, method: str, path: str, query: dict, body: Any, data: Any, url: str
    ) -> Response:
        if path == "/deposit/depositions" and method == "POST":
            return Response(201, self._dep_json(self._new_dep()))
        if path == "/deposit/depositions" and method == "GET":
            page = int(query.get("page", ["1"])[0])
            size = int(query.get("size", ["100"])[0])
            items = [self._dep_json(d) for d in self.deps.values()]
            return Response(200, items[(page - 1) * size : page * size])
        m = re.fullmatch(r"/deposit/depositions/(\d+)", path)
        if m:
            d = self.deps.get(int(m.group(1)))
            if d is None:
                raise self._err(url, 404, "not found")
            if method == "GET":
                return Response(200, self._dep_json(d))
            if method == "PUT":
                meta = body["metadata"]
                for c in meta.get("communities", []):
                    if c["identifier"] not in self.communities:
                        raise self._err(url, 400, f"unknown community {c['identifier']}")
                if d["submitted"]:
                    raise self._err(url, 403, "published")
                d["title"] = meta.get("title", "")
                d["metadata"] = {**meta, "prereserve_doi": d["metadata"]["prereserve_doi"]}
                return Response(200, self._dep_json(d))
            if method == "DELETE":
                del self.deps[d["id"]]
                return Response(204, None)
        m = re.fullmatch(r"/deposit/depositions/(\d+)/files", path)
        if m and method == "GET":
            d = self.deps[int(m.group(1))]
            return Response(200, [
                {"id": f["id"], "filename": n, "filesize": f["size"], "checksum": f["md5"]}
                for n, f in d["files"].items()
            ])  # fmt: skip
        m = re.fullmatch(r"/deposit/depositions/(\d+)/files/([\w-]+)", path)
        if m and method == "DELETE":
            d = self.deps[int(m.group(1))]
            for n, f in list(d["files"].items()):
                if f["id"] == m.group(2):
                    del d["files"][n]
            return Response(204, None)
        m = re.fullmatch(r"/files/(bucket-\d+)/(.+)", path)
        if m and method == "PUT":
            d = self.deps[self.buckets[m.group(1)]]
            payload = data.read() if hasattr(data, "read") else (data or b"")
            name = unquote(m.group(2))
            md5 = hashlib.md5(payload).hexdigest()
            d["files"][name] = {
                "id": f"f-{d['id']}-{len(d['files'])}-{md5[:6]}",
                "size": len(payload),
                "md5": md5,
            }
            reported = "0" * 32 if self.corrupt_upload else md5
            return Response(201, {"key": name, "size": len(payload), "checksum": f"md5:{reported}"})
        m = re.fullmatch(r"/deposit/depositions/(\d+)/actions/publish", path)
        if m and method == "POST":
            d = self.deps[int(m.group(1))]
            if d["submitted"]:
                raise self._err(url, 400, "already published")
            d["state"], d["submitted"] = "done", True
            for c in d["metadata"].get("communities", []):
                rid = f"req-{d['id']}"
                self.requests_db[rid] = {
                    "id": rid, "type": "community-inclusion", "status": "submitted",
                    "topic": {"record": str(d["id"])}, "receiver": {"community": c["identifier"]},
                }  # fmt: skip
            return Response(202, self._dep_json(d))
        m = re.fullmatch(r"/deposit/depositions/(\d+)/actions/newversion", path)
        if m and method == "POST":
            old = self.deps[int(m.group(1))]
            new = self._new_dep()
            new["metadata"] = {
                **old["metadata"],
                "prereserve_doi": new["metadata"]["prereserve_doi"],
            }
            new["files"] = dict(old["files"])
            new["title"] = old["title"]
            return Response(
                201, {"links": {"latest_draft": f"{API}/deposit/depositions/{new['id']}"}}
            )
        m = re.fullmatch(r"/records/(\d+)", path)
        if m and method == "GET":
            d = self.deps.get(int(m.group(1)))
            if d is None or not d["submitted"]:
                raise self._err(url, 404, "not found")
            accepted = [
                r for r in self.requests_db.values()
                if r["topic"]["record"] == str(d["id"]) and r["status"] == "accepted"
            ]  # fmt: skip
            comms = [{"id": r["receiver"]["community"]} for r in accepted]
            return Response(200, {
                "id": str(d["id"]), "doi": d["doi"], "conceptdoi": f"10.5072/zenodo.{d['id'] - 1}",
                "conceptrecid": str(d["id"] - 1),
                "links": {"self_html": f"{HOST}/records/{d['id']}"},
                "metadata": {**d["metadata"], "license": {"id": d["metadata"].get("license")},
                             "communities": comms, "publication_date": "2026-12-14"},
                "files": [{"key": n, "size": f["size"], "checksum": f"md5:{f['md5']}",
                           "links": {"self": f"{API}/records/{d['id']}/files/{n}/content"}}
                          for n, f in d["files"].items()],
            })  # fmt: skip
        if path == "/requests" and method == "GET":
            return Response(
                200,
                {"hits": {"hits": list(self.requests_db.values()), "total": len(self.requests_db)}},
            )
        m = re.fullmatch(r"/requests/([\w-]+)", path)
        if m and method == "GET":
            return Response(200, self.requests_db[m.group(1)])
        m = re.fullmatch(r"/requests/([\w-]+)/actions/accept", path)
        if m and method == "POST":
            self.requests_db[m.group(1)]["status"] = "accepted"
            return Response(200, self.requests_db[m.group(1)])
        raise self._err(url, 404, f"fake has no route for {method} {path}")
