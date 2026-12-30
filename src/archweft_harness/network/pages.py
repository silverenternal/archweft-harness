"""Session-local reading operations. Only the broker holds the ref-to-document map."""

import secrets
import signal
import time

from ..records import dump


def _text(value, limit):
    return type(value) is str and len(value) <= limit and len(value.encode()) <= limit


class Pages:
    def __init__(self, provider, limits):
        self.provider = provider
        self.limits = limits
        self.documents = {}
        self.links = {}

    def publish(self, rows):
        # The caller has already checked the provider result schema and size.
        hits = [dict(row, ref=secrets.token_urlsafe(16)) for row in rows]
        data = dump({"results": hits})
        if len(data) > self.limits.max_response_bytes:
            return "response_too_large", None
        for hit in hits:
            self.documents[hit["ref"]] = {k: hit[k] for k in ("title", "url", "source")}
        return None, data

    def resolve(self, req):
        """Validate the entire request before spending any provider work."""
        op = req["op"]
        fields = {
            "open": {"ref"},
            "find": {"ref", "text"},
            "click": {"ref", "link_id"},
            "batch_open": {"refs"},
        }
        if type(op) is not str or op not in fields or set(req) - {"op"} != fields[op]:
            raise ValueError
        refs = req["refs"] if op == "batch_open" else [req["ref"]]
        if (
            type(refs) is not list
            or not 1 <= len(refs) <= self.limits.max_batch_size
            or any(type(ref) is not str for ref in refs)
            or len(set(refs)) != len(refs)
        ):
            raise ValueError
        if op == "find" and (
            not _text(req["text"], 4 * self.limits.max_query_length)
            or not 1 <= len(req["text"]) <= self.limits.max_query_length
        ):
            raise ValueError
        if any(ref not in self.documents for ref in refs):
            return "stale_ref", None
        if op == "click":
            number = req["link_id"]
            targets = self.links.get(refs[0], ())
            if type(number) is not int or not 1 <= number <= len(targets):
                return "invalid_link", None
            return None, [(secrets.token_urlsafe(16), targets[number - 1])]
        return None, [(ref, self.documents[ref]) for ref in refs]

    def read(self, req, targets, stats, timed):
        deadline = time.monotonic() + self.limits.timeout_ms / 1000
        limit = self.limits.max_response_bytes
        pages = []
        pending = {}
        size = 0
        try:
            if timed:
                signal.setitimer(signal.ITIMER_REAL, self.limits.timeout_ms / 1000)
            for ref, doc in targets:
                stats["page_calls"] += 1
                row = self.provider.read(doc["url"])
                if time.monotonic() >= deadline:
                    return "timeout", None
                if type(row) is not dict or set(row) != {"text", "links"}:
                    return "invalid_response", None
                links = row["links"]
                if type(row["text"]) is not str or type(links) is not list:
                    return "invalid_response", None
                if not _text(row["text"], limit) or len(links) > 5:
                    return "response_too_large", None
                links = links[: self.limits.max_results]
                if not all(
                    type(link) is dict
                    and set(link) == {"title", "url", "source"}
                    and all(_text(v, limit) for v in link.values())
                    for link in links
                ):
                    return "invalid_response", None
                if req["op"] == "find":
                    needle = req["text"].casefold()
                    matches = []
                    for i, line in enumerate(row["text"].splitlines(), 1):
                        if needle in line.casefold():
                            matches.append({"line": i, "text": line})
                            if len(matches) >= self.limits.max_results:
                                break
                    result = {"matches": matches}
                    break
                page = dict(
                    doc,
                    ref=ref,
                    text=row["text"],
                    links=[
                        {"link_id": i, "title": link["title"]} for i, link in enumerate(links, 1)
                    ],
                )
                size += len(dump(page))
                if size > limit:
                    return "response_too_large", None
                pages.append(page)
                pending[ref] = links
            else:
                result = {"pages": pages} if req["op"] == "batch_open" else {"page": pages[0]}
            data = dump(result)
            if len(data) > limit:
                return "response_too_large", None
            if time.monotonic() >= deadline:
                return "timeout", None
        except TimeoutError:
            return "timeout", None
        except UnicodeError:
            return "invalid_response", None
        except (ValueError, RuntimeError, OSError):
            return "provider_error", None
        finally:
            if timed:
                signal.setitimer(signal.ITIMER_REAL, 0)
        # Commit link capabilities only after the entire response is valid.
        if req["op"] == "click":
            self.documents.update(targets)
        self.links.update(pending)
        return None, data
