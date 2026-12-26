# Business rules and workflow status

## Rule

Management assigns tasks in OpenProject. The bot never deletes work packages, and never changes
anything on a work package except its status, its start and due dates, its progress fields (below) and, when an
employee gives their own task to someone else (below, approved by the TL, off until `DTB_REASSIGN_ENABLED`), its
assignee. The one thing it creates is a task an employee adds for work that was not assigned to them (below,
approved by the TL, off until `DTB_CREATE_TASKS_ENABLED`), always assigned to that employee.
The bot uses AI in two places, both with Claude Haiku 5.5 (`claude-haiku-5-5`), approved by the TL:
summarising an employee's DSR text for the project Chat space (below), and reading free-text task
updates in private chats (see "Free-text task updates"). Only the work-description text is
sent. No IDs, names, emails or Chat IDs. The AI is the first choice for every summary. If the AI
fails for a summary (timeout, error, refusal or empty reply), that one summary uses a rule-based
shortening. The next summary tries the AI again. Each posted message records how many of its
summaries were AI and how many were rule-based. The AI never chooses tasks, statuses, hours,
projects or spaces.

The only OpenProject writes the bot performs:
- creating a time entry for a confirmed DSR entry (`POST /api/v3/time_entries`)
- changing a work package's status, when the employee chose one in the DSR form
  (`PATCH /api/v3/work_packages/{id}`, body limited to the lock version and status)
- changing a work package's start and/or due date, when the employee picked a different one on a form
  (`PATCH /api/v3/work_packages/{id}`, body limited to the lock version, `startDate` and `dueDate`), see
  "Due dates" below
- updating a work package's progress fields (`PATCH /api/v3/work_packages/{id}`, body limited to the lock
  version, Work, Remaining work, % Complete and Description), see "Progress fields" below
- adding a comment to a work package, only to carry the proof link an employee typed
  (`POST /api/v3/work_packages/{id}/activities`, body limited to the comment), see "Proof link" below
- changing a work package's assignee, when the assigned employee gives the task to someone else from Chat
  (`PATCH /api/v3/work_packages/{id}`, body limited to the lock version and the new assignee), see
  "Reassigning a task" below

Status choices are limited to the list in `DTB_DSR_STATUS_CHOICES`. An empty list turns status
updates off. Enforced by `tests/test_business_rules.py`.

**Per-task status options.** The status dropdown on the DSR form and the `UPDATE [task]` form shows, for each
task, only the statuses OpenProject allows for that task right now (its own workflow, for the bot account),
narrowed to the approved list. A User story can therefore show more options than a Task (on this instance: 11
against 5, and Confirmed is not allowed for a Task). To show everything OpenProject allows, put every status
ID in `DTB_DSR_STATUS_CHOICES`. If OpenProject's list cannot be read for a task, that task shows the approved
list, and a status OpenProject then refuses is reported in the reply.

## Workflow

| Step | Status | Where |
|---|---|---|
| 1. Fetch assignments and statuses (read-only) | Done, verified live | `clients/openproject.py` |
| 2. Remind employees in Google Chat | Not built. Blocked on Chat app setup. | `clients/gchat.py` (post client exists, gated) |
| 3. Collect evening DSR: hours, description, remaining work | Data model and rules done. Chat form not built. Internal API only. | `services/dsr.py`, `api/internal.py` |
| 4. Sync to OpenProject: time entries | Done. Controlled live test passed (entry 50). Writes disabled. | `services/openproject_time_sync.py` |
| 4b. Sync to OpenProject: status change | Built and tested with mocks. Not verified live. Needs approval for a live test on a dedicated task. | `services/openproject_time_sync.py`, `clients/openproject.py` |
| 5. Sync to Jibble | Not built. Blocked on Jibble API details and mapping. | none yet |
| 6. Next-day reminders from latest assignments and previous DSR | Not built. Planned as T7. | none yet |

## Task eligibility and reminders (Phase A; tests in `tests/test_task_window.py`)

Two rules, with different scopes:

**Eligible (DSR submission).** A task is eligible when all are true:
1. It is not completed. Completed means closed or rejected in OpenProject, or one of the statuses
   Tested (10), Resolved (16), Passed (17) (`COMPLETED_STATUS_IDS`). Developed (8) and Test failed (11)
   are not completed: they stay on the list.
