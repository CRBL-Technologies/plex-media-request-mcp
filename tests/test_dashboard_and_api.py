from __future__ import annotations

import asyncio
import json
import re
import socket
import time
import xml.etree.ElementTree as ET
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any, ClassVar

import httpx
import pytest
import uvicorn
from conftest import FakeUpstream
from mcp.server.fastmcp import FastMCP
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response
from starlette.routing import Route
from starlette.testclient import TestClient
from starlette.types import ASGIApp

from media_gateway import plex_watch
from media_gateway.app import create_app
from media_gateway.config import Config
from media_gateway.constants import SHARED_TOOLS
from media_gateway.dashboard import _request_status
from media_gateway.notifications import PENDING_EVENT_SECONDS, _group_pending_events
from media_gateway.types import Actor, Role
from media_gateway.upstream import Upstream, UpstreamError


def _idle_queue() -> FakeUpstream:
    """An upstream whose Sonarr queue is empty: nothing is still downloading."""

    fake = FakeUpstream()
    fake.responses["sonarr_get_queue"] = {"data": {"records": []}}
    return fake


def test_episode_grouping_propagates_a_known_sibling_identity() -> None:
    events = [
        {
            "event_key": "episode:1",
            "media_type": "series",
            "external_id": 411959,
            "parent_rating_key": "show:10",
            "show_title": "3 Body Problem",
            "season_number": 1,
        },
        {
            "event_key": "episode:2",
            "media_type": "series",
            "external_id": None,
            "parent_rating_key": "show:10",
            "show_title": "3 Body Problem",
            "season_number": 1,
        },
    ]

    grouped = _group_pending_events(events)

    assert len(grouped) == 1
    batch = next(iter(grouped.values()))
    assert [event["external_id"] for event in batch] == [411959, 411959]


def _episodes(
    season: int, aired: int, files: int, *, total: int | None = None
) -> list[dict[str, Any]]:
    count = total if total is not None else aired
    return [
        {
            "id": season * 1000 + number,
            "seasonNumber": season,
            "episodeNumber": number,
            "airDateUtc": ("2020-01-01T00:00:00Z" if number <= aired else "2099-01-01T00:00:00Z"),
            "hasFile": number <= files,
            "monitored": False,
        }
        for number in range(1, count + 1)
    ]


def _season_library(
    fake: FakeUpstream,
    *,
    total: int = 10,
    files: int = 10,
    airing: bool = False,
    tvdb: int = 411959,
) -> None:
    fake.responses["sonarr_search_series"] = {"data": [{"id": 4, "tvdbId": tvdb}]}
    fake.responses["sonarr_get_series_by_id"] = {
        "id": 4,
        "status": "continuing" if airing else "ended",
        "seasons": [{"seasonNumber": 1}],
    }
    fake.responses["sonarr_get_episodes"] = {
        "data": [
            {
                "seasonNumber": 1,
                "episodeNumber": n,
                "hasFile": n <= files,
                "airDateUtc": "2099-01-01T00:00:00Z"
                if airing and n > files
                else "2020-01-01T00:00:00Z",
            }
            for n in range(1, total + 1)
        ]
    }
    fake.responses["plex_get_metadata"] = {
        "MediaContainer": {
            "Metadata": [
                {"type": "episode", "parentRatingKey": "10538", "Guid": [{"id": "tvdb://411959"}]}
            ]
        }
    }
    fake.responses["plex_episodes"] = [
        {
            "type": "episode",
            "ratingKey": str(10538 + n),
            "parentIndex": 1,
            "index": n,
            "grandparentRatingKey": "10537",
            "grandparentTitle": "3 Body Problem",
            "title": f"Episode {n}",
            "Media": [{"Part": [{"id": n}]}],
        }
        for n in range(1, files + 1)
    ]


def _actor(user_id: int, **extra: Any) -> dict[str, Any]:
    return {"user_id": user_id, "chat_id": user_id, **extra}


def _headers() -> dict[str, str]:
    return {"Authorization": "Bearer gateway-secret-with-at-least-32-bytes"}


def call_tool(
    client: TestClient,
    name: str,
    arguments: dict[str, Any],
    *,
    user_id: int = 1001,
    **actor: Any,
) -> Any:
    """Invoke one gateway tool as a trusted actor.

    ``actor`` carries the same extra identity fields ``_actor`` accepts, which
    one test needs to assert the username travels with the request.
    """

    return client.post(
        "/api/tools/call",
        headers=_headers(),
        json={"actor": _actor(user_id, **actor), "name": name, "arguments": arguments},
    )


def _dashboard(app: Starlette, role: str | None = "admin") -> TestClient:
    """The dashboard listener, reached under the one host name the configuration allows.

    The role arrives the way the Tailscale connector sends it; ``None`` sends no header.
    """

    headers = {}
    if role:
        headers["Tailscale-App-Capabilities"] = json.dumps(
            {"crbl.io/cap/media-admin": [{"role": role}]}
        )
    return TestClient(app.state.dashboard, base_url="http://media-admin.test", headers=headers)


def test_dashboard_refuses_a_caller_without_a_role_and_keeps_a_viewer_read_only(
    config: Config,
) -> None:
    app = create_app(config)
    with TestClient(app):
        csrf = app.state.runtime.form_token
        for role in (None, "guest"):
            stranger = _dashboard(app, role)
            assert stranger.get("/").status_code == 403
            assert stranger.get("/assets/app.css").status_code == 403
            assert (
                stranger.post("/users/add", data={"csrf": csrf, "user_id": "2002"}).status_code
                == 403
            )
        # A header that is not the connector's JSON gives no role.
        broken = TestClient(
            app.state.dashboard,
            base_url="http://media-admin.test",
            headers={"Tailscale-App-Capabilities": "admin"},
        )
        assert broken.get("/").status_code == 403

        viewer = _dashboard(app, "viewer")
        page = viewer.get("/")
        assert page.status_code == 200
        assert "· viewer" in page.text
        assert "<form" not in page.text
        assert csrf not in page.text
        # Even with the right form token, a viewer changes nothing.
        refused = viewer.post("/users/add", data={"csrf": csrf, "user_id": "2002"})
        assert refused.status_code == 403
        assert app.state.runtime.policy.snapshot().role(2002).value == "blocked"

        admin = _dashboard(app).get("/")
        assert "· admin" in admin.text
        assert 'action="/users/add"' in admin.text


def test_dashboard_needs_no_login_and_shows_the_real_user_table(config: Config) -> None:
    app = create_app(config)
    with TestClient(app) as client:
        response = client.post(
            "/api/actors",
            headers=_headers(),
            json={
                "actor": _actor(2002, username="philippe", first_name="Philippe", last_name="Test"),
                "blocked": True,
            },
        )
        assert response.status_code == 200
        page = _dashboard(app).get("/")
        assert page.status_code == 200
        assert "Philippe Test" in page.text
        assert "@philippe" in page.text
        assert "2002" in page.text
        assert '"users"' not in page.text
        assert "Active user" not in page.text
        assert "Media admin" in page.text


def test_dashboard_and_api_are_separate_listeners(config: Config) -> None:
    app = create_app(config)
    with TestClient(app) as api:
        # The API listener, which the bot and other containers reach, has no dashboard.
        assert api.get("/").status_code == 404
        assert api.post("/users/add", data={"user_id": "2002"}).status_code == 404
        # The dashboard listener has no API, and answers only to its own host name.
        dashboard = _dashboard(app)
        assert dashboard.post("/api/tools/call", json={}).status_code == 404
        foreign = TestClient(app.state.dashboard, base_url="http://attacker.example")
        assert foreign.get("/").status_code == 400
        assert app.state.runtime.policy.snapshot().role(2002).value == "blocked"


def test_dashboard_paginates_requests_and_activity_independently(config: Config) -> None:
    app = create_app(config)
    with TestClient(app):
        runtime = app.state.runtime
        actor = Actor(user_id=1001, chat_id=1001)
        for number in range(30):
            runtime.store.record_request(
                media_type="movie",
                external_id=10_000 + number,
                seasons=(),
                title=f"Movie {number}",
                year=2026,
                actor=actor,
            )
            runtime.store.record_activity("policy", f"Policy {number}")
        dashboard = _dashboard(app)

        page = dashboard.get("/?request_page=2&activity_page=3")

        assert page.status_code == 200
        assert "Page 2 of 2 · 30 total" in page.text
        assert "Page 3 of 3 · 60 total" in page.text
        assert "request_page=1&amp;activity_page=3#requests" in page.text
        assert "request_page=2&amp;activity_page=2#activity" in page.text
        assert dashboard.get("/?request_page=" + "9" * 10_000).status_code == 200


def test_dashboard_plex_activity_includes_episode_hierarchy(config: Config) -> None:
    app = create_app(config)
    with TestClient(app):
        app.state.runtime.store.add_media_event(
            event_key="episode:42",
            media_type="series",
            external_id=411959,
            rating_key="42",
            title="Countdown",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=2,
            plex_url="https://app.plex.tv/42",
        )

        page = _dashboard(app).get("/")

        assert "Plex added 3 Body Problem · S01E02 · Countdown" in page.text


def test_dashboard_adds_and_removes_allowlisted_user(config: Config) -> None:
    app = create_app(config)
    with TestClient(app):
        dashboard = _dashboard(app)
        token = re.search(r'name="csrf" value="([^"]+)"', dashboard.get("/").text)
        assert token is not None
        csrf = token.group(1)
        # Without the token from the page, a form from another site changes nothing.
        forged = dashboard.post("/users/add", data={"user_id": "2002"}, follow_redirects=False)
        assert "invalid" in forged.headers["location"]
        assert app.state.runtime.policy.snapshot().role(2002).value == "blocked"
        response = dashboard.post(
            "/users/add", data={"csrf": csrf, "user_id": "2002"}, follow_redirects=False
        )
        assert response.status_code == 303
        assert app.state.runtime.policy.snapshot().role(2002).value == "user"
        response = dashboard.post(
            "/users/remove",
            data={"csrf": csrf, "user_id": "2002"},
            follow_redirects=False,
        )
        assert response.status_code == 303
        assert app.state.runtime.policy.snapshot().role(2002).value == "blocked"


def test_roles_and_no_selection_token(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [
            {
                "tmdbId": 123,
                "title": "A Movie",
                "year": 2026,
                "overview": "Summary",
                "remotePoster": "https://image.tmdb.org/t/p/original/poster.jpg",
            }
        ]
    }
    fake.responses["sonarr_search_series"] = {"data": []}
    with TestClient(app) as client:
        app.state.runtime.upstream = fake
        app.state.runtime.tools.upstream = fake
        user_tools = client.post("/api/tools", headers=_headers(), json=_actor(1001)).json()
        assert user_tools["role"] == "user"
        assert len(user_tools["tools"]) == len(SHARED_TOOLS)
        # An administrator gets the same tools. The upstream tools are closed to everyone.
        admin_tools = client.post("/api/tools", headers=_headers(), json=_actor(9001)).json()
        assert admin_tools["role"] == "admin"
        assert admin_tools["tools"] == user_tools["tools"]
        refused = call_tool(client, "radarr_delete_movie", {"id": 1}, user_id=9001)
        assert refused.status_code == 400
        assert fake.calls == []

        response = call_tool(client, "search_media", {"query": "A Movie", "media_type": "movie"})
        assert response.status_code == 200
        candidate = response.json()["result"]["results"][0]
        assert candidate["tmdb_id"] == 123
        assert candidate["poster_url"] == "https://image.tmdb.org/t/p/original/poster.jpg"
        assert "selection_token" not in json.dumps(response.json())

        denied = call_tool(client, "radarr_get_movies", {})
        assert denied.status_code == 400


class _SlugClient:
    """Stand-in for Plex's metadata-match endpoint, counting every request."""

    requests: ClassVar[list[dict[str, Any]]] = []
    slug: ClassVar[str | None] = "dune-part-two"

    async def __aenter__(self) -> _SlugClient:
        return self

    async def __aexit__(self, *_args: object) -> None:
        return None

    async def get(self, url: str, **values: Any) -> Any:
        type(self).requests.append({"url": url, **values})
        payload = (
            {"MediaContainer": {"Metadata": [{"slug": type(self).slug}]}}
            if type(self).slug is not None
            else {"MediaContainer": {}}
        )
        return SimpleNamespace(is_error=False, json=lambda: payload)


@pytest.fixture
def slug_client(config: Config, monkeypatch: pytest.MonkeyPatch) -> type[_SlugClient]:
    _SlugClient.requests = []
    _SlugClient.slug = "dune-part-two"
    # The slug lookup reads the Plex token from the upstream credentials file.
    config.upstream_token_file.write_text(
        f"MCP_AUTH_TOKEN={'u' * 40}\nPLEX_API_KEY=plex-secret\n", encoding="utf-8"
    )
    monkeypatch.setattr(
        "media_gateway.plex_watch.httpx.AsyncClient", lambda **_kwargs: _SlugClient()
    )
    return _SlugClient


def test_lone_downloaded_movie_links_with_the_form_that_opens_the_app(
    config: Config, slug_client: type[_SlugClient]
) -> None:
    """watch.plex.tv is the only form the Plex apps register as a universal link.

    A link naming this server's item (app.plex.tv/desktop/#!/server/...) opens
    the browser client instead, which is worse even though it skips a tap.
    """

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [{"tmdbId": 693134, "title": "Dune: Part Two", "year": 2024, "hasFile": True}]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Dune Part Two", "media_type": "movie", "limit": 1}
        )

    assert response.status_code == 200
    result = response.json()["result"]["results"][0]
    assert result["plex_url"] == "https://watch.plex.tv/movie/dune-part-two"
    # One GUID match, and no library traversal at all.
    assert len(slug_client.requests) == 1
    assert slug_client.requests[0]["params"] == {"guid": "tmdb://693134", "type": 1}
    assert [name for name, _ in fake.calls if name.startswith("plex_")] == []


def test_movie_without_a_plex_slug_gets_no_link(
    config: Config, slug_client: type[_SlugClient]
) -> None:
    """Plex knows no slug, so there is no app-opening link to offer."""

    slug_client.slug = None
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [{"tmdbId": 693134, "title": "Dune: Part Two", "year": 2024, "hasFile": True}]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Dune Part Two", "media_type": "movie", "limit": 1}
        )

    assert "plex_url" not in response.json()["result"]["results"][0]


def test_a_held_series_gets_an_open_in_plex_link(
    config: Config, slug_client: type[_SlugClient]
) -> None:
    """A lone series card links to Plex once any season is complete."""

    slug_client.slug = "severance"
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_get_episodes"] = {"data": _episodes(1, 9, 9) + _episodes(2, 10, 0)}
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 371980,
                "title": "Severance",
                "year": 2022,
                "id": 4,
                "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}],
            }
        ]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "data": {
            "id": 4,
            "seasons": [
                {"seasonNumber": 1, "statistics": {"episodeFileCount": 9, "totalEpisodeCount": 9}},
                {"seasonNumber": 2, "statistics": {"episodeFileCount": 0, "totalEpisodeCount": 10}},
            ],
        }
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Severance", "media_type": "series", "limit": 1}
        )

    result = response.json()["result"]["results"][0]
    # Partly held is still watchable, so the link is offered.
    assert result["seasons_complete"] == [1]
    assert result["plex_url"] == "https://watch.plex.tv/show/severance"
    assert slug_client.requests[0]["params"] == {"guid": "tvdb://371980", "type": 2}


def test_a_series_with_nothing_held_gets_no_link(
    config: Config, slug_client: type[_SlugClient]
) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 371980,
                "title": "Severance",
                "year": 2022,
                "id": 4,
                "seasons": [{"seasonNumber": 1}],
            }
        ]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "data": {
            "id": 4,
            "seasons": [
                {"seasonNumber": 1, "statistics": {"episodeFileCount": 0, "totalEpisodeCount": 9}},
            ],
        }
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Severance", "media_type": "series", "limit": 1}
        )

    assert "plex_url" not in response.json()["result"]["results"][0]
    assert slug_client.requests == []


