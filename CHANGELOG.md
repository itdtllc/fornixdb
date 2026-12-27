# Changelog

All notable changes to FornixDB are recorded here. Versions follow semantic
versioning. From 1.0.0 the CLI, MCP tool surface, and on-disk store format are
stable interfaces: breaking changes to any of them mean a major version, and
the store schema only migrates forward, in place, automatically. Pin a tag
(`@vX.Y.Z`) for a stable checkout — `main` is the active development branch
and can change through the day.

## [Unreleased]

## [1.32.0] - 2026-12-26

*Ask about a stretch of time, put a backup back.* Recall by time takes ranges, a backup becomes
the store again with one command, and a note that corrects an older one is noticed when it is
stored. Many failures that ended in a Python traceback now say in a sentence what to do.
Nothing to change in your settings. Update the server before the computers that sync with it.

### Added
- **Backup:** `backup --put-back FILE` makes a backup the store again. The files there now are moved
  aside, not deleted. A copy made by hand over a store whose `-wal` file is still there is damaged.
- **Reminders** understand `in 1.5 hours` and `in 2 months`.
- **Recall by time** understands ranges (`june to july`, `between dec 28 and jan 3`,
  `2026-06-01..2026-06-05`), `last year`, `2 months ago`, `past 3 months`, `last weekend`,
  `20 december`, `fri` and `12/23/2026`. A date such as `1/2/2026` could be two days and is refused.
- **Consolidation** lists a note that says "supersedes #12", "corrects #12" or "updates #12" while
  the older note still counts as current. It proposes the replacement; nothing is changed.
- **Store:** a new memory that says "supersedes #12" or "corrects #12" is told at once when #12
  still counts as current, with the command that replaces it and the one that marks a correction
  of only a part (`link NEW OLD --relation refines`). Consolidation leaves such a marked pair alone.
- **Goals:** if the project's folder has a `GOALS.md`, `brief` names it, so an agent whose list
  of work runs out can write the next one from the goals. The file itself is not read.
- **Registry:** a session whose own entry says neither what it is good at nor an example is told so
  in its `brief`, with the command that adds it. Nobody else sees that line.
- **An agent with only the MCP tools**, of any host, is seen in the registry while it runs: name its
  session with `FORNIXDB_SESSION_ID` where the host starts the MCP server.
- **Speed on Windows:** a new store is created without waiting for the disk at every table, and the
  server's "last seen" note no longer makes each request wait. Everything else is written as before.
- **Registry:** a new entry with a folder but no computer is listed on this computer, and says so.
  Before, no session was ever recognised as it. `registry here` says how to free the place of a
  session that stopped without `--ended`.
- **Guide:** INTEGRATION.md has the commands that carry one session of an agent of any host, from
  start to end. `brief` no longer lists a session record that a newer one replaced.