2. Its assignee is that employee's OpenProject user ID.
3. It belongs to a project in `DTB_OPENPROJECT_PROJECT_IDS`, when that list is set.

**Listed (DSR card, `TASKS`, and the numbers `UPDATE` and `STATUS` use).** An eligible task is listed when it is:
- overdue (due before today), shown under **Overdue**, or
- due today or within the next 7 days counting today (`DTB_TASK_WINDOW_DAYS`, default 7), shown under
  **Due in the next 7 days**, or
- has no due date, shown under **No due date**. These tasks can be updated like any other.

Tasks due after the window are not listed. Start dates are ignored.

**Grouped under project titles.** Every list (morning plan, `TASKS`, the DSR card) groups tasks under the project
they sit in, named once as a heading and not repeated on each task: the client project (for example GPL, L&T)
for tasks directly in it, and `Client > Project` for tasks in a sub-project (for example
`Test - Scrum project > DTB-TEST Project`). A client's own tasks come first, then its sub-projects. Under each
heading the sections run Overdue, Due soon (Due today in the morning plan), No due date, each by due date and
then ID. The numbers run straight through all groups, in the order shown. If the project list cannot be read,
the task's own project name is the heading.

**Morning plan and daily summary.** A task is listed when it is eligible (open and not completed) and is
overdue, due today (`Asia/Kolkata`), or has no due date. Overdue and undated tasks stay listed until they
are completed. Tasks due after today are not listed.

**Status and the next day.** The DSR status dropdown decides whether a task carries over:
- **New, Confirmed, In progress, Developed, In testing, Test failed, On hold:** still open, so the task stays on the next day's list.
- **Tested:** completed for the bot, so the task is not listed again.
- **Closed, Rejected:** closed in OpenProject, so the task is not listed again.

**Submission check:** a DSR entry is refused only if its task is closed, completed, or not assigned to
the employee. Future-dated, overdue and undated tasks are accepted.

The earlier settings `DTB_SHOW_OVERDUE_TASKS` and `DTB_SHOW_UNDATED_TASKS` were removed, and so was the
"Missing dates" note: tasks with no dates are now simply listed under **No due date**.

Note: earlier the code deliberately ignored OpenProject dates as stale (`API_MAPPINGS.md`,
`models.py`). Start and due dates are now used. Percentage done and estimates are still not used.

"Newly assigned" marks a task as NEW. A task is NEW until the bot has shown it to the employee
once. The bot records each (employee, work package) pair the first time it shows it.

Default proposed here (option B): open assigned tasks keep appearing every day, and NEW ones are
marked and listed first. Reason: if a task were hidden after one day, the employee could no longer
log hours for it in the DSR.

Option A, if chosen instead: a task is shown only on the first day it is seen, then hidden. The
consequence is that hours can't be logged for it after that day.

Needs: a per-employee "seen" record (new table) and a migration. Tests will cover closed, reassigned,
and NEW-then-seen cases.

## Typing hours as minutes

Every box that takes hours (the DSR card, `UPDATE [task] [hours] [work]`, the Remaining hours box, the free-text
form and the Add-a-task card) reads a time as well as a number. A bare number is hours, as before. Accepted:
`1.5`, `1,5`, `1h 20m`, `1 h 20 mins`, `1hr20min`, `1 hour and 20 minutes`, `80 min`, `45m`, `1:20`. The value is
stored in hours with two decimals (1h 20m is 1.33). The limits are unchanged: above 0 and at most 24 for hours
worked. A value that is not a time is refused with an example. Code: `domain/durations.py`; tests:
`tests/test_durations.py`.

## DSR submission flow (as built)

1. Employee types `DSR`. The tasks from the visibility rule above are shown **one task per card**
   (see "One task per card" below). Setting `DTB_DSR_FORM_STYLE=single` brings back the old long form.
