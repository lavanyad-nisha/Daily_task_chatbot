"""Read-only OpenProject API v3 client.

Only GET requests are made. Authentication uses HTTP Basic with the username "apikey"
and the API key as the password, as documented by OpenProject.
"""

import json
import re
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from daily_task_bot.domain.models import WorkPackage
from daily_task_bot.domain.progress import iso_duration_to_hours

PAGE_SIZE = 100


@dataclass(frozen=True)
class Status:
    id: int
    name: str
    is_closed: bool


def _error_fields(response: httpx.Response) -> tuple[str | None, str | None]:
    """Pull OpenProject's error identifier and message. Ignores anything else in the body."""
    try:
        body = response.json()
    except ValueError:
        return None, None
    if not isinstance(body, dict):
        return None, None
    identifier = body.get("errorIdentifier")
    message = body.get("message")
    return (identifier if isinstance(identifier, str) else None,
            message if isinstance(message, str) else None)


def _id_from_href(href: str | None) -> int | None:
    if not href:
        return None
    try:
        return int(href.rstrip("/").rsplit("/", 1)[-1])
    except ValueError:
        return None


def _parse_date(value: str | None) -> date | None:
    """OpenProject dates are ISO "YYYY-MM-DD" strings, or null when not set."""
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


def _membership_from_element(element: dict[str, Any]) -> "MembershipRecord | None":
    """Read one membership. None for group principals or when the project or user is unknown."""
    links = element.get("_links", {})
    principal_href = links.get("principal", {}).get("href") or ""
    if "/users/" not in principal_href:
        return None
    project_id = _id_from_href(links.get("project", {}).get("href"))
    user_id = _id_from_href(principal_href)
    if project_id is None or user_id is None:
        return None
    roles = [r.get("name") for r in element.get("_embedded", {}).get("roles", [])
             if isinstance(r, dict) and r.get("name")]
    if not roles:
        roles = [r.get("title") for r in links.get("roles", [])
                 if isinstance(r, dict) and r.get("title")]
    return MembershipRecord(project_id=project_id, user_id=user_id,
                            role_names=tuple(sorted({r.strip() for r in roles if r.strip()})))


@dataclass(frozen=True)
class TimeEntrySnapshot:
    """A read-only view of an existing OpenProject time entry."""

    id: int
    comment: str
    hours: str | None
    spent_on: str | None
    work_package_id: int | None
    user_id: int | None


class OpenProjectError(Exception):
    """Base class for OpenProject client errors."""


class WritesDisabledError(OpenProjectError):
    """Raised when a write is attempted while writes are disabled. No request is sent."""


class OpenProjectHttpError(OpenProjectError):
    """An HTTP error response. Carries the status, never the request body or credentials."""

    def __init__(self, status: int, identifier: str | None, message: str | None):
        self.status = status
        self.identifier = identifier
        self.message = message
        super().__init__(f"OpenProject returned {status} {identifier or ''}: {message or ''}".strip())


class OpenProjectTransportError(OpenProjectError):
    """A network failure or timeout. The outcome of a write may be unknown."""


@dataclass(frozen=True)
class WorkPackageDetail:
    id: int
    assignee_id: int | None
    status_is_closed: bool
    status_id: int | None = None
    lock_version: int | None = None
    # True only when OpenProject lists an update link for the API user on this work package.
    # Absent or unknown = False, so the bot does not attempt the change.
    can_update: bool = False
    start_date: date | None = None
    due_date: date | None = None
    project_id: int | None = None
    spent_hours: Decimal | None = None  # all time entries on the task, from OpenProject's spentTime
    description_raw: str | None = None
    estimated_hours: Decimal | None = None  # Work
    subject: str | None = None
    project_name: str | None = None


@dataclass(frozen=True)
class StatusChange:
    """A status change someone made directly in OpenProject, for one work package on one day."""

    work_package_id: int
    subject: str
    project_id: int | None
    from_status: str
    to_status: str
    project_name: str | None = None


# OpenProject writes the change as text in the activity details. Verified on the live instance
# (English): "Status changed from In progress to Closed". The first activity says "Status set to ...".
_STATUS_CHANGED = re.compile(r"^Status changed from (.+?) to (.+)$")