- **Doctor** no longer warns about missing Claude Code hooks on a computer without Claude Code.
- **`memory_value`** (the agent's tool) reads the store's own `transcripts_path`, as the command does.
- **Any agent host** can name its agent's session with `FORNIXDB_SESSION_ID`: the registry then
  knows which member it is and that it runs (`registry here`, and `registry here --ended` as it
  closes), and its goals and tasks carry that identity. Before, only Claude Code sessions had one.
- **Registry:** `registry here` says which place it looked at when it finds no member there.
- **Commands** take the forms agents were seen to try: `store "text"` without `--gist`,
  `store ... --supersedes ID` (checked before anything is stored), and a name in place of a number
  in `supersede`, `link` and `unlink`.
- **MCP:** `recall_memory` takes an optional `project`, as `recall --project` does. If nothing is
  found there it searches all projects and says so.
- **Commands:** `recall`, `timeline` and `brief` with a `--project` nobody has used say so and name
  the closest one, instead of only "no memories found".

### Changed
- **Registry:** a member whose description holds a joined name is found by the words in it:
  "a fault in the planner" finds the one that keeps GardenPlanner.
- **Recall:** an old memory nobody had looked at for months could lose to a newer one that matched
  the question less well. Age now lowers its rank only down to a limit. On the test questions the
  right answer is in the first five for 36 of 36, before 34. Compression and pruning are unchanged.
- **Sync:** a sync with nothing new writes to the disk 5 times instead of 13, and one with a new
  memory 14 times instead of 23, both sides together. This matters where the disk is slow.
- **Brief:** the "most useful so far" list is gone from `brief` and `startup_context`. A check of
  411 sessions found no use of it. `brief --json` still has the data.

### Fixed
- **A store that cannot be used** (damaged, not a database, a folder, read-only, busy for long, or
  a full disk) is named in a sentence that says what to do, instead of a Python traceback.
- **Command line:** a file that is not there, a number that is too large or no number (`nan`), and
  `tag` on a memory that does not exist are answered in a sentence instead of a Python traceback.
- **Command line:** digits in a store's path are no longer taken for a number that is too large when
  the program itself fails.
- **A store emptied to 0 bytes** with its `-wal` file still there is no longer opened: SQLite deletes
  that file at any opening, and it can hold the newest memories. A sentence says what to do.
- **A wrong path** to another program's database is refused. FornixDB added its own tables to it.
- **MCP server:** three kinds of line ended it: a byte that is not UTF-8, a number of thousands of
  digits, and brackets nested without end. Such a line is now passed over or read as far as possible.
- **MCP tools:** arguments in another form are read as meant: `"false"` counted as yes, and topics
  given as text (`"garden, tools"`) were stored letter by letter. A number may come as text, and
  null for an optional argument means "not given". Any other wrong type is refused in a sentence
  that names the argument, before the tool runs: before a picture is taken, or a store is shrunk.
  A half emoji no longer loses the memory it stands in, or gives an error 500 in a sender's pass.
- **Brief:** sessions in which the owner asked nothing, as when an agent is restarted and works on
  by itself, are listed after everything else. They also no longer count toward the limit above
  which a project is taken for an automated one, which hid that project's real work.
- **Brief:** a store with fewer than five new memories is no longer told that consolidation is due.
- **Timeline:** `timeline --project NAME`, which `brief` tells agents to use, was refused without a
  time. It now lists the latest memories.
- **Consolidation:** a gist with dates, sizes, versions or percentages is no longer proposed for
  repair as "non-alpha". Hashes and codes still are. Two notes in the same words about different
  versions or dated builds are proposed for comparison, no longer for a merge.
- **Consolidation:** possible contradictions between facts are listed before pairs of dated
  reports, which used to fill the whole list.
- **Session capture:** a session opened by a restart tool's handoff line is described by the
  owner's first request and the handoff file's name, not by that line.
- **MCP:** a `tools/call` sent without an id is a notification, which gets no answer; it no
  longer runs the tool.
- **Server:** asked by a client of MCP revision 2026-07-28, which has no session, `recent_writes`
  says that its list covers all of that app's conversations instead of calling it "this session".
- **Commands:** when the program reading a command's output stops early (`fornixdb store ... |
  head -1`), the command finishes and reports success. Before, a memory that was saved could come
  back as a failure, and `doctor` listed it as one.
- **Commands:** `link`, `unlink` and `supersede` answer "no memory #77 in this store" to a number
  nobody has, instead of a traceback, and a memory can no longer be linked to itself.
- **Sync:** a computer that only sent, was taken out with `sync off` and set up again with
  `--two-way`, never got the memories the server held before that. It does now.
- **Usage:** a store under `/tmp` is a throwaway one on a Mac too: it is no longer added to the list
  of this computer's stores, whose sizes count toward the machine-wide limit.

## [1.31.0] - 2026-12-26

*Current MCP, plainer reminders.* The stdio server and the hosted server answer MCP revision
2026-07-28 beside the older ones, and reminders take more of the ways people name a time.
Nothing to change in your settings. Update the server before the computers that sync with it.

### Added
- **MCP revision 2026-07-28**, on the stdio server and the hosted server. A client that sends
  no `initialize` and names its version in each request is answered the way that revision says,
  and `server/discover` tells it what the server speaks. A client that shakes hands first is
  answered as before. On the hosted server such a request has no session; its headers must say
  what its body says, and a refusal carries its reason. Sign-in is unchanged.
- **Server:** the request log says why a `POST /mcp` was answered 400.
- **Reminders** understand `today at 5pm`, `5pm tomorrow`, `9:30 monday`, `monday morning` and
  `friday evening`. `feb 29` finds the next leap day, and a date that does not exist is said
  plainly.

### Fixed
- **Registry on a Mac:** a member's folder typed in another letter case now matches the session
  in that folder.
- An urgent reminder first shown when a session starts is acknowledged only in that session.
- A shared task taken over by the server keeps the right step done when a step's text is only a
  number.
- A home folder is shortened to `~` only at a folder boundary, and a path with a space is quoted
  in the commands shown to paste.

## [1.30.1] - 2026-12-25

*Repairs from two reviews.* Five faults in sync, the registry, tasks and `doctor` are fixed.
Nothing new to learn. Update the server before the computers that sync with it.

### Fixed
- **Sync:** a link removal that is sent a second time, because the answer to its first upload was
  lost, no longer deletes the same link when another computer made it again on purpose in
  between. Each removal now says how far the server's journal went when it was first sent; the
  server needs this version too.
- **Registry:** a change sent to the server twice at the same moment (two programs on one
  computer both sending what waited) is now applied once. Before, an outcome could be recorded
  twice.
- **Tasks:** closing a task through the MCP tool with a step named is refused, as the command
  already did; before, it closed the whole task. A slip in a task call is no longer listed by
  `doctor` as a failure.
- **doctor:** no longer stops when a settings file holds characters the system's own encoding
  can't read (seen on Windows).

## [1.30.0] - 2026-12-24

*Reminders only from apps you introduced.* With "introduced senders only" on, the hosted server
no longer lets an app without a pass set a reminder, and links removed and made again end up the
same on every computer after a dropped connection or a server restore.

### Changed
- Hosted server: with "introduced senders only" on, an app without a pass can also no longer
  delete jotted notes, set, use up or confirm a reminder, remove a topic, rewrite project
  labels, mark a memory as replaced, or take back an "irrelevant" mark. It can still look at all
  of them. `review_candidates`, `startup_context` and `remind_me` take the `pass` now. Without
  that setting nothing changes.
- Windows: when `fornixdb upgrade` can't replace a program that something holds open, it says which
  program that is. The old version is put back, as before.
- `serve` says at the start when the computer's shared memories are left out, and how many.
- A memory tool called with a wrongly named or missing argument answers with the arguments it
  takes. `show_memory` also takes `id` for `ref`.

### Fixed
- A link removed and then made again on the same computer stays, also when the connection dropped
  in the sync that sent the removal, before or after the server's answer.
- After a server went back to a backup, a link removed since then stays removed when another
  computer syncs later.
- `doctor` no longer calls a setting that sync itself keeps (`sync_unlinks`) unknown.

## [1.29.0] - 2026-12-24

*Take back a wrong link.* A link made by mistake can be removed, here and on every computer that
syncs, and the hosted server is stricter about what an app its owner has not introduced may
change. Update the server before the computers that sync with it.

### Added
- `fornixdb unlink A B` takes back a link made by mistake. Both memories stay, and the removal
  reaches the server and every computer that has the two memories, also one that only sends. The
  server and the computer need this version for it; a removal made before then waits, and a
  computer upgraded later catches up. Until a computer is upgraded it keeps its own copy.
  A link two computers each made stays removed once one of them removes it; made again by one that
  knows of the removal, it counts. The first sync after the upgrade reads the server's changes from
  the start, once, so it takes longer.

### Changed
- Hosted server: with "introduced senders only" on, a sign-in without a pass can no longer forget
  or replace a memory, nor save under a title in use; `forget_memory` and `supersede` take the
  `pass` now. Without that setting nothing changes, and a computer's or an assistant's own token
  needs no pass.
- `serve` answers from its own store only. The shared memories of the computer it runs on are left
  out unless it is started with `--with-shared`. If your server's clients relied on those, add it
  to the start command when you upgrade. The start-up text no longer tells a client about the
  server computer's disk cap.

## [1.28.0] - 2026-12-24

*Ask a whole question.* Recall finds what a long question is about, a memory forgotten by mistake
can be brought back, and many faults found in a review of the whole program are repaired: in sync
and merge, reminders, pruning and the hosted server's checks. Update the server before the
computers that sync with it.

### Added
- When an agent in Claude Code messages an admitted registry member, one line beside the tool's
  result says how to record how it went: once a session a day, and once for each new member of an
  open goal. Silent for replies, subagents and anyone who is not a member; it records and sends
  nothing itself. Works after the upgrade where the per-tool hook is wired for every tool; elsewhere
  `fornixdb doctor` prints the one settings entry it needs. `config registry_pointer off` turns it off.
- `registry goal open "GOAL"` opens a goal, and every hint now says it that way: `registry goal
  "GOAL"`, which still works, was taken for a search. `registry goal show g3f9c1` shows one.
- `fornixdb restore ID` brings back a memory that was forgotten or replaced by mistake.
- `serve --timezone America/Chicago` (or `FORNIXDB_TIMEZONE`): a server whose clock is set to
  another zone, as most rented ones are, stores times and says reminders by its owner's. `sync`
  and `sync status` say so when the two clocks differ, and `remind_me` names the zone it used.

### Fixed
- `registry goal show g3f9c1` opened a goal of that name.
- Over MCP, the answers about goals gave command lines the caller could not type; they name the
  tool's own fields.
- The dream pass took minutes on a store of thousands of memories: looking for finished tasks
  compared every pair before reading their words. It reads the words first now, and finds the same.
- The dream pass no longer calls a memory "pushed but never used" while pushing is off (the
  default): the count behind it also went up when a memory was only listed.
- A memory that `brief`, `timeline`, `lineage` or the status list shows no longer counts as pushed,
  so being listed does not make it harder to push later. Counts already in a store stay as they are.
- `dream` and `consolidate propose` printed every gist to rewrite and session to distill, thousands
  on a large store. They print ten of each and say how many more there are; `--json` still lists them all.
- `dream` called a store with nothing in it tidy. It says there are no memories yet.
- `registry goal done "GOAL" --with NAME` says so when another goal of yours is still open.
- When the registry refuses an IP address, it says which one, and whose part it is in.
- Recall leaves filler words out of a question and matches any of the words that matter, so a
  long question finds what a short one did. Words of any script are searched.
- A write that failed (a store locked too long) could keep the next memory from being saved.
- A memory whose title is only digits no longer replaces the memory with that number.
- Sync after the server's store was put back from a backup: each computer notices, sends its
  memories again and reads the server's from the start, so both have what the backup missed. A
  computer put back from a backup gets its memories back when it syncs both ways; one that only
  sends finds them with `recall --hosted`. On either side, a change no longer lands on an
  unrelated memory that was given the same number. Needs this version on both sides. Memories
  the server had pruned come back too, from a computer that still holds them.
- Merge and sync: a live memory is never folded onto a retired one, detail that was archived
  travels along, and so do topics taken off and feedback taken back. Backups hold archived detail,
  and it is found after a store is moved.
- A resumed session's longer record reaches the server.
- Pruning deletes only as many memories as it must: the search index is folded before the size is
  measured again. It used to delete two to nine times too many.
- A session record with an unusual line character in it is no longer lost from the offline outbox.
- A disk budget counts what deleting can really free, stops when nothing is freed, and leaves a
  small store alone when another store is the large one.
- A due reminder is said even when the rest of that turn's recall fails. An urgent one is closed
  only by a prompt in a session that showed it, not by one in any other window.
- A change to a shared task or the registry that waits to be sent goes on waiting when the server
  says no because of the login or a frozen store; it was dropped. Tasks of a computer that starts
  to sync stay listed until the server has them.
- A registry member that shows no sign of life and does not come up when started is given up after
  one try, as a member that is down is.
- An offline computer no longer loses a session capture when two sessions end close together.
- A gist prints as one line everywhere.

### Changed
- `registry admit` admits a member only as it was shown to you: if it changed in between, it says
  what changed and asks you to look again. A change to an admitted member's check line waits for
  you, like its start and stop lines. The owner's commands are refused inside an agent's session,
  even one with a terminal.
- Hosted server: stricter checks on sign-in addresses and on what each login may do. A login that
  may only read uses up no reminders. Uploading a store and reading an inbox need a computer's own
  token. The MCP endpoint takes one message per request. A memory uploaded under another
  writer's name is marked with the login that sent it. `server init` run again signs browser clients out. See HOSTING.md.
- The secrets scan knows more of the ways a password is written.
- `registry map` says how to use the registry in its first line, not its last, and the line an
  agent sees with each prompt names `registry goal`. Agents that read only the top of a long
  answer never learned that a goal could be recorded.

## [1.27.1] - 2026-12-22

*No more flashing windows.* On Windows, a computer that syncs with a server could have a console
window appear for a moment over whatever was on the screen, a full-screen game included. The
background work now runs without one. Nothing else changes, and the server does not need this
update first.

### Fixed
- Windows: the background sync opened a console window for a moment: each run of the ten-minute
  timer, and each sync a hook started. The calls `fornixdb upgrade` makes open none either.

## [1.27.0] - 2026-12-22

*See how it went last time.* An agent that puts several registry members to work on one goal can
keep an account of it: the goal, who did which part, and how it turned out. The next lookup for
something like it shows that account, failures as readily as successes. FornixDB keeps the account
and nothing more: it picks nobody, ranks nobody and gives no scores. Update the server before the
computers that sync with it.

### Added
- `registry goal "WHAT YOU WANT DONE"`: an agent that uses several members for one thing says so,
  and later how it went: `registry goal done|partly|failed|wrong|dropped "what happened" --check
  "how you know"`. What it starts, releases or records in between is filed under the goal. A
  finished one is kept in one line: `registry goal done "GOAL" --with NAME="its part"`. Anyone may
  add a second opinion (`registry goal g3f9c1 wrong "why"`), and the owner's, typed on a terminal,
  counts ahead of the others. `registry goal` lists the latest. `registry map` shows the goals
  being worked on. With a hosted registry, the server needs this version too.
- A registry lookup shows past goals like the need: at most two, the best match and the best one
  that went differently, with counts and never a rate. They change nothing in which members are
  returned or in what order. Opening a goal shows them too.
- Over MCP, `update_provider` has the action `goal`, and `record`, `start` and `release` are filed
  under the caller's open goal. `find_provider(name="g3f9c1")` shows one goal.
- `python -m fornixdb.capability_eval` also measures whether the right past goal is found.
- `registry release NAME --outcome done|partly|declined|failed|wrong "a line more"`: say how a member did
  its work in the same step that lets it go. What was asked is the reason given at
  `registry start`. If the record is refused, the member is not released. Over MCP, `release`
  takes `outcome` and `note`.
- `registry remove-rule NAME`: the owner takes a limit line off a member, or its "needs the
  owner's OK first". It asks about each line on a terminal. Until now a line could only be added.
  With a hosted registry, the server needs this version too.

### Changed
- `registry map` and lookups count every member's outcomes in one read.
- `brief` no longer slows down as a project gathers many rewritten notes: finding where each
  thread stands now reads them once instead of comparing each with every other one. The answer
  is the same; rows with the same time now come newest first.

### Fixed
- Words after `registry release NAME` were dropped without a word; the answer now says a note
  needs an outcome, and how to record one.
- `registry show` prints the note kept with an outcome.
- The server refuses an IP address in a record, as it does in a reason.
- A change the server refuses is answered "not kept" and the command exits 1; it used to say
  "recorded" or "changed" first. An IP address in a reason, a request or a note is refused at
  once on the computer it is written on.
- A lookup no longer offers to start a member that was left down after its restarts failed.
- Over MCP, a change made earlier that the server refused is now told, as on the command line.
- `registry stop NAME` typed by a person on a terminal is recorded as the owner's, as a lift is;
  before, it carried the store's own label.
- `registry show` and `registry map` no longer say "can be started" about a member that was
  stopped on purpose or gave up: only the owner lifts that.

## [1.26.0] - 2026-12-21

*Say which AI agents should always run.* The capability registry can now hold which members should
be running, who is using whom, and who started what. One member the owner chooses on each computer,
its keeper, starts what is wanted; FornixDB itself still starts, stops and contacts nothing. Update
the server before the computers that sync with it.

### Added
- Running and stopping registry members (loop 2 of the capability registry). The registry holds
  what should be running and the record of who started what; it starts, stops and sends nothing.
  - `registry start NAME ["why"]` asks for a member to be running and lists the caller as using
    it; `registry release NAME` ends that. An on-demand member is wanted while someone uses it.
    A use by a member that has been down for 30 minutes, by a member whose computer has not been
    heard from for a day, or by a non-member not renewed for a day, stops counting and is shown
    as such.
  - `registry stop NAME ["why"]` keeps a member down on purpose; the owner lifts it with
    `registry start NAME` on a terminal.
  - `registry set NAME --keeper yes`: the member that starts and restarts the members on its
    computer (one per computer, any member or none). `registry wanted` is its list (start,
    leave down, unused, being started); `registry starting NAME` claims a start (single winner,
    every bound checked) and prints the start line; `registry not-now NAME "why"` declines,
    which is a normal outcome.
  - Give-up: restarted once and down again within 10 minutes, or never up within 5, a member
    is left down until the owner lifts it. Worked out from the record, never stored.
  - The owner's list at the top of `registry map`, and one `brief` line while it is not empty.
    A computer's heading names its keeper once the owner uses keeping at all.
  - MCP: `update_provider` actions `start`, `release`, `stop`, `starting`, `not_now`;
    `find_provider(wanted=true, computer=...)`. A connector login may ask for a start and
    release one.
  - Sync: new changes `use`, `release`, `hold`, `lift`; `starting` / `not-now` rows travel in
    each computer's state report and are believed only from the member's own computer. Update
    the server first: an older server refuses the new changes and says it needs a newer FornixDB.
    A use recorded before a computer first joins a server is not carried up: ask again.

### Changed
- On an admitted member, an agent's change to `run`, the start or stop line, or `keeper` now
  waits for the owner's admission, as a change to its limits does: a keeper carries those lines
  out unattended. The admission screens show `runs` and `keeper` too.
- `answer-eval` asks Claude Opus 5.6 by default (was Opus 4.8) and leaves room for its thinking.
  Scores from different models are not comparable: pass `--model` to continue an older series.

### Fixed
- Several processes opening a registry made by an older version at the same moment no longer
  fail once with "duplicate column name".
- A change that waited offline is no longer refused as "older" because someone merely marked the
  member as seen or recorded a result for it in the meantime.

## [1.25.1] - 2026-12-21

*Fixes from a review of the guard.* A careful read of 1.25.0's large-answer guard found that its
note could land beside the wrong store, that answers to scripts crowded out the ones to an AI,
and that the docs claimed more than the code did. Nothing was lost or cut; this makes the note
worth reading.

### Fixed
- `--db=PATH` (with an equals sign) now notes a large answer beside that store, as
  `--db PATH` did; before, the note went beside the default store, where `errors
  --large-answers` on the real store never showed it.
- `show` or `lineage` of a memory found only on the server, whose answer is too large to send,
  now says so (exit code 3) instead of "no memory ... not on the server either".
- Answers to scripts no longer crowd out the ones that matter: when the log of large answers
  is trimmed, the oldest answers to scripts go first, and `brief` mentions the log only when an
  answer went to an agent. A script that reads large answers every few minutes put the line in
  every brief.
- An MCP tool that writes (`remember_many`, `startup_context` and the others) is never refused
  for a large answer, so a refusal can't hide what the call already did; the answer is noted.

### Changed
- Every command's answer is now counted, not only the reads': one over 50,000 characters is
  noted as sent (never refused), so `errors --large-answers` shows what else grows large.
  Long-running commands (`serve`, `server`, `watch`, `feel`) are not counted.
- INTEGRATION.md lists the commands that can be refused, says that `large` works on every MCP
  tool, and that a program started from an agent's shell should set `FORNIXDB_CALLER=script`.

## [1.25.0] - 2026-12-21

*Large answers need a reason.* An AI agent that asked for a long timeline got hundreds of
kilobytes of old editions in one answer, and the same request on a server came back cut short as
broken JSON. Answers to an agent now have a size limit that a stated reason can lift, timelines
can leave out replaced editions, and a server answer too large to send says so.

### Added
- A guard on large answers to an AI agent. An answer longer than 50,000 characters
  (about 12,500 tokens) is not sent to an agent; the agent gets a short refusal that says how
  large the answer was and how to narrow it, and can run the command again with
  `--large "why"` (on MCP, the `large` argument of `show_memory`) when it really needs it all.
  Scripts are never stopped. The caller is told apart by `FORNIXDB_CALLER=agent|script` when
  set, otherwise by `AI_AGENT` or `CLAUDECODE`, which agent hosts set. Every answer over the
  limit, sent or refused, is noted (never its text): `fornixdb errors --large-answers` lists
  them and `brief` says when there are any. A refused answer exits with code 3.
- `timeline --current` leaves out superseded editions, so a timeline of notes that are
  rewritten many times a day returns each one once instead of every edition.

### Fixed
- A command run on the hosted server (`--hosted`) whose output passed 1 MiB came back cut
  short with exit code 0, so `--json` output arrived as broken JSON. It now comes back empty,
  with exit code 3 and a message saying the answer was too large and how to narrow it.
  The guard alone would not have stopped this case (the caller was a script); `--current`
  and this fix are what keep a long timeline whole.

## [1.24.1] - 2026-12-20

*Registry fixes from a day of real use.* Three things the owner and the sessions ran into while
admitting members on three computers: a limit line could be dropped without a word, a waiting
change printed as raw JSON, and admission asked about only some of the rule lines.

### Changed
- The last line of `registry map` now says that `registry show` takes several names, so an
  agent can look up a handful of members in one call instead of one at a time.

### Fixed
- `registry set` with more than six rule lines used to keep the first six and drop the rest
  without a word. It now changes nothing and says to send the rest in a second `registry set`.
  The "cut to fit" note also shows now when the change waits for the owner.
- `registry show` and `registry admit` print a waiting change as readable lines, one per value,
  instead of raw JSON.
- `registry admit` now asks "Is this your own rule?" about the rule lines in the waiting change
  too, not only the lines already in force, so the owner can make them rules in one go.

## [1.24.0] - 2026-12-20

*Memory that points to the registry.* From a cold-start test on three computers:
fresh agents asked recall first, met old names in old memories, and never reached
the registry. Recall now points them there, and the registry reads more easily.

### Added
- `recall` (CLI) and `recall_memory` (MCP) start with one line when the question
  names a registry member (by name, former name or super identity, hyphenated or
  spaced): the registry has its current state, and how to read it. A word that
  extends a member's name but names none is called out as perhaps an old name.
  The CLI prints the line beside the rows (stderr), never with `--json`.
- `registry show` takes several names; with more than one, `--json` gives a list.
- Time phrases: a bare month ("december", the most recent one), "in/last
  <month>", "<month> YYYY", abbreviated months ("dec 6", "jun 5th"), and
  "since X" for any phrase X.

### Changed
- The map says when a running member has a start command, so it never reads as
  having none. Lookup answers give the start line as "start if it stops".
- Purpose, good at, poor at, check and describe-at hold up to 300 characters.
  A start or stop command that does not fit is refused, never cut; any other cut
  is reported to the writer (CLI and MCP). Update the server first: a 1.23
  server cuts at 200 characters.
- `recall_memory` answers a time phrase it cannot read with a hint, as
  `recall_timeline` does, in place of an error.
- `registry set` names the verb a stray `--what-for`, `--not-for`, `--note` or
  `--outcome` belongs to, in place of "nothing to change".

## [1.23.1] - 2026-12-19

*Registry fixes on a shared server.* Follow-ups to 1.23.0 from review: who
proposed a change and which login or computer listed a member are now kept
exactly, a first move-up no longer collides with a connector's proposal, and
the hosted server holds its own store apart.

### Fixed
- A change held on a member keeps the name of everyone whose change waits in
  it, not only the last writer; a decline records them all.
- The server knows the login that listed a member by its id, not its name:
  two connector logins with similar names cannot change each other's
  proposals unheld, and a member one of the owner's computers listed or moved
  up belongs to no connector login. A proposal listed before 1.23.1 is still
  known by the name in its writer stamp.
- On a computer's first move-up, a connector's proposal with the same name as
  a member the owner admitted on that computer now makes way: it stays, as
  NAME-proposed, and a conflict tells the owner. A proposal one of the
  owner's computers made never makes way. Names near the length limit work.
- The hosted server refuses a call to a tool that is off by default and not
  turned on, even from a client that knows the tool's name. The refusal names
  `fornixdb tools enable NAME`.
- The server's map no longer lists leftover session rows a hook wrote into the
  store it serves.

### Changed
- On the server's computer, hooks no longer write session state into the
  store the server serves. A self-hoster whose daily store is the served one,
  with no shared tier, gets no session state from hooks there.

## [1.23.0] - 2026-12-19

*Turn down a change you don't want.* The owner can now decline a change held
on a registry member, as well as admit it, and the map is right on a
computer's first look at a shared registry. Declining is the owner's, on a
terminal, and answers only the change the owner was shown.

### Added
- **`registry decline NAME`**: shows the change waiting on a member in full,
  asks once, and drops it; the member stays as it is, admitted or proposed,
  and its history records whose change was declined. The server declines only
  the change the owner's screen showed: one that came in since still waits,
  and a decline that does not name the change it answers is refused. Only one
  of the owner's computers may decline; an assistant or a connector login is
  refused. A decline does not make other computers' queued changes late.
- `registry admit --all` lists each member's start, stop and check lines, so
  nothing an agent would carry out is admitted unseen.
- `registry show NAME --json` works with `--json` after the name.

### Fixed
- On a computer's first fetch of a shared registry, `registry map` showed that
  computer's running sessions as "not running; can be started" until the next
  run. Up and down are now marked after the fetch as well as before it, and the
  fetch reports the sessions running at that moment.
- On the server's computer, `fornixdb --db <the server's store> registry`
  read the computer's shared tier instead of the registry the server serves.
  It now reads the server's copy, says so, shows every computer's state as
  that computer reported it, and refuses changes there: they go through one
  of the owner's computers, so the server checks and records them.
- `registry admit` and `registry decline` exit 1 and say "not admitted" or
  "not declined" when the server refuses the change.

## [1.22.0] - 2026-12-19

*A map of who can do what, on every computer.* FornixDB now keeps a registry
of the AI sessions, models, programs, services and people an AI can turn to,
each with the owner's limits and a record of how past requests went. An AI
that knows nothing about the system runs `fornixdb registry map` and sees every
member, where it lives, whether it is up and how to start it. A store that
syncs keeps one registry on its server, so every computer sees the same map.
Only the owner admits a member, on a terminal; an AI proposes.

### Added
- **Capability registry** (`fornixdb registry`): who can do what, under the
  owner's limits, and how past requests went. A provider may be an AI session,
  a local or hosted model, a program, a service or a person. Each entry has
  exact limits set by the owner, a profile that is marked as a claim, an
  address kept apart, and a record of outcomes with the model version each ran
  on. Lookups match loosely and filter exactly, follow "only through X", and
  answer "nothing listed" rather than the nearest unrelated entry. New entries
  stay proposed until the owner confirms them (`registry confirm`, on a
  terminal); an AI can only propose a change to a confirmed limit. Credentials
  are refused. Kept in the shared tier; never copied by merge or the memory
  sync. MCP tools `find_provider` and `update_provider`, off by
  default. Design adapted from the OASIS SOA Reference Architecture Foundation
  1.0 (sections 4.1 and 4.2); see INTEGRATION.md.
- **Registry map, identities and up/down.** `fornixdb registry map` shows the
  whole system on one screen: every member grouped by computer, what it is
  for, whether it is up, how to start it, and sessions that are not members.
  `registry here` says which member this session is. An entry now has a
  random uid that never changes, a **super identity** that twins in other
  places share (a lookup shows twins as one answer, with each place beneath
  it), and a **location**: a path of places such as a computer and a folder on
  it. Sessions report themselves through the hooks FornixDB already installs,
  so the map shows "up, last active 5 min ago", "down since 18:05" or "not
  seen yet", never more than was seen. A location is as fine as is needed to
  tell members apart, with kinds of your choosing; a session is the member
  whose whole location what its host reports about it meets, the finest
  winning, and when nothing tells two apart the registry says so and picks
  neither. New `add`/`set` options:
  `--super`, `--place KIND=VALUE`, `--run`, `--start`, `--stop`, `--observed`.
- **Limit lines say where they came from.** Only a line the owner marks as
  their own at admission (`registry admit`, the new name for `confirm`, which
  asks line by line on a terminal) is shown as a rule; an AI's line is shown
  as "suggested by …", or with `--observed` as "seen DATE: …". A registry
  from before is upgraded in place on first use and keeps every row.
- **`registry admit --all`** shows every proposed member on one screen,
  grouped by computer, and admits them all on one typed "yes". Suggested
  limits stay suggestions. A change waiting on a member is never applied this
  way (admit that member by name to see it); retired members are left alone.
  Admitting by name fetches the server's copy first, and the server admits
  only the waiting change the owner was shown.
- **Another computer's folder is kept as written.** A Windows folder entered
  on a Mac (or a `/…` folder entered on Windows) was resolved as a path on
  this computer and could never match; it is now stored as given and compared
  the way its own computer compares folders.
- Once the registry has a member the owner admitted, the one-line "how to
  write to me" note at the start of a session also names `registry map`
  (about 15 tokens, once per session; `config registry_pointer off`).
- **One registry, seen from every computer.** A store that syncs keeps its
  registry on the server, the way shared tasks are kept; one that does not
  keeps it locally, as before. Each computer keeps a mirror in its own
  registry tables, so lookups work offline, and says "as of 10 min ago; the
  server was not reached" when it answers from it. Changes made offline wait
  and go in order; sent twice does nothing, and a change that waited never
  overrides a newer one. Each computer reports only its own members' up and
  down, stamped by the server with the computer its token belongs to; another
  computer's members read "up, last active 3 min ago; reported 1 min ago",
  or "not heard from since DATE". Only the computer a member lives on sets its
  address, two claims to one name are kept as a conflict for the owner, an
  assistant's or connector's login can read and propose but not admit (any
  change it makes to an admitted member, or to another login's proposal,
  waits for the owner; with `introduced_only` on, a connector sends its
  `pass`), and the hosted copy refuses IP addresses. The first computer to sync moves its
  registry up as it is; later ones offer what the server lacks as proposals.
  `registry conflicts` lists the conflicts and `registry settle N` clears
  them. Renaming an admitted member now waits for the owner's admission.
  Needs the server and the computers on this version; an older one says
  which side needs the update.
- A member that is not running but has a start line now reads "not running;
  can be started" followed by how, instead of "down since" or "not seen yet".
- On Windows the registry now sees which Claude Code sessions are running
  (the process is asked for its exit code; nothing is sent to it), so a
  window closed without its end hook no longer stays "up".

## [1.21.2] - 2026-12-18

*A moved store list stays where you put it.* The background sync timer starts
without your shell's settings, so it carried a moved sync config on its command
line but not a moved store list. Each timed sync then added the store to the
default list as well.

### Fixed
- **The background sync timer honors `FORNIXDB_REGISTRY`.** The timer's command
  now carries a moved (or `off`) store list, and `sync` applies it, and a moved
  sync config, before the store opens, so the store is recorded only in the list
  you chose. Timers already in place are rewritten at their next sync.

## [1.21.1] - 2026-12-17

*Your say on the background timer.* 1.21.0 sets up the background sync timer at
a computer's first sync. Where a scheduled task needs the owner's approval, that
choice belongs in setup, so the wizard now asks.

### Added
- **`fornixdb configure` asks about the background sync timer** for a store
  that syncs, so you can say no before any scheduled task is created.

## [1.21.0] - 2026-12-17

*Notes arrive on their own.* A computer that syncs only fetched its notes when
something started a sync: a prompt, a memory read, a session end. A session that
ran for hours without any of those never saw a note left for it. Now a system
timer fetches them, and `show` reaches the server for anything not kept here.

### Added
- **Background sync timer.** A store that syncs gets a timer from the operating
  system that runs `fornixdb sync --quiet` every 10 minutes, outside every AI
  session: a launchd agent on macOS, a hidden Task Scheduler task on Windows, a
  crontab line elsewhere. It writes nothing into any session, so it costs no
  context. `sync set` and every sync put it in place (so an upgraded computer
  gets it at its next sync, and a moved install is fixed); `sync off` removes it.
  `fornixdb sync timer [on|off|status]` controls it, `sync status` and `doctor`
  report it, and `FORNIXDB_TIMER=off` keeps FornixDB from touching the system
  timer at all. A sync config moved with `FORNIXDB_HOME` travels with the
  timer's command, since a system timer starts without your shell's settings.
- **`show` and `lineage` ask the server when a memory isn't here.** For a store
  that syncs, a miss asks the server for at most 5 seconds and prints its answer
  marked as the server's. A note addressed to this computer also starts a sync
  to bring it here. Offline, the hint from 1.20.0 is shown as before. `--local`
  skips the server. The MCP `show_memory` tool does the same.

### Fixed
- **The CLI runs without a console** (pythonw), where printing used to fail.
- `FORNIXDB_BACKGROUND_SYNC=off` stops the detached syncs that hooks and reads
  start. The test suite sets it, so no test leaves a sync holding a store open.

## [1.20.1] - 2026-12-17

*Small fixes from the first day on 1.20.0.* `upgrade` no longer needs a version
named on a computer whose Python can't check GitHub's certificate, and a status
left in a note's title is pointed out when a newer edition says it's done.

### Fixed
- **`fornixdb upgrade` finds the newest version when Python can't verify GitHub's
  certificate.** On a Windows Python missing an issuer certificate, the lookup
  failed with CERTIFICATE_VERIFY_FAILED while the install itself, which goes
  through git, worked. The lookup now falls back to `git ls-remote`.

### Added
- **A note when a title's status goes stale.** Storing a new edition under a name
  or title that says "IN PROGRESS", "WIP", "TODO", "pending" or "draft", when the
  edition itself reads as finished, now says the title still carries the old
  status. `store` and the MCP `remember` tool both say it.

## [1.20.0] - 2026-12-17

*A note keeps its number.* A note that reached a computer by sync got a new number
there, and `show` with the number it had on the server found nothing, so the
reader concluded it never arrived. Now either number finds it.

### Added
- **`show` and `lineage` accept the server's number.** `server:812` or `s812`
  names the server's #812, and a plain number that is not in this store finds the
  copy sync brought here. When a number is in both, the local one is shown and a
  note says where the server's is. The MCP `show_memory` tool does the same.
- **`fornixdb sync` lists what arrived:** `arrived: server #812 -> #5556 here`.
- **`lineage` shows each edition's project.**

### Changed
- **Sessions that get no prompts still sync.** Reading memory (`brief`, `recall`,
  `timeline`, `show`, `lineage`, `task`) and the per-tool-call hook now start the
  same background sync as the prompt hook, at most every 10 minutes. Nothing new
  to set up.
- **A new edition keeps its chain's project.** Storing under a name or title that
  is already held, with no project given, keeps the earlier edition's project
  instead of taking one from the working folder or a pinned project. Naming a
  project still changes it.

### Fixed
- **`show` and `lineage` explain a miss.** For a store that syncs, "no memory"
  now says the number may be the server's and how to read it there
  (`show --hosted`), and that `fornixdb sync` fetches new notes now.
- **Fewer false "this MIGHT close open task" notes when storing.** Negated
  closure words ("not fixed yet") no longer count, a memory whose title already
  says it is fixed or done is not treated as an open task, and the two memories
  must share subject words or be linked, however similar they score.

## [1.19.0] - 2026-12-13

*Upgrading is one command.* Until now an upgrade meant closing every AI app first,
and on Windows a failed one could leave the old version broken too. From this
version on, FornixDB upgrades itself and goes back if the new version doesn't work.

### Added
- **`fornixdb upgrade` installs a new version while AI sessions are open.** It
  backs up every store on the machine, installs the newest release (or a version,
  wheel or address you name), checks that it starts and can open copies of your
  stores, and puts the old version back if anything fails. `--check` only says
  whether there is a newer one. On Windows it renames the running programs first,
  so pip no longer fails with WinError 32 and breaks the old version. Sessions
  keep the old version until they are restarted.
- **`fornixdb configure` asks whether this computer receives notes,** when the
  store syncs push-only.

### Fixed
- **`fornixdb configure` shows the disk-cap policy that applies.** It showed
  `prune` for a store that never set one, while such a store uses `freeze`, so
  keeping "prune" with Enter left it on `freeze`. Its sync and tool steps now
  also mention notes and shared tasks.

## [1.18.0] - 2026-12-13

*One answer to "is this done?"* Sessions that can't see what another one finished
keep calling it open. Tasks are now one shared list of steps that every session
and computer reads and updates.

### Added
- **Shared tasks: one answer to "is this done?" for every session.** A task has
  numbered steps, each open or done, with who did it and when. There is one copy,
  on the server when the store syncs with one, so every computer and connected
  assistant sees the same list at once. `fornixdb task add / done / reopen /
  close / list / show`, and the MCP tools `list_tasks` and `update_task`.
  - `brief` and `startup_context` list the open tasks, this project's first. The
    prompt hook shows a new session its project's open tasks, and after that only
    what other sessions changed.
  - A change touches one step, so sessions working at the same time can't undo
    each other.
  - When the server can't be reached, the change waits on that computer and is
    sent later, without overriding a newer one. The list is marked as possibly
    out of date.
  - When a saved memory, the user's message or the session's last answer reads as
    finished work, the session is asked to mark the open step it may finish.
  - A store that starts to sync hands its own tasks to the server. Nothing needs
    setting up, and a store without tasks gains nothing.
  - On a server that delivers only introduced senders' notes, a connected
    assistant needs its pass to change a task too.

### Fixed
- **A note that two computers keep under the same name now shows its newest
  version.** The second computer's note is filed on the server as
  `name@computer`. When that computer updated it, `name@computer` stayed on the
  first version. It now follows the updates, and a name that was already left
  behind moves at the note's next update.

## [1.17.0] - 2026-12-13

*Any AI can leave a note, and no computer can by accident.* A web assistant could
already leave a note for one of your machines. Now a local model or an agent can
too, and the server checks who really wrote each note before it delivers it.
Forgetting a memory also reaches every copy. (1.16.0 was not released on its own;
its changes are here.)

### Added
- **An AI can have its own token.** `server token create --name NAME --assistant`
  makes one for a local model, an agent or a script. Its notes reach your
  machines' inboxes, as a connected web assistant's do. It can't sync a machine,
  and revoking it also stops its undelivered notes.
- **You can limit which assistants leave notes.** Any connected assistant can, and
  that stays the default. `server introduce NAME` prints a one-time code that an
  assistant redeems with the new `introduce` tool for a pass to send with its
  notes, and `server senders --introduced-only` then holds back notes without one.
  `server senders` lists and ends introductions; `--accept-any` is the default again.
- **A machine can report its own sessions' connector saves.** An optional Claude
  Code hook sends the server a fingerprint of the save, never the text, so a
  coding session isn't taken for the assistant it shares a login with.
- **The access log names the calling app and connection,** never what was saved.
- **The server sends its icon.** A client that shows connector icons can show
  the FornixDB octopus beside the name. It is built in, so nothing is fetched.

### Fixed
- **Another machine's text can't reach an inbox.** The server now keeps its own
  record of who saved each memory, and delivers only by that record. Topics,
  writer names and replacements used to let another machine's memory through.
  Upgrading the server protects machines still on 1.15.0. Notes saved before the
  upgrade and not yet delivered stay on the server; save again any that still
  matter.
- **A memory replaced by another machine is kept,** and marked as having a newer
  version on the server, so the other machine's text no longer arrives that way.
  A replacement your assistant wrote still comes back as before.
- **Forgetting a memory now syncs.** `forget_memory` retired a memory only where
  it was called: the server and other machines kept their live copies, and a note
  forgotten on the server could still be delivered. It now travels both ways, like
  a correction. What was forgotten before the upgrade catches up at the first sync.
  Server and machine both need this version.

## [1.15.0] - 2026-12-12

*Notes for one machine, with nothing to set up.* The inbox in 1.14.0 asked for a
topic on every machine and the exact name of whoever wrote the notes. The server
already knows both, so now connecting a machine is all it takes.

### Changed
- **Every push-only machine has an inbox.** The server names its topic after the
  machine's token (`laptop` gets `for-laptop`) and delivers the notes a
  connected client writes on the server with that topic. The client's name no
  longer matters, so renaming or reconnecting one changes nothing. What another
  machine synced up is never delivered. Nothing arrives that isn't addressed to
  the machine. `sync set --no-inbox` turns it off. Server and machine both need
  this version.
- **`sync set --inbox` needs no topic.** It turns the inbox back on, or switches
  one set by hand in 1.14.0 to the automatic one. An inbox set by hand keeps
  working as it was.
- **`sync status` always shows the inbox** of a push-only machine: its topic, or
  that it is off.

## [1.14.0] - 2026-12-12

*Notes for one machine.* Push-only sync kept each machine's recall about its own
work, but it also meant that another client had no way to leave a machine a
note. A machine can now have an inbox: it names a topic, and new memories that
carry that topic come down to it. Everything else still stays on the server.
Nothing changes for a store that doesn't set one.

### Added
- **An inbox for a push-only machine.** `sync set --inbox for-laptop` also
  fetches new memories on the server that carry that topic, and
  `--inbox-from "Web Assistant"` accepts them only from that writer, so a web
  client can leave a note for one machine without every machine's memories
  coming down. The server picks them, and the machine checks them again before
  keeping any. `--no-inbox` turns it off. The server needs this version too.
- **A connected client can see the inboxes.** On a server, `startup_context`
  lists each machine's inbox topic and when it last synced, and `remember` says
  which machine a note will reach, or why it won't: no inbox has that topic, or
  the inbox doesn't accept that client. `--inbox` with no topic uses `for-` and
  the computer's name.
- **What's new on the main page.** The README opens with the latest feature in
  plain words and an example; [WHATS_NEW.md](WHATS_NEW.md) has the earlier ones.

### Fixed
- **The wheel includes the license of the vendored CLIP code.** The MIT text
  was in the repository but left out of installed packages.

## [1.13.0] - 2026-12-11

*Share up, ask when needed.* Syncing every memory to every machine filled each
store with every other project, and recall with it. A machine now sends its
memories to your server and keeps its own recall about its own work. When the
answer lives elsewhere, `recall --hosted` asks the server, and a correction to
something the machine holds still finds its way back. Stores that already sync
stay two-way until you change them. Upgrading is also less of a surprise:
`doctor` says which defaults changed under an older store.

### Added
- **`doctor` says when an upgrade changed a default under you.** A store that
  never set its push level went from pushing to pull-only in 1.7.0, and one
  that never set `capture_mode` went from `suggest` to `auto` in 1.9.0. Both
  happened without a word. For a store older than the change, `doctor` now
  names each one, with the command that brings the old behavior back and the
  one that keeps the new. Either command ends the notice. Nothing is changed
  for you.
- **The README has an Upgrading section**, including the extra step a clone
  made before 2026-08-03 needs.
- **`recall --hosted` asks the server's store** this store syncs with, using
  the token `sync set` saved. `timeline`, `show` and `lineage` take it too. In
  push-only mode, `brief`, the MCP startup context and a recall that finds
  nothing point to it in one line.
- **`fornixdb configure` asks for the sync mode.**

### Changed
- **`sync set` is push-only by default.** A machine's memories go to the
  server, and other machines' are no longer copied down. With every project in
  every store, recall filled with hits from elsewhere, and each machine held
  everyone's memories. What still comes back is a correction: when a memory the
  machine holds is superseded on the server, it is retired here and its
  replacement comes with it, and nothing else does. `sync set --two-way` copies
  everything as before, and `--push-only` switches back. **A store that already
  syncs keeps syncing both ways** until you change it. Corrections need a
  server on this version too; an older one still takes the push.

### Fixed
- **A replayed sign-in code always revokes the token it produced.** If the
  replay arrived in the instant between the code being claimed and its tokens
  being saved, the revocation ran too early and missed them. Claiming and
  saving are now one transaction, for refresh tokens as well. A code or refresh
  token never worked twice, before or after.
- **A name follows its memory across machines.** When a named memory was
  superseded elsewhere, a synced store kept the name on the outdated version,
  so `show <name>` answered with it. The name now moves to the newest version.

## [1.12.0] - 2026-12-11

*One memory, as many machines as you like.* FornixDB has always lived on one
machine, and that is still the default: upgrading changes nothing about how a
local-only store behaves. This release adds an optional server you run yourself. Each
of your machines keeps its own full store and syncs it with the server, so
recall stays local and an offline machine works as usual. An AI with no store
of its own, such as a web connector, uses the server directly over MCP after
an OAuth sign-in with your password and authenticator code. The sign-in is
built so a stranger can't lock you out. [HOSTING.md](HOSTING.md) walks
through the whole setup. Stores gain one small table (`merge_origin`),
added in place the first time they open.

### Added
- **`fornixdb merge <source.db>` moves one store's memory into another.**
  Everything comes along: superseded history (so `lineage` still reads
  true), links, topics, explicit feedback, usage counts, reminders with
  their delivery state, sessions, vectors and un-promoted jots. Original
  dates are kept, so time recall finds merged rows on the days they
  happened. Each store numbers its memories from #1, so every merged row
  gets a new id and every reference to it is rewritten in the same
  transaction. It is safe to run again: a new `merge_origin` table records
  where each row came from, so a second run, or a run after an
  interruption, skips what already arrived. A row whose content is already
  in the target is mapped onto it, not copied twice. Merged rows keep their
  own `writer`, or are stamped with `--label` (default: the source file's
  name). A name already taken in the target is kept as `name@label`.
  `--dry-run` does the whole merge and rolls it back, so its counts are
  exactly what a real run will do. `--shared` merges into the machine's
  shared tier. The source is never modified, except that a store without
  an identity is given one so a later merge recognizes it.
- **`fornixdb serve`: the store as a remote MCP server.** MCP over
  Streamable HTTP, next to the stdio server, which is unchanged, and
  stdlib-only like the core. It runs three ways: on loopback for testing,
  on a LAN with your own certificate (`--tls-cert/--tls-key`), or behind
  your own TLS reverse proxy (`--trust-proxy`). Plain http on a network
  address is refused unless you pass `--insecure-lan`. Web connectors need
  the reverse-proxy setup with a publicly trusted certificate, because
  they call from the vendor's servers.
- **OAuth 2.1 login for the server.** Discovery (RFC 9728, RFC 8414),
  dynamic client registration (RFC 7591) limited to loopback and
  configured redirect URIs, PKCE S256 only, single-use codes, refresh
  tokens that rotate (a reused one revokes the whole grant), and
  revocation (RFC 7009). The owner approves each client on a login page
  with a password and an authenticator code. Codes can't be replayed, and
  repeated failures hold the address they came from (see below). The name the owner gives a
  client is stamped as `writer` on everything it stores, and a client's
  own rows read back without the `[by …]` mark. Credentials live in
  `auth.db`, separate from the memory store; tokens are stored only as
  hashes. `fornixdb server init|token|clients|revoke|lock|unlock|status`
  manages it, and `server token create` makes a bearer token for clients
  configured by hand. `server redirects --add URL` allows another web
  client's redirect URI in place, without resetting the login as `init`
  would, and a refused registration logs the URI it asked for.
- **A stranger's guessing can't lock the owner out of the login page.**
  Wrong logins are counted per source address (an IPv6 address by its
  /64). Five in a row hold that address for a minute, then two, four and
  so on up to an hour, and a source quiet for six hours starts fresh.
  Behind a reverse proxy the address comes from the proxy's own
  `X-Forwarded-For` entry, so a client can't pick its key. A global
  breaker trips only on a wide attack (100 wrong logins from 10 or more
  sources within an hour). Neither hold applies to a browser the owner
  has logged in from before: a successful login sets a known-device
  cookie (HttpOnly, SameSite=Strict, scoped to the login page, stored only
  as a hash, revocable), and that browser still needs the password and a
  fresh code. Neither hold applies to addresses the owner lists with
  `fornixdb server trust` either; nothing is trusted by default. `server
  logins` shows holds and recent refusals, and `server logins --clear`
  lifts them. `server devices` lists and revokes known browsers, and
  `server status` sums it all up. Every refusal is logged with its
  reason, never the password or code. A held attempt takes as long to
  answer as any other.
- **What a remote client may do is narrower than over stdio.** Tools that
  touch the server's own files, camera, sensors or models, and
  `shrink_memory`, are never listed or callable over HTTP. Every other
  tool needs a scope: `memory.read`, `memory.write`, or `owner-admin` for
  `dream`. Requests are rate-limited per client and per address, and
  every request is logged (who, what, status, time), never its arguments
  or results.
- **`fornixdb push` moves a machine's store into the server.** It takes a
  consistent snapshot (so a session writing meanwhile is not disturbed),
  uploads it in chunks of at most 1 MiB, and the server checks the
  checksum and then merges it exactly as `fornixdb merge` does. A dropped
  connection is retried, a repeated chunk is not written twice, and a run
  interrupted mid-upload resumes where it stopped if the store has not
  changed since. Pushing again is safe: rows that already arrived are
  skipped. Pushed rows are stamped with the token's client name (or
  `--label`). The token needs the `owner-admin` scope and is read from
  `FORNIXDB_TOKEN` or `--token-file`, never the command line. `--dry-run`
  merges on the server and rolls back. `--freeze` makes the local store
  read-only afterwards, so nothing keeps writing to a copy that is no
  longer the memory. Plain http to another machine is refused unless you
  pass `--insecure-lan`; `--ca-file` trusts a private certificate.
