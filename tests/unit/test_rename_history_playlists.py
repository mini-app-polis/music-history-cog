"""rename_history_playlists: the old date-named playlists get their sets' names."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx

from music_history_cog import rename_history_playlists as mod


def _pl(pid: str, name: str) -> dict:
    return {"id": pid, "name": name}


def test_a_date_with_one_set_is_renamed_to_it() -> None:
    plan = mod.plan_renames(
        [_pl("a", "2026-03-08 History Set"), _pl("b", "2026-03-25 Swingesota")],
        ["2026-03-08 MADjam.csv", "2026-03-25 Swingesota"],
    )
    assert plan.renames == [("a", "2026-03-08 History Set", "2026-03-08 MADjam")]
    assert plan.left == []


def test_dates_without_exactly_one_set_are_left_and_named() -> None:
    plan = mod.plan_renames(
        [_pl("a", "2025-10-07 History Set"), _pl("b", "2026-01-03 History Set")],
        ["2026-01-03 Countdown Swing Boston", "2026-01-03 TC Rebels"],
    )
    assert plan.renames == []
    assert plan.left == [
        ("2025-10-07 History Set", "no set on that date"),
        (
            "2026-01-03 History Set",
            "2 sets that date: 2026-01-03 Countdown Swing Boston, 2026-01-03 TC Rebels",
        ),
    ]


def test_a_name_already_taken_is_not_used_twice() -> None:
    plan = mod.plan_renames(
        [_pl("a", "2026-03-08 History Set"), _pl("b", "2026-03-08 MADjam")],
        ["2026-03-08 MADjam"],
    )
    assert plan.renames == []
    assert plan.left == [
        (
            "2026-03-08 History Set",
            "a playlist named '2026-03-08 MADjam' already exists",
        )
    ]


def test_set_names_are_read_page_by_page() -> None:
    pages = [
        {"data": [{"source_file": f"2026-01-{i:02d} X"} for i in range(1, 201)]},
        {"data": [{"source_file": "2026-12-01 Y"}, {"source_file": None}]},
    ]
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(dict(request.url.params))
        return httpx.Response(200, json=pages[len(seen) - 1])

    client = httpx.Client(transport=httpx.MockTransport(handler))
    names = mod.fetch_set_names("https://api.example/", client)
    assert len(names) == 201 and names[-1] == "2026-12-01 Y"
    assert [p["offset"] for p in seen] == ["0", "200"]


def _run(monkeypatch, argv: list[str]) -> tuple[int, MagicMock]:
    spotify = SimpleNamespace(client=MagicMock())
    monkeypatch.setattr(
        "music_history_cog.spotify_sync.get_spotify_client", lambda: spotify
    )
    monkeypatch.setattr(
        "music_history_cog.spotify_sync.fetch_all_playlists",
        lambda _sp: [_pl("a", "2026-03-08 History Set")],
    )
    monkeypatch.setattr(mod, "fetch_set_names", lambda _url: ["2026-03-08 MADjam"])
    return mod.main(argv), spotify.client


def test_a_dry_run_changes_nothing(monkeypatch, capsys) -> None:
    code, client = _run(monkeypatch, [])
    assert code == 0
    client.playlist_change_details.assert_not_called()
    assert "2026-03-08 History Set  ->  2026-03-08 MADjam" in capsys.readouterr().out


def test_apply_renames(monkeypatch) -> None:
    code, client = _run(monkeypatch, ["--apply"])
    assert code == 0
    client.playlist_change_details.assert_called_once_with(
        "a", name="2026-03-08 MADjam"
    )