def status_changes_by_user(activities: list[dict[str, Any]], user_id: int, day: date,
                           timezone: str) -> tuple[str, str] | None:
    """(first old status, last new status) for the changes this user made on this local day, or None.

    A task changed twice in a day gives one pair. A change that ends where it began gives None.
    """
    tz = ZoneInfo(timezone)
    found: list[tuple[datetime, str, str]] = []
    for activity in activities:
        who = _id_from_href(((activity.get("_links") or {}).get("user") or {}).get("href"))
        created = activity.get("createdAt")
        if who != user_id or not created:
            continue
        at = datetime.fromisoformat(created).astimezone(tz)
        if at.date() != day:
            continue
        for detail in activity.get("details") or []:
            match = _STATUS_CHANGED.match(str(detail.get("raw") or ""))
            if match:
                found.append((at, match.group(1), match.group(2)))
    if not found:
        return None
    found.sort(key=lambda item: item[0])
    first, last = found[0][1], found[-1][2]
    return None if first == last else (first, last)


@dataclass(frozen=True)
class MembershipRecord:
    """One user's membership on one project, with the role names they hold there."""

    project_id: int
    user_id: int
    role_names: tuple[str, ...]


@dataclass(frozen=True)
class ProjectRecord:
    """One OpenProject project, reduced to what client setup needs."""

    id: int
    name: str
    parent_id: int | None


