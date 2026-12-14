from __future__ import annotations

import hashlib
import os
import pstats
import re
from collections import defaultdict
from dataclasses import dataclass
from importlib.resources import files as resource_files
from operator import attrgetter
from typing import Any
from urllib.parse import urlencode

from django.http import (
    FileResponse,
    Http404,
    HttpRequest,
    HttpResponse,
    HttpResponseBadRequest,
    HttpResponseForbidden,
)
from django.shortcuts import render
from django.views.decorators.http import require_GET, require_POST
from launch_editor import LaunchEditorError, launch_editor


@dataclass(slots=True)
class RowStats:
    calls: int
    calls_pct: float
    internal_ms: int | None
    cumulative_ms: int
    cumulative_ms_pct: float
    per_call_ms: int


@dataclass(slots=True)
class Row(RowStats):
    id: str
    filename: str
    full_filename: str
    lineno: int
    funcname: str
    # Whether the file exists, so can be opened in an editor
    is_file: bool


# A raw pstats edge: (primitive calls, total calls, internal time, cumulative
# time). Converted to RowStats on demand, since large profiles have millions of
# edges but only a few get viewed.
Edge = tuple[int, int, float, float]


@dataclass(slots=True)
class Profile:
    filename: str
    total_calls: int
    total_time_ms: int
    rows: list[Row]
    rows_by_id: dict[str, Row]
    callers_map: dict[str, dict[str, Edge]]
    callees_map: defaultdict[str, dict[str, Edge]]


# Populated by main()
profile: Profile = None  # type: ignore[assignment]


_STRIP_PREFIX_RE = re.compile(
    r"""
    ^
    .*
    (?:
        # virtualenv packages
        [/\\]site-packages[/\\]
        |
        # standard library
        lib/python3\.\d+/
        |
        # standard library on Windows
        \\Lib\\
    )
    """,
    re.VERBOSE,
)


def _shorten_filename_function(filename: str, funcname: str) -> tuple[str, str, str]:
    if filename == "~":
        if funcname.startswith("<") and funcname.endswith(">"):
            funcname = f"{{{funcname[1:-1]}}}"
        short_filename = ""
        full_filename = ""
    else:
        if filename == "":
            short_filename = ""
        else:
            match = _STRIP_PREFIX_RE.match(filename)
            if match:
                short_filename = filename[match.end() :]
            else:
                try:
                    short_filename = os.path.relpath(filename)
                except ValueError:
                    # On Windows, paths on a different drive can't be relative.
                    short_filename = filename
        full_filename = filename
    return full_filename, short_filename, funcname


def _row_id(full_filename: str, lineno: int, funcname: str) -> str:
    return hashlib.sha256(f"{full_filename}:{lineno}:{funcname}".encode()).hexdigest()[
        :12
    ]


def _row_id_from_pstats_key(key: tuple[str, int, str]) -> str:
    filename, lineno, funcname = key
    full_filename, _, funcname = _shorten_filename_function(filename, funcname)
    return _row_id(full_filename, lineno, funcname)