- **Local-first sync: every machine keeps its own store, and a server
  keeps them in step.** `fornixdb sync set --to URL --token-file F` turns
  it on for one store (the token needs `memory.read` and `memory.write`
  and is kept in an owner-only `~/.fornixdb/sync.json`, never inside the
  store). Writes and recall stay local, so a machine offline works as
  usual. A sync sends what changed here since the last one, merged on the
  server exactly as `fornixdb merge` does. It then fetches what changed
  there, page by page, merged here the same way. New memories,
  supersedes, links, topics, feedback, reminder deliveries and vectors
  travel. Usage counters, in-place gist edits, pruned rows and jots stay
  with the machine. A row that comes back to the machine that wrote it is
  recognized, so nothing is stored twice, and repeating a sync is safe.
  The Claude Code hooks start a sync in the background at session end and,
  at most every ten minutes, at a prompt; neither ever waits on the
  network. `fornixdb sync` runs one by hand, `sync status` and `doctor`
  report it, and `sync off` stops it, keeping everything the store holds.
  A store that never runs `sync set` gains no tables, no triggers and no
  network traffic. A client with no store of its own (a web connector)
  keeps using the server over MCP, and the machines fetch what it writes
  at their next sync.
- **Remote mode: a machine's memory can live on the server.**
  `fornixdb remote set --to URL --token-file F` checks the token against
  the server, then saves it to an owner-only `~/.fornixdb/remote.json`.
  From then on the Claude Code hooks send the store side of their work to
  the server and the commands in `settings.json` don't change. Recall and
  tool pulses run there and return exactly what they would locally. At
  session end the transcript is read and summarized on this machine, so it
  never leaves whole; only the summary is sent. Everything is stamped with
  the token's client name. Memory verbs (`store`, `recall`, `timeline`,
  `show`, `lineage`, `brief`, `supersede`, `remind`, `jot`, and the
  others that touch only memory) run on the server with the same output.
  An explicit `--db` stays local unless that store was pushed. Offline,
  recall and pulses add nothing; a session capture waits in an owner-only
  outbox and goes out at the next session end that reaches the server, or
  with `fornixdb remote flush`. `remote show` reports where the hooks go
  and whether the server answers, and `remote off` returns to the local
  store. `FORNIXDB_URL` / `FORNIXDB_TOKEN` override the file, and
  `FORNIXDB_REMOTE=off` forces local mode.