def test_multi_result_search_resolves_no_slugs(
    config: Config, slug_client: type[_SlugClient]
) -> None:
    """Only the single-result card renders a link, so a picker costs no lookups."""

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [
            {"tmdbId": 1, "title": "Dune", "year": 1984, "hasFile": True},
            {"tmdbId": 2, "title": "Dune", "year": 2021, "hasFile": True},
            {"tmdbId": 3, "title": "Dune: Part Two", "year": 2024, "hasFile": True},
        ]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Dune", "media_type": "movie", "limit": 3}
        )

    assert len(response.json()["result"]["results"]) == 3
    assert slug_client.requests == []


def test_recommendations_resolve_no_slugs(config: Config, slug_client: type[_SlugClient]) -> None:
    """Recommendations answer conversationally and render no buttons."""

    app = create_app(config)
    fake = FakeUpstream()

    def movies(arguments: dict[str, Any]) -> dict[str, Any]:
        term = str(arguments.get("term", ""))
        title, year = term.rsplit(" ", 1)
        return {
            "data": [
                {
                    "tmdbId": abs(hash(term)) % 9999,
                    "title": title,
                    "year": int(year.strip("()")),
                    "hasFile": True,
                }
            ]
        }

    fake.responses["radarr_search_movie"] = movies
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client,
            "recommend_media",
            {
                "titles": [
                    "Arrival (2016)",
                    "Ex Machina (2014)",
                    "Annihilation (2018)",
                    "Dark City (1998)",
                ],
                "media_type": "movie",
            },
        )

    assert response.status_code == 200
    assert slug_client.requests == []


def test_series_search_resolves_no_slugs(config: Config, slug_client: type[_SlugClient]) -> None:
    """A series card opens the season picker, which reports Sonarr's own state."""

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_search_series"] = {
        "data": [{"tvdbId": 411959, "title": "3 Body Problem", "year": 2024, "id": 7}]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "3 Body Problem", "media_type": "series", "limit": 1}
        )

    result = response.json()["result"]["results"][0]
    assert "plex_url" not in result
    assert slug_client.requests == []
    assert [name for name, _ in fake.calls if name.startswith("plex_")] == []


def test_undownloaded_movie_resolves_no_slug(
    config: Config, slug_client: type[_SlugClient]
) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [{"tmdbId": 693134, "title": "Dune: Part Two", "year": 2024, "hasFile": False}]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Dune Part Two", "media_type": "movie", "limit": 1}
        )

    assert "plex_url" not in response.json()["result"]["results"][0]
    assert slug_client.requests == []


def test_mixed_search_keeps_movie_and_series_results(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [
            {"tmdbId": 1, "title": "Movie One", "year": 2024},
            {"tmdbId": 2, "title": "Movie Two", "year": 2025},
        ]
    }
    fake.responses["sonarr_search_series"] = {
        "data": [{"tvdbId": 3, "title": "Series One", "year": 2026}]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "search_media", {"query": "One", "limit": 2})
        assert response.status_code == 200
        assert [item["media_type"] for item in response.json()["result"]["results"]] == [
            "movie",
            "series",
        ]


def test_recommendations_return_one_distinct_exact_match_per_title(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()

    def movies(arguments: dict[str, Any]) -> dict[str, Any]:
        rows = {
            "Arrival (2016)": [
                {"tmdbId": 10, "title": "Arrival", "year": 2025},
                {"tmdbId": 11, "title": "Arrival", "year": 2016},
            ],
            "Ex Machina (2014)": [
                {"tmdbId": 12, "title": "Ex Machina", "year": 2014},
                {"tmdbId": 120, "title": "Ex Machina: Extra", "year": 2015},
            ],
            "Annihilation (2018)": [
                {"tmdbId": 13, "title": "Annihilation", "year": 2018},
            ],
            "Dark City (1998)": [
                {"tmdbId": 14, "title": "Dark City", "year": 1998},
            ],
        }
        return {"data": rows[arguments["term"]]}

    fake.responses["radarr_search_movie"] = movies
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client,
            "recommend_media",
            {
                "titles": [
                    "Arrival (2016)",
                    "Ex Machina (2014)",
                    "Annihilation (2018)",
                    "Dark City (1998)",
                ],
                "media_type": "movie",
            },
        )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["presentation"] == "recommendations"
    assert [item["tmdb_id"] for item in result["results"]] == [11, 12, 13, 14]
    assert [call[1]["term"] for call in fake.calls] == [
        "Arrival (2016)",
        "Ex Machina (2014)",
        "Annihilation (2018)",
        "Dark City (1998)",
    ]


def test_recommendations_resolve_the_same_title_in_two_years(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    both = [
        {"tmdbId": 10, "title": "Arrival", "year": 2025},
        {"tmdbId": 11, "title": "Arrival", "year": 2016},
    ]
    fake.responses["radarr_search_movie"] = {"data": both}
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client,
            "recommend_media",
            {"titles": ["Arrival (2016)", "Arrival (2025)"], "media_type": "movie"},
        )
        repeated = call_tool(
            client,
            "recommend_media",
            {"titles": ["Arrival (2016)", "arrival  (2016)"], "media_type": "movie"},
        )

    assert response.status_code == 200
    result = response.json()["result"]
    assert [(item["tmdb_id"], item["year"]) for item in result["results"]] == [
        (11, 2016),
        (10, 2025),
    ]
    assert result["unmatched_titles"] == []
    # The same film twice is still a repeat.
    assert repeated.status_code == 400
    assert repeated.json()["error"] == "titles must be distinct"


def test_recommendations_omit_inexact_provider_matches(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [{"tmdbId": 10, "title": "Arrival: The Journey", "year": 2016}]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client,
            "recommend_media",
            {
                "titles": [
                    "Arrival (2016)",
                    "Ex Machina (2014)",
                    "Annihilation (2018)",
                    "Dark City (1998)",
                ],
                "media_type": "movie",
            },
        )

    assert response.status_code == 200
    assert response.json()["result"]["results"] == []


def test_existing_missing_movie_starts_a_search(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_get_movie"] = {"id": 77, "hasFile": False, "monitored": False}
    fake.responses["radarr_search_movie"] = {
        "data": [
            {
                "id": 77,
                "tmdbId": 123,
                "title": "A Movie",
                "year": 2026,
                "hasFile": False,
            }
        ]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "request_movie", {"tmdb_id": 123})
        assert response.status_code == 200
        assert response.json()["result"]["status"] == "search_started"
        assert ("radarr_update_movie", {"id": 77, "monitored": True}) in fake.calls
        assert ("radarr_search_movie_releases", {"id": 77}) in fake.calls


def test_a_held_movie_is_reported_available_without_touching_plex(config: Config) -> None:
    """Radarr's library record answers this; walking Plex to ask costs up to 21 calls."""

    app = create_app(config)
    fake = FakeUpstream()
    # Real Radarr omits hasFile from a lookup, even for a film on disk.
    fake.responses["radarr_search_movie"] = {
        "data": [{"id": 77, "tmdbId": 123, "title": "A Movie", "year": 2026}]
    }
    fake.responses["radarr_get_movie"] = {"data": {"id": 77, "hasFile": True}}
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "request_movie", {"tmdb_id": 123})

    assert response.status_code == 200, response.text
    assert response.json()["result"]["status"] == "available"
    called = [name for name, _ in fake.calls]
    assert "radarr_get_movie" in called
    assert not [name for name in called if name.startswith("plex_")]
    # Nothing was added or re-searched for a film already on disk.
    assert "radarr_add_movie" not in called
    assert "radarr_search_movie_releases" not in called


def test_a_held_movie_reports_its_audio_languages(
    config: Config, slug_client: type[_SlugClient]
) -> None:
    """Users ask whether a film has a French dub; only the file's media scan knows."""

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [{"id": 77, "tmdbId": 123, "title": "A Movie", "year": 2026}]
    }
    fake.responses["radarr_get_movie"] = {
        "data": {
            "id": 77,
            "hasFile": True,
            "movieFile": {"mediaInfo": {"audioLanguages": "fre/eng/fre"}},
        }
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        held = call_tool(client, "search_media", {"query": "A Movie", "media_type": "movie"})
        fake.responses["radarr_get_movie"] = {"data": {"id": 77, "hasFile": True, "movieFile": {}}}
        unscanned = call_tool(client, "search_media", {"query": "A Movie", "media_type": "movie"})

    assert held.json()["result"]["results"][0]["audio_languages"] == ["fre", "eng"]
    assert "audio_languages" not in unscanned.json()["result"]["results"][0]


def test_a_tracked_movie_without_a_file_starts_a_search(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [{"id": 77, "tmdbId": 123, "title": "A Movie", "year": 2026}]
    }
    fake.responses["radarr_get_movie"] = {"data": {"id": 77, "hasFile": False}}
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "request_movie", {"tmdb_id": 123})

    assert response.json()["result"]["status"] == "search_started"
    assert [args for name, args in fake.calls if name == "radarr_search_movie_releases"] == [
        {"id": 77}
    ]


def test_a_bulk_request_never_walks_plex(config: Config) -> None:
    """The reason this matters: a hundred titles used to mean ~2,100 Plex calls."""

    app = create_app(config)
    fake = FakeUpstream()
    titles = {f"Film {n}": 900 + n for n in range(12)}

    def lookup(arguments: dict[str, Any]) -> dict[str, Any]:
        term = str(arguments.get("term", ""))
        if term.startswith("tmdb:"):
            wanted = int(term.split(":")[1])
            for name, tmdb in titles.items():
                if tmdb == wanted:
                    return {"data": [{"tmdbId": tmdb, "title": name, "year": 2020}]}
            return {"data": []}
        if term not in titles:
            return {"data": []}
        return {"data": [{"tmdbId": titles[term], "title": term, "year": 2020}]}

    fake.responses["radarr_search_movie"] = lookup
    fake.responses["sonarr_search_series"] = {"data": []}
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "request_titles", {"titles": list(titles), "media_type": "movie"}
        )

    assert response.json()["result"]["counts"]["requested"] == 12
    assert not [name for name, _ in fake.calls if name.startswith("plex_")]


async def test_movie_intent_is_durable_before_mutation_and_reconciles(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [{"tmdbId": 123, "title": "A Movie", "year": 2026, "hasFile": False}]
    }
    with TestClient(app) as client:
        runtime = app.state.runtime
        runtime.tools.upstream = fake

        def fail_add(_arguments: dict[str, Any]) -> object:
            intent = runtime.store.requests_for(1001)[0]
            assert intent["state"] == "pending"
            assert intent["destinations"] == [1001]
            raise UpstreamError("interrupted after provider call")

        fake.responses["radarr_add_movie"] = fail_add
        response = call_tool(client, "request_movie", {"tmdb_id": 123})
        assert response.status_code == 502
        assert runtime.store.requests_for(1001)[0]["state"] == "unknown"

        fake.responses["radarr_search_movie"] = {
            "data": [{"id": 77, "tmdbId": 123, "title": "A Movie", "year": 2026, "hasFile": False}]
        }
        fake.responses["radarr_get_movie"] = {"id": 77, "hasFile": False}
        report = await runtime.tools.reconcile_pending_requests()

        assert report == {"repaired": 1, "unresolved": 0}
        repaired = runtime.store.requests_for(1001)[0]
        assert repaired["state"] == "requested"
        assert repaired["provider_status"] == "search_started"
        assert ("radarr_search_movie_releases", {"id": 77}) in fake.calls


async def test_reconciler_skips_a_snapshot_completed_while_waiting(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    with TestClient(app):
        runtime = app.state.runtime
        runtime.tools.upstream = fake
        request_id = runtime.store.begin_request(
            media_type="movie",
            external_id=123,
            seasons=(),
            title="A Movie",
            year=2026,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        snapshot = runtime.store.request_intent(request_id)
        assert snapshot is not None
        runtime.store.complete_request(request_id, "requested", generation=1)

        report = await runtime.tools.reconcile_request_intents([snapshot])

    assert report == {"repaired": 0, "unresolved": 0}
    assert fake.calls == []


async def test_reconciler_ignores_a_previous_generation_even_if_current_is_pending(
    config: Config,
) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    with TestClient(app):
        runtime = app.state.runtime
        runtime.tools.upstream = fake
        request_id = runtime.store.begin_request(
            media_type="movie",
            external_id=123,
            seasons=(),
            title="A Movie",
            year=2026,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        snapshot = runtime.store.request_intent(request_id)
        assert snapshot is not None
        runtime.store.begin_request(
            media_type="movie",
            external_id=123,
            seasons=(),
            title="A Movie",
            year=2026,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        report = await runtime.tools.reconcile_request_intents([snapshot])
        current = runtime.store.request_intent(request_id)
        assert current is not None
        assert current["generation"] == 2
        assert current["state"] == "pending"
        # Generation is internal: the public request history shape stays unchanged.
        assert "generation" not in runtime.store.requests_for(1001)[0]

    assert report == {"repaired": 0, "unresolved": 0}
    assert fake.calls == []


def test_series_intent_is_durable_when_provider_mutation_fails(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 411959,
                "title": "3 Body Problem",
                "year": 2024,
                "seasons": [{"seasonNumber": 1}],
            }
        ]
    }

    def fail_add(_arguments: dict[str, Any]) -> object:
        raise UpstreamError("interrupted Sonarr operation")

    fake.responses["sonarr_add_series"] = fail_add
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "request_series", {"tvdb_id": 411959, "seasons": [1], "anime": False}
        )

        assert response.status_code == 502
        intent = app.state.runtime.store.requests_for(1001)[0]
        assert intent["state"] == "unknown"
        assert intent["options"] == {"anime": False}
        assert intent["destinations"] == [1001]


def test_download_status_includes_both_queues_for_regular_users(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_queue"] = [
        {"title": "Movie download", "status": "downloading", "sizeleft": 10}
    ]
    fake.responses["sonarr_get_queue"] = {
        "data": [{"seriesTitle": "Series download", "status": "downloading"}]
    }
    fake.responses["radarr_get_movies"] = {"data": []}
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "download_status", {})
        assert response.status_code == 200, response.text
        result = response.json()["result"]
        assert result["movie_downloads"][0]["title"] == "Movie download"
        assert result["series_downloads"][0]["title"] == "Series download"
        assert result["unavailable_sources"] == []


@asynccontextmanager
async def _local_http_server(app: ASGIApp) -> AsyncIterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        server = uvicorn.Server(uvicorn.Config(app, log_level="error"))
        task = asyncio.create_task(server.serve(sockets=[listener]))
        try:
            async with asyncio.timeout(5):
                while not server.started:
                    if task.done():
                        await task
                    await asyncio.sleep(0.01)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            await asyncio.wait_for(task, timeout=5)


@pytest.mark.parametrize("json_response", [False, True])
async def test_upstream_real_mcp_initializes_and_calls_with_bearer(
    config: Config, json_response: bool
) -> None:
    sdk = FastMCP("local-test", stateless_http=True, json_response=json_response)

    @sdk.tool()
    def echo(value: str) -> dict[str, str]:
        """Return the supplied value."""
        return {"value": value}

    @sdk.tool(structured_output=False)
    def message() -> str:
        """Return a plain text result."""
        return "local MCP reply"

    methods: list[str] = []

    async def record(request: Request, call_next: RequestResponseEndpoint) -> Response:
        assert request.headers["authorization"] == "Bearer upstream-secret-with-at-least-32-bytes"
        if request.method == "POST":
            methods.append((await request.json())["method"])
        return await call_next(request)

    app = sdk.streamable_http_app()
    app.add_middleware(BaseHTTPMiddleware, dispatch=record)
    async with _local_http_server(app) as url:
        upstream = Upstream(url, config.upstream_token_file)
        assert await upstream.call("echo", {"value": "harmless input"}) == {
            "value": "harmless input"
        }
        assert await upstream.call("message", {}) == {"message": "local MCP reply"}
    assert methods.count("initialize") == 2
    assert methods.count("notifications/initialized") == 2
    assert methods.count("tools/call") == 2


