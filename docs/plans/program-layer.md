# Program layer: a merge reaches an installed Mac App without a new App

Status: road approved 2026-12-31 (Product and the gate deputy). Signing without
a person's approval per layer needs the owner's yes before any key exists.

## Background

The desktop app seals its whole Runtime: Python, Node, the locked dependencies
and the Avibe wheel. Every change therefore needs a new signed and notarized
app of about 220 MB: 35 minutes of gates, 8 of packing, 17 of signing and 8 of
publishing after the merge. Of 500 merges between December 28 and 31, 405
changed only the program or its pages, and 17 touched `desktop/`.

## Decision

The signed app stays what it is and keeps verifying its own files. A **program
layer** is one Avibe wheel with its bytecode, built from one commit of
`master`, that lies over the sealed one: its packages are imported first.
Installing, using and leaving it never writes to the verified tree. It is what
the pre-release channel brings between two release candidates; it is not a
channel of its own, and stable installations never receive one.

A layer cannot carry a change to the native shell, to Python, Node or a
dependency, or a database migration an older program cannot open. Those wait
for the next release candidate.

## Who may publish

Only the publishing workflow signs. It asks GitHub, for the exact commit:
`master` contains it, every merge since the last release candidate came through
a pull request with both required checks green, and the full master run of that
commit is green. No person, Agent or Session signs or uploads a layer by hand.

- **Database migrations, the Vault, and remote access, sign-in and unlocking.**
  Every later layer carries such a merge too, so it cannot simply be left out.
  A layer with one never installs itself. A person may install it when the
  written consent the merge needed is on record, after a fresh database backup,
  and the update panel says what it touches.
- **The layer key** signs lists of files and nothing else; it cannot sign an
  app. It lives in a GitHub Environment only `master` can use. The build has no
  secret, the signer runs nothing of what it signs, and uploading is a third
  job without a key. Whoever can merge a workflow could still read this key,
  which is why it is not the last word:
- **The root key** is never on GitHub. It signs the list of layer keys
  (`keys.json`), and its public half is sealed in the signed app
  (`desktop/program-layer/roots.json`). A new list without a leaked key ends
  that key on every computer that reads it, without a new app.
- The loader, the root keys and the publishing workflow are CODEOWNERS files.
- With no root key the channel is uncommissioned: nothing is fetched, and the
  loader accepts nothing.

## The loader

`desktop/program-layer/_avibe_program_layer.py` and one `.pth` line are part of
the sealed Runtime. `site` imports them in every interpreter of that Runtime:
`-m vibe`, `-c`, the service's script and their children, isolated or not.
Everything it reads is in `<app data>/program/`:

| File | What it is |
| --- | --- |
| `current.json` | the pointer: which layer runs |
| `keys.json` | the layer keys, signed by the root key |
| `layers/<name>.json` | the layer's list of files with their SHA-256, the sealed versions it may lie over, and the last merge that touched each of the three kinds, signed by a layer key |
| `layers/<name>/` | its files |
| `starts.json` | starts in a row that did not become ready |

**Signed at every start, not only at the download.** Both signatures are checked
in every interpreter. Each Python file is compared with the list as it is
imported; bytecode the list does not name is not used, and native modules are
not looked for. A start of the service, the Web UI, the restart supervisor or
`vibe start`, and of any script of the layer by whatever path it is named, first
compares the whole directory, so a page, a migration or a script for Node is
covered too, and one added file refuses the layer. With a
real layer (3,588 files) this costs an ordinary command 9 ms and one of those
starts 137 ms on an M-series Mac.

One kind of start is not covered: an interpreter with `-S` does not load the
loader. The wrapper around each command of an Agent and the guard of a Watch
start so. The service starts them, from files it compared when it started
itself, and they are not compared again.

The service is started with a script of its own program. That script decides,
not the pointer: a process that began before the pointer moved starts a service
of its own program, never one program's script over another's packages. When the
script's layer must not run, the interpreter is replaced by the sealed service
before the script is read (on Windows that start fails instead, and the next
one is sealed throughout). Any other script of such a layer ends with 78.

This does not defend against a program that already runs as the user and can
write there: the sealed tree's own files are as writable. It keeps a damaged,
half-written, swapped or foreign layer from ever starting.

The runtime id that `/ready` proves, the interpreter's path and the app's
integrity checks all describe the sealed tree and do not change, so the shell
adopts, stops and prunes the Runtime as before. Layers live beside `runtime/`,
not in it: the shell prunes whatever it does not know there. After an app
update the sealed version is another one, so an old layer is ignored without
being removed.

Two rules keep a bad layer from leaving a computer without Avibe:

- A restart tries a new layer through `AVIBE_PROGRAM_LAYER`, which the loader
  removes from the environment at once. The pointer names the layer only after
  the service is ready, so a crash or a power cut in between starts the
  program that ran before.
- `vibe start` counts itself for the layer it runs. The program clears the
  count once it is ready. The fourth start in a row that never got there runs
  the sealed program, and so does everything it launches.

## The client

`core/program_layer.py` is the running program's side. In the controller of a
desktop Runtime that takes pre-releases, `ProgramLayerService` reads `keys.json`
and `index.json` from `https://dl.avibe.bot/program/` once a minute and keeps
each only when its signature holds and its number is not lower than the one
already here; the same number over other bytes is refused. When either cannot be
read, nothing new comes. The offered layer is unpacked beside the running
program, compared with its signed list, and waits. It is offered only when its
packages' requirements are exactly those of the sealed Runtime.

`GET /api/version` carries `program_layer`: what runs, what is ready and what
that touches, where back leads, which layer this computer last left by itself,
and whether a change is under way or failed. `POST /api/update/program` with the name of
the ready layer, or `back`, changes the program; `vibe desktop program` does the
same on the command line. Both start the restart supervisor, which stays the
program being left (`vibe/program_layer_switch.py`):

1. It makes sure of the day's copy of the database while the old program still
   runs, and takes one more once nothing writes any more.
2. It starts the other program, waits until it is ready and says it is that
   program and, where the public address worked before, until the look from
   outside has passed ("Going back").
3. Only then does it move the pointer. If anything before that fails, it starts
   the program it left, and that layer is not offered on this computer again.

A layer that is withdrawn, or whose key the root no longer names, is left within
a minute. A pointer to a layer that no longer may run is dropped when the
service starts, so every `vibe` command runs the program the service runs.
`history.jsonl` keeps one line for every change, with its reason.

## Going back

The previous layer stays installed, and the sealed program is always there.
Going back selects a program only, never a database: migrations inside one
compatibility epoch are additive, and an older program opens a newer database
(`docs/maintenance/sqlite-compatibility.md`). A settings file in a new form does not travel by layer.

Whoever pressed on his phone could not press "back" if the new program shut him
out. So when the public address led to the sign-in page right before the change,
it has to do so within two minutes after it, whatever the layer touches, and a
one-time challenge proves that the answer is the new program's. Else the program
that ran before returns by itself. An address that was down before judges no
layer. A line that fails in just those two minutes sends a good layer back as
well, and that one is not offered again; the next is soon there. A layer that touches remote access, sign-in or unlocking has to pass in
any case, and the new program must also be able to read the sign-in registry and
the Vault's state. No session is used or kept.

No layer is installed without a copy of the database of the same day. One is
made every day and one more right before each change; the last two of each are
kept. They are file-system clones beside the database. Measured with a copy of
27 GB: 8 ms to 0.8 s for one copy, under a second of waiting for a writer, no
space at first, and about 3.5 GB a day for what changes afterwards. Below 20 GB
of free space the oldest go; below 10 GB all go, none is made, and a
change is refused at the press, with that reason. Time Machine does not back them up, since it would
take each for a new file of 27 GB. They lead back from a bad program; a broken
disk needs a backup on another one.

## Pieces

1. The loader, the empty root list and their place in the bundle.
2. The client: read the signed index, install a layer beside the running
   program, offer it where an update is offered today, switch to it and back.
3. The publishing workflow and its checks. Stop and back are tried on a signed
   app on a Mac before the first real layer.
4. A shorter full run: a layer waits only for what a layer can break.
5. Switching by itself, after ten switches by hand without a lost Turn: in a
   quiet moment, at most every three hours, never with the three kinds above.
   With it the list of what is new.

## Evidence before writing

Run 52938301689 (Linux, the Runtime's own CPython 3.12.16) laid the published
3.3.0rc11 wheel over an installed 3.3.0rc9 with an early, unsigned form of this
loader. The restart into the layer and the way back each took about 4 s,
`/ready` kept naming the sealed Runtime's id, a layer that could not start was
noticed after 3.6 s, and the sealed tree's hash did not change. The signed
Python of a real app on macOS has not run this yet.

Run 52945575210 (Linux) tried the client from end to end, with the published
3.3.0rc11 as the sealed app and signed layers from a local address. Changing by
the command and by the panel's request took 4 to 6 s, 2.6 to 2.9 s of them
without an answer. A layer that could not start, one that was withdrawn, one
altered on disk, and a change cut off by `SIGKILL` each ended on the program
that ran before, or on the sealed one.