- **Server hardening.** A request body the server answers without
  reading (an early refusal) now closes the connection, so it can never
  be read as a second request, and chunked bodies are refused. Idle or
  trickling connections are dropped after 30 s. Authorization codes and
  refresh tokens are claimed atomically, so two simultaneous uses can't
  both succeed. The `push` and `remote` clients never follow a redirect
  with the token. New owner passwords are hashed with scrypt N=2^16. The
  consent page says plainly that `owner-admin` can import whole stores,
  and the rate limiter's memory is bounded.
- **[HOSTING.md](HOSTING.md): running your own server, end to end.**
  Install, the owner login and how to add its secret to an authenticator
  app, the reverse proxy, tokens for your machines, connecting a web
  connector, admin commands and troubleshooting.
- **`fornixdb configure` can turn sync on or off** for the store it is
  configuring: give it your server's URL and a token file, or `off`.
- **`server token create --out FILE`** writes the token to a new
  owner-only file and prints nothing secret. Without it the token is
  printed on one line only, so one redaction covers it.
- **The server's bare address is its MCP endpoint too**, so a connector set
  up as `https://host` instead of `https://host/mcp` works.
- **A merge now carries project aliases.** `config project_aliases`
  describes the memories' labels, so the source's groups are unioned into
  the target's, with the target's canonical spelling first. Every other
  setting belongs to the machine and stays behind.

## [1.11.0] - 2026-12-10

*Nothing lost, nothing misfiled.* A memory is only as good as what lands in
it and where. Failures that hooks and background callers used to swallow now
leave a record you can read back. Session rows hold only the owner's words
and say how a session ended as well as how it began. A memory written without
a project is filed under the project its gist names instead of wherever the
shell happened to be. Reminders understand dates the way people write them,
and a project writing at machine rate no longer crowds the brief.

### Added
- **A failure journal.** Failures that a caller deliberately swallows, from
  a host hook, an MCP call, or a background program using the CLI, are now
  appended to `error_log.jsonl` beside the store: time, command and
  exception, never the memory content. `brief` shows a one-line count when
  anything failed in the last 24 hours, `doctor` warns about failures in the
  last week, and the new `fornixdb errors [--hours N]` lists them. The CLI
  still raises exactly as before, and hooks still never make a prompt or a
  tool call look like it failed. The failure is just no longer lost.

### Changed
- **Session rows say how a session ended, not only how it began.** The row
  written for each Claude Code session now carries the last substantive
  request beside the opening one, skipping a closing "save what's necessary
  so I can exit", and its detail lists the owner's requests in order (long
  sessions keep the first and last fifteen). The back-fill and the
  SessionEnd hook share one composer, so the two can no longer drift.
- **`brief` lists a project writing at machine rate as a count only.** A
  project with 50 or more episodic rows a week (scaled to `--days`) no
  longer takes slots in "recent sessions" at all. It appears in the
  "also:" line with its full count. Working in that project, or passing
  `--project`, shows its rows as before.

### Fixed
- **Session rows hold only the owner's words.** Claude Code also puts text
  the owner never typed into the user channel: messages from other sessions
  and subagents, compaction summaries, image-size notes, skill bodies and
  usage-limit notices. All of it was reaching session gists, some as raw
  `<cross-session-message …>` markup. Every such entry is flagged in the
  transcript and is now dropped like a tool result, and no longer counts as
  a turn. A session another session opened is labeled with the sender's
  name, never its text.
- **`remind --when` understands dates the way people write them.** An ISO
  date with a time (`2026-10-28 9am`, `2026-10-28 at 15:30`), abbreviated
  months (`oct 28 at 9am`, `sept 3`, `aug. 3`), ordinals (`july 20th`) and an
  explicit year (`oct 1, 2026 at 2pm`) now all parse. A dated phrase that is
  already past is refused, not moved to next year.
- **`store` files a memory under the project its gist names.** Since 1.10.0
  an unlabeled `store` took its project from the working directory. Agents
  often run the CLI from somewhere other than their project, such as the
  memory tool's own install or a host AI's memory folder, so their notes
  were filed under the wrong project. Now a known project named at the start
  of the gist ("Garden 2026-05-01: …", or after a leading date) wins. The
  working directory is the fallback, and a host AI's memory folder
  (`~/.claude/…` and the like) is never read as a project. Only labels with
  five or more rows, or owner-declared aliases, can match, so a stray
  one-row label that is also an ordinary word can't capture gists. `store`
  prints which rule filed the row. `--project` still overrides.

## [1.10.0] - 2026-10-14

*Have I done this lately?* Programs that use the store as a running record of
what they have already done get what that job needs. A name is now a handle
that keeps its history instead of failing on the second write. Recall can
filter by topic and return the newest matches first. Writes and the session
brief pick up the project of the directory they run in. The usefulness report
also measures the pull channel properly now that pull-only is the default.

### Changed
- **Storing under a name that is already taken supersedes the older memory.**
  A name works as a stable handle: the new memory takes the name, the old one
  is tombstoned and stays recoverable, and `lineage <name>` shows both. This
  used to fail with a database error, which a program writing in the
  background could swallow without noticing, so every later version under the
  name was lost.
- **`store` without `--project` files the memory under the working
  directory's project** when that directory's name is already a project in the
  store. Unknown directories stay unfiled. `--project ''` opts out.
- **Native ingest follows every memory home.** `native_dir` may name one
  memory directory or the host's whole projects root (every
  `<project>/memory` beneath it). Each home's memories are filed under its
  own project, read from the working directory its sessions recorded.
  Memories an earlier ingest left unfiled get their project filled in;
  memories that already have a project are never relabelled.
- **`brief` leads with the current project.** Run from a project's
  directory, its recent sessions come first and get half the list. Other
  projects keep their per-project cap.

### Added
- **`recall --topic` / `--exclude-topic`** and the same filters on
  `timeline`. These let one project hold two kinds of row, for example an
  activity log beside its decisions, without one crowding the other out of a
  fixed-size recall.
- **`recall --order recent`** returns keyword matches newest first, without
  the vector blend. Use it for "have I done this lately?" checks, where
  relevance ranking returns old strong matches ahead of a minutes-old one.

### Fixed
- **`usefulness-scan` reports the pull channel when nothing was pushed.**
  Pull-only is the default, and the report used to stop at "no injected
  blocks found". It now also splits pulls into `brief` listings and the
  agent's own searches, because the brief made up most pull tokens. The
  "memories pushed" count no longer includes memories that were only pulled.

## [1.9.0] - 2026-10-01

*Remember by default.* A fresh store now starts in `auto` capture mode: the AI
stores what it judges worth keeping, and the owner reviews and retires memories
later. Until now the default was `suggest`, which asked before every store, so
an AI working on its own kept little. `explicit` and `suggest` are still one
`config capture_mode` away.

### Changed
- **`capture_mode` defaults to `auto`.** This applies to any store that has
  never set `capture_mode`, including existing ones; a store with an explicit
  setting keeps it. To keep the old behavior, run
  `fornixdb config capture_mode suggest`.
- **`doctor` suggests `auto`.** `doctor --apply-suggested` and the `config`
  overview recommend `auto`, `configure` offers it as the capture-style default,
  and turning L2 back on from `explicit` lands on `auto`.

## [1.8.0] - 2026-09-30

*Measure the pull, too.* Since 1.7.0 a fresh store doesn't push memories at all;
the AI recalls what it decides it needs. But the floor log, the diagnostic that
lets relevance floors be chosen from evidence, only recorded push decisions, so
a pull-only store had nothing to tune from. Explicit recalls now write to the
same log on their own channel, and `floor-stats` reads push and pull apart. The
log stays opt-in and off by default.

### Added
- **The floor log records pulls.** With `config floor_log on`, an explicit
  recall (`recall`, or MCP `recall_memory`) now logs each row it returned on
  channel `L1`: its unfloored cosine, its rank, and whether it cleared the pull
  include floor or came in on a keyword anchor. Rows the no-answer gate held
  back are logged as `abstained`. Until now only the push paths wrote to the
  log, so a pull-only store (the 1.7.0 default) recorded nothing to tune its
  floor from.
- **`floor-stats --channel push|pull|all|L1,L3…`.** Push and pull use
  different floors, so they are read separately. The default stays `push`, so
  existing reports and the dream pass's push-floor check are unchanged. Pull
  outcomes come from `--transcripts` (whether each pulled memory was cited
  afterwards); the store's recall count can't label a pull, because the pull
  itself increments it.

## [1.7.1] - 2026-09-30

*Pull-only, not mute.* With pushing off by default since 1.7.0, a host without
an MCP server got only due reminders from FornixDB, so the AI never learned it could
write to the store or what capture mode the owner had chosen. That left
`capture_mode auto` with no effect on those hosts. The prompt hook now says so
once per session, whatever the push setting.

### Fixed
- **Pull-only hosts are told they can write, and in which capture mode.** Under
  the 1.7.0 default the one-line write-back hint only rode a pushed block, so a
  host with no MCP server never learned the store was writable or that
  `capture_mode` was `auto`. The prompt hook now sends the hint on the first
  prompt of each session even with pushing off, and the hint names the capture
  mode in every case.

## [1.7.0] - 2026-09-30

*The AI decides what to remember.* A fresh store is now pull-only. FornixDB
still captures sessions on its own, but it no longer pushes memories into the
conversation unasked: the AI recalls what it decides it needs. Measurement drove
the change. On lived-in use, pushed memories were used downstream about 3% of
the time, per-turn pushes went unused in a 12-day window while costing 39% of
push tokens, and a trial with the field (L5) switched off showed no loss. The
push rungs stay fully built and supported, one command away.

### Changed
- **The push rungs ship off.** L3 (per-turn injection), L4 (the in-thought
  metronome) and L5 (the field) now default to off, so a fresh store sits at L2:
  explicit and associative recall plus automatic capture. `fornixdb level L3`,
  `L4` or `L5` turns pushing back on, cumulatively as before. A store that set
  these dials explicitly keeps its setting. A store that never set them moves to
  pull-only on upgrade, and the host hooks then deliver due reminders and
  nothing else. `fornixdb level` shows where a store sits.
- `configure` / `doctor --apply-suggested` no longer suggests a value for
  `proactive_recall`. The push rungs are the owner's choice, and a suggested
  value would let a bulk apply undo a rung someone picked on purpose.
- The brief's recent-sessions list is shared fairly across projects. Unfiltered,
  each project gets at most two rows, and the rows a busy project pushed out are
  counted on one line instead of being dropped silently. One auto-capturing
  consumer had been filling the whole list. `brief --project` is uncapped.
- The brief's "most useful" rollup ranks endorsements first, then memories a
  model actually used, then raw recall count. A program polling the store had
  pumped two never-endorsed rows above everything a model had used. Each row now
  shows its used count.

### Fixed
- The brief no longer lists a future-dated row, such as a scheduled reminder,
  as a recent session.
- `reproject` no longer treats a forgotten memory as live. A memory forgotten
  without a successor could come back as an anchor or a candidate and be
  relabelled.

## [1.6.1] - 2026-09-01

*Documentation updates.* Wording and example text only — no functional change.

## [1.6.0] - 2026-09-01

*A topic has to name what a memory is about.* Tagging could only ever add, so a
bulk pass was a decision you could not take back — and a pass you cannot undo is
a pass you make timidly. This release supplies the missing verb, and then, with
undo in hand, makes the suggester worth trusting: it was proposing words like
"now" and "users", which would connect every memory to every other one.

### Added
- `untag <id> <topic>` takes a topic off a memory — the counterpart `tag` never
  had. Without it a bulk tagging pass was irreversible through the CLI, which is
  what made the first one timid: it hand-wrote its own rule and left a third of
  the rows alone rather than risk a mistake it could not undo. Removing a topic
  removes an edge, never a memory. When the last memory carrying a topic lets it
  go, the topic name goes with it, because a vocabulary word no memory uses
  connects nothing and would keep being offered as a suggestion.

### Changed
- The dream's topic suggester now proposes subjects rather than words. It was
  offering "now", "never", "day", "users" and "app" — all of which pass the
  retrieval stopword filter, appear all over a project, and would connect every
  memory to every other. Three things changed: a topic-side stoplist (kept
  separate from the retrieval one, which protects ranking and must not widen), a
  floor of three memories before an existing topic is worth spreading, and a
  shape rule that rejects identifier fragments like `e01`, `v2` and `72b`. On a
  lived-in store the junk disappeared from the suggestion set while real
  subjects survived.
- The untagged-memory worklist now says how many rows actually carry a
  suggestion, not just how many are untagged. The old count claimed more
  reviewable work than existed — 233 rows when about 169 had anything to act on.

### Fixed
- The reality check no longer reports a file that is sitting right there when
  its name holds more than one space. The candidate walk stopped after the first
  space, so `~/Desktop/Field Notes Draft.md` read as the missing directory
  `~/Desktop/Field`. It now walks up to three words, and still reports a spaced
  path that is genuinely gone.

### Documentation
- The dream worklist's `reproject` guidance no longer reads as "apply what you
  just saw". The worklist prints the best fifteen; `--apply` writes every
  proposal above the margin, which on a lived-in store is an order of magnitude
  more and is not trustworthy at the low end, because projects that share
  vocabulary attract each other's memories. Read the whole confident set first.
- `distill` now says that the `distilled` tag, not the rewritten gist, is what
  takes a session off the list.

## [1.5.0] - 2026-08-24

*A store you forgot should stay forgotten.* A number the disk-budget policy acts
on was counting files nobody meant to keep, and there was no way to take one out
— so the fix is a verb that removes a store from the count and, more to the
point, remembers that you did.

### Added
- `usage --forget <path>` stops counting a store toward machine usage, and
  `--unforget` puts it back. Any store opened with `--db` joins the machine
  registry permanently, so backups and throwaway stores registered themselves
  and inflated the total — on a real machine it read 63.8 MB against a true
  16.8 MB, which is the number the disk-budget policy acts on.

  The choice is remembered rather than merely applied. Every connect
  re-registers, so removing the entry alone is undone by the next incidental
  open — the same shape as a redemption reversed by the following suppression
  scan. A forgotten path is recorded and consulted at registration, so it takes
  `--unforget` to reverse. The store file is never touched, and a path can be
  forgotten before it exists, so one that reappears stays excluded.

### Fixed
- A function-local `from pathlib import Path` in one branch of the CLI
  dispatcher made `Path` local to the whole function, so any use of it earlier
  in that function raised `UnboundLocalError`. Nothing had used it earlier yet;
  the redundant import is gone.

## [1.4.1] - 2026-08-23

*One injection, counted once.* A measurement that decides what gets built has to
be right before the thing gets built. This one was not, and it was pointing at a
working channel.

### Fixed
- The usefulness scan charged twice for every push delivered on the
  per-turn seam. On that seam the host echoes a hook's output back into the
  attachment's content field, so the transcript records the same injected block
  in two places while the model is shown it once, and the scan summed both. The
  tool-call seams carry the block once and were never affected, so the whole
  error fell on one channel.

  The error was invisible because it was consistent: that channel simply looked
  expensive — expensive enough that trimming it was the obvious next piece of
  work. Corrected, it costs about half what it appeared to, which puts it
  mid-pack among the push channels rather than worst, and the channel it would
  have been trimmed in favour of is now the dearest of them.

  Measured push cost falls by roughly a seventh on a lived-in store, so `value`
  is that much less pessimistic about what memory costs. No behavior changed —
  only the accounting of what was already happening.

## [1.4.0] - 2026-08-23

*Memories that can find each other.* A memory reaches a model by its words or by
association, and association needs edges — shared topics and links. A store that
stops making them keeps answering keyword questions and quietly stops answering
the other kind. This release asks for topics where memories are written, proposes
them where they are missing, and lets the pass that creates links run until it is
finished.

### Added
- `dream --weave --passes N` keeps weaving until nothing is proposed or N passes
  have run. A pass proposes a reviewable number of pairs, which is right for a
  move that needs judgement and wrong for the one move here that does not — a
  `relates` edge only ever adds. Clearing a real backlog previously meant running
  the same command by hand two dozen times. One pass remains the default, and
  without `--weave` it does nothing.
- The MCP `remember` and `remember_many` tools accept `topics`. They had no way
  to set one at all, so every memory stored through that path was unclusterable
  by construction.
- The consolidation worklist lists memories carrying no topic, with suggestions.
  Suggestions prefer topic names the store already uses, because reusing a name
  creates an edge to the memories carrying it while coining a fresh word connects
  the memory to nothing.

### Changed
- Storing from the CLI without `--topic` now says so, and names the repair — the
  same way the write path speaks up when it splits an oversized gist.
- The pair scan reports how many candidates it found alongside the capped number
  it shows. It had been finding hundreds and reporting fifteen, so a worklist
  that read "fifteen connections to weave" was describing a backlog twenty times
  that size.

### Measured
On a lived-in store, weaving the association backlog — 354 links across 752
memories, no memory rewritten or removed — took the settle rate of a low-glue
workload from 19.8% to 50.2% over four hundred real queries: 122 gained an
answer, none lost one. Restoring topics to untagged memories was worth a further
2.7 points on the same corpus, and suggestions drawn from existing topic names
outperformed suggestions picked for distinctiveness alone. Recall ranking is
unaffected by either, which was verified rather than assumed.

## [1.3.1] - 2026-08-23

*Agreement up close, and a redemption that sticks.* Two places where the system
was drawing a conclusion the evidence did not support: agreement counted across
a whole memory regardless of how far apart the words were, and a memory's second
chance was withdrawn by the very evidence it had just overruled.

### Fixed
- The abstention gate ends on a count of how many content words a query and a
  recalled memory agree about, described as not scaling with document length. It
  did. Counted across a whole memory, a long one about something else collects
  the query's words scattered over pages of unrelated prose, in senses that have
  nothing to do with the question — and two of them was all the gate asked for.
  A memory's detail now contributes only through its single most agreeing
  window, so several of the query's words have to appear near one another rather
  than merely somewhere in the same record. The gist always counts wherever that
  window falls: it is the summary, and it is capped, so it cannot become a
  haystack of its own. Ranking is unaffected — the count feeds only the gate.