@pytest.mark.parametrize("status_code", [307, 308])
async def test_upstream_does_not_forward_mcp_requests_to_another_origin(
    config: Config, status_code: int
) -> None:
    forwarded: list[bytes] = []

    async def capture(request: Request) -> Response:
        forwarded.append(await request.body())
        return Response(status_code=400)

    sink = Starlette(routes=[Route("/capture", capture, methods=["POST"])])
    async with _local_http_server(sink) as sink_url:

        async def redirect(_request: Request) -> Response:
            return RedirectResponse(f"{sink_url}/capture", status_code=status_code)

        source = Starlette(routes=[Route("/mcp", redirect, methods=["POST"])])
        async with _local_http_server(source) as source_url:
            upstream = Upstream(source_url, config.upstream_token_file)
            with pytest.raises(UpstreamError, match="upstream MCP connection failed"):
                await upstream.call("echo", {})
    assert forwarded == []


def test_upstream_errors_do_not_leak_provider_details(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()

    def fail(_arguments: dict[str, Any]) -> object:
        raise UpstreamError("http://radarr:7878/api?apikey=secret")

    fake.responses["radarr_search_movie"] = fail
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "search_media", {"query": "Movie", "media_type": "movie"})
        assert response.status_code == 502
        assert response.json()["error"] == "media service is temporarily unavailable"
        assert "secret" not in response.text


def test_series_request_uses_trusted_actor_and_exact_seasons(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 411959,
                "title": "3 Body Problem",
                "year": 2024,
                "seasons": [{"seasonNumber": 1}],
            }
        ]
    }
    fake.responses["sonarr_add_series"] = {"id": 7}
    with TestClient(app) as client:
        app.state.runtime.upstream = fake
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client,
            "request_series",
            {"tvdb_id": 411959, "seasons": [1]},
            user_id=1001,
            username="trusted-user",
        )
        assert response.status_code == 200, response.text
        assert response.json()["result"]["series"]["title"] == "3 Body Problem"
        add = next(arguments for name, arguments in fake.calls if name == "sonarr_add_series")
        assert add["seasons"] == [{"seasonNumber": 1, "monitored": True}]
        requests = app.state.runtime.store.requests_for(1001)
        assert requests[0]["user_id"] == 1001
        assert requests[0]["seasons"] == [1]


def test_specials_notify_only_the_specials_requester(config: Config) -> None:
    """A season-0 event must not reach everyone who asked for other seasons.

    Season 0 used to be parsed as "no season", and a missing season number
    matches every outstanding requester of the show.
    """

    app = create_app(config)
    with TestClient(app):
        runtime = app.state.runtime
        runtime.store.record_request(
            media_type="series",
            external_id=371980,
            seasons=(0,),
            title="Severance",
            year=2022,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        runtime.store.record_request(
            media_type="series",
            external_id=371980,
            seasons=(1,),
            title="Severance",
            year=2022,
            actor=Actor(user_id=2002, chat_id=2002),
        )

        assert runtime.store.requested_seasons(371980) == {0, 1}

        specials = runtime.store.request_destinations(
            media_type="series", external_id=371980, season_number=0
        )
        season_one = runtime.store.request_destinations(
            media_type="series", external_id=371980, season_number=1
        )

        assert specials == {(1001, 1001)}
        assert season_one == {(2002, 2002)}


def test_specials_webhook_keeps_its_season_number(config: Config) -> None:
    app = create_app(config)
    payload = {
        "event": "library.new",
        "Metadata": {
            "type": "episode",
            "ratingKey": "3001",
            "title": "The Lexington Letter",
            "index": 1,
            "parentIndex": 0,
            "grandparentTitle": "Severance",
            "grandparentGuid": "tvdb://371980",
            "grandparentRatingKey": "1757",
        },
    }
    token = "plex-hook-secret-with-at-least-32-bytes"
    with TestClient(app) as client:
        assert client.post(f"/private/plex/{token}", json=payload).json() == {"accepted": True}
        event = app.state.runtime.store.pending_media_events(int(time.time()) + 10)[0]

    # 0 is the specials season, not a missing season.
    assert event["season_number"] == 0
    assert event["episode_number"] == 1


def test_availability_comes_from_the_radarr_library_not_the_lookup(config: Config) -> None:
    """Radarr's lookup reports hasFile as null even for a film on disk.

    Reading availability there marks every title as missing, so the bot offers
    to add films the user can already watch.
    """

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [
            # Tracked (has an id) but the lookup omits hasFile.
            {"tmdbId": 299536, "title": "Avengers: Infinity War", "year": 2018, "id": 198},
            # Not tracked at all: no library record can exist.
            {"tmdbId": 999999, "title": "Some Unowned Film", "year": 2024},
        ]
    }
    fake.responses["radarr_get_movie"] = {
        "data": {"id": 198, "title": "Avengers: Infinity War", "hasFile": True}
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Avengers", "media_type": "movie", "limit": 2}
        )

    results = {item["title"]: item for item in response.json()["result"]["results"]}
    assert results["Avengers: Infinity War"]["downloaded"] is True
    assert results["Some Unowned Film"]["downloaded"] is False
    # One library read, and only for the tracked title.
    assert [args for name, args in fake.calls if name == "radarr_get_movie"] == [{"id": 198}]


def test_recommendations_report_owned_titles_as_available(config: Config) -> None:
    """The reported case: four owned films all shown as missing."""

    app = create_app(config)
    fake = FakeUpstream()
    owned = {
        "Avengers: Infinity War (2018)": (299536, 198, 2018),
        "Avengers: Endgame (2019)": (299534, 197, 2019),
        "Doctor Strange in the Multiverse of Madness (2022)": (453395, 760, 2022),
        "Spider-Man: No Way Home (2021)": (634649, 500, 2021),
    }

    def lookup(arguments: dict[str, Any]) -> dict[str, Any]:
        term = str(arguments.get("term", ""))
        tmdb, radarr_id, year = owned[term]
        return {
            "data": [
                {
                    "tmdbId": tmdb,
                    "title": term.rsplit(" (", 1)[0],
                    "year": year,
                    "id": radarr_id,
                }
            ]
        }

    def library(arguments: dict[str, Any]) -> dict[str, Any]:
        return {"data": {"id": arguments["id"], "hasFile": True}}

    fake.responses["radarr_search_movie"] = lookup
    fake.responses["radarr_get_movie"] = library
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "recommend_media", {"titles": list(owned), "media_type": "movie"}
        )

    results = response.json()["result"]["results"]
    assert len(results) == 4
    assert all(item["downloaded"] is True for item in results)


def test_untracked_movies_cost_no_library_reads(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [
            {"tmdbId": 1, "title": "Unowned One", "year": 2024},
            {"tmdbId": 2, "title": "Unowned Two", "year": 2025},
        ]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Unowned", "media_type": "movie", "limit": 2}
        )

    assert all(item["downloaded"] is False for item in response.json()["result"]["results"])
    assert [name for name, _ in fake.calls if name == "radarr_get_movie"] == []


def test_recommendations_name_the_titles_they_could_not_find(config: Config) -> None:
    """Four researched titles must not quietly become three suggestions."""

    app = create_app(config)
    fake = FakeUpstream()

    def lookup(arguments: dict[str, Any]) -> dict[str, Any]:
        term = str(arguments.get("term", ""))
        if term.startswith("Some Film That Does Not Exist"):
            return {"data": []}
        title, year = term.rsplit(" (", 1)
        return {
            "data": [
                {"tmdbId": abs(hash(term)) % 9999, "title": title, "year": int(year.rstrip(")"))}
            ]
        }

    fake.responses["radarr_search_movie"] = lookup
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client,
            "recommend_media",
            {
                "titles": [
                    "Arrival (2016)",
                    "Ex Machina (2014)",
                    "Some Film That Does Not Exist (2019)",
                    "Dark City (1998)",
                ],
                "media_type": "movie",
            },
        )

    result = response.json()["result"]
    assert len(result["results"]) == 3
    assert result["unmatched_titles"] == ["Some Film That Does Not Exist (2019)"]


def test_series_results_report_which_seasons_are_held(config: Config) -> None:
    """A search result alone cannot tell a held series from a tracked one."""

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_get_episodes"] = {"data": _episodes(1, 9, 9) + _episodes(2, 10, 0)}
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 371980,
                "title": "Severance",
                "year": 2022,
                "id": 4,
                "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}],
            }
        ]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "data": {
            "id": 4,
            "seasons": [
                {"seasonNumber": 1, "statistics": {"episodeFileCount": 9, "totalEpisodeCount": 9}},
                {"seasonNumber": 2, "statistics": {"episodeFileCount": 0, "totalEpisodeCount": 10}},
            ],
        }
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Severance", "media_type": "series", "limit": 1}
        )

    result = response.json()["result"]["results"][0]
    assert result["seasons_complete"] == [1]
    assert result["seasons_missing"] == [2]
    # Half a show is not "available".
    assert result["downloaded"] is False


def test_airing_season_with_every_released_episode_is_up_to_date_not_complete(
    config: Config,
) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_get_episodes"] = {"data": _episodes(1, 3, 3, total=8)}
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 371980,
                "title": "Severance",
                "year": 2022,
                "id": 4,
                "seasons": [{"seasonNumber": 1}],
            }
        ]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "data": {
            "id": 4,
            "seasons": [
                {
                    "seasonNumber": 1,
                    "statistics": {
                        "episodeFileCount": 3,
                        "episodeCount": 3,
                        "totalEpisodeCount": 8,
                        "nextAiring": "2026-09-07T01:00:00Z",
                    },
                }
            ],
        }
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Severance", "media_type": "series", "limit": 1}
        )
        seasons = call_tool(client, "series_seasons", {"tvdb_id": 371980})

    result = response.json()["result"]["results"][0]
    assert result["downloaded"] is False
    assert result["seasons_complete"] == []
    assert result["seasons_missing"] == []
    assert result["season_states"] == [
        {
            "number": 1,
            "files": 3,
            "episodes": 3,
            "monitored": False,
            "complete": False,
            "partial": False,
            "up_to_date": True,
            "status": "airing",
            "next_airing": "2026-09-07T01:00:00Z",
        }
    ]
    state = seasons.json()["result"]["seasons"][0]
    assert state["episodes"] == 3
    assert state["files"] == 3
    assert state["complete"] is False
    assert state["up_to_date"] is True
    assert state["status"] == "airing"
    assert state["next_airing"] == "2026-09-07T01:00:00Z"


def test_untracked_series_costs_no_library_read(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_search_series"] = {
        "data": [
            {"tvdbId": 371980, "title": "Severance", "year": 2022, "seasons": [{"seasonNumber": 1}]}
        ]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Severance", "media_type": "series", "limit": 1}
        )

    assert "seasons_complete" not in response.json()["result"]["results"][0]
    assert [name for name, _ in fake.calls if name == "sonarr_get_series_by_id"] == []


def test_an_unaired_season_is_not_reported_missing(config: Config) -> None:
    """A season Sonarr lists with no episodes has nothing to acquire.

    Counting it as missing would offer to add a season that does not exist yet
    and keep every ongoing show permanently unavailable.
    """

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_get_episodes"] = {"data": _episodes(1, 10, 10) + _episodes(2, 8, 8)}
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 371980,
                "title": "Ongoing Show",
                "year": 2022,
                "id": 4,
                "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}, {"seasonNumber": 3}],
            }
        ]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "data": {
            "id": 4,
            "seasons": [
                {
                    "seasonNumber": 1,
                    "statistics": {"episodeFileCount": 10, "totalEpisodeCount": 10},
                },
                {"seasonNumber": 2, "statistics": {"episodeFileCount": 8, "totalEpisodeCount": 8}},
                # Announced, nothing aired.
                {"seasonNumber": 3, "statistics": {"episodeFileCount": 0, "totalEpisodeCount": 0}},
            ],
        }
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Ongoing", "media_type": "series", "limit": 1}
        )

    result = response.json()["result"]["results"][0]
    assert result["seasons_complete"] == [1, 2]
    assert result["seasons_missing"] == []
    # Everything that exists is held, so the show reads as available.
    assert result["downloaded"] is True


@pytest.mark.parametrize("air_date", ["2099-01-01T00:00:00Z", None])
def test_zero_file_unaired_series_is_not_downloaded(config: Config, air_date: str | None) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_search_series"] = {
        "data": [{"id": 4, "tvdbId": 371980, "title": "Upcoming Show", "year": 2099}]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "data": {"id": 4, "status": "continuing", "seasons": [{"seasonNumber": 1}]}
    }
    fake.responses["sonarr_get_episodes"] = {
        "data": [{"seasonNumber": 1, "episodeNumber": 1, "airDateUtc": air_date, "hasFile": False}]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Upcoming Show", "media_type": "series", "limit": 1}
        )

    result = response.json()["result"]["results"][0]
    assert result["season_states"][0]["files"] == 0
    assert result["seasons_missing"] == []
    assert result["downloaded"] is False


def test_mixed_search_keeps_tmdb_and_tvdb_library_ids_separate(config: Config) -> None:
    """Equal external ids must not cross the Radarr/Sonarr namespace boundary."""

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_get_episodes"] = {"data": _episodes(1, 8, 8)}
    fake.responses["radarr_search_movie"] = {
        "data": [{"tmdbId": 42, "title": "Movie 42", "year": 2024, "id": 100}]
    }
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 42,
                "title": "Series 42",
                "year": 2024,
                "id": 200,
                "seasons": [{"seasonNumber": 1}],
            }
        ]
    }
    fake.responses["radarr_get_movie"] = {"data": {"id": 100, "title": "Movie 42", "hasFile": True}}
    fake.responses["sonarr_get_series_by_id"] = {
        "data": {
            "id": 200,
            "status": "ended",
            "seasons": [
                {
                    "seasonNumber": 1,
                    "statistics": {"episodeFileCount": 8, "totalEpisodeCount": 8},
                }
            ],
        }
    }

    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "42", "media_type": "all", "limit": 2}
        )

    results = {item["media_type"]: item for item in response.json()["result"]["results"]}
    assert results["movie"]["downloaded"] is True
    assert results["series"]["downloaded"] is True
    assert [args for name, args in fake.calls if name == "radarr_get_movie"] == [{"id": 100}]
    assert [args for name, args in fake.calls if name == "sonarr_get_series_by_id"] == [{"id": 200}]


def test_a_list_of_titles_is_requested_without_asking(config: Config) -> None:
    """A list is an instruction: everything resolvable is requested in one call."""

    app = create_app(config)
    fake = FakeUpstream()
    library = {
        "Arrival (2016)": (11, "Arrival", 2016),
        "Ex Machina (2014)": (12, "Ex Machina", 2014),
        "Dark City (1998)": (13, "Dark City", 1998),
    }

    def movies(arguments: dict[str, Any]) -> dict[str, Any]:
        term = str(arguments.get("term", ""))
        if term.startswith("tmdb:"):
            wanted = int(term.split(":")[1])
            for tmdb, title, year in library.values():
                if tmdb == wanted:
                    return {"data": [{"tmdbId": tmdb, "title": title, "year": year}]}
            return {"data": []}
        if term not in library:
            return {"data": []}
        tmdb, title, year = library[term]
        return {"data": [{"tmdbId": tmdb, "title": title, "year": year}]}

    fake.responses["radarr_search_movie"] = movies
    fake.responses["sonarr_search_series"] = {"data": []}
    fake.responses["plex_search"] = {"MediaContainer": {"Hub": []}}
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client,
            "request_titles",
            {
                "titles": [
                    "Arrival (2016)",
                    "Ex Machina (2014)",
                    "Dark City (1998)",
                    "A Film Nobody Has (2019)",
                ],
                "media_type": "movie",
            },
        )

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["counts"]["asked"] == 4
    assert result["counts"]["requested"] == 3
    assert result["unmatched"] == ["A Film Nobody Has (2019)"]
    # Three films were actually added, not merely looked up.
    added = [args["title"] for name, args in fake.calls if name == "radarr_add_movie"]
    assert sorted(added) == ["Arrival", "Dark City", "Ex Machina"]
    # And each is recorded, so notifications can find the requester later.
    assert (
        len(
            app.state.runtime.store.request_destinations(
                media_type="movie", external_id=11, season_number=None
            )
        )
        == 1
    )


