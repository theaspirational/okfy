# Publishing a memory plan as one commit

For a [path-routed bundle](path-routed-memory.md) and a program (the *host* below) that can store a small record.

A direct write commits in the live worktree, so a crash can leave files changed and no commit, and
several writes that belong together are several commits. A Python caller that can store a small record
may stage them as one plan instead and publish it as **one commit, or not at all** (path routing only;
the CLI has no plans, `okfy-mcp` only on a
[private host connection](../adapters/mcp/README.md#private-publication-host-stdio)):

```python
plan, answer = Plan.begin(bundle, scratch, plan_id, actor=actor)    # okfy.plan; plan is None: answer says why
plan.write(None, "notes/a", actor=actor, expect_sha256=..., text=..., operation_id=step_1)
plan.reorganize(action="move", source=..., destination=..., bases=..., actor=actor, operation_id=step_2)
answer = plan.publish([step_1, step_2], host)                       # or plan.close()
```

1. `begin` checks the live bundle and makes a private `git clone --no-local --no-hardlinks` of the
   branch head below `scratch`, a directory of this user with mode 0700 outside the bundle. The clone
   has committed bytes only: no draft, no staged edit, no pending proposal row or salvage record.
2. Each step is the ordinary direct write or reorganize there, with all its checks and an
   `operation_id` of its own. It answers `effect: "staged"`, `persisted: false` and no commit, or
   `no-op`. Later steps see earlier ones, so a page may be changed twice, each time from its last
   version. A refused step leaves the earlier ones staged.
3. `publish` takes the review lock and looks at the live bundle again: same branch and head, same
   write policy, every page of the plan and of its watched folders as committed, no pending proposal, link or
   supersession in the way of a page the plan retires. It then makes one commit on that head from the
   final bytes: `Okfy-Operation: <plan_id>` once, and the ledger rows of every step in order under that
   ID. `PlanOperation.verify` reads it back from the live repository. No ref names it yet.
4. `host.ready(announcement)` asks the host to open an attempt. **Before this call there is none.**
   The live bundle is checked again after it.
5. `host.record(intent)` stores the intent. Nothing live has changed up to here, and everything is
   checked once more afterwards.
6. One ref transaction moves the branch from old to new **and** the epoch ref from its old value.
7. Pages, `log.md` and the index go forward, `meta/memory.jsonl` last. While that is pending,
   direct writes, review decisions and every other OKFy verb that commits refuse, because the
   ledger lacks its committed prefix. Run `recover`; do not restore the ledger by hand.

`begin` takes `watch`, folders of concept IDs such as `["notes/"]`. Every answer then has `watched`, their pages as
the plan has them, `{path, sha256, content}`, for a caller that keeps those pages in front of a conversation, and
`publish` refuses when one of them is not as committed. `label` and `span` are those of a direct write and go on
the plan's one commit.

Pending proposal rows are never part of the commit. They follow it, once and byte for byte, in the
live ledger, and stay uncommitted there. Salvage records of `log.md` are committed with the plan.
A plan that ends with the very tree it began with answers `no-op`: no attempt, intent or commit. A page
that is changed and changed back while another one does change keeps its rows in the commit.

The clone is removed when the plan ends. `begin` also removes one a killed process left in `scratch`,
but only if it proves to be that: the name, owner and mode, OKFy's exact marker for this very bundle,
nothing else beside it, and a lock on the marker that no living process holds.

If someone did restore it, its prefix check passes while the index still holds the old pages, and
the next commit of that index would take the published ones back. So the same verbs, and a new
publication, also read the epoch: while its commit is on the branch and the index has one of that
commit's paths exactly as in its parent, not as in HEAD, they refuse with
`E_PUBLICATION_PENDING` before writing anything. The message names the attempt and the paths.
If the host's record of that attempt is still outstanding (phase `intent` or `pending`), `recover`
with it settles it. Limits:

* A page you staged on purpose at exactly its text from before the last publication looks the same
  to git, and is refused too. Nothing is changed. Do not run `recover` for it: commit it by itself
  (`git commit -- <page>`) or unstage it (`git restore --staged -- <page>`). `recover` leaves it
  alone once the attempt is recorded as `settled` or `diverged`, but while the record still says
  `intent` or `pending` it would move the page forward. Other staged edits, unstaged
  drafts and pages changed by a later commit do not count.
* Only the index is compared. After `git reset` (index new, files still old) plus a restored
  ledger, a verb is not refused: one that writes a page that is still old commits it from that
  text, and one that logs commits `log.md` without the published line. Run `recover` first there too.
* Plain `git commit` is not guarded, and an unreadable epoch is not evidence, so it blocks only
  publications.

A publication is refused, at `begin` and again right before the refs, while a merge is in
progress (unmerged entries or `MERGE_HEAD`): the index could not follow, and the merge commit
would put the old pages back.

<a id="unreadable-pending-ledger"></a>**Unreadable pending ledger.** A plan that is not begun, or stops
before its attempt, because uncommitted rows of `meta/memory.jsonl` cannot be read
(torn or complete) answers with its own code:
`{error:"E_PUBLICATION_LEDGER_UNREADABLE", effect:"uncertain", operation_id, message, way_out}`.
Match on `error`, never on the texts. This call asked the host nothing, moved no ref and wrote no file.
`effect` stays `uncertain` because nobody can say what the unreadable bytes were. Read `ledger_state`
next; `reconcile` below moves a torn fragment.

The code is given only when nothing else is in the way. The answer stays `E_MEMORY_UNCERTAIN` when the
unreadable bytes contain this `operation_id` or stand beside a readable row that is not a pending
proposal, when a page of the plan (at `publish`) or `log.md` differs from HEAD (except for salvage records), when
the ledger lacks its committed rows, in the file or the index, when a publication is still to be
settled, when the epoch is unreadable or mixed, and when the operation is committed but cannot be
verified. A held review lock is waited for, as before. Ordinary
writes answer `E_MEMORY_UNCERTAIN` for all of this.

**The host.** For example:

```python
class Host:
    def ready(self, announcement): ...  # open a durable attempt; return its fresh lowercase UUID, or raise
    def record(self, intent): ...       # durable before it returns; raise to stop
```

The announcement is `{version: 1, plan_id, ref, old, new, request, steps, watched: {path: sha256}}`,
`watched` as the commit has it. Raising in `ready`, or returning anything else, is `E_PUBLICATION_READY`; in the
first `record`, `E_PUBLICATION_INTENT`. No ref moves then. The review lock is held meanwhile, so
neither may call OKFy.

`record` is called before any ref moves and again with the outcome, replacing the earlier
record. The intent holds no page text:

| Field | Content |
|---|---|
| `version`, `attempt`, `operation_id`, `request` | `2`; the attempt; the plan's ID and the digest of its steps (below) |
| `ref`, `old`, `new`, `epoch: {old, new}` | the branch and both transitions |
| `memory`, `log` | `{length, sha256}` of `meta/memory.jsonl` as committed in `old`, and of the exact old live `log.md` |
| `plan` | digest over all of the above and the pages' bases and versions |
| `phase` | `intent`, then `settled`, `pending`, `diverged` or `fenced` |
| `outcome` | `unknown`, `published` or `not-published` |

**Afterwards**, with the latest intent the host stored:

* `publication.status(bundle, intent)` changes nothing, not even an index refresh. It
  answers `committed` with `settlement`, `files` and `index` per path, `refused` with
  `outcome: "not-published"`, or `uncertain`, then with the names of git's own lock files in `locks` if
  there are any.
* `publication.recover(bundle, intent, host=None)` moves a published attempt's files
  forward, or fences an attempt whose refs never moved. It never applies a step and can be
  repeated. Only an **outstanding** attempt is moved (recorded phase `intent` or `pending`). For a
  closed one (`settled`, `diverged`, `fenced`) it only answers, as `status` does: an old version
  found there is a later act of the owner, reported as `old` in a `diverged` settlement.
  A plan ID that is already committed is refused by `begin`, whatever the new steps would be.
* `publication.operation_status(bundle, operation_id, request)` is for an ordinary write whose answer
  was lost. It finds the receipt or answers `uncertain`.

**Without the original request.** `request` is the SHA256 of
`{"bases": {<page>: <its first base>}, "plan": [<request digest of each step that took effect, in order>]}`
as JSON (ASCII, sorted keys, no spaces). OKFy reads all of that from the rows in the intent's own commit
(`new`): consecutive rows with one request are one step, and the rows of a page are a chain from its
old bytes to its new ones. `verify` checks the operation trailer, that digest, the chain
and the complete set of changed paths, so a commit that leaves out a step is not the plan. The result
must reproduce the stored `plan` exactly, so an intent altered in any field but `phase` and
`outcome` is refused. The host's record is what is trusted here: this proves that commit and
record belong together, not what the original arguments were. If git cannot read the commit or
one of its objects (but see *Pruned objects* below), or the evidence is ambiguous, the answer is
`uncertain` and nothing moves. An intent never allows staging the plan again; that needs the
original steps. A record whose final `outcome` disagrees with the refs is `uncertain` as well.

**When is "not published" a fact?** Not when the receipt is missing: a git process that outlived
its writer could still move the refs. That child holds the review lock until it exits, so status
and recover answer `uncertain` meanwhile. After that, recover moves the epoch, and the old
transaction's precondition is false for good. The epoch names one attempt, is replaced each time
and is not a log. Do not delete or restore `refs/okfy/epoch` by hand.

<a id="checking-the-pending-ledger"></a>**Checking the pending ledger.** `publication.ledger_state(bundle)` is for a host that must know
whether its pending proposals are intact. Under the review lock it compares `meta/memory.jsonl` with
HEAD's version and applies the rule a direct write applies to uncommitted rows: only `propose` and
`superseded`, none with a `receipt`. It writes nothing, not even a missing lock file, and has no
repair. Every key is always there:

| Key | Content |
|---|---|
| `version`, `path` | `1`, `meta/memory.jsonl` |
| `state`, `reason` | see below; `reason` is a fixed text for a person (`null` when `valid`), do not match on it |
| `head` | the commit everything was compared with |
| `file` | `{length, sha256}` of the whole live file |
| `committed` | `{length, sha256}` of HEAD's version, byte for byte |
| `pending` | `{length, sha256, rows}` of the complete valid rows after it; length 0 when there are none. Only in `valid` and `torn` |
| `torn` | `{length, sha256, kind}` of a last row without its LF. Only in `torn` |

Lengths are bytes, and a missing file or version counts as empty, as in the intent. In `valid` and
`torn` the file is exactly `committed`, then `pending`, then `torn`.

| `state` | Meaning |
|---|---|
| `valid` | the committed rows and only complete proposal rows, or none |
| `torn` | the same, then bytes without a final LF. `kind` is `proposal` (a whole valid row, only the LF is missing), `fragment` (not whole JSON) or `other` (whole JSON, but not a proposal's row) |
| `invalid` | a complete uncommitted row is unreadable, of another event, or carries a receipt. It wins over `torn` |
| `changed` | the committed rows are altered or missing in the file or the index. Also the state between the refs and the files of a publication: run `recover` first |
| `unknown` | the lock is held, HEAD or the file moved meanwhile, only the line endings differ, or something could not be read. All measurements are `null`; ask again |

No answer by itself allows discarding bytes. A `proposal` without its LF is a filed proposal, and OKFy's next
append supplies the LF; a `fragment` may be what is left of one, and `salvage` below can move it.
An `other` is the owner's to settle. `valid` is about this ledger only: not about the queue files, the pages,
the rest of the index, or whether the rows already in HEAD are readable.

<a id="salvaging-a-torn-fragment"></a>**Salvaging a torn fragment.** `publication.salvage(bundle, expected)` moves the torn end of the
ledger into `log.md`, so that memory can be written again. `expected` is the complete `ledger_state`
answer with `state: "torn"` and `kind: "fragment"`. Under the exclusive review lock HEAD, the ledger's
index entry and every ledger byte must still be exactly that; only `reason` is not compared. Then:

1. One line at the **end** of `log.md` records the UTC time, the reason, the length and SHA256 of the
   ledger bytes that stay, and the fragment's SHA256 and exact bytes, percent-encoded
   (`urllib.parse.unquote_to_bytes` gives them back). The file and its directory are synced.
2. Everything is compared again, and the ledger is cut back to its last line end and synced.

It makes no commit, ref, object or index change and keeps every other byte, also a draft in `log.md`.
Every answer has `version`, `effect`, `replayed`, `reason`, `fragment` and `ledger`; it never quotes
the bundle:

| `effect` | Meaning |
|---|---|
| `salvaged` | the fragment is in `log.md` and the ledger is `valid`: `ledger` is its new `ledger_state`. `replayed` when an earlier call had already cut it |
| `refused` (`E_LEDGER_SALVAGE`) | this call changed neither file. Read `ledger_state` again |
| `uncertain` (`E_MEMORY_UNCERTAIN`) | it failed after it began. The fragment is in the ledger, in `log.md` or in both. Repeat with the same `expected` |

A repeat after a crash finds the record only by reading a whole line back and comparing the kept
bytes and the fragment, so it neither doubles it nor takes similar text for it. Refused: every other
state and kind, a fragment that holds a whole JSON value (two rows glued together, or a row with
padding after it), a secret-shaped fragment (the reason names only the scanner's rule), a staged ledger,
a merge in progress, an index older than the last publication, a held lock, a deleted `log.md`. The
owner settles those. The scanner knows whole keys: one cut off by the tear itself may be too short for it.

The next direct write or published plan accepts an uncommitted `log.md` that is HEAD's version
plus only such records, each once and each for a cut in this very ledger, and commits them with its own
line. Any other uncommitted change of `log.md` stops it as before.

`review accept`, `review reject`, `dismiss` and `refine` commit the ledger as it is. While its uncommitted
part holds a row that cannot be read, torn or complete, they refuse with `E_MEMORY_LINE` before they
change anything, also between the two steps above. Salvage the fragment, or have the owner repair the
uncommitted row, and repeat the decision. A readable row that lacks only its LF stops none of them, nor
does an unreadable row that HEAD already has.

<a id="reconciling-after-an-interruption"></a>**Reconciling after an interruption.** `publication.reconcile(bundle, expected)` is the one call for a
host that starts again after a crash. It handles both ways in which an interruption leaves the end of
the ledger unusable, and says what was not recorded. `ledger_state`, `salvage` and `recover` answer
exactly as before. The order is:

1. `recover` with every stored intent that is still outstanding, until it answers something other than
   `uncertain`; store the outcome. It alone moves pages, `log.md` and the index forward, and it needs
   the intent. It does not complete a ledger that was cut short *after* the attempt was settled; it
   reports that as `diverged`.
2. `ledger_state`. `unknown` means ask again.
3. `reconcile` with that complete answer, before anything new is filed or written: the id of a missing
   proposal is free, and a new proposal may take it.

Under the exclusive review lock, by the `state` of `expected`:

| `state` | What happens | `effect` |
|---|---|---|
| `changed`, and the file is only a shorter first part of HEAD's version (also empty) | the missing bytes are appended from that same HEAD and synced. Every one of them is committed already, so nothing goes to `log.md` | `completed` |
| `torn`, kind `fragment` | exactly `salvage`, whatever kind of command wrote the fragment | `salvaged` |
| `valid` | nothing | `unchanged` |
| anything else | nothing | `refused` (`E_LEDGER_RECONCILE`) |

A `changed` ledger is refused when the file is missing or has one byte that HEAD's version has not at
that place (that includes a proposal filed after the cut), when it has a staged change, when HEAD is
not the one in `expected`, during a merge, and while a page, `log.md` or an index entry is still as it
was before the last publication, or the epoch cannot be read or names a commit off the branch's
first-parent history. So a host that skipped step 1 is sent back to it. If the ledger is the *only*
file the publication had not reached and no proposal was pending, completing it is the same last step
`recover` would make, and `recover` then answers `settled`. With pending rows only `recover` can. An owner who put a page back to exactly its text from before the last
publication is refused as well, and must commit or undo that first. Drafts and other edits do not count.

HEAD, index, file and bytes are compared again right before the append, which goes through the compared
file and replaces nothing. A plain editor or `git commit` in the moment after that gives `uncertain`,
never a success.

Every answer has these keys; it quotes no page, proposal or ledger text:

| Key | Content |
|---|---|
| `version`, `effect`, `replayed`, `reason` | `1`; as above, or `uncertain` (`E_MEMORY_UNCERTAIN`: it failed after it began); whether an earlier call had already done it; a text for a person, `null` on success |
| `completed` | `{length, sha256}` of the bytes put back from HEAD, else `null` |
| `fragment` | `{length, sha256}` of the bytes moved to `log.md`, else `null` |
| `ledger` | the new `ledger_state`, `null` when `refused` or `uncertain` |
| `interrupted` | `{command, missing_proposals}`, `null` when `refused` or `uncertain` |
| `locks` | git's own lock files that would stop a publication now, after a dead git's were moved aside and a live one was given five seconds; `[]` for none, `null` when `refused` or `uncertain` |

`refused` and `uncertain` add `error` and `way_out`. The same `expected` may be sent again after a lost
answer or a crash, also one in the middle of the append.

`interrupted.command` is `not-recorded` when a fragment was cut: a command died while it wrote its row.
Do not count it as done, whatever its fragment says. `null` means only that the ledger has no trace of one.
`interrupted.missing_proposals` lists `{path, decision}` for each proposal file that HEAD has and the
worktree lacks. A review decision removes the file before it writes its row, so `decision` is `not-recorded`
when the ledger has no row that retires the proposal. Repeating the command alone cannot work then, because
its proposal file is gone: the owner first looks at the file in HEAD (`git show HEAD:<path>`), restores it if it
is still wanted, and then decides anew.
`recorded` means there is such a row (for example a pending `superseded`), and `unknown` that the ledger has
an unreadable row. A file somebody deleted by hand looks the same. OKFy restores none of them; the owner can,
with `git restore --source=HEAD -- <path>`, unless a new proposal has taken that path meanwhile.

*Limit: proposals that were never committed.* Filing does not commit the file, so HEAD may not have it, and
then an interrupted decision that removed it leaves nothing to name or restore: `missing_proposals` does not
list it, and an empty list does not prove that no proposal is missing. The ledger still has its `propose` row,
with hashes but not the text, and no row that retires it; `okfy review list` no longer shows it. Its text exists
only where the proposer or a backup kept it, and must be filed again from there. After an interrupted accept,
the changed target page may still hold it. A file that was only staged is not listed either. Commit
`proposals/` before a review if this matters.

An interrupted accept or direct write can also leave its page changed without
a commit. This call neither touches nor names that page; `git status` shows it, and direct writes to it stay
`uncertain` until the owner settles it. Other pages can be written.

**What a refresh touches.** A page or index entry moves only if it is exactly the old version;
the new version is left as it is. Anything else is a draft or a staged edit: it is kept and
reported as `diverged`. `superseded` means a later commit changed that page. `lost`, for
`meta/memory.jsonl` only, means a later commit dropped published receipts; the settlement is then
`diverged`, never `settled`, and `recover` does not put them back. Bytes added at the
end of `meta/memory.jsonl` or `log.md` are kept after the published text; an insertion in the
middle of `log.md` is `diverged`. Queue files in `proposals/` are never touched.

**Other authors in the same repository.** From before the refs move until the index has followed them,
`publish` holds git's own `.git/index.lock`. A `git commit` in between would commit the old index on top of the
new commit and so take the published pages back; now it is told that another git is at work, and works a moment
later. If a git holds that lock for more than five seconds, as `git commit -a` does while its editor is open, nothing
is published (`not-published`, with the lock in `locks`), and the plan may be staged again once it is gone. Whatever is staged on other pages stays staged
and is not committed. Proposal rows that somebody staged with `git add -A` stay staged after the published rows. A
staged change of a page of the plan refuses that plan. A killed OKFy leaves an `index.lock` with the text
`okfy publication`: it keeps the old index from being committed, and the next `recover` or `publish` removes it.
Of two hosts that stage a plan at the same time one publishes; the other is refused whole ("the branch moved").

**Held for the owner** (`uncertain`, nothing changed): one ref moved and the other did not, the
branch was switched, a `*.lock` whose git may be alive, an unreadable or missing epoch chain.
OKFy completes no half-moved pair of refs.

**A lock of a killed git** goes by itself, on Linux: `publish`, `recover`, `reconcile` and `rebase` move `index.lock`,
`HEAD.lock`, `packed-refs.lock` and the locks of the branch and the epoch to `.git/okfy-dead-locks/`
when they are ten minutes old, do not change, nobody has them open and every git of this user, stopped ones
included, is seen to work in another repository. All five move, or none. What `okfy.deadlocks` cannot see it
does not decide: in a container, on a network file system and on macOS the lock stays, is named in
`locks`, and nothing is published until the owner removes it. A caller that asks `reconcile` before it makes a plan
learns of the lock there, and need not make one for nothing. A git on another machine or in a virtual machine that writes to
this directory over a shared folder is not seen from here: do not share a bundle's `.git` that way.

**Limits on availability.** These hold a healthy bundle too, on purpose: proof is a receipt on the
branch's **first-parent** history, and a commit that is only reachable is not that proof.

* *Reset.* After `git reset` to before the last published commit, status is `uncertain` and every
  later host write is refused as `mixed refs`. To undo a memory write, write the earlier text
  again. A reset, and a `git revert` of the whole commit, also take its ledger rows away.
  A host that keeps every intent and has none open knows that this is a rewritten branch and no cut-off
  publication: `publication.rebase(bundle, epoch, main)`, with the epoch's object ID and HEAD as the host saw
  them, puts an epoch that says nothing is published over the old one, and writes go on from the branch as it is.
* *Second parent.* The same happens when the branch is fast-forwarded to a merge that has the
  published commit as its second parent, as after a pull request merge. Merge the other line
  into this branch instead.
* *Way back.* Both end when the branch has the commit on its first-parent line again: move it back
  to that commit, or redo the merge from there. Commits made in between must be carried over by
  the owner. Writes without a host still work meanwhile. If the line cannot be restored, this
  version has no way to resume host writes in that repository.
* *Pruned objects.* No ref names an unpublished commit or an earlier epoch, so `git gc` removes
  them after its grace period (two weeks by default; `git prune --expire=now` at once). A missing
  commit proves nothing by itself. `recover` still closes such an attempt as `not-published` when,
  holding the review lock (so no writer or git child of one is left), it finds all of this:
  1. git says the commit is absent, without any read error, and can read the base `old`;
  2. the branch's complete history can be read commit by commit (not shallow or grafted; replace
     refs and the commit-graph are not used), has `old` and does not have `new`. The branch may
     have advanced by other commits;
  3. the epoch is still the intent's `epoch.old`, or is this attempt's own fence, or its chain
     shows that another attempt replaced `epoch.old`;
  4. neither the branch's reflog names `new`, nor the committed or live ledger the operation;
  5. in the first case of 3, the fence lands in one transaction that requires both refs to be
     unchanged since they were read, and everything above is then read again.

  No page, index entry or branch is touched. `status` makes the same checks but no fence, so it
  says `uncertain` until `recover` ran. Otherwise the answer stays `uncertain` and says which it
  is: `damaged` (there but unreadable, or a gap in the history), `missing prerequisite` (no base,
  or a cut history), `mixed refs` or `contradictory evidence`. Without the commit the `plan` cannot
  be recomputed; the record's `attempt`, `new` and `epoch` are still bound to each other, the rest
  is taken as the host stored it. An attempt whose epoch chain is gone stays `uncertain`, so
  recover soon and store the outcome. A host that still has the original steps may stage them again
  under the same plan ID and publish with a new attempt: at most one of them publishes.
* *Hooks.* A process that a ref or index hook leaves in the background inherits the review lock.
  Until it exits, status and recover are `uncertain` and every verb that takes the lock waits.

**External editors are not locked out.** OKFy compares a file and then replaces it by rename. An
editor, or `okfy log`/`package`, that saves in the moment between loses that save. An editor
that still has the old text open can also write it back over the new version later; status then
shows `diverged`, with the file as `old` if the bytes are exactly the old ones; a `recover` replaces
those only while the attempt is still outstanding. Close or reload open pages, and do not run
`git commit` or start a merge by hand while a write is running or its settlement is pending:
OKFy's verbs refuse then, plain git does not, and it would commit the old pages and ledger back.

**Differences from a commit in place.** Hooks run for the ref transaction in the live repository,
but commit hooks (such as `post-commit`) do not: the commit is made without `git commit`. It is
signed when `commit.gpgsign` is set.