- A redemption is no longer reversed by the next suppression scan. Suppression
  is decided by scanning the host's transcripts, and those do not change, so a
  memory redeemed today still showed the same pushes and the same zero
  references tomorrow and was suppressed again immediately. Every deliberate
  "this one matters" signal — an explicit undo, a `show`, a `mark_helpful`, a
  rewrite — was losing to the evidence it had just overruled. Suppression now
  has to be re-earned from pushes that happen after the redemption, and the scan
  reports which memories it spared and why.

### Changed
- Store schema v14 adds one nullable column recording the push count a
  redemption overruled. Existing stores migrate forward automatically on open;
  memories redeemed before it existed keep being judged on their whole history,
  which is the behavior they have today.

## [1.3.0] - 2026-08-23

*A gist stays a gist, and both channels count.* A gist is what recall returns
and what a proactive push delivers, but nothing on the write path kept one short
— so gists grew into walls of text, and a push, which truncates, delivered them
as a headline cut mid-sentence. The ceiling is now enforced where memories are
written. Separately, the usefulness measurement learned to see the other half of
what it was measuring: memories the agent fetches for itself, which turned out to
be where most of the value was.

### Added
- `gist-backfill` brings gists written before the ceiling into line with it,
  splitting them the same lossless way and folding the overflow into detail.
  Dry-run unless `--apply`; superseded rows are never touched, so history is not
  rewritten. Re-embedding the changed rows is part of the operation and most of
  its value — a memory's first vector chunk is its name and gist together, so an
  oversized gist embedded as one blurred vector.
- `meta-gc` collects the per-session bookkeeping keys left behind by sessions
  that ended long ago. It runs automatically when a dream pass opens, alongside
  the other housekeeping that needs no judgement. A key whose session has no
  recorded row belongs to a session still running and is never collected.
- `field-stats` and `floor-stats` take `--since-days`. Without a window both
  average across every configuration a store has ever run under, which is how a
  closed trial's readings go on being counted after the dial that produced them
  is switched off.
- The usefulness scan and `value` now measure the **pull** channel — memories
  the agent fetched for itself — beside the pushed ones, and report what a
  downstream reference cost on each channel. Pulls are detected by the shape of
  a result rather than by parsing the command that produced it, so a write is
  never counted as a read.

### Changed
- A gist longer than 400 characters is split at the last sentence or paragraph
  boundary at or before the limit, and the overflow moves into detail. Enforced
  in the store itself, so every writer inherits it. Nothing is lost. The limit is
  measured rather than chosen: across a corpus of real sessions the rate at which
  a memory is referenced downstream peaks in the 301-400 band and falls away
  above it.
- `recall` and `timeline` on the CLI default to a 4,000-character output budget,
  which the same two tools on the MCP surface already had. `--max-chars 0`
  restores unlimited output.
- `value` counts pull cost and pull benefit alongside push cost and push
  benefit. Counting one side of each half-counted both. One consequence worth
  knowing when comparing with earlier figures: a citation is credited to
  whichever delivery preceded it, so a pull of an already-pushed memory takes
  the credit, and the referenced-push rate reads slightly lower than it did when
  pulls were invisible.
- The floor-log reader streams its file instead of reading it whole.

### Fixed
- `doctor` no longer reports config keys that are read through a named constant
  or built per session from a prefix. Every warning it raised on a lived-in store
  was one of these, and the real signals were buried underneath them.
- Use-credit and the floor outcome join are restricted to memories that were
  actually pushed, so a memory that was only pulled cannot have credit an earlier
  push earned written back to zero.

## [1.2.2] - 2026-08-04

*Documentation updates.* Wording only — no functional change.

## [1.2.1] - 2026-08-04

*Runs on your machine, not on ours.* Documentation and example updates.

### Changed
- The reasoned-pairs probe under `examples/` now takes its stores, its models
  and its endpoint from the environment — `FORNIXDB_PROBE_STORES`,
  `FORNIXDB_PROBE_MODELS`, `FORNIXDB_PROBE_ENDPOINT` — instead of values fixed
  in the file, so it runs anywhere without editing it. Unset, it probes this
  machine's default store with one small local model. The probe asks whether a
  *real, lived-in* store holds enough reasoned structure to be worth mining, so
  being able to point it at your own stores is the whole point of it.

## [1.2.0] - 2026-08-04

*Fast when it's full, honest when it's empty.* At twelve thousand memories a
recall cost a third of a second and opening a session cost six tenths of one —
nearly all of it spent on work that could be done differently rather than done
less. They now cost 27ms and 18ms, and return exactly what they returned
before, checked case for case rather than assumed. The other half of this
release is the opposite failure: recall claiming an answer it did not have,
because a note in the store happened to share one common word with an everyday
question it was never going to be able to answer.

### Added
- `projects` — the project labels in a store, their row counts, and which of
  them are spellings of one project. `projects --normalize` proposes the fold
  and changes nothing; `--apply` writes it. Propose-not-dispose, because
  deciding two labels mean one project is the owner's call.

### Changed
- Declaring a project in a prompt now reports its **canonical** name rather
  than the words typed, so a project has one name however you reach for it —
  "working on engramdb" resolves to `fornixdb`. Where two labels match at the
  same position the longest one wins, so a multi-word alias beats a prefix of
  itself instead of the answer depending on set iteration order. This is what
  lets an alias carry a spelling a directory name cannot hold: `RAndDLab`
  is R&D Lab, and `config project_aliases "RAndDLab=R&D,R&D Lab"`
  makes "pick up the R&D world" resolve it.

### Fixed
- **Recall on a large store is roughly fourteen times faster, and returns
  exactly what it returned before.** Similarity search compared the query
  against every stored vector one at a time in Python. It now compares against
  a block of them at once where numpy is available — which is wherever the
  bundled embedder is, since it brings numpy with it — and falls back to the
  original loop where it is not. On a store of 12,500 memories a recall went
  from 380ms to 27ms. The search is still exact: every vector is still scored,
  nothing is approximated or indexed, and the ranking is unchanged (verified
  case-for-case against the full golden set, and top-25 identical on the live
  store to within 1e-07). Nothing is cached between calls, so a memory written
  a moment ago is still visible to the very next recall.

- **Opening a session on a large store is no longer slow.** Every session starts
  with `brief`, which reads where each thread stands by walking supersede chains
  — and the column those walks follow had no index, so each link cost a scan of
  the whole table and a brief walked fifteen chains. On a store of 12,500
  memories `brief` took 606ms; it now takes 18ms, for about 100KB of index.
  `lineage` walks the same chains and gets the same speedup. Existing stores
  pick the index up on the next open, with no migration step and nothing to run.

- **Everyday questions your memory has no business answering now get an honest
  "nothing relevant".** Asked how tall a mountain is, how long to boil an egg,
  or how to renew a passport, recall could still claim it had an answer —
  because a note in the store happened to reuse one common word from the
  question. Every signal the abstention gate had was a *magnitude*, and a
  magnitude cannot separate "this answers the question" from "this contains
  that word": one accidental word in a short note outweighs several real ones
  in a long note. So the gate now also counts how many distinct meaningful
  words the question and the candidate answer actually agree on, because a real
  answer agrees about several things and a coincidence agrees about one. A
  sweep of twenty ordinary out-of-store questions leaked six before this and
  none after, on two stores of different shape and size, with no question that
  the store *can* answer falling silent. Unlike the score thresholds beside it,
  a count does not drift as a store grows.
- **An out-of-store question no longer gets an answer because one word means
  two things.** Recall's abstention gate trusts a strong literal-token match
  whose raw cosine corroborates it, and that corroboration bar was set when
  clearly-unrelated queries scored below 0.12. A growing store expired that
  premise: a question about *baking bread* matched a note about *baking*
  geometry — one shared word in two unrelated senses, which a static embedder
  cannot separate — and it cleared both halves of the test, so recall claimed
  to have an answer it did not have. The bar is now measured against what a
  real store actually produces rather than against the store it was born on.
  Nothing that legitimately answers a question is affected: the near-miss band
  this leg exists to rescue sits well clear of the noise.
- **One project, one spelling.** Capture takes a memory's project from the
  host's cwd basename, so the same project fragmented the moment a session ran
  from a differently-cased or renamed directory. Measured on this machine's
  store after the 2026-08-03 per-project directory split: 47 rows under
  `AIMemory` beside 219 `fornixdb` and 19 `FornixDB`, which split one thread
  three ways in `brief` and hid 66 rows from `--project fornixdb`, since every
  project filter was an exact, case-sensitive match. Labels are now
  canonicalized on the way in — at `store()` and `record_session()`, so no
  writer can reintroduce a variant — and a project filter matches every
  spelling the store actually holds, so a query still finds rows written
  before the fold and rows in a read-only peer that will never be rewritten.
  `brief`'s thread list groups case-insensitively for the same reason. Only
  case-folding and owner-declared aliases ever merge two labels.
- **ROADMAP no longer sells a rung that was measured and killed.** The
  association-gap section still presented model-mediated consolidation
  ("reasoned dreaming") as "the next achievable rung", with no trace of the
  2026-08-01 Phase 0 probe that closed it negative — three local models,
  180 questions, both bars failed, kill rule honored, feature not built. The
  section now records the negative and says plainly what follows from it: the
  work that pays is cross-cutting, measured by referenced-push rate, not
  climbing. The design doc had been marked CLOSED at the time; the roadmap had
  not, so a reader was being pointed at building the thing. The probe itself
  (`examples/reasoned_pairs_probe.py`) is in the tree — the negative is
  reproducible, not just asserted.
- `config project_aliases` no longer splits labels on whitespace, which had
  been silently tearing a multi-word project name ("site notes") into
  two junk labels so the real one never aliased. Groups separate on `;` or
  newline, labels on `=` or `,`; the first label in a group is now that
  project's canonical spelling.

## [1.1.0] - 2026-08-02

*The thread you can pick back up.* A long-running project already records its
own history — one status row per session, each superseding the last — and
nothing had ever walked it, so picking a project back up meant re-reading a
long prose narrative instead. Measured on a lived-in store: an eighty-five
edition arc that had cost over forty thousand tokens to read now reads for
about eight hundred.

### Added
- `lineage` — read how a long-running thread got where it is by walking its
  supersede chain, newest edition first, instead of reconstructing the story
  from a narrative file. A project that records its state as a run of status
  rows already carries its own history; nothing had ever walked it. Hand the
  command any edition, current or tombstoned, and it walks forward to the live
  tip first, so an old id and a new one return the same chain. Gists only and
  capped by `--depth`: on a real store an 85-edition arc reads for roughly 800
  tokens where the equivalent prose ran to over forty thousand.
- `brief` now opens with **where threads stand** — the current status row of
  each project, ranked by how recently that thread moved, with the number of
  editions behind it. A memory that supersedes another *is* a status update, so
  this reads a structure the store already has rather than needing a naming
  convention or a new column. It exists because the salience ranking could not
  do this job: a resume pointer sits at default salience and loses to any
  long-lived reference row, so the single most useful row for picking a project
  back up was the one the brief reliably failed to mention.
- The proactive block now tells an agent, once per session, that the store is
  WRITABLE and how to write to it (the CLI invocation for this store). Without
  it the injected block is the only evidence of FornixDB a host without a
  registered MCP server offers, and an agent that searched its tools for
  memory verbs found none and concluded — confidently, and wrongly — that the
  store was read-only and it could not record anything. Sent on the first
  block of a session only, so it costs about 25 tokens per session rather than
  per turn; `config writeback_hint off` disables it.

### Fixed
- Task/closure supersede proposals no longer offer to close a STANDING
  DIRECTIVE. A `feedback` memory is a rule with no completion state, and only
  another `feedback` memory can revoke it — previously an unrelated session
  note saying "implemented" was proposed as the closure of "do NOT write
  Python procedural geometry generators", which had itself tripped the task
  gate on words inside the owner's quoted speech. Accepting such a suggestion
  tombstones a live rule out of the corpus in one command, so this is a
  destructive false positive rather than a merely noisy one.
- Auto-captured session records (`source` `claude-code-transcript`) are barred
  from both sides of a task/closure pair. Their headline is the user's opening
  request, not a status the memory asserts: "tell me the next steps" read as
  an open task forever and "we just completed the paths" read as its closure,
  so every pick-up-the-project session appeared to close every other one.
- Below a strong cosine (0.65), a task/closure pair must now also share at
  least four subject words, lifecycle vocabulary excluded. In a store whose
  rows all come from a few long-running projects, cosine just above the 0.50
  gate means little more than "same project vocabulary": measured on a live
  store, every false proposal in a 13-pair batch sat at 0.51–0.54 and shared
  at most three subject words, while genuinely-related pairs shared 6–18.
  Above 0.65 the embedding stands on its own, which keeps terse real closures
  working. Live effect on that store: 15 proposals, all false, went to 0.
- The write-time and MCP "this closes an open task" notes are phrased as the
  guesses they are, and say to read the other memory before superseding.

