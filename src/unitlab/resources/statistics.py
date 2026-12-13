"""Workspace statistics through an API key: ``client.statistics``.

Routes (nbackend ``api/v1/sdk/statistics_views.py``): ``/api/sdk/statistics/
catalog|overview|trend|people|projects|me/``. The key's creator is the viewer
with the creator's own permissions (narrowed by the key's permission list),
so a key reads what its creator reads on the Statistics pages; the team's
numbers need ``view_team_statistics``, ``scope="own"`` and ``me()`` only
``view_statistics``.

Every answer is the server's JSON as it is: an envelope ``{"as_of", "tz",
"scope", "period": {"from", "to", "granularity"}, "coverage", ...}`` plus the
view's body (overview/me ``metrics``, trend ``buckets`` + ``series``,
people/projects one page of ``results``). Read by the CLI's ``unitlab
statistics`` commands (cli.py), which print tables or CSV from it.

Errors come from ``_http.raise_for_response``: a workspace without the plan
answers 403 ``statistics_plan_required`` (``SubscriptionError``, as
``Project.edit_log``); a missing permission is 403 ``permission_denied``
(``PermissionDeniedError``); a bad period, zone or project is 400
(``ValidationError``).
"""

from __future__ import annotations

from typing import Any

from ._base import Namespace, identifier

STATISTICS = "/api/sdk/statistics/"
# The server's query filters (nbackend statistics/query.parse_query) besides
# the period and projects, which have their own arguments. Anything else is
# refused before a request: the server ignores an unknown parameter, so a typo
# would silently read the unfiltered numbers.
FILTERS = frozenset(
    {
        "tz",
        "granularity",
        "member_ids",
        "sources",
        "data_types",
        "workflow_ids",
        "stage_ids",
        "include_deleted",
    }
)