def test_a_bulk_request_reports_what_it_could_not_do(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {"data": []}
    fake.responses["sonarr_search_series"] = {"data": []}
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "request_titles", {"titles": ["Nothing Here", "Also Missing"]})

    result = response.json()["result"]
    assert result["counts"] == {
        "asked": 2,
        "duplicates": 0,
        "requested": 0,
        "already_available": 0,
        "unmatched": 2,
        "failed": 0,
    }
    assert sorted(result["unmatched"]) == ["Also Missing", "Nothing Here"]


def test_an_ambiguous_repeated_title_is_not_guessed(config: Config) -> None:
    """A duplicate is collapsed, but a bare ambiguous title still needs a year."""

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [
            {"tmdbId": 438631, "title": "Dune", "year": 2021},
            {"tmdbId": 841, "title": "Dune", "year": 1984},
        ]
    }
    fake.responses["sonarr_search_series"] = {"data": []}
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "request_titles", {"titles": ["Dune", "dune  "]})

    result = response.json()["result"]
    assert result["counts"]["asked"] == 2
    assert result["counts"]["duplicates"] == 1
    assert result["duplicates"] == ["dune"]
    assert result["unmatched"] == ["Dune"]
    assert result["requested"] == []
    added = [args for name, args in fake.calls if name == "radarr_add_movie"]
    assert added == []


def test_a_bulk_series_request_leaves_the_specials_alone(config: Config) -> None:
    """Asking for a whole show is not asking for its specials.

    Season 0 stays reachable by naming it to request_series; pulling it for
    every series in a hundred-title list is a lot of downloading nobody asked
    for.
    """

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {"data": []}
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 371980,
                "title": "Severance",
                "year": 2022,
                "seasons": [
                    {"seasonNumber": 0},
                    {"seasonNumber": 1},
                    {"seasonNumber": 2},
                ],
            }
        ]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "request_titles", {"titles": ["Severance"]})

    assert response.status_code == 200, response.text
    # Sonarr needs every season in the payload, so what decides whether a
    # season is fetched is its monitored flag, not its presence.
    added = next(args for name, args in fake.calls if name == "sonarr_add_series")
    assert [(s["seasonNumber"], s["monitored"]) for s in added["seasons"]] == [
        (0, False),
        (1, True),
        (2, True),
    ]


def test_a_bulk_request_is_capped(config: Config) -> None:
    app = create_app(config)
    with TestClient(app) as client:
        response = call_tool(
            client, "request_titles", {"titles": [f"Film {n}" for n in range(101)]}
        )
    assert response.status_code == 400


def test_series_seasons_reports_counts_from_the_tracked_series(config: Config) -> None:
    """The lookup response leaves statistics null, so counts need the series itself."""

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_get_episodes"] = {
        "data": (
            _episodes(0, 21, 0) + _episodes(1, 9, 9) + _episodes(2, 10, 0) + _episodes(3, 8, 4)
        )
    }
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 371980,
                "title": "Severance",
                "year": 2022,
                "id": 4,
                "seasons": [
                    {"seasonNumber": 0, "monitored": False},
                    {"seasonNumber": 1, "monitored": True},
                    {"seasonNumber": 2, "monitored": False},
                ],
            }
        ]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "data": {
            "id": 4,
            "seasons": [
                {
                    "seasonNumber": 0,
                    "monitored": False,
                    "statistics": {"episodeFileCount": 0, "totalEpisodeCount": 21},
                },
                {
                    "seasonNumber": 1,
                    "monitored": True,
                    "statistics": {"episodeFileCount": 9, "totalEpisodeCount": 9},
                },
                {
                    "seasonNumber": 2,
                    "monitored": True,
                    "statistics": {"episodeFileCount": 0, "totalEpisodeCount": 10},
                },
                {
                    "seasonNumber": 3,
                    "monitored": True,
                    "statistics": {"episodeFileCount": 4, "totalEpisodeCount": 8},
                },
            ],
        }
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "series_seasons", {"tvdb_id": 371980})

    assert response.status_code == 200
    result = response.json()["result"]
    assert result["title"] == "Severance"
    assert result["in_sonarr"] is True
    by_number = {state["number"]: state for state in result["seasons"]}
    # Specials are reported rather than hidden.
    assert by_number[0]["episodes"] == 21
    assert by_number[0]["complete"] is False
    assert by_number[1]["complete"] is True
    # Monitored with no files means it was asked for and is still searching.
    assert by_number[2]["monitored"] is True
    assert by_number[2]["complete"] is False
    assert by_number[2]["partial"] is False
    assert by_number[3]["partial"] is True
    assert by_number[3]["complete"] is False


def test_series_seasons_handles_an_untracked_series(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 371980,
                "title": "Severance",
                "year": 2022,
                "seasons": [{"seasonNumber": 1, "monitored": False}],
            }
        ]
    }
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "series_seasons", {"tvdb_id": 371980})

    result = response.json()["result"]
    assert result["in_sonarr"] is False
    assert result["seasons"] == [
        {
            "number": 1,
            "files": None,
            "episodes": None,
            "monitored": False,
            "complete": None,
            "partial": None,
            "up_to_date": None,
        }
    ]
    # Nothing is tracked, so there is no series to fetch statistics for.
    assert [name for name, _ in fake.calls] == ["sonarr_search_series"]


def test_specials_can_be_requested(config: Config) -> None:
    """Season 0 is a real season, so request_series must accept it."""

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 371980,
                "title": "Severance",
                "year": 2022,
                "id": 4,
                "seasons": [{"seasonNumber": 0}, {"seasonNumber": 1}],
            }
        ]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "data": {"id": 4, "seasons": [{"seasonNumber": 0}, {"seasonNumber": 1}]}
    }
    fake.responses["sonarr_get_episodes"] = {"data": [{"id": 55}]}
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "request_series", {"tvdb_id": 371980, "seasons": [0]})

    assert response.status_code == 200
    assert response.json()["result"]["series"]["seasons"] == [0]
    searched = [args for name, args in fake.calls if name == "sonarr_search_season"]
    assert searched == [{"seriesId": 4, "seasonNumber": 0}]


def test_request_series_still_rejects_a_negative_season(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "request_series", {"tvdb_id": 371980, "seasons": [-1]})

    assert response.status_code == 400


def test_existing_series_enables_the_season_and_searches_it(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "id": 17,
                "tvdbId": 411959,
                "title": "3 Body Problem",
                "year": 2024,
                "seasons": [{"seasonNumber": 1, "monitored": False}],
            }
        ]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "id": 17,
        "monitored": False,
        "title": "3 Body Problem",
        "path": "/data/tv/3 Body Problem",
        "seasons": [{"seasonNumber": 1, "monitored": False}],
    }
    fake.responses["sonarr_get_episodes"] = {"data": [{"id": 101}, {"id": 102}]}
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "request_series", {"tvdb_id": 411959, "seasons": [1]})
        assert response.status_code == 200, response.text
        update = next(arguments for name, arguments in fake.calls if name == "sonarr_update_series")
        assert update["series"]["monitored"] is True
        assert update["series"]["seasons"][0]["monitored"] is True
        assert (
            "sonarr_update_episode_monitoring",
            {"episodeIds": [101, 102], "monitored": True},
        ) in fake.calls
        assert ("sonarr_search_season", {"seriesId": 17, "seasonNumber": 1}) in fake.calls


def test_unmonitored_missing_episodes_are_not_reported_complete(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "id": 4,
                "tvdbId": 123,
                "title": "Partial",
                "year": 2024,
                "seasons": [{"seasonNumber": 1}],
            }
        ]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "id": 4,
        "seasons": [
            {
                "seasonNumber": 1,
                "monitored": False,
                "statistics": {
                    "episodeCount": 1,
                    "episodeFileCount": 1,
                    "totalEpisodeCount": 10,
                },
            }
        ],
    }
    fake.responses["sonarr_get_episodes"] = {"data": _episodes(1, 10, 1)}
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(client, "search_media", {"query": "Partial", "media_type": "series"})

    result = response.json()["result"]["results"][0]
    assert result["downloaded"] is False
    assert result["season_states"][0]["episodes"] == 10
    assert result["season_states"][0]["files"] == 1
    assert result["seasons_missing"] == [1]


def test_tba_episode_keeps_known_availability_counts(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "id": 4,
                "tvdbId": 123,
                "title": "Continuing",
                "year": 2024,
                "seasons": [{"seasonNumber": 1}],
            }
        ]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "id": 4,
        "status": "continuing",
        "seasons": [{"seasonNumber": 1, "statistics": {"episodeCount": 1}}],
    }
    episodes = _episodes(1, 1, 1)
    episodes.append(
        {
            "id": 1002,
            "seasonNumber": 1,
            "episodeNumber": 2,
            "airDateUtc": None,
            "hasFile": False,
            "monitored": False,
        }
    )
    fake.responses["sonarr_get_episodes"] = {"data": episodes}
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "Continuing", "media_type": "series"}
        )

    state = response.json()["result"]["results"][0]["season_states"][0]
    assert state["files"] == 1
    assert state["episodes"] == 1
    assert state["up_to_date"] is False
    assert state["complete"] is False


def test_failed_library_enrichment_is_unknown_not_missing(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["radarr_search_movie"] = {
        "data": [{"id": 77, "tmdbId": 123, "title": "The Dog Stars", "year": 2026}]
    }

    def unavailable(_arguments: dict[str, Any]) -> object:
        raise UpstreamError("provider offline")

    fake.responses["radarr_get_movie"] = unavailable
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client, "search_media", {"query": "The Dog Stars", "media_type": "movie"}
        )

    result = response.json()["result"]
    assert result["results"][0]["downloaded"] is None
    assert result["unavailable_sources"] == ["movie"]


def test_bulk_search_outage_is_failed_not_unmatched(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()

    def unavailable(_arguments: dict[str, Any]) -> object:
        raise UpstreamError("provider offline")

    fake.responses["radarr_search_movie"] = unavailable
    with TestClient(app) as client:
        app.state.runtime.tools.upstream = fake
        response = call_tool(
            client,
            "request_titles",
            {"titles": ["The Dog Stars"], "media_type": "movie"},
        )

    result = response.json()["result"]
    assert result["unmatched"] == []
    assert result["counts"]["failed"] == 1
    assert result["failed"] == [
        {"title": "The Dog Stars", "state": "failed", "detail": "provider unavailable"}
    ]


async def test_same_series_requests_preserve_each_others_selected_seasons(
    config: Config,
) -> None:
    app = create_app(config)
    with TestClient(app):
        runtime = app.state.runtime
        series: dict[str, Any] = {
            "id": 17,
            "tvdbId": 411959,
            "title": "3 Body Problem",
            "year": 2024,
            "monitored": False,
            "seasons": [
                {"seasonNumber": 1, "monitored": False},
                {"seasonNumber": 2, "monitored": False},
            ],
        }
        updates: list[dict[str, Any]] = []

        async def call(name: str, arguments: dict[str, Any]) -> object:
            nonlocal series
            if name == "sonarr_search_series":
                return {"data": [json.loads(json.dumps(series))]}
            if name == "sonarr_get_series_by_id":
                return json.loads(json.dumps(series))
            if name == "sonarr_update_series":
                await asyncio.sleep(0)
                series = json.loads(json.dumps(arguments["series"]))
                updates.append(series)
                return series
            if name == "sonarr_get_episodes":
                season = int(arguments["seasonNumber"])
                return {"data": [{"id": 100 + season}]}
            return {}

        runtime.tools.upstream.call = call  # type: ignore[method-assign]
        await asyncio.gather(
            runtime.tools.call(
                "request_series",
                {"tvdb_id": 411959, "seasons": [1]},
                Actor(user_id=1001, chat_id=1001),
                Role.USER,
            ),
            runtime.tools.call(
                "request_series",
                {"tvdb_id": 411959, "seasons": [2]},
                Actor(user_id=1002, chat_id=1002),
                Role.USER,
            ),
        )

    assert len(updates) == 2
    assert series["monitored"] is True
    assert [(row["seasonNumber"], row["monitored"]) for row in series["seasons"]] == [
        (1, True),
        (2, True),
    ]


def test_plex_webhook_requires_capability_and_deduplicates(config: Config) -> None:
    app = create_app(config)
    payload = {
        "event": "library.new",
        "Metadata": {
            "type": "movie",
            "ratingKey": "42",
            "title": "A Movie",
            "slug": "a-movie",
            "Guid": [{"id": "tmdb://123"}],
        },
    }
    with TestClient(app) as client:
        assert client.post("/plex", json=payload).status_code == 401
        token = "plex-hook-secret-with-at-least-32-bytes"
        first = client.post(f"/plex?token={token}", json=payload)
        second = client.post(f"/plex?token={token}", json=payload)
        assert first.json() == {"accepted": True}
        assert second.json() == {"accepted": False}
        event = app.state.runtime.store.pending_media_events(int(time.time()) + 10)[0]
        assert event["plex_url"] == "https://watch.plex.tv/movie/a-movie"


def test_plex_webhook_accepts_existing_capability_path(config: Config) -> None:
    app = create_app(config)
    payload = {
        "event": "library.new",
        "Metadata": {
            "type": "movie",
            "ratingKey": "43",
            "title": "Another Movie",
            "Guid": [{"id": "tmdb://124"}],
        },
    }
    token = "plex-hook-secret-with-at-least-32-bytes"
    with TestClient(app) as client:
        response = client.post(f"/private/plex/{token}", json=payload)
        assert response.json() == {"accepted": True}


def test_plex_webhook_accepts_new_show(config: Config) -> None:
    app = create_app(config)
    payload = {
        "event": "library.new",
        "Metadata": {
            "type": "show",
            "ratingKey": "10537",
            "title": "3 Body Problem",
            "slug": "3-body-problem",
            "Guid": [{"id": "tvdb://411959"}],
        },
    }
    token = "plex-hook-secret-with-at-least-32-bytes"
    with TestClient(app) as client:
        response = client.post(f"/private/plex/{token}", json=payload)
        assert response.json() == {"accepted": True}
        event = app.state.runtime.store.pending_media_events(int(time.time()) + 10)[0]
        assert event["media_type"] == "series"
        assert event["external_id"] == 411959
        assert event["show_title"] == "3 Body Problem"
        assert event["plex_url"] == "https://watch.plex.tv/show/3-body-problem"


def test_plex_webhook_maps_season_parent_fields(config: Config) -> None:
    app = create_app(config)
    payload = {
        "event": "library.new",
        "Metadata": {
            "type": "season",
            "ratingKey": "10538",
            "title": "Season 1",
            "index": 1,
            "parentRatingKey": "10537",
            "parentTitle": "3 Body Problem",
            "parentGuid": "tvdb://411959",
            "parentSlug": "3-body-problem",
        },
    }
    token = "plex-hook-secret-with-at-least-32-bytes"
    with TestClient(app) as client:
        response = client.post(f"/private/plex/{token}", json=payload)
        assert response.json() == {"accepted": True}
        event = app.state.runtime.store.pending_media_events(int(time.time()) + 10)[0]
        assert event["external_id"] == 411959
        assert event["parent_rating_key"] == "10537"
        assert event["show_title"] == "3 Body Problem"
        assert event["season_number"] == 1
        assert event["plex_url"] == "https://watch.plex.tv/show/3-body-problem/season/1"


def test_plex_webhook_links_an_episode_to_the_mobile_app_route(config: Config) -> None:
    app = create_app(config)
    payload = {
        "event": "library.new",
        "Metadata": {
            "type": "episode",
            "ratingKey": "10539",
            "title": "Countdown",
            "index": 2,
            "parentIndex": 1,
            "grandparentRatingKey": "10537",
            "grandparentTitle": "3 Body Problem",
            "grandparentGuid": "tvdb://411959",
            "grandparentSlug": "3-body-problem",
        },
    }
    token = "plex-hook-secret-with-at-least-32-bytes"
    with TestClient(app) as client:
        response = client.post(f"/private/plex/{token}", json=payload)
        assert response.json() == {"accepted": True}
        event = app.state.runtime.store.pending_media_events(int(time.time()) + 10)[0]
        # watch.plex.tv, because only that form opens the Plex app.
        assert event["plex_url"] == ("https://watch.plex.tv/show/3-body-problem/season/1/episode/2")


def test_rejects_oversized_request_before_parsing(config: Config) -> None:
    app = create_app(config)
    with TestClient(app) as client:
        response = client.post(
            "/plex?token=plex-hook-secret-with-at-least-32-bytes",
            content=b"{}",
            headers={"Content-Length": str(5 * 1024 * 1024)},
        )
        assert response.status_code == 413


def test_rejects_oversized_stream_without_content_length(config: Config) -> None:
    app = create_app(config)
    chunks = (b"x" * 1024 * 1024 for _ in range(5))
    with TestClient(app) as client:
        response = client.post(
            "/plex?token=plex-hook-secret-with-at-least-32-bytes",
            content=chunks,
            headers={"Content-Type": "application/json"},
        )
        assert response.status_code == 413


def test_blocked_actor_is_recorded_with_identity(config: Config) -> None:
    app = create_app(config)
    with TestClient(app) as client:
        response = client.post(
            "/api/actors",
            headers=_headers(),
            json={"actor": _actor(7777, username="blocked-person"), "blocked": False},
        )
        assert response.json()["role"] == "blocked"
        user = next(item for item in app.state.runtime.store.users({}) if item["user_id"] == 7777)
        assert user["username"] == "blocked-person"
        assert user["last_blocked"] is not None


async def test_notifications_group_bulk_season_and_reach_admin_and_requester(
    config: Config,
) -> None:
    app = create_app(config)
    sent: list[tuple[int, str, str]] = []
    with TestClient(app):
        runtime = app.state.runtime
        # Flushing a series batch consults the Sonarr queue; stub it so the
        # test does not reach for a real upstream.
        fake = _idle_queue()
        _season_library(fake, total=2, files=2)
        runtime.notifications.upstream = fake
        runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1,),
            title="3 Body Problem",
            year=2024,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        observed = int(time.time()) - 10
        for episode in (1, 2):
            runtime.store.add_media_event(
                event_key=f"episode:{episode}",
                media_type="series",
                external_id=411959,
                rating_key=str(episode),
                title=f"Episode {episode}",
                show_title="3 Body Problem",
                season_number=1,
                episode_number=episode,
                plex_url=f"https://app.plex.tv/{episode}",
                observed_at=observed,
            )

        async def capture(chat_id: int, text: str, url: str) -> None:
            sent.append((chat_id, text, url))

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()
        assert {item[0] for item in sent} == {1001, 9001}
        assert all("Season 1 (2 episodes)" in item[1] for item in sent)
        assert len(sent) == 2
        await runtime.notifications.flush()
        assert len(sent) == 2


