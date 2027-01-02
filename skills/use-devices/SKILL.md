---
name: use-devices
description: Use the devices linked to this Avibe for alarms, reminders, health data, reading a tab open in the user's own Chrome, and connecting a device. For work an Agent does later, use use-avibe-harness.
---

# Use linked devices

```bash
vibe device list
```

1. Start there: it lists the devices linked to this instance and what each
   can do. Never guess a device or a capability. If a command answers
   `device_required`, ask which device and rerun it with `--device ID`.
2. For phones use only `list`, `alarm`, `reminder`, `health` and `request`.
   `vibe device voicebox` is a separate, optional hardware entry, not for phones.
3. A page open in the user's own Chrome: if the list shows a browser, follow
   `vibe device tab --help`. The user hands the tab over with a click, and
   you can only read it. If it shows none, no Chrome of theirs is connected
   here, and the extension for it is not in the Chrome Web Store yet: say so.
4. `vibe device alarm --help` (or `reminder`, `health`) lists its commands;
   the `--help` of the command you run says what its output means.
5. Say it happened only on `state` `done`; otherwise follow `next`. If it
   does not go through, tell the user; never use another device, another
   capability or a Harness Task instead, unless the user asks you to.
6. Data read from a device enters this conversation. Read only what the
   question needs, and do not copy it into Show Pages, memory or logs.
7. An alarm rings at a time ("wake me at 7"). A reminder is something to do,
   shown at a time ("remind me to collect the parcel at 7"). A Task is an
   Agent working later ("check the build tomorrow and tell me"): load
   `use-avibe-harness`.
8. On a Mac that lists no `alarm` or `reminder`, Clock and Reminders can
   still be used there through `computer-use` while Avibe Desktop is running,
   if the user wants it there.
9. No iPhone linked: say so, and say how to link one, in the user's language.
   For example: "To set it from here, open the Avibe App on your iPhone, sign
   in and open this instance, then tell me; or I can set it on this MacBook
   instead." Offer the Mac only if this instance runs on one. If `next` says
   to restart Avibe, give only that, in the user's language, and ask the user
   to do it (a restart stops every running Agent; do not run it yourself
   unless they ask); then run `vibe device list` again and, if it still shows
   no iPhone, give the steps above.
10. Everyone here has their own Health; without `--person` a command is about
   the user you are talking with. `vibe device health people` says who has
   connected; `--person` reads one of them. Each person connects their own:
   as a member of this Avibe, with their own account, in the Avibe App on
   their own iPhone. Approved with the user's account instead, somebody
   else's iPhone would count as the user's. To erase the user's, run
   `vibe device health disconnect --erase`. It deletes their days stored on
   this Avibe; the iPhone's own Health records stay. Ask the user ONE question
   first, for example "Delete your Health data stored on this Avibe? Your
   iPhone's own Health records stay.", and run it only on a yes.
11. If the user asks to cancel an alarm or reminder that
    `vibe device alarm list` (or `vibe device reminder list`) does not show,
    it may have been set outside Avibe: tell them to delete it in Clock or
    Reminders. If it is listed, cancel it with `vibe device alarm cancel ID`
    (or `reminder cancel ID`).
12. If `vibe device health status` says Health is not connected for a phone
    of the user's that used to sync (it was linked on an older version), tell
    them to open the Avibe App on the iPhone and connect Health again; the days
    stored earlier are kept. If a command's `next` says instead that
    reconnecting deletes the stored data, follow that `next`: ask the user
    first.
13. `health_approved_waiting_for_phone` in `vibe device health status`:
    Health was approved and the phone has not answered yet. Tell the user, or
    through them whoever's iPhone it is, to open the Avibe App on the iPhone
    once; do not retry in a loop.

A callback carries only id, operation, state and reason: run
`vibe device request show ID` for the rest.
