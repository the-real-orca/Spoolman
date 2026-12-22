"""Integration tests for GET /spool/group?page_by=spools on every supported database.

With page_by=spools, limit and offset count spools in the globally ordered spool stream rather
than whole groups: a group can be split across pages and carries the slice of it on each page. The
page is cut with a window function, which is where the four databases differ.
"""

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest

from ..conftest import URL


def _post(path: str, payload: dict[str, Any]) -> dict[str, Any]:
    result = httpx.post(f"{URL}/api/v1/{path}", json=payload)
    result.raise_for_status()
    return result.json()


def _filament(name: str, vendor_id: int | None) -> dict[str, Any]:
    payload: dict[str, Any] = {"name": name, "material": "PLA", "density": 1.25, "diameter": 1.75, "weight": 1000}
    if vendor_id is not None:
        payload["vendor_id"] = vendor_id
    return _post("filament", payload)


def _groups(params: dict[str, Any]) -> httpx.Response:
    result = httpx.get(f"{URL}/api/v1/spool/group", params=params)
    result.raise_for_status()
    return result


# --- page_by=spools: pagination over the globally ordered spool stream ----------------------


@dataclass
class SpoolPageFixture:
    filament_ids: list[int]
    spool_ids: list[int]

    @property
    def id_filter(self) -> str:
        """The fixture's filament IDs as a comma-separated filter value."""
        return ",".join(str(filament_id) for filament_id in self.filament_ids)


@pytest.fixture(scope="module")
def spool_page_groups() -> Iterable[SpoolPageFixture]:
    """Three filaments with 15, 30 and 10 spools, ordered A < B < C by title."""
    tag = uuid.uuid4().hex[:8]
    filament_ids = [_filament(f"{tag}-{letter}", None)["id"] for letter in "ABC"]
    spool_ids: list[int] = []
    for filament_id, count in zip(filament_ids, (15, 30, 10), strict=True):
        spool_ids.extend(
            _post("spool", {"filament_id": filament_id, "remaining_weight": 100})["id"] for _ in range(count)
        )

    yield SpoolPageFixture(filament_ids=filament_ids, spool_ids=spool_ids)

    for spool_id in spool_ids:
        httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()
    for filament_id in filament_ids:
        httpx.delete(f"{URL}/api/v1/filament/{filament_id}").raise_for_status()


def _spool_page_params(
    fixture: SpoolPageFixture,
    *,
    limit: int | None = None,
    offset: int = 0,
    sort: str = "group.title:asc",
) -> dict[str, Any]:
    params: dict[str, Any] = {
        "group_by": "filament",
        "filament.id": fixture.id_filter,
        "sort": sort,
        "page_by": "spools",
        "offset": offset,
    }
    if limit is not None:
        params["limit"] = limit
    return params


def test_page_by_spools_splits_group_across_pages(spool_page_groups: SpoolPageFixture):
    """A group split by a page boundary reappears with its full aggregates and slice metadata."""
    f = spool_page_groups
    a, b, c = (str(filament_id) for filament_id in f.filament_ids)

    first = _groups(_spool_page_params(f, limit=20, offset=0))
    assert first.headers["x-total-count"] == "55"
    assert first.headers["x-total-spools"] == "55"
    assert float(first.headers["x-total-remaining-weight"]) == pytest.approx(5500)
    assert [(g["key"], g["spool_count"], g["page_spool_offset"], g["page_spool_count"]) for g in first.json()] == [
        (a, 15, 0, 15),
        (b, 30, 0, 5),
    ]
    assert [g["filament"]["id"] for g in first.json()] == f.filament_ids[:2]

    second = _groups(_spool_page_params(f, limit=20, offset=20))
    assert second.headers["x-total-count"] == "55"
    assert [(g["key"], g["spool_count"], g["page_spool_offset"], g["page_spool_count"]) for g in second.json()] == [
        (b, 30, 5, 20),
    ]

    third = _groups(_spool_page_params(f, limit=20, offset=40))
    assert third.headers["x-total-count"] == "55"
    assert third.headers["x-total-spools"] == "55"
    assert [(g["key"], g["spool_count"], g["page_spool_offset"], g["page_spool_count"]) for g in third.json()] == [
        (b, 30, 25, 5),
        (c, 10, 0, 10),
    ]

    # Without a limit, spools mode returns everything from the offset to the end.
    no_limit = _groups(_spool_page_params(f, offset=20))
    assert [(g["key"], g["page_spool_offset"], g["page_spool_count"]) for g in no_limit.json()] == [
        (b, 5, 25),
        (c, 0, 10),
    ]