- The push-usefulness CLI commands (`usefulness-scan`, `suppress`, `value`)
  no longer hardcode `~/.claude/projects` as their default transcript source:
  the default is now the same resolution dream's refreshes use — env
  `FORNIXDB_TRANSCRIPTS`, else the store's `transcripts_path` config (with
  the same off-sentinels), else the Claude host default. On a
  second-consumer store with its own transcript source (a second consumer's), the old
  default silently scanned another host's sessions against it — the
  cross-store id-collision mode of the 2026-07-03 phantom-credit bug.
  An explicit `--transcripts` flag always wins.

## [1.0.0] - 2026-07-26

The stability release. The feature surface — recall by subject, time, and
meaning; supersede-with-history; prospective memory that nags; the dream
consolidation pass; the measured usefulness loop (scan, use-credits,
suppression, eval fence); the L5 field trimmed to its measured proven
domains; senses; one-machine concurrency safety; multi-agent stores + shared
tier — is complete and has been hardening under daily multi-agent use for
seven weeks and 200+ commits. 1.0.0 freezes its contracts.

### Added
- **Truthful reminder audits** (`due --audit`): every reminder ever stored,
  each with a derived status — scheduled / suppressed (superseded before due
  — correct silence, with the successor named) / delivered-still-open /
  delivered-closed / DUE-undelivered / retired. A raw prospective-table read
  conflated three meanings of `delivered_at IS NULL`; the audit derives the
  distinction from state the store already has (no new columns).
- **brief resurfaces lost reminders**: a reminder delivered 1–7 days ago with
  no closing supersede prints one line at session start ("delivered … but
  never followed up") instead of evaporating into whatever session it
  happened to land in. Clears naturally when a follow-up row supersedes the
  reminder, or on forget.
- **Orphan-tombstone lineage heal**: the forget-then-rewrite flow retires a
  memory *before* its replacement exists, an order in which
  `supersede()` can never record lineage. `store()` now adopts a same-kind
  near-duplicate (cosine ≥ 0.88) tombstoned successor-less within the last
  hour: writes `superseded_by` + the `supersedes` link, so provenance
  survives the natural agent workflow.
- **ROADMAP "The association gap"**: an honest statement of what the L5
  field is (a measured ambient association channel) and is not (human-grade
  association), why its ceiling is structural, and the road past it —
  model-mediated consolidation ("reasoned dreaming") next, grounded
  association as the long view.

### Changed
- `forget_memory` (MCP) steers replace-with-rewrite toward
  remember-then-supersede and says so in its response (schema budget
  deliberately raised 2300 → 2360 per the never-trim principle).
- README/ROADMAP L5 claims replaced with the measured story: trimmed to
  proven domains in the 0.8.14 honing round; 2026-07-26 re-measure 17%
  referenced-downstream (4× pre-trim), kept by pre-registered gate review.
- README notes the backtick/double-quote shell trap for stored text.

## [0.8.15] - 2026-07-20

### Fixed
- Time-window recall (`timeline` / `multi_timeline`) now keeps the **most
  recent** rows when a window holds more than `limit`, instead of the oldest.
  Previously `ORDER BY event_time ASC LIMIT n` (and the multistore merge's
  `[:limit]`) returned the earliest events and silently dropped what happened
  most recently — so on a busy day "what happened today" could omit the entry
  just recorded. Results are still presented oldest-first; windows within
  `limit` are unaffected.

## [0.8.14] - 2026-07-18

### Fixed
- `usefulness-scan` now unwraps the host's JSON-escaped `hookSpecificOutput`
  stdout wrapper before testing the settled-block marker, so L5 settled
  pushes are attributed to L5 instead of silently blending into L4 (the
  `"\nsettled: "` test could never match an escaped newline — the L5 gate
  readout had been a structural zero since the instrumentation shipped).
  Push char/token costs are now measured on the unescaped block.
- `field-stats` beat buckets are disjoint: a settled beat whose gists were
  all session-deduped/trimmed now counts as `settled_quiet` (cost ~0) instead
  of double-counting as an abstention and driving the derived `degraded`
  count negative on real logs.

### Added
- `usefulness-scan --since-days N`: windows the scan to sessions that started
  in the last N days (whole sessions only, so push→cite attribution never
  splits a session) — reads a change's before/after instead of the
  all-history average. `--apply` refuses a windowed scan (use-credits are an
  absolute set; a window would erase credit earned outside it).
- Sense captions can finally be pushed: percept rows embed with a modality
  prefix ("heard: acoustic guitar" instead of the bare caption — a 1-3-word
  caption structurally under-overlaps long queries, so every percept sat
  below the proactive floors on queries it was dead-on for), and the
  low-information push filter exempts `senses:*` rows (their brevity is the
  modality's natural shape, not a content-free opener; the cosine floors are
  their relevance gate). `fornixdb embed --refresh-senses` re-embeds a
  store's existing percepts so pre-existing stores pick up the prefix.
- L5 config hardening: `config parallel_domains` now validates domain ids at
  write time (a typo'd trim used to store garbage that the read side silently
  expanded to ALL domains) and accepts `off`/`all`/`none`/`default` to clear
  the trim; `config parallel_limit` requires a positive integer or `off`.
  Read side degrades to defaults on hand-edited garbage instead of dying on
  the beat hot path. A bad `config <key> <value>` now prints `refused: …`
  and exits 1 instead of a traceback. Both keys now appear in the bare
  `config` listing (a standing trim was invisible before).

## [0.8.13] - 2026-07-18

### Fixed
- Abstention gate: a cosine hit inside the floor band `[0.30, 0.40)` now needs
  minimal literal-keyword corroboration (`kw_rel >= 3.0`) to count as an
  answer; at `>= 0.40` (`RECALL_ANSWER_COS_STRONG`) the vector match still
  stands alone. Closes a live abstain leak introduced by long-document
  best-chunk scoring: every chunk of a multi-chunk ingested file got its own
  shot at the 0.30 floor, and one deep chunk of a 9.5KB file brushed 0.335
  against an out-of-store query with almost no shared vocabulary (kw_rel
  1.73). Measured on the golden set, every real near-floor positive shares
  some query vocabulary (minimum kw_rel 3.54); the noise mode doesn't. The
  cosine leg now mirrors the keyword leg's corroboration rule.

## [0.8.12] - 2026-07-17

### Added
- Markdown↔store staleness correlation (dream-time): each markdown memory file
  in the bridge's `native_dir` whose body carries a forward-looking marker
  (PICKUP / NEXT / TODO / pending / resume-here …) is checked against the
  store's episodic timeline — an episodic row recorded AFTER the file's last
  edit, carrying closure language and cosine-close to the file's imported row
  (stored vectors only; model-free, zero billed tokens), flags the file as
  possibly OVERTAKEN. Flags land in the dream worklist (`markdown_stale`) and
  `brief` prints a one-line pointer while an unreviewed flag stands (~30–60
  tokens on a hit, silence otherwise; flags are revalidated cheaply at read
  time, so rewriting the file clears its flag immediately). Accept a reviewed
  false positive forever with `link <file-row> <session-row> --relation
  distinct`; `config dream_markdown_stale off` disables. Motivated by a live
  miss (2026-07-17): a hand-maintained PICKUP block presented finished work as
  pending for days while the store's passive capture had recorded the truth
  the day it happened — the pushed markdown claim won by default because
  nothing forced the cross-check. Now the dream is that cross-check.
- `transcripts_path` is now a first-class setting: shown by bare
  `fornixdb config` (with the set-it-on-one-store-only caution — memory ids
  collide across stores), and offered as a `configure` wizard step with
  directory validation and an `off` clear. Previously it could only be set
  blind (`config transcripts_path <dir>`) and never appeared in the listing,
  so whether it was set was invisible. It gates dream's pass-open use-credit
  and push-suppression refreshes.

### Documentation
- README: new "Long-running agents and loops" section — what proactive recall,
  mid-loop checkpointing, and exactly-once reminder delivery add to a scheduled
  or self-pacing agent loop, plus the sub-agent and parallel-loops behavior.
- INTEGRATION.md: new system-prompt tip — keep one anchor word when
  paraphrasing a recall query (measured live: paraphrases missed exactly when
  every content word drifted at once).

## [0.8.11] - 2026-07-16

### Added
- One-machine concurrency safety across agents, processes, and threads:
  - `MemoryStore` is thread-safe — share one handle across threads; it keeps
    one SQLite connection per thread (per-thread stores in hosts are no
    longer necessary).
  - `MemoryStore.write_txn()` — BEGIN IMMEDIATE transaction for
    read-then-act writes; adopted by supersede (name handoff), reminder
    delivery/rearm, suppression stamping, tier and prune passes.
  - `config busy_timeout_ms <ms>` (default 5000) — how long a connection
    waits on a locked store; raise it on stores that coexist with long
    admin passes (dream, shrink/VACUUM).

### Fixed
- Schema migration is race-free: concurrent opens across a version bump used
  to both probe the stale shape and both ALTER (the loser died with
  "duplicate column name"); migration now runs single-winner under
  BEGIN IMMEDIATE, and an interrupted FTS rebuild is finished by the next
  opener. Routine connects of an already-current store no longer take the
  write lock at all.
- `prospective.due()` claims reminders inside the delivery transaction, so
  two hosts polling the same store can no longer both deliver the same
  reminder.
- The machine store registry is written atomically and recovers from a torn
  file; floor/field/suppress side-logs append each record with a single
  O_APPEND write so concurrent writers can never tear a line.
- `remind()` writes its memory row and its prospective (delivery-state) row
  in ONE transaction — a crash between the two used to leave a dud that read
  as a memory of the intention but never fired. `store()`'s insert, its
  topics, and any companion row now land or roll back together.

## [0.8.10] - 2026-07-16

### Fixed
- Hybrid recall's abstention gate no longer false-abstains on a top hit
  anchored by literal tokens whose cosine sits just under the vector
  shortlist floor: `recall_has_answer` now implements the keyword leg of its
  original calibration — a strong FTS anchor (`kw_rel ≥ 7.1`) corroborated
  by the raw, unfloored cosine (`≥ 0.15`) counts as a real answer. Pure
  common-token overlap (raw cosine ~0) still abstains regardless of its
  bm25 magnitude.
- Ranking is now limit-stable: the keyword keep-set and FTS re-rank
  overfetch were scaled by `limit`, so the same query could return a
  different *order* depending on how many rows the caller asked for (a
  mid-ranked bm25 row kept its keyword relevance in a wide fetch but lost
  it in a narrow one). Both depths are now the constant `FTS_BLEND_KEEP`.
- `pyproject.toml` version caught up (the 0.8.9 release bumped
  `__init__.py` only, so pip-installed copies reported 0.8.8).

## [0.8.9] - 2026-07-15

### Fixed
- **The field's minority report (`parallel_dissent`) now actually reaches the
  model.** The tension line was appended last to the settled L5 block and the
  char-budget trim popped from the end first — so it was always the first line
  cut. With `parallel_dissent` on, it reached the model in 0 of 237 settled
  injections. The winning cluster is now trimmed to budget *first*, then the
  tension line is reserved on top (only when the cluster it dissents from
  survived) — it costs one extra short line, and only on genuine dissent.
- **`dissent_emitted` in the field log now means what it says.** It recorded
  "dissent was computed" (`parallel_dissent` on and a shadow existed), not
  "the tension line reached the block" — conflating shadows the model never saw
  with real exposures. It is now true only when the dissenting id actually
  survived render + trim into the emitted block.

### Changed
- The L5 field's winner-cluster budget (`parallel_block_max_chars`) default is
  now 500, up from 400 (still below the L3/L4 budget of 600).

## [0.8.8] - 2026-07-14

### Changed
- **Chronically-unreferenced memories are muted from the proactive-push
  channels.** Push noise concentrates in a handful of memories that surface
  every session and are never once acted on downstream. The cosine floor
  provably can't filter them — useful and noise push-cosines fully overlap
  (measured 2026-07-12) — but each memory's own *push outcome history* can. A
  memory pushed `>= N` times with `<= M` downstream references (defaults 8 / 0,
  config-tunable) is now proactive-suppressed: excluded from the L3/L4/L5 push
  channels only. It is **never** hidden from explicit `recall`/`show`/`timeline`
  (a hard invariant), and it is redeemable — `show`, `mark_helpful`, a
  supersede, or a gist edit clears the suppression, and the scan itself
  un-suppresses any row that has since earned a reference.

### Added
- **`fornixdb suppress`** — `--scan` (dry-run the rule against push-outcome
  stats), `--apply`, `--list`, `--undo`. The scan reuses the same
  push-statistics pass as the use-credit loop, so there is one source of truth.
  Suppression decisions are logged to `suppress_log.jsonl` beside the store, and
  the `dream` pass refreshes them at pass-open (gated exactly like the
  use-credit refresh, with the cross-store id-collision guard).

### Migration
- **Schema v13** adds `proactive_suppressed_at` plus the justifying push stats.
  The migration is an idempotent, nullable `ALTER` — no data is rewritten and
  existing rows stay unsuppressed until a scan runs.

## [0.8.7] - 2026-07-11

### Fixed
- **A 0-row `ack()` no longer parks the store's write lock.** Hosts call
  `prospective.ack()` on every owner turn, and almost every call matches
  nothing — but the `UPDATE` still opened a write transaction, and the commit
  only ran when rows changed. The connection then held the WAL write lock
  indefinitely, so every *other* connection's writes died with "database is
  locked" after the busy timeout. A host sharing one connection everywhere
  never sees it; one connection per thread hits it immediately (found live
  2026-07-11 when it took out a voice host's camera and hearing mid-demo —
  the sense paths open their own store connections and died at connect).
  `ack()` now commits unconditionally.
- **Spoken-word numerals in time phrases.** Voice hosts hand the transcriber's
  text straight to `parse_due`/`parse_when`, and Whisper writes small numbers
  as words: "remind me in five minutes" and "the last several minutes" both
  failed live while typed "in 2 minutes" worked. Both parsers now normalize
  whole-word numerals (one…nineteen, twenty/thirty/forty/fifty, compounds
  like "twenty-five") to digits before matching — this also lets clock times
  arrive spoken ("friday at three pm") — and "several" is understood: "in
  several minutes" schedules ~5 minutes out, "the last several minutes" is
  the colloquial just-now window.

## [0.8.6] - 2026-07-10

### Added
- **Urgent reminders nag until acknowledged.** `remind_me(..., urgent=true)` /
  `fornixdb remind --urgent`: instead of firing exactly once, an urgent
  reminder is re-delivered every `nag_interval_minutes` (config, default 5)
  up to `nag_max_attempts` (default 6) — the way a person nags themself about
  medication but not about the mail. What ends the nag is the only observable
  evidence a reminder reached a person: the owner responding with *anything at
  all* after a delivery (`prospective.ack()` / `fornixdb ack`, called by hosts
  on every owner turn — never a model interpreting "got it"). An urgent
  reminder that exhausts its attempts stops spamming the empty room but never
  silently dies: `prospective.unacknowledged()` reports it at the next session
  start and re-arms the cycle for the fresh chance at presence. Urgent
  intentions are stored at salience 0.9, so the memory of them stays sharp
  after delivery. Schema v12 (three additive columns on `prospective`;
  existing 0.8.5 reminders migrate in place as non-urgent — behavior
  unchanged). Normal reminders are untouched: fire once, done.

## [0.8.5] - 2026-07-10

### Added
- **Prospective memory — remembering to remember.** `remind_me(what, when)`
  (MCP) / `fornixdb remind … --when …` (CLI) stores an intention as an
  ordinary episodic row whose `event_time` is its due time, plus a
  `prospective` side-table row carrying delivery state (schema v11, additive).
  Hosts poll `prospective.due()` on their natural heartbeat — each chat turn,
  a voice loop's idle tick, session start — and deliver what comes back;
  `delivered_at` makes every reminder fire exactly once, then the row lives on
  as a normal memory of the intention. `prospective.upcoming()` previews what's
  ahead. No scheduler threads: the host owns the clock, the store owns the
  intentions.
- **`timeparse.parse_due()` — future time phrases.** "in 20 minutes",
  "tomorrow morning", "tonight", "friday at 3pm", "next week", "june 5 at
  6pm", ISO stamps; clock times already past today roll forward. `parse_when`
  gained the matching future QUERY windows ("tomorrow", "next week",
  "upcoming"), so `recall_timeline` answers "what's coming up?" from the same
  reminder rows.
- **Delivery is wired into the existing surfaces.** The per-turn proactive
  recall block leads with due reminders (they bypass the relevance gates — a
  reminder is due by clock, not by topical similarity); `startup_context`
  reports what came due while nobody was listening plus the next 48 h; the
  MCP tool set gains `remind_me` (default-on).

## [0.8.4] - 2026-07-10

### Added
- **The ear: `senses.listen()` — one-shot hearing.** The audio twin of
  `glance()`: capture a short clip from the microphone, answer "what do you
  hear?" with a sound-scene gist, and remember it as an ordinary hearing
  memory. Backed by the new `adapters/mac_audio.py` — `capture_clip`
  (ffmpeg/avfoundation), `clap_tagger` (zero-shot sound-scene labels), and
  `clap_embedder` — all sharing one CLAP tower
  (`laion/larger_clap_music_and_speech`).
- **The machine's warmth: `mac_proprioception.read_temperature()`.** Apple
  Silicon die temperatures via the IOHID sensor interface (sudo-free;
  calibration sensors excluded, hottest plausible die reported) plus the
  battery thermistor via `ioreg`, so a body/feel adapter can say how warm the
  machine actually is. Injectable `hid=` / `run=` seams keep it unit-testable;
  degrades to `None`s on any failure.

### Fixed
- **`store()` resolves the embedder BEFORE inserting the new row.** The
  embed-on-write first-use backfill ran after the new row was committed but
  before it was embedded, counting the in-flight row itself as a gap — every
  write from a fresh store handle printed `FornixDB: embedded 1 memories…`.
- **`timeparse` understands colloquial just-now phrases.** "the last minute",
  "the past few minutes", "a couple of moments" and friends now map to the
  just-now window instead of raising.
- **`capture_clip` runs ffmpeg with `-nostdin`.** ffmpeg inheriting the
  caller's tty could flip the terminal into raw mode and race the host app for
  keystrokes (it froze a voice-loop host); audio capture never touches stdin
  now.

## [0.8.3] - 2026-07-09

### Fixed
- **Every connection now sets `PRAGMA busy_timeout=5000`.** WAL lets readers and
  a writer coexist, but a checkpoint or a recall that writes could still collide
  with a concurrent writer — most sharply when the live watch thread commits
  keyframes while the main connection recalls — and with no busy-timeout that
  collision was an immediate `SQLITE_BUSY`. SQLite now waits up to 5s and
  retries instead of erroring.
- **Camera-index probe no longer prints backend chatter.** Probing an index past
  the last real camera made AVFoundation shout `out device of bound` /
  `camera failed to properly initialize!` straight to fd 2 (bypassing Python and
  OpenCV logging). The probe — which already handles the failure via
  `isOpened()`/frame checks — now runs under an fd-2 silencer, so `look` / watch
  start cleanly on a single-camera Mac.

## [0.8.2] - 2026-07-09

### Added
- **The live senses are now MCP tools — `look`, `feel`, `see`, `recaption` —
  default-OFF.** An MCP client (Claude, a local model, any) can now perceive through the
  standard tool interface, not just the CLI: `look` (one-shot "what do you see
  right now?"), `feel` (capture the machine's battery/body state as a tactile
  memory), `see` (caption + remember an image on disk), `recaption` (dream-pass
  fill of watch placeholders). Because they reach hardware (a camera, the
  battery) and a local model, they ship **off** — a new default-off tier
  (`DEFAULT_OFF_TOOLS`, tracked via a separate `mcp_tools_enabled` key, tier
  label `sense`). Turn them on per store with `fornixdb tools enable <name>` or
  in `fornixdb configure`, where they now appear as toggles. A disabled sense
  stays callable if a client already knows it; default-off only keeps it out of
  `tools/list` (the prefill), so the memory-tool footprint is unchanged for
  stores that don't opt in. Each fails loudly (a clean tool error, never a
  crash) when the camera or model is unavailable.

## [0.8.1] - 2026-07-09

### Added
- **Look once, right now — `senses.glance` + `fornixdb look`.** A synchronous,
  gate-free counterpart to `watch()`: grab the CURRENT frame from a source
  ("camera" / "camera:N" / "screen" / a video path), caption it immediately with
  a local VLM, and return the sentence — the answer to "what do you see right
  now?". Unlike the watch loop it never waits for a salient scene change, so an
  assistant asked on demand describes the moment of asking, not the last thing
  that crossed the gate. Ephemeral by default (caption the frame, delete the
  still, write nothing); `remember=True` records it as a `see` memory and, like
  a live watch commit, drops the still to the `vector + gist` rung unless
  `keep_keyframe`. CLI: `fornixdb look [--source S] [--model ID] [--remember]
  [--keep-keyframe]`.

### Fixed
- **`watch` rejects `drop_keyframe_after_commit` without a captioner.** The
  combination stranded a placeholder the dream pass could never fulfil (the
  still is gone, but only a templated gist was written). `run_watch` now raises
  `ValueError` instead of silently stranding it — the two are only coherent
  together (caption inline, then drop).

## [0.8.0] - 2026-07-09

### Added
- **Live watch controls — `should_continue` and `drop_keyframe_after_commit`.**
  `watchloop.run_watch` / `senses.watch` gained two options for running the
  watch loop as a background "live eyes" thread rather than a fixed-duration
  capture. `should_continue()` is polled once per frame and stops the loop
  cleanly when it returns False (the stop signal for a thread with no
  `max_seconds`); on stop the frame generator is now closed immediately so an
  adapter's release (e.g. the camera's `cv2.release`) runs at once instead of at
  GC. `drop_keyframe_after_commit` deletes each keyframe and nulls its
  `source_ref` once the caption gist and modal vector are stored — the fidelity
  ladder (`keyframe+vector+gist → vector+gist`) applied at capture time, so live
  capture with an inline `captioner` leaves no stills on disk while
  same-modality recall (the surviving vector) still works.
- **Dream-pass captioning for the watch loop — `fornixdb.recaption`.** The
  watch loop keeps its 2 Hz path model-free: every committed keyframe lands
  under a *templated* placeholder gist (`watch[screen]: scene change`). This new
  pass fills the real ones. `recaption.pending_captions(store)` is the worklist
  (live sight memories still holding a placeholder, oldest scene first, keyframe
  verified on disk); `recaption.recaption(store, captioner)` runs a local VLM
  `(keyframe_path) -> str` over each and rewrites the gist in place via
  `set_gist` (re-embedding the text lane) — so a *text* consumer can finally
  recall what was seen. Pure and injectable like `watchloop`: the captioner is a
  callable, nothing here imports a model, and the pass is idempotent (keyed on
  the placeholder text), non-destructive (a decayed keyframe or an empty caption
  is skipped, never clobbers), and crash-proof (a per-frame captioner error is a
  skip, not an abort).
- **`fornixdb recaption` CLI** — `fornixdb recaption [--dry-run] [--limit N]
  [--model ID]`. `--dry-run` lists the keyframes awaiting a caption with no VLM
  loaded (model-free); a real run captions them and prints each rewrite. The
  `dream` report now surfaces the same worklist (`👁 N watch keyframes still
  hold a templated placeholder`) so the perceptual backlog shows up alongside
  the text consolidation work — dream itself stays stdlib-only; captioning is
  the separate model-bearing command.
- **Ollama-backed captioner — `mac_vision.vlm_captioner(model="qwen2.5vl:7b")`.**
  A reference captioner that is *pure stdlib* (urllib POST to the local Ollama
  daemon), so the `[mac]` extras don't grow. `ollama pull <model>` is the only
  setup; any permissive local vision model serves (qwen2.5vl / llama3.2-vision /
  minicpm-v / moondream). Defaults to `qwen2.5vl:7b` (Apache-2.0) — on a
  same-frame A/B it read scene detail llava missed. Local-first (defaults to
  localhost) and fails loudly with an actionable message when the daemon is
  unreachable or the model isn't pulled.

## [0.7.1] - 2026-07-08

