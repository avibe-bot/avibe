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
layer** is one Avibe wheel with its bytecode, of one commit of
`master`, that lies over the sealed one: its packages are imported first.
Installing, using and leaving it never writes to the verified tree. It is what
the pre-release channel brings between two release candidates; it is not a
channel of its own, and stable installations never receive one.

A layer cannot carry a change to the native shell, to Python, Node or a
dependency, or a change of the database that an older program could not live
with. Those wait for the next release candidate, and so does every layer after
them.

## Who may publish

Only the publishing workflow signs (below). It asks GitHub, for the exact
commit: `master` contains it, every merge since the last release candidate or
layer came through a pull request, and the full master run of that commit is
green. No person, Agent or Session signs or uploads a layer by hand.

- **The database may only gain something, and only by a press** (the owner,
  31 December 2026; Product, 2 January 2027): new tables, columns and indexes, by
  migrations that are proven to add and to rewrite no row. Whoever goes back
  finds every row he had; the older program does not see what is new. The
  database is copied first, without the copy nothing changes, and the update
  panel says that Avibe stops for longer. Every other change of its form waits.
- **The Vault, and remote access, sign-in and unlocking.** Every later layer
  carries such a merge too, so it cannot simply be left out. A layer with one
  never installs itself. A person may install it when the written consent the
  merge needed is on record, and the update panel says what it touches.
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

## How a commit becomes a layer

`.github/workflows/program-layer.yml` starts when a full run of `master` ends
green. `scripts/program_layer.py` holds its steps:

| Job | What it does | Secret |
| --- | --- | --- |
| `admit` | decides whether this commit becomes a layer and over which released apps; fetches the two wheels | none |
| `check` | lays the layer over the released app on Linux: old, new, a page, an Agent's answer, old again; then new once more, and withdrawn | none |
| `sign` | admits again, compares again, packs and signs | the layer key |
| `publish` | writes to the mirror and reads the index back as a Mac does | the mirror's |

**A layer is withdrawn once before it is signed.** What finds a layer withdrawn
and leaves it is that layer's own code. A merge that broke it could start,
answer and go back at a press, and nothing could call it back.

**Nothing is built.** A layer is the wheel that this very full run built and
tested. The signer compares every file of it with Git at that commit and makes
the bytecode itself; compiling reads a source and runs nothing. It signs only
the very archive that `check` tried. Only the web
pages have no place in Git: they are the ones that run tested. The version is
`<newest released version>.post<place on master>`, and three stamps come from
that release, whose packages and Show Runtime the layer runs with. Native code,
a file outside Avibe's packages, or one that Git does not hold ends the run.

**Which app can carry it.** A layer lies over the newest released app alone, and
only if that app knows the root key and has the same `uv.lock`, dependencies,
Runtime sources and Show Runtime; if the database has the same form in both, or only gained something; and
if no merge since then changed the native shell and the program together. Else
layers pause until the next release candidate. Whoever runs an older app installs
the newest first: what came into it without a yes must not reach him by a layer.

The form of the database is its migrations (`storage/alembic/versions`),
`storage/models.py`, `storage/device_pool_erase.py` (it builds a table with
`CreateTable` and not by a statement, and `check` does not come by it), the
epochs in `storage/compatibility.py` by which an older program accepts or
refuses it, and every statement in the program that creates,
alters or drops a table, index, trigger or view: some stores do that when they
are opened. The statements are compared, not their files. In the four files that
run the migrations (`_RUNS_MIGRATIONS`) every statement that writes rows counts
too: they mend old rows at a start, and going back brings back the program and
not a row. Their other code may change. Of 452 merges in two and a half days 4
changed the form. `admit` and `sign` each compare for themselves, and `check`
looks at a real database before and after the change, its epoch and its
migration stamp with it. What this does not see: a statement put together from
pieces in another file, one that breaks between its first two words in a file
that holds no other, rows that are rewritten anywhere else without a change of
form, and a table that another file begins to build without a statement.

