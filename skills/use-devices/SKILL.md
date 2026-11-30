---
name: use-devices
description: Use the devices linked to this Avibe for alarms, reminders, health data and connecting a device. For work an Agent does later, use use-avibe-harness.
---

# Use linked devices

```bash
vibe device list
```

1. Start there: it lists the devices linked to this instance and what each
   can do. Several people's phones may appear; do not assume one belongs to
   the person you are talking to, and never guess a device or a capability.
   If a command answers `device_required`, ask which device and rerun it with
   `--device ID`.
2. `vibe device alarm --help` (or `reminder`, `health`) is the reference for
   that capability: its commands, examples, and what its output means.
3. Say it is done only when the request's `state` is `done`. Otherwise say
   what it is waiting for. If it does not go through, tell the user; never
   use another device, another capability or a Harness Task instead.
4. Data read from a device enters this conversation. Read only what the
   question needs, and do not copy it into Show Pages, memory or logs.
5. An alarm rings at a time ("wake me at 7"). A reminder is something to do,
   shown at a time ("remind me to collect the parcel at 7"). A Task is an
   Agent working later ("check the build tomorrow and tell me"): load
   `use-avibe-harness`.
6. On a Mac that lists no `alarm` or `reminder`, Clock and Reminders can
   still be used there through `computer-use`, if the user wants it there.

Every output that is not final, and every error, has `next`: the command to
run or what to tell the user.