### Added
- **The watch loop has Mac stream adapters — `senses.watch()` now runs.** P2
  of the watch() design. `fornixdb.adapters.mac_camera` yields
  `(timestamp, frame)` pairs from the webcam (`cv2`), the screen
  (`screencapture`, zero-dependency), or a video file; `fornixdb.adapters.mac_vision`
  embeds each frame with a CLIP image tower on MLX (Apple-silicon-native — the
  same vectors feed both the salience gate's hot path and the latent lane).
  `senses.watch(store, "camera"|"screen"|<file>)` resolves the source, builds
  the embedder, and drives `watchloop.run_watch`; committed keyframes only land
  under `<store_dir>/senses/watch`. Everything Mac-specific imports lazily, so
  the core and the whole test suite stay stdlib-only.
- **`fornixdb watch` CLI** — `fornixdb watch --source screen|camera|<file>
  [--seconds N] [--rate HZ] [--window S] [--threshold D] [--max-commits N]
  [--project P]` prints each committed frame as it lands
  (`#id  reason  span  gist`) and stops cleanly on Ctrl-C. Owner-started only —
  no watch MCP tool, no always-on capture, and the default source is `screen`
  so a bare invocation never opens the camera. A frame commits when its CLIP
  distance from the recent scene exceeds the salience threshold (default
  `0.20`, field-tuned for camera+CLIP; `--threshold` overrides). Captions are
  templated at commit (a dream pass fills real ones later — the hot path stays
  model-free).
- **Optional `[mac]` extras** — `pip install 'fornixdb[mac]'` adds the
  camera/embedder dependencies (`opencv-python`, `pillow`, `mlx`,
  `huggingface-hub`, `numpy`), all imported lazily inside the adapters only.
  The watch embedder is a standard CLIP image tower on MLX: the CLIP code is
  vendored from Apple's mlx-examples (MIT), and weights are pulled once from
  the permissively licensed `mlx-community` repos (Apache-2.0). No PyPI package
  in the extra pulls in a heavy tree, and nothing is GPL or unlicensed.

## [0.7.0] - 2026-07-07

### Added
- **The watch-loop core is real** (`fornixdb.watchloop.run_watch`) — P1 of
  the watch() design: pure and injectable (no camera, no clock, no sleep),
  it drives any adapter's `(timestamp, frame)` iterator through the salience
  gate and turns each commit into a `see` memory with a real event-time
  span. Frames that never commit never touch disk (bytes frames are written
  under `keyframe_dir` only at commit time; path frames pass through);
  windows cut at boundaries with `window_seconds` as the maximum; captions
  come from an optional local captioner, else a recallable templated gist a
  later dream pass can upgrade; gate lane (`embed(frame)`, fast, pre-file)
  and latent lane (`ModalEmbedder`, committed keyframes only) are separate
  on purpose. `see()` gained an optional `event_time_end` so a sight memory
  can carry a span. `senses.watch()` still raises honestly — what remains is
  the stream-source adapter layer (camera / screen / file).
- **`senses.feel()` — machine proprioception, no robot required.** Remember
  one sensor reading (power source, charge, thermal, lid) as an ordinary
  episodic memory: a reading is a dict of named values (or a plain string),
  the gist is a templated state line, and NO embedder is needed — the gist
  lane alone makes it recallable ("when did the laptop go on battery?"). The
  full dict lands in `detail` as JSON; the source is `sensor:<name>`. Robot
  endpoints (force, contact, IMU) are the same pattern, later adding a
  sensor-domain `ModalEmbedder` for the latent lane.
- **The feel-loop core is real** (`fornixdb.feelloop.run_feel`) — the
  proprioception twin of the watch loop: pure and injectable (no sensor, no
  clock, no sleep), it drives any adapter's `(timestamp, reading)` iterator
  through a plain field-diff gate and turns each commit into a `feel` memory.
  It commits the first reading, any reading whose watched fields change, and
  a heartbeat after a quiet stretch; `ignore_fields` drops noisy drift (a
  minute-to-minute `percent`) from change detection while still recording it.
  Ships with a reference Mac adapter (`fornixdb.adapters.mac_proprioception`)
  that reads power/battery state via `pmset` — pure `parse_batt` core plus a
  thin subprocess wrapper and a coarsened frame generator.
- **`fornixdb feel` — proprioception from the command line.** `fornixdb feel`
  captures the Mac's power/battery state now; `fornixdb feel "lid closed"
  --sensor lid` captures any literal reading (platform-neutral); `fornixdb
  feel --live [--seconds N]` runs the change-gated loop, printing each commit
  and stopping cleanly on Ctrl-C. `examples/feel_demo.py` shows the same
  machinery a level down against a throwaway store.

## [0.6.0] - 2026-07-06

### Added
- **`fornixdb tokens --billed` — the billed (token-turn) view, measured from
  your host's own transcripts.** `tokens` counts each token once
  (context-space), but a stateless host re-sends the whole conversation on
  every API request — one request per tool call, 30–150+ per session — so
  host usage panels attribute *token-turns*, 30–150× the once-counted
  figure. The new report reads the per-request `usage` records in the
  host's transcript JSONL (the same numbers its usage panel aggregates) and
  weighs every proactive push (per channel L3/L4/L5), `mcp__fornixdb` tool
  call, and id-matched tool result by the requests that re-read it; the
  resident schema/instruction surface is shown as a deferred…eager band,
  since transcripts don't record how the host loaded schemas. Live 7-day
  readout on the reference store: all FornixDB content = **1.9%** of 625M
  billed tokens, nearly all ~0.1×-price prompt-cache reads. `tokens`,
  `value`, README, and BENEFITS now state both units explicitly — the
  multiplier applies to the cost *and* savings sides equally, so the net
  verdict's direction survives the unit change.
- **The senses capture core: `see` and `hear` are real** (single artifacts;
  the live `watch`/`feel` loops remain honest TBD). `see(image)` stores a
  percept the SENSES.md way — caption as gist (a passed string or a local
  captioner callable; the gist embeds through the ordinary text path, so
  cross-modal recall works immediately), the file on disk as `source_ref`
  (never the blob; a missing file is refused, no dangling pointers), and an
  optional `ModalEmbedder` vector in the new latent lane. `hear(audio)` runs
  **two lanes with the non-speech one required**: sound carries meaning with
  zero words (a crosswalk beep, whistling, a kettle), so every sound memory
  needs a sound-scene caption, and speech — when present — rides *with* it
  (gist leads with the scene and quotes the words; the full transcript goes
  to detail). A transcript alone is rejected as an incomplete memory of a
  sound.
- **`fornixdb.salience` — the gate that turns dense sampling into sparse
  memories.** Pure and hardware-free: EMA-referenced embedding distance,
  one commit per scene change (hysteresis re-arm), heartbeat commits to
  anchor quiet stretches, caller-supplied clock. The capture loops will feed
  it; anything producing vectors can use it today.
- **Schema v10: `modal_embedding` (new table only).** The latent lane — a
  perceptual memory's modality vector, one row per model, beside its
  ordinary caption embedding; similarity (`senses.modal_neighbors`) is
  scored strictly within one model's space, so embedding spaces never mix.
  The hot text path is untouched.
- **SENSES.md — the multimodal design, published.** The architecture behind
  the declared-TBD `see`/`watch`/`hear`/`feel` entry points: a RAM-only
  sensory buffer sampled densely, a salience gate that commits only on
  divergence from the recent past (plus heartbeat anchors), and ordinary
  store rows (caption gist + `ModalEmbedder` vector + `source_ref` artifact
  + real event-time spans). Two independent recall lanes (captions through
  the existing text space = cross-modal recall from day one; per-modality
  latents for similarity and gating), a fidelity-ladder decay
  (clip → keyframe → vector → gist-only), and `feel()` provable with no
  extra hardware as machine proprioception. Design only — the stubs still
  raise `NotImplementedError`; README and the stub message now link the doc.

## [0.5.0] - 2026-07-04

### Changed
- **L5 parallel multi-domain activation is now DEFAULT-ON.** `parallel_recall`
  reads **on** when unset, so a fresh store starts at rung **L5**: every L4 beat
  gathers through the field (seven domain-scoped recalls settling by
  corroboration) unless the owner steps back down (`level L4`, or
  `config parallel_recall off`). 0.5.0 was reserved for exactly this flip.
  The evidence behind it, from live dogfooding on a 476-memory store:
  - **No harm**: in the floor-log join against scan outcomes, 783 of 818
    surfaced pushes scored *useful* vs 35 *noise* (~96%) with L5 contributing
    the large majority of floor evaluations; field beats cost ~307 ms median
    (343 ms max) and honesty properties held (no corroboration → clean L4
    degrade, nothing fabricated).
  - **The gate readout keeps accruing**: the usefulness scan has not yet
    banked enough L5-settled impressions for the L5-vs-L4 reference-rate
    comparison (scan attribution credits the most-recent injecting channel,
    which leans the split toward L3/L4). That readout — the same gate L4
    passed — now serves as the **revert signal**, surfaced by the dream dial
    report; the flip is reversible with one config.
- **Ladder surfaces reflect the new status**: `level` shows L5 as built (no
  more "under evaluation" tag), and the dial report labels the gate
  `on (default)` and phrases its AGAINST branch as a revert suggestion
  (`config parallel_recall off`) instead of "keep dogfooding".

## [0.4.3] - 2026-07-03

### Added
- **`fornixdb value` leads with a net token verdict.** The report's first line
  is now *"Estimated tokens SAVED/EXTRA: ~N/session"*, followed by the
  supporting data: a **measured** cost side (fixed integration surfaces plus
  the actual size of every proactively injected memory block, summed from the
  host's own session transcripts — `usefulness-scan` now records per-push
  block sizes, totals and per-channel) against an **explicitly assumed**
  savings side (a printed low/mid/high band per downstream-referenced push;
  there is no session-without-memory to compare against, so the verdict is a
  range, never one confident number). The report also states what it does not
  count (explicit pull results; session-end capture costs zero prompt tokens;
  time-axis answers have no re-derivation path), and reminds the owner that
  `config floor_log on` collects per-push / per-beat detail
  (`floor-stats` / `field-stats`) beyond what transcripts alone show.
- **L5 parallel multi-domain activation — the field (first build, default OFF).**
  With `config parallel_recall on`, each L4 beat gathers through `fornixdb.field`
  instead of a single recall: seven domain-scoped recalls (semantic knowledge /
  recent episodes / deep past / feedback guidance / reference / active-project
  context / 1-hop link-spread neighborhood) fire on the same evolving thought
  sharing ONE query embedding, then settle by corroboration clustering — rows
  several domains return, or that link/topic-connect across domains, form the
  pattern, emitted under a descriptive `settled:` direction line. Honesty
  properties: every row clears the same per-memory effective floor as an L4
  pulse; the neighborhood is corroboration-only (query-free rows can never
  surface alone); no corroboration degrades to plain L4 behavior; nothing
  clearing the floors stays silent. L4 owns WHEN (debounce, episode budget,
  dedup — unchanged); L5 owns HOW WIDE. The dial ships off while L5 walks the
  same scan-verified usefulness gate L4 passed before its default flipped.
- **`fornixdb field "<thought>"`** — debug view of one field beat: every
  domain's returns, corroboration scores, clusters, and the block it would
  inject (read-only).
- **Per-beat field telemetry + `fornixdb field-stats`.** With `floor_log on`,
  each field beat appends one record to `field_log.jsonl` beside the store:
  settle/degrade/abstain, which domains lit the winning cluster, link-vs-topic
  glue, the dissent *shadow* (what the minority-report line would have shown
  while `parallel_dissent` is off — so that decision can be made from data),
  emitted ids, and wall time. `field-stats` renders settle rate, domain
  contribution, glue split, shadow counts, and cost.
- **L5 instrumentation is channel-aware end to end**: field floor decisions log
  `channel="L5"` (with the L5-specific `cleared_not_settled` outcome so
  "surfaced" keeps meaning *actually injected*), and the usefulness scan
  tallies SETTLED field blocks as channel L5 — a degraded field block is L4
  behavior and is credited to L4.
- **Ladder and config surfaces know the new rung**: `level` shows L5 (dogfood,
  dial `parallel_recall`, reads off when unset), the `configure` wizard derives
  its rung menu from the ladder (every built rung offered; planned stay off the
  menu) and asks the one L5 behavior choice (`parallel_dissent`) only at L5,
  and the read-only `config` view gained the `parallel_dissent` row.
- **Dream housekeeping — push-noise gets both of its halves.** The mechanical
  half: opening a dream pass now refreshes the push use-credit automatically
  (`usefulness-scan --apply` folded into the dream) so the floor's credit side
  never goes stale while its penalty side accrues at push time. The pairing is
  EXPLICIT: it runs only on a store whose `transcripts_path` config names the
  host's transcript dir (`fornixdb config transcripts_path ~/.claude/projects`
  on the one store the host's hooks inject from; env `FORNIXDB_TRANSCRIPTS`
  overrides, `off` skips, `dream_use_credit off` hard-disables) — transcript
  `#id`s belong to that store and ids collide across stores, so an implicit
  default would write phantom counts onto every other store on the machine
  (caught live on the second store's rows during first cross-store testing).
  The judgment half: the dream worklist gained a **chronic push-noise**
  section — live rows pushed ≥6 times with zero downstream use (endorsements
  and scan-verified references both count; lifetime pulls are reported but
  never exempt). The per-memory floor already quiets these mechanically; the
  dream asks whether they should keep living: forget/supersede if obsolete,
  `reproject` if mis-scoped, or accept with `tag <id> noise-ok` (the
  `reality-ok` analogue). Propose-not-dispose as ever — the reviewing AI/owner
  decides.
- **Dream worklist: mis-scoped memories.** `reproject`'s confident
  content-based proposals (unscoped/suspect rows whose content points at a
  project) now surface as a dream section, best margin first — the other root
  of cross-project push noise, caught in the same pass as its symptoms. Apply
  via `reproject --apply` (undo-able) or relabel the accepted rows.
- **`distinct` links — accept a reviewed pair (the pair-level
  `reality-ok`/`noise-ok`).** A contradiction/merge/resolution pair the
  reviewer judges legitimately distinct kept re-appearing in every dream pass
  and wake nudge. `link <a> <b> --relation distinct` (CLI) or the `link` MCP
  tool with `relation="distinct"` marks the pair reviewed — never re-proposed,
  either direction, both rows stay live and recallable. Schema v9 rebuilds
  `memory_link` in place on older stores (its CHECK bakes the relation list);
  rows are preserved.
- **Dream dial report — sleep as self-review of the dials.** Every dream reads
  the accrued telemetry back as evidence-attached config PROPOSALS (never
  applied): `parallel_dissent` when the field log shows a minority report
  existed on many settled beats but was never shown; the `parallel_recall`
  gate readout (scan-verified L5 settled-push reference rate vs L4, FOR /
  AGAINST / still-accruing) once both channels clear an evidence minimum; and
  a push-floor suggestion when scan-labeled useful/noise cosines separate
  cleanly. Each rule has an evidence floor so a thin log cannot produce a
  confident-sounding lie; the scan-derived rules run only at pass open, from
  the same scan the use-credit refresh already paid for.

### Changed
- **L4 rhythmic recall is marked BUILT** (was "under evaluation"): its
  usefulness gate resolved — scan-verified downstream reference rate for L4
  pushes beats the per-turn L3 channel (20% vs 13%) on lived-in usage.

## [0.4.2] - 2026-07-02

### Fixed
- **Push floor runs on push-outcome evidence only.** `effective_floor`'s
  usefulness dial counted `recall_count` toward `uses`, so on a lived-in store
  the listing-era inflation saturated the discount for every row and the
  ignored-noise penalty never fired (measured: 190/324 rows at max discount,
  zero penalties across the 75 rows pushed ≥3× and never used). Floor `uses`
  is now `helpful_count` + `referenced_count` — endorsements and scan-verified
  downstream use. Pulls are the other channel: a pulled memory needs no
  pushing to be found, and explicit recall ignores the floor entirely.
- The `set-gist` CLI message claimed the vector was dropped and needed a
  manual `embed`; since 0.4.1 the gist is re-embedded in place (the message
  now says so).

## [0.4.1] - 2026-07-02

### Fixed
- **Rich-get-richer crowding: listing is no longer engagement.** Every `brief`
  and `timeline` sweep counted each *listed* row as a recall, which both pumped
  `recall_count` into the hundreds and refreshed `last_recalled` — the decay
  anchor — so chronically-listed rows never decayed and new memories lost at
  relevance parity (measured on the live store: winners at eff 0.7–0.85 with
  recall counts no honest use could produce, e.g. 269, vs new rows at 0.5).
  Listings now record impressions (`surfaced_count`), the same currency as the
  proactive push path; genuine pulls (`recall`) still count. The ranking
  usefulness bonus switches its second term from `recall_count` to
  `referenced_count` (scan-verified downstream use) — pull ranking and the push
  floor now run on one honest use signal (`helpful_count` + `referenced_count`).
  Eval fence: hit@5 81%→86% (two crowded-out rows reclaimed), hit@1 61%→58%
  (the one lost @1 was itself a contamination-funded win), MRR flat, all
  abstains held.

### Added
- **Reality check: review verbs + fewer false flags.** The first full review
  of a live store's flags shaped the workflow: rows tagged `reality-ok` are
  reviewed-and-accepted (a historical mention, a documented default, a
  described absence) and stay accepted on every future dream; the CLI/MCP
  sections say so. Extraction now clears a path with a SPACE in a segment
  (`Test Cases/…` truncated at the space and read as missing) by testing
  space-extended candidates, and skips matches truncated by a placeholder
  (`AppStore/v<X.Y.Z>`). On the live store: 11 flags → 4 false positives
  cleared by extraction, 6 accepted, 1 genuine rot superseded → 0.
- **Reality check in the dream pass — memory grows its first sense organ.**
  A memory that points at the filesystem can silently rot: the file moves or is
  deleted and the pointer stays live and recallable (motivating case: a design
  doc lost in a disk reorg whose pointer memories sat stale for two weeks).
  `consolidate propose` / `dream` now verify file-path claims in live
  non-episodic memories against the world and list pointers to missing files
  (CLI + MCP sections, dream narrative line). Propose-not-dispose as always: a
  missing path may be an unmounted volume or a moved file — the reviewing
  AI/owner judges. Episodic rows are exempt (history, not claims — same
  principle as the staleness flag); only paths under this machine's home are
  judged, so pointers to other machines never false-positive; elided/template/
  ephemeral-container patterns are skipped (tuned on the live store's first
  run, which surfaced 12 genuinely rotted pointers).

### Fixed
- **Every recall candidate now carries its TRUE cosine.** The hybrid blend only
  had similarity scores for rows on the nearest-neighbor shortlist (25–3×limit
  rows); a keyword-anchored candidate outside it read as cosine 0.0 — it lost
  its whole vector relevance term, results shifted with `limit` (the shortlist
  scales with it), and the abstention gate mistook "not shortlisted" for
  "nothing similar", false-abstaining on correct rank-1 hits whose real cosine
  cleared the gate. `cosines_for()` now tops up exact best-chunk cosines for
  the rest of the candidate set (same noise floor); on the live golden set this
  eliminated every remaining false-abstain with ranking aggregates unchanged.
- **Vector coverage can no longer silently rot.** `set_gist` dropped the row's
  stale embedding and waited for a manual `embed` run to re-embed it — so a bulk
  consolidation pass left most of the store semantically invisible until someone
  remembered (live store 2026-07-01: 250 of 317 live rows had NO vector after a
  distill pass; the recall eval fell from hit@1 79%/MRR 0.882 to 54%/0.616 and
  the abstention gate false-abstained on 9 of 28 golden positives). Two-sided
  fix: `set_gist` now re-embeds in place when a model is available (embed-on-write
  parity with `store()`; still drop-only without one), and the first-use auto-
  backfill now heals any coverage GAP instead of bailing the moment one embedding
  exists — one indexed lookup when coverage is full, incremental embedding of
  just the gap rows when it is not. Post-repair eval on the same store:
  hit@1 64% / hit@k 89% / MRR 0.741, false-abstains 9 → 1 (the residual gap vs
  the 188-memory baseline is store growth, tracked in `eval --record` history).
- **The recall-quality eval no longer perturbs what it measures.** Each fence
  run counted its sweep as genuine recalls, inflating `recall_count` (a use
  signal feeding the `_usefulness` ranking bonus and the push floor) on every
  row it returned. Eval recall now passes `count_recall=False`.

## [0.4.0] — 2026-07-01

### Added
- **Close the loop: a pushed memory that gets USED now counts as used.** The
  per-memory usefulness floor scored a proactive push as ignored noise whenever
  `surfaced_count` outran `recall_count` — but a pushed memory sits in context and
  is used in reasoning WITHOUT ever being pulled, so a proven-useful push looked
  identical to genuine noise. Schema **v8** adds `referenced_count`/`last_referenced`;
  `effective_floor` folds a per-memory reference use-credit into `uses`, so a push
  that was actually referenced downstream sheds the ignored-noise penalty while a
  never-referenced one stays quiet (the credit only ever LOWERS a floor — noise,
  referenced=0, is untouched). `usefulness-scan --apply` materializes the honest
  transcript reference signal into the store (idempotent absolute set). The credit
  reads per-memory reference totals, so it is immune to the L3/L4 channel-attribution
  bias. Idempotent auto-migration; the recall/PULL path never touches the floor, so
  the recall-quality eval fence is unaffected.
- **`fornixdb usefulness-scan` — an HONEST push-usefulness signal from session
  transcripts.** The usefulness loop credits a memory as "used" only on an
  explicit pull or endorsement, but a proactively PUSHED memory is already in
  context — the model references it in its reasoning without ever pulling it — so
  a useful push and an ignored one look identical to the counters, and any outcome
  join keyed on recall_count measures "is this a frequently-pulled memory", not
  "was THIS push used". (Live: floor-stats called 265/271 surfaced rows "useful"
  on lifetime pulls; the real number is far lower.) The scan recovers the true
  signal from the host's own transcripts — FornixDB's injected block and the
  assistant's later `#id` citations are both visible there — attributing each
  citation to the injection that preceded it. Live result: only **18%** of pushes
  were referenced downstream. `floor-stats --transcripts PATH` now joins outcomes
  to this real reference signal instead of the lifetime-recall proxy. Read-only
  analysis; no schema or ranking change. The scan also breaks the reference rate
  down **by channel** (L3 per-turn vs L4 rhythmic in-thought), reading the L4
  block from the PostToolUse `stdout` field as well as the L3 `content` field —
  the data point for the operating-level decision (live: L3 13%, L4 20%).
- **`fornixdb reproject` — re-derive project labels from CONTENT.** For a store
  whose auto-captured history was mislabeled (the pre-0.3.1 launch-dir bug, or any
  single-home setup where the working directory carries no project signal), cwd is
  the wrong thing to scope by — the portable signal is what a memory is ABOUT. The
  tool classifies suspect memories against per-project profiles built from the
  reliably-labeled (non-episodic) anchors: VECTOR mode (mean-centered centroids,
  so a broad catch-all project stops attracting everything) when the store has
  embeddings, KEYWORD mode (inverse-class-frequency weighted overlap) otherwise.
  Safe by construction: dry-run by default; only UNSCOPED (NULL-project) memories
  are reconsidered unless a known-bad label is named with `--suspect LABEL`, so a
  correctly-labeled session is never overridden because its transcript mentions
  another project; alias families are never churned; `--apply` records an undo set
  and `--undo` restores it. Pure classifiers (`classify_vec`/`classify_words`) are
  testable with no store.

### Fixed
- **Proactive recall now suppresses navigational session-openers, not just empty
  greetings.** The low-information filter that keeps bland auto-captured episodics
  out of proactive surfacing only caught near-empty greetings ("Chat …: Hello").
  Content-bearing-but-navigational openers ("come up to speed on X", "let's resume
  where we left off", "what's next") cleared the bar and leaked as noise — and,
  being near-identical, recalled against each other. The filter now strips the
  auto-capture scaffold ("Session <date> (<n> turns, branch <b>): …") and a
  navigation/greeting stoplist before counting distinct content words, so a pure
  pickup turn reads as low-information while an opener that ALSO states real work
  ("…finished the video pipeline between Mac and PC…") keeps its words and still
  surfaces. Curated (non-episodic) memories remain exempt. On the live store this
  drops 28 of 133 episodics from proactive push (was 0); all stay explicitly
  recallable.
- **L4 no longer pulses on FornixDB's own memory operations (self-recall guard).**
  The Claude Code rhythmic-recall adapter built its query from each tool call,
  including FornixDB's own MCP tools — so a `remember` self-matched the text it
  had just stored and a `show_memory {ref: N}` self-matched `#N`, surfacing the
  memory right back at cosine ~0.9. These degenerate hits were never useful and
  skewed the floor log's noise picture. `build_thought` now returns no thought
  for any FornixDB memory operation (matched by the `mcp__fornixdb__*` prefix, or
  by tool basename so a renamed MCP server is still caught), so the pulse is
  skipped. On a 3-day live floor log this removes 19 spurious surfacings (cos
  0.68–0.92) and stops 37 pulses from firing at all.

### Added
- **Floor logging — opt-in pulse-cosine instrumentation.** With `config floor_log on`
  (also offered in the `configure` wizard; default off), every candidate evaluated at
  the proactive/cadence relevance floor appends one JSONL record — channel (L3/L4),
  cosine, effective vs base floor, margin, and decision — to `floor_log.jsonl` beside
  the store. It captures below-floor near-misses too, not just what surfaced. No effect
  on recall behavior and a true no-op when off. Driven by store config, never an
  environment variable.
- **`fornixdb floor-stats`** — turns the floor log into cosine distributions, floor-dial
  activity (how often the effective floor is raised/lowered from the base), and an
  evidence-based floor recommendation. It joins each surfaced memory to its use outcome
  (ever used vs pushed-but-never-used) and suggests a data-driven floor — or honestly
  reports insufficient evidence / no lossless cutoff when the data doesn't support one.

## [0.3.1] — 2026-06-25

### Fixed
- **Auto-captured sessions are scoped to the project actually worked in.** The
  two transcript ingesters (batch back-fill and the live session-end hook) used
  to derive a session's `project` from the `~/.claude/projects/<dir>` name,
  which encodes the session's *launch* directory. In a setup where every session
  launches from one home directory, that mislabeled all work with that
  directory's name. The project is now read from the session's own recorded
  working directory, falling back to the directory-name parse only when no cwd
  is recorded.

### Added
- **`remember` / `remember_many` take an optional `project`.** A manually stored
  memory can now declare the project it belongs to (the batch form scopes the
  whole batch, with an optional per-item override). When omitted it inherits a
  pinned `config active_project`; otherwise it is left unscoped, as before.

## [0.3.0] — 2026-06-25

Recall-quality and noise-reduction work, plus a configurable operating surface —
fixes from dogfooding FornixDB as the live memory during real (unrelated) work
sessions. All new behavior defaults on and is reversible.

### Added
- **`doctor` config-integrity check.** `doctor` now flags any config key SET in a
  store that **no code reads** — a typo (`proactive_reall`), a stale/removed
  setting, or a key set expecting an effect it can't have (the "declarative-only"
  class, e.g. a dial that was never wired). The reader set is scanned from source
  so it stays current; dynamic per-session keys and indirectly-read ones are
  recognized, not flagged. A dev-time test additionally guards that every
  operating-level dial and behavioral toggle actually has a runtime reader, so a
  declared-but-unwired dial fails CI rather than silently doing nothing.
- **Cross-pulse dedup (L3 + L4 share one anti-repeat set).** A memory pushed
  once this session by *either* rung — the per-turn L3 hook or an L4 tool-call
  tick — is no longer pushed again that session. Previously L3 deduped per
  session and L4 only per turn, and the two didn't share, so the same memory
  could be re-injected. They now read/write one shared per-session set, so a
  pulse never repeats what you've already been shown (it's still in context from
  the first push, and explicit `recall_memory` ignores the set). Reversible via
  `config cross_pulse_dedup off`.
- **Project-scoped pulse recall.** The other half of the cross-project noise
  fix: when a pulse knows its active context, a memory that doesn't *belong* to
  it clears a higher push floor — so off-context memories stop leaking into the
  ambient stream on weak matches, while a strongly-relevant one (high cosine)
  still surfaces. "Belongs" unifies both axes — a memory is on-context if its
  **project OR any of its topics** matches the active label or an alias — so the
  two signals reinforce instead of competing. Memories with no scoping tags
  (general/curated facts) and ones tagged only with structural topics
  (`reference`, `feedback`, …) are never penalized. PUSH-only — explicit
  `recall_memory` still searches everything. Reversible via
  `config project_scoped_pulse off`.
  - **The active context is learned three ways**, by precedence: a pinned
    `config active_project` > **what you declare in a prompt** ("continue the
    fornixdb project" / "switch to videos" — detected from a cue phrase + a known
    project name, then sticky for the rest of the session) > the host's working
    directory. Declaration is what makes scoping work when every session runs
    from one directory.
  - **Aliases** (`config project_aliases "fornixdb=engramdb,aimemory; studio=archive"`)
    bridge a project's messy historical names so one declaration catches them all.
- **Usefulness-feedback loop (closes the PUSH side).** A proactively pushed
  memory now accrues a `surfaced_count` (an *impression*) kept strictly separate
  from `recall_count` (a genuine *pull*) — proactive candidate-gathers no longer
  inflate the recall count (`recall(count_recall=False)`). Ranking now also gives
  a small saturating bonus for passive recalls (well below an explicit "this
  helped"), and the proactive/rhythmic relevance floor is now **per-memory**: a
  proven-useful memory clears a slightly lower bar, while one pushed many times
  but never used clears a higher one — the implicit signal that quiets
  cross-project noise in the ambient stream. Bounded and additive; never hides a
  memory (explicit recall ignores the push floor). Reversible via
  `config usefulness_floor_adapt off`. Schema → v7 (`surfaced_count`,
  `last_surfaced`; auto-migrates).
- **`recent_writes` (MCP).** Lists the memories saved this session (this
  connection), in write order, marking any since superseded — a checkpoint view
  for end-of-session dedup/supersede review. Optional tool (trimmable via
  `fornixdb tools`).
- **L4 rhythmic in-thought recall (first build).** `fornixdb.cadence` — a
  portable "metronome" controller that fires many recall pulses within one
  reasoning episode (event-driven debounce, per-episode dedup, a relevance floor
  a notch above the L3 push). Host-neutral; wired into a local model's inner
  tool-loop of a local model you own as the reference caller. Shared the L3 relevance gate +
  formatter by extracting them into a vendor-neutral `fornixdb.proactive`
  module. Switches: `ingest_mode=explicit` / `config rhythmic_recall off`. Also
  wired as a Claude Code `PostToolUse` hook
  (`fornixdb.adapters.claude_code_cadence`) so the metronome rides the tool-call
  seam on any OS Claude Code runs on.
- **Operating-levels ladder as a configurable surface (`fornixdb level`).** The
  ROADMAP's L0–L6 ladder is now something you set: `level` shows the rungs and
  the current one, `level L3` selects a rung, `level L4 off` toggles one. The
  ladder is cumulative (a rung is on only if every rung below it is) and each
  rung is a view over the dial that drives it. L1 (associative recall) is
  toggleable, so a constrained device can sit at a pure keyed-store L0.
- **Interactive configuration wizard (`fornixdb configure`).** Walks every
  setting — operating level, capture style, session capture, vectors, ingest
  mode, disk budget/policy, and MCP tools — showing each current value and its
  default; collects your choices, shows a diff, and writes only after you
  confirm (Ctrl-C aborts clean). A `./fornix-config` launcher runs it with one
  command (no venv activation or `$FORNIXDB_DB` needed; defaults to the repo's
  store).
- **Read-only `config` overview.** Bare `fornixdb config` now prints every
  option with its `[default: …]` plus the full ladder — a no-change way to see
  the whole configuration at a glance.
- **`fornixdb tools --full`.** Prints each MCP tool's complete explanation (not
  truncated); the wizard's MCP-tools step (keep / minimal / custom) shows the
  same explanations inline while you choose which tools to advertise.

### Changed
- **L1 associative recall is a real runtime toggle.** With
  `associative_recall=off` (rung L0) `recall()` collapses to exact keyed-name
  lookup only — no FTS/vector ranking — matching the ROADMAP's "L0 = exact
  lookups, no ranking." `show_memory` by id/name still works.
- **Default filenames are FornixDB-branded.** The default store is now
  `~/.fornixdb/fornix.db` (was `memory.db`), the shared tier `fornix-shared.db`,
  and the Markdown export `FornixDB.md` — so a FornixDB store is never mistaken
  for a host AI's own memory file. Existing stores (referenced by explicit path
  or `$FORNIXDB_DB`) are unaffected.