It only gained something (`database_fits`) when the sole difference is new
migration files beside untouched old ones, each declared
`MIGRATION_COMPATIBILITY = "additive"`, and the models that go with them. An
older program opens such a database by its epoch; every release candidate is
walked there and back that way. `check` proves the declaration with the
released app's own `storage/migration_policy.py`, never with the layer's, which
could have been loosened by the same merges: it accepts literal operations
alone and no SQL of an author. What only a newer policy can prove waits for the
next release candidate. It then compares a real database (`gone`), goes
back, and lets the older program answer once more with the newer database. The
layer's list names the kind `database`. An app whose `TOUCHES` does not hold
that word is offered no such layer: it would neither say so nor insist on the
copy.

**What needs a person's yes.** `KINDS` in the script names, by path, what counts
as Vault and sign-in; the settings file is asked about too. For each
such merge the signer looks for one comment on its pull request, written before
the merge and never edited, with the gate deputy's letter, the steward's, or
both:

    program-layer consent <full head SHA> deputy <letter>

One is enough: it is the yes such a merge needs anyway. The comment is an index,
not proof: the letters' numbers are signed into the layer's list, and the
steward compares each with the letter itself. Without it layers pause until the next release candidate brings that merge.
`python3 scripts/program_layer.py touches` tells the merging script which
merges these are.

**Stop, withdraw, resume, rehearse** are the workflow's four buttons. Each signs a new
index: `stop` offers nothing more, `withdraw` also takes one layer back from
every computer, and both hold publishing until `resume`. After `rehearse` layers
are signed as ever and none is published: they stay in the run's artifact, to be
tried before anybody is offered one. Their signatures are real, and anybody can
download the artifact; it holds what is green on `master`, under a lower number
than whatever is published later. A person's word
overtakes a layer that is being published; a layer never overtakes a person.
Each index names the one it was made from, and no index that forgets a
withdrawal is written. The first layer ever also waits for `resume`.

**Commissioning.** With an empty `roots.json` every run ends at `admit`.

1. The root key is made in the steward's Vault and never leaves it. Its public
   half goes into `roots.json`, and an app with it is released.
2. `scripts/model_hub_engine_signing_key.py --for program-layer` makes the layer
   key into the `program-layer-signer` environment, which only `master` may use.
3. `scripts/program_layer.py keys --to-sign FILE` writes the list as the root key
   signs it. `vibe vault sign ROOT_KEY --content-file FILE` shows a person that
   list before the key signs; from the second list on, add
   `--previous-keys-file desktop/program-layer/keys.json`, and the window also
   shows what is new and what is gone. The same `keys` command with `--signature`
   instead of `--to-sign` writes `desktop/program-layer/keys.json`.
4. After its merge, a person presses `rehearse`. The next green commit is signed.
   Its files are put into the `program` directory of that released app on a
   hosted Mac, as if downloaded, and tried there: change to it, back, stop, and
   withdrawn by a signed index.
5. When that holds, a person presses `resume`.

To throw a layer key out: step 2 for its successor, step 3 with the successor
alone and a higher version, a merge, and then `resume`. Every computer that
reads the new statement refuses what the old key signed, leaves a layer it runs
from it, and forgets the number of the last index by that key. The publisher
does not accept that index either, so it stops until `resume`; the withdrawals
it names are carried over.

**Limits, stated.** Whoever can merge a change to this workflow can use the
layer key; what stops them is the reading of CODEOWNERS files, the steward's
comparison of every signature with its pull request, and the root key. The key
that writes to the mirror covers the whole bucket, the installers too, and not
only `program/`; the same reading stands against its misuse. The consent
comments count from the owner's GitHub account alone, and everybody who
merges uses it. A file on the mirror
can be deleted by whoever holds the mirror's key; then nothing new comes.

## The loader

`desktop/program-layer/_avibe_program_layer.py` and one `.pth` line are part of
the sealed Runtime. `site` imports them in every interpreter of that Runtime:
`-m vibe`, `-c`, the service's script and their children, isolated or not.
Everything it reads is in `<app data>/program/`:

| File | What it is |
| --- | --- |
| `current.json` | the pointer: which layer runs |
| `keys.json` | the layer keys, signed by the root key |
| `layers/<name>.json` | the layer's list of files with their SHA-256, the sealed versions it may lie over, and the last merge that touched each of the two kinds, signed by a layer key |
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
2. It starts the other program, waits until the service and the pages are ready
   and are that program and, where the public address worked before, until the
   look from outside has passed ("Going back").
3. Only then does it move the pointer. If anything before that fails, it starts
   the program it left, and that layer is not offered on this computer again.

A layer that is withdrawn, or whose key the root no longer names, is left within
a minute. A program on trial whose restart job was cut off before it could
accept it gives way to the accepted one in one to two minutes. A pointer to a
layer that no longer may run is dropped when the
service starts, so every `vibe` command runs the program the service runs.
`history.jsonl` keeps one line for every change, with its reason.

The desktop app starts Avibe by itself once nothing has answered for six
seconds, and a change can take longer. Until the pointer moves, that start is
the program being left. So every `vibe start` that meets a change of program
waits until its job has ended, ten minutes at most, and then begins again, so
that the loader chooses its program anew. It takes over or replaces pages by what
the running service is, never by what the start itself is.

## Going back

Avibe goes back by itself when a new program does not start, cannot be reached
from outside, was withdrawn, or was cut off in the middle. The update panel has
no way back by hand (owner, 1 January 2027): whoever updates goes forward.
`vibe desktop program --back` stays for us.

The previous layer stays installed, and the sealed program is always there: a
layer that is gone or damaged gives way to it. When it vanishes while a change
runs, the restart job cannot start it again, and starts Avibe from a new
interpreter instead. Going back selects a program
only, never a database: it has the same form for both, or the newer program only
added to it. A settings file in a new form does not travel by layer.

Whoever pressed on his phone could not get in any more if the new program shut
him out. So when the public address led to the sign-in page right before the change,
it has to do so within two minutes after it, whatever the layer touches, and a
one-time challenge proves that the answer is the new program's. Else the program
that ran before returns by itself. An address that was down before judges no
layer. A line that fails in just those two minutes sends a good layer back as
well, and that one is not offered again; the next is soon there. A layer that touches remote access, sign-in or unlocking has to pass in
any case, and the new program must also be able to read the sign-in registry and
the Vault's state. No session is used or kept.

No layer is installed without a copy of the database of the same day. One is
made every day and one more right before each change; the last two of each are
kept. They are file-system clones beside the database: each copy is a pair of
`<name>.sqlite` and (when present) its sibling `<name>.sqlite-wal` cloned under
one write lock without replaying WAL into the main file. To take a copy by hand,
copy both `<name>.sqlite` and `<name>.sqlite-wal` together and run
`PRAGMA integrity_check` after opening (taking only the main file without its
WAL can be corrupt, not merely older, because a half-checkpointed page needs its
WAL). Measured with a copy of 27 GB: 8 ms to 0.8 s for one copy, under a second
of waiting for a writer, no space at first, and about 3.5 GB a day for what
changes afterwards. Below 20 GB of free space the oldest go; below 10 GB all go,
none is made, and a change is refused at the press, with that reason. Retired
copies are renamed to `.deleting.*` under the lock and truncated gently in chunks
outside the lock by `keep_room()`. Time Machine does not back them up, since it
would take each for a new file of 27 GB. They lead back from a bad program; a
broken disk needs a backup on another one.

## Pieces

1. The loader, the empty root list and their place in the bundle.
2. The client: read the signed index, install a layer beside the running
   program, offer it where an update is offered today, switch to it and back.
3. The publishing workflow and its checks. Stop and back are tried on a signed
   app on a Mac before the first real layer.
4. A shorter full run: a layer waits only for what a layer can break.
5. Switching by itself, after ten switches by hand without a lost Turn: in a
   quiet moment, at most every three hours, never with the two kinds above.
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
