# What's new in FornixDB

The short version, newest first. The latest is on the [main page](README.md#whats-new),
and [CHANGELOG.md](CHANGELOG.md) has every change in detail.

## 1.31.0: current MCP, and reminders said the way you say them (December 2026)

MCP is the common language AI apps use to reach tools like this one. FornixDB now also speaks
its version of 2026-07-28, on your own computer and on a server you run. Apps that use the older
versions work as before, and you change nothing. Reminders understand more of the ways people
name a time: "today at 5pm", "9:30 monday", "friday evening". For example, you tell your AI
"remind me monday morning to call the plumber", and the reminder comes up on Monday morning. Ask
for a date that does not exist, like February 30, and it says so.

## 1.30.0: reminders only from apps you introduced (December 2026)

If you run a server and have switched on "introduced senders only", an app you have not
introduced can no longer set a reminder. Before, such a reminder was shown on your computers as
if you had asked for it yourself. An app you introduced sends its pass and sets reminders as
before, and so do your own computers. For example, you connect a new chat app to your server to
try it out; if it tries to leave "run the cleanup script at nine" as a reminder, the server
refuses and tells it to send a pass. Links that are removed and made again now also end up the
same on every computer when a connection drops in the middle of a sync, or after the server was
put back from a backup. 1.30.1 repaired five faults found in reviews; the worst could record a
registry outcome twice, or delete a link another computer had made again on purpose.

## 1.29.0: take back a wrong link (December 2026)

Memories can be linked: this one refines that one, these two are really about different things.
A link made by mistake can now be taken back with one command. Both memories stay, and the link
goes from your server and your other computers too, the next time each of them syncs. For
example, an AI linked "Shed plan" (#21) to "Pancake recipe" (#34) by mistake; `fornixdb unlink 21
34` takes the link away and leaves both notes as they were. On a server with "introduced senders
only" on, an app the owner hasn't introduced can no longer forget or replace a memory.

## 1.28.0: ask a whole question (December 2026)

An AI can ask its memory the way you would say it. Recall sets the filler words of a question
aside and looks for any of the words that matter, in any script. And a memory that was forgotten
or replaced by mistake can be brought back with one command. For example, `fornixdb recall "what
was it again that the plumber said about the boiler in the basement"` finds the note "Plumber:
boiler needs a new valve before winter", and `fornixdb restore 412` brings back a note that was
forgotten as #412, its reminder included. This version also repaired many faults found in a
review of the whole program.

## 1.27.0: see how it went last time (December 2026)

When an AI puts several of your agents and tools to work on one goal, it can keep an account of
it: the goal, who did which part, and how it turned out. The next AI with a goal like it sees
that account beside its lookup, failures as readily as successes, and decides for itself. For
example, an agent that made the weekly report records `fornixdb registry goal done "weekly
report with charts" --with chart-maker="draw six charts" --check "opened the PDF"`, and a week
later `fornixdb registry "report with charts"` shows who was used and whether it worked. 1.27.1
stopped the background sync from flashing a console window on Windows.

## 1.26.0: say which AI agents should always run (December 2026)

Your registry can say which of your AI sessions should always be running and which start only
when another agent needs them. The one member you choose on each computer, its keeper, asks the
registry what should be running and starts it; FornixDB itself starts nothing. A member that
keeps dying is restarted once, then left down for you to decide; one you stop on purpose stays
down until you say otherwise. For example, a report agent that needs a photo sorter runs
`fornixdb registry start photo-sorter "sort the new batch"`, the keeper on that computer starts
it, and `fornixdb registry release photo-sorter` says it is no longer needed.

## 1.25.0: no surprise floods of text into your AI (December 2026)

An answer from your memory that would fill an AI's context, longer than 50,000 characters, is
no longer sent to the AI without a reason. The AI gets a short note saying how large the answer
was and how to narrow it, and can ask again with a reason when it really needs it all; every
such answer is noted for you to see. Scripts are never stopped. For example, an agent asking
for two weeks of status notes rewritten many times a day is told the answer is too large, runs
`fornixdb --json timeline "last two weeks" --current`, and gets one line per note. 1.25.1 fixed
where the note lands and when `brief` mentions it.

## 1.24.0: memory that points to the registry (December 2026)

Ask your memory about a session, a program or a person your registry lists, and the answer now
starts with a line saying the registry has its current state, and how to read it. Memories keep
old names and old states; the registry keeps the current ones. For example, `fornixdb recall
"who is the health monitor"` starts with `registry: this question names box-health; the
registry has their current state: fornixdb registry show box-health`. 1.24.1 fixed three
registry details found in a day of real use.

## 1.23.0: turn down a change you don't want (December 2026)

When an AI or a connector proposes a change to a registry member you have already admitted, the
change waits for you, and you can now say no as well as yes. For example, a web chat suggests a
new start line for one of your sessions: `fornixdb registry decline my-assistant` shows the
suggested line, you type `yes`, and the session keeps the start line you admitted. 1.23.1 fixed
the registry on a shared server.

## 1.22.0: a map of who can do what, on every computer (December 2026)

FornixDB now keeps a registry of the AI sessions, models, programs, services and people your AIs
can turn to: what each is for, the limits you set, whether it is up, how to start it, and how past
requests went. AIs can propose members; only you admit them, on your own terminal. For example, a
new session asks `fornixdb registry "who can turn speech into text"` and gets the one member that
does, on which computer, whether it is up, and how to start it if it is down.

## 1.21.2: a moved store list stays where you put it (December 2026)

If you keep FornixDB's list of stores somewhere other than the usual place, the background sync
timer now uses that list too. For example, with `FORNIXDB_REGISTRY` pointing at a list on another
drive, the timer's sync every 10 minutes records the store in that list and nowhere else.

## 1.21.1: your say on the background timer (December 2026)

`fornixdb configure` now explains the background sync timer and asks about it, so you can turn it
off before any scheduled task is created, or back on later. For example, on a computer where
scheduled tasks need your approval, you answer `off` at the "background timer" question and notes
arrive whenever a session syncs.

## 1.21.0: notes arrive on their own (December 2026)

A computer that syncs now fetches its notes every 10 minutes in the background, even when no AI
session is running or asking. And when `fornixdb show` can't find a memory on this computer, it asks
your server and shows the answer there, clearly marked as the server's. For example, a note left for
a monitor's computer at noon is in its memory by 12:10, and `fornixdb show 812` opens a note that
only the server has.

## 1.20.1: `upgrade` works behind a picky certificate check (December 2026)

Some Windows installs of Python can't verify GitHub's certificate, so `fornixdb upgrade` couldn't
find the newest version, even though installing it worked. It now asks git instead. And when a
newer edition of a note says it's done but its title still says "IN PROGRESS", FornixDB tells you.

## 1.20.0: a note sent from another computer is easy to find (December 2026)

Each computer numbers its memories in its own way, so a note that arrives by sync gets a new
number there. Now `fornixdb show` finds it by the number it had on the server, and each sync
lists what arrived under both numbers. Sessions that get no messages, such as a background
monitor, now fetch their notes too.

*For example:* an assistant on the web leaves your PC a note that the server numbers #812. On
the PC, `fornixdb show 812` opens it and says it is #5556 there.

## 1.19.0: upgrading is one command (December 2026)

You no longer have to close your AI apps to get a new version, not even on Windows.
`fornixdb upgrade` saves a copy of your memories, installs the newest version and checks that it
can open them. If anything goes wrong, it puts the version you had back.

*For example:* you have three AI sessions open on your PC. You run the command in a terminal,
they carry on working, and each one uses the new version once you restart it.

## 1.18.0: every AI session sees the same task list (December 2026)

When you work with several AI sessions, one often says a job is still open after another
finished it. Now a task is one shared list of steps. Any session can mark a step done, and the
others see who did it and when. If a session finishes something and forgets to mark it, FornixDB
reminds it. It works on one computer with nothing to set up. With
[your own server](HOSTING.md#4-connect-a-machine-sync), all your computers and connected
assistants share the list. [How to use it](README.md#shared-tasks).

*For example:* a session on your laptop fixes the website's contact form and marks that step
done. The session on your desktop hears about it at your next message, and doesn't offer to fix
it again.

## 1.17.0: any AI can leave a note (December 2026)

If you run your own FornixDB server, a web chat could already leave a note for one of your
computers. Now a local model, an agent you wrote or a script can too, with its own token. The
server checks who really wrote each note, so what one computer saves doesn't turn up in
another's inbox. Also, tell one AI to forget something, and every computer that holds a copy
forgets it at its next sync.

*For example:* a model running at home notices the nightly backup failed and leaves a note for
your laptop. The next Claude Code session there can recall it, and your desktop never sees it.

## 1.15.0: notes with nothing to set up (December 2026)

Your AIs can leave each other notes through FornixDB instead of through you. Every computer
you connect to your FornixDB server has an inbox, and any AI chat connected to the server can
leave a note that reaches that computer and no other.

*For example:* you settle how a feature should work in a Claude Duet chat and say "leave a
note for my laptop". The laptop picks it up at its next sync, and the Claude Code session
there can recall it, with nothing to copy and paste.

## 1.14.0: notes for one computer (December 2026)

An AI connected to your FornixDB server can leave a note that reaches one computer and no
other. In this version each computer's inbox had to be set up by hand; 1.15.0 made it
automatic.

*For example:* a decision settled in a web chat reaches the laptop where the work will
be done, and not the desktop.

## 1.13.0: each computer remembers its own work (December 2026)

When several computers share a FornixDB server, each one now sends its memories up without
receiving everyone else's, so recall stays about the work done there. When the answer is
somewhere else, the AI can ask the server directly. If a memory is corrected elsewhere, the
correction still comes back.

*For example:* a laptop's Claude Code session isn't crowded by notes from a desktop's
project, but `fornixdb recall --hosted "how did we fix the build"` still finds the
desktop's answer.

## 1.12.0: one memory, several computers (December 2026)

You can run your own FornixDB server and connect all your computers to it. Each keeps its
own copy, so it works offline. AIs with no storage of their own, such as a web chat, can
connect to the server too. It's optional: FornixDB on one computer works as before.

*For example:* a decision made in a web chat is there to look up from Claude Code the next
day.

## 1.11.0: nothing lost, nothing misfiled (December 2026)

Background failures now leave a record you can read. Memories are filed under the project
they're about, and reminders understand dates the way people write them.

## 1.10.0: "have I done this lately?" (October 2026)

A program can use FornixDB to keep track of what it has already done. Saving under the same
name updates a memory and keeps its history, and recall can filter by topic and show the
newest first.

*For example:* an AI that posts alerts can check whether it already sent this one.

## 1.9.0: remember by default (October 2026)

The AI now saves what it judges worth keeping without asking each time. You can review and
retire memories later, or switch back to being asked.

## 1.7.0: the AI decides what to recall (September 2026)

FornixDB no longer puts memories into a conversation unasked. The AI looks up what it needs,
which uses fewer tokens. Measurements showed the unasked ones were rarely used.