# group.last_used:desc is the library's default; no spool here was used, so every group ties on a
# NULL aggregate and the group key decides, which is creation order, the same as the title order.
@pytest.mark.parametrize("sort", ["group.title:asc", "group.last_used:desc"])
def test_page_by_spools_partitions_every_spool_once_in_group_order(spool_page_groups: SpoolPageFixture, sort: str):
    """Iterating the pages covers every spool exactly once, in group order, with no gaps or repeats."""
    f = spool_page_groups
    expected = [
        str(filament_id) for filament_id, count in zip(f.filament_ids, (15, 30, 10), strict=True) for _ in range(count)
    ]
    group_rank = {str(filament_id): index for index, filament_id in enumerate(f.filament_ids)}
    seen: list[str] = []
    limit = 7
    offset = 0
    while offset < len(expected):
        result = _groups(_spool_page_params(f, limit=limit, offset=offset, sort=sort))
        assert result.headers["x-total-count"] == str(len(expected))
        assert result.headers["x-total-spools"] == str(len(expected))
        page = result.json()
        assert page
        keys = [g["key"] for g in page]
        assert len(keys) == len(set(keys))
        assert [group_rank[key] for key in keys] == sorted(group_rank[key] for key in keys)
        for group in page:
            assert group["page_spool_offset"] >= 0
            assert group["page_spool_count"] > 0
            assert group["page_spool_offset"] + group["page_spool_count"] <= group["spool_count"]
            seen.extend([group["key"]] * group["page_spool_count"])
        offset += limit
    assert seen == expected


def test_page_by_groups_is_default_and_omits_slice_fields(spool_page_groups: SpoolPageFixture):
    """The default remains whole-group pagination with an unchanged response and no new fields."""
    f = spool_page_groups
    params = {
        "group_by": "filament",
        "filament.id": f.id_filter,
        "sort": "group.title:asc",
        "limit": 2,
        "offset": 0,
    }
    default = _groups(params)
    explicit = _groups({**params, "page_by": "groups"})
    assert default.json() == explicit.json()
    for header in ("x-total-count", "x-total-spools", "x-total-remaining-weight"):
        assert default.headers[header] == explicit.headers[header]
    assert default.headers["x-total-count"] == "3"
    assert default.headers["x-total-spools"] == "55"
    groups = default.json()
    assert [g["key"] for g in groups] == [str(filament_id) for filament_id in f.filament_ids[:2]]
    assert [g["spool_count"] for g in groups] == [15, 30]
    assert all("page_spool_offset" not in g and "page_spool_count" not in g for g in groups)

    # limit counts two whole groups, not two spools.
    limited = _groups({"group_by": "filament", "filament.id": f.id_filter, "limit": 2})
    assert len(limited.json()) == 2
    assert limited.headers["x-total-count"] == "3"


@pytest.mark.parametrize("page_by", ["", "spool", "GROUPS", "banana"])
def test_page_by_rejects_invalid_value(page_by: str):
    """Only groups and spools are valid page_by values; anything else is a client error."""
    result = httpx.get(
        f"{URL}/api/v1/spool/group",
        params={"group_by": "filament", "page_by": page_by},
    )
    assert result.status_code == 400


@pytest.mark.parametrize("sort", ["group.spool_count:asc", "filament.material:asc"])
def test_page_by_spools_tiebreak_is_deterministic(sort: str):
    """A sort that ties groups falls back to ascending group key, partitioning pages consistently."""
    tag = uuid.uuid4().hex[:8]
    # Created in C, A, B order, so creation order (IDs) differs from title order.
    filament_ids = [_filament(f"{tag}-{letter}", None)["id"] for letter in ("C", "A", "B")]
    spool_ids = [
        _post("spool", {"filament_id": filament_id, "remaining_weight": 100})["id"]
        for filament_id in filament_ids
        for _ in range(2)
    ]
    try:
        expected_order = [str(filament_id) for filament_id in filament_ids]
        params = {
            "group_by": "filament",
            "filament.id": ",".join(expected_order),
            "sort": sort,
            "page_by": "spools",
        }
        full = _groups({**params, "limit": 6})
        assert [g["key"] for g in full.json()] == expected_order
        assert [g["spool_count"] for g in full.json()] == [2, 2, 2]

        seen: list[str] = []
        for offset in (0, 3):
            first = _groups({**params, "limit": 3, "offset": offset})
            repeat = _groups({**params, "limit": 3, "offset": offset})
            assert first.json() == repeat.json()
            assert first.headers["x-total-count"] == "6"
            page = first.json()
            slices = [(g["key"], g["page_spool_offset"], g["page_spool_count"]) for g in page]
            expected_slices = (
                [(expected_order[0], 0, 2), (expected_order[1], 0, 1)]
                if offset == 0
                else [(expected_order[1], 1, 1), (expected_order[2], 0, 2)]
            )
            assert slices == expected_slices
            for group in page:
                seen.extend([group["key"]] * group["page_spool_count"])
        assert seen == [key for key in expected_order for _ in range(2)]
    finally:
        for spool_id in spool_ids:
            httpx.delete(f"{URL}/api/v1/spool/{spool_id}").raise_for_status()
        for filament_id in filament_ids:
            httpx.delete(f"{URL}/api/v1/filament/{filament_id}").raise_for_status()
