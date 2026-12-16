"""Business rules that must hold in code, not only in documentation.

Rules:
- Management assigns tasks in OpenProject. The bot never deletes a work package, and never edits anything except a
  work package's status, its dates, its progress fields (Work, Remaining work, % Complete, and the Description of a
  completed, closed or rejected task) and, when an employee gives their own task to someone OpenProject allows
  (approved by the TL, off unless DTB_REASSIGN_ENABLED), its assignee.
- The bot creates a work package only when an employee adds a task for work they did that was not assigned to them
  (approved by the TL, off unless DTB_CREATE_TASKS_ENABLED). It is always assigned to that employee, in a project
  they belong to, and OpenProject must accept it in a validation-only check first.
- The bot creates time entries. It never edits or deletes them.
- The bot posts a comment on a work package only to carry the proof link an employee typed (POST .../activities).
  It never edits or deletes a comment.
- The only OpenProject writes are: POST a time entry, POST a new work package, POST a comment, and PATCH a work
  package (status, dates, progress or assignee).
"""

import inspect
import re
from pathlib import Path

import daily_task_bot.clients.openproject as openproject_module
from daily_task_bot.clients.openproject import OpenProjectClient

SRC = Path(__file__).resolve().parent.parent / "src" / "daily_task_bot"
OP_SOURCE = (SRC / "clients" / "openproject.py").read_text(encoding="utf-8")
PERMITTED_WRITES = {
    ("POST", "/api/v3/time_entries"),
    ("POST", "/api/v3/projects/{project_id}/work_packages"),
    ("POST", "/api/v3/work_packages/{work_package_id}/activities"),
    ("PATCH", "/api/v3/work_packages/{work_package_id}"),
}


def test_only_permitted_openproject_write_paths_exist():
    found = {
        (verb, path)
        for verb, path in re.findall(
            r'_send\(\s*"(POST|PUT|PATCH|DELETE)"\s*,\s*f?"([^"]+)"', OP_SOURCE
        )
    }
    assert found == PERMITTED_WRITES, found


def test_put_and_delete_are_never_used_anywhere():
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        for verb in ("PUT", "DELETE"):
            assert f'"{verb}"' not in text, f"{verb} found in {path.name}"


def test_patch_is_used_only_by_the_status_update_in_the_openproject_client():
    for path in SRC.rglob("*.py"):
        text = path.read_text(encoding="utf-8")
        if '"PATCH"' in text:
            assert path.name == "openproject.py", f"PATCH found in {path.name}"
    assert text_of_method("update_work_package_status").count('"PATCH"') == 1
    assert text_of_method("update_work_package_progress").count('"PATCH"') == 1
    assert text_of_method("update_work_package_dates").count('"PATCH"') == 1
    assert text_of_method("update_work_package_assignee").count('"PATCH"') == 1


def test_only_five_work_package_mutation_methods_exist_create_status_dates_progress_and_assignee():
    mutators = [
        name for name, _ in inspect.getmembers(OpenProjectClient, inspect.isfunction)
        if re.search(r"(create|update|assign|reassign|delete|move|patch|edit)", name, re.IGNORECASE)
        and "work_package" in name.lower()
    ]
    assert sorted(mutators) == ["create_work_package", "update_work_package_assignee",
                                "update_work_package_dates", "update_work_package_progress",
                                "update_work_package_status"], mutators


def test_the_progress_patch_body_is_limited_to_the_progress_fields_and_the_status():
    body = text_of_method("update_work_package_progress")
    keys = set(re.findall(r'"(\w+)":', body[body.index("body"):]))
    assert keys <= {"lockVersion", "estimatedTime", "remainingTime", "percentageDone", "description", "raw",
                    "status", "href"}, keys  # the status link rides along so status and progress go in one request