def build_profile(s: pstats.Stats, path: str) -> Profile:
    total_calls: int = s.total_calls  # type: ignore[attr-defined]
    total_time_ms = round(s.total_tt * 1000)  # type: ignore[attr-defined]
    stats: dict[tuple[str, int, str], Any] = s.stats  # type: ignore[attr-defined]
    rows = []
    rows_by_id = {}
    callers_map: dict[str, dict[str, Edge]] = {}
    callees_map: defaultdict[str, dict[str, Edge]] = defaultdict(dict)
    # Each file and function appears many times across rows and edges, so
    # cache the per-file and per-function work.
    shorten_cache: dict[str, str] = {}
    is_file_cache: dict[str, bool] = {}
    row_ids: dict[tuple[str, int, str], str] = {}

    for key, (_, calls, tottime, cumtime, _) in stats.items():
        filename, lineno, funcname = key
        if filename == "~":
            full_filename, short_filename, funcname = _shorten_filename_function(
                filename, funcname
            )
        else:
            full_filename = filename
            if filename not in shorten_cache:
                shorten_cache[filename] = _shorten_filename_function(
                    filename, funcname
                )[1]
            short_filename = shorten_cache[filename]
        row_id = row_ids[key] = _row_id(full_filename, lineno, funcname)
        if full_filename not in is_file_cache:
            is_file_cache[full_filename] = bool(full_filename) and os.path.isfile(
                full_filename
            )
        cumulative_ms = round(cumtime * 1_000)
        row = Row(
            id=row_id,
            calls=calls,
            calls_pct=min(100.0, calls / total_calls * 100) if total_calls else 0.0,
            internal_ms=round(tottime * 1_000),
            cumulative_ms=cumulative_ms,
            cumulative_ms_pct=min(100.0, cumulative_ms / total_time_ms * 100)
            if total_time_ms
            else 0.0,
            per_call_ms=round(cumtime * 1_000 / calls) if calls else 0,
            filename=short_filename,
            full_filename=full_filename,
            lineno=lineno,
            funcname=funcname,
            is_file=is_file_cache[full_filename],
        )
        rows.append(row)
        rows_by_id[row_id] = row
    # Much faster than pstats.Stats.sort_stats(), which uses a comparison
    # function with multiple keys.
    rows.sort(key=attrgetter("cumulative_ms"), reverse=True)

    for key, (*_, callers) in stats.items():
        if not callers:
            continue
        row_id = row_ids[key]
        row_callers = callers_map[row_id] = {}
        for caller_key, edge in callers.items():
            caller_id = row_ids.get(caller_key)
            if caller_id is None:
                caller_id = row_ids[caller_key] = _row_id_from_pstats_key(caller_key)
            row_callers[caller_id] = edge
            callees_map[caller_id][row_id] = edge

    return Profile(
        filename=path,
        total_calls=total_calls,
        total_time_ms=total_time_ms,
        rows=rows,
        rows_by_id=rows_by_id,
        callers_map=callers_map,
        callees_map=callees_map,
    )


def _edge_stats(edge: Edge) -> RowStats:
    calls, _, __, cumtime = edge
    cumulative_ms = round(cumtime * 1_000)
    total_calls = profile.total_calls
    total_time_ms = profile.total_time_ms
    return RowStats(
        calls=calls,
        calls_pct=min(100.0, calls / total_calls * 100) if total_calls else 0.0,
        internal_ms=None,
        cumulative_ms=cumulative_ms,
        cumulative_ms_pct=(
            min(100.0, cumulative_ms / total_time_ms * 100) if total_time_ms else 0.0
        ),
        per_call_ms=round(cumtime * 1_000 / calls) if calls else 0,
    )


def _build_edge_rows(
    edges: dict[str, Edge],
) -> list[tuple[Row, RowStats]]:
    result = [
        (row, _edge_stats(edge))
        for row_id, edge in edges.items()
        if (row := profile.rows_by_id.get(row_id)) is not None
    ]
    result.sort(key=lambda pair: pair[1].cumulative_ms, reverse=True)
    return result


PAGE_SIZE = 200

_VALID_SORT_COLS = {"calls", "internal_ms", "cumulative_ms", "per_call_ms"}


def _render_table(
    request: HttpRequest,
    rows: list[Row],
    template: str,
    extra_context: dict[str, Any],
    edge_stats: dict[str, RowStats] | None = None,
) -> HttpResponse:
    sort_param = request.GET.get("sort", "-cumulative_ms")
    sort_desc = not sort_param.startswith("+")
    sort_col = sort_param.lstrip("+-")
    if sort_col not in _VALID_SORT_COLS:
        sort_col = "cumulative_ms"
        sort_desc = True
        sort_param = "-cumulative_ms"

    q = request.GET.get("q", "").strip()
    includes = []
    excludes = []
    for query in q.split():
        if query.startswith("-") and len(query) > 1:
            excludes.append(query[1:])
        else:
            includes.append(query)
    filtered_rows = rows
    if includes or excludes:
        filtered_rows = [
            r
            for r in rows
            if all(query in r.filename or query in r.funcname for query in includes)
            and not any(
                query in r.filename or query in r.funcname for query in excludes
            )
        ]

    if edge_stats is None:
        sorted_rows = sorted(
            filtered_rows,
            key=lambda r: (getattr(r, sort_col), r.filename, r.lineno, r.funcname),
            reverse=sort_desc,
        )
    else:
        sorted_rows = sorted(
            filtered_rows,
            key=lambda r: (
                getattr(edge_stats[r.id], sort_col) or 0,
                r.filename,
                r.lineno,
                r.funcname,
            ),
            reverse=sort_desc,
        )

    try:
        offset = max(0, int(request.GET.get("offset", 0)))
    except ValueError:
        offset = 0
    page_rows = sorted_rows[offset : offset + PAGE_SIZE]

    next_url = None
    next_offset = offset + PAGE_SIZE
    if next_offset < len(sorted_rows):
        params: dict[str, str | int] = {"sort": sort_param, "offset": next_offset}
        if q:
            params["q"] = q
        next_url = request.path + "?" + urlencode(params)

    def col_config(key: str, label: str) -> dict[str, str]:
        config = {"key": key, "label": label}
        if sort_col == key:
            config["indicator"] = "↓" if sort_desc else "↑"
            config["next_sort"] = f"+{key}" if sort_desc else f"-{key}"
        else:
            config["indicator"] = ""
            config["next_sort"] = f"-{key}"
        return config

    context = {
        "profile": profile,
        "rows": page_rows,
        "first_page": offset == 0,
        "next_url": next_url,
        "q": q,
        "columns": [
            col_config("calls", "calls"),
            col_config("internal_ms", "internal ms"),
            col_config("cumulative_ms", "cumulative ms"),
            col_config("per_call_ms", "ms/call"),
        ],
        **extra_context,
    }
    if edge_stats is not None:
        context["rows_with_edges"] = [(r, edge_stats[r.id]) for r in page_rows]

    return render(request, template, context)