class OpenProjectClient:
    def __init__(
        self,
        base_url: str,
        api_key: str,
        transport: httpx.AsyncBaseTransport | None = None,
        *,
        writes_enabled: bool = False,
    ):
        # Writes are off unless explicitly enabled. This gate sits in the client, so no
        # caller can write by accident, even if the API-level gate is bypassed.
        self._writes_enabled = writes_enabled
        self._http = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            auth=httpx.BasicAuth("apikey", api_key),
            headers={"Accept": "application/json"},
            timeout=30.0,
            transport=transport,
        )

    async def aclose(self) -> None:
        await self._http.aclose()

    async def __aenter__(self) -> "OpenProjectClient":
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _get(self, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        response = await self._send("GET", path, params=params)
        return response.json()

    async def _send(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._http.request(method, path, **kwargs)
        except httpx.TransportError as exc:
            raise OpenProjectTransportError(f"{method} {path} failed: {type(exc).__name__}") from exc
        if response.status_code >= 400:
            identifier, message = _error_fields(response)
            raise OpenProjectHttpError(response.status_code, identifier, message)
        return response

    async def create_time_entry(self, payload: dict[str, Any]) -> int:
        """POST /api/v3/time_entries. Returns the new time entry ID.

        Refuses to send anything unless the client was created with writes_enabled=True.
        """
        if not self._writes_enabled:
            raise WritesDisabledError("writes are disabled for this client; no request was sent")
        response = await self._send("POST", "/api/v3/time_entries", json=payload)
        body = response.json()
        time_entry_id = body.get("id")
        if not isinstance(time_entry_id, int):
            raise OpenProjectHttpError(response.status_code, "MissingId", "response had no time entry id")
        return time_entry_id

    async def get_work_package(
        self, work_package_id: int, statuses: dict[int, Status] | None = None
    ) -> WorkPackageDetail | None:
        """GET one work package. Returns None when it does not exist or is not visible.

        The closed flag comes from the embedded status when present, otherwise from the
        statuses map. Without either, closed is unknown and the caller must not assume open.
        """
        try:
            data = await self._get(f"/api/v3/work_packages/{work_package_id}")
        except OpenProjectHttpError as exc:
            if exc.status == 404:
                return None
            raise
        links = data.get("_links", {})
        embedded_status = data.get("_embedded", {}).get("status")
        if embedded_status is not None and "isClosed" in embedded_status:
            closed = bool(embedded_status["isClosed"])
        else:
            status_id = _id_from_href(links.get("status", {}).get("href"))
            known = (statuses or {}).get(status_id) if status_id is not None else None
            if known is None:
                raise OpenProjectError(f"work package {work_package_id}: closed state unknown")
            closed = known.is_closed
        return WorkPackageDetail(
            id=data["id"],
            assignee_id=_id_from_href(links.get("assignee", {}).get("href")),
            status_is_closed=closed,
            status_id=_id_from_href(links.get("status", {}).get("href")),
            lock_version=data.get("lockVersion"),
            can_update="updateImmediately" in links,
            start_date=_parse_date(data.get("startDate")),
            due_date=_parse_date(data.get("dueDate")),
            project_id=_id_from_href(links.get("project", {}).get("href")),
            spent_hours=iso_duration_to_hours(data.get("spentTime")),
            estimated_hours=iso_duration_to_hours(data.get("estimatedTime")),
            description_raw=(data.get("description") or {}).get("raw"),
            subject=data.get("subject"),
            project_name=(links.get("project") or {}).get("title"),
        )

    async def get_allowed_status_ids(self, work_package_id: int, *, lock_version: int) -> set[int]:
        """Statuses OpenProject allows for this work package right now, from its update form.

        This is a validation-only POST to the work package's update form. OpenProject does not save
        anything from it. The body contains only the current lock version. Used before a PATCH,
        and to offer choices in the DSR form. Raises if the response has no status list.
        """
        data = await self._post_json(
            f"/api/v3/work_packages/{work_package_id}/form", {"lockVersion": lock_version}
        )
        status_prop = data.get("_embedded", {}).get("schema", {}).get("status", {})
        allowed = status_prop.get("_links", {}).get("allowedValues")
        if not isinstance(allowed, list):
            raise OpenProjectError(f"work package {work_package_id}: allowed statuses not returned")
        ids: set[int] = set()
        for item in allowed:
            status_id = _id_from_href(item.get("href") if isinstance(item, dict) else None)
            if status_id is not None:
                ids.add(status_id)
        return ids

    async def _post_json(self, path: str, body: dict[str, Any]) -> dict[str, Any]:
        response = await self._send("POST", path, json=body)
        return response.json()

    async def update_work_package_status(
        self, work_package_id: int, *, lock_version: int, status_id: int
    ) -> None:
        """PATCH the status of one work package. The body carries only the lock version and status.

        OpenProject rejects the change (422) if its workflow does not allow it, and returns 409
        if the work package changed since it was read. Both are classified by the caller.
        """
        if not self._writes_enabled:
            raise WritesDisabledError("writes are disabled for this client; no request was sent")
        body = {
            "lockVersion": lock_version,
            "_links": {"status": {"href": f"/api/v3/statuses/{status_id}"}},
        }
        await self._send("PATCH", f"/api/v3/work_packages/{work_package_id}", json=body)

    async def update_work_package_progress(
        self, work_package_id: int, *, lock_version: int, estimated_time: str | None, remaining_time: str | None,
        percentage_done: int, description: str | None = None, status_id: int | None = None,
    ) -> None:
        """PATCH the progress fields of one work package: Work, Remaining work (each only when given),
        % Complete and, when given, the Description and the status (so a status change and the progress go in
        one request). The body carries only the lock version and these fields."""
        if not self._writes_enabled:
            raise WritesDisabledError("writes are disabled for this client; no request was sent")
        body: dict[str, Any] = {
            "lockVersion": lock_version,
            "percentageDone": percentage_done,
        }
        if estimated_time is not None:
            body["estimatedTime"] = estimated_time
        if remaining_time is not None:
            body["remainingTime"] = remaining_time
        if description is not None:
            body["description"] = {"raw": description}
        if status_id is not None:
            body["_links"] = {"status": {"href": f"/api/v3/statuses/{status_id}"}}
        await self._send("PATCH", f"/api/v3/work_packages/{work_package_id}", json=body)

    async def list_work_package_comments(self, work_package_id: int) -> list[str]:
        """The text of the comments on one work package (GET only), to find a comment this bot already posted."""
        data = await self._get(f"/api/v3/work_packages/{work_package_id}/activities")
        texts: list[str] = []
        for item in (data.get("_embedded") or {}).get("elements") or []:
            raw = (item.get("comment") or {}).get("raw")
            if raw:
                texts.append(str(raw))
        return texts

    async def add_work_package_comment(self, work_package_id: int, text: str) -> None:
        """POST one comment on a work package (shown under its Activity). The body carries only the comment."""
        if not self._writes_enabled:
            raise WritesDisabledError("writes are disabled for this client; no request was sent")
        body = {"comment": {"raw": text}}
        await self._send("POST", f"/api/v3/work_packages/{work_package_id}/activities", json=body)

    async def update_work_package_dates(self, work_package_id: int, *, lock_version: int,
                                        start_date: date | None = None, due_date: date | None = None) -> None:
        """PATCH the start and/or due date of one work package. The body carries only the lock version and
        the dates that were given."""
        if not self._writes_enabled:
            raise WritesDisabledError("writes are disabled for this client; no request was sent")
        body: dict[str, Any] = {"lockVersion": lock_version}
        if start_date is not None:
            body.update({"startDate": start_date.isoformat()})
        if due_date is not None:
            body.update({"dueDate": due_date.isoformat()})
        await self._send("PATCH", f"/api/v3/work_packages/{work_package_id}", json=body)

    async def update_work_package_assignee(self, work_package_id: int, *, lock_version: int,
                                           assignee_id: int) -> None:
        """PATCH the assignee of one work package. The body carries only the lock version and the new assignee.
        OpenProject refuses (422) a person who is not allowed to be assigned to it."""
        if not self._writes_enabled:
            raise WritesDisabledError("writes are disabled for this client; no request was sent")
        body = {
            "lockVersion": lock_version,
            "_links": {"assignee": {"href": f"/api/v3/users/{assignee_id}"}},
        }
        await self._send("PATCH", f"/api/v3/work_packages/{work_package_id}", json=body)

    async def create_work_package(self, project_id: int, *, subject: str, type_id: int, assignee_id: int,
                                  start_date: date, due_date: date, description: str | None = None) -> int:
        """POST one new work package in a project and return its ID. This is the only way the bot creates work.

        The body carries only the title, the description, the two dates, the type and the assignee. Check it
        first with validate_new_work_package: OpenProject refuses (422) a person who may not be assigned here.
        """
        if not self._writes_enabled:
            raise WritesDisabledError("writes are disabled for this client; no request was sent")
        body: dict[str, Any] = {
            "subject": subject,
            "startDate": start_date.isoformat(),
            "dueDate": due_date.isoformat(),
            "_links": {"type": {"href": f"/api/v3/types/{type_id}"},
                       "assignee": {"href": f"/api/v3/users/{assignee_id}"}},
        }
        if description:
            body["description"] = {"raw": description}
        response = await self._send("POST", f"/api/v3/projects/{project_id}/work_packages", json=body)
        created_id = response.json().get("id")
        if not isinstance(created_id, int):
            raise OpenProjectError("OpenProject created a task but did not return its ID")
        return created_id

    async def validate_new_work_package(self, project_id: int, *, subject: str, type_id: int, assignee_id: int,
                                        start_date: date, due_date: date,
                                        description: str | None = None) -> dict[str, str]:
        """Ask OpenProject whether this task would be accepted. Validation only: nothing is saved.

        Returns {field: message} for each problem, empty when the task would be accepted.
        """
        body: dict[str, Any] = {
            "subject": subject,
            "startDate": start_date.isoformat(),
            "dueDate": due_date.isoformat(),
            "_links": {"type": {"href": f"/api/v3/types/{type_id}"},
                       "assignee": {"href": f"/api/v3/users/{assignee_id}"}},
        }
        if description:
            body["description"] = {"raw": description}
        data = await self._post_json(f"/api/v3/projects/{project_id}/work_packages/form", body)
        errors = data.get("_embedded", {}).get("validationErrors") or {}
        return {str(field): str((detail or {}).get("message") or "not accepted") for field, detail in errors.items()}

    async def get_project_types(self, project_id: int) -> list[tuple[int, str]]:
        """(ID, name) of the work package types a project allows. Read only."""
        data = await self._get(f"/api/v3/projects/{project_id}/types")
        return [(t["id"], str(t.get("name") or "")) for t in data.get("_embedded", {}).get("elements", [])
                if isinstance(t.get("id"), int)]

    async def list_user_project_ids(self, user_id: int) -> set[int]:
        """IDs of the projects this user is a member of (as a user, not through a group). Read only."""
        flt = json.dumps([{"principal": {"operator": "=", "values": [str(user_id)]}}])
        found: set[int] = set()
        page = 1
        while True:
            data = await self._get("/api/v3/memberships",
                                   params={"pageSize": PAGE_SIZE, "offset": page, "filters": flt})
            elements = data.get("_embedded", {}).get("elements", [])
            for element in elements:
                record = _membership_from_element(element)
                if record is not None and record.user_id == user_id:
                    found.add(record.project_id)
            if not elements or page * PAGE_SIZE >= data.get("total", 0):
                return found
            page += 1

    async def get_available_assignees(self, work_package_id: int) -> list[tuple[int, str]]:
        """(user ID, name) of the people OpenProject allows as assignee of this work package: members of its
        project who can be assigned. Read only. Users only, so groups and placeholder users are left out."""
        data = await self._get(f"/api/v3/work_packages/{work_package_id}/available_assignees",
                               params={"pageSize": 200})
        people: list[tuple[int, str]] = []
        for item in data.get("_embedded", {}).get("elements", []):
            user_id, name = item.get("id"), str(item.get("name") or "").strip()
            if item.get("_type", "User") != "User" or item.get("status", "active") != "active":
                continue
            if isinstance(user_id, int) and name:
                people.append((user_id, name))
        return sorted(people, key=lambda p: (p[1].casefold(), p[0]))

    async def get_statuses(self) -> dict[int, Status]:
        data = await self._get("/api/v3/statuses")
        elements = data.get("_embedded", {}).get("elements", [])
        return {
            s["id"]: Status(id=s["id"], name=s["name"], is_closed=bool(s.get("isClosed")))
            for s in elements
        }

    async def get_open_work_packages(
        self, statuses: dict[int, Status], project_ids: list[int] | None = None,
        assignee_id: int | None = None,
    ) -> list[WorkPackage]:
        """Fetch all open work packages, optionally limited to some projects.

        Uses the "status_id" filter with operator "o" (open), so closed items are not
        downloaded at all. The status flag is still checked locally as a safety net.
        """
        filters: list[dict[str, Any]] = [{"status_id": {"operator": "o", "values": []}}]
        if project_ids:
            filters.append({"project": {"operator": "=", "values": [str(p) for p in project_ids]}})
        if assignee_id is not None:
            # Let OpenProject return only this person's tasks (one page) instead of all ~1,000.
            filters.append({"assignee": {"operator": "=", "values": [str(assignee_id)]}})

        results: list[WorkPackage] = []
        page = 1
        while True:
            data = await self._get(
                "/api/v3/work_packages",
                params={
                    "filters": json.dumps(filters),
                    "pageSize": PAGE_SIZE,
                    "offset": page,  # OpenProject uses 1-based page numbers here
                },
            )
            elements = data.get("_embedded", {}).get("elements", [])
            results.extend(self._to_work_package(e, statuses) for e in elements)
            if not elements or page * PAGE_SIZE >= data.get("total", 0):
                break
            page += 1
        return [wp for wp in results if not wp.status_is_closed]

    async def list_status_changes(self, user_id: int, day: date, timezone: str,
                                  statuses: dict[int, Status]) -> list[StatusChange]:
        """Status changes this user made directly in OpenProject on this local day. Read-only.

        Looks at the user's assigned work packages (any status, closed ones too) that were updated around
        that day, and reads each one's activity. Changes made through the bot use the bot's own account, so
        they are not counted here.
        """
        filters = [
            {"assignee": {"operator": "=", "values": [str(user_id)]}},
            {"updatedAt": {"operator": "<>d", "values": [(day - timedelta(days=1)).isoformat(),
                                                        (day + timedelta(days=1)).isoformat()]}},
        ]
        packages: list[WorkPackage] = []
        page = 1
        while True:
            data = await self._get("/api/v3/work_packages", params={
                "filters": json.dumps(filters), "pageSize": PAGE_SIZE, "offset": page})
            elements = data.get("_embedded", {}).get("elements", [])
            packages.extend(self._to_work_package(e, statuses) for e in elements)
            if not elements or page * PAGE_SIZE >= data.get("total", 0):
                break
            page += 1
        changes: list[StatusChange] = []
        for wp in packages:
            activities: list[dict[str, Any]] = []
            page = 1
            while True:
                data = await self._get(f"/api/v3/work_packages/{wp.id}/activities",
                                       params={"pageSize": PAGE_SIZE, "offset": page})
                elements = data.get("_embedded", {}).get("elements", [])
                activities.extend(elements)
                if not elements or page * PAGE_SIZE >= data.get("total", 0):
                    break
                page += 1
            pair = status_changes_by_user(activities, user_id, day, timezone)
            if pair is not None:
                changes.append(StatusChange(wp.id, wp.subject, wp.project_id, pair[0], pair[1], wp.project_name))
        return changes

    @staticmethod
    def _to_work_package(element: dict[str, Any], statuses: dict[int, Status]) -> WorkPackage:
        links = element.get("_links", {})
        embedded = element.get("_embedded", {})
        status_id = _id_from_href(links.get("status", {}).get("href"))
        status = statuses.get(status_id) if status_id is not None else None
        embedded_status = embedded.get("status", {})

        status_name = (status.name if status else None) or embedded_status.get("name", "Unknown")
        is_closed = status.is_closed if status else bool(embedded_status.get("isClosed"))
        priority = embedded.get("priority") or {}
        project = embedded.get("project") or {}

        return WorkPackage(
            id=element["id"],
            subject=element.get("subject", ""),
            project_name=project.get("name"),
            project_id=_id_from_href(links.get("project", {}).get("href")),
            status_name=status_name,
            status_is_closed=is_closed,
            priority_name=priority.get("name"),
            assignee_id=_id_from_href(links.get("assignee", {}).get("href")),
            status_id=status_id,
            start_date=_parse_date(element.get("startDate")),
            due_date=_parse_date(element.get("dueDate")),
            lock_version=element.get("lockVersion"),
        )

    async def list_projects(self) -> list[ProjectRecord]:
        """GET /api/v3/projects, all pages. Read-only. Used to find clients and their sub-projects."""
        results: list[ProjectRecord] = []
        page = 1
        while True:
            data = await self._get("/api/v3/projects", params={"pageSize": PAGE_SIZE, "offset": page})
            elements = data.get("_embedded", {}).get("elements", [])
            for element in elements:
                links = element.get("_links") or {}
                parent = links.get("parent") or {}
                results.append(ProjectRecord(
                    id=element["id"],
                    name=element.get("name") or "",
                    parent_id=_id_from_href(parent.get("href")),
                ))
            if not elements or page * PAGE_SIZE >= data.get("total", 0):
                break
            page += 1
        return results

    async def list_user_memberships(self) -> list[MembershipRecord]:
        """GET /api/v3/memberships, all pages. Read-only. User principals only (groups are skipped).

        Roles come from the embedded role names when OpenProject sends them, otherwise from the
        role link titles. A membership with no role names is returned with an empty tuple.
        """
        results: list[MembershipRecord] = []
        page = 1
        while True:
            data = await self._get(
                "/api/v3/memberships", params={"pageSize": PAGE_SIZE, "offset": page}
            )
            elements = data.get("_embedded", {}).get("elements", [])
            for element in elements:
                record = _membership_from_element(element)
                if record is not None:
                    results.append(record)
            if not elements or page * PAGE_SIZE >= data.get("total", 0):
                break
            page += 1
        return results

    async def list_time_entries(self, filters: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """GET /api/v3/time_entries with the given filters, following all pages. Read-only."""
        results: list[dict[str, Any]] = []
        page = 1
        while True:
            data = await self._get(
                "/api/v3/time_entries",
                params={
                    "filters": json.dumps(filters),
                    "pageSize": PAGE_SIZE,
                    "offset": page,
                },
            )
            elements = data.get("_embedded", {}).get("elements", [])
            results.extend(elements)
            if not elements or page * PAGE_SIZE >= data.get("total", 0):
                return results
            page += 1

    async def find_time_entry_candidates(
        self, *, work_package_id: int, user_id: int, spent_on: date
    ) -> list[TimeEntrySnapshot]:
        """Existing entries for one work package, one user and one day.

        Uses only filters the live instance accepts (verified read-only): entity_type,
        entity_id, user_id and spent_on. OpenProject has no comment filter, so the caller must
        check comments for the DSR marker.
        """
        day = spent_on.isoformat()
        filters = [
            {"entity_type": {"operator": "=", "values": ["WorkPackage"]}},
            {"entity_id": {"operator": "=", "values": [str(work_package_id)]}},
            {"user_id": {"operator": "=", "values": [str(user_id)]}},
            {"spent_on": {"operator": "<>d", "values": [day, day]}},
        ]
        elements = await self.list_time_entries(filters)
        return [_to_time_entry_snapshot(e) for e in elements]


def _to_time_entry_snapshot(element: dict[str, Any]) -> TimeEntrySnapshot:
    links = element.get("_links", {})
    comment = (element.get("comment") or {}).get("raw") or ""
    return TimeEntrySnapshot(
        id=element["id"],
        comment=comment,
        hours=element.get("hours"),
        spent_on=element.get("spentOn"),
        work_package_id=_id_from_href(links.get("entity", {}).get("href")),
        user_id=_id_from_href(links.get("user", {}).get("href")),
    )
