"""OpenCode 2.6 protocol bridge; v1 adapter keeps ownership of turn lifecycle.

Schema contract: v2.6.3 GET /openapi.json. No provider-name heuristics.
"""
from .base import AdapterError


def provider_projection(response):
    rows = response.get("data") if isinstance(response, dict) else None
    if not isinstance(rows, list) or len(rows) > 2000:
        raise AdapterError("HARNESS_PROTOCOL_ERROR", "invalid v2 model snapshot")
    providers = {}
    for row in rows:
        if not isinstance(row, dict) or not isinstance(row.get("enabled"), bool):
            raise AdapterError("HARNESS_PROTOCOL_ERROR", "invalid v2 model row")
        if not row["enabled"]:
            continue
        provider, model = row.get("providerID"), row.get("id")
        if not isinstance(provider, str) or not provider or not isinstance(model, str) or not model:
            raise AdapterError("HARNESS_PROTOCOL_ERROR", "invalid v2 model identity")
        variants = row.get("variants")
        if not isinstance(variants, list) or len(variants) > 256:
            raise AdapterError("HARNESS_PROTOCOL_ERROR", "invalid v2 variants")
        ids = [v.get("id") if isinstance(v, dict) else None for v in variants]
        if any(not isinstance(v, str) or not v for v in ids) or len(set(ids)) != len(ids):
            raise AdapterError("HARNESS_PROTOCOL_ERROR", "invalid v2 variant identity")
        models = providers.setdefault(provider, {})
        if model in models:
            raise AdapterError("HARNESS_PROTOCOL_ERROR", "duplicate v2 model")
        models[model] = {**row, "variants": dict.fromkeys(ids, {})}
    return {"connected": list(providers), "all": [
        {"id": p, "models": models} for p, models in providers.items()
    ]}


class V2Transport:
    """Translate only the routes whose contracts are known at 2.6.3."""
    def __init__(self, transport):
        self.inner = transport
        self.sessions = {}

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def request(self, method, path, *, query=None, body=None):
        query = query or {}
        directory = query.get("directory")
        if path == "/global/health":
            info = self.inner.request("GET", "/api/info")
            return {"healthy": True, "version": info["version"]}
        if path == "/provider":
            return provider_projection(self.inner.request("GET", "/api/model", query={
                "location[directory]": directory} if directory else None))
        if path == "/session/status":
            statuses = {}
            for sid in list(self.sessions):
                session = self.request("GET", "/session/" + sid, query=query)
                times = session.get("time", {})
                statuses[sid] = {"type": "busy" if times.get("busy", 0) > times.get("idle", 0) else "idle"}
            return statuses
        if path == "/session" and method == "POST":
            body = dict(body or {})
            if directory:
                body["location"] = {"directory": directory}
            permissions = body.pop("permission", None)
            if permissions:
                body["permissions"] = [{"action": p["permission"], "resource": p["pattern"],
                                        "effect": p["action"]} for p in permissions]
        elif path.endswith("/message") and method == "POST":
            base = path.rsplit("/", 1)[0]
            model = (body or {}).get("model")
            if model:
                model = {"providerID": model["providerID"], "id": model["modelID"]}
                if body.get("variant") is not None:
                    model["variant"] = body["variant"]
                self.inner.request("POST", "/api" + base + "/model", body={"model": model})
            if body.get("agent"):
                self.inner.request("POST", "/api" + base + "/agent", body={"agent": body["agent"]})
            path = base + "/prompt"
            body = {"text": "".join(p["text"] for p in body["parts"])}
        elif path.endswith("/summarize"):
            base = path.rsplit("/", 1)[0]
            selection = {"providerID": body["providerID"], "id": body["modelID"]}
            if body.get("variant") is not None:
                selection["variant"] = body["variant"]
            elif "variant" not in body:
                # A harness-default compaction keeps the session's variant.
                stored = self.sessions.get(base.rsplit("/", 1)[-1], {}).get("model", {})
                if (stored.get("providerID"), stored.get("id")) == (selection["providerID"], selection["id"]) and stored.get("variant") is not None:
                    selection["variant"] = stored["variant"]
            self.inner.request("POST", "/api" + base + "/model", body={"model": selection})
            path = base + "/compact"
            body = {}
        elif path.endswith("/abort"):
            path = path.rsplit("/", 1)[0] + "/interrupt"
            return self.inner.request(method, "/api" + path).get("interrupted") is True
        # Only these two routes return Session.Info. Inbox responses have a
        # message id and a separate sessionID; they must never enter this cache.
        parts = path.strip("/").split("/")
        create = method == "POST" and path == "/session"
        read = method == "GET" and len(parts) == 2 and parts[0] == "session"
        result = self.inner.request(method, "/api" + path, body=body)
        data = result.get("data") if isinstance(result, dict) and "data" in result else result
        if create or read:
            expected = parts[1] if read else (body or {}).get("id")
            sid = data.get("id") if isinstance(data, dict) else None
            if not isinstance(sid, str) or not sid or (expected is not None and sid != expected):
                raise AdapterError("HARNESS_SESSION_LOST", "v2 response does not own the requested session")
            if directory and data.get("location", {}).get("directory") != directory:
                raise AdapterError("HARNESS_SESSION_LOST", "v2 session belongs to another location")
            self.sessions[data["id"]] = data
        elif path.endswith(("/prompt", "/compact")):
            if not isinstance(data, dict) or data.get("sessionID") != parts[1]:
                raise AdapterError("HARNESS_SESSION_LOST", "v2 inbox item belongs to another session")
        return data

    def stream(self, path, *, query=None):
        return self.inner.stream("/api/event")