def test_the_comment_body_is_only_the_comment_and_the_methods_are_the_only_ones():
    body = text_of_method("add_work_package_comment")
    keys = set(re.findall(r'"(\w+)":', body[body.index("body"):]))
    assert keys == {"comment", "raw"}, keys
    assert body.count('"POST"') == 1 and "WritesDisabledError" in body
    members = {name for name, _ in inspect.getmembers(OpenProjectClient, inspect.isfunction)}
    assert {m for m in members if "comment" in m} == {"add_work_package_comment", "list_work_package_comments"}
    assert "_send(" not in text_of_method("list_work_package_comments")


def test_the_dates_patch_body_is_limited_to_the_two_dates():
    body = text_of_method("update_work_package_dates")
    keys = set(re.findall(r'"(\w+)":', body[body.index("body"):]))
    assert keys <= {"lockVersion", "startDate", "dueDate"}, keys


def test_the_assignee_patch_body_is_limited_to_the_assignee():
    body = text_of_method("update_work_package_assignee")
    keys = set(re.findall(r'"(\w+)":', body[body.index("body"):]))
    assert keys <= {"lockVersion", "_links", "assignee", "href"}, keys


def test_the_assignee_list_is_read_only():
    body = text_of_method("get_available_assignees")
    assert "_send(" not in body and "_post_json(" not in body and "self._get(" in body


def test_the_create_body_is_limited_to_the_title_description_dates_type_and_assignee():
    body = text_of_method("create_work_package")
    keys = set(re.findall(r'"(\w+)":', body[body.index("body"):]))
    assert keys <= {"subject", "startDate", "dueDate", "description", "raw", "_links", "type", "assignee",
                    "href"}, keys
    assert body.count('"POST"') == 1 and "WritesDisabledError" in body


def test_the_create_call_is_made_only_by_the_add_a_task_flow_after_a_validation_check():
    callers = [p.name for p in SRC.rglob("*.py") if p.name != "openproject.py"
               and ".create_work_package(" in p.read_text(encoding="utf-8")]
    assert callers == ["chat_events.py"], callers
    flow = (SRC / "services" / "chat_events.py").read_text(encoding="utf-8")
    assert flow.count(".create_work_package(") == 1
    assert flow.index(".validate_new_work_package(") < flow.index(".create_work_package(")


def test_the_project_type_and_membership_lookups_are_read_only():
    for name in ("get_project_types", "list_user_project_ids"):
        body = text_of_method(name)
        assert "_send(" not in body and "_post_json(" not in body and "self._get(" in body, name


def test_the_status_patch_body_is_limited_to_the_status():
    body = text_of_method("update_work_package_status")
    keys = set(re.findall(r'"(\w+)":', body[body.index("body"):]))
    assert keys <= {"lockVersion", "_links", "status", "href"}, keys


def test_no_time_entry_edit_or_delete_methods_exist():
    members = {name for name, _ in inspect.getmembers(OpenProjectClient, inspect.isfunction)}
    assert "create_time_entry" in members
    assert not any(re.search(r"(update|delete|edit).*time_entr", m) for m in members)


def test_no_assignment_helper_exists_outside_the_client_class():
    """The one reviewed assignee write is a method of the client. Nothing else in the module may assign."""
    assert not [n for n in dir(openproject_module) if re.search(r"assign", n, re.IGNORECASE)]


def text_of_method(name: str) -> str:
    start = OP_SOURCE.index(f"async def {name}(")
    nxt = OP_SOURCE.find("\n    async def ", start + 1)
    return OP_SOURCE[start:nxt if nxt != -1 else None]


def test_the_form_validation_post_is_used_only_for_the_allowed_status_and_new_task_checks():
    """The form POST persists nothing. It must only be used to read allowed statuses and to check a new task."""
    text = OP_SOURCE
    assert text.count("_post_json(") == 3  # one definition, two calls
    owners = set()
    for match in re.finditer(r"await self\._post_json\(", text):
        owner = text.rfind("    async def ", 0, match.start())
        owners.add(re.match(r"    async def (\w+)\(", text[owner:]).group(1))
    assert owners == {"get_allowed_status_ids", "validate_new_work_package"}, owners
    assert "/work_packages/form" in text_of_method("validate_new_work_package")
    assert "/form" in text_of_method("get_allowed_status_ids")