def index(request: HttpRequest) -> HttpResponse:
    return _render_table(request, profile.rows, "index.html", {})


def _callers_callees_view(
    request: HttpRequest,
    focal_row: Row,
    edges: dict[str, Edge],
    opposite_url: str,
    heading: str,
    opposite_label: str,
) -> HttpResponse:
    rows_with_edges = _build_edge_rows(edges)
    rows = [r for r, _ in rows_with_edges]
    edge_stats: dict[str, RowStats] = {r.id: e for r, e in rows_with_edges}

    return _render_table(
        request,
        rows,
        "callers_callees.html",
        {
            "focal_row": focal_row,
            "heading": heading,
            "opposite_label": opposite_label,
            "opposite_url": opposite_url,
        },
        edge_stats=edge_stats,
    )


@require_GET
def callers_view(request: HttpRequest, row_id: str) -> HttpResponse:
    focal_row = profile.rows_by_id.get(row_id)
    if focal_row is None:
        raise Http404()
    return _callers_callees_view(
        request,
        focal_row,
        profile.callers_map.get(row_id, {}),
        opposite_url=f"/callees/{row_id}/",
        heading="Callers",
        opposite_label="view callees →",
    )


@require_GET
def callees_view(request: HttpRequest, row_id: str) -> HttpResponse:
    focal_row = profile.rows_by_id.get(row_id)
    if focal_row is None:
        raise Http404()
    return _callers_callees_view(
        request,
        focal_row,
        profile.callees_map.get(row_id, {}),
        opposite_url=f"/callers/{row_id}/",
        heading="Callees",
        opposite_label="← view callers",
    )


_LOCAL_HOSTS = {"127.0.0.1", "localhost", "[::1]"}


@require_POST
def open_in_editor(request: HttpRequest, row_id: str) -> HttpResponse:
    # This view runs a program, so only accept requests from our own pages.
    # Websites can send cross-origin POSTs to localhost, and DNS rebinding can
    # make another hostname resolve here.
    host = request.get_host().rsplit(":", 1)[0]
    if host not in _LOCAL_HOSTS:
        return HttpResponseForbidden("Invalid host.")
    if request.headers.get("Sec-Fetch-Site", "same-origin") != "same-origin":
        return HttpResponseForbidden("Cross-site request.")
    origin = request.headers.get("Origin")
    if origin is not None and origin != f"{request.scheme}://{request.get_host()}":
        return HttpResponseForbidden("Cross-origin request.")

    row = profile.rows_by_id.get(row_id)
    if row is None or not row.is_file:
        raise Http404()

    try:
        launch_editor(row.full_filename, row.lineno)
    except LaunchEditorError as exc:
        return HttpResponseBadRequest(str(exc))

    return HttpResponse(status=204)


@require_GET
def file(request: HttpRequest, *, filename: str) -> FileResponse:
    return FileResponse(
        resource_files("profiling_explorer")
        .joinpath("static")
        .joinpath(filename)
        .open("rb"),
    )


@require_GET
def favicon(request: HttpRequest) -> HttpResponse:
    return HttpResponse(
        (
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
            + '<text y=".9em" font-size="90">🗺️</text>'
            + "</svg>"
        ),
        content_type="image/svg+xml",
    )
