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
2. `vibe device alarm --help` (or `reminder`, `health`) lists its commands;
   the `--help` of the command you run says what its output means.
3. Say it happened only on `state` `done`; otherwise follow `next`. If it
   does not go through, tell the user; never use another device, another
   capability or a Harness Task instead.
4. Data read from a device enters this conversation. Read only what the
   question needs, and do not copy it into Show Pages, memory or logs.
5. An alarm rings at a time ("wake me at 7"). A reminder is something to do,
   shown at a time ("remind me to collect the parcel at 7"). A Task is an
   Agent working later ("check the build tomorrow and tell me"): load
   `use-avibe-harness`.
6. On a Mac that lists no `alarm` or `reminder`, Clock and Reminders can
   still be used there through `computer-use`, if the user wants it there.

A callback carries only id, operation, state and reason: run
`vibe device request show ID` for the rest.