- **L4 relevance floor lowered 0.60 → 0.50** after measuring genuine
  signal/noise separation on a live store (noise ≈ 0 cosine vs signal 0.42–0.92);
  still a notch above the L3 once-per-turn floor.
- **`kind` accepts native-taxonomy aliases.** `remember(kind="project")` /
  `kind="user"` no longer bounce — both map to `semantic` (standing knowledge).
  A model reaching for a host's native memory kinds just works; an unknown kind
  still errors, now with the offending value and the known aliases in the
  message. Documented in the `remember` tool description.
- **README** now shows *how* to trigger supersede-by-same-title (re-`remember`
  under the same title), the quiet feature that keeps an evolving finding as one
  current memory.

## [0.2.0] — 2026-06-17

The first tagged release after the initial publish. Adds semantic recall by
default, ambient (proactive) recall, a usefulness-feedback loop, a Markdown
bridge, and a batch of capture conveniences — plus Windows-correctness and
tooling fixes from real-world dogfooding.

### Added
- **Semantic recall on by default.** `model2vec` ships as a default (unpinned)
  dependency; new stores embed on write, and a pre-vectors store backfills itself
  on first use. Disable with `FORNIXDB_VECTORS=off` / `config vectors off`, or it
  falls back automatically on hardware that can't load a model.
- **Proactive recall injection (L3).** A UserPromptSubmit hook
  (`fornixdb.adapters.claude_code_recall`) surfaces a provenance-tagged
  "possibly-relevant past" block each turn, additive to the host's own memory.
- **Per-memory usefulness feedback.** `mark_helpful` endorsements plus recall
  hit-count / last-recalled, rolled up at session start and fed into ranking.
- **Bidirectional Markdown bridge.** Import arbitrary heading-chunked documents
  and export memories to Markdown — `import-markdown` / `export-markdown` (CLI)
  and `import_markdown` / `export_markdown` (MCP).
- **Capture conveniences.** `remember_many` (batch), `jot` / `review_candidates`
  (cheap staged capture), and auto-linking of `[[wikilinks]]` with a near-dup
  nudge at store time.
- **Additive native-memory following** via `ingest_mode` (never a takeover).
- **Configurable MCP tool surface** — all tools on by default, optional ones
  trimmable.
- **Warm-embedder seam** for dedicated hardware — inject a long-lived embedder
  via `FORNIXDB_EMBEDDER="pkg.module:factory"` or `set_default_embedder()`
  instead of the default cold per-turn load (see INTEGRATION.md).
- **`config` + `doctor`.** `config` shows every setting at once with its
  suggested default; `doctor` health-checks the install (schema currency, wired
  hooks, config smells) and can apply suggested defaults.

### Changed
- **Install-default machine cap raised 500 MB → 2 GB** (a ceiling; the
  `min(cap, 20% of free disk)` rule is unchanged).
- **Proactive recall gates stricter than explicit recall** (`PROACTIVE_RECALL_COS`
  = 0.45, vs the 0.30 include floor for `recall_memory`) and, when vectors are
  on, no longer admits keyword-only anchors — cutting wrong-topic noise from the
  ambient block. Override per store with `config proactive_recall_floor`.

### Fixed
- **Windows data loss in `export-markdown`:** a colon (or other Windows-illegal
  character) in a memory name routed content into an NTFS Alternate Data Stream,
  leaving a 0-byte file. The filename sanitizer now strips the full illegal set.
- **Windows mojibake:** the MCP server and both Claude Code hook adapters now
  force UTF-8 on stdio, so non-ASCII (`—`, `→`, accents…) is no longer corrupted
  at rest or in the recall block on cp1252 hosts.
- **`eval` / `answer-eval` empty-store guard:** running against a 0-memory store
  now fails loudly (exit 2) instead of reporting a false 0% that looked like a
  total regression.
- **Quieter recall:** suppressed the Hugging Face "Fetching N files" progress
  bar that printed to stderr on every recall.

## [0.1.0] — 2026-06-15

Initial public release under the MIT license: the SQLite spine (bi-temporal,
FTS5, topics, typed links, sessions), ranked subject recall and natural-time
timeline recall, supersede-with-history, salience/decay, reversible tiers and
disk budgets, the consolidation ("dream") pass, the shared machine tier, the MCP
server, and Claude Code passive session capture.

[0.2.0]: https://github.com/itdtllc/fornixdb/releases/tag/v0.2.0
[0.1.0]: https://github.com/itdtllc/fornixdb/releases/tag/v0.1.0