async def test_single_episode_notifies_all_matching_requesters_not_unrelated_admin(
    config: Config,
) -> None:
    app = create_app(config)
    sent: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        fake = _idle_queue()
        _season_library(fake, files=3)
        fake.responses["sonarr_get_series_by_id"]["status"] = "continuing"
        for episode in fake.responses["sonarr_get_episodes"]["data"][3:]:
            episode["airDateUtc"] = "2099-01-01T00:00:00Z"
        runtime.notifications.upstream = fake
        runtime.policy.set_allowed(2002, allowed=True)
        runtime.policy.set_allowed(3003, allowed=True)
        for user_id, season in ((1001, 1), (2002, 1), (3003, 2)):
            runtime.store.record_request(
                media_type="series",
                external_id=411959,
                seasons=(season,),
                title="3 Body Problem",
                year=2024,
                actor=Actor(user_id=user_id, chat_id=user_id),
            )
        runtime.store.add_media_event(
            event_key="episode:single",
            media_type="series",
            external_id=411959,
            rating_key="single",
            title="Episode 3",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=3,
            plex_url="https://watch.plex.tv/show/3-body-problem/season/1/episode/3",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            assert "S01E03" in _text
            assert "Season complete" not in _text
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()

    assert set(sent) == {1001, 2002}
    assert 9001 not in sent
    assert 3003 not in sent


async def test_plex_episode_listing_reads_a_season_through_its_children(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Plex 1.43 lists no leaves for a season key, although its episodes have files."""

    monkeypatch.setattr(
        "media_gateway.upstream.read_dotenv",
        lambda *_args: {"PLEX_URL": "http://plex:32400", "PLEX_API_KEY": "test-token"},
    )
    paths: list[str] = []

    def respond(request: httpx.Request) -> httpx.Response:
        paths.append(request.url.path)
        if request.url.path.endswith("/allLeaves"):
            return httpx.Response(200, json={"MediaContainer": {"size": 0, "totalSize": 0}})
        rows = [{"ratingKey": "7", "type": "episode", "index": 1, "parentIndex": 1, "Media": [{}]}]
        return httpx.Response(200, json={"MediaContainer": {"size": 1, "Metadata": rows}})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        "media_gateway.upstream.httpx.AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    upstream = Upstream(config.upstream_url, config.upstream_token_file)
    assert [row["ratingKey"] for row in await upstream.plex_episodes("55")] == ["7"]
    assert paths == ["/library/metadata/55/allLeaves", "/library/metadata/55/children"]


@pytest.mark.parametrize("incomplete", [False, True])
async def test_plex_episode_listing_reads_all_pages(
    config: Config, monkeypatch: pytest.MonkeyPatch, incomplete: bool
) -> None:
    monkeypatch.setattr(
        "media_gateway.upstream.read_dotenv",
        lambda *_args: {"PLEX_URL": "http://plex:32400", "PLEX_API_KEY": "test-token"},
    )
    starts: list[int] = []

    def respond(request: httpx.Request) -> httpx.Response:
        assert request.headers["X-Plex-Token"] == "test-token"
        assert "test-token" not in str(request.url)
        assert request.url.path == "/library/metadata/123/allLeaves"
        start = int(request.url.params["X-Plex-Container-Start"])
        starts.append(start)
        rows = [{"ratingKey": str(start + 1), "type": "episode"}]
        if incomplete and start == 1:
            rows = []
        return httpx.Response(200, json={"MediaContainer": {"Metadata": rows, "totalSize": 2}})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        "media_gateway.upstream.httpx.AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(respond), **kwargs),
    )
    upstream = Upstream(config.upstream_url, config.upstream_token_file)
    if incomplete:
        with pytest.raises(UpstreamError, match="Plex episodes are unavailable"):
            await upstream.plex_episodes("123")
    else:
        assert [row["ratingKey"] for row in await upstream.plex_episodes("123")] == ["1", "2"]
    assert starts == [0, 1]


async def test_single_episode_notifies_admin_who_requested_that_season(config: Config) -> None:
    app = create_app(config)
    sent: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        fake = _idle_queue()
        _season_library(fake, files=4, airing=True)
        runtime.notifications.upstream = fake
        for user_id in (1001, 9001):
            runtime.store.record_request(
                media_type="series",
                external_id=411959,
                seasons=(1,),
                title="3 Body Problem",
                year=2024,
                actor=Actor(user_id=user_id, chat_id=user_id),
            )
        runtime.store.add_media_event(
            event_key="episode:admin-request",
            media_type="series",
            external_id=411959,
            rating_key="admin-request",
            title="Episode 4",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=4,
            plex_url="https://watch.plex.tv/show/3-body-problem/season/1/episode/4",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()

    assert set(sent) == {1001, 9001}


async def test_same_chat_requested_by_multiple_users_receives_one_episode(config: Config) -> None:
    app = create_app(config)
    sent: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        fake = _idle_queue()
        _season_library(fake, files=5, airing=True)
        runtime.notifications.upstream = fake
        runtime.policy.set_allowed(2002, allowed=True)
        for user_id in (1001, 2002):
            runtime.store.record_request(
                media_type="series",
                external_id=411959,
                seasons=(1,),
                title="3 Body Problem",
                year=2024,
                actor=Actor(user_id=user_id, chat_id=-10001),
            )
        runtime.store.add_media_event(
            event_key="episode:shared-chat",
            media_type="series",
            external_id=411959,
            rating_key="shared-chat",
            title="Episode 5",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=5,
            plex_url="https://watch.plex.tv/show/3-body-problem/season/1/episode/5",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()

    assert sent == [-10001]


async def test_revoked_series_requester_is_excluded_without_hiding_other_requesters(
    config: Config,
) -> None:
    app = create_app(config)
    sent: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        fake = _idle_queue()
        _season_library(fake, files=7, airing=True)
        runtime.notifications.upstream = fake
        runtime.policy.set_allowed(2002, allowed=True)
        for user_id in (1001, 2002):
            runtime.store.record_request(
                media_type="series",
                external_id=411959,
                seasons=(1,),
                title="3 Body Problem",
                year=2024,
                actor=Actor(user_id=user_id, chat_id=user_id),
            )
        runtime.policy.set_allowed(2002, allowed=False)
        runtime.store.add_media_event(
            event_key="episode:revoked-requester",
            media_type="series",
            external_id=411959,
            rating_key="revoked-requester",
            title="Episode 7",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=7,
            plex_url="https://watch.plex.tv/show/3-body-problem/season/1/episode/7",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()

    assert sent == [1001]


async def test_unrequested_single_episode_is_ignored_once(config: Config) -> None:
    app = create_app(config)
    fake = _idle_queue()
    _season_library(fake, total=10, files=8)
    fake.responses["sonarr_get_episodes"]["data"][-1]["airDateUtc"] = "2099-01-01T00:00:00Z"
    fake.responses["sonarr_search_series"] = {
        "data": [{"id": 17, "tvdbId": 411959, "title": "3 Body Problem"}]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "data": {
            "id": 17,
            "seasons": [
                {
                    "seasonNumber": 1,
                    "statistics": {
                        "episodeFileCount": 8,
                        "episodeCount": 8,
                        "totalEpisodeCount": 10,
                        "nextAiring": "2026-09-11T01:00:00Z",
                    },
                }
            ],
        }
    }
    sent: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        runtime.notifications.upstream = fake
        runtime.store.add_media_event(
            event_key="episode:unrequested",
            media_type="series",
            external_id=411959,
            rating_key="unrequested",
            title="Episode 8",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=8,
            plex_url="https://watch.plex.tv/show/3-body-problem/season/1/episode/8",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()
        await runtime.notifications.flush()

        assert runtime.store.pending_media_events(int(time.time()) + 10) == []

    assert sent == []


async def test_unrequested_finale_notifies_admin_that_the_season_is_complete(
    config: Config,
) -> None:
    app = create_app(config)
    fake = _idle_queue()
    _season_library(fake)
    for episode in fake.responses["sonarr_get_episodes"]["data"]:
        episode["seasonNumber"] = 3
        episode["finaleType"] = "season" if episode["episodeNumber"] == 10 else None
    for episode in fake.responses["plex_episodes"]:
        episode["parentIndex"] = 3
    fake.responses["sonarr_search_series"] = {
        "data": [{"id": 17, "tvdbId": 403245, "title": "Silo"}]
    }
    fake.responses["sonarr_get_series_by_id"] = {
        "data": {
            "id": 17,
            "seasons": [
                {
                    "seasonNumber": 3,
                    "statistics": {
                        "episodeFileCount": 10,
                        "episodeCount": 10,
                        "totalEpisodeCount": 10,
                    },
                }
            ],
        }
    }
    sent: list[tuple[int, str]] = []
    with TestClient(app):
        runtime = app.state.runtime
        runtime.notifications.upstream = fake
        runtime.store.add_media_event(
            event_key="episode:silo-finale",
            media_type="series",
            external_id=403245,
            rating_key="silo-finale",
            title="Troy",
            show_title="Silo",
            season_number=3,
            episode_number=10,
            plex_url="https://watch.plex.tv/show/silo/season/3/episode/10",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, text: str, _url: str) -> None:
            sent.append((chat_id, text))

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()
        await runtime.notifications.flush()

        assert runtime.store.pending_media_events(int(time.time()) + 10) == []

    assert len(sent) == 1
    assert sent[0][0] == 9001
    assert "Season complete in Plex" in sent[0][1]
    assert "Silo · Season 3 (10 episodes)" in sent[0][1]
    assert "Finale:" not in sent[0][1]


async def test_multiple_movie_requesters_and_admin_are_all_notified(config: Config) -> None:
    app = create_app(config)
    sent: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        runtime.policy.set_allowed(2002, allowed=True)
        for user_id in (1001, 2002):
            runtime.store.record_request(
                media_type="movie",
                external_id=999,
                seasons=(),
                title="Shared Movie",
                year=2026,
                actor=Actor(user_id=user_id, chat_id=user_id),
            )
        runtime.store.add_media_event(
            event_key="movie:shared",
            media_type="movie",
            external_id=999,
            rating_key="shared",
            title="Shared Movie",
            show_title=None,
            season_number=None,
            episode_number=None,
            plex_url="https://watch.plex.tv/movie/shared-movie",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()

        assert runtime.store.requests_for(1001)[0]["state"] == "available"
        assert runtime.store.requests_for(2002)[0]["state"] == "available"

    assert set(sent) == {1001, 2002, 9001}


@pytest.mark.parametrize("webhook_has_tmdb", [True, False])
async def test_movie_reindex_does_not_renotify_but_new_requests_do(
    config: Config, webhook_has_tmdb: bool
) -> None:
    app = create_app(config)
    sent: list[tuple[int, str]] = []
    with TestClient(app):
        runtime = app.state.runtime
        upstream = FakeUpstream()
        upstream.responses["plex_get_metadata"] = {"Guid": [{"id": "tmdb://1275779"}]}
        runtime.notifications.upstream = upstream

        async def capture(chat_id: int, _text: str, url: str) -> None:
            sent.append((chat_id, url))

        runtime.notifications._send = capture  # type: ignore[method-assign]

        async def observe(rating_key: str) -> None:
            metadata: dict[str, Any] = {
                "type": "movie",
                "ratingKey": rating_key,
                "title": "Disclosure Day",
            }
            if webhook_has_tmdb:
                metadata["Guid"] = [{"id": "tmdb://1275779"}]
            else:
                upstream.responses["plex_get_metadata"] = {}
            before = list(sent)
            assert await runtime.notifications.observe_plex(
                {"event": "library.new", "Metadata": metadata}
            )
            await runtime.notifications.flush()
            if not webhook_has_tmdb:
                assert sent == before  # Do not guess while identity is missing.
                assert runtime.store.pending_media_events(int(time.time()))
                upstream.responses["plex_get_metadata"] = {"Guid": [{"id": "tmdb://1275779"}]}
                await runtime.notifications.flush()

        await observe("9369")
        assert len(sent) == 1
        assert sent[0][0] == 9001
        await observe("12259")
        assert len(sent) == 1
        # Retiring operational history must not make an old movie new again.
        runtime.store.prune(now=int(time.time()) + 61 * 86400)
        await observe("13000")
        assert len(sent) == 1

        # An admin who explicitly requests it again, and other requesters,
        # must still get their own availability message, with the new link.
        runtime.policy.set_allowed(2002, allowed=True)
        for user_id in (9001, 1001, 2002):
            runtime.store.record_request(
                media_type="movie",
                external_id=1275779,
                seasons=(),
                title="Disclosure Day",
                year=2026,
                actor=Actor(user_id=user_id, chat_id=user_id),
            )
        await observe("14000")
        assert sorted(chat for chat, _url in sent[1:]) == [1001, 2002, 9001]
        assert all("14000" in url for _chat, url in sent[1:])
        assert all(
            runtime.store.requests_for(user)[0]["state"] == "available"
            for user in (9001, 1001, 2002)
        )
        await observe("15000")
        assert len(sent) == 4


async def test_movie_reindex_preserves_partial_delivery_after_history_cleanup(
    config: Config,
) -> None:
    app = create_app(config)
    sent: list[int] = []
    blocked = True
    with TestClient(app):
        runtime = app.state.runtime
        runtime.notifications.upstream = FakeUpstream()
        runtime.policy.set_allowed(2002, allowed=True)
        for user_id in (1001, 2002):
            runtime.store.record_request(
                media_type="movie",
                external_id=123,
                seasons=(),
                title="Movie",
                year=2026,
                actor=Actor(user_id=user_id, chat_id=user_id),
            )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            if chat_id == 2002 and blocked:
                raise RuntimeError("temporary failure")
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        for key in ("old", "new"):
            await runtime.notifications.observe_plex(
                {
                    "event": "library.new",
                    "Metadata": {
                        "type": "movie",
                        "ratingKey": key,
                        "title": "Movie",
                        "Guid": [{"id": "tmdb://123"}],
                    },
                }
            )
            await runtime.notifications.flush()
            if key == "old":
                assert set(sent) == {1001, 9001}
                assert runtime.store.requests_for(1001)[0]["state"] == "requested"
                runtime.store.prune(now=int(time.time()) + 61 * 86400)
                blocked = False
        assert sorted(sent) == [1001, 2002, 9001]
        assert runtime.store.requests_for(1001)[0]["state"] == "available"
        assert runtime.store.requests_for(2002)[0]["state"] == "available"


@pytest.mark.parametrize("change", ["requester", "destination", "attempt"])
async def test_movie_request_change_during_delivery_keeps_event_pending(
    config: Config, change: str
) -> None:
    app = create_app(config)
    sent: list[int] = []
    changed = False
    with TestClient(app):
        runtime = app.state.runtime
        runtime.notifications.upstream = FakeUpstream()
        runtime.policy.set_allowed(2002, allowed=True)
        runtime.store.record_request(
            media_type="movie",
            external_id=999,
            seasons=(),
            title="Shared Movie",
            year=2026,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        runtime.store.add_media_event(
            event_key="movie:concurrent",
            media_type="movie",
            external_id=999,
            rating_key="concurrent",
            title="Shared Movie",
            show_title=None,
            season_number=None,
            episode_number=None,
            plex_url="https://watch.plex.tv/movie/shared-movie",
            observed_at=int(time.time()) - 10,
        )
        user_id = 2002 if change == "requester" else 1001
        new_chat = -10001 if change == "destination" else user_id

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            nonlocal changed
            sent.append(chat_id)
            if not changed:
                changed = True
                runtime.store.record_request(
                    media_type="movie",
                    external_id=999,
                    seasons=(),
                    title="Shared Movie",
                    year=2026,
                    actor=Actor(user_id=user_id, chat_id=new_chat),
                )

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()

        assert set(sent) == {1001, 9001}
        assert runtime.store.requests_for(user_id)[0]["state"] == "requested"
        assert runtime.store.pending_media_events(int(time.time()))
        await runtime.notifications.flush()

        assert runtime.store.requests_for(user_id)[0]["state"] == "available"
        assert runtime.store.pending_media_events(int(time.time())) == []
        assert set(sent) == {1001, 9001, new_chat}
        assert len(sent) == len(set(sent))
        assert runtime.store.delivered(["movie:concurrent"], new_chat)


async def test_partial_requester_delivery_retries_only_undelivered_chats(config: Config) -> None:
    app = create_app(config)
    attempts: dict[int, int] = {}
    successes: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        fake = _idle_queue()
        _season_library(fake, files=6, airing=True)
        runtime.notifications.upstream = fake
        runtime.policy.set_allowed(2002, allowed=True)
        for user_id in (1001, 2002):
            runtime.store.record_request(
                media_type="series",
                external_id=411959,
                seasons=(1,),
                title="3 Body Problem",
                year=2024,
                actor=Actor(user_id=user_id, chat_id=user_id),
            )
        runtime.store.add_media_event(
            event_key="episode:retry-requesters",
            media_type="series",
            external_id=411959,
            rating_key="retry-requesters",
            title="Episode 6",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=6,
            plex_url="https://watch.plex.tv/show/3-body-problem/season/1/episode/6",
            observed_at=int(time.time()) - 10,
        )

        async def flaky(chat_id: int, _text: str, _url: str) -> None:
            attempts[chat_id] = attempts.get(chat_id, 0) + 1
            if chat_id == 2002 and attempts[chat_id] == 1:
                raise RuntimeError("temporary Telegram failure")
            successes.append(chat_id)

        runtime.notifications._send = flaky  # type: ignore[method-assign]
        await runtime.notifications.flush()
        assert successes == [1001]
        runtime.notifications._retry_state = {
            key: (attempts, 0)
            for key, (attempts, _deadline) in runtime.notifications._retry_state.items()
        }
        await runtime.notifications.flush()
        await runtime.notifications.flush()

        assert runtime.store.pending_media_events(int(time.time()) + 10) == []

    assert successes.count(1001) == 1
    assert successes.count(2002) == 1
    assert attempts[2002] == 2


async def test_permanent_telegram_failure_does_not_starve_other_recipients(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(config)
    attempts: list[int] = []

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, url: str, *, json: dict[str, Any]) -> httpx.Response:
            chat_id = int(json["chat_id"])
            attempts.append(chat_id)
            return httpx.Response(
                403 if chat_id == 2002 else 200,
                request=httpx.Request("POST", url),
            )

    monkeypatch.setattr("media_gateway.notifications.httpx.AsyncClient", lambda **_kwargs: Client())
    with TestClient(app):
        runtime = app.state.runtime
        fake = _idle_queue()
        _season_library(fake, files=1, airing=True)
        runtime.notifications.upstream = fake
        runtime.policy.set_allowed(2002, allowed=True)
        for user_id in (1001, 2002):
            runtime.store.record_request(
                media_type="series",
                external_id=411959,
                seasons=(1,),
                title="3 Body Problem",
                year=2024,
                actor=Actor(user_id=user_id, chat_id=user_id),
            )
        runtime.store.add_media_event(
            event_key="episode:terminal-recipient",
            media_type="series",
            external_id=411959,
            rating_key="terminal-recipient",
            title="Episode 1",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=1,
            plex_url="https://watch.plex.tv/show/3-body-problem/season/1/episode/1",
            observed_at=int(time.time()) - 10,
        )

        await runtime.notifications.flush()
        await runtime.notifications.flush()

        assert runtime.store.pending_media_events(int(time.time()) + 10) == []

    assert attempts.count(1001) == 1
    assert attempts.count(2002) == 1


async def test_telegram_auth_failure_keeps_delivery_pending(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(config)

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, url: str, **_kwargs: object) -> httpx.Response:
            return httpx.Response(401, request=httpx.Request("POST", url))

    monkeypatch.setattr("media_gateway.notifications.httpx.AsyncClient", lambda **_kwargs: Client())
    with TestClient(app):
        runtime = app.state.runtime
        fake = _idle_queue()
        _season_library(fake, files=1, airing=True)
        runtime.notifications.upstream = fake
        runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1,),
            title="3 Body Problem",
            year=2024,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        runtime.store.add_media_event(
            event_key="episode:auth-failure",
            media_type="series",
            external_id=411959,
            rating_key="auth-failure",
            title="Episode 1",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=1,
            plex_url="https://watch.plex.tv/show/3-body-problem/season/1/episode/1",
            observed_at=int(time.time()) - 10,
        )

        await runtime.notifications.flush()

        pending = runtime.store.pending_media_events(int(time.time()) + 10)
        assert [event["event_key"] for event in pending] == ["episode:auth-failure"]
        assert runtime.notifications._retry_state


async def test_available_series_request_still_gets_weekly_episodes(config: Config) -> None:
    app = create_app(config)
    sent: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        fake = _idle_queue()
        _season_library(fake, files=1, airing=True)
        runtime.notifications.upstream = fake
        request_id = runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1,),
            title="3 Body Problem",
            year=2024,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        runtime.store.complete_request(request_id, "available", generation=1)
        runtime.store.add_media_event(
            event_key="episode:after-fulfillment",
            media_type="series",
            external_id=411959,
            rating_key="after-fulfillment",
            title="Episode 1",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=1,
            plex_url="https://watch.plex.tv/show/3-body-problem/season/1/episode/1",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()

    assert sent == [1001]


async def test_selected_held_season_and_new_completion_fulfill_series(config: Config) -> None:
    app = create_app(config)
    sent: list[int] = []
    unavailable = True
    with TestClient(app):
        runtime = app.state.runtime
        fake = _idle_queue()
        fake.responses["sonarr_search_series"] = {"data": [{"id": 4, "tvdbId": 411959}]}
        fake.responses["sonarr_get_series_by_id"] = {
            "id": 4,
            "status": "ended",
            "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}],
        }

        def episodes(args: dict[str, Any]) -> dict[str, Any]:
            if unavailable and args["seasonNumber"] == 1:
                raise RuntimeError("temporary Sonarr failure")
            return {"data": _episodes(int(args["seasonNumber"]), 1, 1)}

        fake.responses["sonarr_get_episodes"] = episodes
        fake.responses["plex_episodes"] = [
            {
                "type": "episode",
                "ratingKey": f"{season}001",
                "parentIndex": season,
                "index": 1,
                "Media": [{"Part": [{"id": season}]}],
            }
            for season in (1, 2)
        ]
        runtime.notifications.upstream = fake
        request_id = runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1, 2),
            title="3 Body Problem",
            year=2024,
            actor=Actor(user_id=1001, chat_id=1001),
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        event = {
            "event_key": "episode:s2-finale",
            "media_type": "series",
            "external_id": 411959,
            "rating_key": "s2-finale",
            "title": "Finale",
            "show_title": "3 Body Problem",
            "season_number": 2,
            "episode_number": 1,
            "parent_rating_key": "show:411959",
            "plex_url": "https://watch.plex.tv/show/3-body-problem/season/2/episode/1",
            "completed_season_size": 1,
            "season_import_id": "same-import",
        }
        runtime.store.add_media_event(
            event_key="episode:s2-finale",
            media_type="series",
            external_id=411959,
            rating_key="s2-finale",
            title="Finale",
            show_title="3 Body Problem",
            season_number=2,
            episode_number=1,
            parent_rating_key="show:411959",
            plex_url=str(event["plex_url"]),
            observed_at=int(time.time()) - 10,
        )
        await runtime.notifications._deliver_batch([event])

        partial = runtime.store.request_intent(request_id)
        assert partial is not None
        assert partial["state"] == "requested"
        assert partial["fulfilled_seasons"] == [2]
        assert runtime.store.pending_media_events(int(time.time()) + 10)

        unavailable = False
        await runtime.notifications._deliver_batch([event])

        intent = runtime.store.request_intent(request_id)
        assert intent is not None
        assert intent["state"] == "available"
        assert intent["fulfilled_seasons"] == [1, 2]
        assert runtime.store.pending_media_events(int(time.time()) + 10) == []

    assert set(sent) == {1001, 9001}
    assert len(sent) == 2


async def test_ongoing_selected_season_does_not_hold_current_credit(config: Config) -> None:
    app = create_app(config)
    with TestClient(app):
        runtime = app.state.runtime
        fake = FakeUpstream()
        fake.responses["sonarr_search_series"] = {"data": [{"id": 4, "tvdbId": 411959}]}
        fake.responses["sonarr_get_series_by_id"] = {
            "id": 4,
            "status": "continuing",
            "seasons": [{"seasonNumber": 1}, {"seasonNumber": 2}],
        }
        fake.responses["sonarr_get_episodes"] = {"data": _episodes(1, 1, 1, total=2)}
        runtime.notifications.upstream = fake
        request_id = runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1, 2),
            title="3 Body Problem",
            year=2024,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        cycles = runtime.store.request_cycles(
            media_type="series", external_id=411959, season_number=2
        )

        verified, pending = await runtime.notifications._verified_selected_seasons(
            {
                "external_id": 411959,
                "season_number": 2,
                "parent_rating_key": "show:411959",
            },
            cycles,
        )
        runtime.store.mark_series_seasons_available(cycles, verified)

        intent = runtime.store.request_intent(request_id)
        assert pending is False
        assert intent is not None
        assert intent["state"] == "requested"
        assert intent["fulfilled_seasons"] == [2]


async def test_stale_notification_cycle_cannot_fulfill_new_request(config: Config) -> None:
    app = create_app(config)
    sent: list[int] = []
    actor = Actor(user_id=1001, chat_id=1001)
    with TestClient(app):
        runtime = app.state.runtime
        request_id = runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1,),
            title="3 Body Problem",
            year=2024,
            actor=actor,
        )
        stale = runtime.store.request_cycles(
            media_type="series", external_id=411959, season_number=1
        )
        runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1,),
            title="3 Body Problem",
            year=2024,
            actor=actor,
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        batch = [
            {
                "event_key": "episode:stale",
                "media_type": "series",
                "external_id": 411959,
                "rating_key": "stale",
                "title": "Finale",
                "show_title": "3 Body Problem",
                "season_number": 1,
                "episode_number": 1,
                "parent_rating_key": "show:411959",
                "plex_url": "https://watch.plex.tv/show/3-body-problem/season/1/episode/1",
                "completed_season_size": 1,
                "season_import_id": "same-import",
            }
        ]
        await runtime.notifications._deliver_batch(batch, request_cycles=stale)

        intent = runtime.store.request_intent(request_id)
        assert intent is not None
        assert intent["generation"] == 2
        assert intent["state"] == "requested"
        assert intent["fulfilled_seasons"] == []
        assert sent == []

        fresh = runtime.store.request_cycles(
            media_type="series", external_id=411959, season_number=1
        )
        await runtime.notifications._deliver_batch(batch, request_cycles=fresh)
        intent = runtime.store.request_intent(request_id)
        assert intent is not None
        assert intent["state"] == "available"
        assert intent["fulfilled_seasons"] == [1]

    assert set(sent) == {1001, 9001}


async def test_same_second_rerequest_gets_fresh_completion_receipt(config: Config) -> None:
    app = create_app(config)
    sent: list[int] = []
    actor = Actor(user_id=1001, chat_id=1001)
    with TestClient(app):
        runtime = app.state.runtime

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]

        def batch(event_key: str) -> list[dict[str, Any]]:
            return [
                {
                    "event_key": event_key,
                    "media_type": "series",
                    "external_id": 411959,
                    "rating_key": event_key,
                    "title": "Finale",
                    "show_title": "3 Body Problem",
                    "season_number": 1,
                    "episode_number": 1,
                    "parent_rating_key": "show:411959",
                    "plex_url": "https://watch.plex.tv/show/3-body-problem/season/1/episode/1",
                    "completed_season_size": 1,
                    "season_import_id": "same-import",
                }
            ]

        runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1,),
            title="3 Body Problem",
            year=2024,
            actor=actor,
        )
        await runtime.notifications._deliver_batch(batch("episode:first-cycle"))
        request_id = runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1,),
            title="3 Body Problem",
            year=2024,
            actor=actor,
        )
        await runtime.notifications._deliver_batch(batch("episode:second-cycle"))
        intent = runtime.store.request_intent(request_id)
        assert intent is not None
        assert intent["generation"] == 2
        assert intent["fulfilled_seasons"] == [1]
        assert intent["state"] == "available"

    assert sent.count(1001) == 2
    assert sent.count(9001) == 1


async def test_show_season_and_episodes_coalesce_into_one_batch(config: Config) -> None:
    app = create_app(config)
    sent: list[tuple[int, str]] = []
    with TestClient(app):
        runtime = app.state.runtime
        fake = _idle_queue()
        _season_library(fake, total=2, files=2)
        runtime.notifications.upstream = fake
        runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1,),
            title="3 Body Problem",
            year=2024,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        observed = int(time.time()) - 10
        for values in (
            {
                "event_key": "show:10537",
                "external_id": None,
                "rating_key": "10537",
                "title": "3 Body Problem",
                "season_number": None,
                "episode_number": None,
                "parent_rating_key": None,
            },
            {
                "event_key": "season:10538",
                "external_id": 411959,
                "rating_key": "10538",
                "title": "Season 1",
                "season_number": 1,
                "episode_number": None,
                "parent_rating_key": "10537",
            },
            {
                "event_key": "episode:10539",
                "external_id": 411959,
                "rating_key": "10539",
                "title": "Episode 1",
                "season_number": 1,
                "episode_number": 1,
                "parent_rating_key": "10537",
            },
            {
                "event_key": "episode:10540",
                "external_id": 411959,
                "rating_key": "10540",
                "title": "Episode 2",
                "season_number": 1,
                "episode_number": 2,
                "parent_rating_key": "10537",
            },
        ):
            runtime.store.add_media_event(
                media_type="series",
                show_title="3 Body Problem",
                plex_url="https://watch.plex.tv/show/3-body-problem/season/1",
                observed_at=observed,
                **values,
            )

        async def capture(chat_id: int, text: str, _url: str) -> None:
            sent.append((chat_id, text))

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()

        assert runtime.store.pending_media_events(int(time.time()) + 10) == []

    assert {chat_id for chat_id, _text in sent} == {1001, 9001}
    assert len(sent) == 2
    assert all("Season 1 (2 episodes)" in text for _chat_id, text in sent)


async def test_automatic_plex_addition_notifies_admin_without_request(config: Config) -> None:
    app = create_app(config)
    sent: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        runtime.store.add_media_event(
            event_key="movie:99",
            media_type="movie",
            external_id=999,
            rating_key="99",
            title="Automatic Import",
            show_title=None,
            season_number=None,
            episode_number=None,
            plex_url="https://app.plex.tv/99",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()
        assert sent == [9001]


async def test_a_stale_pending_arrival_is_not_checked_or_announced(config: Config) -> None:
    app = create_app(config)
    sent: list[str] = []
    with TestClient(app):
        runtime = app.state.runtime
        fake = FakeUpstream()
        runtime.notifications.upstream = fake
        for key, age in (("movie:1", PENDING_EVENT_SECONDS + 3600), ("movie:2", 10)):
            runtime.store.add_media_event(
                event_key=key,
                media_type="movie",
                external_id=int(key[-1]),
                rating_key=key[-1],
                title=f"Movie {key[-1]}",
                show_title=None,
                season_number=None,
                episode_number=None,
                plex_url="https://app.plex.tv/" + key[-1],
                observed_at=int(time.time()) - age,
            )

        async def capture(_chat_id: int, text: str, _url: str) -> None:
            sent.append(text)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()

        assert len(sent) == 1 and "Movie 2" in sent[0]
        # The stale arrival caused no provider call and keeps its row for the dashboard.
        assert all("tmdb:1" not in json.dumps(call) for call in fake.calls)
        assert [e["event_key"] for e in runtime.store.pending_media_events(int(time.time()))] == [
            "movie:1"
        ]


async def test_notifications_filter_revoked_requesters_but_preserve_allowed_chat(
    config: Config,
) -> None:
    app = create_app(config)
    sent: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        # Flushing a series batch consults the Sonarr queue; stub it so the
        # test does not reach for a real upstream.
        runtime.notifications.upstream = _idle_queue()
        runtime.store.record_request(
            media_type="movie",
            external_id=100,
            seasons=(),
            title="Allowed",
            year=2026,
            actor=Actor(user_id=1001, chat_id=-10001),
        )
        runtime.store.record_request(
            media_type="movie",
            external_id=200,
            seasons=(),
            title="Revoked",
            year=2026,
            actor=Actor(user_id=2002, chat_id=2002),
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        for external_id, title in ((100, "Allowed"), (200, "Revoked")):
            runtime.store.add_media_event(
                event_key=f"movie:{external_id}",
                media_type="movie",
                external_id=external_id,
                rating_key=str(external_id),
                title=title,
                show_title=None,
                season_number=None,
                episode_number=None,
                plex_url=f"https://app.plex.tv/{external_id}",
                observed_at=int(time.time()) - 10,
            )

        await runtime.notifications.flush()

        assert sent.count(9001) == 2
        assert -10001 in sent
        assert 2002 not in sent


async def test_episode_enrichment_retries_before_requester_notification(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    _season_library(fake, files=1, airing=True)
    attempts = 0

    def metadata(_arguments: dict[str, Any]) -> dict[str, Any]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("temporary Plex lookup failure")
        return {"MediaContainer": {"Metadata": [{"Guid": [{"id": "tvdb://411959"}]}]}}

    fake.responses["plex_get_metadata"] = metadata
    sent: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        runtime.notifications.upstream = fake
        runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1,),
            title="3 Body Problem",
            year=2024,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        runtime.store.add_media_event(
            event_key="episode:retry",
            media_type="series",
            external_id=None,
            rating_key="100",
            title="Episode 1",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=1,
            parent_rating_key="50",
            plex_url="https://app.plex.tv/100",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()
        assert sent == []
        await runtime.notifications.flush()
        assert sent == []  # Identity is persisted; request generation is captured next pass.
        await runtime.notifications.flush()
        assert sent == [1001]


async def test_new_show_webhook_reaches_admin_and_requester(config: Config) -> None:
    app = create_app(config)
    sent: list[tuple[int, str]] = []
    with TestClient(app):
        runtime = app.state.runtime
        # Flushing a series batch consults the Sonarr queue; stub it so the
        # test does not reach for a real upstream.
        fake = _idle_queue()
        _season_library(fake, files=1)
        runtime.notifications.upstream = fake
        runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1,),
            title="3 Body Problem",
            year=2024,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        runtime.store.add_media_event(
            event_key="show:10537",
            media_type="series",
            external_id=411959,
            rating_key="10537",
            title="3 Body Problem",
            show_title="3 Body Problem",
            season_number=None,
            episode_number=None,
            plex_url="https://app.plex.tv/show",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, text: str, _url: str) -> None:
            sent.append((chat_id, text))

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()
        assert sent == []  # A show container with only episode 1 is not a season.
        fake.responses["sonarr_search_series"] = {"data": []}
        await runtime.notifications.flush()
        assert sent == []  # An empty lookup cannot establish readiness.
        _season_library(fake, files=1)
        fake.responses["sonarr_get_series_by_id"]["seasons"] = []
        await runtime.notifications.flush()
        assert sent == []  # Missing season metadata must also be retried.
        _season_library(fake, files=5)
        await runtime.notifications.flush()
        assert sent == []  # A quiet queue and half a season still aren't readiness.
        _season_library(fake, files=10)
        fake.responses["plex_episodes"] = fake.responses["plex_episodes"][:5]
        await runtime.notifications.flush()
        assert sent == []  # Sonarr imported everything; Plex is still scanning.
        _season_library(fake, files=10)
        await runtime.notifications.flush()
        assert {item[0] for item in sent} == {1001, 9001}
        assert all("Season complete in Plex" in item[1] for item in sent)
        assert all("Season 1 (10 episodes)" in item[1] for item in sent)
        await runtime.notifications.flush()
        assert len(sent) == 2
        runtime.store.add_media_event(
            event_key="episode:10540",
            media_type="series",
            external_id=411959,
            rating_key="10540",
            title="Episode 2",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=2,
            plex_url="https://app.plex.tv/show",
            observed_at=int(time.time()) - 10,
        )
        await runtime.notifications.flush()
        assert len(sent) == 2  # Late individual webhooks do not repeat completion.
        for episode in fake.responses["plex_episodes"]:
            episode["ratingKey"] = str(int(episode["ratingKey"]) + 1000)
        runtime.store.add_media_event(
            event_key="episode:reimported-season",
            media_type="series",
            external_id=411959,
            rating_key="reimported-season",
            title="Episode 2",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=2,
            plex_url="https://app.plex.tv/show",
            observed_at=int(time.time()) - 10,
        )
        await runtime.notifications.flush()
        assert len(sent) == 4  # New Plex item identities name a new import generation.


async def test_show_container_waits_for_the_requested_season_without_another_webhook(
    config: Config,
) -> None:
    fake = _idle_queue()
    _season_library(fake, files=1)
    app = create_app(config)
    sent: list[tuple[int, str]] = []
    with TestClient(app):
        runtime = app.state.runtime
        runtime.notifications.upstream = fake
        runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(2,),
            title="3 Body Problem",
            year=2024,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        runtime.store.add_media_event(
            event_key="show:10537",
            media_type="series",
            external_id=411959,
            rating_key="10537",
            title="3 Body Problem",
            show_title="3 Body Problem",
            season_number=None,
            episode_number=None,
            plex_url="https://app.plex.tv/show",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, text: str, _url: str) -> None:
            sent.append((chat_id, text))

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()
        assert sent == []
        assert any(
            row["event_key"] == "show:10537"
            for row in runtime.store.pending_media_events(int(time.time()))
        )
        _season_library(fake, total=2, files=2)
        fake.responses["sonarr_get_series_by_id"]["seasons"] = [{"seasonNumber": 2}]
        for row in fake.responses["sonarr_get_episodes"]["data"]:
            row["seasonNumber"] = 2
        for row in fake.responses["plex_episodes"]:
            row["parentIndex"] = 2
            row["ratingKey"] = str(int(row["ratingKey"]) + 100)
        await runtime.notifications.flush()
        assert {chat for chat, _text in sent} == {1001, 9001}
        assert all(
            "Season complete in Plex" in text and "Season 2 (2 episodes)" in text
            for _, text in sent
        )
        await runtime.notifications.flush()
        assert len(sent) == 2


async def test_new_show_without_guid_enriches_from_its_own_rating_key(
    config: Config,
) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    _season_library(fake)
    episode_metadata = fake.responses["plex_get_metadata"]
    fake.responses["plex_get_metadata"] = lambda args: (
        {"MediaContainer": {"Metadata": {"Guid": [{"id": "tvdb://411959"}]}}}
        if args["ratingKey"] == "10537"
        else episode_metadata
    )
    sent: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        runtime.notifications.upstream = fake
        runtime.store.record_request(
            media_type="series",
            external_id=411959,
            seasons=(1,),
            title="3 Body Problem",
            year=2024,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        runtime.store.add_media_event(
            event_key="show:10537",
            media_type="series",
            external_id=None,
            rating_key="10537",
            title="3 Body Problem",
            show_title="3 Body Problem",
            season_number=None,
            episode_number=None,
            plex_url="https://app.plex.tv/show",
            observed_at=int(time.time()) - 10,
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()

        assert ("plex_get_metadata", {"ratingKey": "10537"}) in fake.calls
        assert set(sent) == {1001, 9001}


async def test_notification_enrichment_keeps_the_direct_server_link(config: Config) -> None:
    """Enrichment must not downgrade a server link to a catalogue page.

    It used to overwrite the stored link with a watch.plex.tv entry, which made
    the recipient choose a streaming service for a file already on the server.
    """

    app = create_app(config)
    with TestClient(app):
        runtime = app.state.runtime
        direct = (
            "https://app.plex.tv/desktop/#!/server/machine-123"
            "/details?key=%2Flibrary%2Fmetadata%2F19"
        )
        runtime.store.add_media_event(
            event_key="episode:19",
            media_type="series",
            external_id=81797,
            rating_key="19",
            title="Episode 19",
            show_title="One Piece",
            season_number=2,
            episode_number=19,
            plex_url=direct,
            observed_at=int(time.time()) - 10,
        )

        events = runtime.store.pending_media_events(int(time.time()) + 10)
        enriched = await runtime.notifications._enrich(events)

        assert enriched[0]["plex_url"] == direct
        assert runtime.store.pending_media_events(int(time.time()) + 10)[0]["plex_url"] == direct


async def test_notification_enrichment_upgrades_to_the_app_link(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A stored server-route link is replaced once the slug can be resolved.

    The server route opens the browser client, so an event that fell back to it
    is upgraded to the watch.plex.tv form as soon as the id is known.
    """

    app = create_app(config)
    with TestClient(app):
        runtime = app.state.runtime
        runtime.store.add_media_event(
            event_key="episode:19",
            media_type="series",
            external_id=81797,
            rating_key="19",
            title="Episode 19",
            show_title="One Piece",
            season_number=2,
            episode_number=19,
            plex_url=(
                "https://app.plex.tv/desktop/#!/server/machine-123"
                "/details?key=%2Flibrary%2Fmetadata%2F19"
            ),
            observed_at=int(time.time()) - 10,
        )

        async def lookup(**_values: Any) -> str:
            return "one-piece"

        monkeypatch.setattr(plex_watch, "lookup_slug", lookup)
        events = runtime.store.pending_media_events(int(time.time()) + 10)
        enriched = await runtime.notifications._enrich(events)

        expected = "https://watch.plex.tv/show/one-piece/season/2/episode/19"
        assert enriched[0]["plex_url"] == expected
        assert runtime.store.pending_media_events(int(time.time()) + 10)[0]["plex_url"] == expected


async def test_notification_enrichment_adds_one_public_poster_per_title(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_search_series"] = {
        "data": [
            {
                "tvdbId": 81797,
                "title": "One Piece",
                "remotePoster": "https://artworks.thetvdb.com/one-piece.jpg",
            }
        ]
    }
    with TestClient(app):
        runtime = app.state.runtime
        runtime.notifications.upstream = fake
        for episode in (19, 20):
            runtime.store.add_media_event(
                event_key=f"episode:{episode}",
                media_type="series",
                external_id=81797,
                rating_key=str(episode),
                title=f"Episode {episode}",
                show_title="One Piece",
                season_number=2,
                episode_number=episode,
                plex_url=f"https://watch.plex.tv/show/one-piece/season/2/episode/{episode}",
                observed_at=int(time.time()) - 10,
            )

        events = runtime.store.pending_media_events(int(time.time()) + 10)
        enriched = await runtime.notifications._enrich(events)

    assert {event["poster_url"] for event in enriched} == {
        "https://artworks.thetvdb.com/one-piece.jpg"
    }
    assert fake.calls.count(("sonarr_search_series", {"term": "tvdb:81797", "limit": 10})) == 1


async def test_availability_notification_sends_photo_caption_and_plex_button(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(config)
    sent: list[tuple[str, dict[str, Any]]] = []

    class Response:
        status_code = 200
        is_error = False

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, url: str, **values: Any) -> Response:
            sent.append((url.rsplit("/", 1)[-1], values["json"]))
            return Response()

    monkeypatch.setattr("media_gateway.notifications.httpx.AsyncClient", lambda **_kwargs: Client())
    with TestClient(app):
        await app.state.runtime.notifications._send(
            1001,
            "🍿 <b>Available in Plex</b>\nArrival",
            "https://watch.plex.tv/movie/arrival",
            poster_url="https://image.tmdb.org/arrival.jpg",
        )

    assert [method for method, _body in sent] == ["sendPhoto"]
    body = sent[0][1]
    assert body["photo"] == "https://image.tmdb.org/arrival.jpg"
    assert body["caption"].endswith("Arrival")
    assert body["reply_markup"]["inline_keyboard"][0][0] == {
        "text": "Open in Plex",
        "url": "https://watch.plex.tv/movie/arrival",
    }


async def test_rejected_notification_poster_falls_back_to_text(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(config)
    sent: list[str] = []

    class Response:
        is_error = False

        def __init__(self, status_code: int) -> None:
            self.status_code = status_code

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, url: str, **_values: Any) -> Response:
            method = url.rsplit("/", 1)[-1]
            sent.append(method)
            return Response(400 if method == "sendPhoto" else 200)

    monkeypatch.setattr("media_gateway.notifications.httpx.AsyncClient", lambda **_kwargs: Client())
    with TestClient(app):
        await app.state.runtime.notifications._send(
            1001,
            "Available",
            "https://watch.plex.tv/movie/arrival",
            poster_url="https://image.tmdb.org/stale.jpg",
        )

    assert sent == ["sendPhoto", "sendMessage"]


async def test_plex_slug_lookup_keeps_token_out_of_the_url(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    config.upstream_token_file.write_text(
        "MCP_AUTH_TOKEN=upstream-secret\nPLEX_API_KEY=plex-secret\n", encoding="utf-8"
    )
    captured: dict[str, Any] = {}

    class Response:
        is_error = False

        @staticmethod
        def json() -> dict[str, Any]:
            return {"MediaContainer": {"Metadata": [{"slug": "one-piece"}]}}

    class Client:
        async def __aenter__(self) -> Client:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def get(self, url: str, **values: Any) -> Response:
            captured.update({"url": url, **values})
            return Response()

    monkeypatch.setattr("media_gateway.plex_watch.httpx.AsyncClient", lambda **_kwargs: Client())
    slug = await plex_watch.lookup_slug(
        token_file=config.upstream_token_file, media_type="series", external_id=81797
    )

    assert slug == "one-piece"
    assert captured["params"] == {"guid": "tvdb://81797", "type": 2}
    assert "plex-secret" not in str(captured["url"])
    assert captured["headers"]["X-Plex-Token"] == "plex-secret"

    # The second ask is served from cache rather than repeating the request.
    captured.clear()
    assert (
        await plex_watch.lookup_slug(
            token_file=config.upstream_token_file, media_type="series", external_id=81797
        )
        == "one-piece"
    )
    assert captured == {}


def _quiet_series_event(runtime: Any, *, title: str = "Severance", tvdb: int = 371980) -> None:
    runtime.store.add_media_event(
        event_key=f"episode:{tvdb}",
        media_type="series",
        external_id=tvdb,
        rating_key=str(tvdb),
        title="Episode 1",
        show_title=title,
        season_number=1,
        episode_number=1,
        plex_url="https://watch.plex.tv/show/severance/season/1/episode/1",
        # Older than the quiet window, so only the queue can hold it back.
        observed_at=int(time.time()) - 600,
    )


def _request_quiet_series(runtime: Any, *, user_id: int = 9001, tvdb: int = 371980) -> None:
    runtime.store.record_request(
        media_type="series",
        external_id=tvdb,
        seasons=(1,),
        title="Severance",
        year=2022,
        actor=Actor(user_id=user_id, chat_id=user_id),
    )


async def test_a_quiet_season_waits_while_sonarr_is_still_fetching(config: Config) -> None:
    """An empty window is not proof the season finished arriving."""

    app = create_app(config)
    fake = FakeUpstream()
    fake.responses["sonarr_get_queue"] = {
        "data": {
            "records": [
                {
                    "seriesId": 4,
                    "seasonNumber": 1,
                    "series": {"tvdbId": 371980, "title": "Severance"},
                }
            ]
        }
    }
    sent: list[str] = []
    with TestClient(app):
        runtime = app.state.runtime
        runtime.upstream = fake
        runtime.notifications.upstream = fake
        _request_quiet_series(runtime)

        async def send(chat_id: int, text: str, plex_url: str) -> None:
            sent.append(plex_url)

        runtime.notifications._send = send  # type: ignore[method-assign]
        _quiet_series_event(runtime)
        await runtime.notifications.flush()

    assert sent == []
    assert [e["event_key"] for e in runtime.store.pending_media_events(int(time.time()) + 10)] == [
        "episode:371980"
    ]


async def test_a_quiet_season_is_sent_once_the_queue_is_clear(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    _season_library(fake, files=1, airing=True, tvdb=371980)
    fake.responses["sonarr_get_queue"] = {"data": {"records": []}}
    sent: list[str] = []
    with TestClient(app):
        runtime = app.state.runtime
        runtime.notifications.upstream = fake
        _request_quiet_series(runtime)

        async def send(chat_id: int, text: str, plex_url: str) -> None:
            sent.append(plex_url)

        runtime.notifications._send = send  # type: ignore[method-assign]
        _quiet_series_event(runtime)
        await runtime.notifications.flush()

    assert sent == ["https://watch.plex.tv/show/severance/season/1/episode/1"]


async def test_a_different_show_in_the_queue_does_not_hold_this_one(config: Config) -> None:
    app = create_app(config)
    fake = FakeUpstream()
    _season_library(fake, files=1, airing=True, tvdb=371980)
    fake.responses["sonarr_get_queue"] = {
        "data": {"records": [{"series": {"tvdbId": 81797, "title": "One Piece"}}]}
    }
    sent: list[str] = []
    with TestClient(app):
        runtime = app.state.runtime
        runtime.notifications.upstream = fake
        _request_quiet_series(runtime)

        async def send(chat_id: int, text: str, plex_url: str) -> None:
            sent.append(plex_url)

        runtime.notifications._send = send  # type: ignore[method-assign]
        _quiet_series_event(runtime)
        await runtime.notifications.flush()

    assert len(sent) == 1


async def test_an_unreachable_sonarr_queue_still_delivers(config: Config) -> None:
    """A provider that cannot be reached must not hold notifications for ever."""

    app = create_app(config)

    class BrokenQueue(FakeUpstream):
        async def call(self, name: str, arguments: dict[str, Any]) -> Any:
            if name == "sonarr_get_queue":
                raise UpstreamError("sonarr is unavailable")
            return await super().call(name, arguments)

    sent: list[str] = []
    with TestClient(app):
        runtime = app.state.runtime
        fake = BrokenQueue()
        _season_library(fake, files=1, airing=True, tvdb=371980)
        runtime.notifications.upstream = fake
        _request_quiet_series(runtime)

        async def send(chat_id: int, text: str, plex_url: str) -> None:
            sent.append(plex_url)

        runtime.notifications._send = send  # type: ignore[method-assign]
        _quiet_series_event(runtime)
        await runtime.notifications.flush()

    assert len(sent) == 1


async def test_a_movie_is_notified_without_waiting_for_the_batch_window(
    config: Config,
) -> None:
    """A movie is its own batch, so the season-batching delay buys it nothing."""

    app = create_app(config)
    sent: list[tuple[int, str]] = []
    with TestClient(app):
        runtime = app.state.runtime

        async def send(chat_id: int, text: str, plex_url: str) -> None:
            sent.append((chat_id, plex_url))

        runtime.notifications._send = send  # type: ignore[method-assign]
        runtime.store.add_media_event(
            event_key="movie:9001",
            media_type="movie",
            external_id=533535,
            rating_key="9001",
            title="Deadpool & Wolverine",
            show_title=None,
            season_number=None,
            episode_number=None,
            plex_url="https://watch.plex.tv/movie/deadpool-and-wolverine",
            observed_at=int(time.time()),
        )

        await runtime.notifications.flush()

    assert [url for _chat, url in sent] == ["https://watch.plex.tv/movie/deadpool-and-wolverine"]
    remaining = runtime.store.pending_media_events(int(time.time()) + 10)
    assert [event["event_key"] for event in remaining] == []


async def test_a_fresh_episode_still_waits_for_its_season(config: Config) -> None:
    """Series keep the window, or a season import fires one message per episode."""

    app = create_app(config)
    sent: list[str] = []
    with TestClient(app):
        runtime = app.state.runtime
        _request_quiet_series(runtime)

        async def send(chat_id: int, text: str, plex_url: str) -> None:
            sent.append(plex_url)

        runtime.notifications._send = send  # type: ignore[method-assign]
        runtime.store.add_media_event(
            event_key="episode:9002",
            media_type="series",
            external_id=371980,
            rating_key="9002",
            title="Episode 1",
            show_title="Severance",
            season_number=1,
            episode_number=1,
            plex_url="https://watch.plex.tv/show/severance/season/1/episode/1",
            observed_at=int(time.time()),
        )

        await runtime.notifications.flush()

    assert sent == []
    remaining = runtime.store.pending_media_events(int(time.time()) + 10)
    assert [event["event_key"] for event in remaining] == ["episode:9002"]


async def test_season_batch_waits_until_the_latest_episode_is_quiet(config: Config) -> None:
    app = create_app(config)
    sent: list[int] = []
    with TestClient(app):
        runtime = app.state.runtime
        runtime.store.add_media_event(
            event_key="episode:old",
            media_type="series",
            external_id=411959,
            rating_key="1",
            title="Episode 1",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=1,
            parent_rating_key="10537",
            plex_url="https://app.plex.tv/1",
            observed_at=int(time.time()) - 10,
        )
        runtime.store.add_media_event(
            event_key="episode:young",
            media_type="series",
            external_id=411959,
            rating_key="2",
            title="Episode 2",
            show_title="3 Body Problem",
            season_number=1,
            episode_number=2,
            parent_rating_key="10537",
            plex_url="https://app.plex.tv/2",
            observed_at=int(time.time()),
        )

        async def capture(chat_id: int, _text: str, _url: str) -> None:
            sent.append(chat_id)

        runtime.notifications._send = capture  # type: ignore[method-assign]
        await runtime.notifications.flush()
        assert sent == []


async def test_telegram_network_error_does_not_expose_bot_token(
    config: Config, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = create_app(config)

    class FailingClient:
        async def __aenter__(self) -> FailingClient:
            return self

        async def __aexit__(self, *_args: object) -> None:
            return None

        async def post(self, url: str, **_kwargs: object) -> None:
            request = httpx.Request("POST", url)
            raise httpx.ConnectError("connection failed", request=request)

    monkeypatch.setattr(
        "media_gateway.notifications.httpx.AsyncClient",
        lambda **_kwargs: FailingClient(),
    )
    with TestClient(app), pytest.raises(RuntimeError) as captured:
        await app.state.runtime.notifications._send(9001, "Available", "https://app.plex.tv/item")
    assert "test-token" not in str(captured.value)


def test_request_status_shows_the_specific_provider_outcome() -> None:
    def status(state: str, provider_status: str | None) -> str:
        return _request_status({"state": state, "provider_status": provider_status})

    # An active acquisition must say which stage it is in; collapsing these
    # into one "Acquisition active" label is what made the old pair of
    # columns redundant.
    assert status("requested", "search_started") == "Searching for a release"
    assert status("requested", "awaiting_plex") == "Waiting for Plex"
    assert status("requested", "requested") == "Queued in Radarr/Sonarr"
    assert status("available", "available") == "Available"

    # Before the provider replies there is no outcome to show.
    assert status("pending", None) == "Intent pending"
    assert status("unknown", None) == "Needs reconciliation"

    # An unrecognized provider status is still rendered, never blanked.
    assert status("requested", "import_pending") == "Import Pending"


def test_dashboard_serves_the_brand_favicon(config: Config) -> None:
    app = create_app(config)
    with TestClient(app):
        client = _dashboard(app)
        login = client.get("/")
        favicon = re.search(r'<link rel="icon" href="([^"]+)"', login.text)
        assert favicon is not None
        response = client.get(favicon.group(1))
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("image/svg+xml")
        # The media clapperboard keeps its identity in the Atelier palette.
        assert ET.fromstring(response.text).tag == "{http://www.w3.org/2000/svg}svg"
        assert "#C9A45C" in response.text
        assert "#221F19" in response.text

        touch_icon = re.search(
            r'<link rel="apple-touch-icon" sizes="180x180" href="([^"]+)"', login.text
        )
        assert touch_icon is not None
        icon = client.get(touch_icon.group(1))
        assert icon.status_code == 200
        assert icon.headers["content-type"].startswith("image/png")
        assert icon.content[:8] == b"\x89PNG\r\n\x1a\n"
        assert int.from_bytes(icon.content[16:20], "big") == 180
        assert int.from_bytes(icon.content[20:24], "big") == 180
        assert '<meta name="apple-mobile-web-app-title" content="Media admin">' in login.text

        # Same-origin only, so the strict default-src CSP still allows it.
        assert "default-src 'self'" in login.headers["content-security-policy"]
        stylesheets = re.findall(r'<link rel="stylesheet" href="([^"]+)"', login.text)
        assert "/assets/brand/colors_and_type.css" in stylesheets
        for href in stylesheets:
            stylesheet = client.get(href)
            assert stylesheet.status_code == 200
            assert stylesheet.headers["content-type"].startswith("text/css")
        shared = client.get("/assets/brand/colors_and_type.css").text
        assert "#EFEBE1" in shared
        # Every referenced font must ship and be served, not silently fall back
        # to system fonts because an asset or MIME type was lost in packaging.
        fonts = re.findall(r"url\('(fonts/[^']+)'\)", shared)
        assert fonts
        for font in fonts:
            asset = client.get(f"/assets/brand/{font}")
            assert asset.status_code == 200
            assert asset.headers["content-type"].startswith("font/")
            assert asset.content.startswith((b"wOF2", b"\x00\x01\x00\x00"))


def test_request_table_keeps_status_on_one_line(config: Config) -> None:
    app = create_app(config)
    with TestClient(app) as client:
        runtime = app.state.runtime
        request_id = runtime.store.begin_request(
            media_type="movie",
            external_id=4242,
            seasons=(),
            title="The Boy Who Harnessed the Wind",
            year=2019,
            actor=Actor(user_id=1001, chat_id=1001),
        )
        runtime.store.complete_request(request_id, "search_started", generation=1)
        client = _dashboard(app)

        page = client.get("/")

        assert page.status_code == 200
        # Only the title may wrap; the status badge and the short columns stay
        # on one line so a long title cannot push them onto two.
        assert '<td class="nowrap"><span class="badge requested">' in page.text
        assert "Searching for a release" in page.text
        assert '<td class="cell-title">' in page.text
        assert "white-space:nowrap" in client.get("/assets/app.css").text


def test_the_flush_cycle_bounds_notification_latency() -> None:
    """The window cannot deliver sooner than the loop that tests it."""

    from media_gateway.notifications import FLUSH_INTERVAL_SECONDS

    assert FLUSH_INTERVAL_SECONDS <= 5


async def test_notification_worker_prunes_retained_state_periodically(config: Config) -> None:
    app = create_app(config)
    runtime = app.state.runtime if hasattr(app.state, "runtime") else None
    # Runtime is normally installed by lifespan; construct it through the
    # client and run one isolated worker iteration after lifespan stops.
    with TestClient(app):
        runtime = app.state.runtime
    assert runtime is not None
    prunes = 0

    def prune() -> None:
        nonlocal prunes
        prunes += 1

    async def flush() -> None:
        runtime.notifications.stop()

    runtime.store.prune = prune  # type: ignore[method-assign]
    runtime.notifications.flush = flush  # type: ignore[method-assign]
    runtime.notifications._stop = asyncio.Event()
    runtime.notifications._next_prune_at = 0

    await runtime.notifications.run()

    assert prunes == 1
