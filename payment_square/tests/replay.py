# SPDX-License-Identifier: AGPL-3.0-or-later
"""A fake Square for the tests: it replays recorded exchanges (``fixtures/<name>.json``), each a request
this app makes and Square's response to it, and fails the test on any request no exchange expects.
``tools/validate_fixtures.py`` validates every recorded request and response against Square's published
OpenAPI document, so what the engine is tested against is what Square documents.

In a recorded request, the string ``"<any>"`` matches any value (idempotency keys, times derived from
"now")."""

import json
from pathlib import Path
from typing import Self, cast

from payment_square import square_client

ANY = "<any>"
FIXTURES = Path(__file__).parent / "fixtures"


def load(name: str) -> square_client.Json:
	return cast("square_client.Json", json.loads((FIXTURES / f"{name}.json").read_text()))


def matches(expected: object, actual: object) -> bool:
	if expected == ANY:
		return True
	wanted_map = cast("dict[str, object]", expected)
	got_map = cast("dict[str, object]", actual)
	wanted_list = cast("list[object]", expected)
	got_list = cast("list[object]", actual)
	if isinstance(expected, dict):
		return (
			isinstance(actual, dict)
			and wanted_map.keys() == got_map.keys()
			and all(matches(v, got_map[k]) for k, v in wanted_map.items())
		)
	if isinstance(expected, list):
		return (
			isinstance(actual, list)
			and len(wanted_list) == len(got_list)
			and all(matches(e, a) for e, a in zip(wanted_list, got_list, strict=True))
		)
	return expected == actual


class Response:
	def __init__(self, status: int, body: object) -> None:
		self.status_code: int = status
		self._body = body
		self.content: bytes = json.dumps(body).encode() if body is not None else b""

	def json(self) -> object:
		return self._body


class Replay:
	"""A transport (``requests.request``'s signature) serving recorded exchanges, each at most once."""

	def __init__(self, *exchanges: square_client.Json) -> None:
		self.pending: list[square_client.Json] = [dict(e) for e in exchanges]

	@classmethod
	def of(cls, *fixture_names: str) -> Self:
		return cls(
			*(e for name in fixture_names for e in cast("list[square_client.Json]", load(name)["exchanges"]))
		)

	def __call__(
		self,
		method: str,
		url: str,
		*,
		json: square_client.Json | None = None,
		headers: dict[str, str] | None = None,
		timeout: float | None = None,
	) -> Response:
		"""``requests.request``'s signature, as square_client calls it (JSON bodies, no query string)."""
		assert timeout, "every Square call is bounded by a timeout"
		path = "/" + url.split("/", 3)[3]
		call = {"method": method, "path": path, "request": json}
		for index, exchange in enumerate(self.pending):
			if (
				exchange["method"] == method
				and exchange["path"] == path
				and matches(exchange.get("request"), json)
			):
				del self.pending[index]
				return Response(cast("int", exchange.get("status", 200)), exchange["response"])
		raise AssertionError(f"Unexpected Square call: {call}")

	def assert_done(self) -> None:
		assert not self.pending, f"Square calls expected but never made: {self.pending}"


def unreachable(
	method: str,
	url: str,
	*,
	json: square_client.Json | None = None,
	headers: dict[str, str] | None = None,
	timeout: float | None = None,
) -> Response:
	"""A transport for a network that never reaches Square."""
	raise ConnectionError("network unreachable")