def _text(value: Any) -> str:
    """A query value as the server reads it: lists comma-joined, bools true/false."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, (list, tuple, set, frozenset)):
        return ",".join(identifier(item) for item in value)
    return identifier(value)


def _query(
    project: Any,
    start: Any,
    end: Any,
    all_time: bool,
    scope: str | None,
    filters: dict[str, Any],
) -> dict[str, str]:
    """Query parameters shared by every view except ``catalog``.

    Dates follow ``Project.edit_log``: ``start``/``end`` -> ``from``/``to``
    as ``YYYY-MM-DD`` (``str()`` of a date or datetime starts with it), both
    or neither (the server's default is the last 30 days). ``project`` is
    one Project handle or ID, or a list of them -> ``project_ids``.
    """
    unknown = set(filters) - FILTERS
    if unknown:
        raise TypeError(
            f"Unknown statistics filter: {', '.join(sorted(unknown))}. "
            f"Use {', '.join(sorted(FILTERS))}."
        )
    params = {key: _text(value) for key, value in filters.items() if value is not None}
    if project is not None:
        params["project_ids"] = _text(
            project if isinstance(project, (list, tuple, set)) else [project]
        )
    if start is not None:
        params["from"] = str(start)[:10]
    if end is not None:
        params["to"] = str(end)[:10]
    if all_time:
        params["all_time"] = "true"
    if scope is not None:
        params["scope"] = scope
    return params


def _page(
    params: dict[str, str],
    sort: str | None,
    direction: str | None,
    offset: int | None,
    limit: int | None,
) -> dict[str, str]:
    for key, value in (
        ("sort", sort),
        ("direction", direction),
        ("offset", offset),
        ("limit", limit),
    ):
        if value is not None:
            params[key] = str(value)
    return params


class StatisticsNamespace(Namespace):
    """Read the workspace's Statistics pages (Pro and Enterprise plans).

    Shared arguments of ``overview``, ``trend``, ``people``, ``projects``
    and ``me``:

    - ``project``: one Project handle or ID, or a list (default: every
      project the key's creator can read).
    - ``start``, ``end``: first and last day (``"YYYY-MM-DD"`` or a
      ``date``), together; at most 366 days. Default: the last 30 days.
    - ``all_time``: the whole history instead of ``start``/``end``, where
      the view takes it; a view that needs a period (a per-day rate over all
      time means nothing) raises ``ValidationError``.
    - ``scope``: ``"team"`` (default, needs ``view_team_statistics``) or
      ``"own"`` (the key creator's own numbers). Not on ``me()``.
    - Filters, named as the server names them: ``tz`` (IANA zone, default
      UTC), ``granularity`` (``day``/``week``/``month``), ``member_ids``,
      ``sources``, ``data_types``, ``workflow_ids``, ``stage_ids`` (lists
      or comma-separated strings) and ``include_deleted`` (bool). An unknown
      name raises ``TypeError`` before any request.

    Example::

        answer = client.statistics.overview(start="2026-12-01", end="2026-12-10")
        print(answer["metrics"]["items_completed"]["value"])

    Raises:
        SubscriptionError: Code ``statistics_plan_required``: the
            workspace's plan has no Statistics.
        PermissionDeniedError: The key's creator cannot read these numbers
            (e.g. the team's without ``view_team_statistics``).
        ValidationError: A bad period, zone, project or ``all_time`` where
            the view needs a period.
    """

    def catalog(self) -> dict[str, Any]:
        """Every metric the views answer: ``{"metrics": [{"key", ...}]}``."""
        return self._api.get(f"{STATISTICS}catalog/")

    def overview(
        self,
        project: Any = None,
        *,
        start: Any = None,
        end: Any = None,
        all_time: bool = False,
        scope: str | None = None,
        compare: bool = False,
        **filters: Any,
    ) -> dict[str, Any]:
        """Every metric for the period.

        ``metrics`` is ``{key: {"value", "numerator", "denominator", "unit"}}``
        (``value`` None without data); ``compare=True`` adds ``previous``,
        the compared metrics of the period before. Needs a period (no
        ``all_time``).
        """
        params = _query(project, start, end, all_time, scope, filters)
        if compare:
            params["compare"] = "true"
        return self._api.get(f"{STATISTICS}overview/", params=params)

    def trend(
        self,
        project: Any = None,
        *,
        start: Any = None,
        end: Any = None,
        all_time: bool = False,
        scope: str | None = None,
        keys: Any = None,
        **filters: Any,
    ) -> dict[str, Any]:
        """Zero-filled series of metrics over the period's buckets.

        ``buckets`` are ISO days, ``series`` ``{key: [value per bucket]}``.
        ``keys`` names the metrics (list or comma-separated; default: the
        server's set); the ``granularity`` filter sets the bucket size.
        """
        params = _query(project, start, end, all_time, scope, filters)
        if keys:
            params["keys"] = _text(keys)
        return self._api.get(f"{STATISTICS}trend/", params=params)

    def people(
        self,
        project: Any = None,
        *,
        start: Any = None,
        end: Any = None,
        all_time: bool = False,
        scope: str | None = None,
        sort: str | None = None,
        direction: str | None = None,
        offset: int | None = None,
        limit: int | None = None,
        **filters: Any,
    ) -> dict[str, Any]:
        """One page of member rows.

        The answer has ``count``, ``offset``, ``limit``, ``columns`` and
        ``results`` (``member_id``, ``name``, ``email``, ``role`` plus one
        value per column). ``sort`` is a column (default ``submissions``),
        ``direction`` ``"asc"`` or ``"desc"`` (default), ``limit`` 1-200
        (default 50).
        """
        params = _query(project, start, end, all_time, scope, filters)
        _page(params, sort, direction, offset, limit)
        return self._api.get(f"{STATISTICS}people/", params=params)

    def projects(
        self,
        project: Any = None,
        *,
        start: Any = None,
        end: Any = None,
        all_time: bool = False,
        scope: str | None = None,
        sort: str | None = None,
        direction: str | None = None,
        offset: int | None = None,
        limit: int | None = None,
        **filters: Any,
    ) -> dict[str, Any]:
        """One page of project rows.

        The answer has ``count``, ``offset``, ``limit`` and ``results``
        (``project_id``, ``name``, progress, backlog, throughput, people,
        quality). ``sort`` defaults to ``items_completed``; paging as
        ``people``. Needs a period (no ``all_time``).
        """
        params = _query(project, start, end, all_time, scope, filters)
        _page(params, sort, direction, offset, limit)
        return self._api.get(f"{STATISTICS}projects/", params=params)

    def me(
        self,
        project: Any = None,
        *,
        start: Any = None,
        end: Any = None,
        all_time: bool = False,
        **filters: Any,
    ) -> dict[str, Any]:
        """The key creator's own overview, always with ``previous``.

        Needs only ``view_statistics``.
        """
        params = _query(project, start, end, all_time, None, filters)
        return self._api.get(f"{STATISTICS}me/", params=params)