2. Employee enters hours, work done, remaining work and status per task, then submits.
3. Bot checks the form (today's date, no field errors, at least one entry with hours).
4. Bot re-reads each task from OpenProject. Any task that is missing, closed, or not assigned to
   the employee rejects the whole submission. Nothing is saved.
5. Today's DSR is one record per employee per day. Updates (`UPDATE`, `STATUS`, free text) and the DSR form all
   save into it. The form opens with today's saved updates already filled in. Submitting the form adds or changes
   the rows it contains; rows it leaves blank are kept. A row already sent to OpenProject can be changed again
   (see "Updating a task after it was sent").
   `UPDATE [task]` with only the task opens a form for that one task (hours, work done, remaining work,
   status), pre-filled with today's saved values. Save goes through the same path as the DSR form.
   `UPDATE` and `STATUS` accept the OpenProject ID (for example 2232) or the task's number in TASKS; an ID on
   the list wins. After a submit of the long form, the reply names the listed tasks that still have nothing
   saved for today. The Save of the one-task `UPDATE [task]` form does not: it answers only for that task, and the
   others are filled in later in the DSR or with `UPDATE [task]`. A form that was saved ignores any further click
   on it (Chat allows clicks while the first is still running): it gets the same closing reply and no new message,
   so a repeated click cannot show "Nothing was recorded" for a task that was just updated.
6. Confirmed entries are queued for OpenProject time-entry sync, only for DSRs on or after the
   go-live date. Sync re-checks open and assigned status before each write.

## Updating a task after it was sent

An employee can update a task again after its time entry has reached OpenProject (a later `UPDATE`, `STATUS`, the
DSR card or the Chat form). It is saved, never refused for having been sent. The bot still never edits or deletes
an OpenProject time entry, so what goes out is:

- **More hours than OpenProject holds:** the difference goes out as one further time entry (same task, same day,
  the employee as user, a marker of its own, for example `...:openproject_time:r1`). The hours typed are the day's
  total for the task, as always: 2 h sent, then 5 h typed, adds a 3 h time entry. The reply says how many hours
  more will be added. A second correction before it goes out changes that waiting entry; going back to the hours
  OpenProject already has drops it.
- **Fewer hours than OpenProject holds:** refused with the reason ("OpenProject already has 2 h logged ... the bot
  cannot lower logged time"). The employee can enter the same or more, or ask a manager to change the time entry
  in OpenProject. Nothing else typed in that update is saved either.
- **A new status:** sent again (the status record is reopened). **A new remaining-hours value, or more hours:** the
  progress fields are worked out and sent again, from OpenProject's new total of spent time.
- **Same hours, new work text:** saved on the DSR (it is what the evening project post uses); no time entry is
  sent, because OpenProject's time entry comment is not edited. A project post already made is not repeated.
- **Being sent right now:** the update waits: "Try again in a minute."

This adds no new kind of write: it is more of the approved time-entry POST. It needs the migration `d2b6e4a9c7f1`
(a `revision` and `hours` column on `external_sync_records`).

## One task per card (DSR form, default)

The DSR is shown one task at a time, so ten tasks are ten short cards instead of one long form. No new writes
and no migration: every task is saved through the same path as the long form.

- **Which card opens:** `DSR` and the 18:00 reminder open at the **first task not reported yet** (the list is
  in the usual order: client, overdue, due soon, no due date). When every task is reported, or there are none,
  they open the summary card.
- **The standard task layout** (the DSR page card, the `UPDATE [task]` form and the long form all use it):
  "Task 3 of 10 · 2 saved", one line with the project, task number, title and status (with a small **Open**
  button for OpenProject), then
  row 1: **Hours worked** | **Pending hours** (the remaining-hours box);
  row 2: **Completed %** | **Remaining %** (optional);
  row 3: **Description** (the work done; there is no second note box) | **Status**;
  then one full-width optional box, **Proof link (failed test / blocker)**.
  Two boxes share a row with a small gap, so a dropdown is half width. Dropdown items are cut at 36 characters.
  Boxes are filled with what is already saved for today.
- **The foot of every card** has the same two rows, in the same place: first the short buttons **Due date**,
  **Reassign** and **+ Add task** on the left, then **Previous, Next (or Finish), Save** in the right-hand corner,
  Save (the main button) last. Each short button appears only when it can work (Reassign needs the feature and
  people to pick; + Add task needs the add-task switch). The summary card has + Add task and, in the corner,
  Previous and "Go to first unreported task". The small cards (dates, reassign, add a task) put their buttons in the
  same corner, main button last. Each of the three opens its own small card in place of this one; what was
  typed on the task is stored first, as Next does (and if that is refused, you stay on the task with the reason).
- **Save** stores this task at once and stays on the card, which then says "✓ Saved #N" (plus the status or
  date change sent to OpenProject). No new chat message is posted: the card is replaced in place.
- **Next / Back** store what was typed on the card, then show the next or previous task. Nothing typed means
  nothing is saved. The first card has no Back; the last has **Finish** (the summary) instead of Next.
- **Refused values** keep the person on the card, with the typed values still in the boxes and the reason in
  orange. Text typed without hours is refused, not dropped. Rules are the same as the long form: hours above 0
  and at most 24, work done required, an approved status, the task open and assigned to the employee.
- **Tasks do not depend on each other:** any task can be saved first; all of them go into the one DSR of the
  day. Closing the chat half-way loses nothing that was saved.
- **Summary card:** "7 of 10 tasks saved", the tasks not filled in yet (up to 10 named), a button to the first
  unreported task, and Back.
- A card from another day is refused. If a task leaves the list while its card is open (closed, reassigned),
  the bot says so and moves to the first task not reported yet.
- The buttons are all one action (`dsr_page`) in `api/addon.py`'s `KNOWN_ACTIONS`; the card is replaced with
  `updateMessageAction`. This was tested offline only: check it once in a real Chat window after deploy.

## A due date is required

- **DSR:** hours are not saved on a task that has no due date in OpenProject. The reply says "#N has no due date.
  Set one first (the Due date button, or type DUE N), then save the hours", and what was typed stays in the boxes.
  A due date picked in the same submission (the long form) counts. This applies to the page Save / Next / Previous /
  Finish, the long form, `UPDATE [task] [hours] [work]` and the Update form. A status-only change is not blocked.
  `DTB_REQUIRE_DUE_DATE=false` switches the rule off.
- **OpenProject:** a task added from Chat always has a start date (today) and a due date. The Add a task card has a
  **Due date (required)** picker that starts on today; a blank date, or a date before today, is refused and nothing is
  created. The bot never clears a date, so a task cannot lose its due date through Chat.

## Proof link (failed tests and blockers)

- Every task card has an optional **Proof link (failed test / blocker)** box. A tester pastes the link to the
  evidence there. It takes any text or link as typed: nothing checks that it is a web address (at most 1000
  characters). It is optional for every status.
- On Save it goes to OpenProject as a comment on the task, in the Activity tab, as `Proof link: <what was typed>`
  followed by a small marker line (`[dtb:dsr-entry:...]`, like the one on time entries). It goes out last, after the
  time entry and the status/progress PATCH, so a problem with the comment cannot hold anything else back. A task with
  a link therefore takes one more request than a task without one.
- It is saved with the entry (`dsr_entries.proof_link`) and shown again in the box. Saving the same link again posts
  nothing. A different link later is posted as a further comment: the bot never edits or deletes a comment. A blank
  box means "no change", so it cannot remove a link already sent.
- Before posting, the bot looks for its marker among the task's comments, so a reply lost on the way never leads
  to a second comment. If OpenProject is unreachable, the 5-minute background pass retries it.
- The comment is allowed on a closed task (a failed test may be reported after it was closed), but not on a task
  that is not assigned to the employee: that goes to review, like the other writes.
- A link typed with no hours is not dropped silently: the card says to enter the hours, and keeps what was typed.
- The OpenProject account the bot uses needs permission to add comments on the project.

## Everything goes to OpenProject at once

When someone presses Save (or Next, Previous, Finish, UPDATE, STATUS, or submits the long form) and live writes
are on, the bot sends that task to OpenProject straight away instead of waiting for the five-minute pass: first the
**time entry** (the hours, with the description as the time entry's **Comment**), then the **status**, then the
**progress** (see below). The reply says what went out, for example "Updated in OpenProject: #3358 time logged with
your description." It uses the same records and checks as the scheduled sync, so nothing is sent twice and a record
that cannot go yet (OpenProject down, task closed, no permission) stays queued and the scheduled pass keeps trying.
**Two writes per task:** the time entry is its own OpenProject object, so it needs its own request (a POST).
The status, % Complete, Work and Remaining work go together in **one** PATCH of the work package. If OpenProject
rejects that combined request, each part is retried on its own so one cannot hold back the other; if the status
is refused or there is no progress to write, the other part goes alone. The five-minute background pass
(`DTB_BACKGROUND_SYNC_INTERVAL_SECONDS`, default 300) is now only the retry net for what could not go at once.
Only DSRs on or after the go-live date have records, as before. The description is the time entry comment; it is
written to the work package's own Description only in the completed case described below. The bot adds no
comment to the work package's Activity tab: that would be a new kind of write.

## Completed % and Remaining %

The Completed % box is what is written to OpenProject's **% Complete**. Remaining % is optional: alone it means
Completed % = 100 minus it; with both they must add up to 100. A whole number from 0 to 100, "60" or "60%".

- With Completed % typed and no Pending hours, only % Complete is written (Work and Remaining work are left alone).
- With both, the typed percent is written. OpenProject refuses a percent that does not match Work and Remaining work,
  so on a task with no estimate Work is worked out to fit both (3 h left at 60 % is 7.5 h). When they cannot both be
  true (an estimate is set, 0 h left at 60 %, or Work would be less than the hours already spent), only the percent is
  written.
- Nothing typed: % Complete is worked out from the hours, as before.
- A completed status (Closed, Tested, Resolved, Passed) always means 100 %, whatever was typed.

## Progress fields (Work, Remaining work, % Complete, Description)

After the employee reports hours, the bot fills OpenProject's progress fields on the task, so they match
what was reported. Approved by the TL on 8 Dec 2026; it widens the earlier "status only" rule.

- The old long form (`DTB_DSR_FORM_STYLE=single`) shows as many tasks as Chat allows (100 widgets, 32,000
  bytes): tasks already reported today first, then overdue, due soon, no due date. It says how many were left
  out; `UPDATE [task]` reaches them. The one-task-per-card layout has no such limit.
- The DSR and `UPDATE [task]` forms have a **Remaining hours** box (a number, optional). The older free-text
  box is now labelled **Remaining work (note)** and stays a note.
- With remaining hours entered: **Remaining work** = those hours, **% Complete** = (Work - remaining) / Work,
  rounded to a whole number. **Work is kept when it is already set.** When it is empty, Work = hours spent so
  far on the task (all time entries, including today's) + remaining hours. Remaining hours above a Work
  estimate already set are not written; the record goes to review.
- When the task **now has** the chosen status and it is a completed one (Closed, Tested, Resolved, Passed):
  Remaining work = 0, % Complete = 100, whatever remaining hours were entered. **Developed and Rejected do not
  count as completed.** A status OpenProject refused never marks the task complete.
- **Description:** for those completed statuses only, the employee's "work done" text is
  written to the task's Description, and only when the Description is still empty. Existing text is never
  changed.
- Nothing is written when no remaining hours were entered and the status is not a completed one.
- The write is its own sync record (`openproject_progress`). It runs after the entry's time entry has been
  sent (the numbers come from OpenProject's total spent time), so it appears within a few minutes after the
  time entry, not instantly. If the time entry was not sent, the record goes to review.
- Same safety checks as the status change: the task exists and is assigned to the employee, the API user may
  edit it, the lock version is current, and nothing is sent while external writes are off.
- Hours are recorded whatever status the employee picks. A task closed by the entry's own status (Closed or
  Rejected chosen in the same update) still gets its time entry. A task closed by
  anyone else, or closed before the update, is still refused.

## Reassigning a task

An employee can give one of their own tasks to someone else from Chat. It widens the write rule to the assignee,
so it needs the TL's approval and is **off until `DTB_REASSIGN_ENABLED=true`** (default false). It also needs live
writes and `DTB_DSR_FORM_STYLE=pages`; the old long form has no Reassign row.

- **`REASSIGN [task]`** (the OpenProject ID, for example `REASSIGN 2214`, or the number from TASKS) opens a small card
  with **only** the task, the dropdown and the Reassign button, not the DSR form. Success replaces that card with
  "✓ #N reassigned to <name>"; a refusal keeps the card with the reason above it. Private chat only. It works
  whatever `DTB_DSR_FORM_STYLE` is, and says "switched off" when the feature or live writes are off.
- Each DSR task card has a short **Reassign** button in the row at the foot. It opens a card with the task, the
  dropdown "Give this task to", **Reassign** and **Back**. Only the Reassign button on that card gives the task away;
  a refusal keeps that card with the reason above it.
- **Who is in the dropdown:** the people OpenProject allows as assignee of that task
  (`GET /api/v3/work_packages/{id}/available_assignees`: members of its project who can be assigned), active
  users only, except the employee. OpenProject refuses anyone else, so offering them would only fail.
  If OpenProject cannot be asked, the row is not shown.
- **Checks when the button is pressed** (nothing is trusted from the card except who was picked): the feature
  and live writes are on; a person was picked; not the employee themselves; the task is visible, open and
  assigned to the employee; the person is in OpenProject's list for that task right now.
- The change is sent at once. It counts only when OpenProject, read again, shows the new assignee: a request
  OpenProject accepts but ignores is reported as not reassigned. OpenProject's own message is shown on refusal.
- **After it works** the card is replaced in place by the task that took its place (or the summary when none
  is left), with "✓ #N reassigned to <name>. It is no longer on your list." No new chat message. The task shows
  on the new assignee's next list because lists read OpenProject, and OpenProject notifies them itself. On
  failure the person stays on the card with what they typed.
- **Hours:** the bot sends hours to OpenProject only for a task still assigned to the employee. Hours saved today
  on a task that is then reassigned, before they reached OpenProject, may be flagged for review. The reassignment
  is still allowed (TL decision) and the reply says so. Hours already sent are not affected.
- **Record:** OpenProject's history shows the bot's account as the one who changed the assignee, so each
  reassignment is also stored in `task_reassignments` (task, who gave it, to whom, when). Needs the migration
  `b8e3f1a6c2d7`. A failure to write the record is logged and does not undo or hide the reassignment.
- There is no undo. The new assignee, or a manager, can give the task back.

## Adding a task from Chat

For unplanned work that nobody assigned (for example a BRD discussion) an employee can add the task themselves, so it
shows on their list and in their DSR. It widens the write rule to creating a work package, so it needs the TL's
approval and is **off until `DTB_CREATE_TASKS_ENABLED=true`** (default false). It also needs live writes
(`DTB_ALLOW_EXTERNAL_WRITES=true`, `DTB_DRY_RUN=false`). Needs the migration `c9f4a2b7d1e8`.

- **`NEWTASK`** (also `ADDTASK`; words after it fill the title) opens a small card, private chat only. The DSR
  card (page style) also has a **+ Add a task** button, which opens the same card in place; with no assigned tasks
  the DSR opens the summary card, which carries the button. **Cancel** closes the card, or goes back to the DSR
  when it was opened from there.
- **The card:** Project (dropdown), Type (Task, Bug or User story; Task is the default), Task title, Description
  (optional), and optional **Hours worked today** and **Work done**. Create task saves it.
- **Projects offered:** only the **sub-projects** the employee is a member of in OpenProject (read from
  `GET /api/v3/memberships` filtered to that user), shown as "Main project › Sub-project" and sorted by main project,
  so the main project is there for reference. A main project (level 1, no parent) is never listed, and a main
  project posted by hand is refused: tasks are created in sub-projects only. (A Chat dropdown cannot show a
  greyed-out heading, so the main project appears in each label instead of as a separate unclickable line.) Nothing
  can be created in any other project: membership is read again when Create is pressed. A project that does not use the chosen type is refused.
  The bot never creates projects, so work for a project that does not exist yet (for example "L&T phase 2") needs
  that project made in OpenProject, with the employees added, by someone with permission.
- **What is created:** the title, the type, the description (plus "Added from Chat by <name>."), the employee as
  assignee, and start and due date both today. Nothing else is sent. The status is OpenProject's default for the type.
- **Checks when Create is pressed** (nothing is trusted from the card but what was typed): the feature and live
  writes are on; a project and an allowed type were picked; the title is not blank and at most 255 characters; the
  hours, if given, are above 0 and at most 24 and come with Work done (and Work done comes with hours); the same
  title in the same project was not already added by the employee today; OpenProject accepts the task in a
  validation-only check (`POST .../work_packages/form`, which saves nothing). Only then is it created. If
  OpenProject says the employee cannot be assigned in that project, the message says to ask the project manager.
- **There is no daily limit** (TL/user decision).
- **Hours** typed on the card are saved to today's DSR on the new task the usual way, so they follow the normal
  save and send rules. If the hours cannot be saved the task is still added and the reply says so.
- **After it works** the card is replaced in place by the new task's own DSR card with "✓ Added #N ...". A refusal
  keeps the card, filled in, with the reason above it.
- **Record:** OpenProject shows the bot's account as the author, so each task is also stored in `task_creations`
  (who, task, project, type, title, when); it is also what blocks the same-day duplicate. A failure to write the
  record is logged and does not hide the task. There is no undo from Chat; a manager can delete the task.

## Due dates

The employee can change a task's start and end (due) date, or set them on a task that has none, from Chat.
Needs the TL's approval: it widens the write rule from status and progress fields to also include the dates.

- **`DUE [task]`** (also `DATE` or `DATES`; the task ID or its number from TASKS) opens a small card with **only** the
  task, the start and end date pickers and **Set**, not the DSR form. Set sends the dates to OpenProject at once
  and redraws that card in place with the new dates and the result above them (no separate message). Private chat
  only; a task with no dates shows empty pickers.
- On the one-task-per-card DSR the **Due date** button (foot of the card) opens a card with the start and end
  pickers side by side, **Set dates** and **Back**. Set dates sends the change to OpenProject at once and returns
  to the task with the result above it ("No date was changed." when nothing was picked). The rest of this section
  describes the long form (`DTB_DSR_FORM_STYLE=single`) and the `UPDATE [task]` form, which keep the folded row.
- Under every task on the long DSR form there is a small folded **Due** row (its title shows the current end date,
  for example "Due · 15 Dec"). Opened, it shows the **start date on the left and the end date on the right**,
  each set to what the task has now (blank when it has none). The `UPDATE [task]` form has the same row.
- Picking a different date changes it; leaving a date alone changes nothing. A date cannot be cleared from Chat.
- The Due row has a **Set** button. Pressing it sends that task's picked dates to OpenProject at once, without
  submitting the form: nothing else typed on the form is read or saved, and the form stays open. The reply
  says what changed. Dates picked but not Set are also sent when the form is submitted.
- It does not need hours: a form with only a new date is accepted. The change is not queued: a failure is
  reported in the reply and the employee presses Set again.
- Checks before sending: the task is visible, assigned to the employee and open; the end date is not before
  the start date (counting the dates already on the task); each date is between 2000 and 2100; live writes are
  on. Only the dates that differ are sent. One task failing does not stop the others.
- The reply says what changed ("#3263 due date changed from 7 Dec to 15 Dec") or why not. OpenProject's own
  message is shown when it refuses (for example a date its schedule rules do not allow).
- The change shows up in the next TASKS list, reminder and morning plan, because those read OpenProject.

## Not allowed (enforced in code)

- Deleting work packages, or creating one except through "Adding a task from Chat": only for the employee
  themselves, only in a project they belong to, only after OpenProject accepts it in a validation-only check.
- Assigning a task that is not the employee's own, or to someone OpenProject does not allow for it.
- Changing any work-package field other than status, dates, the progress fields and (own task only) the assignee.
- Editing or deleting time entries.
- Any OpenProject write other than the ones listed in "Rule" above (time entries, status, dates, progress fields, assignee, a new task, a proof-link comment).
- Editing or deleting a comment.
- External writes while `DTB_ALLOW_EXTERNAL_WRITES=false`.

## Routing and preview (Phase B and C)

- **Route by project and role.** Each DSR entry goes to the Chat space for its work package's
  OpenProject project and the employee's role on that project (`project_routes`).
- **Roles come from OpenProject memberships.** They are read-only and refreshed from a complete
  snapshot (`employee_project_roles`). A role removed in OpenProject is removed here.
- **One match is routed.** No roles, or no active route for those roles, is `missing`. Routes to two
  or more spaces is `ambiguous`. Neither is guessed.
- **Flagged entries are held for review.** They do not stop routed entries.
- **`PREVIEW` shows the routing** of today's saved entries, grouped by space. It sends nothing.
- **The post is a plain message, one per employee per space per day.** First line: "DSR 16-12-2026"
  (day-month-year) in bold and the employee's name. Then each project in bold, once, with one bullet per sentence of
  the summary the employee wrote for its tasks. **No hours, no task numbers, no task titles and no status lines.**
  A task whose status was changed directly in OpenProject has no text, so its title is shown as the bullet.
- **Tasks with no update are not mentioned.** The post lists only what was reported or changed that day.
- **Changes made in OpenProject count too.** When an employee changes a task's status directly in OpenProject
  (not through Chat), the evening post includes it: `#2232: status changed in OpenProject from On hold to
  Tested`, routed like any DSR entry. A task that is also in the DSR shows once, with the change in brackets
  after its text. Without a DSR that day nothing is posted. The bot reads each assigned
  task updated that day (closed ones too) and its activity, and keeps only status changes made by that
  employee on that local day. Changes made through the bot use the bot's own account, so they are not counted
  twice. Two changes in one day show as one (first status to last); a change that ends where it began is
  left out. Read from the activity text ("Status changed from X to Y", English, verified live). These changes
  go out with the employee's first post of the day: later changes are not posted again.
- Daily project posts run after 20:30 local time (`DTB_ROUTED_POST_TIME`, default `20:30`), because employees work until 20:30. They run in the background loop, and a post made earlier is never repeated.
- Posting is still as the bot. Posting as the employee is not built.

## Client spaces (T1; tests in `tests/test_space_links.py`)

- A Chat space is linked to one client, and a client to one space (`space_links`). An unlinked space gets nothing.
- In a space the bot must be @mentioned; commands are read from `message.argumentText` (text without the mention).
- `LINK <name>`, `UNLINK`, `ROUTE <sub-project name>` and `UNROUTE <sub-project name>`: only users in `DTB_BOT_ADMIN_CHAT_USER_IDS`, only inside a space. `LINKED`: anyone in the space.
- `LINK <name>` finds the OpenProject project with that exact name (ignoring capitals and extra spaces) and creates the client in the bot's database. No server change is needed.
- `LINK` or `ROUTE` with no name shows a numbered list, and `LINK 3` or `ROUTE 3` picks number 3 from it. `LINK` lists the top-level projects (the clients), `ROUTE` lists the sub-projects under this space's client and marks those already routed. The list is sorted by name, so the same projects always get the same numbers. A number is a position in the list, **not** an OpenProject project ID. A long list is split into pages and shown as a card with **Previous** and **Next** buttons (only a bot admin can press them; `LINK page 2` also works), and the numbers carry on across pages. A list that fits one page is plain text.
- The list is sent as a private reply, seen only by the admin who asked, because the `LINK` list names every client (`DTB_PRIVATE_PROJECT_LISTS`, default true). Only bot admins get a list.
- A space belongs to one client. A client may have several spaces.
- `ROUTE <name>` sends one sub-project under the space's client to that space. One sub-project goes to one space.
- Project lookups are cached for ten seconds, so a sub-project made a moment ago is found. A typed `LINK` or `ROUTE` list, and `LINK <name> refresh`, read OpenProject again, so a sub-project made a minute ago is on the list. Previous and Next reuse the list already read. A name that is not in the cached list is read once more before it is reported as missing.
- An update goes to: its sub-project's route; else the client's only space; else the older role-based routes; else it is held for review. A client with several spaces is never guessed.
- TASKS, DSR, PREVIEW, UPDATE, STATUS, REASSIGN, DUE and NEWTASK are refused in spaces with "Please message me privately to use X", even when typed with no task number (`update`, `status`). A chat counts as private only when Chat says it is a
  direct message (`spaceType` DIRECT_MESSAGE, `type` DM or `singleUserBotDm`); if the type is missing it is treated as a space.

## Free-text task updates (tests in `tests/test_free_text.py`)

On when `DTB_FREE_TEXT_UPDATES=true` and `ANTHROPIC_API_KEY` is set. Private chats only.

- A message that is not a valid command (for example `2232 completed, 2h retested the export`) is
  read by Claude Haiku 5.5, which proposes the task, hours, work done and status.
- The AI only proposes. The bot shows a pre-filled form; nothing is saved until the person presses
  **Save**, and they can change any field first. **Cancel** saves nothing.
- The code checks every value the AI returns: the task must be one of the person's open tasks, the
  status must be an approved status (`DTB_DSR_STATUS_CHOICES`), and hours must be above 0 and at most
  24. Anything else is dropped. When the person asks for a status that is not approved, or that could
  mean more than one approved status (such as "completed"), the form says so and they choose.
- Save goes through the same checks as `UPDATE` and `STATUS`: the task must still be assigned and
  not completed, the form must be for today, and a status change needs that day's hours and work.
- Valid commands never go to the AI. If the AI call fails (10-second limit, no retry), the normal
  help text is shown.
- Sent to Anthropic: the message, the person's open task numbers, titles and statuses, and the
  approved status names. No names, emails or Chat IDs. Text is not logged.
